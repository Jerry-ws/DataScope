"""Persist experiment results and render them as one Markdown report."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path


def save(reports_dir: Path, key: str, result: dict) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    p = reports_dir / f"bench_{key}_{stamp}.json"
    text = json.dumps(result, indent=2, default=str)
    p.write_text(text, encoding="utf-8")
    (reports_dir / f"bench_{key}_latest.json").write_text(text, encoding="utf-8")
    return p


def latest(reports_dir: Path, key: str) -> dict | None:
    p = reports_dir / f"bench_{key}_latest.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _table(headers, rows) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join("" if v is None else str(v) for v in r) + " |" for r in rows]
    return "\n".join(out)


def render(reports_dir: Path) -> str:
    md = [f"# DataScope experiment report\n\nGenerated {datetime.now():%Y-%m-%d %H:%M}.\n"]
    a = latest(reports_dir, "A")
    if a:
        md.append("## Experiment A - engine performance\n")
        m = a["machine"]
        md.append(f"Machine: {m['cpu_count']} logical CPUs, {m['ram_gb']} GB RAM, {m['platform']}, "
                  f"versions {m.get('versions', {})}. Thread budget {a.get('threads')} for every engine. "
                  f"Fresh process per cell; load and query timed separately; cold = first query, warm = median "
                  f"(IQR) of {a['repeats']} further runs. Memory = peak RSS (5 ms polling) above baseline.\n")
        for n, info in (a.get("datasets") or {}).items():
            desc_ds = (f"**replicated** x{info.get('copies')} - {info.get('warning', '')}" if info.get("replicated")
                       else f"{info.get('distinct_rows', 0):,} distinct rows")
            md.append(f"- dataset {int(n):,} rows: {info.get('source')} data, {desc_ds}\n")
        for q, desc in a["queries"].items():
            rows = [(f"{r['rows']:,}", r["engine"], r.get("load_s", "-"), r.get("cold_query_s", "-"),
                     r.get("warm_median_s", "-"), r.get("warm_iqr_s", "-"), r.get("peak_rss_mb", "-"),
                     {True: "yes", False: "NO", None: "-"}[r.get("consistent")], r.get("error", ""))
                    for r in a["results"] if r["query"] == q]
            md.append(f"**{q}** - {desc}\n\n" + _table(["rows", "engine", "load s", "cold s", "warm median s", "warm IQR",
                                                        "peak RSS MB", "same result", "error"], rows) + "\n")
    b = latest(reports_dir, "B")
    if b:
        md.append(f"## Experiment B - SQL optimisation ({b['rows']:,} rows, DuckDB threads={b['threads']})\n")
        for sec in b["sections"]:
            md.append(f"### {sec['id']} {sec['title']}\n\n{sec.get('note', '')}\n")
            if "sizes_mb" in sec:
                md.append("File sizes: " + ", ".join(f"{k} {v} MB" for k, v in sec["sizes_mb"].items()) + "\n")
            md.append(_table(["query", "variant", "median ms", "row groups read", "files read", "data read",
                              "consistent"],
                             [(r["query"], r["variant"], r["median_ms"], r.get("row_groups_scanned", ""),
                               r.get("files_scanned", ""), r.get("data_read", ""), r.get("consistent", ""))
                              for r in sec["rows"]]) + "\n")
    c = latest(reports_dir, "C")
    if c:
        md.append(f"## Experiment C - Text-to-SQL ablation ({c['repeats']} runs per question)\n")
        md.append("TS = test-suite accuracy over database variants " + ", ".join(c["variants"]) +
                  "; EX = single-DB execution accuracy; CI = cluster bootstrap over questions.\n")
        rows = [r for r in c["summary"] if r["category"] == "ALL"]
        md.append(f"Provider(s): {', '.join(c.get('providers', []))}; model(s): {', '.join(c.get('models', []))}.\n")
        md.append(_table(["model", "system", "TS (primary)", "95% CI", "TS lenient (post-hoc)", "EX", "EX-TS", "VES",
                          "stability", "latency s", "LLM calls", "SQL runs", "in tok", "out tok"],
                         [(r.get("model", "?"), r["system"], f"{r['ts_accuracy']:.1%}",
                           f"[{r['ts_ci95_cluster_bootstrap'][0]:.1%}, {r['ts_ci95_cluster_bootstrap'][1]:.1%}]",
                           f"{r.get('ts_lenient_accuracy', r['ts_accuracy']):.1%}", f"{r['ex_accuracy']:.1%}", f"{r['ex_minus_ts']:.1%}", r["ves"], r["answer_stability"],
                           r["avg_latency_s"], r["avg_llm_calls"], r["avg_sql_executions"], r["avg_input_tokens"],
                           r["avg_output_tokens"]) for r in rows]) + "\n")
        md.append(_table(["model", "system", "category", "questions", "TS", "Wilson 95% CI", "EX"],
                         [(r.get("model", "?"), r["system"], r["category"], r["questions"], f"{r['ts_accuracy']:.1%}",
                           f"[{r['ts_ci95_wilson'][0]:.1%}, {r['ts_ci95_wilson'][1]:.1%}]", f"{r['ex_accuracy']:.1%}")
                          for r in c["summary"] if r["category"] != "ALL"]) + "\n")
    fr_path = reports_dir / "final_results.json"
    if fr_path.exists():
        fr = json.loads(fr_path.read_text(encoding="utf-8"))
        md.append("### Sealed test - pre-registered comparisons (exact McNemar, Holm)\n")
        md.append(_table(["A vs B", "diff pp", "A right / B wrong", "B right / A wrong", "p", "Holm p"],
                         [(f"{t['a']} vs {t['b']}", t["diff_pp"], t["a_right_b_wrong"], t["b_right_a_wrong"],
                           t["p_exact"], t.get("p_holm", "")) for t in fr.get("primary_comparisons", [])]) + "\n")
        bf = fr.get("exploratory_backfill")
        if bf:
            t = bf["vs_zero_shot_uncorrected"]
            lo, hi = bf["ts_ci95_wilson"]
            md.append(f"**Exploratory, post-hoc backfill:** {bf['system']} TS {bf['ts_accuracy']:.1%} (Wilson {lo:.1%}-"
                      f"{hi:.1%}, {bf['questions']} q); vs zero_shot {t['diff_pp']:+} pp, {t['a_right_b_wrong']}:"
                      f"{t['b_right_a_wrong']}, exact McNemar p = {t['p_exact']} (uncorrected). _{bf['label']}._\n")
    nab = latest(reports_dir, "NAB")
    if nab:
        md.append("## Anomaly detector validation - NAB nyc_taxi\n")
        md.append(_table(["FDR q", "recall", "windows", "precision", "events", "F1"],
                         [(x["fdr_q"], x["recall"], f"{x['windows_detected']}/{x['windows']}", x["precision"],
                           f"{x['true_events']}/{x['events']}", x["f1"]) for x in nab["results"]]) + "\n")
        md.append(f"_{nab['caveat']}_\n")
        if nab.get("preregistration"):
            md.append(f"_Parameters: {nab['preregistration']}_\n")
    an_ = latest(reports_dir, "ANALYST")
    if an_:
        lo, hi = an_["accuracy_ci95_wilson"]
        md.append(f"## AI Analyst - closed-form answers and numeric grounding ({an_.get('provider')}: {an_.get('model')})\n")
        md.append(f"Accuracy {an_['accuracy']:.1%} (95% Wilson CI {lo:.1%}-{hi:.1%}, {an_['runs']} runs); mean share of "
                  f"report numbers traceable to a tool result: {an_['mean_grounded_share']}; fully grounded reports: "
                  f"{an_['fully_grounded_reports']}/{an_['runs']}.\n")
    d = latest(reports_dir, "D")
    if d:
        md.append("## Experiment D - data-science analyses\n")
        for an in d["analyses"]:
            if an.get("status") == "unavailable":
                md.append(f"### {an['title']}\n\n_Not run: {an['conclusion']}_\n")
                continue
            md.append(f"### {an['title']}\n\nData: **{an.get('data_source', '?')}**\n\n**Question.** {an['question']}"
                      f"\n\n**Method.** {an['method']}\n\n**Findings.**\n")
            md += [f"- {f}" for f in an["findings"]]
            md.append(f"\n**Conclusion.** {an['conclusion']}\n")
            md += [f"> {c}\n" for c in an.get("caveats", [])]
            if an.get("primary_specification"):
                md.append(f"**Primary specification.** {an['primary_specification']}\n")
            if an.get("specifications"):
                sp = an["specifications"]
                cols = [k for k in sp[0] if not isinstance(sp[0][k], (list, dict)) and k != "primary"]
                lists = [k for k in sp[0] if isinstance(sp[0][k], list)]
                md.append("**All specifications run:**\n\n" + _table(
                    ["primary", *cols, *lists],
                    [["*" if x.get("primary") else "", *[x.get(k) if not isinstance(x.get(k), float) else round(x.get(k), 4)
                                                          for k in cols], *[x.get(k) for k in lists]] for x in sp]) + "\n")
            if an.get("ground_truth"):
                md.append(f"Ground-truth check (synthetic data): `{json.dumps(an['ground_truth'])}`\n")
            md.append("```sql\n" + an["sql"][0] + "\n```\n")
    return "\n".join(md)
