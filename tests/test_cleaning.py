"""Generic cleaning on a deliberately dirty dataset: every planted problem must be detected and fixed."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from datascope import cleaning as C


@pytest.fixture()
def dirty(tmp_path):
    rng = np.random.default_rng(0)
    n = 2000
    df = pd.DataFrame({
        "customer_id": np.arange(1, n + 1),
        "age": rng.integers(18, 80, n).astype(float),
        "income": [f"{x:,.2f}" for x in rng.normal(50000, 15000, n)],          # numbers stored as text
        "city": rng.choice(["Taipei", "Tainan", "Kaohsiung"], n),
        "signup_date": pd.date_range("2023-01-01", periods=n, freq="h").strftime("%d/%m/%Y"),
        "plan": rng.choice(["basic", "pro"], n),
        "constant_flag": ["Y"] * n,
        "spend": rng.gamma(2, 50, n).round(2),
        "last_login": pd.date_range("2024-01-01", periods=n, freq="h").strftime("%m/%d/%Y %H:%M"),
    })
    df["churn"] = (rng.random(n) < 0.05).astype(int)                         # imbalanced target (~5%)
    df["refund_issued"] = df["churn"] * 100 + rng.normal(0, 0.01, n)          # leakage: derived from the label
    # plant problems
    df.loc[[3, 10, 50], "age"] = [-5, 999, np.nan]                            # impossible ages + missing
    df.loc[[7, 8, 9], "income"] = ["N/A", "?", ""]                            # disguised missing
    df.loc[[20, 21, 22], "city"] = ["  taipei", "TAIPEI ", "Tai  pei"]       # case / whitespace variants
    df.loc[[30], "spend"] = [-12.0]                                           # negative spend
    df.loc[40:44, "plan"] = None                                              # real missing
    df.loc[[60], "last_login"] = ["unknown"]                                  # keeps the column as text
    df = pd.concat([df, df.iloc[[100, 101]]], ignore_index=True)              # 2 exact duplicate rows
    path = tmp_path / "customers.csv"
    df.to_csv(path, index=False)
    return path, df


def test_profile_detects_types_and_problems(dirty, tmp_path):
    path, df = dirty
    p = C.profile(path)
    cols = {c["name"]: c for c in p["profile"]}
    assert p["rows"] == len(df) and p["duplicate_rows"] == 2
    assert cols["customer_id"]["semantic_type"] == "id"
    assert cols["income"]["semantic_type"] == "numeric_string" and cols["income"]["disguised_missing"] >= 2
    assert cols["signup_date"]["semantic_type"] in ("date", "date_string")    # DuckDB may already parse it
    assert cols["last_login"]["semantic_type"] == "date_string" and cols["last_login"]["date_format"] == "%m/%d/%Y %H:%M"
    assert cols["city"]["semantic_type"] == "category"
    assert cols["city"]["distinct_normalized"] < cols["city"]["distinct_exact"]
    assert cols["age"]["min"] == -5 and cols["age"]["max"] == 999
    assert cols["constant_flag"]["top_share"] == 1.0


def test_rule_suggestions_cover_every_problem(dirty):
    path, _ = dirty
    rules = C.suggest_rules(C.profile(path), target="churn")
    kinds = {(r["kind"], r["column"]) for r in rules}
    for k in [("duplicate_rows", None), ("disguised_missing", "income"), ("cast_numeric", "income"),
              ("cast_date", "last_login"), ("normalize_category", "city"), ("range", "age"),
              ("non_negative", "spend"), ("missing", "plan"), ("constant_column", "constant_flag")]:
        assert k in kinds, k
    for r in rules:
        assert r["reason"] and "affected_rows" in r
    miss_plan = next(r for r in rules if r["kind"] == "missing" and r["column"] == "plan")
    assert not miss_plan["enabled"] and miss_plan["params"]["strategy"] == "keep"     # nothing imputed by default


def test_apply_cleans_without_touching_source(dirty, tmp_path):
    path, df = dirty
    before_hash = C.file_hash(path)
    rules = C.suggest_rules(C.profile(path), target="churn")
    for r in rules:   # user choices: impute plan with the mode, drop the constant column
        if r["kind"] == "missing" and r["column"] == "plan":
            r["enabled"], r["params"]["strategy"] = True, "mode"
        if r["kind"] == "constant_column":
            r["enabled"] = True
    rep = C.apply_rules(path, rules, tmp_path / "out")
    assert C.file_hash(path) == before_hash
    assert rep["rows_in"] == rep["rows_out"] + rep["quarantined"]
    clean = pd.read_parquet(rep["outputs"]["clean_parquet"])
    quar = pd.read_parquet(rep["outputs"]["quarantine_parquet"])
    assert len(clean) == len(df) - 2 - 3                       # 2 duplicates, ages -5/999, spend -12
    assert set(quar.dq_reason.str.split(":").str[1]) == {"duplicate_rows", "range", "non_negative"}
    assert clean.age.between(0, 120).all() or clean.age.isna().any()
    assert (clean.spend >= 0).all()
    assert pd.api.types.is_float_dtype(clean.income) and clean.income.isna().sum() == 3
    assert pd.api.types.is_datetime64_any_dtype(clean.last_login) and clean.last_login.isna().sum() == 1
    assert set(clean.city.unique()) == {"Taipei", "Tainan", "Kaohsiung"}
    assert clean.plan.isna().sum() == 0 and rep["imputation"]["plan"]["strategy"] == "mode"
    assert "constant_flag" not in clean.columns
    assert clean.age.isna().sum() == 1                          # missing age kept (default: no imputation)


def test_flag_strategy_adds_indicator(dirty, tmp_path):
    path, _ = dirty
    rules = C.suggest_rules(C.profile(path))
    for r in rules:
        if r["kind"] == "missing" and r["column"] == "age":
            r["enabled"], r["params"]["strategy"] = True, "flag"
    rep = C.apply_rules(path, rules, tmp_path / "out")
    clean = pd.read_parquet(rep["outputs"]["clean_parquet"])
    assert "age_was_missing" in clean.columns and clean.age_was_missing.sum() == 1


def test_ml_checks_find_leakage_imbalance_constant(dirty):
    path, _ = dirty
    res = C.ml_checks(path, "churn")
    checks = {(w["check"], w["column"]) for w in res["warnings"]}
    assert ("target_leakage", "refund_issued") in checks
    assert ("class_imbalance", "churn") in checks
    assert ("constant_column", "constant_flag") in checks
    assert not any(w["column"] == "spend" and w["check"] == "target_leakage" for w in res["warnings"])
    assert res["task"] == "classification"


def test_drift_detection(tmp_path):
    rng = np.random.default_rng(1)
    df = pd.DataFrame({"x": np.r_[rng.normal(0, 1, 1000), rng.normal(1.5, 1, 1000)],
                       "z": rng.normal(0, 1, 2000),
                       "split": ["train"] * 1000 + ["test"] * 1000,
                       "y": rng.integers(0, 2, 2000)})
    p = tmp_path / "d.parquet"
    df.to_parquet(p)
    res = C.ml_checks(p, "y", split_column="split")
    d = {r["column"]: r for r in res["drift"]}
    assert d["x"]["psi"] > 0.25 and d["z"]["psi"] < 0.1
    assert any(w["check"] == "drift" and w["column"] == "x" for w in res["warnings"])


def _messy_frame(n=600):
    rng = np.random.default_rng(2)
    dates = pd.date_range("2024-01-01", periods=n, freq="D")
    mixed = [d.strftime("%Y-%m-%d") if i % 3 == 0 else d.strftime("%Y/%m/%d") if i % 3 == 1 else d.strftime("%Y%m%d")
             for i, d in enumerate(dates)]
    eu = [f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") for x in rng.uniform(100, 50000, n)]
    return pd.DataFrame({"城市": rng.choice(["台北市", "台南市", "高雄市"], n), "金額": eu, "日期": mixed,
                         "數量": rng.integers(1, 9, n)}), dates


@pytest.mark.parametrize("encoding,sep", [("big5", ";"), ("utf-8-sig", "|"), ("cp950", "\t")])
def test_messy_csv_encoding_delimiter_numbers_dates(tmp_path, encoding, sep):
    df, dates = _messy_frame()
    path = tmp_path / f"messy_{encoding}.csv"
    df.to_csv(path, index=False, sep=sep, encoding=encoding)
    raw_before = path.read_bytes()
    prof = C.profile(path)
    cols = {c["name"]: c for c in prof["profile"]}
    assert set(cols) == {"城市", "金額", "日期", "數量"}                     # header decoded, BOM stripped
    assert prof["encoding"] in (encoding, "big5", "cp950", "utf-8-sig")
    assert cols["金額"]["semantic_type"] == "numeric_string" and cols["金額"]["number_format"] == "eu"
    assert cols["日期"]["semantic_type"] == "date_string" and len(cols["日期"]["date_formats"]) == 3
    rules = C.suggest_rules(prof)
    rep = C.apply_rules(path, rules, tmp_path / "out")
    clean = pd.read_parquet(rep["outputs"]["clean_parquet"])
    assert path.read_bytes() == raw_before                                    # original untouched
    expected = df["金額"].str.replace(".", "", regex=False).str.replace(",", ".", regex=False).astype(float)
    assert np.allclose(clean["金額"].to_numpy(), expected.to_numpy())
    assert (pd.to_datetime(clean["日期"]).dt.normalize().to_numpy() == dates.to_numpy()).all()
    assert set(clean["城市"]) == {"台北市", "台南市", "高雄市"}


def test_large_file_profile_stays_out_of_core(tmp_path):
    """1M rows: profiling and rule application run in DuckDB; Python memory must not grow with the file."""
    import psutil
    import duckdb
    path = tmp_path / "big.parquet"
    duckdb.execute(f"""COPY (SELECT i AS id, (i % 97)::DOUBLE / 3 AS x, CASE WHEN i % 1000 = 0 THEN NULL ELSE i % 5 END AS cat,
                     CASE WHEN i % 50000 = 0 THEN -1 ELSE (i % 300) END AS amount, 'v' || (i % 7) AS label
                     FROM range(1000000) t(i)) TO '{str(path).replace(chr(92), '/')}' (FORMAT parquet)""")
    proc = psutil.Process()
    peak = [proc.memory_info().rss]
    import threading
    import time
    stop = threading.Event()

    def poll():
        while not stop.is_set():
            peak[0] = max(peak[0], proc.memory_info().rss)
            time.sleep(0.01)
    t = threading.Thread(target=poll, daemon=True)
    base = proc.memory_info().rss
    t.start()
    t0 = time.perf_counter()
    prof = C.profile(path)
    rules = C.suggest_rules(prof)
    rep = C.apply_rules(path, rules, tmp_path / "out")
    elapsed = time.perf_counter() - t0
    stop.set()
    t.join()
    assert prof["rows"] == 1_000_000 and rep["rows_in"] == 1_000_000
    assert any(r["kind"] == "non_negative" and r["column"] == "amount" for r in rules)
    assert rep["quarantined"] == 20                                          # the planted -1 amounts
    # a pandas copy of this frame would be ~60 MB+; DuckDB streams, so Python-side growth stays modest
    assert (peak[0] - base) / 2**20 < 600, (peak[0] - base) / 2**20
    assert elapsed < 120


def test_mixed_datetime_formats_and_roc_and_text_ids(tmp_path):
    """Y/m/d H:M mixed with d-m-Y H:M (Taiwanese factory export style), ROC years, and a text batch id."""
    rng = np.random.default_rng(4)
    n = 1200
    ts = pd.date_range("2026-01-01 00:01", periods=n, freq="37min")
    mixed = [t.strftime("%d-%m-%Y %H:%M") if i % 4 == 0 else t.strftime("%Y/%m/%d %H:%M") for i, t in enumerate(ts)]
    roc = [f"{t.year - 1911}/{t.month:02d}/{t.day:02d}" for t in ts]
    df = pd.DataFrame({"量測時間": mixed, "民國日期": roc, "批號": [f"B{i}" for i in range(n)],
                       "溫度": rng.normal(25, 2, n).round(2), "良品": (rng.random(n) < 0.3).astype(int)})
    path = tmp_path / "factory.csv"
    df.to_csv(path, index=False, encoding="big5")
    prof = C.profile(path)
    cols = {c["name"]: c for c in prof["profile"]}
    assert cols["量測時間"]["semantic_type"] == "date_string"
    assert set(cols["量測時間"]["date_formats"]) == {"%Y/%m/%d %H:%M", "%d-%m-%Y %H:%M"}
    roc = cols["民國日期"]   # either kept as text (ROC format) or auto-parsed by DuckDB as the year 115 (roc_suspect)
    assert (roc["semantic_type"] == "date_string" and roc["date_format"].startswith("ROC:")) or roc.get("roc_suspect")
    assert cols["批號"]["semantic_type"] == "id"
    rules = C.suggest_rules(prof)
    kinds = {(r["kind"], r["column"]) for r in rules}
    assert ("cast_date", "量測時間") in kinds and (("cast_date", "民國日期") in kinds or ("roc_year", "民國日期") in kinds)
    rep = C.apply_rules(path, rules, tmp_path / "out")
    clean = pd.read_parquet(rep["outputs"]["clean_parquet"])
    assert (pd.to_datetime(clean["量測時間"]).to_numpy() == ts.to_numpy()).all()
    assert (pd.to_datetime(clean["民國日期"]).to_numpy() == ts.normalize().to_numpy()).all()
    ml = C.ml_checks(path, "良品")
    assert any(w["check"] == "id_column" and w["column"] == "批號" for w in ml["warnings"])
