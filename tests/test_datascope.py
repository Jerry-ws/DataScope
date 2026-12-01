"""End-to-end tests on a small synthetic dataset (no network, no API key needed)."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest


@pytest.fixture(scope="session")
def wh(tmp_path_factory):
    os.environ["DATASCOPE_DATA_DIR"] = str(tmp_path_factory.mktemp("data"))
    from datascope.config import get_settings
    from datascope.db import Warehouse
    from datascope.etl.pipeline import Pipeline
    from datascope.ingest.synthetic import generate
    s = get_settings()
    generate(s.raw_dir, "2024-01", 3, 150_000, seed=7)
    w = Warehouse(s)
    Pipeline(w, log=lambda m: None).run()
    yield w
    w.close()


# ------------------------------------------------------------------ ETL
def test_pipeline_cleans_and_is_incremental(wh):
    from datascope.etl.pipeline import Pipeline
    n = wh.con.execute("SELECT count(*) FROM trips").fetchone()[0]
    assert n > 400_000
    bad = wh.con.execute("""SELECT count(*) FROM trips WHERE fare_amount < 0 OR trip_distance <= 0
                            OR dropoff_at <= pickup_at OR passenger_count IS NULL""").fetchone()[0]
    assert bad == 0
    dups = wh.con.execute("""SELECT count(*) - count(DISTINCT (vendor_id, pickup_at, dropoff_at, pu_zone_id,
                             do_zone_id, trip_distance, fare_amount, total_amount)) FROM trips""").fetchone()[0]
    assert dups == 0
    again = Pipeline(wh, log=lambda m: None).run()
    assert again["processed"] == [] and again["skipped_unchanged"] == 3
    rules = dict(wh.con.execute("SELECT rule, sum(failed_rows) FROM dq_results GROUP BY 1").fetchall())
    assert rules["duplicate_rows"] > 0 and rules["negative_amount"] > 0
    # nothing is silently deleted: clean + quarantine == raw
    raw = wh.con.execute("SELECT sum(rows_in) FROM etl_manifest").fetchone()[0]
    q = wh.con.execute("SELECT count(*) FROM quarantine").fetchone()[0]
    assert n + q == raw
    assert wh.con.execute("SELECT count(*) FROM dq_constraints WHERE status <> 'pass'").fetchone()[0] == 0
    import json
    ev = json.loads(wh.con.execute("SELECT event_json FROM openlineage_events LIMIT 1").fetchone()[0])
    assert ev["eventType"] == "COMPLETE" and "columnLineage" in ev["outputs"][0]["facets"]
    assert "tpep_pickup_datetime" in str(ev["outputs"][0]["facets"]["columnLineage"]["fields"]["duration_min"])


# ------------------------------------------------------------------ SQL guard
@pytest.mark.parametrize("sql", ["DROP TABLE zones", "SELECT 1; SELECT 2", "COPY zones TO 'x.csv'",
                                 "INSERT INTO zones VALUES (1,'a','b','c')", "ATTACH 'x.db'"])
def test_sql_workspace_is_read_only(wh, sql):
    from datascope.sql_workspace import QueryError, run_query
    with pytest.raises(QueryError):
        run_query(wh, sql, record=False)


def test_file_access_is_sandboxed(wh):
    from datascope.sql_workspace import QueryError, run_query
    with pytest.raises(QueryError):
        run_query(wh, "SELECT * FROM read_text('C:/Windows/win.ini')" if os.name == "nt"
                  else "SELECT * FROM read_text('/etc/passwd')", record=False)


def test_row_cap_reports_full_count(wh):
    from datascope.sql_workspace import run_query
    r = run_query(wh, "SELECT * FROM range(12000)", max_rows=100, record=False)
    assert r.truncated and len(r.rows) == 100 and r.row_count == 12000


# ------------------------------------------------------------------ analyses recover planted truth
def test_analyses_recover_ground_truth(wh):
    from datascope.engine.analyses import run_analysis
    a = run_analysis(wh, "anomaly_zones")
    assert a["ground_truth"]["recall"] >= 0.8 and a["ground_truth"]["precision"] >= 0.8
    assert a["data_source"] == "synthetic" and a["conclusion"].startswith("[Method validation")
    r = run_analysis(wh, "rain_effect")
    assert r["ground_truth"]["inside_ci"]
    s = run_analysis(wh, "structural_change")
    assert s["ground_truth"]["days_off"] <= 3
    rv = run_analysis(wh, "revenue_zones")
    assert len(rv["chart"]["x"]) == 10
    assert run_analysis(wh, "congestion_pricing_did")["status"] == "unavailable"   # no 2025 data here


# ------------------------------------------------------------------ Text-to-SQL matcher + gold queries
def test_gold_queries_run_and_self_match(wh):
    from datascope.bench.text2sql_eval import evaluate_sql, gold_results, load_questions
    for q in load_questions():
        assert evaluate_sql(wh, q, q["gold_sql"], gold_results(wh, q))["ts"], q["id"]


def test_test_suite_catches_lucky_queries(wh):
    """A hard-coded answer matches the full DB (EX) but fails the other variants (TS)."""
    from datascope.bench.text2sql_eval import evaluate_sql, gold_results, load_questions
    q = next(x for x in load_questions() if x["id"] == "s01")
    gold = gold_results(wh, q)
    n = gold["ts_full"].rows[0][0]
    lucky = evaluate_sql(wh, q, f"SELECT {n} AS trips", gold)
    assert lucky["ex"] and not lucky["ts"]
    good = evaluate_sql(wh, q, "SELECT count(*) FROM trips", gold)
    assert good["ts"] and good["ves_reward"] > 0


def test_gold_validation_passes(wh):
    """On the synthetic fixture every gold query must run on all variants. Value-lookup questions refer to real NYC
    zone names, so their results can be empty here; full checks run on real data with `validate-gold`."""
    from datascope.bench.text2sql_eval import validate_gold
    rep = validate_gold(wh)
    broken = [r for r in rep if any("does not run" in i or "non-deterministic" in i for i in r["issues"])]
    assert not broken, broken
    assert sum(r["ok"] for r in rep) >= 60


def test_did_recovers_planted_effect(tmp_path):
    from datascope.config import Settings
    from datascope.db import Warehouse
    from datascope.engine.analyses import run_analysis
    from datascope.etl.pipeline import Pipeline
    from datascope.ingest.synthetic import generate
    s = Settings(tmp_path, "m", 60, 5000)
    s.ensure_dirs()
    generate(s.raw_dir, "2024-10", 6, 80_000, seed=3)
    w = Warehouse(s)
    Pipeline(w, log=lambda m: None).run()
    r = run_analysis(w, "congestion_pricing_did")
    w.close()
    assert r["status"] == "ok", r["conclusion"]
    gt = r["ground_truth"]
    # few intrazonal trips in this small sample -> only the busiest toll zones qualify; classification must be pure
    assert gt["inside_ci"] and gt["treated_zones_recovered"] >= 3
    assert r["stats"]["treated_zones"] == gt["treated_zones_recovered"]  # no non-toll zone was classed as treated


def test_nab_detector_on_labelled_series():
    import numpy as np
    import pandas as pd
    from datascope.bench.nab import detect, events, score
    idx = pd.date_range("2024-01-01", periods=48 * 7 * 10, freq="30min")
    rng = np.random.default_rng(1)
    base = 1000 + 600 * np.sin(2 * np.pi * (idx.hour * 2 + idx.minute // 30) / 48)
    y = pd.Series(rng.poisson(base).astype(float), index=idx)
    y.loc["2024-02-20 10:00":"2024-02-20 14:00"] *= 2.5          # labelled anomaly
    d = detect(y, q=0.01)
    sc = score(events(d.flag), [("2024-02-20 08:00", "2024-02-20 16:00")])
    assert sc["recall"] == 1.0 and sc["precision"] >= 0.5


def test_grounding_flags_invented_numbers():
    from datascope.agent.grounding import check
    steps = [{"type": "tool", "result": {"rows": [[1234567, 0.11834, 20.98842]]}}]
    g = check("**1,234,567** trips, tip rate 11.8%, fare $20.99, and 42.5 invented.", steps)
    assert g["grounded"] == 3 and g["ungrounded"] == ["42.5"]


def test_stats_helpers():
    import numpy as np
    from datascope.engine.stats import benjamini_hochberg, ols_cluster, pelt_change_points, wilson_ci
    rej, q = benjamini_hochberg([0.001, 0.01, 0.03, 0.04, 0.5], 0.05)
    assert rej.tolist() == [True, True, True, True, False]
    lo, hi = wilson_ci(40, 46)
    assert 0.7 < lo < 0.8 < hi < 0.95
    x = np.r_[np.full(60, 10.0), np.full(60, 8.0)] + np.random.default_rng(0).normal(0, 0.3, 120)
    assert abs(pelt_change_points(x)["change_points"][0] - 60) <= 2
    rng = np.random.default_rng(0)
    g = np.repeat(np.arange(40), 25)
    X = np.c_[np.ones(1000), rng.normal(size=1000)]
    y = 2 * X[:, 1] + rng.normal(size=40)[g] + rng.normal(size=1000)
    c = ols_cluster(y, X, ["c", "x"], g)["coef"]["x"]
    assert c["ci95"][0] < 2 < c["ci95"][1]


def test_matcher_tolerates_extra_columns_and_order():
    from datascope.bench.text2sql_eval import results_match
    gold_cols, gold = ["a", "b"], [[1, 2.0], [3, 4.0]]
    assert results_match(gold_cols, gold, ["x", "b", "a"], [[9, 4.0, 3], [9, 2.0000001, 1]])[0]
    assert not results_match(gold_cols, gold, ["a"], [[1], [3]])[0]
    assert not results_match(gold_cols, gold, ["a", "b"], [[3, 4.0], [1, 2.0]], order_matters=True)[0]


# ------------------------------------------------------------------ agent loop with a fake Claude client
class FakeClient:
    """Replays a scripted conversation and records what the agent sent back."""

    def __init__(self, script):
        self.script, self.calls = list(script), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append({**kw, "messages": list(kw["messages"])})  # snapshot: the agent mutates its list
        blocks, stop = self.script.pop(0)
        return SimpleNamespace(content=blocks, stop_reason=stop,
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=0))


def _tool(i, name, inp):
    return SimpleNamespace(type="tool_use", id=f"t{i}", name=name, input=inp)


def test_agent_loop_executes_tools_and_self_corrects(wh, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    from datascope.agent.analyst import AnalystAgent
    client = FakeClient([
        ([SimpleNamespace(type="text", text="Let me check."), _tool(1, "run_sql", {"sql": "SELECT nope FROM trips"})], "tool_use"),
        ([_tool(2, "run_sql", {"sql": "SELECT count(*) AS n FROM trips"}),
          _tool(3, "make_chart", {"sql": "SELECT pickup_hour, count(*) FROM trips GROUP BY 1 ORDER BY 1",
                                  "type": "bar", "title": "by hour"})], "tool_use"),
        ([_tool(4, "submit_answer", {"final_sql": "SELECT count(*) AS n FROM trips", "answer_markdown": "**N** trips"})], "tool_use"),
    ])
    res = AnalystAgent(wh, client=client).run("How many trips?")
    assert res.error is None
    assert res.final_sql == "SELECT count(*) AS n FROM trips"
    assert res.tool_calls == 4 and len(res.charts) == 1
    # the SQL error was returned to the model as an is_error tool_result
    first_results = client.calls[1]["messages"][-1]["content"]
    assert first_results[0]["is_error"] and "nope" in first_results[0]["content"]
    # both tool results of the second turn went back in ONE user message
    assert len(client.calls[2]["messages"][-1]["content"]) == 2
    assert client.calls[0]["fallbacks"] == "default"
    assert res.grounding is not None


def test_stat_test_tool():
    from datascope.agent.analyst import stat_test
    rows = [["a", float(i % 7)] for i in range(200)] + [["b", float(i % 7) + 1.5] for i in range(200)]
    out = stat_test("welch_t", ["g", "v"], rows)
    assert out["p_value"] < 1e-6 and out["group_a"] == "a"


# ------------------------------------------------------------------ Gemini provider (offline, mocked SDK client)
class FakeGemini:
    """Mimics google-genai's client.models.generate_content / list with scripted replies."""

    def __init__(self, script, fail_first: int = 0):
        from google.genai import types
        self.t, self.script, self.calls, self.fail = types, list(script), [], fail_first
        self.models = SimpleNamespace(generate_content=self._gen, list=self._list)

    def _list(self):
        names = ["gemini-2.5-flash", "gemini-3.1-flash", "gemini-3.1-flash-lite", "gemini-3.1-flash-preview",
                 "gemini-3.1-flash-image", "text-embedding-004"]
        return [SimpleNamespace(name=f"models/{n}", supported_actions=["generateContent"]) for n in names]

    def _gen(self, model, contents, config):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("429 RESOURCE_EXHAUSTED retryDelay: 0s")
        self.calls.append({"model": model, "contents": list(contents), "config": config})
        t = self.t
        kind, payload = self.script.pop(0)
        if kind == "text":
            parts = [t.Part(text=payload)]
        else:
            parts = [t.Part(function_call=t.FunctionCall(id=f"fc{i}", name=n, args=a)) for i, (n, a) in enumerate(payload)]
        return SimpleNamespace(candidates=[SimpleNamespace(content=t.Content(role="model", parts=parts),
                                                           finish_reason=t.FinishReason.STOP)],
                               usage_metadata=SimpleNamespace(prompt_token_count=50, candidates_token_count=10,
                                                              cached_content_token_count=0, thoughts_token_count=5),
                               prompt_feedback=None)


def test_gemini_model_autopick_and_agent_loop(wh, monkeypatch):
    from datascope.agent import llm
    from datascope.agent.analyst import AnalystAgent
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    fake = FakeGemini([
        ("calls", [("run_sql", {"sql": "SELECT count(*) AS n FROM trips"})]),
        ("calls", [("submit_answer", {"final_sql": "SELECT count(*) AS n FROM trips", "answer_markdown": "done"})]),
    ])
    m = llm.GeminiLLM(client=fake)
    assert m.model == "gemini-3.1-flash"                       # newest stable Flash, not lite/preview/image
    assert llm.pick_gemini_model(llm.gemini_models(fake), lite=True) == "gemini-3.1-flash-lite"
    res = AnalystAgent(wh, model=m).run("How many trips?")
    assert res.error is None and res.final_sql.startswith("SELECT count(*)") and res.provider == "gemini"
    assert res.usage["input_tokens"] == 100 and res.usage["reasoning_tokens"] == 10
    sent = fake.calls[1]["contents"][-1].parts[0].function_response
    assert sent.name == "run_sql" and sent.id == "fc0" and "result" in sent.response
    # the model turn (with any thought signatures) is replayed unchanged
    assert fake.calls[1]["contents"][1].parts[0].function_call.name == "run_sql"


def test_gemini_retries_on_429(monkeypatch):
    from datascope.agent import llm
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    fake = FakeGemini([("text", "```sql\nSELECT 1\n```")], fail_first=2)
    r = llm.GeminiLLM(model="gemini-x", client=fake).complete("sys", "q")
    assert r.text.strip().endswith("```") and r.stop == "end"


def test_rate_limiter_blocks_when_over_budget(monkeypatch):
    from datascope.agent import llm
    slept = []
    rl = llm.RateLimiter(2)
    monkeypatch.setattr(llm.time, "sleep", lambda s: (slept.append(s), rl.times.clear()))
    for _ in range(3):
        rl.wait()
    assert slept and slept[0] > 0


def test_text2sql_eval_checkpoint_resume(wh, tmp_path, monkeypatch):
    from datascope.agent import llm
    from datascope.bench import text2sql_eval as ev

    class FakeLLM:
        provider, model, n = "fake", "fake-1", 0

        def complete(self, system, user, max_tokens=8000):
            FakeLLM.n += 1
            return llm.Reply(text="```sql\nSELECT count(*) FROM trips\n```", usage=llm.empty_usage())

    monkeypatch.setattr(llm, "get_llm", lambda model=None, client=None, provider=None: FakeLLM())
    ck = tmp_path / "ck.jsonl"
    r1 = ev.run_eval(wh, ("zero_shot",), repeats=2, workers=1, limit=3, checkpoint=ck, log=lambda m: None)
    assert FakeLLM.n == 6 and len(ck.read_text().splitlines()) == 6
    r2 = ev.run_eval(wh, ("zero_shot",), repeats=2, workers=1, limit=3, checkpoint=ck, log=lambda m: None)
    assert FakeLLM.n == 6                                     # nothing re-run
    row = next(x for x in r2["summary"] if x["category"] == "ALL")
    assert row["model"] == "fake-1" and row["runs"] == 6 and row["questions"] == 3
    assert r1["summary"] == r2["summary"]


def test_dotenv_inline_comments(tmp_path, monkeypatch):
    import datascope.config as cfg
    env = tmp_path / ".env"
    env.write_text("A_TEST_X=10   # per minute\nB_TEST_X=\"x # y\"\nC_TEST_X=\n", encoding="utf-8")
    monkeypatch.setattr(cfg, "PROJECT_ROOT", tmp_path)
    for k in ("A_TEST_X", "B_TEST_X", "C_TEST_X"):
        monkeypatch.delenv(k, raising=False)
    cfg._load_dotenv()
    import os
    assert os.environ["A_TEST_X"] == "10" and os.environ["B_TEST_X"] == "x # y" and "C_TEST_X" not in os.environ


def test_gemini_auto_model_falls_back_on_503(monkeypatch):
    from datascope.agent import llm
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.delenv("LLM_MODEL", raising=False)

    class E(Exception):
        code = 503

    fake = FakeGemini([("text", "ok")])
    orig = fake._gen

    def gen(model, contents, config):
        if model == "gemini-3.1-flash":
            raise E("503 UNAVAILABLE high demand")
        return orig(model, contents, config)
    fake.models.generate_content = gen
    m = llm.GeminiLLM(client=fake)
    assert m.complete("s", "q").text == "ok" and m.model == "gemini-3.1-flash-preview"
    assert fake.calls[0]["model"] == "gemini-3.1-flash-preview"


def test_ddd_recovers_planted_effect(tmp_path):
    """18 synthetic months (2023-10..2025-03): the -8% toll-zone effect is planted only from 2025-01-05."""
    from datascope.config import Settings
    from datascope.db import Warehouse
    from datascope.engine.analyses import run_analysis
    from datascope.etl.pipeline import Pipeline
    from datascope.ingest.synthetic import generate
    s = Settings(tmp_path, "m", 60, 5000)
    s.ensure_dirs()
    generate(s.raw_dir, "2023-10", 18, 150_000, seed=5)   # enough zones: CR1 SEs are too narrow with few clusters
    w = Warehouse(s)
    Pipeline(w, log=lambda m: None).run()
    r = run_analysis(w, "congestion_pricing_ddd")
    sc = run_analysis(w, "structural_change")
    w.close()
    assert r["status"] == "ok", r["conclusion"]
    lo, hi = r["stats"]["ddd_ci95_pct"]
    assert lo <= -8.0 <= hi, r["stats"]
    assert sc["stats"]["mode"] == "year_over_year"


def test_wild_cluster_bootstrap_matches_and_widens():
    import numpy as np
    from datascope.engine.stats import ols_cluster, wild_cluster_bootstrap
    rng = np.random.default_rng(3)
    G, m = 15, 40
    g = np.repeat(np.arange(G), m)
    treat = (np.arange(G) < 5).astype(float)[g]                     # few treated clusters
    fe = np.eye(G)[g][:, 1:]
    X = np.column_stack([np.ones(G * m), treat * (rng.random(G * m) > 0.5), fe])
    names = ["c", "d", *[f"f{i}" for i in range(G - 1)]]
    y = 0.0 * X[:, 1] + rng.normal(size=G)[g] * 0.5 + rng.normal(size=G * m)
    w = wild_cluster_bootstrap(y, X, names, "d", g, B=499)
    c = ols_cluster(y, X, names, g, keep=["d"])["coef"]["d"]
    assert abs(w["estimate"] - c["estimate"]) < 1e-8                # FWL gives the same point estimate
    assert 0 < w["p"] <= 1 and w["ci95"][0] < w["estimate"] < w["ci95"][1]


def test_daily_quota_stops_without_retry(monkeypatch):
    import pytest
    from datascope.agent import llm
    calls = []
    monkeypatch.setattr(llm.time, "sleep", lambda s: calls.append(("sleep", s)))

    def fn():
        calls.append("call")
        raise RuntimeError("429 RESOURCE_EXHAUSTED quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    with pytest.raises(llm.QuotaExhausted):
        llm.with_retry(fn, lambda e: True)
    assert calls == ["call"]                      # no retries, no sleeping


def test_lenient_matcher_accepts_relabelled_groups_only():
    from datascope.bench.text2sql_eval import results_match, results_match_lenient
    gold_cols, gold = ["is_rain", "avg"], [[False, 100.0], [True, 120.0]]
    pred = [["dry", 100.0], ["rainy", 120.0]]
    assert not results_match(gold_cols, gold, ["w", "avg"], pred)[0]
    assert results_match_lenient(gold_cols, gold, ["w", "avg"], pred)[0]
    swapped = [["dry", 120.0], ["rainy", 100.0]]                     # labels attached to the wrong numbers
    assert results_match_lenient(gold_cols, gold, ["w", "avg"], swapped)[0]   # still a bijection...
    wrong_num = [["dry", 100.0], ["rainy", 121.0]]
    assert not results_match_lenient(gold_cols, gold, ["w", "avg"], wrong_num)[0]
    merged = [["x", 100.0], ["x", 120.0]]                              # not one-to-one
    assert not results_match_lenient(gold_cols, gold, ["w", "avg"], merged)[0]


def test_agent_falls_back_to_last_successful_query(wh, monkeypatch):
    from datascope.agent.analyst import AnalystAgent
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    script = [([_tool(i, "run_sql", {"sql": f"SELECT {i} AS k"})], "tool_use") for i in range(1, 4)]
    script.append(([_tool(9, "run_sql", {"sql": "SELECT nope"})], "tool_use"))     # last call fails
    client = FakeClient(script)
    res = AnalystAgent(wh, client=client, max_turns=4).run("q")
    assert res.fallback_used and res.final_sql == "SELECT 3 AS k" and "turn limit" in res.error
    # the budget reminder was attached two turns before the limit
    assert "2 turns left" in str(client.calls[2]["messages"][-1]["content"])


# ------------------------------------------------------------------ RAG
def _tiny_kb():
    from datascope.agent.rag import KnowledgeBase
    chunks = [{"id": "glossary:Revenue", "source": "glossary", "title": "Revenue", "text": "Revenue = sum(total_amount)."},
              {"id": "data_dictionary:trips: payment_type codes", "source": "data_dictionary",
               "title": "trips: payment_type codes", "text": "payment_type 1 = credit card, 2 = cash, 4 = dispute"},
              {"id": "zone:JFK Airport", "source": "catalog", "title": "zone JFK Airport",
               "text": "zone name 'JFK Airport' = zone_id 132; borough 'Queens'; service_zone 'Airports'."}]
    examples = [{"id": "example:a", "question": "How many trips were paid in cash?", "sql": "SELECT count(*) FROM trips WHERE payment_type = 2"},
                {"id": "example:b", "question": "Total revenue at JFK Airport?", "sql": "SELECT sum(total_amount) ..."}]
    return KnowledgeBase(chunks, examples)


def test_rag_retrieval_and_leave_one_out():
    kb = _tiny_kb()
    assert kb.search_docs("what does payment type dispute mean", k=1)[0]["id"] == "data_dictionary:trips: payment_type codes"
    assert kb.search_docs("trips picked up at JFK airport", k=1)[0]["id"] == "zone:JFK Airport"
    q = "How many trips were paid in cash?"
    assert all(h["id"] != "example:a" for h in kb.search_examples(q, k=3, exclude_question=q))   # no self-retrieval
    reworded = "How many trips were paid in cash? Return one number."
    assert all(h["id"] != "example:a" for h in kb.search_examples(reworded, k=3, exclude_question=reworded))


def test_rag_refuses_sealed_paths(tmp_path):
    import pytest
    from datascope.agent.rag import SealedPathError, assert_not_sealed, dev_examples
    p = tmp_path / "sealed" / "questions_test.yaml"
    p.parent.mkdir()
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(SealedPathError):
        dev_examples(p)
    with pytest.raises(SealedPathError):
        assert_not_sealed(p)


def test_agent_rag_tools_and_citations(wh, monkeypatch):
    from datascope.agent.analyst import AnalystAgent
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    client = FakeClient([
        ([_tool(1, "search_docs", {"query": "payment type dispute"})], "tool_use"),
        ([_tool(2, "search_examples", {"question": "How many trips were paid in cash?"})], "tool_use"),
        ([_tool(3, "submit_answer", {"final_sql": "SELECT 1", "answer_markdown": "ok"})], "tool_use"),
    ])
    res = AnalystAgent(wh, client=client, rag=_tiny_kb()).run("How many trips were paid in cash?")
    assert "data_dictionary:trips: payment_type codes" in res.citations
    assert "example:a" not in res.citations                      # the question's own example is excluded
    tool_names = {t["name"] for t in client.calls[0]["tools"]}
    assert {"search_docs", "search_examples"} <= tool_names
    # without rag the tool list is unchanged
    client2 = FakeClient([([_tool(1, "submit_answer", {"final_sql": "SELECT 1", "answer_markdown": "ok"})], "tool_use")])
    AnalystAgent(wh, client=client2).run("q")
    assert "search_docs" not in {t["name"] for t in client2.calls[0]["tools"]}


def test_markdown_chunking_of_docs():
    from datascope.agent.rag import DOCS, _split_markdown
    chunks = [c for d in DOCS for c in _split_markdown(d, d.stem)]
    ids = {c["id"] for c in chunks}
    assert "glossary:Revenue" in ids and "data_dictionary:trips: payment_type codes" in ids
    assert all(c["text"].strip() for c in chunks)
