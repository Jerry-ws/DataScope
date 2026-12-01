"""Unattended runner for long LLM evaluations under a daily request quota.

Runs a list of `bench-c` invocations in order. Each one is checkpointed by bench-c itself. When a run stops on the
DAILY quota (bench-c prints `'stopped_on_quota': True`), the runner waits, sends one small probe request every
LLM_PROBE_MIN minutes (default 45) and starts the same command again once a probe succeeds; bench-c then resumes
from its checkpoint. Per-minute 429s are handled inside bench-c (back-off). Probes are logged to quota_probes.log.

    python -m datascope run-plan --plan dev      # dev checks before the final run
    python -m datascope run-plan --plan final    # sealed test set, aggregate-only output

The web server must not be running (DuckDB allows one process per database file).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from datascope.config import get_settings

ROOT = Path(__file__).resolve().parents[2]
MODEL = "gemini-3.5-flash-lite"
DEV_NEW = ["m02", "m05", "t06"] + [f"d{i:02d}" for i in range(1, 25)]
SEALED = get_settings().data_dir / "sealed" / "questions_test.yaml"

# Protocol used for the published results (reduced to fit the free-tier quota):
#   dev   a) difficulty check: zero_shot on the 24 hard dev questions + the 3 reworded ones (~27 requests)
#         b) agent_rag protocol smoke test on 10 dev questions (tool use, citations, fallback, copying; ~70 requests)
#   final sealed test, all 70 questions, the 3 systems of the two pre-registered comparisons
RAG_SMOKE = ["d01", "d09", "d12", "d14", "d18", "d23",     # hard dev questions across categories
             "d05", "d06", "d07", "d08"]                    # need zone names / payment code values
PLANS = {
    "dev": [
        ["--systems", "zero_shot", "--ids", ",".join(DEV_NEW), "--tag", "dev-v2"],
        ["--systems", "agent_rag", "--ids", ",".join(RAG_SMOKE), "--tag", "dev-v2"],
    ],
    "final": [
        ["--systems", "zero_shot,agent,agent_rag", "--questions", str(SEALED), "--tag", "final", "--quiet-items"],
    ],
    # exploratory, backfilled post-hoc (2026-11-30) with the frozen code; separate checkpoint, not in the Holm family
    "final-backfill": [
        ["--systems", "zero_shot_rag", "--questions", str(SEALED), "--tag", "final-backfill", "--quiet-items"],
    ],
}


def probe() -> tuple[bool, str]:
    """One minimal request to the evaluation model (no fallback model, no retries). True = quota available."""
    try:
        import datascope.config  # noqa: F401  (loads .env)
        from datascope.agent.llm import GeminiLLM
        llm = GeminiLLM(model=MODEL)
        llm.client.models.generate_content(model=MODEL, contents="Reply with the single word OK.")
        return True, "ok"
    except Exception as e:  # noqa: BLE001
        s = str(e)
        q = re.findall(r"quotaId'?: '([^']+)'|retryDelay'?: '([^']+)'", s)
        info = " ".join(a or f"retryDelay={b}" for a, b in q)
        return False, f"{type(e).__name__}: {s[:60]} [{info}]"


def wait_for_quota(logfile: Path, first_delay_s: float) -> None:
    """Probe every LLM_PROBE_MIN minutes until a request succeeds; each probe is logged to quota_probes.log."""
    every = float(os.environ.get("LLM_PROBE_MIN", "45")) * 60
    probes = logfile.parent / "quota_probes.log"
    started = datetime.now()
    delay = first_delay_s
    while True:
        if delay > 0:
            log(f"  next quota probe at {datetime.now() + timedelta(seconds=delay):%Y-%m-%d %H:%M}", logfile)
            time.sleep(delay)
        ok, why = probe()
        with open(probes, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %z}\t{'OK' if ok else 'FAIL'}\t{why}\n")
        if ok:
            log(f"  quota available (waited {(datetime.now() - started).total_seconds() / 60:.0f} min)", logfile)
            return
        log(f"  probe failed: {why[:120]}", logfile)
        delay = every


def log(msg: str, logfile: Path) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with open(logfile, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run(plan: str, wait_first: bool = False) -> int:
    reports = get_settings().data_dir / "reports"
    logfile = reports / f"run_plan_{plan}.log"
    if wait_first:
        log("checking the quota before starting", logfile)
        wait_for_quota(logfile, 0)
    for i, args in enumerate(PLANS[plan], 1):
        cmd = [sys.executable, "-m", "datascope", "bench-c", "--repeats", "1", "--models", MODEL, *args]
        while True:
            log(f"step {i}/{len(PLANS[plan])}: {' '.join(a for a in args if not a.endswith('.yaml'))}", logfile)
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
            p = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8")
            out = p.stdout + p.stderr
            prog = re.findall(r"\[bench C\] progress: (\{.*?\})", out)
            log(f"  exit {p.returncode}; progress {prog[-1] if prog else '(none)'}", logfile)
            if p.returncode != 0 and not prog:
                tail = "\n".join(out.strip().splitlines()[-3:])
                log(f"  ERROR (stopping plan): {tail[:400]}", logfile)
                return 1
            if "'stopped_on_quota': True" in out:
                log("  daily quota exhausted - probing for recovery", logfile)
                wait_for_quota(logfile, float(os.environ.get("LLM_PROBE_MIN", "45")) * 60)
                continue
            break
    log(f"plan '{plan}' finished", logfile)
    return 0
