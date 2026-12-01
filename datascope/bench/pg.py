"""PostgreSQL helpers for Experiments A and B (optional; needs DATASCOPE_PG_DSN).

Example DSN: postgresql://datascope:datascope@localhost:5433/datascope
(see docker-compose.yml in the project root).
"""
from __future__ import annotations

import tempfile
import time
from pathlib import Path

import duckdb

from ..config import posix

DDL = """
CREATE TABLE IF NOT EXISTS {t} (
    trip_id BIGINT, pickup_at TIMESTAMP, dropoff_at TIMESTAMP, pickup_hour SMALLINT, pickup_dow SMALLINT,
    passenger_count SMALLINT, trip_distance DOUBLE PRECISION, pu_zone_id INTEGER, do_zone_id INTEGER,
    payment_type SMALLINT, fare_amount DOUBLE PRECISION, tip_amount DOUBLE PRECISION,
    total_amount DOUBLE PRECISION, duration_min DOUBLE PRECISION
)"""


def _copy_csv(cur, table: str, csv_path: Path) -> None:
    with open(csv_path, "rb") as f, cur.copy(f"COPY {table} FROM STDIN WITH (FORMAT csv, HEADER true)") as cp:
        while chunk := f.read(1 << 22):
            cp.write(chunk)


def load_bench(dsn: str, parquet: Path, zones_parquet: Path, n: int, log=print) -> dict:
    """COPY the benchmark file into PostgreSQL; returns {"load_s": seconds} (None when already loaded)."""
    import psycopg
    t = f"trips_bench_{n}"
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", [t])
        if cur.fetchone()[0] is not None:
            cur.execute(f"SELECT count(*) FROM {t}")
            if cur.fetchone()[0] == n:
                return {"load_s": None, "note": "table already loaded"}
            cur.execute(f"DROP TABLE {t}")
        log(f"[pg] loading {n:,} rows into {t}")
        t0 = time.perf_counter()
        with tempfile.TemporaryDirectory() as td:
            csv = Path(td) / "t.csv"
            duckdb.execute(f"COPY (SELECT * FROM read_parquet('{posix(parquet)}')) TO '{posix(csv)}' (HEADER)")
            cur.execute(DDL.format(t=t))
            _copy_csv(cur, t, csv)
            zcsv = Path(td) / "z.csv"
            duckdb.execute(f"COPY (SELECT * FROM read_parquet('{posix(zones_parquet)}')) TO '{posix(zcsv)}' (HEADER)")
            cur.execute("DROP TABLE IF EXISTS zones_bench")
            cur.execute("CREATE TABLE zones_bench (zone_id INTEGER PRIMARY KEY, borough TEXT, zone TEXT, service_zone TEXT)")
            _copy_csv(cur, "zones_bench", zcsv)
        cur.execute(f"ANALYZE {t}")
        load_s = time.perf_counter() - t0
        log(f"[pg] loaded in {load_s:.1f}s")
        cur.execute("SELECT name, setting FROM pg_settings WHERE name IN "
                    "('shared_buffers', 'work_mem', 'max_parallel_workers_per_gather', 'server_version')")
        return {"load_s": round(load_s, 2), "settings": dict(cur.fetchall())}


def index_experiment(dsn: str, n: int, repeats: int = 5) -> dict:
    """Range query on pickup_at and point lookups on trip_id, before vs after B-tree indexes."""
    import psycopg
    t = f"trips_bench_{n}"
    range_sql = (f"SELECT count(*), avg(fare_amount) FROM {t} "
                 f"WHERE pickup_at >= (SELECT min(pickup_at) FROM {t}) + interval '1 day' "
                 f"AND pickup_at < (SELECT min(pickup_at) FROM {t}) + interval '2 day'")
    point_sql = f"SELECT * FROM {t} WHERE trip_id = %s"

    def measure(cur) -> dict:
        times = []
        for _ in range(repeats):
            t0 = time.perf_counter()
            cur.execute(range_sql)
            cur.fetchall()
            times.append(time.perf_counter() - t0)
        cur.execute(f"SELECT trip_id FROM {t} TABLESAMPLE SYSTEM (0.1) LIMIT 200")
        ids = [r[0] for r in cur.fetchall()]
        t0 = time.perf_counter()
        for i in ids:
            cur.execute(point_sql, [i])
            cur.fetchall()
        point = (time.perf_counter() - t0) / max(len(ids), 1)
        cur.execute("EXPLAIN (ANALYZE, BUFFERS) " + range_sql)
        plan = "\n".join(r[0] for r in cur.fetchall())
        return {"range_median_ms": round(sorted(times)[len(times) // 2] * 1000, 2),
                "point_lookup_avg_ms": round(point * 1000, 3), "plan": plan}

    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f"DROP INDEX IF EXISTS {t}_pickup_idx")
        cur.execute(f"DROP INDEX IF EXISTS {t}_id_idx")
        before = measure(cur)
        t0 = time.perf_counter()
        cur.execute(f"CREATE INDEX {t}_pickup_idx ON {t} (pickup_at)")
        cur.execute(f"CREATE INDEX {t}_id_idx ON {t} (trip_id)")
        cur.execute(f"ANALYZE {t}")
        build_s = time.perf_counter() - t0
        after = measure(cur)
    return {"engine": "postgres", "rows": n, "index_build_s": round(build_s, 2), "before": before, "after": after}
