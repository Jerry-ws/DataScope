"""Aggregate-only report of the one-time final run on the sealed test set (no question text or SQL is printed).

    python -m datascope final-report     # -> reports/final_results.json

Primary comparisons (pre-registered): agent vs zero_shot, agent_rag vs agent; exact McNemar, Holm-corrected.
"""
from __future__ import annotations

import json
from datetime import datetime

from scipy.stats import binomtest

from ..config import get_settings
from .text2sql_eval import load_checkpoint

PRIMARY = [("agent", "zero_shot"), ("agent_rag", "agent")]
EXPLORATORY = [("agent_rag", "zero_shot")]


def mcnemar(rows: list[dict], a: str, b: str) -> dict:
    ra = {r["id"]: bool(r["ts"]) for r in rows if r["system"] == a}
    rb = {r["id"]: bool(r["ts"]) for r in rows if r["system"] == b}
    ids = sorted(set(ra) & set(rb))
    a_only = sum(ra[i] and not rb[i] for i in ids)
    b_only = sum(rb[i] and not ra[i] for i in ids)
    n = a_only + b_only
    p = binomtest(a_only, n, 0.5).pvalue if n else 1.0
    return {"a": a, "b": b, "n_pairs": len(ids), "a_right_b_wrong": a_only, "b_right_a_wrong": b_only,
            "diff_pp": round(100 * (sum(ra[i] for i in ids) - sum(rb[i] for i in ids)) / len(ids), 1),
            "p_exact": round(float(p), 4)}


def holm(tests: list[dict]) -> list[dict]:
    order = sorted(range(len(tests)), key=lambda i: tests[i]["p_exact"])
    m, running = len(tests), 0.0
    for rank, i in enumerate(order):
        running = float(max(running, min(1.0, (m - rank) * tests[i]["p_exact"])))
        tests[i]["p_holm"] = round(running, 4)
        tests[i]["significant_0.05"] = bool(running < 0.05)
    return tests


def final_report(tag: str = "final") -> dict:
    s = get_settings()
    rows = load_checkpoint(s.reports_dir / f"bench_C_progress_{tag}.jsonl")
    systems = sorted({r["system"] for r in rows})
    main = s.reports_dir / "bench_C_final_main.json"     # copy of the main final run's result file
    summary = json.loads((main if main.exists() else s.reports_dir / "bench_C_latest.json")
                         .read_text(encoding="utf-8"))["summary"]
    overall = {x["system"]: {k: x[k] for k in ("questions", "ts_accuracy", "ts_ci95_wilson", "ts_ci95_cluster_bootstrap",
                                                 "ex_accuracy", "ts_lenient_accuracy", "ves", "avg_latency_s",
                                                 "avg_llm_calls", "avg_input_tokens", "avg_output_tokens")}
               for x in summary if x["category"] == "ALL"}
    by_cat: dict[str, dict[str, str]] = {}
    for r in rows:
        c = by_cat.setdefault(r["category"], {})
        k, n = map(int, c.get(r["system"], "0/0").split("/"))
        c[r["system"]] = f"{k + bool(r['ts'])}/{n + 1}"
    agent_rows = {sy: [r for r in rows if r["system"] == sy] for sy in ("agent", "agent_rag")}

    def rate(rs, pred):
        return round(sum(1 for r in rs if pred(r)) / len(rs), 3) if rs else None
    tc = lambda r, t: (r.get("tool_counts") or {}).get(t, 0)    # noqa: E731
    behaviour = {sy: {"fallback_used": rate(rs, lambda r: r.get("fallback_used")),
                      "errors": rate(rs, lambda r: r.get("error")),
                      "used_search_docs": rate(rs, lambda r: tc(r, "search_docs") > 0),
                      "used_search_examples": rate(rs, lambda r: tc(r, "search_examples") > 0),
                      "avg_citations": round(sum(len(r.get("citations") or []) for r in rs) / len(rs), 2) if rs else None}
                 for sy, rs in agent_rows.items()}
    out = {"generated_at": datetime.now().isoformat(timespec="seconds"), "tag": tag, "systems": systems,
           "rows": len(rows), "overall": overall, "by_category_ts": dict(sorted(by_cat.items())),
           "primary_comparisons": holm([mcnemar(rows, a, b) for a, b in PRIMARY]),
           "exploratory_comparisons": [mcnemar(rows, a, b) for a, b in EXPLORATORY],
           "agent_behaviour": behaviour,
           "zero_shot_errors": rate([r for r in rows if r["system"] == "zero_shot"], lambda r: r.get("error"))}
    bf = load_checkpoint(s.reports_dir / "bench_C_progress_final-backfill.jsonl")
    if bf:
        from ..engine.stats import wilson_ci
        k, n = sum(bool(r["ts"]) for r in bf), len(bf)
        lo, hi = wilson_ci(k, n)
        cats: dict[str, str] = {}
        for r in bf:
            kk, nn = map(int, cats.get(r["category"], "0/0").split("/"))
            cats[r["category"]] = f"{kk + bool(r['ts'])}/{nn + 1}"
        out["exploratory_backfill"] = {
            "system": "zero_shot_rag",
            "label": ("pre-frozen at freeze time (2026-11-30 10:40), dropped earlier for quota, backfilled post-hoc on "
                      "2026-11-30 with unchanged frozen hashes; exploratory, not in the Holm primary family"),
            "questions": n, "ts_accuracy": round(k / n, 4), "ts_ci95_wilson": [round(lo, 4), round(hi, 4)] if lo is not None else None,
            "ex_accuracy": round(sum(bool(r["ex"]) for r in bf) / n, 4),
            "avg_latency_s": round(sum(r.get("latency_s", 0) for r in bf) / n, 2),
            "avg_input_tokens": round(sum((r.get("usage") or {}).get("input_tokens", 0) for r in bf) / n),
            "errors": rate(bf, lambda r: r.get("error")),
            "by_category_ts": dict(sorted(cats.items())),
            "vs_zero_shot_uncorrected": mcnemar(rows + bf, "zero_shot_rag", "zero_shot"),
        }
    (s.reports_dir / "final_results.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out
