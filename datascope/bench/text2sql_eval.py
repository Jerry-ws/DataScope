"""Experiment C: Text-to-SQL accuracy with a step-wise ablation.

Metrics (per system):
* EX  - execution accuracy on the full database (the usual single-DB metric)
* TS  - test-suite accuracy (Zhong, Yu & Klein, EMNLP 2020): the prediction must match the gold result on
        EVERY database variant (full data, first month, last two months, 10% hash sample). EX - TS measures
        how many "correct" answers were right by coincidence on one database.
* VES - valid efficiency score (BIRD, Li et al. 2023): mean over questions of sqrt(t_gold / t_pred) for
        TS-correct predictions, 0 otherwise.
* uncertainty - every question is run `repeats` times; accuracy CIs come from a cluster bootstrap over
        questions (repeats of one question are not independent), Wilson CI given for reference.
* cost - tokens, LLM calls, SQL executions, latency.

Gold queries carry a `review` field and are validated by `validate_gold` (runs on all variants, deterministic,
non-empty, no ties at a LIMIT boundary) - gold labels in public benchmarks contain many errors
(Jin et al., audit of BIRD), so the gold set is treated as something to verify, not to trust.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import statistics
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import yaml

from ..db import TEST_SUITE_VARIANTS, Warehouse
from ..engine.stats import wilson_ci
from ..sql_workspace import QueryError, QueryResult, validate

QUESTIONS = Path(__file__).with_name("questions.yaml")
VARIANTS = list(TEST_SUITE_VARIANTS)


def load_questions(path: Path = QUESTIONS) -> list[dict]:
    items = yaml.safe_load(path.read_text(encoding="utf-8"))
    ids = [q["id"] for q in items]
    assert len(ids) == len(set(ids)), "duplicate question ids"
    return items


# ----------------------------------------------------------------------------- execution on variants
def run_on_variant(wh: Warehouse, sql: str, variant: str, max_rows: int = 100_000) -> QueryResult:
    import threading
    sql = validate(sql)
    cur = wh.con.cursor()
    timer = threading.Timer(wh.settings.query_timeout_s, cur.interrupt)
    try:
        timer.start()
        cur.execute(f"SET search_path = '{variant},main'")
        t0 = time.perf_counter()
        rel = cur.execute(sql)
        cols = [d[0] for d in rel.description]
        rows = [list(r) for r in rel.fetchmany(max_rows)]
        return QueryResult(cols, [], rows, len(rows), False, (time.perf_counter() - t0) * 1000, sql)
    except Exception as e:  # duckdb errors -> QueryError
        raise QueryError(str(e)[:300]) from e
    finally:
        timer.cancel()
        cur.close()


def _norm(v):
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return None if math.isnan(f) else f
    if hasattr(v, "__float__") and not isinstance(v, str):
        try:
            return float(v)
        except (TypeError, ValueError):
            pass
    return str(v)


def _eq(a, b, tol=1e-4) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=tol, abs_tol=1e-9)
    return a == b


def _sort_key(row):
    return tuple((0, x) if isinstance(x, float) else (1, "" if x is None else str(x)) for x in row)


def results_match(gold_cols, gold_rows, pred_cols, pred_rows, order_matters=False) -> tuple[bool, str]:
    """Gold columns must be matched by some predicted columns (by values, not names)."""
    if len(gold_rows) != len(pred_rows):
        return False, f"row count {len(pred_rows)} != {len(gold_rows)}"
    g = [[_norm(v) for v in r] for r in gold_rows]
    p = [[_norm(v) for v in r] for r in pred_rows]
    if not order_matters:
        g = sorted(g, key=_sort_key)
    mapping, used = [], set()
    for gi in range(len(gold_cols)):
        gvals = sorted((r[gi] for r in g), key=lambda x: _sort_key([x]))
        found = None
        for pi in range(len(pred_cols)):
            if pi in used:
                continue
            pvals = sorted((r[pi] for r in p), key=lambda x: _sort_key([x]))
            if all(_eq(a, b) for a, b in zip(gvals, pvals)):
                found = pi
                break
        if found is None:
            return False, f"no predicted column matches gold column '{gold_cols[gi]}'"
        mapping.append(found)
        used.add(found)
    proj = [[r[i] for i in mapping] for r in p]
    if not order_matters:
        proj = sorted(proj, key=_sort_key)
    for a, b in zip(g, proj):
        if not all(_eq(x, y) for x, y in zip(a, b)):
            return False, "rows differ"
    return True, "match"


def results_match_lenient(gold_cols, gold_rows, pred_cols, pred_rows, order_matters=False) -> tuple[bool, str]:
    """Secondary metric: like results_match, but a gold column with <= 10 distinct values (a group label such as
    True/False) may be matched by a predicted column whose values map ONE-TO-ONE onto it after the other columns
    are aligned (e.g. 'rainy'/'dry' for is_rain). Numbers must still match exactly. Strict matching stays the
    primary metric."""
    ok, why = results_match(gold_cols, gold_rows, pred_cols, pred_rows, order_matters)
    if ok or len(gold_rows) != len(pred_rows) or not gold_rows:
        return ok, why
    g = [[_norm(v) for v in r] for r in gold_rows]
    pr = [[_norm(v) for v in r] for r in pred_rows]
    label_cols = [i for i in range(len(gold_cols)) if len({r[i] for r in g}) <= 10
                  and all(isinstance(r[i], (bool, str)) or r[i] is None for r in g)]   # labels only, never numbers
    value_cols = [i for i in range(len(gold_cols)) if i not in label_cols]
    # 1) exact multiset match for the value columns
    mapping, used = {}, set()
    for gi in value_cols:
        gvals = sorted((r[gi] for r in g), key=lambda x: _sort_key([x]))
        for pi in range(len(pred_cols)):
            if pi in used:
                continue
            pvals = sorted((r[pi] for r in pr), key=lambda x: _sort_key([x]))
            if all(_eq(a, b) for a, b in zip(gvals, pvals)):
                mapping[gi] = pi
                used.add(pi)
                break
        else:
            return False, why
    # 2) align rows by the value columns, then each label column needs a bijective predicted column
    key_g = lambda r: _sort_key([r[i] for i in value_cols])                     # noqa: E731
    key_p = lambda r: _sort_key([r[mapping[i]] for i in value_cols])            # noqa: E731
    gs, ps = sorted(g, key=key_g), sorted(pr, key=key_p)
    for gi in label_cols:
        found = False
        for pi in range(len(pred_cols)):
            if pi in used:
                continue
            fwd, back = {}, {}
            if all(fwd.setdefault(a[gi], b[pi]) == b[pi] and back.setdefault(b[pi], a[gi]) == a[gi]
                   for a, b in zip(gs, ps)):
                used.add(pi)
                found = True
                break
        if not found:
            return False, why
    return True, "match (labels relabelled one-to-one)"


def gold_results(wh: Warehouse, q: dict) -> dict[str, QueryResult]:
    return {v: run_on_variant(wh, q["gold_sql"], v) for v in VARIANTS}


def evaluate_sql(wh: Warehouse, q: dict, sql: str, gold: dict[str, QueryResult]) -> dict:
    """EX on ts_full, TS over all variants, timing for VES."""
    if not sql:
        return {"ex": False, "ts": False, "ts_lenient": False, "reason": "no SQL produced", "ves_reward": 0.0}
    per, lenient = {}, {}
    t_pred = None
    for v in VARIANTS:
        try:
            r = run_on_variant(wh, sql, v)
        except QueryError as e:
            return {"ex": False, "ts": False, "ts_lenient": False, "reason": f"execution error: {e}", "ves_reward": 0.0}
        ok, why = results_match(gold[v].columns, gold[v].rows, r.columns, r.rows, q.get("order_matters", False))
        per[v] = ok
        lenient[v] = ok or results_match_lenient(gold[v].columns, gold[v].rows, r.columns, r.rows,
                                                 q.get("order_matters", False))[0]
        if v == "ts_full":
            t_pred = r.elapsed_ms
            reason = why
        elif not ok and per.get("ts_full"):
            reason = f"matches full DB but differs on {v} ({why})"
    out = {"ex": per["ts_full"], "ts": all(per.values()), "ts_lenient": all(lenient.values()), "per_variant": per,
           "reason": reason}
    if out["ts"]:
        tg = statistics.median([run_on_variant(wh, q["gold_sql"], "ts_full").elapsed_ms for _ in range(3)])
        tp = statistics.median([t_pred] + [run_on_variant(wh, sql, "ts_full").elapsed_ms for _ in range(2)])
        out["ves_reward"] = math.sqrt(tg / tp) if tp > 0 else 1.0
    else:
        out["ves_reward"] = 0.0
    return out


# ----------------------------------------------------------------------------- gold validation
def validate_gold(wh: Warehouse, questions: Path = QUESTIONS) -> list[dict]:
    """Automatic checks for every gold query; problems must be fixed or explained in the review note."""
    report = []
    for q in load_questions(questions):
        issues = []
        try:
            res = gold_results(wh, q)
        except QueryError as e:
            report.append({"id": q["id"], "ok": False, "issues": [f"does not run: {e}"]})
            continue
        again = run_on_variant(wh, q["gold_sql"], "ts_full")
        if not results_match(res["ts_full"].columns, res["ts_full"].rows, again.columns, again.rows,
                             q.get("order_matters", False))[0]:
            issues.append("non-deterministic result")
        for v, r in res.items():
            if not r.rows:
                issues.append(f"empty result on {v}")
            elif all(x is None for row in r.rows for x in row):
                issues.append(f"all-NULL result on {v}")
        m = re.search(r"ORDER\s+BY\s+(.+?)\s+LIMIT\s+(\d+)\s*$", q["gold_sql"].strip().rstrip(";"), re.I | re.S)
        if m:   # tie at the LIMIT boundary makes the expected rows ambiguous
            k = int(m.group(2))
            wider = re.sub(r"LIMIT\s+\d+\s*$", f"LIMIT {k + 1}", q["gold_sql"].strip().rstrip(";"), flags=re.I)
            for v in VARIANTS:
                rr = run_on_variant(wh, wider, v).rows
                if len(rr) > k:
                    a, b = rr[k - 1], rr[k]
                    nums = [i for i, x in enumerate(a) if isinstance(x, (int, float)) and not isinstance(x, bool)]
                    if nums and all(a[i] == b[i] for i in nums):
                        issues.append(f"tie at LIMIT {k} on {v}")
        review = q.get("review", {}) or {}
        report.append({"id": q["id"], "ok": not issues, "issues": issues,
                       "review_status": review.get("status", "unreviewed"), "review_note": review.get("note", "")})
    return report


# ----------------------------------------------------------------------------- run
def default_workers() -> int:
    from ..agent.llm import provider_name
    return int(os.environ.get("LLM_CONCURRENCY", "1" if provider_name() == "gemini" else "4"))


# approximate LLM requests per question for each system (agent: typical 4-8 tool turns)
CALLS_PER_QUESTION = {"zero_shot": 1, "self_correct": 2, "schema_linking": 2, "values": 2, "exec_feedback": 2.5,
                      "exec_retries": 3.5, "agent": 6, "zero_shot_rag": 1, "agent_rag": 7}


def estimate_calls(systems, n_questions: int, repeats: int, n_models: int = 1) -> dict:
    per = {s: CALLS_PER_QUESTION.get(s, 3) * n_questions * repeats * n_models for s in systems}
    return {"per_system": per, "total": int(sum(per.values()))}


def load_checkpoint(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue          # a half-written last line after an interruption
    return rows


def run_eval(wh: Warehouse, systems=("zero_shot", "agent"), ids: list[str] | None = None, repeats: int = 3,
             workers: int | None = None, log=print, models: list[str] | None = None, limit: int | None = None,
             checkpoint: Path | None = None, questions: Path = QUESTIONS) -> dict:
    """Run (model x system x question x repeat). Every finished run is appended to `checkpoint` (JSONL);
    re-running with the same checkpoint skips what is already there, so a quota stop can be resumed."""
    from ..agent.llm import get_llm
    from ..agent.text2sql import predict

    qs = [q for q in load_questions(questions) if not ids or q["id"] in ids][:limit]
    llms = [get_llm(model=m) for m in (models or [None])]
    gold = {q["id"]: gold_results(wh, q) for q in qs}
    done = load_checkpoint(checkpoint) if checkpoint else []
    seen = {(r["model"], r["system"], r["id"], r["repeat"]) for r in done}
    lock = threading.Lock()
    todo = [(m, s, q, r) for m in llms for s in systems for q in qs for r in range(repeats)
            if (m.model, s, q["id"], r) not in seen]
    log(f"[bench C] {len(todo)} runs to do, {len(done)} already in checkpoint; workers={workers or default_workers()}")

    from ..agent.llm import QuotaExhausted
    stop = threading.Event()

    def one(m, system, q, rep):
        if stop.is_set():
            return None
        try:
            p = predict(system, wh, q["question"], m)
        except QuotaExhausted as e:
            if not stop.is_set():
                log(f"[bench C] STOPPED: {e}. Progress is saved; run the same command again after the quota resets.")
            stop.set()
            return None
        ev = evaluate_sql(wh, q, p["sql"], gold[q["id"]])
        row = {"id": q["id"], "category": q["category"], "system": system, "repeat": rep,
               "provider": m.provider, "model": m.model, "question_set": Path(questions).name, **p, **ev}
        if checkpoint:
            with lock, open(checkpoint, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, default=str) + "\n")
        log(f"[{m.model} {system:14}] {q['id']} r{rep} EX={'Y' if ev['ex'] else 'n'} TS={'Y' if ev['ts'] else 'n'} "
            f"{ev['reason']}")
        return row

    with ThreadPoolExecutor(max_workers=workers or default_workers()) as ex:
        new = [f.result() for f in [ex.submit(one, *t) for t in todo]]
    finished = [r for r in new if r is not None]
    rows = [r for r in done + finished if r["id"] in {q["id"] for q in qs}]
    out = summarize(rows, repeats)
    out["progress"] = {"planned": len(todo) + len(done), "completed": len(done) + len(finished),
                       "remaining": len(todo) - len(finished), "stopped_on_quota": stop.is_set()}
    log(f"[bench C] progress: {out['progress']}")
    return out


def rescore(wh: Warehouse, checkpoint: Path, log=print, questions: Path = QUESTIONS) -> dict:
    """Re-evaluate the SQL stored in a checkpoint (no LLM calls), e.g. after adding a metric."""
    rows = load_checkpoint(checkpoint)
    qs = {q["id"]: q for q in load_questions(questions)}
    gold = {}
    for r in rows:
        q = qs[r["id"]]
        if r["id"] not in gold:
            gold[r["id"]] = gold_results(wh, q)
        r.update(evaluate_sql(wh, q, r.get("sql", ""), gold[r["id"]]))
    checkpoint.write_text("".join(json.dumps(r, default=str) + "\n" for r in rows), encoding="utf-8")
    reps = max((r["repeat"] for r in rows), default=0) + 1
    log(f"[bench C] rescored {len(rows)} stored predictions")
    return summarize(rows, reps)


def _cluster_bootstrap(per_q: dict[str, list[float]], n_boot: int = 2000, seed: int = 0) -> list[float]:
    ids = list(per_q)
    means = np.array([np.mean(per_q[i]) for i in ids])
    rng = np.random.default_rng(seed)
    boots = [means[rng.integers(0, len(ids), len(ids))].mean() for _ in range(n_boot)]
    return [float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))]


def summarize(rows: list[dict], repeats: int) -> dict:
    groups = defaultdict(list)
    for r in rows:
        m = r.get("model", "?")
        groups[(m, r["system"], r["category"])].append(r)
        groups[(m, r["system"], "ALL")].append(r)
    table = []
    for (m, s, c), rs in sorted(groups.items()):
        per_q_ts, per_q_ex = defaultdict(list), defaultdict(list)
        for r in rs:
            per_q_ts[r["id"]].append(float(r["ts"]))
            per_q_ex[r["id"]].append(float(r["ex"]))
        n = len(rs)
        ts_acc = sum(r["ts"] for r in rs) / n
        stable = sum(1 for v in per_q_ts.values() if len(set(v)) == 1) / len(per_q_ts)
        table.append({
            "model": m, "provider": rs[0].get("provider", "?"),
            "system": s, "category": c, "questions": len(per_q_ts), "runs": n,
            "ex_accuracy": round(sum(r["ex"] for r in rs) / n, 4),
            "ts_accuracy": round(ts_acc, 4),
            "ts_lenient_accuracy": round(sum(r.get("ts_lenient", r["ts"]) for r in rs) / n, 4),
            "ts_ci95_cluster_bootstrap": [round(x, 4) for x in _cluster_bootstrap(per_q_ts)],
            "ts_ci95_wilson": [round(x, 4) for x in wilson_ci(sum(r["ts"] for r in rs), n)],
            "ex_minus_ts": round(sum(r["ex"] and not r["ts"] for r in rs) / n, 4),
            "ves": round(sum(r.get("ves_reward", 0.0) for r in rs) / n, 4),
            "answer_stability": round(stable, 4),
            "avg_latency_s": round(sum(r["latency_s"] for r in rs) / n, 2),
            "avg_llm_calls": round(sum(r.get("calls", 0) for r in rs) / n, 2),
            "avg_sql_executions": round(sum(r.get("executions", 0) for r in rs) / n, 2),
            "avg_input_tokens": round(sum(r["usage"].get("input_tokens", 0) for r in rs) / n),
            "avg_output_tokens": round(sum(r["usage"].get("output_tokens", 0) for r in rs) / n),
        })
    return {"experiment": "C_text2sql", "created_at": datetime.now().isoformat(timespec="seconds"),
            "repeats": repeats, "variants": VARIANTS, "models": sorted({r.get("model", "?") for r in rows}),
            "providers": sorted({r.get("provider", "?") for r in rows}), "summary": table, "items": rows}
