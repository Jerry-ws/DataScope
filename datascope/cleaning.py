"""General-purpose data cleaning for any uploaded CSV / Parquet (e.g. a Kaggle ML dataset).

Flow:  profile  ->  suggest_rules  ->  (user confirms / edits)  ->  apply_rules  ->  clean file + report
                                    ->  ml_checks(target)   (warnings only)

Principles
* Everything runs as DuckDB SQL over the file, so it scales past memory; only ML checks use a sample.
* Non-destructive: the source file is never modified; rejected rows go to a quarantine file with a reason;
  every run writes to its own folder (re-run = new folder, undo = discard the folder).
* Nothing is imputed silently: missing-value handling is an explicit per-column choice
  (keep / drop / median / mode / flag), default keep.
* Rule suggestion follows the idea of Deequ's constraint suggestion (Schelter et al., VLDB 2018): rules are
  derived from the profile, each with a reason, the number of affected rows and example values.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from datetime import datetime
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .config import posix

MISSING_TOKENS = ("", "na", "n/a", "nan", "null", "none", "?", "-", "--", "missing", "#n/a")
_DATE_PARTS = ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%m-%d-%Y", "%Y.%m.%d", "%d.%m.%Y", "%Y%m%d")
_TIME_PARTS = ("", " %H:%M", " %H:%M:%S", " %H:%M:%S.%f", "T%H:%M:%S", "T%H:%M:%S.%f")
# every date form x every time form (Y/m/d H:M is common in Taiwanese factory / ERP exports)
DATE_FORMATS = tuple(d + t for d in _DATE_PARTS for t in _TIME_PARTS if not (d == "%Y%m%d" and t.startswith("T")))
# Republic of China (Minguo) calendar, e.g. 115/01/01 = 2026-01-01: year + 1911
ROC_FORMATS = tuple("ROC:" + "%Y/%m/%d" + t for t in ("", " %H:%M", " %H:%M:%S"))
class _IdName:
    """Identifier-like column names: id, user_id, ID_x, uuid, ... and camelCase like PassengerId / userID."""
    _ci = re.compile(r"(^id$|_id$|^id_|uuid|guid|^key$|identifier|^index$|^unnamed|編號|批號|序號|單號|代號|工號|條碼)", re.I)
    _camel = re.compile(r"[a-z](Id|ID)$")

    def search(self, name: str):
        return self._ci.search(name) or self._camel.search(name)


ID_NAME = _IdName()
RANGES = [  # (name pattern, lo, hi, description)
    (re.compile(r"(^|_)age($|_)", re.I), 0, 120, "an age must be between 0 and 120"),
    (re.compile(r"(percent|pct|_rate$|^rate$)", re.I), 0, 100, "a percentage must be between 0 and 100"),
    (re.compile(r"(^|_)(prob|probability)($|_)", re.I), 0, 1, "a probability must be between 0 and 1"),
    (re.compile(r"(^|_)hour($|_)", re.I), 0, 23, "an hour must be between 0 and 23"),
    (re.compile(r"(^|_)month($|_)", re.I), 1, 12, "a month must be between 1 and 12"),
    (re.compile(r"(^|_)(lat|latitude)($|_)", re.I), -90, 90, "a latitude must be between -90 and 90"),
    (re.compile(r"(^|_)(lon|lng|longitude)($|_)", re.I), -180, 180, "a longitude must be between -180 and 180"),
]
NONNEG_NAME = re.compile(r"(price|amount|cost|fare|income|salary|count|qty|quantity|duration|distance|weight|"
                         r"height|length|area|size|age|revenue|sales|views|clicks|population)", re.I)


def norm_key(expr: str) -> str:
    """Grouping key for category spelling variants: case, spaces, hyphens, underscores and dots ignored."""
    return f"lower(regexp_replace(trim(CAST({expr} AS VARCHAR)), '[\\s_.\\-]+', '', 'g'))"


def number_expr(expr: str, fmt: str = "us") -> str:
    """Text -> DOUBLE. us: '1,234.5' / '$12'; eu: '1.234,5'."""
    x = f"replace(replace(trim(CAST({expr} AS VARCHAR)), '$', ''), '€', '')"
    if fmt == "eu":
        return f"TRY_CAST(replace(replace({x}, '.', ''), ',', '.') AS DOUBLE)"
    return f"TRY_CAST(replace({x}, ',', '') AS DOUBLE)"


def _one_date(x: str, fmt: str) -> str:
    """One format; years outside 1900-2100 are rejected (so '115/01/01' is not read as year 115)."""
    if fmt.startswith("ROC:"):
        f = fmt[4:]
        conv = (f"CASE WHEN regexp_matches({x}, '^[0-9]{{2,3}}/') THEN "
                f"CAST(TRY_CAST(split_part({x}, '/', 1) AS INTEGER) + 1911 AS VARCHAR) || substr({x}, strpos({x}, '/')) END")
        d = f"try_strptime({conv}, {lit(f)})"
    else:
        d = f"try_strptime({x}, {lit(fmt)})"
    return f"CASE WHEN year({d}) BETWEEN 1900 AND 2100 THEN {d} END"


def date_expr(expr: str, formats: list[str]) -> str:
    """Text -> TIMESTAMP, trying the formats in order (first match wins)."""
    x = f"trim(CAST({expr} AS VARCHAR))"
    parts = [_one_date(x, f) for f in formats]
    return parts[0] if len(parts) == 1 else f"coalesce({', '.join(parts)})"


def q(col: str) -> str:
    """Quote an identifier for DuckDB."""
    return '"' + str(col).replace('"', '""') + '"'


def lit(v) -> str:
    """SQL string literal."""
    return "'" + str(v).replace("'", "''") + "'"


def _connect(allowed_dir: Path | None) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    if allowed_dir is not None:      # same sandbox as the warehouse: SQL may only touch DATA_DIR
        con.execute(f"SET allowed_directories = ['{posix(allowed_dir)}/']")
        con.execute("SET enable_external_access = false")
    return con


ENCODINGS = ("utf-8", "big5", "cp950", "gb18030", "shift_jis", "cp1252", "latin-1")


def detect_encoding(path: Path, probe_bytes: int = 4 << 20) -> str:
    """Encoding of a text file: BOMs first, then the first candidate that decodes a large probe without errors.
    (latin-1 always decodes, so it is the last resort.) Multibyte CJK encodings are tried before cp1252."""
    raw = open(path, "rb").read(probe_bytes)
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    for enc in ENCODINGS:
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError as e:
            if enc == "utf-8" and e.start >= len(raw) - 4:     # probe cut a multibyte char in half
                return "utf-8"
    return "latin-1"


def prepare(path: Path) -> tuple[Path, str]:
    """CSV files that are not plain UTF-8 are transcoded to a UTF-8 copy next to the original (which is left
    untouched); DuckDB then reads the copy. Parquet needs nothing."""
    path = Path(path)
    if path.suffix.lower() != ".csv":
        return path, "parquet"
    enc = detect_encoding(path)
    if enc == "utf-8":
        return path, enc
    out = path.with_name(path.stem + ".utf8.csv")
    if not out.exists() or out.stat().st_mtime < path.stat().st_mtime:
        with open(path, "r", encoding=enc, newline="") as src, open(out, "w", encoding="utf-8", newline="") as dst:
            for chunk in iter(lambda: src.read(1 << 20), ""):
                dst.write(chunk)
    return out, enc


def _reader(path: Path) -> str:
    p = posix(path)
    if path.suffix.lower() == ".parquet":
        return f"read_parquet('{p}')"
    return f"read_csv('{p}', auto_detect = true, sample_size = -1, ignore_errors = false)"


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _js(v):
    if isinstance(v, (np.generic,)):
        v = v.item()
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, (datetime, pd.Timestamp)):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


# ============================================================================ profiling
NUMERIC_TYPES = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER",
                 "UBIGINT", "FLOAT", "DOUBLE", "REAL")


def _is_numeric(t: str) -> bool:
    return t.upper().startswith(NUMERIC_TYPES) or t.upper().startswith("DECIMAL")


def _is_integer(t: str) -> bool:
    return any(t.upper().startswith(x) for x in NUMERIC_TYPES[:9])


def profile(path: Path, allowed_dir: Path | None = None, con=None) -> dict:
    """Column-level profile computed in DuckDB."""
    own = con is None
    con = con or _connect(allowed_dir)
    path, encoding = prepare(Path(path))
    con.execute(f"CREATE OR REPLACE TEMP VIEW src AS SELECT * FROM {_reader(path)}")
    cols = [(r[0], r[1]) for r in con.execute("DESCRIBE src").fetchall()]
    n = con.execute("SELECT count(*) FROM src").fetchone()[0]
    dup = con.execute("SELECT count(*) - (SELECT count(*) FROM (SELECT DISTINCT * FROM src)) FROM src").fetchone()[0]
    out = []
    tokens = ", ".join(lit(t) for t in MISSING_TOKENS)
    for name, typ in cols:
        c = q(name)
        info = {"name": name, "duckdb_type": typ}
        base = con.execute(f"SELECT count({c}), approx_count_distinct({c}) FROM src").fetchone()
        info["nulls"] = n - base[0]
        info["distinct"] = int(base[1] or 0)
        top = con.execute(f"SELECT {c}, count(*) FROM src WHERE {c} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 5").fetchall()
        info["top_values"] = [[_js(v), k] for v, k in top]
        info["top_share"] = (top[0][1] / max(n - info["nulls"], 1)) if top else 0.0
        if typ.upper().startswith(("DATE", "TIMESTAMP")):
            y0, y1 = con.execute(f"SELECT min(year({q(name)})), max(year({q(name)})) FROM src").fetchone()
            info.update({"min_year": y0, "max_year": y1,
                         # e.g. '115/01/01' auto-parsed as the year 115: almost certainly a ROC (Minguo) year
                         "roc_suspect": y0 is not None and 50 <= y0 and y1 <= 200})
        if _is_numeric(typ):
            c = f"CAST({q(name)} AS DOUBLE)"       # DECIMAL columns would mix Decimal and float in Python
            s = con.execute(f"""
                SELECT min({c}), max({c}), avg({c}), stddev_samp({c}),
                       quantile_cont({c}, [0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99]),
                       sum(CASE WHEN {c} < 0 THEN 1 ELSE 0 END),
                       sum(CASE WHEN {c} = floor({c}) THEN 1 ELSE 0 END)
                FROM src""").fetchone()
            qs = s[4] or [None] * 7
            info.update({"min": _js(s[0]), "max": _js(s[1]), "mean": _js(s[2]), "std": _js(s[3]),
                         "quantiles": dict(zip(["p01", "p05", "p25", "p50", "p75", "p95", "p99"], [_js(x) for x in qs])),
                         "negatives": int(s[5] or 0), "all_integer": (s[6] or 0) == base[0]})
            for pat, lo, hi, _desc in RANGES:      # count impossible values for name-implied ranges
                if pat.search(name):
                    k = con.execute(f"SELECT count(*) FROM src WHERE {c} < {lo} OR {c} > {hi}").fetchone()[0]
                    info["range_violations"] = {"lo": lo, "hi": hi, "count": int(k)}
                    break
            if qs[2] is not None:
                q1, q3, med = qs[2], qs[4], qs[3]
                iqr = q3 - q1
                mad = float(con.execute(f"SELECT median(abs({c} - {med})) FROM src").fetchone()[0] or 0)
                o = con.execute(f"""SELECT sum(CASE WHEN {c} < {q1 - 1.5 * iqr} OR {c} > {q3 + 1.5 * iqr} THEN 1 ELSE 0 END),
                        sum(CASE WHEN {mad} > 0 AND abs({c} - {med}) / ({1.4826 * mad}) > 3.5 THEN 1 ELSE 0 END),
                        sum(CASE WHEN {mad} > 0 AND abs({c} - {med}) / ({1.4826 * mad}) > 10 THEN 1 ELSE 0 END)
                        FROM src""").fetchone()
                info.update({"outliers_iqr": int(o[0] or 0), "outliers_mad": int(o[1] or 0),
                             "extreme_mad": int(o[2] or 0), "median": med, "mad": mad})
        elif typ.upper() == "VARCHAR":
            s = con.execute(f"""
                SELECT sum(CASE WHEN lower(trim({c})) IN ({tokens}) THEN 1 ELSE 0 END),
                       sum(CASE WHEN {c} <> trim({c}) OR {c} LIKE '%  %' THEN 1 ELSE 0 END),
                       count(DISTINCT {c}),
                       count(DISTINCT {norm_key(c)}),
                       avg(length({c}))
                FROM src WHERE {c} IS NOT NULL""").fetchone()
            disguised = int(s[0] or 0)
            valid = f"{c} IS NOT NULL AND lower(trim({c})) NOT IN ({tokens})"
            nvalid = con.execute(f"SELECT count(*) FROM src WHERE {valid}").fetchone()[0]
            eu, us = con.execute(f"""SELECT
                count(*) FILTER (WHERE regexp_full_match(trim({c}), '-?\\d{{1,3}}(\\.\\d{{3}})+(,\\d+)?|-?\\d+,\\d{{1,2}}')),
                count(*) FILTER (WHERE regexp_full_match(trim({c}), '-?\\d{{1,3}}(,\\d{{3}})+(\\.\\d+)?|-?\\d+\\.\\d+'))
                FROM src WHERE {valid}""").fetchone()
            number_format = "eu" if eu > us else "us"
            num_ok = con.execute(f"SELECT count({number_expr(c, number_format)}) FROM src WHERE {valid}").fetchone()[0]
            best_fmt, best_ok, fmt_list = None, 0, []
            if nvalid and num_ok / nvalid < 0.95:
                fmts = DATE_FORMATS + ROC_FORMATS
                counts = con.execute("SELECT " + ", ".join(f"count({date_expr(c, [f])})" for f in fmts)
                                     + f" FROM src WHERE {valid}").fetchone()          # one scan for all formats
                scores = sorted(zip(counts, fmts), key=lambda t: (-t[0], fmts.index(t[1])))
                best_ok, best_fmt = scores[0]
                fmt_list = [best_fmt]
                # mixed formats in one column: greedily add formats while coverage improves
                for ok, fmt in scores[1:]:
                    if ok == 0 or best_ok / nvalid >= 0.999:
                        break
                    cand = fmt_list + [fmt]
                    cov = con.execute(f"SELECT count({date_expr(c, cand)}) FROM src WHERE {valid}").fetchone()[0]
                    if cov > best_ok:
                        best_ok, fmt_list = cov, cand
            info.update({"disguised_missing": disguised, "whitespace_issues": int(s[1] or 0),
                         "distinct_exact": int(s[2] or 0), "distinct_normalized": int(s[3] or 0),
                         "avg_length": _js(s[4]), "valid_values": nvalid,
                         "numeric_share": num_ok / nvalid if nvalid else 0.0,
                         "date_share": best_ok / nvalid if nvalid else 0.0, "date_format": best_fmt,
                         "date_formats": fmt_list, "number_format": number_format})
        info["semantic_type"] = _semantic(info, n)
        info["missing_rate"] = (info["nulls"] + info.get("disguised_missing", 0)) / n if n else 0.0
        out.append(info)
    if own:
        con.close()
    return {"rows": n, "columns": len(cols), "duplicate_rows": int(dup), "encoding": encoding, "profile": out}


def _semantic(info: dict, n: int) -> str:
    t, name = info["duckdb_type"].upper(), info["name"]
    nonnull = max(n - info["nulls"], 1)
    ratio = info["distinct"] / nonnull
    if t.startswith(("DATE", "TIMESTAMP", "TIME")):
        return "date"
    if t == "BOOLEAN":
        return "category"
    if _is_numeric(t):
        if ID_NAME.search(name) and ratio >= 0.95 and info.get("all_integer"):
            return "id"
        if info["distinct"] <= 2:
            return "category"
        return "numeric"
    if t == "VARCHAR":
        if info.get("numeric_share", 0) >= 0.95:
            return "numeric_string"
        if info.get("date_share", 0) >= 0.95:
            return "date_string"
        if ratio >= 0.95 and (ID_NAME.search(name) or (info.get("avg_length") or 0) <= 40):
            top = str(info["top_values"][0][0]) if info["top_values"] else ""
            return "id" if ID_NAME.search(name) or " " not in top.strip() else "text"
        if info["distinct"] <= max(50, 0.05 * n):
            return "category"
        return "text"
    return "other"


# ============================================================================ rule suggestion
def suggest_rules(prof: dict, target: str | None = None) -> list[dict]:
    """Candidate rules derived from the profile; each has reason, affected rows and examples."""
    n = prof["rows"]
    rules = []

    def add(kind, column, action, enabled, reason, affected, examples=None, **params):
        rules.append({"id": f"r{len(rules) + 1}", "kind": kind, "column": column, "action": action,
                      "enabled": enabled, "reason": reason, "affected_rows": int(affected),
                      "examples": [_js(e) for e in (examples or [])][:5], "params": params})

    if prof["duplicate_rows"]:
        add("duplicate_rows", None, "quarantine", True,
            f"{prof['duplicate_rows']} rows are exact copies of an earlier row; keep the first copy.", prof["duplicate_rows"])
    for c in prof["profile"]:
        name, st = c["name"], c["semantic_type"]
        if c.get("disguised_missing"):
            add("disguised_missing", name, "transform", True,
                f"{c['disguised_missing']} values are text placeholders for missing data (e.g. 'N/A', '?', empty); "
                "convert them to real NULLs.", c["disguised_missing"],
                [v for v, _ in c["top_values"] if str(v).strip().lower() in MISSING_TOKENS])
        if st == "numeric_string":
            bad = c["valid_values"] - round(c["numeric_share"] * c["valid_values"])
            style = ("European style '1.234,56' (dot = thousands, comma = decimal)" if c.get("number_format") == "eu"
                     else "thousand separators and currency signs removed")
            add("cast_numeric", name, "transform", True,
                f"{c['numeric_share']:.1%} of values are numbers stored as text; cast to a number ({style}). "
                f"{bad} values cannot be parsed and become NULL.", bad,
                [v for v, _ in c["top_values"]], number_format=c.get("number_format", "us"))
        if c.get("roc_suspect"):
            add("roc_year", name, "transform", True,
                f"Dates fall in the years {c['min_year']}-{c['max_year']}: these look like Republic of China (Minguo) "
                f"years, e.g. 115 = 2026. Add 1911 years.", n - c["nulls"],
                [v for v, _ in c["top_values"]])
        if st == "date_string":
            bad = c["valid_values"] - round(c["date_share"] * c["valid_values"])
            fmts = c.get("date_formats") or [c["date_format"]]
            amb = (any(x in f for f in fmts for x in ("%d/%m", "%d-%m", "%d.%m"))
                   and any(x in f for f in fmts for x in ("%m/%d", "%m-%d")))
            add("cast_date", name, "transform", True,
                f"{c['date_share']:.1%} of values parse as dates with format{'s' if len(fmts) > 1 else ''} "
                f"{', '.join(fmts)} (tried in this order); cast to TIMESTAMP. {bad} values cannot be parsed and become "
                "NULL." + (" WARNING: both day/month and month/day orders occur; dates like 03/04 are ambiguous and are "
                           "read with the first format - check the source." if amb else ""),
                bad, [v for v, _ in c["top_values"]], format=fmts[0], formats=fmts)
        if st == "category" and c.get("distinct_normalized") and c["distinct_normalized"] < c.get("distinct_exact", 0):
            add("normalize_category", name, "transform", True,
                f"{c['distinct_exact']} spellings collapse to {c['distinct_normalized']} categories when case, spaces, "
                "hyphens, underscores and dots are ignored; map each group to its most frequent spelling.",
                c["distinct_exact"] - c["distinct_normalized"], [v for v, _ in c["top_values"]])
        elif c.get("whitespace_issues") and st in ("category", "text", "id"):
            add("trim_whitespace", name, "transform", True,
                f"{c['whitespace_issues']} values have leading/trailing or repeated spaces.", c["whitespace_issues"])
        if st == "numeric":
            for pat, lo, hi, desc in RANGES:
                if pat.search(name):
                    k = c.get("range_violations", {}).get("count", 0)
                    if k > 0:
                        add("range", name, "quarantine", True, f"{k} impossible values: {desc}.",
                            k, [c.get("min"), c.get("max")], lo=lo, hi=hi)
                    break
            else:
                negs = c.get("negatives", 0)
                if negs and (negs / max(n - c["nulls"], 1) <= 0.01 or NONNEG_NAME.search(name)):
                    add("non_negative", name, "quarantine", True,
                        f"{negs} negative values in a column that is otherwise non-negative"
                        + (" and whose name suggests a quantity" if NONNEG_NAME.search(name) else "") + ".",
                        negs, [c.get("min")])
            if c.get("extreme_mad"):
                add("extreme_outlier", name, "quarantine", False,
                    f"{c['extreme_mad']} values are more than 10 robust standard deviations (MAD) from the median "
                    f"(median {c.get('median')}, max {c.get('max')}). Review: they may be data-entry errors or genuine "
                    "extremes, so this rule is off by default.", c["extreme_mad"], [c.get("max"), c.get("min")])
        if st == "id" and c["distinct"] < (n - c["nulls"]) * 0.999 and name != target:
            add("duplicate_id", name, "quarantine", False,
                f"'{name}' looks like an identifier but about {n - c['nulls'] - c['distinct']} values repeat "
                "(beyond exact duplicate rows). Review before enabling: keeps the first row per id.",
                max(n - c["nulls"] - c["distinct"], 0))
        if c["missing_rate"] > 0:
            options = ["keep", "drop", "mode", "flag"] + (["median"] if st in ("numeric", "numeric_string") else [])
            is_target = name == target
            add("missing", name, "drop" if is_target else "keep", is_target,
                f"{c['missing_rate']:.1%} missing" + (" in the TARGET: rows without a label cannot be used for "
                                                       "training, drop them." if is_target else
                                                       ". Choose how to handle: keep (default, nothing imputed), drop "
                                                       "rows, impute median/mode, or add a was_missing flag column."),
                round(c["missing_rate"] * n), strategy="drop" if is_target else "keep", options=options)
        if c["top_share"] >= 0.99 and n > 20 and name != target:
            add("constant_column", name, "drop_column", False,
                f"{c['top_share']:.1%} of non-missing values are '{c['top_values'][0][0] if c['top_values'] else ''}'; "
                "the column carries (almost) no information.", 0)
    return rules


def _count_outside(c, lo, hi):
    mn, mx = c.get("min"), c.get("max")
    if mn is None:
        return 0
    return None if (mn < lo or mx > hi) else 0


# ============================================================================ apply
def _quarantine_predicates(rules, col_expr, con) -> list[tuple[dict, str]]:
    preds = []
    for r in rules:
        if not r.get("enabled") or r["action"] not in ("quarantine", "drop"):
            continue
        k, c = r["kind"], r.get("column")
        e = col_expr.get(c) if c else None
        if k == "range":
            preds.append((r, f"({e} < {r['params']['lo']} OR {e} > {r['params']['hi']})"))
        elif k == "non_negative":
            preds.append((r, f"({e} < 0)"))
        elif k == "extreme_outlier":
            med, mad = con.execute(f"SELECT median({e}), median(abs({e} - (SELECT median({e}) FROM t1))) FROM t1").fetchone()
            if mad:
                preds.append((r, f"(abs({e} - {med}) / {1.4826 * mad} > 10)"))
        elif k == "missing" and r["params"].get("strategy", r["action"]) == "drop":
            preds.append((r, f"({e} IS NULL)"))
    return preds


def apply_rules(path: Path, rules: list[dict], out_root: Path, allowed_dir: Path | None = None,
                wh=None, dataset_name: str | None = None) -> dict:
    """Run the confirmed rules. Writes clean + quarantine files into a new run folder; the source is untouched."""
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    name = dataset_name or Path(path).stem
    out = out_root / re.sub(r"[^A-Za-z0-9_.-]+", "_", name) / run_id
    out.mkdir(parents=True, exist_ok=True)
    src_hash = file_hash(Path(path))
    con = _connect(allowed_dir)
    before = profile(Path(path), con=con)          # profile() also creates the `src` view over the UTF-8 copy
    cols = [r[0] for r in con.execute("DESCRIBE src").fetchall()]
    enabled = [r for r in rules if r.get("enabled")]
    by_col: dict[str, list[dict]] = {}
    for r in enabled:
        if r.get("column"):
            by_col.setdefault(r["column"], []).append(r)
    tokens = ", ".join(lit(t) for t in MISSING_TOKENS)
    transform_counts = {}

    # ---------------- 1) column transforms (on every row)
    exprs, col_expr = [], {}
    for c in cols:
        e = q(c)
        for r in by_col.get(c, []):
            k = r["kind"]
            if k == "disguised_missing":
                e = f"CASE WHEN lower(trim({e})) IN ({tokens}) THEN NULL ELSE {e} END"
            elif k == "trim_whitespace":
                e = f"trim(regexp_replace({e}, '\\s+', ' ', 'g'))"
            elif k == "normalize_category":
                key = norm_key(q(c))
                pairs = con.execute(f"""
                    SELECT k, arg_max(v, n) FROM (SELECT {key} AS k, trim(regexp_replace({q(c)}, '\\s+', ' ', 'g')) AS v,
                    count(*) AS n FROM src WHERE {q(c)} IS NOT NULL GROUP BY 1, 2) GROUP BY k""").fetchall()
                cases = " ".join(f"WHEN {lit(k)} THEN {lit(v)}" for k, v in pairs if k is not None)
                inner = e
                e = f"CASE {norm_key(inner)} {cases} ELSE {inner} END" if cases else inner
            elif k == "cast_numeric":
                e = number_expr(e, r["params"].get("number_format", "us"))
            elif k == "cast_date":
                e = date_expr(e, r["params"].get("formats") or [r["params"]["format"]])
            elif k == "roc_year":
                e = f"({e} + INTERVAL 1911 YEAR)"
        col_expr[c] = q(c)              # after t1 is built, transformed values live under the original names
        exprs.append(f"{e} AS {q(c)}")
    con.execute("CREATE OR REPLACE TEMP TABLE t0 AS SELECT row_number() OVER () AS __row_id, * FROM src")
    con.execute(f"CREATE OR REPLACE TEMP TABLE t1 AS SELECT __row_id, {', '.join(exprs)} FROM t0")
    # counts for transform rules
    for r in enabled:
        c, k = r.get("column"), r["kind"]
        if k in ("cast_numeric", "cast_date"):
            transform_counts[r["id"]] = con.execute(
                f"SELECT count(*) FROM t0 JOIN t1 USING (__row_id) WHERE t1.{q(c)} IS NULL AND t0.{q(c)} IS NOT NULL "
                f"AND lower(trim(CAST(t0.{q(c)} AS VARCHAR))) NOT IN ({tokens})").fetchone()[0]
        elif k == "disguised_missing":
            transform_counts[r["id"]] = con.execute(
                f"SELECT count(*) FROM t0 WHERE lower(trim({q(c)})) IN ({tokens})").fetchone()[0]
        elif k in ("normalize_category", "trim_whitespace"):
            transform_counts[r["id"]] = con.execute(
                f"SELECT count(*) FROM t0 JOIN t1 USING (__row_id) "
                f"WHERE CAST(t0.{q(c)} AS VARCHAR) IS DISTINCT FROM CAST(t1.{q(c)} AS VARCHAR)").fetchone()[0]

    # ---------------- 2) row-level quarantine (first violated rule wins)
    preds = _quarantine_predicates(enabled, col_expr, con)
    dup_rule = next((r for r in enabled if r["kind"] == "duplicate_rows"), None)
    id_rule = next((r for r in enabled if r["kind"] == "duplicate_id"), None)
    all_cols = ", ".join(q(c) for c in cols)
    dup_sql = f"row_number() OVER (PARTITION BY {all_cols} ORDER BY __row_id)" if dup_rule else "1"
    id_sql = f"row_number() OVER (PARTITION BY {q(id_rule['column'])} ORDER BY __row_id)" if id_rule else "1"
    case = "CASE"
    for r, p_ in preds:
        case += f" WHEN coalesce({p_}, false) THEN {lit(r['id'] + ':' + r['kind'] + (':' + r['column'] if r.get('column') else ''))}"
    if dup_rule:
        case += f" WHEN __dup > 1 THEN {lit(dup_rule['id'] + ':duplicate_rows')}"
    if id_rule:
        case += f" WHEN __iddup > 1 THEN {lit(id_rule['id'] + ':duplicate_id:' + id_rule['column'])}"
    case += " ELSE NULL END" if case != "CASE" else ""
    reason_sql = case if case != "CASE" else "NULL"
    con.execute(f"""CREATE OR REPLACE TEMP TABLE t2 AS
        SELECT *, {reason_sql} AS dq_reason FROM (SELECT *, {dup_sql} AS __dup, {id_sql} AS __iddup FROM t1)""")
    quarantine_counts = {r["id"]: con.execute(f"SELECT count(*) FROM t2 WHERE coalesce({p_}, false)").fetchone()[0]
                         for r, p_ in preds}
    if dup_rule:
        quarantine_counts[dup_rule["id"]] = con.execute("SELECT count(*) FROM t2 WHERE __dup > 1").fetchone()[0]
    if id_rule:
        quarantine_counts[id_rule["id"]] = con.execute("SELECT count(*) FROM t2 WHERE __iddup > 1").fetchone()[0]

    # ---------------- 3) missing-value handling on the clean rows (explicit choices only)
    sel = []
    drop_cols = {r["column"] for r in enabled if r["kind"] == "constant_column"}
    imputed = {}
    for c in cols:
        if c in drop_cols:
            continue
        e = q(c)
        mr = next((r for r in by_col.get(c, []) if r["kind"] == "missing"), None)
        strat = (mr or {}).get("params", {}).get("strategy", "keep") if mr else "keep"
        if strat == "median":
            v = con.execute(f"SELECT median({e}) FROM t2 WHERE dq_reason IS NULL").fetchone()[0]
            imputed[c] = {"strategy": "median", "value": _js(v),
                          "rows": con.execute(f"SELECT count(*) FROM t2 WHERE dq_reason IS NULL AND {e} IS NULL").fetchone()[0]}
            e = f"coalesce({e}, {v if v is not None else 'NULL'})"
        elif strat == "mode":
            v = con.execute(f"SELECT mode({e}) FROM t2 WHERE dq_reason IS NULL").fetchone()[0]
            imputed[c] = {"strategy": "mode", "value": _js(v),
                          "rows": con.execute(f"SELECT count(*) FROM t2 WHERE dq_reason IS NULL AND {e} IS NULL").fetchone()[0]}
            e = f"coalesce({e}, {lit(v) if isinstance(v, str) else (v if v is not None else 'NULL')})"
        sel.append(f"{e} AS {q(c)}")
        if strat == "flag":
            imputed[c] = {"strategy": "flag", "rows": con.execute(
                f"SELECT count(*) FROM t2 WHERE dq_reason IS NULL AND {q(c)} IS NULL").fetchone()[0]}
            sel.append(f"({q(c)} IS NULL) AS {q(c + '_was_missing')}")
    clean_pq, clean_csv = out / "clean.parquet", out / "clean.csv"
    quar_pq = out / "quarantine.parquet"
    con.execute(f"COPY (SELECT {', '.join(sel)} FROM t2 WHERE dq_reason IS NULL ORDER BY __row_id) "
                f"TO '{posix(clean_pq)}' (FORMAT parquet, COMPRESSION zstd)")
    con.execute(f"COPY (SELECT * FROM read_parquet('{posix(clean_pq)}')) TO '{posix(clean_csv)}' (HEADER)")
    con.execute(f"COPY (SELECT __row_id AS source_row, * EXCLUDE (__row_id, __dup, __iddup) FROM t2 "
                f"WHERE dq_reason IS NOT NULL ORDER BY __row_id) TO '{posix(quar_pq)}' (FORMAT parquet)")
    rows_in = before["rows"]
    rows_out = con.execute(f"SELECT count(*) FROM read_parquet('{posix(clean_pq)}')").fetchone()[0]
    quarantined = con.execute("SELECT count(*) FROM t2 WHERE dq_reason IS NOT NULL").fetchone()[0]
    reasons = dict(con.execute("SELECT dq_reason, count(*) FROM t2 WHERE dq_reason IS NOT NULL GROUP BY 1").fetchall())
    after = profile(clean_pq, con=con)
    con.close()
    assert file_hash(Path(path)) == src_hash, "source file changed during cleaning"

    report = {
        "run_id": run_id, "dataset": name, "source": str(path), "source_sha256": src_hash,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source_encoding": before.get("encoding"),
        "rows_in": rows_in, "rows_out": rows_out, "quarantined": quarantined,
        "columns_in": len(cols), "columns_out": len(sel), "dropped_columns": sorted(drop_cols),
        "rules": [{**r, "applied_count": quarantine_counts.get(r["id"], transform_counts.get(r["id"]))} for r in rules],
        "quarantine_by_reason": reasons, "imputation": imputed,
        "outputs": {"clean_parquet": str(clean_pq), "clean_csv": str(clean_csv), "quarantine_parquet": str(quar_pq),
                    "report": str(out / "report.json")},
        "before": _summary(before), "after": _summary(after),
        "undo": f"Delete or ignore the folder {str(out).replace(str(Path.home()), '~')}; the source file was not modified (sha256 unchanged).",
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, default=_js), encoding="utf-8")
    (out / "rules.json").write_text(json.dumps(rules, indent=2, default=_js), encoding="utf-8")
    if wh is not None:
        _lineage(wh, report, path, clean_pq, quar_pq)
    return report


def _summary(p: dict) -> dict:
    return {"rows": p["rows"], "duplicate_rows": p["duplicate_rows"],
            "columns": [{"name": c["name"], "type": c["duckdb_type"], "semantic_type": c["semantic_type"],
                         "missing_rate": round(c["missing_rate"], 4), "distinct": c["distinct"],
                         "min": c.get("min"), "max": c.get("max")} for c in p["profile"]]}


def _lineage(wh, report, src, clean, quar):
    from datetime import timezone
    now = datetime.now()
    ol = {"eventType": "COMPLETE", "eventTime": datetime.now(timezone.utc).isoformat(),
          "producer": "https://github.com/datascope/datascope",
          "schemaURL": "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent",
          "run": {"runId": str(uuid.uuid5(uuid.NAMESPACE_URL, report["run_id"]))},
          "job": {"namespace": "datascope", "name": f"cleaning.{report['dataset']}"},
          "inputs": [{"namespace": "datascope", "name": str(src)}],
          "outputs": [{"namespace": "datascope", "name": str(clean),
                       "outputFacets": {"outputStatistics": {"rowCount": report["rows_out"]}}},
                      {"namespace": "datascope", "name": str(quar),
                       "outputFacets": {"outputStatistics": {"rowCount": report["quarantined"]}}}]}
    with wh.write_lock:
        wh.con.execute("INSERT INTO lineage_events VALUES (?, 'generic_cleaning', ?, ?, ?, ?, ?, ?)",
                       [report["run_id"], str(src), str(clean), report["rows_in"], report["rows_out"],
                        f"{len([r for r in report['rules'] if r.get('enabled')])} rules; {report['quarantined']} rows "
                        "quarantined", now])
        wh.con.execute("INSERT INTO openlineage_events VALUES (?, ?, 'COMPLETE', ?, ?)",
                       [report["run_id"], ol["job"]["name"], json.dumps(ol), now])


# ============================================================================ ML checks
def _entropy(counts: np.ndarray) -> float:
    p = counts[counts > 0] / counts.sum()
    return float(-(p * np.log(p)).sum())


def _nmi(x: pd.Series, y: pd.Series) -> float:
    """Mutual information / H(y): share of the target's uncertainty explained by x (0..1)."""
    tab = pd.crosstab(x, y).to_numpy().astype(float)
    if tab.size == 0:
        return 0.0
    hy = _entropy(tab.sum(axis=0))
    if hy == 0:
        return 0.0
    hy_given_x = sum(row.sum() / tab.sum() * _entropy(row) for row in tab)
    return float((hy - hy_given_x) / hy)


def _bin(s: pd.Series, k: int = 20) -> pd.Series:
    try:
        return pd.qcut(s.rank(method="first"), q=min(k, max(s.nunique(), 2)), labels=False, duplicates="drop")
    except ValueError:
        return s


def psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float:
    """Population stability index with quantile bins from the expected (train) sample."""
    expected, actual = expected[~np.isnan(expected)], actual[~np.isnan(actual)]
    edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)))
    if len(edges) < 3:
        return 0.0
    edges[0], edges[-1] = -np.inf, np.inf
    e = np.histogram(expected, edges)[0] / len(expected)
    a = np.histogram(actual, edges)[0] / len(actual)
    e, a = np.clip(e, 1e-6, None), np.clip(a, 1e-6, None)
    return float(((a - e) * np.log(a / e)).sum())


def ml_checks(path: Path, target: str, allowed_dir: Path | None = None, sample: int = 200_000,
              split_column: str | None = None, test_path: Path | None = None) -> dict:
    """Warnings for ML use: leakage, imbalance, constant / high-cardinality columns, optional train/test drift."""
    from scipy import stats as sst
    con = _connect(allowed_dir)
    prof = profile(Path(path), con=con)            # creates `src` (UTF-8 copy if needed)
    df = con.execute(f"SELECT * FROM src USING SAMPLE {sample} ROWS").df() if prof["rows"] > sample else \
        con.execute("SELECT * FROM src").df()
    types = {c["name"]: c["semantic_type"] for c in prof["profile"]}
    if target not in df.columns:
        raise ValueError(f"target column '{target}' not found")
    warnings = []
    y = df[target]
    yt = types[target]
    task = "regression" if yt == "numeric" and y.nunique() > 20 else "classification"
    yb = y.dropna()
    res = {"target": target, "task": task, "rows_checked": int(len(df)), "warnings": warnings}

    # class balance
    if task == "classification":
        shares = yb.value_counts(normalize=True)
        res["class_shares"] = {str(k): round(float(v), 4) for k, v in shares.items()}
        if shares.min() < 0.01:
            warnings.append({"check": "class_imbalance", "severity": "high", "column": target,
                             "detail": f"minority class '{shares.idxmin()}' is {shares.min():.2%} of rows; use stratified "
                                       "splits and metrics such as PR-AUC / F1, consider re-weighting."})
        elif shares.min() < 0.10:
            warnings.append({"check": "class_imbalance", "severity": "medium", "column": target,
                             "detail": f"minority class '{shares.idxmin()}' is {shares.min():.1%} of rows; prefer "
                                       "stratified splits and PR-AUC / F1 over accuracy."})
    # per-feature checks
    ycode = pd.Series(pd.factorize(y)[0], index=y.index).where(y.notna()) if task == "classification" else y
    nvalid = int(y.notna().sum())
    leak_scores = []
    for c in df.columns:
        if c == target:
            continue
        x, st = df[c], types.get(c, "other")
        info = next(p for p in prof["profile"] if p["name"] == c)
        if info["top_share"] >= 0.99:
            warnings.append({"check": "constant_column", "severity": "low", "column": c,
                             "detail": f"{info['top_share']:.1%} of values identical; little or no information."})
            continue
        m = x.notna() & y.notna()
        if m.sum() < 30:
            continue
        xs, ys = x[m], ycode[m]
        if st in ("numeric", "numeric_string"):
            xn = pd.to_numeric(xs.astype(str).str.replace(",", "").str.replace("$", ""), errors="coerce") \
                if st == "numeric_string" else xs.astype(float)
            ok = xn.notna()
            r = float(np.corrcoef(xn[ok], ys[ok].astype(float))[0, 1]) if ok.sum() > 2 and xn[ok].std() > 0 else 0.0
            nmi = _nmi(_bin(xn[ok]), ys[ok]) if task == "classification" else _nmi(_bin(xn[ok]), _bin(ys[ok].astype(float)))
            leak_scores.append({"column": c, "pearson_r": round(r, 4), "nmi": round(nmi, 4)})
            if abs(r) >= 0.95 or nmi >= 0.9:
                warnings.append({"check": "target_leakage", "severity": "high", "column": c,
                                 "detail": f"'{c}' almost determines the target (|r| = {abs(r):.3f}, normalised MI = "
                                           f"{nmi:.3f}). Check that it is known at prediction time; it may be derived "
                                           "from the label."})
        elif st in ("category",):
            nmi = _nmi(xs.astype(str), ys if task == "classification" else _bin(ys.astype(float)))
            leak_scores.append({"column": c, "nmi": round(nmi, 4)})
            if nmi >= 0.9:
                warnings.append({"check": "target_leakage", "severity": "high", "column": c,
                                 "detail": f"category '{c}' explains {nmi:.0%} of the target's entropy; likely a proxy "
                                           "or post-outcome field."})
        elif st in ("id",):
            warnings.append({"check": "id_column", "severity": "low", "column": c,
                             "detail": "unique identifier: exclude it from the model features (it cannot generalise "
                                       "and may encode the row order)."})
            xr = pd.to_numeric(xs, errors="coerce")
            if xr.notna().mean() <= 0.9:          # text ids such as 'B0123': use their numeric part for the order check
                xr = pd.to_numeric(xs.astype(str).str.extract(r"(\d+)", expand=False), errors="coerce")
            if xr.notna().mean() > 0.9:
                rho = float(sst.spearmanr(xr[xr.notna()], ys[xr.notna()].astype(float)).statistic)
                if abs(rho) >= 0.5:
                    warnings.append({"check": "id_leakage", "severity": "high", "column": c,
                                     "detail": f"identifier order correlates with the target (Spearman {rho:+.2f}): the "
                                               "data is probably sorted by label; drop the id and shuffle before "
                                               "splitting."})
        elif st in ("date", "date_string"):
            xd = pd.to_datetime(xs, errors="coerce", format=info.get("date_format") or None)
            ok = xd.notna()
            if ok.sum() > 30:
                rho = float(sst.spearmanr(xd[ok].astype("int64"), ys[ok].astype(float)).statistic)
                if abs(rho) >= 0.5:
                    warnings.append({"check": "time_leakage", "severity": "medium", "column": c,
                                     "detail": f"time correlates with the target (Spearman {rho:+.2f}); use a "
                                               "time-based split so the model is not trained on the future."})
        if st in ("category", "text") and info["distinct"] > max(1000, 0.5 * nvalid):
            warnings.append({"check": "high_cardinality", "severity": "low", "column": c,
                             "detail": f"{info['distinct']} distinct values; one-hot encoding would explode - use "
                                       "target/frequency encoding or drop."})
    res["association_with_target"] = sorted(leak_scores, key=lambda d: -max(abs(d.get("pearson_r", 0)), d["nmi"]))

    # train / test drift
    if split_column or test_path:
        if test_path:
            test = con.execute(f"SELECT * FROM {_reader(prepare(Path(test_path))[0])} USING SAMPLE {sample} ROWS").df()
            train = df
        else:
            vals = df[split_column].dropna().unique()
            if len(vals) != 2:
                raise ValueError(f"split column needs exactly 2 values, found {len(vals)}")
            a, b = sorted(map(str, vals))
            train, test = df[df[split_column].astype(str) == a], df[df[split_column].astype(str) == b]
        drift = []
        for c in train.columns:
            if c in (target, split_column) or c not in test.columns:
                continue
            st = types.get(c, "other")
            if st in ("numeric",):
                e_, a_ = train[c].astype(float).to_numpy(), test[c].astype(float).to_numpy()
                p_ = psi(e_, a_)
                ks = sst.ks_2samp(e_[~np.isnan(e_)], a_[~np.isnan(a_)])
                drift.append({"column": c, "psi": round(p_, 4), "ks": round(float(ks.statistic), 4),
                              "ks_p": float(ks.pvalue)})
            elif st == "category":
                cats = pd.concat([train[c], test[c]]).astype(str).value_counts().index[:50]
                e_ = train[c].astype(str).value_counts(normalize=True).reindex(cats, fill_value=0).clip(lower=1e-6)
                a_ = test[c].astype(str).value_counts(normalize=True).reindex(cats, fill_value=0).clip(lower=1e-6)
                drift.append({"column": c, "psi": round(float(((a_ - e_) * np.log(a_ / e_)).sum()), 4)})
        for d in drift:
            if d["psi"] >= 0.25:
                warnings.append({"check": "drift", "severity": "high", "column": d["column"],
                                 "detail": f"PSI {d['psi']:.2f} between train and test (>= 0.25: major shift)."})
            elif d["psi"] >= 0.10:
                warnings.append({"check": "drift", "severity": "medium", "column": d["column"],
                                 "detail": f"PSI {d['psi']:.2f} between train and test (0.10-0.25: moderate shift)."})
        res["drift"] = sorted(drift, key=lambda d: -d["psi"])
    con.close()
    res["note"] = "Warnings only: no column is dropped automatically."
    return res
