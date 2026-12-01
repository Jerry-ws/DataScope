"""Numeric grounding check for AI Analyst answers.

Every number the analyst writes in its answer should come from a query result or a statistical test it
actually ran. We extract numbers from the answer markdown and look for a matching value among all tool
outputs of that run (allowing for display rounding, thousands separators, percent <-> ratio).
Ungrounded numbers are reported to the user next to the answer.
"""
from __future__ import annotations

import math
import re

NUM = re.compile(r"(?<![\w.])[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:e[-+]?\d+)?%?", re.I)


def _numbers_in(obj, out: list[float]) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        if math.isfinite(obj):
            out.append(float(obj))
    elif isinstance(obj, str):
        for m in NUM.finditer(obj):
            try:
                out.append(float(m.group(0).rstrip("%").replace(",", "")))
            except ValueError:
                pass
    elif isinstance(obj, dict):
        for v in obj.values():
            _numbers_in(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _numbers_in(v, out)


def _decimals(token: str) -> int:
    t = token.rstrip("%")
    return len(t.split(".")[1]) if "." in t else 0


def _matches(value: float, token: str, pool: list[float]) -> bool:
    dec = _decimals(token)
    tol = 0.5 * 10 ** (-dec) + 1e-9          # what rounding to `dec` decimals could hide
    cands = [value]
    if token.endswith("%"):
        cands.append(value / 100)            # 12.3% may be a ratio 0.123 in the data
    for c in cands:
        for p in pool:
            t = tol if c == value else tol / 100
            if abs(p - c) <= t or (abs(c) >= 100 and abs(p - c) <= abs(c) * 0.005):
                return True
            if token.endswith("%") and abs(p) < 5 and abs((math.exp(p) - 1) * 100 - value) <= tol:  # log points
                return True
    return False


def check(answer: str, steps: list[dict], question: str = "") -> dict:
    pool: list[float] = []
    for s in steps:
        if s.get("type") == "tool":
            _numbers_in(s.get("result"), pool)
    pool += [-x for x in pool]
    q_nums = set()
    for m in NUM.finditer(question):
        q_nums.add(m.group(0))
    text = re.sub(r"```.*?```", " ", answer, flags=re.S)          # SQL blocks are not claims
    checked, grounded, ungrounded = 0, 0, []
    for m in NUM.finditer(text):
        tok = m.group(0)
        v = float(tok.rstrip("%").replace(",", ""))
        if tok in q_nums or (tok.isdigit() and (0 <= v <= 31 or 1900 <= v <= 2100)):
            continue                          # restated inputs, small ordinals, hours/days, years
        checked += 1
        if _matches(v, tok, pool):
            grounded += 1
        else:
            ungrounded.append(tok)
    return {"numbers_checked": checked, "grounded": grounded, "ungrounded": ungrounded,
            "grounded_share": round(grounded / checked, 3) if checked else None}
