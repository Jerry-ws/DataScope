"""Command line entry point:  python -m datascope <command> ...

Note: DuckDB allows one writing process per database file. Stop the web server
before running commands that write (etl, bench-*), or trigger them from the UI.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import json
import os
import sys
from datetime import date


def _wh():
    from .db import Warehouse
    return Warehouse()


def cmd_generate(a):
    from .config import get_settings
    from .ingest.synthetic import generate
    r = generate(get_settings().raw_dir, a.start, a.months, a.rows, a.seed)
    print(json.dumps(r["files"], indent=2))


def cmd_download(a):
    from .config import get_settings
    from .ingest import sources
    s = get_settings()
    months = [m.strip() for m in a.months.split(",") if m.strip()]

    def prog(done, total):
        if total:
            print(f"\r  {done / 2**20:7.1f} / {total / 2**20:.1f} MB", end="", flush=True)
    print(json.dumps(sources.download_tlc(s.raw_dir, months, prog), indent=2))
    first = date.fromisoformat(min(months) + "-01")
    y, m = map(int, max(months).split("-"))
    last = date(y + (m == 12), m % 12 + 1, 1)
    from datetime import timedelta
    print("weather ->", sources.download_weather(s.raw_dir, first, last - timedelta(days=1)))
    gt = s.raw_dir / "ground_truth.json"
    if gt.exists():  # real data now: synthetic ground truth no longer applies
        gt.unlink()


def cmd_etl(a):
    from .etl.pipeline import Pipeline
    print(json.dumps(Pipeline(_wh()).run(force=a.force), indent=2))


def cmd_analyze(a):
    from .engine.analyses import ANALYSES, run_analysis
    from .report import save
    wh = _wh()
    names = [a.name] if a.name else list(ANALYSES)
    res = []
    for n in names:
        r = run_analysis(wh, n)
        res.append(r)
        print(f"\n== {r['title']} ({r['elapsed_s']}s)")
        for f in r["findings"]:
            print("  -", f)
        print("  =>", r["conclusion"])
        if r.get("ground_truth"):
            print("  ground truth:", r["ground_truth"])
    if not a.name:
        save(wh.settings.reports_dir, "D", {"experiment": "D_analyses", "analyses": res})


def cmd_bench_a(a):
    from .bench import perf
    from .report import save
    wh = _wh()
    sizes = [int(x) for x in a.sizes.split(",")]
    r = perf.run(wh, sizes, a.engines.split(",") if a.engines else None, None, a.repeats, a.threads)
    print("saved", save(wh.settings.reports_dir, "A", r))


def cmd_bench_b(a):
    from .bench import optimize
    from .report import save
    wh = _wh()
    r = optimize.run(wh, a.rows, a.repeats)
    print("saved", save(wh.settings.reports_dir, "B", r))


def cmd_bench_c(a):
    from .bench import text2sql_eval
    from .report import save
    wh = _wh()
    from .agent.llm import provider_name
    models = a.models.split(",") if a.models else None
    if a.estimate:
        qfile = Path(a.questions) if a.questions else text2sql_eval.QUESTIONS
        n_q = len([q for q in text2sql_eval.load_questions(qfile) if not a.ids or q["id"] in a.ids.split(",")][:a.limit])
        est = text2sql_eval.estimate_calls(a.systems.split(","), n_q, a.repeats, len(models or [1]))
        rpd = int(os.environ.get("LLM_RPD", "0") or 0)
        print(json.dumps(est, indent=2))
        if rpd:
            print(f"at {rpd} requests/day: about {est['total'] / rpd:.1f} days (resume from the checkpoint each day)")
        # recommended order when the daily quota is the bottleneck (each stage reuses the previous checkpoint)
        all_sys = ["zero_shot", "self_correct", "schema_linking", "values", "exec_feedback", "exec_retries", "agent"]
        head = ["zero_shot", "exec_feedback", "agent"]
        stages = [("P1 headline: 1 model x {zero_shot, exec_feedback, agent} x 1 repeat", head, 1, 1),
                  ("P2 full 7-step ablation, 1 repeat (adds the other 4 systems)", [s for s in all_sys if s not in head], 1, 1),
                  ("P3 repeats = 3 for all 7 systems (adds repeats 2-3)", all_sys, 2, 1),
                  ("P4 second model (e.g. Flash vs Flash-Lite), 7 systems x 3 repeats", all_sys, 3, 1)]
        print()
        print("Recommended stages (same --tag so each resumes the checkpoint):")
        for name, syss, reps, nm in stages:
            n = text2sql_eval.estimate_calls(syss, n_q, reps, nm)["total"]
            days = f", ~{n / rpd:.1f} days at {rpd}/day" if rpd else " (set LLM_RPD to see days)"
            print(f"  {name}: ~{n} requests{days}")
        return
    ckpt = wh.settings.reports_dir / f"bench_C_progress_{a.tag or provider_name()}.jsonl"
    if a.fresh and ckpt.exists():
        ckpt.unlink()
    item_log = (lambda m: print(m) if m.startswith("[bench C]") else None) if a.quiet_items else print
    r = text2sql_eval.run_eval(wh, tuple(a.systems.split(",")), a.ids.split(",") if a.ids else None,
                               a.repeats, a.workers, log=item_log, models=models, limit=a.limit, checkpoint=ckpt,
                               questions=Path(a.questions) if a.questions else text2sql_eval.QUESTIONS)
    for row in r["summary"]:
        if row["category"] == "ALL":
            lo, hi = row["ts_ci95_cluster_bootstrap"]
            print(f"{row['model'][:28]:28} {row['system']:15} TS {row['ts_accuracy']:.1%} [{lo:.1%}, {hi:.1%}]  "
                  f"EX {row['ex_accuracy']:.1%}  VES {row['ves']:.3f}  {row['avg_latency_s']}s  "
                  f"{row['avg_input_tokens']} in-tok")
    print("checkpoint:", ckpt)
    print("saved", save(wh.settings.reports_dir, "C", r))


def cmd_rescore_c(a):
    from .bench import text2sql_eval
    from .report import save
    wh = _wh()
    ckpt = wh.settings.reports_dir / f"bench_C_progress_{a.tag}.jsonl"
    r = text2sql_eval.rescore(wh, ckpt, questions=Path(a.questions) if a.questions else text2sql_eval.QUESTIONS)
    for row in r["summary"]:
        if row["category"] == "ALL":
            print(f"{row['model'][:28]:28} {row['system']:15} TS strict {row['ts_accuracy']:.1%}  "
                  f"TS lenient {row['ts_lenient_accuracy']:.1%}")
    print("saved", save(wh.settings.reports_dir, "C", r))


def cmd_validate_gold(a):
    from .bench.text2sql_eval import validate_gold
    from .bench.text2sql_eval import QUESTIONS
    rep = validate_gold(_wh(), Path(a.questions) if a.questions else QUESTIONS)
    bad = [r for r in rep if not r["ok"]]
    for r in rep:
        if a.quiet and r["ok"]:
            continue
        print(f"{r['id']:5} {'ok ' if r['ok'] else 'BAD'} {r.get('review_status', ''):15} "
              + ("(issue details hidden)" if a.quiet else '; '.join(r['issues'])))
    print(f"{len(rep) - len(bad)}/{len(rep)} gold queries pass the automatic checks")


def cmd_nab(a):
    from .bench import nab
    from .config import get_settings
    from .report import save
    s = get_settings()
    r = nab.run(s.data_dir / "nab")
    for x in r["results"]:
        print(f"FDR q={x['fdr_q']}: recall {x['recall']} ({x['windows_detected']}/{x['windows']} windows), "
              f"precision {x['precision']} ({x['true_events']}/{x['events']} events), F1 {x['f1']}")
    print(r["caveat"])
    print("saved", save(s.reports_dir, "NAB", r))


def cmd_llm_models(a):
    from .agent import llm
    p = llm.provider_name()
    print("provider:", p, "| key configured:", llm.llm_available())
    if p == "gemini":
        m = llm.get_llm()
        names = llm.gemini_models(m.client)
        print("default (LLM_MODEL or auto):", m.model)
        print("auto pick flash:", llm.pick_gemini_model(names), "| flash-lite:", llm.pick_gemini_model(names, lite=True))
        for n in names:
            print("  ", n)
    else:
        print("model:", os.environ.get("LLM_MODEL") or os.environ.get("DATASCOPE_MODEL") or llm.ANTHROPIC_DEFAULT_MODEL)


def cmd_rag_build(a):
    from .agent.rag import KnowledgeBase
    wh = _wh()
    kb = KnowledgeBase.build(wh)
    path = wh.settings.data_dir / "rag" / "kb.json"
    h = kb.save(path)
    by = {}
    for c in kb.chunks:
        by[c["source"]] = by.get(c["source"], 0) + 1
    print(f"knowledge base: {len(kb.chunks)} chunks {by}, {len(kb.examples)} dev examples -> {path}")
    print("sha256", h)


def cmd_rag_eval(a):
    """Offline retrieval quality on the DEV questions (no LLM): Recall@k and MRR of automatically labelled facts."""
    from .agent.rag import KnowledgeBase, evaluate_retrieval
    from .bench.text2sql_eval import load_questions
    from .report import save
    wh = _wh()
    kb = KnowledgeBase.default(wh)
    r = evaluate_retrieval(kb, load_questions())
    print({k: v for k, v in r.items() if k != "per_question"})
    print("saved", save(wh.settings.reports_dir, "RAG", r))


def cmd_run_plan(a):
    from .bench.runner import run
    raise SystemExit(run(a.plan, a.wait_first))


def cmd_dev_review(a):
    from .bench.protocol import dev_review
    print(json.dumps(dev_review(a.tag), indent=2))


def cmd_final_report(a):
    from .bench.final_report import final_report
    print(json.dumps(final_report(), indent=2))


def cmd_freeze(a):
    from .bench.protocol import freeze
    print(json.dumps(freeze(), indent=2))


def cmd_report(a):
    from .config import get_settings
    from .report import render
    s = get_settings()
    md = render(s.reports_dir)
    out = s.reports_dir / "REPORT.md"
    out.write_text(md, encoding="utf-8")
    print(out)


def cmd_ask(a):
    from .agent.analyst import AnalystAgent
    r = AnalystAgent(_wh()).run(a.question)
    for st in r.steps:
        if st["type"] == "tool":
            print(f"[{st['tool']}] {json.dumps(st['input'], ensure_ascii=False)[:300]}")
            if st.get("error"):
                print("   error:", st["error"])
    print("\n" + (r.answer or r.error or ""))
    if r.final_sql:
        print("\nSQL:\n" + r.final_sql)


def cmd_serve(a):
    import uvicorn
    uvicorn.run("datascope.api:app", host=a.host, port=a.port, reload=False)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="datascope")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("generate", help="write synthetic TLC-format raw data")
    p.add_argument("--start", default="2024-01")
    p.add_argument("--months", type=int, default=3)
    p.add_argument("--rows", type=int, default=1_000_000, help="trips per (30.4-day) month")
    p.add_argument("--seed", type=int, default=42)
    p.set_defaults(fn=cmd_generate)

    p = sub.add_parser("download-nyc", help="download real NYC TLC yellow taxi months + weather")
    p.add_argument("--months", required=True, help="comma list, e.g. 2024-01,2024-02,2024-03")
    p.set_defaults(fn=cmd_download)

    p = sub.add_parser("etl", help="run the incremental cleaning pipeline")
    p.add_argument("--force", action="store_true", help="reprocess all files")
    p.set_defaults(fn=cmd_etl)

    p = sub.add_parser("analyze", help="experiment D analyses")
    p.add_argument("--name")
    p.set_defaults(fn=cmd_analyze)

    p = sub.add_parser("bench-a", help="experiment A: pandas / polars / duckdb / postgres")
    p.add_argument("--sizes", default="1000000,10000000")
    p.add_argument("--engines")
    p.add_argument("--repeats", type=int, default=5)
    p.add_argument("--threads", type=int, help="thread budget for every engine (default: all cores)")
    p.set_defaults(fn=cmd_bench_a)

    p = sub.add_parser("bench-b", help="experiment B: SQL optimisation")
    p.add_argument("--rows", type=int, default=10_000_000)
    p.add_argument("--repeats", type=int, default=5)
    p.set_defaults(fn=cmd_bench_b)

    p = sub.add_parser("bench-c", help="experiment C: Text-to-SQL ablation (calls the configured LLM: Gemini or Claude)")
    p.add_argument("--systems", default="zero_shot,self_correct,schema_linking,values,exec_feedback,exec_retries,agent")
    p.add_argument("--ids")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--workers", type=int, help="parallel runs (default LLM_CONCURRENCY; Gemini 1, Claude 4)")
    p.add_argument("--models", help="comma list of model ids to compare, e.g. two Gemini Flash variants")
    p.add_argument("--limit", type=int, help="only the first N questions (quota check)")
    p.add_argument("--tag", help="checkpoint name (default: provider)")
    p.add_argument("--fresh", action="store_true", help="discard the checkpoint and start over")
    p.add_argument("--estimate", action="store_true", help="only print the estimated number of LLM requests")
    p.add_argument("--questions", help="question file (default: the dev set datascope/bench/questions.yaml)")
    p.add_argument("--quiet-items", action="store_true", help="no per-question log lines (sealed test sets)")
    p.set_defaults(fn=cmd_bench_c)

    p = sub.add_parser("validate-gold", help="automatic checks on the Text-to-SQL gold queries")
    p.add_argument("--questions")
    p.add_argument("--quiet", action="store_true", help="print only counts (for sealed test sets)")
    p.set_defaults(fn=cmd_validate_gold)

    p = sub.add_parser("rescore-c", help="re-evaluate stored Text-to-SQL predictions (no LLM calls)")
    p.add_argument("--tag", required=True)
    p.add_argument("--questions")
    p.set_defaults(fn=cmd_rescore_c)

    sub.add_parser("nab", help="validate the anomaly detector on NAB nyc_taxi (downloads ~0.3 MB)").set_defaults(fn=cmd_nab)

    sub.add_parser("llm-models", help="show the LLM provider and the models available to your key").set_defaults(
        fn=cmd_llm_models)

    sub.add_parser("rag-build", help="build the RAG knowledge base (docs, value catalog, DEV examples)").set_defaults(
        fn=cmd_rag_build)
    sub.add_parser("rag-eval", help="offline retrieval Recall@k / MRR on the DEV questions").set_defaults(fn=cmd_rag_eval)

    p = sub.add_parser("run-plan", help="unattended multi-day LLM evaluation that waits out daily quota limits")
    p.add_argument("--plan", choices=["dev", "final", "final-backfill"], required=True)
    p.add_argument("--wait-first", action="store_true", help="check the quota with one probe request before starting")
    p.set_defaults(fn=cmd_run_plan)
    p = sub.add_parser("dev-review", help="pre-final checks on DEV runs: difficulty ceiling + agent_rag protocol")
    p.add_argument("--tag", default="dev-v2")
    p.set_defaults(fn=cmd_dev_review)
    sub.add_parser("final-report", help="aggregate-only results of the sealed final run (McNemar + Holm)").set_defaults(
        fn=cmd_final_report)
    sub.add_parser("freeze", help="record sha256 of the evaluated systems + KB before the final run").set_defaults(
        fn=cmd_freeze)

    sub.add_parser("report", help="render REPORT.md from the latest results").set_defaults(fn=cmd_report)

    p = sub.add_parser("ask", help="ask the AI analyst a question")
    p.add_argument("question")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("serve", help="start the web workspace")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(fn=cmd_serve)

    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
