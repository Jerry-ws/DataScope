"""Warehouse: a single DuckDB database plus a Parquet lake.

Layout under DATA_DIR:
    raw/                 untouched source files (TLC, weather, zones)
    clean/trips/year=YYYY/month=M/part-0.parquet   cleaned fact data (Hive partitioned)
    warehouse.duckdb     dimensions + metadata (manifest, data quality, lineage, history)

The fact table is exposed as the view `trips` over the Parquet lake, so DuckDB
can prune partitions and push filters/projections down into the files.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path

import duckdb

from .config import Settings, get_settings, posix

META_DDL = """
CREATE SEQUENCE IF NOT EXISTS seq_history START 1;
CREATE TABLE IF NOT EXISTS etl_manifest (
    file_name     VARCHAR PRIMARY KEY,
    fingerprint   VARCHAR,
    rows_in       BIGINT,
    rows_out      BIGINT,
    output_path   VARCHAR,
    run_id        VARCHAR,
    processed_at  TIMESTAMP,
    status        VARCHAR
);
CREATE TABLE IF NOT EXISTS dq_results (
    run_id     VARCHAR,
    file_name  VARCHAR,
    rule       VARCHAR,
    description VARCHAR,
    action     VARCHAR,
    failed_rows BIGINT,
    total_rows  BIGINT,
    checked_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS lineage_events (
    run_id    VARCHAR,
    step      VARCHAR,
    source    VARCHAR,
    target    VARCHAR,
    rows_in   BIGINT,
    rows_out  BIGINT,
    detail    VARCHAR,
    event_at  TIMESTAMP
);
CREATE TABLE IF NOT EXISTS datasets (
    name       VARCHAR PRIMARY KEY,
    kind       VARCHAR,      -- fact | dimension | external
    location   VARCHAR,
    description VARCHAR,
    registered_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS query_history (
    id         BIGINT DEFAULT nextval('seq_history'),
    sql        VARCHAR,
    source     VARCHAR,      -- studio | agent | analysis
    elapsed_ms DOUBLE,
    rows       BIGINT,
    error      VARCHAR,
    executed_at TIMESTAMP DEFAULT current_timestamp
);
CREATE TABLE IF NOT EXISTS dq_metrics (      -- per-batch metric history (Deequ-style)
    run_id VARCHAR, file_name VARCHAR, metric VARCHAR, value DOUBLE, computed_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS dq_constraints (  -- declarative constraint verification on published data
    run_id VARCHAR, file_name VARCHAR, constraint_name VARCHAR, metric DOUBLE, threshold VARCHAR,
    status VARCHAR, checked_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS dq_alerts (       -- metric anomalies vs. history, failed constraints
    run_id VARCHAR, file_name VARCHAR, kind VARCHAR, metric VARCHAR, value DOUBLE, expected VARCHAR,
    message VARCHAR, raised_at TIMESTAMP
);
CREATE TABLE IF NOT EXISTS openlineage_events (
    run_id VARCHAR, job_name VARCHAR, event_type VARCHAR, event_json VARCHAR, event_time TIMESTAMP
);
"""

# Test-suite accuracy (Zhong et al., EMNLP 2020): the same question is executed on several
# database variants; a predicted query must match the gold result on every one of them.
TEST_SUITE_VARIANTS = {
    "ts_full": "TRUE",
    "ts_first_month": "year = {y0} AND month = {m0}",
    "ts_last_two_months": "(year * 12 + month) >= {ym_last} - 1",
    "ts_hash_sample": "hash(trip_id) % 10 = 3",
}


class Warehouse:
    def __init__(self, settings: Settings | None = None, lockdown: bool = True):
        self.settings = settings or get_settings()
        try:
            self.con = duckdb.connect(str(self.settings.warehouse_path))
        except duckdb.IOException as e:
            if "already open" in str(e) or "lock" in str(e).lower():
                raise SystemExit(
                    f"The warehouse {self.settings.warehouse_path} is in use by another process (usually the running "
                    "web server: `python -m datascope serve`). DuckDB allows one process per database file. Stop the "
                    "server first, or trigger the job from the web UI. (" + str(e).splitlines()[0] + ")") from e
            raise
        self.write_lock = threading.RLock()
        self.con.execute(META_DDL)
        if lockdown:
            self._lockdown()
        self.refresh_views()

    # -- safety -------------------------------------------------------------
    def _lockdown(self) -> None:
        """Restrict file access of *all* SQL (including user/agent SQL) to DATA_DIR."""
        d = posix(self.settings.data_dir) + "/"
        self.con.execute(f"SET allowed_directories = ['{d}']")
        self.con.execute("SET enable_external_access = false")

    # -- views --------------------------------------------------------------
    def has_trips(self) -> bool:
        return any(self.settings.trips_dir.glob("year=*/month=*/*.parquet"))

    def refresh_views(self) -> None:
        with self.write_lock:
            if self.has_trips():
                glob = posix(self.settings.trips_dir) + "/**/*.parquet"
                self.con.execute(
                    f"CREATE OR REPLACE VIEW trips AS SELECT * FROM read_parquet('{glob}', hive_partitioning = true, "
                    "union_by_name = true)"
                )
                self._create_test_suite_views()
                qglob = posix(self.settings.clean_dir / "quarantine") + "/**/*.parquet"
                if any((self.settings.clean_dir / "quarantine").glob("year=*/month=*/*.parquet")):
                    self.con.execute(f"CREATE OR REPLACE VIEW quarantine AS SELECT * FROM read_parquet('{qglob}', "
                                     "hive_partitioning = true, union_by_name = true)")
            for row in self.con.execute("SELECT name, location FROM datasets WHERE kind = 'external'").fetchall():
                name, loc = row
                if Path(loc).exists():
                    reader = "read_parquet" if loc.lower().endswith(".parquet") else "read_csv_auto"
                    self.con.execute(f'CREATE OR REPLACE VIEW "{name}" AS SELECT * FROM {reader}(\'{posix(Path(loc))}\')')

    def _create_test_suite_views(self) -> None:
        y0, m0, ymax = self.con.execute(
            "SELECT arg_min(year, year*12+month), arg_min(month, year*12+month), max(year*12+month) FROM "
            "(SELECT DISTINCT year, month FROM trips)").fetchone()
        dims = [t for (t,) in self.con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='main' "
            "AND table_name IN ('zones', 'weather_hourly')").fetchall()]
        for schema, pred in TEST_SUITE_VARIANTS.items():
            self.con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            where = pred.format(y0=y0, m0=m0, ym_last=ymax)
            self.con.execute(f"CREATE OR REPLACE VIEW {schema}.trips AS SELECT * FROM main.trips WHERE {where}")
            for t in dims:
                self.con.execute(f"CREATE OR REPLACE VIEW {schema}.{t} AS SELECT * FROM main.{t}")

    @contextmanager
    def cursor(self):
        cur = self.con.cursor()
        try:
            yield cur
        finally:
            cur.close()

    # -- catalog ------------------------------------------------------------
    def catalog(self) -> list[dict]:
        """User-facing tables/views with row counts and columns."""
        with self.cursor() as cur:
            objs = cur.execute("""
                SELECT table_name, table_type FROM information_schema.tables
                WHERE table_schema = 'main' ORDER BY table_name
            """).fetchall()
            desc = dict(cur.execute("SELECT name, description FROM datasets").fetchall())
            out = []
            for name, ttype in objs:
                cols = cur.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema='main' AND table_name = ? ORDER BY ordinal_position", [name]
                ).fetchall()
                try:
                    n = cur.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                except duckdb.Error:
                    n = None
                out.append({
                    "name": name,
                    "type": "view" if ttype == "VIEW" else "table",
                    "rows": n,
                    "meta": name in METADATA_TABLES,
                    "description": desc.get(name, METADATA_TABLES.get(name, "")),
                    "columns": [{"name": c, "type": t} for c, t in cols],
                })
            return out

    def schema_text(self, include_meta: bool = False) -> str:
        """Compact schema description for LLM prompts."""
        lines = []
        for t in self.catalog():
            if t["meta"] and not include_meta:
                continue
            cols = ", ".join(f"{c['name']} {c['type']}" for c in t["columns"])
            d = f"  -- {t['description']}" if t["description"] else ""
            lines.append(f"{t['name']}({cols}){d}  [{t['rows']} rows]")
        return "\n".join(lines)

    def close(self) -> None:
        self.con.close()


METADATA_TABLES = {
    "etl_manifest": "Processed raw files (incremental load state)",
    "dq_results": "Data quality rule results per pipeline run",
    "lineage_events": "Data lineage: every transformation step",
    "datasets": "Registered datasets",
    "query_history": "Executed queries",
    "dq_metrics": "Per-batch data-quality metric history",
    "dq_constraints": "Declarative constraint checks on published data",
    "dq_alerts": "Data-quality alerts (metric anomalies, failed constraints)",
    "openlineage_events": "OpenLineage RunEvents (job / run / inputs / outputs / column lineage)",
    "quarantine": "Rows rejected by the pipeline, with the rule that rejected them",
}
