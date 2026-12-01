"""Experiment A: large-data processing - Pandas vs Polars vs DuckDB vs PostgreSQL.

Fairness rules (Raasveldt et al., "Fair Benchmarking Considered Difficult", DBTest 2018):
* every (engine, query, size) runs in a FRESH subprocess
* LOAD and QUERY are timed separately: load = Parquet -> in-memory structure (Pandas/Polars DataFrame,
  DuckDB in-memory table); PostgreSQL load = COPY into a table (measured once per size)
* COLD = first query execution in the process, WARM = median of the following runs; IQR reported
* the same thread budget for every engine (DuckDB `threads`, Polars POLARS_MAX_THREADS, Arrow CPU pool,
  PostgreSQL max_parallel_workers_per_gather); Pandas compute is single-threaded by design
* memory = peak RSS above the post-import baseline, sampled every 5 ms by a polling thread
  (plus the OS peak working set on Windows)
* results cross-checked against DuckDB with relative tolerance 1e-9
* OS file cache cannot be dropped without admin rights; "cold" therefore means cold process, warm OS cache
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

QUERIES = {
    "Q1_hourly_demand": "Group by pickup hour: trips, average fare",
    "Q2_filter_topn": "Filter distance > 2 and card payments, tip rate by zone, top 20",
    "Q3_join_agg": "Join zones, revenue and trips by borough x hour",
    "Q4_window_rank": "Revenue per zone, rank within borough (window), top 3 each",
}
ENGINES = ("pandas", "polars", "duckdb", "postgres")
COLUMNS = ["pickup_hour", "fare_amount", "trip_distance", "payment_type", "pu_zone_id", "tip_amount", "total_amount"]

SQL = {
    "Q1_hourly_demand": "SELECT pickup_hour, count(*) AS trips, avg(fare_amount) AS avg_fare FROM {t} GROUP BY pickup_hour",
    "Q2_filter_topn": """SELECT pu_zone_id, count(*) AS trips, sum(tip_amount) / sum(fare_amount) AS tip_rate
        FROM {t} WHERE trip_distance > 2 AND payment_type = 1
        GROUP BY pu_zone_id ORDER BY tip_rate DESC LIMIT 20""",
    "Q3_join_agg": """SELECT z.borough, t.pickup_hour, sum(t.total_amount) AS revenue, count(*) AS trips
        FROM {t} t JOIN {z} z ON z.zone_id = t.pu_zone_id GROUP BY z.borough, t.pickup_hour""",
    "Q4_window_rank": """SELECT borough, zone, revenue, rnk FROM (
          SELECT z.borough, z.zone, r.revenue,
                 rank() OVER (PARTITION BY z.borough ORDER BY r.revenue DESC) AS rnk
          FROM (SELECT pu_zone_id, sum(total_amount) AS revenue FROM {t} GROUP BY pu_zone_id) r
          JOIN {z} z ON z.zone_id = r.pu_zone_id) s
        WHERE rnk <= 3""",
}


# ----------------------------------------------------------------------------- load + query per engine
def load(engine, target, zones, threads):
    if engine == "pandas":
        import pandas as pd
        import pyarrow as pa
        pa.set_cpu_count(threads)
        pa.set_io_thread_count(threads)
        return pd.read_parquet(target, columns=COLUMNS), pd.read_parquet(zones)
    if engine == "polars":
        import polars as pl
        return pl.read_parquet(target, columns=COLUMNS), pl.read_parquet(zones)
    if engine == "duckdb":
        import duckdb
        con = duckdb.connect()
        con.execute(f"SET threads = {threads}")
        con.execute(f"CREATE TABLE t AS SELECT {', '.join(COLUMNS)} FROM read_parquet('{target}')")
        con.execute(f"CREATE TABLE z AS SELECT * FROM read_parquet('{zones}')")
        return con, None
    if engine == "postgres":
        import psycopg
        conn = psycopg.connect(os.environ["DATASCOPE_PG_DSN"], autocommit=True)
        conn.execute(f"SET max_parallel_workers_per_gather = {max(threads - 1, 0)}")
        return conn, f"trips_bench_{target}"


def query(engine, q, h):
    data, zones = h
    if engine == "pandas":
        df, z = data, zones
        if q == "Q1_hourly_demand":
            return df.groupby("pickup_hour").agg(trips=("fare_amount", "size"), avg_fare=("fare_amount", "mean")).reset_index()
        if q == "Q2_filter_topn":
            d = df[(df.trip_distance > 2) & (df.payment_type == 1)]
            g = d.groupby("pu_zone_id").agg(trips=("tip_amount", "size"), tip=("tip_amount", "sum"), fare=("fare_amount", "sum"))
            g["tip_rate"] = g.tip / g.fare
            return g.sort_values("tip_rate", ascending=False).head(20).reset_index()[["pu_zone_id", "trips", "tip_rate"]]
        if q == "Q3_join_agg":
            m = df[["pu_zone_id", "pickup_hour", "total_amount"]].merge(z[["zone_id", "borough"]], left_on="pu_zone_id", right_on="zone_id")
            return m.groupby(["borough", "pickup_hour"]).agg(revenue=("total_amount", "sum"), trips=("total_amount", "size")).reset_index()
        r = df.groupby("pu_zone_id", as_index=False).total_amount.sum().rename(columns={"total_amount": "revenue"})
        m = r.merge(z, left_on="pu_zone_id", right_on="zone_id")
        m["rnk"] = m.groupby("borough").revenue.rank(method="min", ascending=False).astype(int)
        return m[m.rnk <= 3][["borough", "zone", "revenue", "rnk"]]
    if engine == "polars":
        import polars as pl
        t, z = data.lazy(), zones.lazy()
        if q == "Q1_hourly_demand":
            out = t.group_by("pickup_hour").agg(pl.len().alias("trips"), pl.col("fare_amount").mean().alias("avg_fare"))
        elif q == "Q2_filter_topn":
            out = (t.filter((pl.col("trip_distance") > 2) & (pl.col("payment_type") == 1)).group_by("pu_zone_id")
                   .agg(pl.len().alias("trips"), (pl.col("tip_amount").sum() / pl.col("fare_amount").sum()).alias("tip_rate"))
                   .sort("tip_rate", descending=True).head(20))
        elif q == "Q3_join_agg":
            out = (t.join(z, left_on="pu_zone_id", right_on="zone_id").group_by("borough", "pickup_hour")
                   .agg(pl.col("total_amount").sum().alias("revenue"), pl.len().alias("trips")))
        else:
            out = (t.group_by("pu_zone_id").agg(pl.col("total_amount").sum().alias("revenue"))
                   .join(z, left_on="pu_zone_id", right_on="zone_id")
                   .with_columns(pl.col("revenue").rank("min", descending=True).over("borough").cast(pl.Int64).alias("rnk"))
                   .filter(pl.col("rnk") <= 3).select("borough", "zone", "revenue", "rnk"))
        return out.collect().to_pandas()
    if engine == "duckdb":
        return data.execute(SQL[q].format(t="t", z="z")).df()
    import pandas as pd
    with data.cursor() as cur:
        cur.execute(SQL[q].format(t=zones, z="zones_bench"))
        return pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])


# ----------------------------------------------------------------------------- measurement helpers
class RssPoller:
    def __init__(self, interval=0.005):
        import psutil
        self.p, self.interval, self.peak, self._stop = psutil.Process(), interval, 0, False

    def __enter__(self):
        self.peak = self.p.memory_info().rss
        self.t = threading.Thread(target=self._run, daemon=True)
        self.t.start()
        return self

    def _run(self):
        while not self._stop:
            self.peak = max(self.peak, self.p.memory_info().rss)
            time.sleep(self.interval)

    def __exit__(self, *a):
        self._stop = True
        self.t.join()
        self.peak = max(self.peak, self.p.memory_info().rss)


def normalise(df) -> list[list]:
    def norm(v):
        if v is None:
            return None
        if hasattr(v, "item"):
            v = v.item()
        if isinstance(v, (bool, str)):
            return v
        try:
            return float(v)
        except (TypeError, ValueError):
            return str(v)
    rows = [[norm(v) for v in r] for r in df.itertuples(index=False, name=None)]
    return sorted(rows, key=lambda r: [(0, x) if isinstance(x, float) else (1, str(x)) for x in r])


def same_result(a, b, tol: float = 1e-9) -> bool:
    if len(a) != len(b):
        return False
    for ra, rb in zip(a, b):
        if len(ra) != len(rb):
            return False
        for x, y in zip(ra, rb):
            if isinstance(x, float) and isinstance(y, float):
                if not math.isclose(x, y, rel_tol=tol, abs_tol=1e-9):
                    return False
            elif x != y:
                return False
    return True


def _iqr(xs):
    if len(xs) < 2:
        return [xs[0], xs[0]] if xs else [None, None]
    q = statistics.quantiles(xs, n=4, method="inclusive")
    return [round(q[0], 4), round(q[2], 4)]


def worker(engine, q, target, zones, repeats, threads) -> dict:
    import psutil
    import pandas  # noqa: F401  (baseline includes the libraries)
    if engine == "polars":
        import polars  # noqa: F401
    if engine == "duckdb":
        import duckdb  # noqa: F401
    base = psutil.Process().memory_info().rss
    with RssPoller() as rp:
        t0 = time.perf_counter()
        h = load(engine, target, zones, threads)
        load_s = time.perf_counter() - t0
        times, res = [], None
        for _ in range(repeats + 1):          # first = cold, rest = warm
            t0 = time.perf_counter()
            df = query(engine, q, h)
            times.append(time.perf_counter() - t0)
            res = df
    mi = psutil.Process().memory_info()
    warm = times[1:]
    norm = normalise(res)
    return {"engine": engine, "query": q, "threads": threads, "load_s": round(load_s, 4),
            "cold_query_s": round(times[0], 4), "warm_median_s": round(statistics.median(warm), 4),
            "warm_iqr_s": _iqr(warm), "warm_runs_s": [round(t, 4) for t in warm],
            "end_to_end_s": round(load_s + times[0], 4),
            "peak_rss_mb": round((rp.peak - base) / 2**20, 1),
            "peak_wset_mb": round((mi.peak_wset - base) / 2**20, 1) if hasattr(mi, "peak_wset") else None,
            "result_rows": len(res), "result": norm,
            "result_hash": hashlib.sha256(json.dumps(norm).encode()).hexdigest()[:12]}


def _versions() -> dict:
    import duckdb
    import pandas
    import polars
    import pyarrow
    return {"duckdb": duckdb.__version__, "pandas": pandas.__version__, "polars": polars.__version__,
            "pyarrow": pyarrow.__version__}


def run(wh, sizes=(1_000_000, 10_000_000), engines=None, queries=None, repeats: int = 5, threads: int | None = None,
        timeout_s: int = 1800, log=print) -> dict:
    import platform

    import psutil

    from ..config import posix
    from . import datasets, pg

    settings = wh.settings
    datasets.export_zones(settings, wh.con)
    threads = threads or os.cpu_count()
    engines = list(engines or ENGINES)
    queries = list(queries or QUERIES)
    if "postgres" in engines and not os.environ.get("DATASCOPE_PG_DSN"):
        log("[bench A] DATASCOPE_PG_DSN not set -> skipping PostgreSQL")
        engines.remove("postgres")
    zf = datasets.zones_file(settings)
    env = {**os.environ, "POLARS_MAX_THREADS": str(threads), "OMP_NUM_THREADS": str(threads)}
    results, datasets_info, pg_info = [], {}, {}
    for n in sizes:
        f, info = datasets.build(settings, n, log, return_info=True)
        datasets_info[n] = info
        if "postgres" in engines:
            pg_info[n] = pg.load_bench(os.environ["DATASCOPE_PG_DSN"], f, zf, n, log)
        for q in queries:
            for e in engines:
                target = str(n) if e == "postgres" else posix(f)
                cmd = [sys.executable, "-m", "datascope.bench.perf", "--worker", e, q, target, posix(zf), str(repeats),
                       str(threads)]
                log(f"[bench A] n={n:,} {q} {e} ...")
                try:
                    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, env=env,
                                       cwd=str(Path(__file__).resolve().parents[2]))
                    if p.returncode != 0:
                        err = (p.stderr.strip().splitlines() or ["failed"])[-1]
                        r = {"engine": e, "query": q, "error": err[:300]}
                    else:
                        r = json.loads(p.stdout.strip().splitlines()[-1])
                except subprocess.TimeoutExpired:
                    r = {"engine": e, "query": q, "error": f"timeout after {timeout_s}s"}
                r["rows"] = n
                if e == "postgres":
                    if n in pg_info:
                        r["load_s"] = pg_info[n].get("load_s")
                    # the RSS poller only sees the Python client; PostgreSQL's memory is in the server process
                    r["peak_rss_mb"] = None
                    r["memory_note"] = "server-side, not measured"
                results.append(r)
                log(f"           -> load {r.get('load_s', '-')}s, warm {r.get('warm_median_s', r.get('error'))}s, "
                    f"{r.get('peak_rss_mb', '-')} MB")
    for r in results:
        ref = next((x for x in results if x["rows"] == r["rows"] and x["query"] == r["query"]
                    and x["engine"] == "duckdb" and "result" in x), None)
        r["consistent"] = None if ref is None or "result" not in r else same_result(r["result"], ref["result"])
    for r in results:
        r.pop("result", None)
    return {"experiment": "A_engine_performance", "created_at": datetime.now().isoformat(timespec="seconds"),
            "machine": {"cpu_count": os.cpu_count(), "ram_gb": round(psutil.virtual_memory().total / 2**30, 1),
                        "platform": platform.platform(), "processor": platform.processor(),
                        "python": platform.python_version(), "versions": _versions()},
            "threads": threads, "repeats": repeats, "queries": QUERIES, "datasets": datasets_info,
            "postgres": pg_info, "results": results,
            "notes": ["load and query timed separately; cold = first query in a fresh process (OS file cache warm)",
                      "Pandas groupby/merge are single-threaded; Arrow Parquet reading uses the thread budget"]}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--worker", nargs=6, metavar=("ENGINE", "QUERY", "TARGET", "ZONES", "REPEATS", "THREADS"))
    a = ap.parse_args()
    if a.worker:
        e, q, t, z, rep, th = a.worker
        print(json.dumps(worker(e, q, t, z, int(rep), int(th))))
