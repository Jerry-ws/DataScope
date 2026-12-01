"""FastAPI backend for the DataScope workspace (serves the web UI too).

Bind to localhost only: there is no authentication, this is a single-user workbench.
"""
from __future__ import annotations

import json
import math
import threading
import traceback
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import report
from .config import PROJECT_ROOT
from .db import Warehouse
from .engine.analyses import ANALYSES, run_analysis
from .etl.pipeline import Pipeline, register_external
from .sql_workspace import QueryError, explain_analyze, run_query


def clean(o):
    """Make results JSON-safe: NaN/inf -> null, numpy scalars -> Python."""
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, np.generic):
        o = o.item()
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    return o


class SafeJSON(JSONResponse):
    def render(self, content) -> bytes:
        return super().render(clean(content))


app = FastAPI(title="DataScope", default_response_class=SafeJSON)
WH = Warehouse()
WEB = PROJECT_ROOT / "web"

# ----------------------------------------------------------------------------- background jobs
JOBS: dict[str, dict] = {}
_job_lock = threading.Lock()


def start_job(kind: str, fn, *args) -> dict:
    with _job_lock:
        busy = [j for j in JOBS.values() if j["status"] == "running" and j["kind"] != "agent"]
        if busy:
            raise HTTPException(409, f"another job is running: {busy[0]['kind']}")
        jid = uuid.uuid4().hex[:10]
        job = {"id": jid, "kind": kind, "status": "running", "log": [], "result": None, "error": None,
               "started_at": datetime.now().isoformat(timespec="seconds")}
        JOBS[jid] = job

    def log(msg):
        job["log"].append(str(msg))
        del job["log"][:-200]

    def target():
        try:
            job["result"] = clean(fn(log, *args))
            job["status"] = "done"
        except Exception as e:  # surfaced to the UI
            job["error"] = f"{type(e).__name__}: {e}"
            job["log"].append(traceback.format_exc(limit=3))
            job["status"] = "failed"
        job["finished_at"] = datetime.now().isoformat(timespec="seconds")

    threading.Thread(target=target, daemon=True).start()
    return job


@app.get("/api/jobs/{jid}")
def get_job(jid: str):
    if jid not in JOBS:
        raise HTTPException(404, "no such job")
    return JOBS[jid]


@app.get("/api/jobs")
def list_jobs():
    return sorted(JOBS.values(), key=lambda j: j["started_at"], reverse=True)[:20]


# ----------------------------------------------------------------------------- overview & catalog
@app.get("/api/overview")
def overview():
    import duckdb

    import os

    from .agent.llm import ANTHROPIC_DEFAULT_MODEL, llm_available, provider_name
    prov = provider_name()
    model = os.environ.get("LLM_MODEL") or (ANTHROPIC_DEFAULT_MODEL if prov == "anthropic" else "auto (newest Flash)")
    from pathlib import Path as _P
    dd = str(WH.settings.data_dir)
    home = str(_P.home())
    out = {"engine": f"DuckDB {duckdb.__version__}",
           "data_dir": ("~" + dd[len(home):].replace("\\", "/")) if dd.startswith(home) else dd,
           "provider": prov, "model": f"{prov}: {model}", "llm_available": llm_available(), "trips": 0}
    if WH.has_trips():
        with WH.cursor() as cur:
            n, lo, hi, rev = cur.execute(
                "SELECT count(*), min(pickup_at), max(pickup_at), sum(total_amount) FROM trips").fetchone()
            files = cur.execute("SELECT count(*), sum(rows_in) FROM etl_manifest WHERE status='ok'").fetchone()
        out.update({"trips": n, "from": lo, "to": hi, "revenue": rev, "raw_files": files[0], "raw_rows": files[1]})
    gt = WH.settings.raw_dir / "ground_truth.json"
    out["synthetic"] = gt.exists()
    return out


@app.get("/api/catalog")
def catalog():
    return WH.catalog()


@app.get("/api/raw-files")
def raw_files():
    return [{"name": p.name, "mb": round(p.stat().st_size / 2**20, 2)}
            for p in sorted(WH.settings.raw_dir.iterdir()) if p.is_file()]


# ----------------------------------------------------------------------------- ingestion
class SyntheticReq(BaseModel):
    start: str = Field("2024-01", pattern=r"^\d{4}-\d{2}$")
    months: int = Field(3, ge=1, le=24)
    rows: int = Field(1_000_000, ge=10_000, le=20_000_000)
    seed: int = 42


@app.post("/api/ingest/synthetic")
def ingest_synthetic(req: SyntheticReq):
    from .ingest.synthetic import generate

    def job(log):
        log(f"generating {req.months} months x ~{req.rows:,} trips")
        r = generate(WH.settings.raw_dir, req.start, req.months, req.rows, req.seed)
        log("done; run the pipeline to load it")
        return r
    return start_job("synthetic", job)


class NycReq(BaseModel):
    months: list[str] = Field(..., min_length=1, max_length=24)


@app.post("/api/ingest/nyc")
def ingest_nyc(req: NycReq):
    from .ingest import sources

    def job(log):
        def prog(done, total, _state={"last": 0}):
            if done - _state["last"] > 10 * 2**20 or done == total:
                _state["last"] = done
                log(f"  {done / 2**20:.0f} / {total / 2**20:.0f} MB")
        r = sources.download_tlc(WH.settings.raw_dir, req.months, prog)
        first = date.fromisoformat(min(req.months) + "-01")
        y, m = map(int, max(req.months).split("-"))
        last = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
        log("downloading hourly weather (Open-Meteo)")
        sources.download_weather(WH.settings.raw_dir, first, last)
        gt = WH.settings.raw_dir / "ground_truth.json"
        if gt.exists():
            gt.unlink()
        return r
    return start_job("nyc_download", job)


@app.post("/api/ingest/upload")
async def upload(file: UploadFile = File(...)):
    from .ingest.sources import store_upload, table_name_for
    try:
        path = store_upload(WH.settings.uploads_dir, file.filename or "upload.csv", file.file)
        return register_external(WH, path, table_name_for(path))
    except (ValueError, Exception) as e:
        raise HTTPException(400, str(e)) from e


# ----------------------------------------------------------------------------- pipeline
class PipelineReq(BaseModel):
    force: bool = False


@app.post("/api/pipeline/run")
def pipeline_run(req: PipelineReq):
    return start_job("pipeline", lambda log: Pipeline(WH, log=log).run(force=req.force))


@app.get("/api/pipeline/status")
def pipeline_status():
    with WH.cursor() as cur:
        manifest = cur.execute("SELECT * FROM etl_manifest ORDER BY file_name").df().to_dict("records")
        dq = cur.execute("""
            SELECT file_name, rule, description, action, failed_rows, total_rows,
                   round(100.0 * failed_rows / nullif(total_rows, 0), 3) AS pct
            FROM dq_results
            WHERE (file_name, checked_at) IN (SELECT file_name, max(checked_at) FROM dq_results GROUP BY 1)
            ORDER BY file_name, failed_rows DESC""").df().to_dict("records")
        lineage = cur.execute("SELECT * FROM lineage_events ORDER BY event_at DESC LIMIT 60").df().to_dict("records")
        constraints = cur.execute("""
            SELECT file_name, constraint_name, round(metric, 6) AS metric, threshold, status FROM dq_constraints
            WHERE (file_name, checked_at) IN (SELECT file_name, max(checked_at) FROM dq_constraints GROUP BY 1)
            ORDER BY status, file_name, constraint_name""").df().to_dict("records")
        alerts = cur.execute("SELECT raised_at, file_name, kind, metric, value, expected, message FROM dq_alerts "
                             "ORDER BY raised_at DESC LIMIT 50").df().to_dict("records")
        metrics = cur.execute("""
            PIVOT (SELECT file_name, metric, arg_max(value, computed_at) AS value FROM dq_metrics GROUP BY ALL)
            ON metric USING first(value) ORDER BY file_name""").df().to_dict("records")
        ol = cur.execute("SELECT event_json FROM openlineage_events ORDER BY event_time DESC LIMIT 1").fetchone()
        try:
            quarantine = cur.execute("SELECT dq_reason, count(*) AS rows FROM quarantine GROUP BY 1 ORDER BY 2 DESC"
                                     ).df().to_dict("records")
        except Exception:
            quarantine = []
    return {"manifest": manifest, "dq": dq, "lineage": lineage, "constraints": constraints, "alerts": alerts,
            "metrics": metrics, "quarantine": quarantine, "openlineage_latest": ol[0] if ol else None,
            "pending": [p.name for p in Pipeline(WH).pending_files()]}


# ----------------------------------------------------------------------------- SQL
class SqlReq(BaseModel):
    sql: str = Field(..., max_length=100_000)


@app.post("/api/sql/run")
def sql_run(req: SqlReq):
    try:
        return run_query(WH, req.sql, source="studio").to_dict()
    except QueryError as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/sql/explain")
def sql_explain(req: SqlReq):
    try:
        return explain_analyze(WH, req.sql)
    except QueryError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/sql/history")
def sql_history():
    with WH.cursor() as cur:
        return cur.execute("SELECT id, sql, source, round(elapsed_ms, 1) AS elapsed_ms, error, executed_at "
                           "FROM query_history ORDER BY id DESC LIMIT 50").df().to_dict("records")


# ----------------------------------------------------------------------------- analytics
@app.get("/api/analyses")
def analyses_list():
    return [{"id": k, "doc": (v.__doc__ or "").strip()} for k, v in ANALYSES.items()]


@app.post("/api/analyses/{name}")
def analyses_run(name: str):
    if name not in ANALYSES:
        raise HTTPException(404, "unknown analysis")
    if not WH.has_trips():
        raise HTTPException(400, "no data yet: ingest and run the pipeline first")
    try:
        return run_analysis(WH, name)
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}") from e


# ----------------------------------------------------------------------------- benchmarks
@app.get("/api/bench")
def bench_results():
    d = WH.settings.reports_dir
    return {k: report.latest(d, k) for k in ("A", "B", "C", "D", "NAB", "ANALYST")}


class BenchReq(BaseModel):
    rows: int = Field(1_000_000, ge=100_000, le=50_000_000)
    repeats: int = Field(3, ge=1, le=10)


@app.post("/api/bench/{exp}")
def bench_run(exp: str, req: BenchReq):
    if exp == "A":
        from .bench import perf
        return start_job("bench_A", lambda log: report.save(
            WH.settings.reports_dir, "A", perf.run(WH, [req.rows], None, None, req.repeats, log=log)).name)
    if exp == "NAB":
        from .bench import nab
        return start_job("nab", lambda log: report.save(
            WH.settings.reports_dir, "NAB", nab.run(WH.settings.data_dir / "nab")).name)
    if exp == "B":
        from .bench import optimize
        return start_job("bench_B", lambda log: report.save(
            WH.settings.reports_dir, "B", optimize.run(WH, req.rows, req.repeats, log=log)).name)
    if exp == "D":
        def job(log):
            res = []
            for n in ANALYSES:
                log(f"running {n}")
                res.append(run_analysis(WH, n))
            return report.save(WH.settings.reports_dir, "D", {"experiment": "D_analyses", "analyses": clean(res)}).name
        return start_job("bench_D", job)
    raise HTTPException(400, "experiment C calls the Claude API for 92 runs; start it from the CLI: python -m datascope bench-c")


@app.get("/api/report.md")
def report_md():
    md = report.render(WH.settings.reports_dir)
    return JSONResponse({"markdown": md})


# ----------------------------------------------------------------------------- AI analyst
class AskReq(BaseModel):
    question: str = Field(..., min_length=2, max_length=4000)
    context: list[dict] = Field(default_factory=list, max_length=20)   # [{question, answer}] earlier turns
    use_rag: bool = True                                                 # search_docs / search_examples tools


@app.post("/api/agent/ask")
def agent_ask(req: AskReq):
    from .agent.analyst import AnalystAgent
    from .agent.llm import LLMUnavailable
    try:
        rag = None
        if req.use_rag:
            from .agent.rag import KnowledgeBase
            rag = KnowledgeBase.default(WH)
        agent = AnalystAgent(WH, rag=rag)
    except LLMUnavailable as e:
        raise HTTPException(503, str(e)) from e
    history = []
    for turn in req.context[-6:]:   # plain-text memory of earlier turns
        history += [{"role": "user", "content": str(turn.get("question", ""))[:4000]},
                    {"role": "assistant", "content": str(turn.get("answer", ""))[:8000] or "(no answer)"}]
    return agent.run(req.question, history=history).to_dict()


# ----------------------------------------------------------------------------- static UI
@app.get("/")
def index():
    return FileResponse(WEB / "index.html")


app.mount("/static", StaticFiles(directory=str(WEB)), name="static")


# ----------------------------------------------------------------------------- generic data cleaning
CLEAN_DIR = WH.settings.data_dir / "cleaned"


def _upload_path(name: str) -> Path:
    from .ingest.sources import SAFE_NAME
    p = WH.settings.uploads_dir / SAFE_NAME.sub("_", Path(name).name)
    if not p.exists() or p.suffix.lower() not in (".csv", ".parquet"):
        raise HTTPException(404, f"no uploaded file {name}")
    return p


@app.post("/api/clean/upload")
async def clean_upload(file: UploadFile = File(...)):
    """Store a CSV/Parquet upload and return its profile and suggested cleaning rules (nothing is changed)."""
    from . import cleaning
    from .ingest.sources import store_upload
    try:
        path = store_upload(WH.settings.uploads_dir, file.filename or "upload.csv", file.file)
        prof = cleaning.profile(path, WH.settings.data_dir)
        return {"dataset": path.name, "profile": prof, "rules": cleaning.suggest_rules(prof)}
    except (ValueError, Exception) as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}") from e


@app.get("/api/clean/datasets")
def clean_datasets():
    return [{"dataset": p.name, "mb": round(p.stat().st_size / 2**20, 2)}
            for p in sorted(WH.settings.uploads_dir.glob("*")) if p.suffix.lower() in (".csv", ".parquet")]


class SuggestReq(BaseModel):
    target: str | None = None


@app.post("/api/clean/{dataset}/suggest")
def clean_suggest(dataset: str, req: SuggestReq):
    from . import cleaning
    prof = cleaning.profile(_upload_path(dataset), WH.settings.data_dir)
    return {"dataset": dataset, "profile": prof, "rules": cleaning.suggest_rules(prof, req.target)}


class MLReq(BaseModel):
    target: str
    split_column: str | None = None


@app.post("/api/clean/{dataset}/ml_checks")
def clean_ml_checks(dataset: str, req: MLReq):
    from . import cleaning
    try:
        return cleaning.ml_checks(_upload_path(dataset), req.target, WH.settings.data_dir,
                                  split_column=req.split_column or None)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


class ApplyReq(BaseModel):
    rules: list[dict] = Field(..., max_length=2000)


@app.post("/api/clean/{dataset}/apply")
def clean_apply(dataset: str, req: ApplyReq):
    from . import cleaning
    try:
        rep = cleaning.apply_rules(_upload_path(dataset), req.rules, CLEAN_DIR, WH.settings.data_dir, wh=WH,
                                   dataset_name=Path(dataset).stem)
    except Exception as e:
        raise HTTPException(400, f"{type(e).__name__}: {e}") from e
    return rep


@app.get("/api/clean/{dataset}/runs")
def clean_runs(dataset: str):
    d = CLEAN_DIR / Path(dataset).stem
    out = []
    for r in sorted(d.glob("*/report.json"), reverse=True) if d.exists() else []:
        rep = json.loads(r.read_text(encoding="utf-8"))
        out.append({k: rep[k] for k in ("run_id", "created_at", "rows_in", "rows_out", "quarantined")})
    return out


@app.get("/api/clean/{dataset}/runs/{run_id}/download/{kind}")
def clean_download(dataset: str, run_id: str, kind: str):
    import re as _re
    if not _re.fullmatch(r"[0-9A-Za-z_-]+", run_id):
        raise HTTPException(400, "bad run id")
    files = {"parquet": "clean.parquet", "csv": "clean.csv", "quarantine": "quarantine.parquet",
             "report": "report.json", "rules": "rules.json"}
    if kind not in files:
        raise HTTPException(400, "kind must be one of " + ", ".join(files))
    p = CLEAN_DIR / Path(dataset).stem / run_id / files[kind]
    if not p.exists():
        raise HTTPException(404, "not found")
    return FileResponse(p, filename=f"{Path(dataset).stem}_{run_id}_{files[kind]}")
