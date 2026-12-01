"""AI Data Analyst.

Two Text-to-SQL systems, compared in Experiment C:

* `baseline_sql`  - one-shot: schema + question in, SQL out. No execution, no feedback.
* `AnalystAgent`  - tool-using agent: explores the schema, samples data, executes SQL,
                    reads errors/results, runs statistical tests, then submits a final query.

Both receive the same schema and data dictionary so the comparison isolates the
effect of the agentic loop (exploration + execution feedback + self-correction).
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

import numpy as np

from ..db import Warehouse
from ..engine import stats as S
from ..sql_workspace import QueryError, run_query
from . import llm

DATA_DICTIONARY = """\
Data dictionary (NYC-taxi-style trip data, DuckDB SQL dialect):
- trips: one row per cleaned taxi trip. pickup_at/dropoff_at are local timestamps.
  pickup_date, pickup_hour (0-23), pickup_dow (ISO: 1=Monday..7=Sunday), year, month are derived from pickup_at.
  pu_zone_id / do_zone_id reference zones.zone_id. trip_distance in miles, duration_min in minutes,
  avg_speed_mph. Amounts in USD: fare_amount (metered fare), tip_amount, tolls_amount, total_amount (everything charged).
  payment_type: 1=credit card, 2=cash, 3=no charge, 4=dispute. passenger_imputed = passenger_count was missing and set to 1.
- zones: zone_id, borough, zone (name), service_zone. Airports: zone names 'JFK Airport', 'LaGuardia Airport', 'Newark Airport'.
- weather_hourly: ts (hour start), temperature_c, precipitation_mm, is_rain (precipitation >= 0.1 mm).
  Join with trips on weather_hourly.ts = date_trunc('hour', trips.pickup_at).
Conventions: "revenue" = sum(total_amount). "tip rate" = sum(tip_amount) / sum(fare_amount) unless stated.
Percentages as 0-100 numbers only if the question says percent; otherwise ratios.
"""

BASELINE_SYSTEM = """You translate questions into a single DuckDB SQL query.
Reply with only the SQL in one ```sql code block. No explanation."""

AGENT_SYSTEM = """You are a careful data analyst working in a DuckDB warehouse.
Answer the user's question with evidence from the data. Work like this:
1. If unsure about columns or values, inspect them (describe_table, run_sql on small samples).
2. Write the query, run it with run_sql, and check the result is sensible (row counts, NULLs, units, edge cases).
   If it errors or looks wrong, fix it and run again.
3. For questions about differences, relationships or significance, use run_stat_test rather than eyeballing numbers.
4. When a chart would help, call make_chart.
5. Finish by calling submit_answer. final_sql is graded by executing it, so it must be the ONE query whose
   complete result IS the answer: the granularity the question asks for (a single row for a single value or
   "the top/busiest one", one row per group for "per X"), the requested columns, and no exploratory, listing or
   intermediate query. Run that exact final_sql with run_sql first and check its row count and columns.
   Add a short markdown answer that cites the numbers. Every number in the answer must appear in a tool
   result of this conversation (rounding is fine); never estimate or invent numbers.
6. If the question asks for an answer in a format like @name[value], include exactly that token.
Only read-only SELECT queries are possible. Keep exploratory queries small (use LIMIT)."""


def _tool(name, description, props, required):
    """Provider-neutral tool spec (JSON Schema parameters); the LLM layer adapts it per provider."""
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": props, "required": required,
                           "additionalProperties": False}}


TOOLS = [
    _tool("list_tables", "List tables and views with row counts and columns.", {}, []),
    _tool("describe_table", "Columns, types, 5 sample rows and per-column null/distinct counts of a table.",
          {"table": {"type": "string"}}, ["table"]),
    _tool("run_sql", "Execute one read-only DuckDB SELECT query and return up to 30 rows plus the total row count.",
          {"sql": {"type": "string"}}, ["sql"]),
    _tool("run_stat_test",
          "Run a statistical test on the output of a SQL query. "
          "welch_t / mann_whitney / permutation: query returns columns (grp, value) with exactly two groups. "
          "correlation: query returns columns (x, y). mean_ci: query returns a single column (value).",
          {"test": {"type": "string", "enum": ["welch_t", "mann_whitney", "permutation", "correlation", "mean_ci"]},
           "sql": {"type": "string"}}, ["test", "sql"]),
    _tool("make_chart", "Render a chart from a SQL query: first column is the x axis, remaining numeric columns are series.",
          {"sql": {"type": "string"}, "type": {"type": "string", "enum": ["bar", "line"]},
           "title": {"type": "string"}}, ["sql", "type", "title"]),
    _tool("submit_answer", "Submit the final answer. Call exactly once, at the end. final_sql is executed for "
          "grading: it must return exactly the requested answer (right granularity and columns), not an exploratory "
          "query.",
          {"final_sql": {"type": "string"}, "answer_markdown": {"type": "string"}}, ["final_sql", "answer_markdown"]),
]


RAG_TOOLS = [
    _tool("search_docs", "Search the data dictionary, business glossary and value catalog (column meanings, code tables, "
          "definitions such as revenue / rush hour / rainy hour, exact zone names and ids). Returns the best-matching "
          "sections with their ids.", {"query": {"type": "string"}}, ["query"]),
    _tool("search_examples", "Find solved questions similar to this one, with their verified SQL.",
          {"question": {"type": "string"}}, ["question"]),
]
RAG_ADDENDUM = """
Knowledge tools: search_docs (data dictionary, glossary, value catalog) and search_examples (similar solved questions
with verified SQL). Use them to check column meanings, code values, exact zone names and definitions before writing SQL.
Adapt retrieved SQL to this question; never copy it blindly."""


def _system(wh: Warehouse, instructions: str) -> str:
    return f"{instructions}\n\n{DATA_DICTIONARY}\nSchema:\n{wh.schema_text()}"


def extract_sql(text: str) -> str:
    m = re.search(r"```(?:sql)?\s*(.*?)```", text, re.S | re.I)
    return (m.group(1) if m else text).strip().rstrip(";")


def baseline_sql(wh: Warehouse, question: str, model=None) -> dict:
    model = model or llm.get_llm()
    t0 = time.perf_counter()
    r = model.complete(_system(wh, BASELINE_SYSTEM), question, 8000)
    if r.stop == "refusal":
        return {"sql": "", "error": "refused", "latency_s": time.perf_counter() - t0, "usage": r.usage}
    return {"sql": extract_sql(r.text), "latency_s": round(time.perf_counter() - t0, 2), "usage": r.usage,
            "tool_calls": 0}


@dataclass
class AgentResult:
    question: str
    answer: str = ""
    final_sql: str = ""
    steps: list[dict] = field(default_factory=list)
    charts: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=llm.empty_usage)
    citations: list[str] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    latency_s: float = 0.0
    tool_calls: int = 0
    fallback_used: bool = False
    grounding: dict | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return self.__dict__


class AnalystAgent:
    def __init__(self, wh: Warehouse, client=None, max_turns: int = 12, model=None, rag=None):
        """`model` is an LLM from llm.get_llm(); `client` injects a raw SDK client for the configured provider;
        `rag` (a rag.KnowledgeBase) adds the search_docs / search_examples tools - everything else is unchanged."""
        self.wh = wh
        self.llm = model or llm.get_llm(client=client)
        self.max_turns = max_turns
        self.rag = rag
        self._question = ""

    # -- tools --------------------------------------------------------------
    def _exec(self, name: str, args: dict, res: AgentResult) -> str:
        if name in ("search_docs", "search_examples") and self.rag is not None:
            from .rag import format_docs, format_examples
            if name == "search_docs":
                hits = self.rag.search_docs(args.get("query", ""), k=5)
                out = format_docs(hits)
            else:
                hits = self.rag.search_examples(args.get("question", ""), k=3, exclude_question=self._question)
                out = format_examples(hits)
            ids = [h["id"] for h in hits]
            res.citations += [i for i in ids if i not in res.citations]
            res.steps[-1]["result"] = {"retrieved": ids}
            return out
        if name == "list_tables":
            return self.wh.schema_text()
        if name == "describe_table":
            t = args["table"]
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", t):
                raise QueryError("invalid table name")
            sample = run_query(self.wh, f'SELECT * FROM "{t}" USING SAMPLE 5 ROWS', source="agent", record=False)
            prof = run_query(self.wh, f'SELECT column_name, column_type, min, max, approx_unique, null_percentage '
                             f'FROM (SUMMARIZE (SELECT * FROM "{t}" USING SAMPLE 200000 ROWS))',
                             source="agent", record=False)
            return f"Sample rows:\n{sample.preview_text(5)}\n\nProfile:\n{prof.preview_text(60)}"
        if name == "run_sql":
            r = run_query(self.wh, args["sql"], source="agent", max_rows=1000)
            res.steps[-1]["result"] = {"columns": r.columns, "rows": r.rows[:1000], "row_count": r.row_count,
                                       "elapsed_ms": round(r.elapsed_ms, 1)}
            return r.preview_text(30)
        if name == "run_stat_test":
            r = run_query(self.wh, args["sql"], source="agent", max_rows=2_000_000, record=False)
            out = stat_test(args["test"], r.columns, r.rows)
            res.steps[-1]["result"] = out
            return json.dumps(out, default=float)
        if name == "make_chart":
            r = run_query(self.wh, args["sql"], source="agent", max_rows=500, record=False)
            chart = chart_from_result(r.columns, r.rows, args["type"], args["title"])
            res.charts.append(chart)
            return f"chart created with {len(chart['x'])} points and series {[s['name'] for s in chart['series']]}"
        raise QueryError(f"unknown tool {name}")

    # -- loop ---------------------------------------------------------------
    def run(self, question: str, history: list[dict] | None = None) -> AgentResult:
        res = AgentResult(question=question, provider=self.llm.provider, model=self.llm.model)
        t0 = time.perf_counter()
        self._question = question
        system = _system(self.wh, AGENT_SYSTEM + (RAG_ADDENDUM if self.rag is not None else ""))
        conv = self.llm.conversation(system, TOOLS + (RAG_TOOLS if self.rag is not None else []), history or [])
        last_ok_sql = ""                    # fallback if the turn budget runs out before submit_answer
        try:
            reply = conv.send_user(question)
            for turn in range(self.max_turns):
                llm.add_usage(res.usage, reply.usage)
                if reply.stop == "refusal":
                    res.error = "the model declined this request"
                    break
                if reply.text.strip():
                    res.steps.append({"type": "thought", "text": reply.text})
                if reply.stop == "pause":
                    reply = conv.resume()
                    continue
                if not reply.tool_calls:
                    res.answer = res.answer or reply.text
                    break
                results, submitted = [], False
                for c in reply.tool_calls:
                    args = c["args"]
                    res.steps.append({"type": "tool", "tool": c["name"], "input": args})
                    if c["name"] == "submit_answer":
                        res.final_sql = extract_sql(args.get("final_sql", ""))
                        res.answer = args.get("answer_markdown", "")
                        submitted = True
                        results.append({"id": c["id"], "name": c["name"], "content": "submitted"})
                        continue
                    try:
                        out = self._exec(c["name"], args, res)
                        if c["name"] == "run_sql":
                            last_ok_sql = args.get("sql", "")
                        results.append({"id": c["id"], "name": c["name"], "content": out[:12000]})
                    except (QueryError, ValueError, KeyError) as e:
                        res.steps[-1]["error"] = str(e)
                        results.append({"id": c["id"], "name": c["name"], "content": f"ERROR: {e}", "is_error": True})
                if submitted:
                    break
                if turn == self.max_turns - 1:
                    res.error = "turn limit reached before submit_answer"
                    break
                if turn == self.max_turns - 3 and results:   # budget reminder, attached to this turn's results
                    results[-1]["content"] += ("\n\n[note: 2 turns left - run your final query if needed, then call "
                                               "submit_answer]")
                reply = conv.send_tool_results(results)   # all results of this turn in ONE message
        except llm.LLMUnavailable as e:
            res.error = str(e)
        except Exception as e:  # provider API errors (after retries): report, don't crash the request
            if type(e).__module__.split(".")[0] not in ("anthropic", "google", "httpx", "httpx2"):
                raise
            res.error = f"{self.llm.provider} API error: {type(e).__name__}: {str(e)[:300]}"
        if not res.final_sql and last_ok_sql:
            res.final_sql = extract_sql(last_ok_sql)  # use the last successfully executed candidate
            res.fallback_used = True
        res.latency_s = round(time.perf_counter() - t0, 2)
        res.model = self.llm.model          # may differ from the start model after an overload fallback
        res.tool_calls = sum(1 for s in res.steps if s["type"] == "tool")
        if res.answer:
            from .grounding import check
            res.grounding = check(res.answer, res.steps, question)
        return res


# ---------------------------------------------------------------------------
def stat_test(test: str, columns: list[str], rows: list[list]) -> dict:
    if not rows:
        raise QueryError("query returned no rows")
    if test == "mean_ci":
        return S.mean_ci([r[0] for r in rows if r[0] is not None])
    if test == "correlation":
        pts = [(r[0], r[1]) for r in rows if r[0] is not None and r[1] is not None]
        x, y = zip(*pts)
        return S.correlation(x, y)
    groups: dict = {}
    for g, v in ((r[0], r[1]) for r in rows):
        if v is not None:
            groups.setdefault(g, []).append(float(v))
    if len(groups) != 2:
        raise QueryError(f"need exactly two groups in column 1, got {len(groups)}: {list(groups)[:5]}")
    (ga, a), (gb, b) = groups.items()
    fn = {"welch_t": S.welch_t, "mann_whitney": S.mann_whitney,
          "permutation": lambda x, y: S.permutation_test(x, y, n_perm=3000)}[test]
    out = fn(np.array(a), np.array(b))
    out["group_a"], out["group_b"] = str(ga), str(gb)
    return out


def chart_from_result(columns, rows, ctype, title) -> dict:
    if len(columns) < 2:
        raise QueryError("chart query needs an x column and at least one numeric column")
    series = []
    for i, c in enumerate(columns[1:], start=1):
        vals = [r[i] for r in rows]
        if all(v is None or isinstance(v, (int, float)) for v in vals):
            series.append({"name": c, "values": vals})
    if not series:
        raise QueryError("no numeric series columns")
    return {"type": ctype, "title": title, "x": [str(r[0]) for r in rows], "series": series,
            "x_label": columns[0], "horizontal": ctype == "bar" and len(rows) > 12}
