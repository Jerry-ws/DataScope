"""Text-to-SQL system variants for the step-wise ablation in Experiment C.

Each step adds one ingredient, so the accuracy difference between neighbours isolates it
(the decomposition used by DIN-SQL, Pourreza & Rafiei 2023, and CHESS, Talaei et al. 2024):

    zero_shot          full schema + data dictionary -> SQL                        (1 call)
    self_correct       + the model reviews its own SQL WITHOUT executing it        (2 calls)
    schema_linking     model first selects relevant tables/columns, then writes SQL on the pruned schema
    values             + sample / distinct values for the linked columns
    exec_feedback      + execute; on error or empty result, revise once with the feedback
    exec_retries       + up to 3 revisions
    agent              full tool-using analyst agent (explores, runs, tests, submits)

All systems share the same model, data dictionary and prompt style.
"""
from __future__ import annotations

import json
import re
import time

from ..db import Warehouse
from ..sql_workspace import QueryError, run_query
from . import llm
from .analyst import DATA_DICTIONARY, AnalystAgent, extract_sql

SQL_ONLY = "Reply with only the SQL in one ```sql code block."


class Tracker:
    def __init__(self):
        self.usage = llm.empty_usage()
        self.calls = 0
        self.executions = 0


def _ask(model, tr: Tracker, system: str, user: str, max_tokens: int = 8000) -> str:
    r = model.complete(system, user, max_tokens)
    tr.calls += 1
    llm.add_usage(tr.usage, r.usage)
    return "" if r.stop == "refusal" else r.text


def _schema(wh: Warehouse, keep: dict[str, list[str]] | None = None) -> str:
    lines = []
    for t in wh.catalog():
        if t["meta"] or (keep is not None and t["name"] not in keep):
            continue
        cols = [c for c in t["columns"] if keep is None or not keep[t["name"]] or c["name"] in keep[t["name"]]]
        lines.append(f"{t['name']}(" + ", ".join(f"{c['name']} {c['type']}" for c in cols) + ")")
    return "\n".join(lines)


def _values(wh: Warehouse, keep: dict[str, list[str]]) -> str:
    """Distinct values for low-cardinality columns, min/max for the rest (from a sample)."""
    out = []
    for table, cols in keep.items():
        for c in cols[:25]:
            try:
                r = run_query(wh, f'SELECT approx_count_distinct("{c}"), min("{c}"), max("{c}") '
                                  f'FROM (SELECT "{c}" FROM "{table}" USING SAMPLE 100000 ROWS)', record=False)
                nd, lo, hi = r.rows[0]
                if nd is not None and nd <= 12:
                    d = run_query(wh, f'SELECT DISTINCT "{c}" FROM "{table}" USING SAMPLE 100000 ROWS LIMIT 12',
                                  record=False)
                    out.append(f"{table}.{c}: values {sorted(str(x[0]) for x in d.rows)}")
                else:
                    out.append(f"{table}.{c}: ~{nd} distinct, range {lo} .. {hi}")
            except QueryError:
                continue
    return "\n".join(out)


def _link(wh, client, tr, question) -> dict[str, list[str]]:
    system = (f"{DATA_DICTIONARY}\nSchema:\n{_schema(wh)}\n\nSelect the tables and columns needed to answer the "
              "question. Reply with JSON only: {\"table\": [\"col\", ...], ...}. Include join keys. Be generous: "
              "a missing column is worse than an extra one.")
    text = _ask(client, tr, system, question, 2000)
    m = re.search(r"\{.*\}", text, re.S)
    try:
        sel = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        sel = {}
    valid = {t["name"]: {c["name"] for c in t["columns"]} for t in wh.catalog() if not t["meta"]}
    keep = {t: [c for c in cols if c in valid[t]] for t, cols in sel.items() if t in valid and isinstance(cols, list)}
    return keep or {t: [] for t in valid}     # fall back to the full schema


def _generate(wh, client, tr, question, schema_text, values_text="") -> str:
    system = (f"You translate questions into a single DuckDB SQL query.\n{DATA_DICTIONARY}\nSchema:\n{schema_text}"
              + (f"\n\nColumn values:\n{values_text}" if values_text else "") + f"\n\n{SQL_ONLY}")
    return extract_sql(_ask(client, tr, system, question))


def _revise(wh, client, tr, question, schema_text, values_text, sql, feedback) -> str:
    system = (f"You fix DuckDB SQL queries.\n{DATA_DICTIONARY}\nSchema:\n{schema_text}"
              + (f"\n\nColumn values:\n{values_text}" if values_text else "") + f"\n\n{SQL_ONLY}")
    user = f"Question: {question}\n\nCurrent SQL:\n```sql\n{sql}\n```\n\n{feedback}\n\nReturn the corrected SQL."
    return extract_sql(_ask(client, tr, system, user))


def _execute_feedback(wh, tr, sql) -> str | None:
    """None when the query ran and returned rows; otherwise a feedback message."""
    tr.executions += 1
    try:
        r = run_query(wh, sql, source="bench", max_rows=20, record=False)
    except QueryError as e:
        return f"Executing it failed with: {str(e)[:500]}"
    if r.row_count == 0:
        return "It ran but returned no rows. Check filters, value spellings and join conditions."
    if all(v is None for row in r.rows for v in row):
        return f"It returned only NULLs:\n{r.preview_text(5)}\nCheck the logic."
    return None


_KB = None


def _kb(wh):
    global _KB
    if _KB is None:
        from .rag import KnowledgeBase
        _KB = KnowledgeBase.default(wh)
    return _KB


def predict(system: str, wh: Warehouse, question: str, client) -> dict:
    """`client` is an LLM object from llm.get_llm() (name kept for call-site compatibility)."""
    tr = Tracker()
    t0 = time.perf_counter()
    sql, error = "", None
    try:
        if system in ("agent", "agent_rag"):
            res = AnalystAgent(wh, model=client, rag=_kb(wh) if system == "agent_rag" else None).run(question)
            return {"sql": res.final_sql, "fallback_used": res.fallback_used,
                    "usage": res.usage, "calls": len([s for s in res.steps if s["type"] == "tool"]),
                    "executions": sum(1 for s in res.steps if s.get("tool") == "run_sql"), "error": res.error,
                    "citations": res.citations,
                    "tool_counts": {t: sum(1 for st in res.steps if st.get("tool") == t)
                                    for t in sorted({st.get("tool") for st in res.steps if st.get("tool")})},
                    "latency_s": round(time.perf_counter() - t0, 2)}
        full = _schema(wh)
        if system == "zero_shot_rag":     # retrieval injected once, no agent loop
            from .rag import format_docs, format_examples
            kb = _kb(wh)
            docs, ex = kb.search_docs(question, k=5), kb.search_examples(question, k=3, exclude_question=question)
            ctx = f"Relevant documentation:\n{format_docs(docs)}\n\nSimilar solved questions:\n{format_examples(ex)}"
            sql = _generate(wh, client, tr, question, full, ctx)
            return {"sql": sql, "usage": tr.usage, "calls": tr.calls, "executions": 0, "error": None,
                    "citations": [h["id"] for h in docs + ex], "latency_s": round(time.perf_counter() - t0, 2)}
        if system in ("zero_shot", "self_correct"):
            sql = _generate(wh, client, tr, question, full)
            if system == "self_correct":
                sql = _revise(wh, client, tr, question, full, "", sql,
                              "Review this query carefully for logical errors against the question and schema "
                              "(you cannot execute it). If it is already correct, return it unchanged.")
        else:
            keep = _link(wh, client, tr, question)
            pruned = _schema(wh, keep)
            vals = _values(wh, {t: c for t, c in keep.items() if c}) if system != "schema_linking" else ""
            sql = _generate(wh, client, tr, question, pruned, vals)
            rounds = {"exec_feedback": 1, "exec_retries": 3}.get(system, 0)
            for _ in range(rounds):
                fb = _execute_feedback(wh, tr, sql)
                if fb is None:
                    break
                sql = _revise(wh, client, tr, question, pruned, vals, sql, fb)
    except llm.LLMUnavailable as e:
        error = str(e)
    # llm.QuotaExhausted propagates on purpose: the evaluation stops instead of recording a fake failure
    return {"sql": sql, "usage": tr.usage, "calls": tr.calls, "executions": tr.executions, "error": error,
            "latency_s": round(time.perf_counter() - t0, 2)}


SYSTEMS = ["zero_shot", "self_correct", "schema_linking", "values", "exec_feedback", "exec_retries", "agent",
           "zero_shot_rag", "agent_rag"]
