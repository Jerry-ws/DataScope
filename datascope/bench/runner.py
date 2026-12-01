"""Unattended runner for long LLM evaluations on a free-tier quota.

Runs a list of `bench-c` invocations in order. Each one is checkpointed by bench-c itself; when a run stops on the
DAILY quota (bench-c prints `'stopped_on_quota': True`), the runner sleeps until the next quota reset and starts the
same command again, which resumes from the checkpoint. Per-minute 429s are handled inside bench-c (back-off).

    python -m datascope run-plan --plan dev      # dev set: finish agent, baselines on new questions, RAG systems
    python -m datascope run-plan --plan final    # sealed test set, 4 systems, aggregate-only output

After a daily-quota stop the runner does not assume a reset time (the observed free-tier behaviour did not match
"midnight Pacific"): it sends one tiny probe request every LLM_PROBE_MIN minutes (default 45) and resumes as soon as a
probe succeeds. Every probe is logged to `quota_probes.log`, so the real reset rule can be read off afterwards.
The web server must not be running (DuckDB allows one process per database file).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from datascope.config import get_settings

ROOT = Path(__file__).resolve().parents[2]
MODEL = "gemini-3.5-flash-lite"
DEV_NEW = ["m02", "m05", "t06"] + [f"d{i:02d}" for i in range(1, 25)]
SEALED = get_settings().data_dir / "sealed" / "questions_test.yaml"

# Reduced protocol (free-tier quota; see README "Scope reductions"):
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


def next_reset(now: datetime | None = None) -> datetime:
    hh, mm = map(int, os.environ.get("LLM_QUOTA_RESET_UTC", "08:05").split(":"))
    now = now or datetime.now(timezone.utc)
    t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return t if t > now else t + timedelta(days=1)


KEY_VARS = ("GEMINI_API_KEY",) + tuple(f"GEMINI_API_KEY_{i}" for i in range(2, 10))


def fingerprint(key: str) -> str:
    """sha256 prefix of an API key - identifies the Google project/quota in logs without revealing the key."""
    import hashlib
    return hashlib.sha256(key.encode()).hexdigest()[:8] if key else "none"


def read_keys() -> list[str]:
    """API keys in priority order: GEMINI_API_KEY, then the optional GEMINI_API_KEY_2. On Windows they are re-read
    from the *user* environment each time (a key changed with setx is invisible to already-running processes)."""
    keys = []
    for var in KEY_VARS:
        val = ""
        if sys.platform == "win32":
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                    val, _ = winreg.QueryValueEx(k, var)
            except OSError:
                val = ""
        val = val or os.environ.get(var, "")
        if val and val not in keys:
            keys.append(val)
    return keys


def use_key(key: str) -> None:
    os.environ["GEMINI_API_KEY"] = key        # inherited by the bench-c subprocess


def probe(key: str | None = None) -> tuple[bool, str]:
    """One minimal request to the evaluation model (no fallback model, no retries). True = quota available."""
    try:
        import datascope.config  # noqa: F401  (loads .env)
        from datascope.agent.llm import GeminiLLM
        if key:
            use_key(key)
        llm = GeminiLLM(model=MODEL)
        llm.client.models.generate_content(model=MODEL, contents="Reply with the single word OK.")
        return True, "ok"
    except Exception as e:  # noqa: BLE001
        s = str(e)
        q = re.findall(r"quotaId'?: '([^']+)'|retryDelay'?: '([^']+)'", s)
        info = " ".join(a or f"retryDelay={b}" for a, b in q)
        return False, f"{type(e).__name__}: {s[:60]} [{info}]"


def wait_for_quota(logfile: Path, first_delay_s: float) -> str:
    """Probe every configured key (every LLM_PROBE_MIN minutes) until one succeeds; switch to it and return its
    fingerprint. Each probe is logged to quota_probes.log with the key fingerprint, so reset times can be inferred."""
    every = float(os.environ.get("LLM_PROBE_MIN", "45")) * 60
    probes = logfile.parent / "quota_probes.log"
    started = datetime.now()
    delay = first_delay_s
    while True:
        if delay > 0:
            log(f"  next quota probe at {datetime.now() + timedelta(seconds=delay):%Y-%m-%d %H:%M}", logfile)
            time.sleep(delay)
        keys = read_keys()
        for key in keys:
            ok, why = probe(key)
            fp = fingerprint(key)
            with open(probes, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %z}\tkey {fp}\t{'OK' if ok else 'FAIL'}\t{why}\n")
            if ok:
                use_key(key)
                log(f"  quota available on key {fp} (waited {(datetime.now() - started).total_seconds() / 60:.0f} min)", logfile)
                return fp
            log(f"  probe key {fp} failed: {why[:110]}", logfile)
        if not keys:
            log("  no GEMINI_API_KEY configured", logfile)
        delay = every


def log(msg: str, logfile: Path) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with open(logfile, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def run(plan: str, wait_first: bool = False) -> int:
    reports = get_settings().data_dir / "reports"
    logfile = reports / f"run_plan_{plan}.log"
    keys = read_keys()
    use_key(keys[0]) if keys else None
    fp = fingerprint(keys[0]) if keys else "none"
    log(f"{len(keys)} API key(s) configured: {', '.join(fingerprint(k) for k in keys)} (sha256 prefixes)", logfile)
    if wait_first:
        log("checking the quota before starting", logfile)
        fp = wait_for_quota(logfile, 0)
    for i, args in enumerate(PLANS[plan], 1):
        cmd = [sys.executable, "-m", "datascope", "bench-c", "--repeats", "1", "--models", MODEL, *args]
        while True:
            log(f"step {i}/{len(PLANS[plan])}: {' '.join(a for a in args if not a.endswith('.yaml'))}", logfile)
            log(f"  using API key {fp} (sha256 prefix; identifies the Google project/quota)", logfile)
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
                log(f"  daily quota exhausted on key {fp} - trying the other keys, then probing", logfile)
                with open(logfile.parent / "quota_probes.log", "a", encoding="utf-8") as f:
                    f.write(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %z}\tkey {fp}\tEXHAUSTED\tbench-c stopped on daily quota\n")
                fp = wait_for_quota(logfile, 0)
                continue
            break
    log(f"plan '{plan}' finished", logfile)
    return 0
