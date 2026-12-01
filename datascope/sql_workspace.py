"""Read-only SQL execution used by SQL Studio, the AI analyst and the analyses.

Guards:
* only SELECT / EXPLAIN statements (checked with DuckDB's own parser)
* one statement per call
* row cap on returned results (full row count still reported)
* wall-clock timeout via connection.interrupt()
* file access is already restricted to DATA_DIR by Warehouse._lockdown()
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

import duckdb

from .db import Warehouse

ALLOWED = {duckdb.StatementType.SELECT, duckdb.StatementType.EXPLAIN}


class QueryError(Exception):
    pass


@dataclass
class QueryResult:
    columns: list[str]
    types: list[str]
    rows: list[list]
    row_count: int
    truncated: bool
    elapsed_ms: float
    sql: str
    plan: str | None = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"columns": self.columns, "types": self.types, "rows": self.rows, "row_count": self.row_count,
                "truncated": self.truncated, "elapsed_ms": round(self.elapsed_ms, 2), "sql": self.sql,
                "plan": self.plan}

    def preview_text(self, n: int = 20) -> str:
        """Compact text rendering for LLM tool results."""
        head = " | ".join(self.columns)
        body = "\n".join(" | ".join(_fmt(v) for v in r) for r in self.rows[:n])
        more = f"\n... ({self.row_count} rows total)" if self.row_count > n else f"\n({self.row_count} rows)"
        return f"{head}\n{body}{more}"


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:.4g}" if abs(v) < 1e6 else f"{v:.6g}"
    return str(v)


def _jsonable(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return None if (math.isnan(v) or math.isinf(v)) else v
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat(sep=" ") if isinstance(v, datetime) else v.isoformat()
    return str(v)


def validate(sql: str) -> str:
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise QueryError("empty query")
    try:
        stmts = duckdb.extract_statements(sql)
    except duckdb.Error as e:
        raise QueryError(str(e)) from e
    if len(stmts) != 1:
        raise QueryError("run one statement at a time")
    if stmts[0].type not in ALLOWED:
        raise QueryError(f"read-only workspace: {stmts[0].type.name} statements are not allowed")
    return sql


def run_query(wh: Warehouse, sql: str, *, source: str = "studio", max_rows: int | None = None,
              timeout_s: float | None = None, record: bool = True) -> QueryResult:
    sql = validate(sql)
    max_rows = max_rows or wh.settings.max_result_rows
    timeout_s = timeout_s or wh.settings.query_timeout_s
    cur = wh.con.cursor()
    timer = threading.Timer(timeout_s, cur.interrupt)
    err = None
    t0 = time.perf_counter()
    try:
        timer.start()
        rel = cur.execute(sql)
        cols = [d[0] for d in rel.description] if rel.description else []
        types = [str(d[1]) for d in rel.description] if rel.description else []
        fetched = rel.fetchmany(max_rows + 1)
        truncated = len(fetched) > max_rows
        rows = [[_jsonable(v) for v in r] for r in fetched[:max_rows]]
        row_count = len(rows)
        if truncated:  # count the rest without materialising it
            row_count += 1 + sum(len(b) for b in iter(lambda: rel.fetchmany(100_000), []))
        elapsed = (time.perf_counter() - t0) * 1000
        return QueryResult(cols, types, rows, row_count, truncated, elapsed, sql)
    except duckdb.InterruptException as e:
        err = f"query exceeded {timeout_s:.0f}s timeout"
        raise QueryError(err) from e
    except duckdb.Error as e:
        err = str(e)
        raise QueryError(err) from e
    finally:
        timer.cancel()
        cur.close()
        if record:
            try:
                el = (time.perf_counter() - t0) * 1000
                with wh.cursor() as c:
                    c.execute("INSERT INTO query_history (sql, source, elapsed_ms, rows, error) VALUES (?,?,?,?,?)",
                              [sql, source, el, None if err else 0, err])
            except duckdb.Error:
                pass


def explain_analyze(wh: Warehouse, sql: str) -> dict:
    """Run EXPLAIN ANALYZE and return the plan text plus timing."""
    sql = validate(sql)
    if sql.lower().startswith("explain"):
        raise QueryError("pass the plain SELECT; EXPLAIN ANALYZE is added for you")
    with wh.cursor() as cur:
        t0 = time.perf_counter()
        rows = cur.execute("EXPLAIN ANALYZE " + sql).fetchall()
        elapsed = (time.perf_counter() - t0) * 1000
        logical = cur.execute("EXPLAIN " + sql).fetchall()
    return {"analyze": "\n".join(r[-1] for r in rows), "plan": "\n".join(r[-1] for r in logical),
            "elapsed_ms": round(elapsed, 2)}
