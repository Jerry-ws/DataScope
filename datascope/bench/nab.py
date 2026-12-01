"""Validate the anomaly detector on labelled data: NAB `realKnownCause/nyc_taxi.csv`.

NAB (Numenta Anomaly Benchmark, Lavin & Ahmad 2015) ships 30-minute NYC taxi passenger counts
(Jul 2014 - Jan 2015) with 5 labelled anomaly windows (NYC marathon, Thanksgiving, Christmas, New Year,
blizzard). We run the same robust-z + Benjamini-Hochberg detector used in `anomaly_zones`, but CAUSALLY:
each point's baseline (median / MAD for the same weekday x half-hour slot) uses only earlier weeks.

Scoring (event level): consecutive flagged points are merged into detected events.
  recall    = labelled windows containing >= 1 detected event / labelled windows
  precision = detected events overlapping a labelled window / detected events
Pre-registration note: no parameter is fitted on the labels. The FDR levels (0.001 / 0.01 / 0.05), the trailing
8-week baseline, min_weeks=3 and the 2-hour event-merge gap were fixed in advance; the negative-binomial
dispersion alpha is estimated from the unlabelled series itself. The negative-binomial noise floor was developed
on synthetic data, but it was added to THIS detector after a first NAB run (precision 0.10 without it), so the
NAB numbers are not a fully untouched hold-out; a fresh labelled series is needed for that.

Caveat (Wu & Keogh, "Current time series anomaly detection benchmarks are flawed", arXiv 2009.13807):
NAB labels are debatable - e.g. the marathon window coincides with the daylight-saving change, and the
windows are wide - so these numbers are indicative, not definitive.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
from scipy import stats as sst

from ..engine.stats import benjamini_hochberg

DATA_URL = "https://raw.githubusercontent.com/numenta/NAB/master/data/realKnownCause/nyc_taxi.csv"
LABELS_URL = "https://raw.githubusercontent.com/numenta/NAB/master/labels/combined_windows.json"
KEY = "realKnownCause/nyc_taxi.csv"


def download(dest_dir: Path) -> tuple[Path, Path]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    data, labels = dest_dir / "nyc_taxi.csv", dest_dir / "combined_windows.json"
    for url, p in ((DATA_URL, data), (LABELS_URL, labels)):
        if not p.exists():
            r = httpx.get(url, timeout=60, follow_redirects=True, headers={"User-Agent": "DataScope/0.1"})
            r.raise_for_status()
            p.write_bytes(r.content)
    return data, labels


def detect(series: pd.Series, q: float = 0.01, min_weeks: int = 3, two_sided: bool = True) -> pd.DataFrame:
    """Causal robust-z detector. series: values indexed by timestamp at a fixed frequency."""
    df = series.rename("value").to_frame()
    df["slot"] = df.index.day_of_week * 10000 + df.index.hour * 100 + df.index.minute
    med = np.full(len(df), np.nan)
    mad = np.full(len(df), np.nan)
    hist: dict[int, list[float]] = {}
    for i, (slot, v) in enumerate(zip(df.slot.to_numpy(), df.value.to_numpy())):
        h = hist.setdefault(slot, [])
        if len(h) >= min_weeks:
            arr = np.asarray(h[-8:])                        # trailing 8 weeks
            med[i] = np.median(arr)
            mad[i] = np.median(np.abs(arr - med[i])) * 1.4826
        h.append(v)
    df["expected"] = med
    from ..engine.analyses import _fit_nb_alpha
    okb = ~np.isnan(med)
    alpha = _fit_nb_alpha(df.value.to_numpy()[okb], np.maximum(med[okb], 1.0)) if okb.sum() > 100 else 0.0
    mu = np.maximum(np.nan_to_num(med, nan=1.0), 1.0)
    scale = np.maximum(np.nan_to_num(mad, nan=0.0), np.sqrt(mu + alpha * mu ** 2))
    df["z"] = (df.value - df.expected) / scale
    ok = ~np.isnan(df.z.to_numpy())
    p = np.ones(len(df))
    p[ok] = 2 * sst.norm.sf(np.abs(df.z.to_numpy()[ok])) if two_sided else sst.norm.sf(df.z.to_numpy()[ok])
    df["p"] = p
    reject, qv = benjamini_hochberg(p[ok], q)
    df["flag"] = False
    df.loc[df.index[ok], "flag"] = reject
    return df


def events(flags: pd.Series, gap: str = "2h") -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    ts = flags[flags].index
    out = []
    for t in ts:
        if out and t - out[-1][1] <= pd.Timedelta(gap):
            out[-1] = (out[-1][0], t)
        else:
            out.append((t, t))
    return out


def score(evts, windows) -> dict:
    win = [(pd.Timestamp(a), pd.Timestamp(b)) for a, b in windows]
    hit = lambda e, w: e[0] <= w[1] and e[1] >= w[0]  # noqa: E731
    detected = [any(hit(e, w) for e in evts) for w in win]
    tp_events = [any(hit(e, w) for w in win) for e in evts]
    rec = sum(detected) / len(win) if win else 0.0
    prec = sum(tp_events) / len(evts) if evts else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return {"windows": len(win), "windows_detected": int(sum(detected)), "recall": round(rec, 3),
            "events": len(evts), "true_events": int(sum(tp_events)), "precision": round(prec, 3), "f1": round(f1, 3),
            "per_window": [{"start": str(w[0]), "end": str(w[1]), "detected": d} for w, d in zip(win, detected)]}


def run(dest_dir: Path, qs=(0.001, 0.01, 0.05)) -> dict:
    data, labels = download(dest_dir)
    s = pd.read_csv(data, parse_dates=["timestamp"]).set_index("timestamp")["value"]
    windows = json.loads(labels.read_text(encoding="utf-8"))[KEY]
    res = []
    for q in qs:
        d = detect(s, q=q)
        evts = events(d.flag)
        res.append({"fdr_q": q, **score(evts, windows),
                    "detected_events": [{"start": str(a), "end": str(b)} for a, b in evts[:50]]})
    return {"experiment": "NAB_nyc_taxi", "series_points": int(len(s)), "label_windows": windows, "results": res,
            "caveat": "NAB labels are debatable (Wu & Keogh 2020): e.g. the marathon window coincides with the DST "
                      "change; windows are wide. Treat precision/recall as indicative.",
            "preregistration": "No parameter is fitted on the labels: FDR levels, the 8-week trailing baseline, "
                               "min_weeks=3 and the 2 h event gap were fixed in advance; the dispersion alpha is estimated "
                               "from the unlabelled series. The negative-binomial floor was added after a first NAB run "
                               "(precision 0.10 without it), so these numbers are not an untouched hold-out."}
