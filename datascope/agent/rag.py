"""Retrieval-augmented generation (RAG) for the AI analyst.

Knowledge sources (none may contain sealed test content):
  a. docs/data_dictionary.md   column meanings and code tables            (chunk = one ## / ### section)
  b. docs/glossary.md          business definitions and thresholds         (chunk = one ## section)
  c. value catalog             distinct values / ranges from the warehouse (zone name <-> id, boroughs, codes, dates)
  d. verified-query library    DEV questions + gold SQL from datascope/bench/questions.yaml ONLY

Retrieval: BM25 (rank_bm25) over lower-cased word tokens; identifiers like pu_zone_id are split into parts and also kept
whole. Example search excludes the question being asked (leave-one-out), so dev scores are not inflated by the
question's own gold SQL.

Hard rule: any path containing a `sealed` directory is rejected - the held-out test set can never enter the index.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..config import PROJECT_ROOT, get_settings

DOCS = [PROJECT_ROOT / "docs" / "data_dictionary.md", PROJECT_ROOT / "docs" / "glossary.md"]
DEV_QUESTIONS = PROJECT_ROOT / "datascope" / "bench" / "questions.yaml"
TOKEN = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")


class SealedPathError(PermissionError):
    pass


def assert_not_sealed(path: Path) -> Path:
    p = Path(path).resolve()
    sealed = (get_settings().data_dir / "sealed").resolve()
    if "sealed" in {part.lower() for part in p.parts} or p == sealed or sealed in p.parents:
        raise SealedPathError(f"refusing to read {p}: sealed test material may not enter the RAG index")
    return p


def _stem(w: str) -> str:
    """Very light English stemming so 'rainy'/'rain', 'hours'/'hour', 'pickups'/'pickup' match."""
    if len(w) <= 3 or w.isdigit():
        return w
    for suf, rep_ in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", ""), ("y", "")):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)] + rep_
    return w


def tokenize(text: str) -> list[str]:
    out = []
    for t in TOKEN.findall(text.lower()):
        parts = [t] + (t.split("_") if "_" in t else [])
        out.extend(_stem(x) for x in parts)
    return out


def _split_markdown(path: Path, source: str) -> list[dict]:
    """One chunk per ## or ### section (### sections inherit their ## title for context)."""
    assert_not_sealed(path)
    chunks, h2, cur_title, buf = [], "", None, []

    def flush():
        if cur_title and "".join(buf).strip():
            chunks.append({"id": f"{source}:{cur_title}", "source": source, "title": cur_title,
                           "text": (f"{h2} > " if h2 and h2 != cur_title else "") + cur_title + "\n" + "".join(buf).strip()})

    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
        m = re.match(r"^(#{2,3})\s+(.*)", line)
        if m:
            flush()
            buf = []
            cur_title = m.group(2).strip()
            if m.group(1) == "##":
                h2 = cur_title
        elif cur_title:
            buf.append(line)
    flush()
    return chunks


def value_catalog(wh) -> list[dict]:
    """Chunks describing actual values in the warehouse (computed, not hand-written)."""
    con, chunks = wh.con, []
    for zid, borough, zone, sz in con.execute("SELECT zone_id, borough, zone, service_zone FROM zones ORDER BY 1").fetchall():
        chunks.append({"id": f"zone:{zone}", "source": "catalog", "title": f"zone {zone}",   # short: the name dominates
                       "text": f"zone '{zone}' = zone_id {zid}, borough '{borough}', service_zone '{sz}'."})
    boroughs = [r[0] for r in con.execute("SELECT DISTINCT borough FROM zones ORDER BY 1").fetchall()]
    szs = [r[0] for r in con.execute("SELECT DISTINCT service_zone FROM zones ORDER BY 1").fetchall()]
    chunks.append({"id": "catalog:boroughs", "source": "catalog", "title": "borough and service_zone values",
                   "text": f"zones.borough values: {boroughs}. zones.service_zone values: {szs}."})
    if wh.has_trips():
        lo, hi, n = con.execute("SELECT min(pickup_date), max(pickup_date), count(*) FROM trips").fetchone()
        months = [f"{y}-{m:02d}" for y, m in con.execute("SELECT DISTINCT year, month FROM trips ORDER BY 1, 2").fetchall()]
        pay = con.execute("SELECT payment_type, count(*) FROM trips GROUP BY 1 ORDER BY 1").fetchall()
        chunks.append({"id": "catalog:coverage", "source": "catalog", "title": "data coverage",
                       "text": f"trips has {n:,} rows; pickup_date from {lo} to {hi}; months present: {', '.join(months)}. "
                               "Relative windows such as 'the last 7 days' are measured from max(pickup_date)."})
        chunks.append({"id": "catalog:payment_type", "source": "catalog", "title": "payment_type values in the data",
                       "text": "payment_type counts: " + ", ".join(f"{p}: {c:,}" for p, c in pay)
                               + ". 1 = credit card, 2 = cash, 3 = no charge, 4 = dispute."})
        rng = con.execute("SELECT min(trip_distance), max(trip_distance), min(fare_amount), max(fare_amount), "
                          "min(duration_min), max(duration_min) FROM trips").fetchone()
        chunks.append({"id": "catalog:ranges", "source": "catalog", "title": "numeric ranges",
                       "text": f"trip_distance {rng[0]}..{rng[1]} miles; fare_amount {rng[2]}..{rng[3]} USD; "
                               f"duration_min {rng[4]}..{rng[5]}."})
    try:
        w = con.execute("SELECT min(ts), max(ts), min(temperature_c), max(temperature_c), max(precipitation_mm), "
                        "avg(is_rain::INT) FROM weather_hourly").fetchone()
        chunks.append({"id": "catalog:weather", "source": "catalog", "title": "weather_hourly values",
                       "text": f"weather_hourly from {w[0]} to {w[1]}; temperature_c {w[2]}..{w[3]}; precipitation_mm max "
                               f"{w[4]}; {w[5]:.1%} of hours are rainy (is_rain)."})
    except Exception:
        pass
    return chunks


def dev_examples(path: Path = DEV_QUESTIONS) -> list[dict]:
    assert_not_sealed(path)
    return [{"id": f"example:{q['id']}", "question": q["question"], "sql": q["gold_sql"].strip()}
            for q in yaml.safe_load(Path(path).read_text(encoding="utf-8"))]


@dataclass
class KnowledgeBase:
    chunks: list[dict]
    examples: list[dict]

    def __post_init__(self):
        from rank_bm25 import BM25Okapi
        self._docs = BM25Okapi([tokenize(c["title"] + " " + c["text"]) for c in self.chunks])
        self._ex = BM25Okapi([tokenize(e["question"]) for e in self.examples]) if self.examples else None

    # -- build / persist ------------------------------------------------------------------------------------
    @classmethod
    def build(cls, wh, dev_path: Path = DEV_QUESTIONS) -> "KnowledgeBase":
        chunks = []
        for d in DOCS:
            chunks += _split_markdown(d, d.stem)
        chunks += value_catalog(wh)
        return cls(chunks, dev_examples(dev_path))

    def save(self, path: Path) -> str:
        text = json.dumps({"chunks": self.chunks, "examples": self.examples}, ensure_ascii=False, indent=1, sort_keys=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @classmethod
    def load(cls, path: Path) -> "KnowledgeBase":
        assert_not_sealed(path)
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(d["chunks"], d["examples"])

    @classmethod
    def default(cls, wh) -> "KnowledgeBase":
        p = wh.settings.data_dir / "rag" / "kb.json"
        if p.exists():
            return cls.load(p)
        kb = cls.build(wh)
        kb.save(p)
        return kb

    # -- retrieval -----------------------------------------------------------------------------------------
    def search_docs(self, query: str, k: int = 5) -> list[dict]:
        scores = self._docs.get_scores(tokenize(query))
        order = sorted(range(len(self.chunks)), key=lambda i: -scores[i])[:k]
        return [{**self.chunks[i], "score": round(float(scores[i]), 3)} for i in order if scores[i] > 0]

    def search_examples(self, question: str, k: int = 3, exclude_question: str | None = None) -> list[dict]:
        if not self._ex:
            return []
        scores = self._ex.get_scores(tokenize(question))
        excl = set(tokenize(exclude_question or ""))

        def near_duplicate(i):   # leave-one-out also drops rewordings of the same question (token Jaccard >= 0.8)
            if not excl:
                return False
            t = set(tokenize(self.examples[i]["question"]))
            return len(t & excl) / max(len(t | excl), 1) >= 0.8
        order = [i for i in sorted(range(len(self.examples)), key=lambda i: -scores[i]) if not near_duplicate(i)]
        return [{**self.examples[i], "score": round(float(scores[i]), 3)} for i in order[:k] if scores[i] > 0]


def format_docs(hits: list[dict], max_chars: int = 700) -> str:
    return "\n\n".join(f"[{h['id']}]\n{h['text'][:max_chars]}" for h in hits) or "(no matching documents)"


def format_examples(hits: list[dict]) -> str:
    return "\n\n".join(f"[{h['id']}] Q: {h['question']}\nSQL:\n{h['sql']}" for h in hits) or "(no similar examples)"


# ============================================================================ retrieval evaluation (dev only)
def required_facts(q: dict, kb: KnowledgeBase) -> set[str]:
    """Chunks a correct answer depends on, derived from the gold SQL (automatic labels)."""
    sql, text = q["gold_sql"], q["question"].lower()
    ids = {c["id"] for c in kb.chunks}
    facts = set()
    for lit in re.findall(r"'([^']+)'", sql):
        if f"zone:{lit}" in ids:
            facts.add(f"zone:{lit}")
        elif lit.endswith("%") and any(i.startswith(f"zone:{lit[:-1]}") for i in ids):
            facts.add(f"zone:{lit[:-1]}*")
    rules = [
        (r"payment_type\s*(=|in|not in)", "data_dictionary:trips: payment_type codes"),
        (r"weather_hourly", "data_dictionary:weather_hourly (Open-Meteo, New York City)"),
        (r"precipitation_mm\s*>=\s*2\.5|is_rain|temperature_c\s*<\s*0", "glossary:Rainy hour, heavy rain, cold hour"),
        (r"service_zone", "glossary:Airports"),
        (r"sum\(t?\.?tip_amount\)\s*/\s*sum\(t?\.?fare_amount\)", "glossary:Tip rate"),
        (r"passenger_imputed", "data_dictionary:trips: passengers and vendor"),
        (r"max\(pickup_(date|at)\)", "glossary:Relative time windows"),
        (r"cbd_congestion_fee", "glossary:Congestion Relief Zone / congestion pricing"),
        (r"tolls_amount", "data_dictionary:trips: money columns"),
    ]
    for pat, cid in rules:
        if re.search(pat, sql, re.I) and cid in ids:
            facts.add(cid)
    if "revenue" in text and "total_amount" in sql and "glossary:Revenue" in ids:
        facts.add("glossary:Revenue")
    if "rush" in text and "glossary:Rush hours and time of day" in ids:
        facts.add("glossary:Rush hours and time of day")
    return facts


def _hit(fact: str, hit_id: str) -> bool:
    return hit_id.startswith(fact[:-1]) if fact.endswith("*") else hit_id == fact


def evaluate_retrieval(kb: KnowledgeBase, questions: list[dict], ks=(1, 3, 5, 8)) -> dict:
    rows = []
    for q in questions:
        facts = required_facts(q, kb)
        if not facts:
            continue
        hits = [h["id"] for h in kb.search_docs(q["question"], k=max(ks))]
        ranks = []
        for f in facts:
            r = next((i + 1 for i, h in enumerate(hits) if _hit(f, h)), None)
            ranks.append(r)
        rows.append({"id": q["id"], "facts": sorted(facts), "ranks": ranks})
    out = {"questions_with_facts": len(rows), "facts": sum(len(r["facts"]) for r in rows)}
    for k in ks:
        found = [sum(1 for r in row["ranks"] if r and r <= k) / len(row["ranks"]) for row in rows]
        out[f"recall@{k}"] = round(sum(found) / len(found), 4) if found else None
    rr = [1 / min(r for r in row["ranks"] if r) if any(row["ranks"]) else 0.0 for row in rows]
    out["mrr"] = round(sum(rr) / len(rr), 4) if rr else None
    out["per_question"] = rows
    return out
