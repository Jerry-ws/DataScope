"""Incremental ETL: raw TLC-format Parquet -> validated, de-duplicated, partitioned Parquet.

Each raw file passes through:
  1. fingerprint check       skip files already processed unless forced (incremental load)
  2. staging                 load into a temp table
  3. row-level rules         each row gets the FIRST rule it violates (or NULL); duplicates flagged
  4. publish                 valid rows -> clean/trips/year=/month=  (sorted, zstd, atomic rename)
                             rejected rows -> clean/quarantine/year=/month= with a `dq_reason` column
                             (quarantined, not deleted - Deequ-style: bad data stays inspectable)
  5. batch metrics           row counts, null rates, means, quarantine rate -> dq_metrics (history)
  6. metric anomaly check    each metric vs. the history of earlier batches -> dq_alerts
  7. constraint suite        declarative constraints verified on the PUBLISHED partition -> dq_constraints
  8. manifest + lineage      manifest row, lineage_events, and an OpenLineage RunEvent with column lineage

References: Schelter et al., "Automating Large-Scale Data Quality Verification", VLDB 2018 (Deequ);
OpenLineage spec (openlineage.io) for the run/job/dataset/facet event model.
"""
from __future__ import annotations

import json
import re
import statistics
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..config import posix
from ..db import Warehouse

RAW_PATTERN = re.compile(r"yellow_tripdata_(\d{4})-(\d{2})\.parquet$")
OL_NAMESPACE = "datascope"
OL_PRODUCER = "https://github.com/datascope/datascope"
OL_SCHEMA = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent"


@dataclass(frozen=True)
class Rule:
    name: str
    description: str
    action: str          # quarantine | impute
    predicate: str       # SQL: TRUE when the row violates the rule


RULES: list[Rule] = [
    Rule("missing_timestamps", "pickup or dropoff timestamp is NULL", "quarantine",
         "tpep_pickup_datetime IS NULL OR tpep_dropoff_datetime IS NULL"),
    Rule("out_of_period", "pickup outside the file's month", "quarantine",
         "tpep_pickup_datetime < $start OR tpep_pickup_datetime >= $end"),
    Rule("non_positive_duration", "dropoff at or before pickup", "quarantine",
         "tpep_dropoff_datetime <= tpep_pickup_datetime"),
    Rule("excessive_duration", "trip longer than 6 hours", "quarantine",
         "date_diff('second', tpep_pickup_datetime, tpep_dropoff_datetime) > 6*3600"),
    Rule("negative_amount", "fare_amount or total_amount negative", "quarantine",
         "fare_amount < 0 OR total_amount < 0"),
    Rule("non_positive_distance", "trip_distance <= 0", "quarantine", "trip_distance <= 0 OR trip_distance IS NULL"),
    Rule("excessive_distance", "trip_distance > 200 miles", "quarantine", "trip_distance > 200"),
    Rule("impossible_speed", "average speed > 90 mph", "quarantine",
         "trip_distance / nullif(date_diff('second', tpep_pickup_datetime, tpep_dropoff_datetime), 0) * 3600 > 90"),
    Rule("unknown_zone", "pickup/dropoff zone not in zone lookup", "quarantine",
         "PULocationID NOT IN (SELECT zone_id FROM zones) OR DOLocationID NOT IN (SELECT zone_id FROM zones)"),
    Rule("missing_passenger_count", "passenger_count NULL or 0", "impute",
         "passenger_count IS NULL OR passenger_count = 0"),
]
DEDUPE_KEY = ("VendorID, tpep_pickup_datetime, tpep_dropoff_datetime, PULocationID, DOLocationID, "
              "trip_distance, fare_amount, total_amount")

# Declarative constraints checked on the published partition: (name, metric SQL over `t`, op, threshold)
CONSTRAINTS = [
    ("completeness(pickup_at)", "avg(CASE WHEN pickup_at IS NOT NULL THEN 1 ELSE 0 END)", ">=", 1.0),
    ("completeness(passenger_count)", "avg(CASE WHEN passenger_count IS NOT NULL THEN 1 ELSE 0 END)", ">=", 1.0),
    ("uniqueness(trip_id)", "count(DISTINCT trip_id) / count(*)", ">=", 1.0),
    ("is_non_negative(fare_amount)", "avg(CASE WHEN fare_amount >= 0 THEN 1 ELSE 0 END)", ">=", 1.0),
    ("compliance(dropoff_at > pickup_at)", "avg(CASE WHEN dropoff_at > pickup_at THEN 1 ELSE 0 END)", ">=", 1.0),
    ("compliance(pickup in partition month)", "avg(CASE WHEN year(pickup_at) = $y AND month(pickup_at) = $m THEN 1 ELSE 0 END)", ">=", 1.0),
    ("compliance(avg_speed_mph <= 90)", "avg(CASE WHEN avg_speed_mph <= 90 THEN 1 ELSE 0 END)", ">=", 1.0),
    ("compliance(passenger_imputed share <= 10%)", "avg(CASE WHEN passenger_imputed THEN 1 ELSE 0 END)", "<=", 0.10),
    ("size(rows) >= 1000", "count(*)", ">=", 1000),
]

# Batch metrics tracked over time; an alert fires when a batch deviates > 4 sigma from earlier batches
# (needs >= 3 earlier batches) or exceeds an absolute bound.
METRICS = {
    "rows_in": "count(*)",
    "null_rate_passenger_count": "avg(CASE WHEN passenger_count IS NULL THEN 1 ELSE 0 END)",
    "mean_fare_amount": "avg(fare_amount)",
    "mean_trip_distance": "avg(trip_distance)",
    "mean_total_amount": "avg(total_amount)",
}
ABSOLUTE_BOUNDS = {"quarantine_rate": 0.05}

# Column-level lineage for the clean output (OpenLineage columnLineage facet)
COLUMN_LINEAGE = {
    "trip_id": ([], "surrogate key: year*1e10 + month*1e8 + row_number() over pickup order"),
    "vendor_id": (["VendorID"], "cast"),
    "pickup_at": (["tpep_pickup_datetime"], "cast"),
    "dropoff_at": (["tpep_dropoff_datetime"], "cast"),
    "pickup_date": (["tpep_pickup_datetime"], "date part"),
    "pickup_hour": (["tpep_pickup_datetime"], "hour()"),
    "pickup_dow": (["tpep_pickup_datetime"], "isodow()"),
    "passenger_count": (["passenger_count"], "NULL/0 imputed to 1"),
    "passenger_imputed": (["passenger_count"], "flag: value was imputed"),
    "trip_distance": (["trip_distance"], "cast"),
    "pu_zone_id": (["PULocationID"], "cast"),
    "do_zone_id": (["DOLocationID"], "cast"),
    "payment_type": (["payment_type"], "cast"),
    "fare_amount": (["fare_amount"], "cast"),
    "tip_amount": (["tip_amount"], "cast"),
    "tolls_amount": (["tolls_amount"], "cast"),
    "total_amount": (["total_amount"], "cast"),
    "cbd_congestion_fee": (["cbd_congestion_fee"], "cast; 0 when the source file predates the fee"),
    "duration_min": (["tpep_pickup_datetime", "tpep_dropoff_datetime"], "date_diff seconds / 60"),
    "avg_speed_mph": (["trip_distance", "tpep_pickup_datetime", "tpep_dropoff_datetime"], "distance / hours"),
}


def _fingerprint(p: Path) -> str:
    st = p.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def _sub(sql: str, start: str, end: str) -> str:
    return sql.replace("$start", f"TIMESTAMP '{start}'").replace("$end", f"TIMESTAMP '{end}'")


class Pipeline:
    def __init__(self, wh: Warehouse, log=print):
        self.wh = wh
        self.s = wh.settings
        self.log = log

    # -- dimensions ---------------------------------------------------------
    def load_dimensions(self, run_id: str) -> None:
        con = self.wh.con
        zones_csv = self.s.raw_dir / "taxi_zone_lookup.csv"
        if zones_csv.exists():
            con.execute(f"""
                CREATE OR REPLACE TABLE zones AS
                SELECT CAST(LocationID AS INTEGER) AS zone_id, Borough AS borough, Zone AS zone,
                       service_zone
                FROM read_csv_auto('{posix(zones_csv)}', header = true)
            """)
            n = con.execute("SELECT count(*) FROM zones").fetchone()[0]
            self._lineage(run_id, "load_dimension", zones_csv.name, "zones", n, n, "CSV -> table")
            self._register("zones", "dimension", posix(zones_csv), "Taxi zone lookup: zone_id -> borough, zone name")
        wx = self.s.raw_dir / "weather_hourly.parquet"
        if wx.exists():
            con.execute(f"""
                CREATE OR REPLACE TABLE weather_hourly AS
                SELECT CAST(ts AS TIMESTAMP) AS ts,
                       CAST(temperature_c AS DOUBLE) AS temperature_c,
                       CAST(precipitation_mm AS DOUBLE) AS precipitation_mm,
                       coalesce(precipitation_mm, 0) >= 0.1 AS is_rain
                FROM read_parquet('{posix(wx)}')
            """)
            n = con.execute("SELECT count(*) FROM weather_hourly").fetchone()[0]
            self._lineage(run_id, "load_dimension", wx.name, "weather_hourly", n, n,
                          "Parquet -> table; derived is_rain = precipitation >= 0.1 mm")
            self._register("weather_hourly", "dimension", posix(wx),
                           "Hourly NYC weather; join on date_trunc('hour', pickup_at) = ts")

    # -- facts --------------------------------------------------------------
    def pending_files(self, force: bool = False) -> list[Path]:
        files = sorted(p for p in self.s.raw_dir.glob("yellow_tripdata_*.parquet") if RAW_PATTERN.search(p.name))
        if force:
            return files
        done = dict(self.wh.con.execute(
            "SELECT file_name, fingerprint FROM etl_manifest WHERE status = 'ok'").fetchall())
        return [p for p in files if done.get(p.name) != _fingerprint(p)]

    def run(self, force: bool = False) -> dict:
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        t0 = time.perf_counter()
        results = []
        with self.wh.write_lock:
            self.load_dimensions(run_id)
            if not self.wh.con.execute(
                    "SELECT count(*) FROM information_schema.tables WHERE table_name='zones'").fetchone()[0]:
                raise RuntimeError("zone lookup missing: put taxi_zone_lookup.csv in raw/ first")
            pending = self.pending_files(force)
            skipped = len(sorted(self.s.raw_dir.glob("yellow_tripdata_*.parquet"))) - len(pending)
            for p in pending:
                results.append(self._process_file(p, run_id))
        self.wh.refresh_views()
        self._register("trips", "fact", posix(self.s.trips_dir),
                       "Cleaned taxi trips, Hive-partitioned by year/month (view over Parquet)")
        alerts = self.wh.con.execute("SELECT count(*) FROM dq_alerts WHERE run_id = ?", [run_id]).fetchone()[0]
        return {"run_id": run_id, "processed": results, "skipped_unchanged": skipped, "alerts": alerts,
                "elapsed_s": round(time.perf_counter() - t0, 2)}

    def _process_file(self, path: Path, run_id: str) -> dict:
        con = self.wh.con
        y, m = map(int, RAW_PATTERN.search(path.name).groups())
        start = f"{y}-{m:02d}-01 00:00:00"
        end = f"{y + (m == 12)}-{m % 12 + 1:02d}-01 00:00:00"
        started = datetime.now(timezone.utc)
        self.log(f"[etl] {path.name}: staging")
        t0 = time.perf_counter()
        con.execute(f"CREATE OR REPLACE TEMP TABLE stg AS SELECT * FROM read_parquet('{posix(path)}')")
        cols = {c[0] for c in con.execute("SELECT * FROM stg LIMIT 0").description}
        fee = "CAST(coalesce(cbd_congestion_fee, 0) AS DOUBLE)" if "cbd_congestion_fee" in cols else "0.0"
        total = con.execute("SELECT count(*) FROM stg").fetchone()[0]
        self._lineage(run_id, "stage", path.name, "stg", total, total, "raw Parquet -> staging")

        # 1) rule profile (one pass) - counts every violation, including rows violating several rules
        sums = ",\n".join(f"sum(CASE WHEN {_sub(r.predicate, start, end)} THEN 1 ELSE 0 END)" for r in RULES)
        counts = con.execute(f"SELECT {sums} FROM stg").fetchone()

        # 2) label each row with the first rule it violates (duplicates last)
        case = "CASE " + " ".join(f"WHEN coalesce({_sub(r.predicate, start, end)}, false) THEN '{r.name}'"
                                  for r in RULES if r.action == "quarantine")
        case += " WHEN _dup > 1 THEN 'duplicate_rows' ELSE NULL END"
        con.execute(f"""
            CREATE OR REPLACE TEMP TABLE labelled AS
            SELECT *, {case} AS dq_reason FROM (
              SELECT *, row_number() OVER (PARTITION BY {DEDUPE_KEY} ORDER BY tpep_pickup_datetime) AS _dup FROM stg)
        """)
        dup = con.execute("SELECT count(*) FROM labelled WHERE _dup > 1").fetchone()[0]
        now = datetime.now()
        rows = [(run_id, path.name, r.name, r.description, r.action, int(c or 0), total, now)
                for r, c in zip(RULES, counts)]
        rows.append((run_id, path.name, "duplicate_rows", "exact duplicate on trip key columns", "quarantine",
                     int(dup), total, now))
        con.executemany("INSERT INTO dq_results VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)

        # 3) publish clean rows
        out_dir = self.s.trips_dir / f"year={y}" / f"month={m}"
        out_dir.mkdir(parents=True, exist_ok=True)
        final, tmp = out_dir / "part-0.parquet", out_dir / "part-0.parquet.tmp"
        base_id = y * 10**10 + m * 10**8
        con.execute(f"""
            COPY (
              SELECT
                {base_id} + row_number() OVER (ORDER BY tpep_pickup_datetime, PULocationID) AS trip_id,
                CAST(VendorID AS INTEGER)                          AS vendor_id,
                CAST(tpep_pickup_datetime AS TIMESTAMP)            AS pickup_at,
                CAST(tpep_dropoff_datetime AS TIMESTAMP)           AS dropoff_at,
                CAST(tpep_pickup_datetime AS DATE)                 AS pickup_date,
                CAST(hour(tpep_pickup_datetime) AS TINYINT)        AS pickup_hour,
                CAST(isodow(tpep_pickup_datetime) AS TINYINT)      AS pickup_dow,
                CAST(coalesce(nullif(passenger_count, 0), 1) AS TINYINT) AS passenger_count,
                (passenger_count IS NULL OR passenger_count = 0)   AS passenger_imputed,
                CAST(trip_distance AS DOUBLE)                      AS trip_distance,
                CAST(PULocationID AS INTEGER)                      AS pu_zone_id,
                CAST(DOLocationID AS INTEGER)                      AS do_zone_id,
                CAST(payment_type AS TINYINT)                      AS payment_type,
                CAST(fare_amount AS DOUBLE)                        AS fare_amount,
                CAST(tip_amount AS DOUBLE)                         AS tip_amount,
                CAST(tolls_amount AS DOUBLE)                       AS tolls_amount,
                CAST(total_amount AS DOUBLE)                       AS total_amount,
                {fee}                                              AS cbd_congestion_fee,
                round(date_diff('second', tpep_pickup_datetime, tpep_dropoff_datetime) / 60.0, 2) AS duration_min,
                round(trip_distance / (date_diff('second', tpep_pickup_datetime, tpep_dropoff_datetime) / 3600.0), 2)
                                                                   AS avg_speed_mph
              FROM labelled WHERE dq_reason IS NULL
              ORDER BY pickup_at
            ) TO '{posix(tmp)}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 122880)
        """)
        tmp.replace(final)

        # 4) quarantine rejected rows (raw columns + reason), never silently deleted
        qdir = self.s.clean_dir / "quarantine" / f"year={y}" / f"month={m}"
        qdir.mkdir(parents=True, exist_ok=True)
        qfile = qdir / "part-0.parquet"
        con.execute(f"""COPY (SELECT * EXCLUDE (_dup), '{path.name}' AS source_file, '{run_id}' AS run_id
                              FROM labelled WHERE dq_reason IS NOT NULL)
                        TO '{posix(qfile)}' (FORMAT parquet, COMPRESSION zstd)""")
        out_rows = con.execute(f"SELECT count(*) FROM read_parquet('{posix(final)}')").fetchone()[0]
        quarantined = total - out_rows

        # 5) batch metrics + 6) anomaly check against history of earlier batches
        mvals = dict(zip(METRICS, con.execute(f"SELECT {', '.join(METRICS.values())} FROM stg").fetchone()))
        mvals["rows_out"] = out_rows
        mvals["quarantine_rate"] = quarantined / total if total else 0.0
        self._metrics_and_alerts(run_id, path.name, mvals)

        # 7) constraint suite on the published partition
        self._verify_constraints(run_id, path.name, final, y, m)

        con.execute("DROP TABLE stg")
        con.execute("DROP TABLE labelled")
        elapsed = round(time.perf_counter() - t0, 2)
        out_rel = posix(final.relative_to(self.s.data_dir))
        self._lineage(run_id, "clean_dedupe_enrich", "stg", out_rel, total, out_rows,
                      f"{quarantined} rows quarantined ({len([r for r in RULES if r.action == 'quarantine'])} rules "
                      f"+ dedupe); imputed passenger_count; derived duration/speed/date parts")
        self._lineage(run_id, "quarantine", "stg", posix(qfile.relative_to(self.s.data_dir)), total, quarantined,
                      "rejected rows with dq_reason")
        self._openlineage(run_id, path, final, qfile, total, out_rows, quarantined, started)
        con.execute("INSERT OR REPLACE INTO etl_manifest VALUES (?, ?, ?, ?, ?, ?, ?, 'ok')",
                    [path.name, _fingerprint(path), total, out_rows, posix(final), run_id, datetime.now()])
        self.log(f"[etl] {path.name}: {total:,} -> {out_rows:,} rows ({quarantined:,} quarantined) in {elapsed}s")
        return {"file": path.name, "rows_in": total, "rows_out": out_rows, "quarantined": quarantined,
                "elapsed_s": elapsed}

    # -- data quality -------------------------------------------------------
    def _metrics_and_alerts(self, run_id: str, file_name: str, mvals: dict) -> None:
        con, now = self.wh.con, datetime.now()
        for metric, value in mvals.items():
            value = float(value or 0)
            hist = [v for (v,) in con.execute(
                "SELECT value FROM (SELECT file_name, arg_max(value, computed_at) AS value FROM dq_metrics "
                "WHERE metric = ? AND file_name <> ? GROUP BY file_name)", [metric, file_name]).fetchall()]
            con.execute("INSERT INTO dq_metrics VALUES (?, ?, ?, ?, ?)", [run_id, file_name, metric, value, now])
            if metric in ABSOLUTE_BOUNDS and value > ABSOLUTE_BOUNDS[metric]:
                self._alert(run_id, file_name, "threshold", metric, value, f"<= {ABSOLUTE_BOUNDS[metric]}",
                            f"{metric} = {value:.4f} exceeds bound {ABSOLUTE_BOUNDS[metric]}")
            if len(hist) >= 3 and metric not in ("rows_in", "rows_out"):
                mu, sd = statistics.mean(hist), statistics.stdev(hist)
                z = (value - mu) / sd if sd > 0 else 0.0
                if abs(z) > 4:
                    self._alert(run_id, file_name, "metric_anomaly", metric, value, f"{mu:.4f} +/- {sd:.4f}",
                                f"{metric} = {value:.4f} is {z:+.1f} sigma from {len(hist)} earlier batches")

    def _verify_constraints(self, run_id: str, file_name: str, part: Path, y: int, m: int) -> None:
        con, now = self.wh.con, datetime.now()
        exprs = [sql.replace("$y", str(y)).replace("$m", str(m)) for _, sql, _, _ in CONSTRAINTS]
        vals = con.execute(f"SELECT {', '.join(exprs)} FROM read_parquet('{posix(part)}') t").fetchone()
        for (name, _, op, thr), v in zip(CONSTRAINTS, vals):
            v = float(v or 0)
            ok = v >= thr - 1e-12 if op == ">=" else v <= thr + 1e-12
            con.execute("INSERT INTO dq_constraints VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [run_id, file_name, name, v, f"{op} {thr}", "pass" if ok else "FAIL", now])
            if not ok:
                self._alert(run_id, file_name, "constraint", name, v, f"{op} {thr}", f"constraint {name} failed: {v}")

    def _alert(self, run_id, file_name, kind, metric, value, expected, message):
        self.wh.con.execute("INSERT INTO dq_alerts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            [run_id, file_name, kind, metric, value, expected, message, datetime.now()])
        self.log(f"[dq] ALERT {file_name}: {message}")

    # -- lineage ------------------------------------------------------------
    def _openlineage(self, run_id, src: Path, out: Path, qfile: Path, rows_in, rows_out, quarantined, started):
        con = self.wh.con
        in_fields = [{"name": c[0], "type": str(c[1])} for c in
                     con.execute(f"SELECT * FROM read_parquet('{posix(src)}') LIMIT 0").description]
        out_fields = [{"name": c[0], "type": str(c[1])} for c in
                      con.execute(f"SELECT * FROM read_parquet('{posix(out)}') LIMIT 0").description]
        src_name = posix(src.relative_to(self.s.data_dir))

        def col_facet():
            fields = {}
            for col, (inputs, desc) in COLUMN_LINEAGE.items():
                fields[col] = {"inputFields": [{"namespace": OL_NAMESPACE, "name": src_name, "field": f}
                                               for f in inputs if f in {x["name"] for x in in_fields}],
                               "transformationDescription": desc,
                               "transformationType": "IDENTITY" if desc == "cast" else "TRANSFORMATION"}
            return {"_producer": OL_PRODUCER, "_schemaURL":
                    "https://openlineage.io/spec/facets/1-1-0/ColumnLineageDatasetFacet.json", "fields": fields}

        schema = lambda fs: {"_producer": OL_PRODUCER,  # noqa: E731
                             "_schemaURL": "https://openlineage.io/spec/facets/1-1-1/SchemaDatasetFacet.json",
                             "fields": fs}
        event = {
            "eventType": "COMPLETE",
            "eventTime": datetime.now(timezone.utc).isoformat(),
            "producer": OL_PRODUCER,
            "schemaURL": OL_SCHEMA,
            "run": {"runId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{run_id}/{src.name}")),
                    "facets": {"nominalTime": {"_producer": OL_PRODUCER, "_schemaURL":
                               "https://openlineage.io/spec/facets/1-0-0/NominalTimeRunFacet.json",
                               "nominalStartTime": started.isoformat()},
                               "datascope_run": {"_producer": OL_PRODUCER, "_schemaURL": OL_PRODUCER,
                                                 "pipelineRunId": run_id}}},
            "job": {"namespace": OL_NAMESPACE, "name": "etl.clean_trips",
                    "facets": {"sql": {"_producer": OL_PRODUCER, "_schemaURL":
                               "https://openlineage.io/spec/facets/1-0-1/SQLJobFacet.json",
                               "query": "staging -> rule labelling -> dedupe -> enrich -> partitioned Parquet"}}},
            "inputs": [{"namespace": OL_NAMESPACE, "name": src_name,
                        "facets": {"schema": schema(in_fields)},
                        "inputFacets": {"dataQualityMetrics": {
                            "_producer": OL_PRODUCER, "_schemaURL":
                            "https://openlineage.io/spec/facets/1-0-2/DataQualityMetricsInputDatasetFacet.json",
                            "rowCount": rows_in}}}],
            "outputs": [
                {"namespace": OL_NAMESPACE, "name": posix(out.relative_to(self.s.data_dir)),
                 "facets": {"schema": schema(out_fields), "columnLineage": col_facet()},
                 "outputFacets": {"outputStatistics": {"_producer": OL_PRODUCER, "_schemaURL":
                                  "https://openlineage.io/spec/facets/1-0-2/OutputStatisticsOutputDatasetFacet.json",
                                  "rowCount": rows_out}}},
                {"namespace": OL_NAMESPACE, "name": posix(qfile.relative_to(self.s.data_dir)),
                 "facets": {}, "outputFacets": {"outputStatistics": {"_producer": OL_PRODUCER, "_schemaURL":
                            "https://openlineage.io/spec/facets/1-0-2/OutputStatisticsOutputDatasetFacet.json",
                            "rowCount": quarantined}}},
            ],
        }
        text = json.dumps(event, indent=2)
        ol_dir = self.s.data_dir / "lineage"
        ol_dir.mkdir(exist_ok=True)
        (ol_dir / f"{run_id}_{src.stem}.json").write_text(text, encoding="utf-8")
        con.execute("INSERT INTO openlineage_events VALUES (?, ?, ?, ?, ?)",
                    [run_id, event["job"]["name"], "COMPLETE", text, datetime.now()])

    # -- helpers ------------------------------------------------------------
    def _lineage(self, run_id, step, source, target, rin, rout, detail):
        self.wh.con.execute("INSERT INTO lineage_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            [run_id, step, source, target, rin, rout, detail, datetime.now()])

    def _register(self, name, kind, location, description):
        self.wh.con.execute("INSERT OR REPLACE INTO datasets VALUES (?, ?, ?, ?, ?)",
                            [name, kind, location, description, datetime.now()])


def register_external(wh: Warehouse, path: Path, name: str) -> dict:
    reader = "read_parquet" if path.suffix.lower() == ".parquet" else "read_csv_auto"
    with wh.write_lock:
        wh.con.execute(f'CREATE OR REPLACE VIEW "{name}" AS SELECT * FROM {reader}(\'{posix(path)}\')')
        n = wh.con.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
        wh.con.execute("INSERT OR REPLACE INTO datasets VALUES (?, 'external', ?, ?, ?)",
                       [name, str(path), f"Uploaded file {path.name}", datetime.now()])
        wh.con.execute("INSERT INTO lineage_events VALUES ('upload', 'register_external', ?, ?, ?, ?, ?, ?)",
                       [path.name, name, n, n, f"{reader} view", datetime.now()])
    return {"name": name, "rows": n}
