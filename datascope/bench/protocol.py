"""Pre-final checks and the freeze record for Experiment C (dev data only; never reads the sealed set).

    python -m datascope dev-review     # difficulty check + agent_rag protocol smoke test (aggregates from dev runs)
    python -m datascope freeze         # sha256 of every file that defines the evaluated systems -> reports/freeze_final.json
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

import yaml

from ..config import get_settings
from .runner import DEV_NEW, RAG_SMOKE
from .text2sql_eval import load_checkpoint

ROOT = Path(__file__).resolve().parents[2]
DEV = ROOT / "datascope" / "bench" / "questions.yaml"
CEILING = 0.85          # zero-shot accuracy on the hard dev questions above this = no headroom to compare systems
FROZEN = ["datascope/agent/analyst.py", "datascope/agent/text2sql.py", "datascope/agent/llm.py",
          "datascope/agent/rag.py", "datascope/agent/grounding.py", "datascope/bench/text2sql_eval.py",
          "docs/data_dictionary.md", "docs/glossary.md"]


def _norm(sql: str) -> str:
    return re.sub(r"\s+", " ", (sql or "").strip().rstrip(";")).lower()


def _tokens(sql: str) -> set[str]:
    return set(re.findall(r"[a-z_][a-z0-9_]*|\d+(?:\.\d+)?", _norm(sql)))


def dev_review(tag: str = "dev-v2") -> dict:
    s = get_settings()
    rows = load_checkpoint(s.reports_dir / f"bench_C_progress_{tag}.jsonl")
    gold = {q["id"]: q["gold_sql"] for q in yaml.safe_load(DEV.read_text(encoding="utf-8"))}
    out: dict = {"tag": tag, "generated_at": datetime.now().isoformat(timespec="seconds")}

    # a) difficulty: zero-shot on the hard dev questions
    zs = {r["id"]: r for r in rows if r["system"] == "zero_shot" and r["id"] in DEV_NEW}
    hard = [r for i, r in zs.items() if i.startswith("d")]
    by_cat: dict[str, list[bool]] = {}
    for r in hard:
        by_cat.setdefault(r["category"], []).append(bool(r["ts"]))
    acc = sum(r["ts"] for r in hard) / len(hard) if hard else None
    out["difficulty"] = {
        "n_hard": len(hard), "zero_shot_ts_hard": acc,
        "zero_shot_ts_all27": (sum(r["ts"] for r in zs.values()) / len(zs)) if zs else None,
        "by_category": {c: f"{sum(v)}/{len(v)}" for c, v in sorted(by_cat.items())},
        "ceiling_threshold": CEILING,
        "verdict": None if acc is None else ("too easy - raise sealed difficulty" if acc > CEILING else "headroom ok"),
    }

    # b) agent_rag protocol smoke test
    ar = [r for r in rows if r["system"] == "agent_rag" and r["id"] in RAG_SMOKE]
    n = len(ar)
    def rate(pred) -> float | None:
        return round(sum(1 for r in ar if pred(r)) / n, 2) if n else None
    copies, near = [], []
    for r in ar:
        cited = [c.split(":", 1)[1] for c in r.get("citations", []) if c.startswith("example:")]
        for qid in cited:
            if qid == r["id"] or qid not in gold:
                continue
            if _norm(r["sql"]) == _norm(gold[qid]):
                copies.append((r["id"], qid))
            else:
                a, b = _tokens(r["sql"]), _tokens(gold[qid])
                if a and b and len(a & b) / len(a | b) >= 0.9:
                    near.append((r["id"], qid))
    tc = lambda r, t: (r.get("tool_counts") or {}).get(t, 0)    # noqa: E731
    out["agent_rag"] = {
        "n": n,
        "ts": rate(lambda r: r["ts"]),
        "used_search_docs": rate(lambda r: tc(r, "search_docs") > 0),
        "used_search_examples": rate(lambda r: tc(r, "search_examples") > 0),
        "used_any_search": rate(lambda r: tc(r, "search_docs") + tc(r, "search_examples") > 0),
        "avg_citations": round(sum(len(r.get("citations", [])) for r in ar) / n, 2) if n else None,
        "fallback_used": rate(lambda r: r.get("fallback_used")),
        "errors": rate(lambda r: r.get("error")),
        "verbatim_copy_of_cited_example": copies,
        "near_copy_jaccard_0.9": near,
        "self_example_leak": [r["id"] for r in ar if f"example:{r['id']}" in r.get("citations", [])],
    }
    path = s.reports_dir / "dev_review.json"
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def freeze() -> dict:
    s = get_settings()
    files = {f: sha256(ROOT / f) for f in FROZEN}
    kb = s.data_dir / "rag" / "kb.json"
    files["$DATASCOPE_DATA_DIR/rag/kb.json"] = sha256(kb)
    sealed = s.data_dir / "sealed" / "questions_test.yaml"
    rec = {"frozen_at": datetime.now().astimezone().isoformat(timespec="seconds"),
           "model": "gemini-3.5-flash-lite", "systems": ["zero_shot", "agent", "agent_rag"],
           "sealed_test_sha256": sha256(sealed), "files": files}
    (s.reports_dir / "freeze_final.json").write_text(json.dumps(rec, indent=2), encoding="utf-8")
    return rec
