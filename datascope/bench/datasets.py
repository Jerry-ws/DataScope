"""Build fixed-size benchmark files (1M / 10M / 50M rows) from the cleaned lake.

Preferred: take the first n rows of the lake in time order, i.e. stack whole months of distinct trips
(about 16 months of real TLC data for 50M rows). Only when the lake is smaller than n are rows replicated
(shifted by whole weeks); replication repeats identical values, which flatters compression and caching,
so the dataset is flagged `replicated` and the report prints a warning.
"""
from __future__ import annotations

import json
from pathlib import Path

import duckdb

from ..config import Settings, posix

BENCH_COLUMNS = ("trip_id, pickup_at, dropoff_at, pickup_hour, pickup_dow, passenger_count, trip_distance, "
                 "pu_zone_id, do_zone_id, payment_type, fare_amount, tip_amount, total_amount, duration_min")


def bench_file(s: Settings, n: int) -> Path:
    return s.bench_dir / f"trips_{n}.parquet"


def zones_file(s: Settings) -> Path:
    return s.bench_dir / "zones.parquet"


def build(s: Settings, n: int, log=print, return_info: bool = False):
    out = bench_file(s, n)
    meta = out.with_suffix(".json")
    if out.exists() and meta.exists():
        info = json.loads(meta.read_text(encoding="utf-8"))
        return (out, info) if return_info else out
    lake = posix(s.trips_dir) + "/**/*.parquet"
    con = duckdb.connect()
    base, span, months = con.execute(
        f"SELECT count(*), max(trip_id) - min(trip_id) + 1, count(DISTINCT year * 100 + month) "
        f"FROM read_parquet('{lake}', hive_partitioning = true)").fetchone()
    if not base:
        raise RuntimeError("no cleaned trips yet: run the pipeline first")
    source = "synthetic" if (s.raw_dir / "ground_truth.json").exists() else "real"
    cols = BENCH_COLUMNS
    if base >= n:
        log(f"[bench] building {out.name}: first {n:,} of {base:,} distinct {source} rows ({months} months)")
        con.execute(f"""COPY (SELECT {cols} FROM read_parquet('{lake}') ORDER BY pickup_at LIMIT {n})
                        TO '{posix(out)}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 122880)""")
        info = {"rows": n, "source": source, "replicated": False, "distinct_rows": n, "lake_months": months}
    else:
        copies = -(-n // base)
        log(f"[bench] building {out.name}: WARNING replicating {base:,} rows x{copies} (lake too small)")
        con.execute(f"""
            COPY (
              SELECT trip_id + c.i * {span} AS trip_id,
                     pickup_at + INTERVAL (c.i * 7) DAY AS pickup_at,
                     dropoff_at + INTERVAL (c.i * 7) DAY AS dropoff_at,
                     {cols.replace('trip_id, pickup_at, dropoff_at, ', '')}
              FROM read_parquet('{lake}'), range({copies}) c(i)
              ORDER BY c.i, pickup_at
              LIMIT {n}
            ) TO '{posix(out)}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 122880)
        """)
        info = {"rows": n, "source": source, "replicated": True, "copies": copies, "distinct_rows": base,
                "lake_months": months,
                "warning": "rows replicated: compression and cache behaviour are optimistic; load more real months"}
    con.close()
    meta.write_text(json.dumps(info), encoding="utf-8")
    return (out, info) if return_info else out


def export_zones(s: Settings, wh_con) -> Path:
    zf = zones_file(s)
    wh_con.execute(f"COPY (SELECT * FROM zones) TO '{posix(zf)}' (FORMAT parquet)")
    return zf
