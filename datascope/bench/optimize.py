"""Experiment B: SQL query optimisation with DuckDB (plus PostgreSQL indexes when available).

B1  file format        CSV vs Parquet, narrow (1 column) and wide (join + group) queries
B2  data layout        unsorted file vs sorted file (row-group zone maps) vs Hive partitions,
                       for a 1-day and a 1-month time filter; EXPLAIN ANALYZE shows rows scanned
B3  join strategy      join-then-aggregate vs aggregate-then-join (same result)
B4  indexes            DuckDB ART index for point lookups; PostgreSQL B-tree for range + point queries
Every variant runs `repeats` times; median reported. Results of equivalent variants are cross-checked.
"""
from __future__ import annotations

import os
import re
import shutil
import statistics
import time
from datetime import datetime

import duckdb

from ..config import posix
from . import datasets


def _time(con, sql, repeats):
    times, res = [], None
    for _ in range(repeats):
        t0 = time.perf_counter()
        res = con.execute(sql).fetchall()
        times.append(time.perf_counter() - t0)
    return round(statistics.median(times) * 1000, 2), res


def _plan(con, sql) -> str:
    return "\n".join(r[-1] for r in con.execute("EXPLAIN ANALYZE " + sql).fetchall())


def _scan_stats(plan: str) -> dict:
    """Pruning evidence from DuckDB's EXPLAIN ANALYZE text: row groups / files actually read."""
    out = {}
    rg = re.findall(r"Row Groups Scanned:\s*([\d,]+)\s*/\s*([\d,]+)", plan)
    if rg:
        out["row_groups_scanned"] = (f"{sum(int(x.replace(',', '')) for x, _ in rg)} / "
                                     f"{sum(int(y.replace(',', '')) for _, y in rg)}")
    fl = re.search(r"Scanning Files:\s*([\d,]+)\s*/\s*([\d,]+)", plan)
    if fl:
        out["files_scanned"] = f"{fl.group(1)} / {fl.group(2)}"
    dr = re.search(r"Data Read:\s*([\d.]+\s*[KMG]?i?B)", plan)
    if dr:
        out["data_read"] = dr.group(1)
    return out


def _size_mb(path) -> float:
    if path.is_dir():
        return round(sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) / 2**20, 1)
    return round(path.stat().st_size / 2**20, 1)


def run(wh, n: int = 10_000_000, repeats: int = 5, log=print) -> dict:
    s = wh.settings
    zf = datasets.export_zones(s, wh.con)
    f = datasets.build(s, n, log)
    d = s.bench_dir / f"layout_{n}"
    d.mkdir(exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{posix(s.bench_dir)}/tmp'")
    out: dict = {"experiment": "B_sql_optimisation", "created_at": datetime.now().isoformat(timespec="seconds"),
                 "rows": n, "repeats": repeats, "threads": con.execute("SELECT current_setting('threads')").fetchone()[0],
                 "sections": []}
    pq = f"read_parquet('{posix(f)}')"
    zq = f"read_parquet('{posix(zf)}')"

    # ---------------------------------------------------------------- B1 file format
    csv = d / "trips.csv"
    if not csv.exists():
        log("[bench B] writing CSV copy")
        con.execute(f"COPY (SELECT * FROM {pq}) TO '{posix(csv)}' (HEADER)")
    cq = f"read_csv('{posix(csv)}', header = true)"
    narrow = "SELECT avg(fare_amount) FROM {t}"
    wide = ("SELECT z.borough, t.pickup_hour, sum(t.total_amount), count(*) FROM {t} t "
            f"JOIN {zq} z ON z.zone_id = t.pu_zone_id GROUP BY ALL ORDER BY ALL")
    rows = []
    for label, q in (("narrow: avg(fare_amount)", narrow), ("wide: join + group by", wide)):
        for fmt, t in (("CSV", cq), ("Parquet", pq)):
            log(f"[bench B1] {fmt} {label}")
            ms, res = _time(con, q.format(t=t), repeats)
            rows.append({"query": label, "variant": fmt, "median_ms": ms, "result": str(res[:1])[:80]})
    out["sections"].append({
        "id": "B1", "title": "File format: CSV vs Parquet",
        "sizes_mb": {"CSV": _size_mb(csv), "Parquet (zstd)": _size_mb(f)},
        "rows": rows,
        "note": "Parquet is columnar and compressed: a 1-column query reads one column chunk instead of parsing every byte.",
    })

    # ---------------------------------------------------------------- B2 layout
    unsorted, sorted_f, hive, hive_m = d / "unsorted.parquet", d / "sorted.parquet", d / "hive", d / "hive_month"
    if not unsorted.exists():
        log("[bench B2] writing layout variants")
        con.execute(f"COPY (SELECT * FROM {pq} ORDER BY hash(trip_id)) TO '{posix(unsorted)}' "
                    "(FORMAT parquet, ROW_GROUP_SIZE 122880)")
        con.execute(f"COPY (SELECT * FROM {pq} ORDER BY pickup_at) TO '{posix(sorted_f)}' "
                    "(FORMAT parquet, ROW_GROUP_SIZE 122880)")
        if hive.exists():
            shutil.rmtree(hive)
        con.execute(f"COPY (SELECT *, CAST(pickup_at AS DATE) AS d FROM {pq} ORDER BY pickup_at) "
                    f"TO '{posix(hive)}' (FORMAT parquet, PARTITION_BY (d))")
        if hive_m.exists():
            shutil.rmtree(hive_m)
        con.execute(f"COPY (SELECT *, CAST(date_trunc('month', pickup_at) AS DATE) AS m FROM {pq} ORDER BY pickup_at) "
                    f"TO '{posix(hive_m)}' (FORMAT parquet, PARTITION_BY (m))")
    lo = con.execute(f"SELECT min(pickup_at)::DATE FROM {pq}").fetchone()[0]
    day_lo, day_hi = lo.replace(day=min(lo.day + 9, 28)), None
    from datetime import timedelta
    day_hi = day_lo + timedelta(days=1)
    mon_hi = day_lo + timedelta(days=30)
    variants = {
        "unsorted file": f"read_parquet('{posix(unsorted)}')",
        "sorted by pickup_at": f"read_parquet('{posix(sorted_f)}')",
        "Hive by month, sorted": f"read_parquet('{posix(hive_m)}/**/*.parquet', hive_partitioning = true)",
        "Hive by day": f"read_parquet('{posix(hive)}/**/*.parquet', hive_partitioning = true)",
    }
    rows, ref = [], {}
    for label, hi in (("1-day filter", day_hi), ("30-day filter", mon_hi)):
        for v, t in variants.items():
            if v == "Hive by day":
                where = f"d >= DATE '{day_lo}' AND d < DATE '{hi}'"
            elif v == "Hive by month, sorted":
                where = (f"m >= DATE_TRUNC('month', DATE '{day_lo}') AND m <= DATE '{hi}' AND "
                         f"pickup_at >= TIMESTAMP '{day_lo}' AND pickup_at < TIMESTAMP '{hi}'")
            else:
                where = f"pickup_at >= TIMESTAMP '{day_lo}' AND pickup_at < TIMESTAMP '{hi}'"
            q = f"SELECT count(*), round(sum(fare_amount), 2) FROM {t} WHERE {where}"
            log(f"[bench B2] {v} {label}")
            ms, res = _time(con, q, repeats)
            plan = _plan(con, q)
            ref.setdefault(label, res)
            rows.append({"query": label, "variant": v, "median_ms": ms, **_scan_stats(plan),
                         "consistent": res == ref[label], "plan": plan})
    out["sections"].append({
        "id": "B2", "title": "Data layout: zone maps and partition pruning", "rows": rows,
        "note": ("Parquet row groups store min/max per column. When the file is sorted by the filter column, DuckDB "
                 "skips row groups whose range cannot match; Hive partitions skip whole files by directory name. "
                 "Too-fine partitions (one file per day) add per-file overhead that can outweigh the pruning."),
    })

    # ---------------------------------------------------------------- B3 join strategy
    join_first = (f"SELECT z.borough, sum(t.total_amount) AS revenue FROM {pq} t "
                  f"JOIN {zq} z ON z.zone_id = t.pu_zone_id GROUP BY z.borough ORDER BY 1")
    agg_first = (f"SELECT z.borough, sum(r.revenue) AS revenue FROM "
                 f"(SELECT pu_zone_id, sum(total_amount) AS revenue FROM {pq} GROUP BY 1) r "
                 f"JOIN {zq} z ON z.zone_id = r.pu_zone_id GROUP BY z.borough ORDER BY 1")
    rows, res0 = [], None
    for v, q in (("join then aggregate", join_first), ("aggregate then join", agg_first)):
        log(f"[bench B3] {v}")
        ms, res = _time(con, q, repeats)
        res0 = res0 or res
        same = all(a[0] == b[0] and abs(a[1] - b[1]) < 1e-6 * abs(b[1]) for a, b in zip(res, res0))
        rows.append({"query": "revenue by borough", "variant": v, "median_ms": ms, "consistent": same,
                     "plan": _plan(con, q)})
    out["sections"].append({
        "id": "B3", "title": "Join strategy: join-then-aggregate vs aggregate-then-join", "rows": rows,
        "note": ("Pre-aggregating the fact table to ~265 zone rows before the join shrinks the hash-join probe side "
                 "from N rows to 265. DuckDB's optimiser may already push some of this; the plans show what it did."),
    })

    # ---------------------------------------------------------------- B4 indexes
    log("[bench B4] DuckDB ART index point lookups")
    mem = duckdb.connect()
    # load in random order so zone maps cannot help - isolates the index effect
    mem.execute(f"CREATE TABLE t AS SELECT * FROM read_parquet('{posix(unsorted)}')")
    ids = [r[0] for r in mem.execute("SELECT trip_id FROM t USING SAMPLE 500 ROWS").fetchall()]

    def lookups():
        t0 = time.perf_counter()
        for i in ids:
            mem.execute(f"SELECT * FROM t WHERE trip_id = {int(i)}").fetchall()
        return round((time.perf_counter() - t0) / len(ids) * 1000, 3)

    no_idx = lookups()
    t0 = time.perf_counter()
    mem.execute("CREATE INDEX t_id ON t (trip_id)")
    build = round(time.perf_counter() - t0, 2)
    with_idx = lookups()
    plan_idx = _plan(mem, f"SELECT * FROM t WHERE trip_id = {ids[0]}")
    mem.close()
    sec = {"id": "B4", "title": "Indexes: point lookups and range scans",
           "rows": [{"query": "point lookup by trip_id (avg of 500)", "variant": "DuckDB, no index", "median_ms": no_idx},
                    {"query": "point lookup by trip_id (avg of 500)", "variant": "DuckDB, ART index", "median_ms": with_idx,
                     "plan": plan_idx}],
           "duckdb_index_build_s": build,
           "note": ("Analytical engines rarely need indexes for scans (zone maps do that job) but point lookups "
                    "benefit. PostgreSQL row-store results, when enabled, show the B-tree effect on range queries.")}
    dsn = os.environ.get("DATASCOPE_PG_DSN")
    if dsn:
        from . import pg
        log("[bench B4] PostgreSQL B-tree indexes")
        pg.load_bench(dsn, f, zf, n, log)
        r = pg.index_experiment(dsn, n)
        sec["postgres"] = r
        sec["rows"] += [
            {"query": "1-day range on pickup_at", "variant": "PostgreSQL, no index", "median_ms": r["before"]["range_median_ms"],
             "plan": r["before"]["plan"]},
            {"query": "1-day range on pickup_at", "variant": "PostgreSQL, B-tree", "median_ms": r["after"]["range_median_ms"],
             "plan": r["after"]["plan"]},
            {"query": "point lookup by trip_id (avg of 200)", "variant": "PostgreSQL, no index",
             "median_ms": r["before"]["point_lookup_avg_ms"]},
            {"query": "point lookup by trip_id (avg of 200)", "variant": "PostgreSQL, B-tree",
             "median_ms": r["after"]["point_lookup_avg_ms"]},
        ]
    else:
        sec["postgres"] = "skipped (DATASCOPE_PG_DSN not set)"
    out["sections"].append(sec)
    con.close()
    return out
