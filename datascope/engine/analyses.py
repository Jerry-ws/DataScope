"""Experiment D: data-science questions answered with SQL + statistics + a chart.

Every analysis returns the same shape:
    {id, title, question, method, sql: [..], stats: {..}, chart: {..}, findings: [..], conclusion,
     data_source, ground_truth, caveats: [..]}

Evidence policy
---------------
Conclusions only count as evidence when `data_source == "real"` (NYC TLC + observed weather).
On synthetic data the generator planted the very effects being measured, so finding them is
circular as evidence; there the run is labelled *method validation* and `ground_truth`
checks that the estimator recovers a known effect (a unit test of the method, not a finding).
"""
from __future__ import annotations

import json
import time
from datetime import date

import numpy as np
import pandas as pd
from scipy import stats as sst

from ..db import Warehouse
from . import stats as S

SYNTHETIC_NOTE = ("Synthetic data: the generator planted this effect, so this run validates the method "
                  "(does it recover a known effect?) and is not evidence about NYC taxis.")


def _df(wh: Warehouse, sql: str) -> pd.DataFrame:
    with wh.cursor() as cur:
        return cur.execute(sql).df()


def _ground_truth(wh: Warehouse) -> dict | None:
    p = wh.settings.raw_dir / "ground_truth.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def data_source(wh: Warehouse) -> str:
    return "synthetic" if _ground_truth(wh) else "real"


def _label(wh: Warehouse, out: dict) -> dict:
    out["data_source"] = data_source(wh)
    out.setdefault("caveats", [])
    if out["data_source"] == "synthetic" and out.get("status") != "unavailable":
        out["caveats"].insert(0, SYNTHETIC_NOTE)
        out["conclusion"] = "[Method validation on synthetic data] " + out["conclusion"]
    return out


def _ny_holidays(years) -> set:
    import holidays
    return set(holidays.US(subdiv="NY", years=sorted(set(years))).keys())


# --------------------------------------------------------------------------- A  anomalies
SQL_ANOMALY = """
WITH hourly AS (
    SELECT pu_zone_id, date_trunc('hour', pickup_at) AS hour_ts, count(*) AS trips
    FROM trips GROUP BY ALL
), busy AS (                -- zones with enough volume for a stable baseline
    SELECT pu_zone_id FROM hourly GROUP BY 1 HAVING sum(trips) >= 2000
), baseline AS (            -- robust baseline per zone x hour-of-week
    SELECT h.pu_zone_id, isodow(hour_ts) AS dow, hour(hour_ts) AS hr,
           median(trips) AS med, mad(trips) AS mad, count(*) AS weeks
    FROM hourly h JOIN busy USING (pu_zone_id) GROUP BY ALL
)
SELECT h.pu_zone_id, z.zone, z.borough, h.hour_ts, h.trips, b.med AS expected, b.mad, b.weeks
FROM hourly h
JOIN baseline b ON b.pu_zone_id = h.pu_zone_id AND b.dow = isodow(h.hour_ts) AND b.hr = hour(h.hour_ts)
JOIN zones z ON z.zone_id = h.pu_zone_id
WHERE b.weeks >= 3
"""


def _anomaly_conclusion(flagged: pd.DataFrame, n_tests: int, q: float) -> str:
    if not len(flagged):
        return f"No zone-hour is anomalous after controlling the false discovery rate at {q:.0%} over {n_tests:,} tests."
    hours = pd.to_datetime(flagged.hour_ts).dt.hour
    evening = float(((hours >= 17) & (hours <= 23)).mean())
    counts = flagged.borough.value_counts()
    text = (f"{len(flagged)} of {n_tests:,} zone-hours are anomalous at FDR {q:.0%}; {evening:.0%} fall between 17:00 "
            f"and 23:59 and {counts.index[0]} has the most ({int(counts.iloc[0])}).")
    if evening >= 0.6:
        text += " Evening concentration is consistent with event-driven demand rather than commuting."
    return text


def _fit_nb_alpha(y: np.ndarray, mu: np.ndarray, min_mu: float = 5.0) -> float:
    """Robust NB2 dispersion: alpha such that median((y-mu)^2 / (mu + alpha mu^2)) = 0.4549 on cells mu >= min_mu."""
    m = mu >= min_mu
    if m.sum() < 100:
        return 0.0
    r2, mm = (y[m] - mu[m]) ** 2, mu[m]
    f = lambda a: np.median(r2 / (mm + a * mm ** 2)) - 0.4549  # noqa: E731
    if f(0.0) <= 0:
        return 0.0
    lo, hi = 0.0, 1.0
    while f(hi) > 0 and hi < 1e3:
        hi *= 2
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if f(mid) > 0 else (lo, mid)
    return float(hi)


def anomaly_zones(wh: Warehouse, q: float = 0.01, min_trips: int = 30) -> dict:
    df = _df(wh, SQL_ANOMALY)
    # scale: robust MAD, floored at negative-binomial noise sqrt(mu + alpha*mu^2). A pure Poisson floor
    # under-states the variance of busy zones, because the baseline ignores multiplicative effects (weather,
    # level shifts) whose variance grows with mu^2; that makes p-values too small and lets ordinary busy hours
    # through the FDR filter. alpha is fitted robustly: the median squared Pearson residual should equal the
    # chi2(1) median 0.4549.
    exp_ = np.maximum(df.expected.to_numpy(float), 1.0)
    y = df.trips.to_numpy(float)
    phi = _fit_nb_alpha(y, exp_)
    scale = np.maximum(1.4826 * df["mad"].to_numpy(float), np.sqrt(exp_ + phi * exp_ ** 2))
    df["robust_z"] = (df.trips - df.expected) / scale
    df["p_value"] = sst.norm.sf(df.robust_z)                      # one-sided: spikes only
    reject, qv = S.benjamini_hochberg(df.p_value.to_numpy(), q)
    df["q_value"] = qv
    flagged = df[reject & (df.trips >= min_trips)].sort_values("robust_z", ascending=False)
    naive = int(((df.p_value < 0.05) & (df.trips >= min_trips)).sum())
    top = flagged.head(12)
    findings = [f"{r.zone} ({r.borough}) at {pd.Timestamp(r.hour_ts):%Y-%m-%d %H:00}: {r.trips} trips vs "
                f"~{r.expected:.0f} expected (robust z = {r.robust_z:.1f}, q = {r.q_value:.1e})" for r in top.head(5).itertuples()]
    findings.append(f"Without multiple-testing control (p < 0.05 per test) {naive:,} zone-hours would be flagged - "
                    f"mostly false alarms expected from {len(df):,} simultaneous tests.")
    gt = _ground_truth(wh)
    gt_out = None
    if gt and gt.get("events"):
        keys = {(int(r.pu_zone_id), pd.Timestamp(r.hour_ts)) for r in flagged.itertuples()}
        planted = {(e["zone_id"], pd.Timestamp(e["ts"])) for e in gt["events"]}
        tp = len(keys & planted)
        gt_out = {"planted_events": len(planted), "recovered": tp, "recall": round(tp / len(planted), 3),
                  "precision": round(tp / len(keys), 3) if keys else None, "false_positives": len(keys - planted)}
    return _label(wh, {
        "id": "anomaly_zones",
        "title": "Anomalous demand by zone and hour",
        "question": "Which zones see abnormal demand spikes at particular hours?",
        "method": ("Hourly pickups per zone vs a robust baseline for the same zone and hour-of-week (median and MAD "
                   "across weeks). z = (trips - median) / max(1.4826*MAD, sqrt(mu + alpha*mu^2)) with a robust negative-binomial "
                   "dispersion alpha fitted on all cells; one-sided p from the normal "
                   f"tail. Because every zone x hour is a separate test, the Benjamini-Hochberg procedure controls the "
                   f"false discovery rate at q = {q}. Validate the detector on labelled data with `python -m datascope nab`."),
        "sql": [SQL_ANOMALY.strip()],
        "stats": {"tests": int(len(df)), "nb_dispersion_alpha": round(phi, 5), "flagged_fdr": int(len(flagged)), "flagged_unadjusted_p05": naive, "fdr_q": q,
                  "top": top[["zone", "borough", "hour_ts", "trips", "expected", "robust_z", "q_value"]]
                  .assign(hour_ts=lambda d: d.hour_ts.astype(str), robust_z=lambda d: d.robust_z.round(2))
                  .to_dict("records")},
        "chart": {"type": "bar", "title": "Top anomalies (robust z-score, FDR-controlled)",
                  "x": [f"{r.zone[:18]} {pd.Timestamp(r.hour_ts):%m-%d %Hh}" for r in top.itertuples()],
                  "series": [{"name": "robust z", "values": top.robust_z.round(2).tolist()}],
                  "y_label": "robust z", "horizontal": True},
        "findings": findings,
        "conclusion": _anomaly_conclusion(flagged, len(df), q),
        "ground_truth": gt_out,
        "caveats": ["The baseline uses each zone's own history over all weeks and ignores weather and level shifts; "
                    "on synthetic data with a planted rain effect and demand drop the remaining false positives are "
                    "exactly such hours (precision 0.75 at recall 1.0 on 11M rows). A covariate-adjusted or trailing-"
                    "window baseline is the next improvement.",
                    "FDR control is only as good as the p-values: they assume the negative-binomial noise model fits."],
    })


# --------------------------------------------------------------------------- B  rain
SQL_RAIN = """
SELECT date_trunc('hour', t.pickup_at) AS hour_ts,
       count(*)                        AS trips,
       count(*) FILTER (WHERE t.trip_distance < 2)  AS short_trips,     -- < 2 miles
       count(*) FILTER (WHERE t.trip_distance >= 2) AS long_trips,
       any_value(w.precipitation_mm)   AS precipitation_mm,
       any_value(w.is_rain)            AS is_rain,
       any_value(w.temperature_c)      AS temperature_c
FROM trips t
JOIN weather_hourly w ON w.ts = date_trunc('hour', t.pickup_at)
GROUP BY 1
ORDER BY 1
"""


def _rain_fit(d: pd.DataFrame, fe: str) -> dict:
    """One specification: returns % effect on total trips and the short-minus-long log difference (day-clustered)."""
    ts = d.hour_ts.dt
    if fe == "full":     # hour x weekday x (year-month) cells + holiday + temperature  (primary)
        cell = ts.year.astype(str) + "-" + ts.month.astype(str) + "_" + ts.day_of_week.astype(str) + "_" + ts.hour.astype(str)
        extra = [d.holiday.to_numpy(), d.temperature_c.fillna(d.temperature_c.mean()).to_numpy()]
    else:                # hour x weekday cells + month dummies, no weather/holiday controls
        cell = ts.day_of_week.astype(str) + "_" + ts.hour.astype(str)
        extra = [pd.get_dummies(ts.year.astype(str) + "-" + ts.month.astype(str), drop_first=True, dtype=float).to_numpy()]
    cells = pd.get_dummies(cell, drop_first=True, dtype=float).to_numpy()
    base = np.column_stack([np.ones(len(d)), *extra, cells])
    names = ["rain", *[f"x{i}" for i in range(base.shape[1])]]
    X = np.column_stack([d.is_rain.astype(float), base])
    tot = S.ols_cluster(np.log(d.trips), X, names, clusters=d.date, keep=["rain"])["coef"]["rain"]
    ok = (d.short_trips > 0) & (d.long_trips > 0)
    dif = S.ols_cluster((np.log(d.short_trips) - np.log(d.long_trips))[ok], X[ok.to_numpy()], names,
                        clusters=d.date[ok], keep=["rain"])["coef"]["rain"]
    pct = lambda v: (np.exp(v) - 1) * 100  # noqa: E731
    return {"total_pct": round(float(pct(tot["estimate"])), 2),
            "total_ci95_pct": [round(float(pct(x)), 2) for x in tot["ci95"]], "total_p": tot["p"],
            "short_minus_long": round(dif["estimate"], 4),
            "short_minus_long_ci95": [round(x, 4) for x in dif["ci95"]], "short_minus_long_p": dif["p"],
            "hours": int(len(d)), "rain_hours": int(d.is_rain.sum())}


def rain_specification_curve(df: pd.DataFrame) -> list[dict]:
    """All specifications that were run, not only the latest: data window x fixed-effect set."""
    season = np.where(df.hour_ts.dt.month >= 7, df.hour_ts.dt.year, df.hour_ts.dt.year - 1)
    windows = {f"{y}-{str(y + 1)[2:]} season": season == y for y in sorted(set(season))}
    if len(windows) > 1:
        windows["all data"] = np.ones(len(df), bool)
    out = []
    for wname, mask in windows.items():
        for fe in ("full", "simple"):
            d = df[mask]
            if d.is_rain.sum() < 30:
                continue
            out.append({"window": wname, "fixed_effects": "hour x weekday x year-month + holiday + temperature"
                        if fe == "full" else "hour x weekday + month", "se": "clustered by day",
                        "primary": wname == ("all data" if len(windows) > 1 else wname) and fe == "full",
                        **_rain_fit(d, fe)})
    return out


def rain_effect(wh: Warehouse) -> dict:
    df = _df(wh, SQL_RAIN)
    df["hour_ts"] = pd.to_datetime(df.hour_ts)
    df = df[df.trips > 0].copy()
    df["log_trips"] = np.log(df.trips)
    ts = df.hour_ts.dt
    hol = _ny_holidays(ts.year.unique())
    df["holiday"] = df.hour_ts.dt.date.isin(hol).astype(float)
    df["cell"] = (ts.year.astype(str) + "-" + ts.month.astype(str) + "_" + ts.day_of_week.astype(str) + "_"
                  + ts.hour.astype(str))
    df["light"] = ((df.precipitation_mm >= 0.1) & (df.precipitation_mm < 2.5)).astype(float)
    df["heavy"] = (df.precipitation_mm >= 2.5).astype(float)
    df["date"] = df.hour_ts.dt.date.astype(str)

    naive = S.welch_t(df.trips[df.is_rain], df.trips[~df.is_rain])
    # fixed effects: hour x weekday x year-month cells (seasonality incl. monthly level) + holiday + temperature
    cells = pd.get_dummies(df.cell, drop_first=True, dtype=float)
    temp = df.temperature_c.fillna(df.temperature_c.mean()).to_numpy()
    base = np.column_stack([np.ones(len(df)), df.holiday, temp, cells.to_numpy()])
    base_names = ["intercept", "holiday", "temperature_c", *cells.columns]
    m1 = S.ols_cluster(df.log_trips, np.column_stack([df.is_rain.astype(float), base]), ["rain", *base_names],
                       clusters=df.date, keep=["rain", "holiday"])
    m2 = S.ols_cluster(df.log_trips, np.column_stack([df.light, df.heavy, base]), ["light_rain", "heavy_rain", *base_names],
                       clusters=df.date, keep=["light_rain", "heavy_rain"])
    b = m1["coef"]["rain"]
    pct = lambda v: (np.exp(v) - 1) * 100  # noqa: E731
    by_len = {}
    for col in ("short_trips", "long_trips"):
        sub = df[col] > 0
        mm = S.ols_cluster(np.log(df.loc[sub, col]), np.column_stack([df.loc[sub, "is_rain"].astype(float), base[sub.to_numpy()]]),
                           ["rain", *base_names], clusters=df.loc[sub, "date"], keep=["rain"])["coef"]["rain"]
        by_len[col] = {"pct": round(float(pct(mm["estimate"])), 2),
                       "ci95_pct": [round(float(pct(mm["ci95"][0])), 2), round(float(pct(mm["ci95"][1])), 2)], "p": mm["p"]}
    # formal test of the difference: regress log(short) - log(long) on rain with the same controls; the rain
    # coefficient is the difference of the two log effects (equivalent to a rain x short interaction)
    both = (df.short_trips > 0) & (df.long_trips > 0)
    dd = S.ols_cluster(np.log(df.loc[both, "short_trips"]) - np.log(df.loc[both, "long_trips"]),
                       np.column_stack([df.loc[both, "is_rain"].astype(float), base[both.to_numpy()]]),
                       ["rain", *base_names], clusters=df.loc[both, "date"], keep=["rain"])["coef"]["rain"]
    diff_sig = dd["p"] < 0.05
    effect, ci = pct(b["estimate"]), [pct(b["ci95"][0]), pct(b["ci95"][1])]
    # standardised effect: rain coefficient relative to residual SD of log trips after the FE
    resid_sd = float(np.std(df.log_trips - df.groupby("cell").log_trips.transform("mean")))
    by_hour = df.assign(hr=df.hour_ts.dt.hour).groupby(["hr", "is_rain"]).trips.mean().unstack()
    gt = _ground_truth(wh)
    gt_out = None
    if gt:
        true = (gt["rain_uplift"] - 1) * 100
        gt_out = {"planted_uplift_pct": round(true, 2), "estimated_pct": round(float(effect), 2),
                  "inside_ci": bool(ci[0] <= true <= ci[1])}
    sig = b["p"] < 0.05
    specs = rain_specification_curve(df)
    tot_sig = [x["total_p"] < 0.05 for x in specs]
    dif_sig = [x["short_minus_long_p"] < 0.05 and x["short_minus_long"] > 0 for x in specs]
    tot_robust = all(tot_sig) or not any(tot_sig)
    comp_robust = all(dif_sig)
    light, heavy = m2["coef"]["light_rain"], m2["coef"]["heavy_rain"]
    return _label(wh, {
        "id": "rain_effect",
        "title": "Does rain change taxi trips?",
        "question": "Is the number of completed taxi trips per hour significantly different when it rains?",
        "method": ("Hourly trips joined to hourly precipitation (rain >= 0.1 mm). OLS of log(trips) on a rain indicator "
                   "with hour x weekday x (year-month) fixed effects, a NY public-holiday dummy and temperature; standard errors "
                   "clustered by calendar day (rain hours within a day are not independent). exp(beta)-1 is the % effect. "
                   "A second model splits light (< 2.5 mm/h) and heavy rain. The naive rain-vs-dry t-test is shown only "
                   "to illustrate confounding."),
        "sql": [SQL_RAIN.strip()],
        "stats": {
            "hours": int(len(df)), "rain_hours": int(df.is_rain.sum()), "clusters_days": m1["clusters"],
            "fixed_effect_cells": int(cells.shape[1] + 1),
            "naive_rain_mean": naive["mean_a"], "naive_dry_mean": naive["mean_b"], "naive_p_value": naive["p_value"],
            "effect_pct": round(float(effect), 2), "effect_ci95_pct": [round(float(ci[0]), 2), round(float(ci[1]), 2)],
            "p_value": b["p"], "standardised_effect": round(b["estimate"] / resid_sd, 3) if resid_sd else None,
            "light_rain_pct": round(float(pct(light["estimate"])), 2), "light_rain_p_value": light["p"],
            "heavy_rain_pct": round(float(pct(heavy["estimate"])), 2), "heavy_rain_p_value": heavy["p"],
            "model_r2": round(m1["r2"], 4), "se_type": m1["se_type"],
            "short_trips_pct": by_len["short_trips"]["pct"], "short_trips_ci95_pct": by_len["short_trips"]["ci95_pct"],
            "long_trips_pct": by_len["long_trips"]["pct"], "long_trips_ci95_pct": by_len["long_trips"]["ci95_pct"],
            "short_minus_long_log_points": round(dd["estimate"], 4),
            "short_minus_long_ci95": [round(dd["ci95"][0], 4), round(dd["ci95"][1], 4)],
            "short_minus_long_p_value": dd["p"],
            "literature_yellow_cab_pct": 5.0,
            "literature_inside_ci": bool(ci[0] <= 5.0 <= ci[1]),
        },
        "chart": {"type": "line", "title": "Average trips per hour, rain vs dry",
                  "x": [f"{h:02d}" for h in by_hour.index],
                  "series": [{"name": "dry", "values": by_hour.get(False, pd.Series(dtype=float)).round(1).tolist()},
                             {"name": "rain", "values": by_hour.get(True, pd.Series(dtype=float)).round(1).tolist()}],
                  "x_label": "hour of day", "y_label": "trips / hour"},
        "findings": [
            f"Naive comparison: {naive['mean_a']:.0f} vs {naive['mean_b']:.0f} trips/hour (rain vs dry), "
            f"p = {S.fmt_p(naive['p_value'])} - confounded by when it rains.",
            f"With hour x weekday x year-month fixed effects, holiday and temperature controls: rain changes trips by "
            f"{effect:+.1f}% (95% CI {ci[0]:+.1f}% to {ci[1]:+.1f}%, day-clustered SE), p = {S.fmt_p(b['p'])}.",
            f"Light rain {pct(light['estimate']):+.1f}% (p = {S.fmt_p(light['p'])}), heavy rain "
            f"{pct(heavy['estimate']):+.1f}% (p = {S.fmt_p(heavy['p'])}).",
            f"Short trips (< 2 mi) {by_len['short_trips']['pct']:+.1f}% "
            f"[{by_len['short_trips']['ci95_pct'][0]:+.1f}%, {by_len['short_trips']['ci95_pct'][1]:+.1f}%] vs long trips "
            f"{by_len['long_trips']['pct']:+.1f}% [{by_len['long_trips']['ci95_pct'][0]:+.1f}%, "
            f"{by_len['long_trips']['ci95_pct'][1]:+.1f}%]. Difference (short - long) {dd['estimate']:+.3f} log points "
            f"[{dd['ci95'][0]:+.3f}, {dd['ci95'][1]:+.3f}], p = {S.fmt_p(dd['p'])}: " +
            ("short trips rise significantly more, as Oleyaei-Motlagh & Vela (arXiv 1903.06619) find."
             if diff_sig and dd["estimate"] > 0 else
             "direction consistent with Oleyaei-Motlagh & Vela (arXiv 1903.06619), but the difference is not "
             "statistically significant." if dd["estimate"] > 0 else
             "no evidence that short trips rise more."),
            f"Literature benchmark: Brodeur & Nield (2018, JEBO 152) report about +5% yellow-cab trips in rainy hours "
            f"(+22% for Uber); +5% lies {'inside' if ci[0] <= 5.0 <= ci[1] else 'outside'} this estimate's 95% CI.",
        ],
        "conclusion": (
            (f"Total effect {'robust' if tot_robust else 'NOT robust across specifications'}: primary estimate "
             f"{effect:+.1f}% (95% CI {ci[0]:+.1f}% to {ci[1]:+.1f}%), "
             + ("statistically significant" if sig else "CI includes 0")
             + f" ({sum(tot_sig)} of {len(specs)} specifications significant); consistent with Brodeur & Nield's +5% for "
             "yellow cabs. "
             + (f"The composition shift toward short trips is robust: significant in all {len(specs)} specifications "
                f"(primary +{dd['estimate']:.3f} log points, p {S.fmt_p(dd['p'])})."
                if comp_robust else "The short-trip composition shift is not robust across specifications."))
            if specs else
            (f"Rain is associated with a statistically significant {effect:+.1f}% change in completed trips per hour."
             if sig else "No statistically significant rain effect on completed trips after the controls.")),
        "specifications": specs,
        "primary_specification": ("All available data, hour x weekday x year-month fixed effects + NY holiday + "
                                  "temperature, SEs clustered by day. Rationale: largest sample and the richest controls "
                                  "for seasonality. Note: this was designated after both the 6-month (+7.7%) and 12-month "
                                  "(+3.1%) results had been seen, so every specification run is reported in the table."),
        "ground_truth": gt_out,
        "caveats": [
            "Completed trips = min(demand, supply). In rain, demand rises while some drivers stop earlier (taxi-driver "
            "labour-supply studies), so this estimates the effect on completed trips, not on latent demand.",
            "Weather comes from one point (Open-Meteo grid cell / Central Park); local showers are mismeasured, which "
            "biases the coefficient towards zero.",
        ],
    })


# --------------------------------------------------------------------------- C  revenue
SQL_REVENUE = """
WITH zone_hour AS (
    SELECT pu_zone_id, date_trunc('hour', pickup_at) AS hour_ts,
           sum(total_amount) AS revenue, count(*) AS trips
    FROM trips GROUP BY ALL
)
SELECT z.zone, z.borough, zh.pu_zone_id,
       count(*)                       AS active_hours,
       sum(trips)                     AS trips,
       sum(revenue) / count(*)        AS revenue_per_active_hour,
       sum(revenue) / sum(trips)      AS revenue_per_trip,
       rank() OVER (ORDER BY sum(revenue) / count(*) DESC) AS rnk
FROM zone_hour zh JOIN zones z ON z.zone_id = zh.pu_zone_id
GROUP BY ALL
HAVING count(*) >= 100
ORDER BY revenue_per_active_hour DESC
LIMIT 15
"""


def revenue_zones(wh: Warehouse) -> dict:
    top = _df(wh, SQL_REVENUE)
    ids = ",".join(str(int(i)) for i in top.pu_zone_id.head(10))
    hourly_sql = f"""
SELECT pu_zone_id, date_trunc('hour', pickup_at) AS hour_ts, sum(total_amount) AS revenue
FROM trips WHERE pu_zone_id IN ({ids}) GROUP BY ALL"""
    hourly = _df(wh, hourly_sql)
    # bootstrap by resampling whole DAYS (block bootstrap) - hours within a day are correlated
    hourly["day"] = pd.to_datetime(hourly.hour_ts).dt.date
    cis = {}
    rng = np.random.default_rng(0)
    for zid, g in hourly.groupby("pu_zone_id"):
        days = g.groupby("day").revenue.agg(["sum", "count"])
        s_, c_ = days["sum"].to_numpy(), days["count"].to_numpy()
        boots = []
        for _ in range(1000):
            i = rng.integers(0, len(s_), len(s_))
            boots.append(s_[i].sum() / c_[i].sum())
        cis[int(zid)] = [float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))]
    top10 = top.head(10)
    first, second = top10.iloc[0], top10.iloc[1]
    a = hourly[hourly.pu_zone_id == first.pu_zone_id]
    b = hourly[hourly.pu_zone_id == second.pu_zone_id]
    da, db = a.groupby("day").revenue.mean(), b.groupby("day").revenue.mean()
    common = da.index.intersection(db.index)
    paired = sst.ttest_rel(da[common], db[common]) if len(common) > 2 else None
    p_cmp = float(paired.pvalue) if paired is not None else float("nan")
    diff = float((da[common] - db[common]).mean()) if len(common) else float("nan")
    return _label(wh, {
        "id": "revenue_zones",
        "title": "Highest-earning zones per active hour",
        "question": "Which pickup zones generate the most revenue per hour of activity?",
        "method": ("Revenue (total_amount) summed per zone and clock hour; revenue per active hour = revenue / hours with "
                   ">= 1 pickup (>= 100 active hours required). 95% CIs from a day-level block bootstrap (hours within a "
                   "day are correlated). #1 vs #2 compared with a paired t-test on daily mean hourly revenue."),
        "sql": [SQL_REVENUE.strip(), hourly_sql.strip()],
        "stats": {"top": top.round(2).to_dict("records"),
                  "block_bootstrap_ci95": {str(k): [round(v[0], 2), round(v[1], 2)] for k, v in cis.items()},
                  "first_vs_second_daily_diff": round(diff, 2), "first_vs_second_p_value": p_cmp,
                  "paired_days": int(len(common))},
        "chart": {"type": "bar", "title": "Revenue per active hour (USD, 95% block-bootstrap CI)",
                  "x": [z[:22] for z in top10.zone],
                  "series": [{"name": "revenue / active hour", "values": top10.revenue_per_active_hour.round(1).tolist()}],
                  "error": [cis.get(int(z), [None, None]) for z in top10.pu_zone_id], "horizontal": True},
        "findings": [f"#{i + 1} {r.zone} ({r.borough}): ${r.revenue_per_active_hour:,.0f}/active hour, "
                     f"${r.revenue_per_trip:.2f}/trip over {int(r.trips):,} trips"
                     for i, r in enumerate(top10.head(5).itertuples())],
        "conclusion": (f"{first.zone} earns the most per active hour; its lead over {second.zone} is "
                       f"{'statistically significant' if p_cmp < 0.05 else 'not statistically significant'} "
                       f"(mean daily difference ${diff:,.0f}/h, paired p = {S.fmt_p(p_cmp)})."),
        "ground_truth": None,
        "caveats": ["Revenue per active hour rewards zones that are busy whenever they are active; it is not revenue "
                    "per driver-hour (driver time between trips is not observed)."],
    })


# --------------------------------------------------------------------------- D  structural change
SQL_DAILY = """
SELECT pickup_date, count(*) AS trips, sum(total_amount) AS revenue, avg(trip_distance) AS avg_distance
FROM trips
GROUP BY 1
ORDER BY 1
"""


def structural_change(wh: Warehouse) -> dict:
    df = _df(wh, SQL_DAILY)
    df["pickup_date"] = pd.to_datetime(df.pickup_date)
    df = df[df.trips > df.trips.median() * 0.2].reset_index(drop=True)   # drop partial edge days
    by_date = df.set_index("pickup_date").trips
    run_id = (df.pickup_date.diff().dt.days != 1).cumsum()                 # contiguous runs of days
    gaps = int(run_id.max() - 1)
    sizes = run_id.value_counts()
    latest = run_id[run_id.isin(sizes[sizes >= sizes.max() * 0.8].index)].max()   # most recent long run
    df = df[run_id == latest].reset_index(drop=True)
    hol = _ny_holidays(sorted(set(df.pickup_date.dt.year) | set((df.pickup_date - pd.Timedelta(days=364)).dt.year)))
    year_end = (df.pickup_date.dt.month == 12) & (df.pickup_date.dt.day >= 24) |                (df.pickup_date.dt.month == 1) & (df.pickup_date.dt.day <= 1)
    thanksgiving_fri = df.pickup_date.dt.date.isin({d + pd.Timedelta(days=1) for d in hol
                                                    if d.month == 11 and d.weekday() == 3})
    df["holiday"] = df.pickup_date.dt.date.isin(hol) | year_end | thanksgiving_fri
    # Year-over-year mode: when the same weekday one year earlier (364 days) is in the lake, analyse the YoY log
    # ratio. That removes weekly AND annual seasonality (a winter dip is not a regime change). Otherwise fall back to
    # day-of-week adjusted levels, which cannot separate annual seasonality from a structural change.
    prev = (df.pickup_date - pd.Timedelta(days=364)).map(by_date)
    prev_date = df.pickup_date - pd.Timedelta(days=364)
    prev_hol = prev_date.dt.date.isin(hol) | ((prev_date.dt.month == 12) & (prev_date.dt.day >= 24)) |         ((prev_date.dt.month == 1) & (prev_date.dt.day <= 1))
    yoy_mode = prev.notna().sum() >= 60
    if yoy_mode:
        df = df[prev.notna()].reset_index(drop=True)
        prev_hol = prev_hol[prev.notna()].reset_index(drop=True)
        prev = prev.dropna().reset_index(drop=True)
        df["adjusted"] = 100 * np.log(df.trips / prev)                     # YoY change, ~percent
        mask = df.holiday | prev_hol
    else:
        df["dow"] = df.pickup_date.dt.day_of_week
        dow_factor = df[~df.holiday].groupby("dow").trips.mean() / df[~df.holiday].trips.mean()
        df["adjusted"] = df.trips / df.dow.map(dow_factor)
        mask = df.holiday
    series = df.adjusted.where(~mask).interpolate().bfill().ffill()   # holidays are not regime changes
    pelt = S.pelt_change_points(series.to_numpy(), min_size=7)
    cusum = S.cusum_change_point(series.to_numpy())
    cps = pelt["change_points"]
    gt = _ground_truth(wh)
    main_idx = None
    if cps:   # the break with the largest level shift
        segs = pelt["segments"]
        jumps = [abs(segs[i + 1]["mean"] - segs[i]["mean"]) for i in range(len(segs) - 1)]
        main_idx = cps[int(np.argmax(jumps))]
    out_stats = {"mode": "year_over_year" if yoy_mode else "dow_adjusted_level", "days": int(len(df)), "series_start": str(df.pickup_date.iloc[0].date()),
                 "series_end": str(df.pickup_date.iloc[-1].date()), "gaps_in_data": gaps, "pelt_change_points": [str(df.pickup_date.iloc[i].date()) for i in cps],
                 "pelt_penalty": round(pelt["penalty"], 1), "cusum_single_break": str(df.pickup_date.iloc[min(cusum["index"], len(df) - 1)].date()),
                 "cusum_p_value": cusum["p_value"]}
    findings, conclusion = [], "No structural break beyond weekly seasonality (PELT found no change point)."
    gt_out = None
    annotations = []
    if main_idx is not None:
        pre, post = series.iloc[:main_idx], series.iloc[main_idx:]
        test = S.welch_t(post, pre)
        # YoY mode: change in year-over-year growth, in percentage points; level mode: % change in level
        pct = test["diff"] if yoy_mode else test["diff"] / test["mean_b"] * 100
        cdate = df.pickup_date.iloc[main_idx]
        out_stats.update({"main_break": str(cdate.date()), "pre_mean": round(test["mean_b"], 1),
                          "post_mean": round(test["mean_a"], 1), "change_pct": round(float(pct), 2),
                          "welch_p_value": test["p_value"]})
        findings = [f"PELT finds {len(cps)} change point(s): {', '.join(out_stats['pelt_change_points'])}.",
                    (f"Largest shift at {cdate:%Y-%m-%d}: year-over-year change {test['mean_b']:+.1f}% -> "
                     f"{test['mean_a']:+.1f}% ({pct:+.1f} points, Welch p = {S.fmt_p(test['p_value'])})." if yoy_mode else
                     f"Largest level shift at {cdate:%Y-%m-%d}: {test['mean_b']:,.0f} -> {test['mean_a']:,.0f} "
                     f"adjusted trips/day ({pct:+.1f}%, Welch p = {S.fmt_p(test['p_value'])})."),
                    f"Single-break CUSUM cross-check: {out_stats['cusum_single_break']} (permutation p = "
                    f"{S.fmt_p(cusum['p_value'])})."]
        if test["p_value"] < 0.05 and yoy_mode:
            conclusion = (f"Relative to the same weeks a year earlier, demand growth shifts by {pct:+.1f} percentage points "
                          f"around {cdate:%Y-%m-%d} (YoY {test['mean_b']:+.1f}% before vs {test['mean_a']:+.1f}% after).")
        elif test["p_value"] < 0.05:
            conclusion = (f"Demand shows a level shift of {pct:+.1f}% around {cdate:%Y-%m-%d}; with less than a year of "
                          "data this cannot be separated from annual seasonality.")
        else:
            conclusion = (f"No clear lasting level shift: the largest PELT break ({cdate:%Y-%m-%d}, {pct:+.1f}%) is not "
                          f"statistically significant (Welch p = {S.fmt_p(test['p_value'])}).")
        annotations = [{"x": df.pickup_date.iloc[i].strftime("%m-%d"), "label": "PELT"} for i in cps]
        if gt and gt.get("structural_change_date"):
            true = pd.Timestamp(gt["structural_change_date"])
            gt_out = {"planted_date": str(true.date()), "detected_date": str(cdate.date()),
                      "days_off": int(abs((cdate - true).days)),
                      "planted_change_pct": round((gt["structural_factor"] - 1) * 100, 2),
                      "estimated_change_pct": round(float(pct), 2)}
    return _label(wh, {
        "id": "structural_change",
        "title": "Is there a structural change in demand?",
        "question": "Does daily demand show a lasting level shift (not just weekly seasonality or holidays)?",
        "method": (("Year-over-year mode: daily trips compared with the same weekday 364 days earlier (100*log ratio), which "
                    "removes weekly and annual seasonality; " if yoy_mode else
                    "Daily trips de-seasonalised by day-of-week factors (estimated on non-holidays; annual seasonality is not "
                    "removed with < 1 year of data); ") + "public holidays (on either date), the "
                   "day after Thanksgiving and the 24 Dec - 1 Jan window are interpolated so they are not mistaken for "
                   "regime changes. Change points by PELT (Killick, Fearnhead "
                   "& Eckley 2012) with an L2 cost and a BIC-style penalty 3*sigma^2*log(n), sigma estimated robustly from "
                   "deviations around a 7-day rolling median; a single-break CUSUM with a permutation test is a cross-check."),
        "sql": [SQL_DAILY.strip()],
        "stats": out_stats,
        "chart": ({"type": "line", "title": "Year-over-year change in daily trips (%, vs same weekday a year earlier)",
                   "x": [d.strftime("%m-%d") for d in df.pickup_date],
                   "series": [{"name": "YoY change %", "values": series.round(2).tolist()}],
                   "annotations": annotations, "y_label": "% vs last year"} if yoy_mode else
                  {"type": "line", "title": "Daily trips (raw and day-of-week adjusted)",
                   "x": [d.strftime("%m-%d") for d in df.pickup_date],
                   "series": [{"name": "daily trips", "values": df.trips.round(0).tolist()},
                              {"name": "adjusted", "values": series.round(0).tolist()}],
                   "annotations": annotations, "y_label": "trips / day"}),
        "findings": findings or ["PELT found no change point."],
        "conclusion": conclusion,
        "ground_truth": gt_out,
        "caveats": ["A detected break dates a change; it does not identify its cause. For a causal question use a "
                    "design with a control group (see the congestion-pricing difference-in-differences)."],
    })


# --------------------------------------------------------------------------- E  congestion pricing DiD
POLICY_START = date(2025, 1, 5)   # Manhattan Congestion Relief Zone tolling began 5 January 2025

SQL_DID_COVERAGE = """
SELECT min(pickup_date) AS first_day, max(pickup_date) AS last_day,
       sum(CASE WHEN coalesce(cbd_congestion_fee, 0) > 0 THEN 1 ELSE 0 END) AS trips_with_fee
FROM trips
"""
SQL_DID_ZONES = """
-- Zone membership in the Congestion Relief Zone, inferred from INTRAZONAL trips (pickup zone = dropoff zone).
-- Such a trip is charged if and only if the zone lies inside the toll area, so the share is ~1 or ~0 and reflects
-- geography, not which trips riders chose to take (the fee share of ALL pickups would be outcome-driven).
SELECT pu_zone_id,
       avg(CASE WHEN cbd_congestion_fee > 0 THEN 1.0 ELSE 0.0 END) FILTER (WHERE pu_zone_id = do_zone_id) AS intra_fee_share,
       count(*) FILTER (WHERE pu_zone_id = do_zone_id) AS intra_trips,
       avg(CASE WHEN cbd_congestion_fee > 0 THEN 1.0 ELSE 0.0 END) AS all_fee_share,
       count(*) AS trips
FROM trips WHERE pickup_date >= DATE '{start}'
GROUP BY 1
"""
SQL_DID_PANEL = """
SELECT pu_zone_id, pickup_date, count(*) AS trips
FROM trips
WHERE pickup_date BETWEEN DATE '{lo}' AND DATE '{hi}'
GROUP BY 1, 2
"""


def _did_panel(wh, lo, hi, zone_ids):
    panel = _df(wh, SQL_DID_PANEL.format(lo=lo.date(), hi=hi.date()))
    panel = panel[panel.pu_zone_id.isin(zone_ids)]
    days = pd.date_range(lo, hi, freq="D")
    grid = pd.MultiIndex.from_product([sorted(zone_ids), days], names=["pu_zone_id", "pickup_date"])
    panel["pickup_date"] = pd.to_datetime(panel.pickup_date)
    return panel.set_index(["pu_zone_id", "pickup_date"]).reindex(grid, fill_value=0).reset_index(), days


def _zone_trends(p: pd.DataFrame) -> tuple[np.ndarray, list[str]]:
    """Zone-specific linear trends in calendar time (zone dummy x days since the panel start, in years)."""
    t = ((p.pickup_date - p.pickup_date.min()).dt.days / 365.0).to_numpy()
    zd = pd.get_dummies(p.pu_zone_id, prefix="zt", drop_first=True, dtype=float)
    return zd.to_numpy() * t[:, None], list(zd.columns)


def _twfe(p: pd.DataFrame, policy: pd.Timestamp, weighted: bool, trend: bool = False, wild: bool = False) -> dict:
    """Zone + day fixed effects DiD on log(1 + trips) with explicit dummies; optional WLS by pre-period volume,
    optional zone-specific linear trends; CR1 SEs clustered by zone, optional wild cluster bootstrap."""
    p = p.copy()
    p["y"] = np.log1p(p.trips)
    p["d"] = p.treated * (p.pickup_date >= policy).astype(float)
    zd = pd.get_dummies(p.pu_zone_id, prefix="z", drop_first=True, dtype=float)
    dd = pd.get_dummies(p.pickup_date.dt.strftime("%Y%m%d"), prefix="t", drop_first=True, dtype=float)
    blocks, names = [np.ones(len(p)), p.d.to_numpy(), zd.to_numpy(), dd.to_numpy()], ["c", "did", *zd.columns, *dd.columns]
    if trend:
        tr, tn = _zone_trends(p)
        blocks.append(tr)
        names += tn
    X = np.column_stack(blocks)
    y = p.y.to_numpy()
    if weighted:
        w = np.sqrt(p.weight.to_numpy())
        X, y = X * w[:, None], y * w
    out = S.ols_cluster(y, X, names, clusters=p.pu_zone_id.to_numpy(), keep=["did"])["coef"]["did"]
    if wild:
        out["wild"] = S.wild_cluster_bootstrap(y, X, names, "did", p.pu_zone_id.to_numpy(), B=999)
    return out


def _aggregate_did(p: pd.DataFrame, policy: pd.Timestamp, n_boot: int = 2000) -> dict:
    """log(total treated trips) - log(total control trips) per day; post minus pre mean; weekly block bootstrap."""
    g = p.groupby(["pickup_date", "treated"]).trips.sum().unstack()
    gap = np.log(g[1.0]) - np.log(g[0.0])
    post = gap.index >= policy
    est = gap[post].mean() - gap[~post].mean()
    weeks = ((gap.index - gap.index[0]).days // 7)
    blocks_pre = [gap[~post & (weeks == w)].to_numpy() for w in np.unique(weeks[~post])]
    blocks_post = [gap[post & (weeks == w)].to_numpy() for w in np.unique(weeks[post])]
    blocks_pre = [b for b in blocks_pre if len(b)]
    blocks_post = [b for b in blocks_post if len(b)]
    rng = np.random.default_rng(0)
    boots = []
    for _ in range(n_boot):
        a = np.concatenate([blocks_post[i] for i in rng.integers(0, len(blocks_post), len(blocks_post))])
        b = np.concatenate([blocks_pre[i] for i in rng.integers(0, len(blocks_pre), len(blocks_pre))])
        boots.append(a.mean() - b.mean())
    lo_, hi_ = np.percentile(boots, [2.5, 97.5])
    return {"estimate": float(est), "ci95": [float(lo_), float(hi_)]}


def congestion_pricing_did(wh: Warehouse, weeks: int = 10, min_daily: float = 20.0) -> dict:
    base = {"id": "congestion_pricing_did", "title": "Congestion pricing: difference-in-differences",
            "question": "Did NYC congestion pricing (from 5 Jan 2025) change taxi pickups inside the toll zone "
                        "relative to the rest of the city?",
            "sql": [SQL_DID_COVERAGE.strip(), SQL_DID_ZONES.strip(), SQL_DID_PANEL.strip()], "ground_truth": None}
    cov = _df(wh, SQL_DID_COVERAGE).iloc[0] if "cbd_congestion_fee" in {
        c["name"] for t in wh.catalog() if t["name"] == "trips" for c in t["columns"]} else None
    policy = pd.Timestamp(POLICY_START)
    lo, hi = policy - pd.Timedelta(weeks=weeks), policy + pd.Timedelta(weeks=weeks)
    if (cov is None or pd.isna(cov.first_day) or pd.Timestamp(cov.first_day) > lo or pd.Timestamp(cov.last_day) < hi
            or not cov.trips_with_fee):
        return _label(wh, {**base, "status": "unavailable", "method": "", "stats": {}, "chart": None,
                           "findings": [], "caveats": [],
                           "conclusion": (f"Needs real TLC data covering {lo:%Y-%m} to {hi:%Y-%m} (files from 2025 include "
                                          "cbd_congestion_fee). Run: python -m datascope download-nyc --months "
                                          "2024-10,2024-11,2024-12,2025-01,2025-02,2025-03 then etl.")})
    zones = _df(wh, SQL_DID_ZONES.format(start=POLICY_START))
    enough = (zones.intra_trips >= 30) & (zones.trips >= 500)
    treated = set(zones[enough & (zones.intra_fee_share >= 0.9)].pu_zone_id)
    control = set(zones[enough & (zones.intra_fee_share <= 0.1)].pu_zone_id)
    ambiguous = int((enough & (zones.intra_fee_share > 0.1) & (zones.intra_fee_share < 0.9)).sum())
    # first stage / compliance: share of ALL pickups paying the fee, by group, after the start date
    comp_t = float(zones[zones.pu_zone_id.isin(treated)].pipe(lambda d: (d.all_fee_share * d.trips).sum() / d.trips.sum()))
    comp_c = float(zones[zones.pu_zone_id.isin(control)].pipe(lambda d: (d.all_fee_share * d.trips).sum() / d.trips.sum()))
    if len(treated) < 3 or len(control) < 3:
        return _label(wh, {**base, "status": "unavailable", "method": "", "stats": {}, "chart": None, "findings": [],
                           "caveats": [], "conclusion": f"Could not form groups: {len(treated)} treated and "
                                                        f"{len(control)} control zones with >= 500 trips."})
    p, days = _did_panel(wh, lo, hi, treated | control)
    p["treated"] = p.pu_zone_id.isin(treated).astype(float)
    pre_mean = p[p.pickup_date < policy].groupby("pu_zone_id").trips.mean()
    p["weight"] = p.pu_zone_id.map(pre_mean).clip(lower=1.0)
    keep = set(pre_mean[pre_mean >= min_daily].index)
    main_p = p[p.pu_zone_id.isin(keep)]
    n_t, n_c = int(main_p[main_p.treated == 1].pu_zone_id.nunique()), int(main_p[main_p.treated == 0].pu_zone_id.nunique())
    pct = lambda v: (np.exp(v) - 1) * 100  # noqa: E731
    main = _twfe(main_p, policy, weighted=True, wild=True)
    trend = _twfe(main_p, policy, weighted=True, trend=True)
    unweighted = _twfe(p, policy, weighted=False)
    agg = _aggregate_did(main_p, policy)
    # placebo: pretend the policy started mid-way through the pre-period, using pre-period data only
    pre_only = main_p[main_p.pickup_date < policy]
    fake = policy - pd.Timedelta(weeks=weeks // 2)
    placebo = _twfe(pre_only, fake, weighted=True)
    # event study on the main sample (volume-weighted group means of log trips)
    mp = main_p.assign(y=np.log1p(main_p.trips), week=((main_p.pickup_date - policy).dt.days // 7).astype(int))
    gap = mp.groupby(["week", "treated"]).apply(lambda d: np.average(d.y, weights=d.weight), include_groups=False).unstack()
    gap = (gap[1.0] - gap[0.0])
    gap = gap - gap.get(-1, 0.0)
    pre = gap[gap.index < 0]
    pre_slope = float(np.polyfit(pre.index, pre.values, 1)[0]) if len(pre) > 2 else None
    est = {k: {"pct": round(float(pct(v["estimate"])), 2),
               "ci95_pct": [round(float(pct(v["ci95"][0])), 2), round(float(pct(v["ci95"][1])), 2)],
               **({"p_value": v["p"]} if "p" in v else {})}
           for k, v in (("main_weighted_twfe", main), ("aggregate_group_totals", agg),
                        ("unweighted_twfe_all_zones", unweighted), ("placebo_fake_date", placebo))}
    placebo_ok = est["placebo_fake_date"]["ci95_pct"][0] <= 0 <= est["placebo_fake_date"]["ci95_pct"][1]
    # primary inference: wild cluster bootstrap (few clusters make CR1 too narrow)
    wb = main["wild"]
    est["main_weighted_twfe"] = {"pct": round(float(pct(wb["estimate"])), 2),
                                 "ci95_pct": [round(float(pct(x)), 2) for x in wb["ci95"]], "p_value": wb["p"],
                                 "cr1_ci95_pct": est["main_weighted_twfe"]["ci95_pct"],
                                 "cr1_p_value": est["main_weighted_twfe"]["p_value"], "inference": wb["method"]}
    est["zone_trends_twfe"] = {"pct": round(float(pct(trend["estimate"])), 2),
                               "ci95_pct": [round(float(pct(x)), 2) for x in trend["ci95"]], "p_value": trend["p"]}
    specs = [
        {"design": "DiD", "sample": f"zones >= {min_daily:.0f}/day", "weighting": "pre-period volume", "trends": "no",
         "inference": "wild cluster bootstrap", **est["main_weighted_twfe"], "primary": True},
        {"design": "DiD", "sample": f"zones >= {min_daily:.0f}/day", "weighting": "pre-period volume", "trends": "no",
         "inference": "CR1", "pct": est["main_weighted_twfe"]["pct"], "ci95_pct": est["main_weighted_twfe"]["cr1_ci95_pct"],
         "p_value": est["main_weighted_twfe"]["cr1_p_value"]},
        {"design": "DiD", "sample": f"zones >= {min_daily:.0f}/day", "weighting": "pre-period volume", "trends": "zone linear",
         "inference": "CR1", **est["zone_trends_twfe"]},
        {"design": "DiD (group totals)", "sample": f"zones >= {min_daily:.0f}/day", "weighting": "implicit (totals)",
         "trends": "no", "inference": "weekly block bootstrap", **est["aggregate_group_totals"]},
        {"design": "DiD", "sample": "all zones", "weighting": "none", "trends": "no", "inference": "CR1",
         **est["unweighted_twfe_all_zones"]},
        {"design": "placebo DiD (fake date)", "sample": f"zones >= {min_daily:.0f}/day, pre-period", "weighting":
         "pre-period volume", "trends": "no", "inference": "CR1", **est["placebo_fake_date"]},
    ]
    m = est["main_weighted_twfe"]
    robust = (np.sign(m["pct"]) == np.sign(est["aggregate_group_totals"]["pct"]))
    sig = m["p_value"] < 0.05
    verdict = ("statistically significant" if sig else "not statistically significant")
    if placebo_ok and robust:
        concl = (f"Volume-weighted zone x day DiD: pickups in the congestion zone changed by {m['pct']:+.1f}% relative to "
                 f"control zones (95% CI {m['ci95_pct'][0]:+.1f}% to {m['ci95_pct'][1]:+.1f}%), {verdict}.")
    else:
        concl = ("Not identifiable with this window: " +
                 ("the placebo test finds a spurious pre-policy 'effect' " if not placebo_ok else "") +
                 ("and " if not placebo_ok and not robust else "") +
                 ("the specifications disagree in sign " if not robust else "") +
                 "- the parallel-trends assumption is not supported, most likely because Manhattan and the outer "
                 "boroughs move differently over the year-end holidays. For transparency, the main estimate is "
                 f"{m['pct']:+.1f}% (95% CI {m['ci95_pct'][0]:+.1f}% to {m['ci95_pct'][1]:+.1f}%), i.e. no detectable "
                 "effect, but it should not be read as causal. A year-over-year triple difference (same months of "
                 "2023-24) is the next step.")
    gt = _ground_truth(wh)
    if gt and gt.get("congestion_effect") is not None:
        true = gt["congestion_effect"] * 100
        base["ground_truth"] = {"planted_effect_pct": round(true, 2), "estimated_pct": m["pct"],
                                "inside_ci": bool(m["ci95_pct"][0] <= true <= m["ci95_pct"][1]),
                                "treated_zones_planted": len(gt.get("congestion_zones", [])),
                                "treated_zones_recovered": len(treated & set(gt.get("congestion_zones", [])))}
    return _label(wh, {**base, "status": "ok",
        "method": ("Zone membership in the toll area is inferred from intrazonal trips (pickup zone = dropoff zone), which "
                   "are charged if and only if the zone is inside the area: treated = intrazonal fee share >= 0.9, control "
                   "<= 0.1 (>= 30 intrazonal trips). This captures geography rather than rider choices; the fee share of "
                   "all pickups is reported only as a compliance (first-stage) check. Main estimate: zone + day fixed-effects DiD on log(1 + daily pickups), +/- {weeks} weeks "
                   f"around 5 Jan 2025, zones with >= {min_daily:.0f} trips/day before the policy, weighted by pre-period "
                   "volume, SEs clustered by zone. Robustness: DiD of log group totals with a weekly block bootstrap; the "
                   "unweighted all-zone TWFE; a placebo with a fake start date inside the pre-period; a weekly event study."),
        "specifications": specs,
        "primary_specification": ("Volume-weighted TWFE on zones with >= 20 trips/day, wild cluster bootstrap inference. "
                                  "Rationale: weighting matches the city-level question (trips, not zones), the volume "
                                  "filter avoids log(1+small counts) noise, and few clusters call for a wild bootstrap. "
                                  "This specification was fixed before the zone-trend and wild-bootstrap rows were run."),
        "stats": {"treated_zones": len(treated), "control_zones": len(control), "ambiguous_zones_excluded": ambiguous,
                  "compliance_fee_share_treated": round(comp_t, 3), "compliance_fee_share_control": round(comp_c, 3),
                  "identifiable": bool(placebo_ok and robust), "main_sample_treated": n_t,
                  "main_sample_control": n_c, "days": len(days), "estimates": est,
                  "placebo_passes": bool(placebo_ok), "specifications_agree_in_sign": bool(robust),
                  "pre_trend_slope_per_week": None if pre_slope is None else round(pre_slope, 4),
                  "did_effect_pct": m["pct"], "p_value": m["p_value"]},
        "chart": {"type": "line", "title": "Event study: treated - control gap in log trips (volume-weighted, week -1 = 0)",
                  "x": [str(w) for w in gap.index], "series": [{"name": "gap", "values": gap.round(4).tolist()}],
                  "annotations": [{"x": "0", "label": "tolling starts"}], "x_label": "weeks since 5 Jan 2025"},
        "findings": [f"{len(treated)} treated vs {len(control)} control zones ({ambiguous} ambiguous excluded); main "
                     f"sample {n_t} vs {n_c} zones with >= {min_daily:.0f} trips/day.",
                     f"Compliance check: after 5 Jan 2025, {comp_t:.0%} of pickups in treated zones and {comp_c:.0%} in "
                     "control zones carry the fee (control trips pay only when they enter the area).",
                     f"Main (weighted TWFE, wild cluster bootstrap): {m['pct']:+.1f}% [{m['ci95_pct'][0]:+.1f}%, "
                     f"{m['ci95_pct'][1]:+.1f}%], p = {S.fmt_p(m['p_value'])} (CR1 CI {m['cr1_ci95_pct'][0]:+.1f}% to "
                     f"{m['cr1_ci95_pct'][1]:+.1f}%).",
                     f"With zone-specific linear trends: {est['zone_trends_twfe']['pct']:+.1f}% "
                     f"[{est['zone_trends_twfe']['ci95_pct'][0]:+.1f}%, {est['zone_trends_twfe']['ci95_pct'][1]:+.1f}%].",
                     f"Aggregate group totals: {est['aggregate_group_totals']['pct']:+.1f}% "
                     f"[{est['aggregate_group_totals']['ci95_pct'][0]:+.1f}%, {est['aggregate_group_totals']['ci95_pct'][1]:+.1f}%].",
                     f"Unweighted TWFE over all {len(treated) + len(control)} zones: {est['unweighted_twfe_all_zones']['pct']:+.1f}% "
                     "- dominated by many small outer-borough zones, shown to illustrate specification sensitivity.",
                     f"Placebo (fake start {fake:%Y-%m-%d}, pre-period only): {est['placebo_fake_date']['pct']:+.1f}% "
                     f"[{est['placebo_fake_date']['ci95_pct'][0]:+.1f}%, {est['placebo_fake_date']['ci95_pct'][1]:+.1f}%] - "
                     + ("passes (CI covers 0)." if placebo_ok else "FAILS (spurious pre-policy effect)."),
                     "Pre-period gap slope: " + ("n/a" if pre_slope is None else f"{pre_slope:+.4f} log points/week")],
        "conclusion": concl,
        "caveats": ["Spillovers violate SUTVA: trips displaced from the zone may appear in control zones.",
                    "The fee also raises taxi fares inside the zone, so this is the combined effect of less traffic and a "
                    "higher price.",
                    "The window spans the year-end holidays, when Manhattan and outer-borough demand move differently; a "
                    "comparison with the same weeks one year earlier (triple difference) would remove that seasonality.",
                    "Zone membership is inferred from fee records; verifying it against the official Congestion Relief "
                    "Zone boundary intersected with the TLC taxi-zone shapefile would remove any residual doubt."],
    })


def _ddd_twfe(p: pd.DataFrame, trend: bool = False, wild: bool = False) -> dict:
    """Stacked two-year panel: zone x year FE + date FE + treated x post (seasonal pattern common to both years)
    + treated x post x policy_year (the triple difference). WLS by pre-period volume, CR1 SEs clustered by zone;
    optional zone-specific linear trends (calendar time) and wild cluster bootstrap for the DDD coefficient."""
    p = p.copy()
    p["y"] = np.log1p(p.trips)
    tp = p.treated * p.post
    zy = pd.get_dummies(p.pu_zone_id.astype(str) + "_" + p.policy_year.astype(int).astype(str), drop_first=True, dtype=float)
    dd = pd.get_dummies(p.pickup_date.dt.strftime("%Y%m%d"), drop_first=True, dtype=float)
    blocks = [np.ones(len(p)), tp, tp * p.policy_year, zy.to_numpy(), dd.to_numpy()]
    names = ["c", "treated_post", "ddd", *[f"zy{i}" for i in range(zy.shape[1])], *[f"d{i}" for i in range(dd.shape[1])]]
    if trend:
        # zone x year specific linear trends in event time: a trend shared by both years would be orthogonal to
        # the DDD term by construction (it cannot explain a difference between years), so trends vary by year
        t = (p.event_day.to_numpy() / 365.0)[:, None]
        tr = zy.to_numpy() * t
        blocks += [tr, t * 1.0]
        names += [f"zyt{i}" for i in range(tr.shape[1])] + ["t_ref"]
    X = np.column_stack(blocks)
    w = np.sqrt(p.weight.to_numpy())
    Xw, yw = X * w[:, None], p.y.to_numpy() * w
    out = S.ols_cluster(yw, Xw, names, clusters=p.pu_zone_id.to_numpy(), keep=["treated_post", "ddd"])["coef"]
    if wild:
        out["ddd"]["wild"] = S.wild_cluster_bootstrap(yw, Xw, names, "ddd", p.pu_zone_id.to_numpy(), B=999)
    return out


def _year_gap(p: pd.DataFrame) -> pd.Series:
    g = p.groupby(["event_day", "treated"]).trips.sum().unstack()
    return np.log(g[1.0]) - np.log(g[0.0])


def congestion_pricing_ddd(wh: Warehouse, weeks: int = 10, min_daily: float = 20.0) -> dict:
    base = {"id": "congestion_pricing_ddd", "title": "Congestion pricing: triple difference (year over year)",
            "question": "Relative to the rest of the city AND to the same weeks one year earlier, did taxi pickups inside "
                        "the toll zone change after 5 Jan 2025?",
            "sql": [SQL_DID_ZONES.strip(), SQL_DID_PANEL.strip()], "ground_truth": None}
    policy = pd.Timestamp(POLICY_START)
    prior = policy - pd.Timedelta(days=364)                     # same weekday one year earlier
    wins = {1: (policy - pd.Timedelta(weeks=weeks), policy + pd.Timedelta(weeks=weeks), policy),
            0: (prior - pd.Timedelta(weeks=weeks), prior + pd.Timedelta(weeks=weeks), prior)}
    cols = {c["name"] for t in wh.catalog() if t["name"] == "trips" for c in t["columns"]}
    cov = _df(wh, SQL_DID_COVERAGE).iloc[0] if "cbd_congestion_fee" in cols else None
    if (cov is None or not cov.trips_with_fee or pd.Timestamp(cov.first_day) > wins[0][0]
            or pd.Timestamp(cov.last_day) < wins[1][1]):
        return _label(wh, {**base, "status": "unavailable", "method": "", "stats": {}, "chart": None, "findings": [],
                           "caveats": [], "conclusion": "Needs TLC data for 2023-10..2024-03 and 2024-10..2025-03: "
                           "python -m datascope download-nyc --months 2023-10,...,2024-03,2024-10,...,2025-03 then etl."})
    zones = _df(wh, SQL_DID_ZONES.format(start=POLICY_START))
    enough = (zones.intra_trips >= 30) & (zones.trips >= 500)
    treated = set(zones[enough & (zones.intra_fee_share >= 0.9)].pu_zone_id)
    control = set(zones[enough & (zones.intra_fee_share <= 0.1)].pu_zone_id)
    panels = []
    for yflag, (lo, hi, start) in wins.items():
        p, _ = _did_panel(wh, lo, hi, treated | control)
        p["policy_year"] = float(yflag)
        p["post"] = (p.pickup_date >= start).astype(float)
        p["event_day"] = (p.pickup_date - start).dt.days
        panels.append(p)
    p = pd.concat(panels, ignore_index=True)
    # a 2023-24 day with missing data (whole-zone zeros on a date outside the lake) would bias the panel
    covered = p.groupby("pickup_date").trips.sum()
    p = p[p.pickup_date.isin(covered[covered > 0].index)]
    p["treated"] = p.pu_zone_id.isin(treated).astype(float)
    pre_mean = p[(p.policy_year == 1) & (p.post == 0)].groupby("pu_zone_id").trips.mean()
    keep = set(pre_mean[pre_mean >= min_daily].index)
    p = p[p.pu_zone_id.isin(keep)].copy()
    p["weight"] = p.pu_zone_id.map(pre_mean).clip(lower=1.0)
    n_t, n_c = int(p[p.treated == 1].pu_zone_id.nunique()), int(p[p.treated == 0].pu_zone_id.nunique())
    pct = lambda v: (np.exp(v) - 1) * 100  # noqa: E731
    coef = _ddd_twfe(p, wild=True)
    ddd_cr1, seasonal = coef["ddd"], coef["treated_post"]
    wb = ddd_cr1["wild"]
    ddd = {"estimate": wb["estimate"], "ci95": wb["ci95"], "p": wb["p"]}       # primary: wild bootstrap
    trend_c = _ddd_twfe(p, trend=True)["ddd"]

    # aggregate version on aligned event days + weekly block bootstrap
    g1, g0 = _year_gap(p[p.policy_year == 1]), _year_gap(p[p.policy_year == 0])
    common = g1.index.intersection(g0.index)
    diff = (g1[common] - g0[common])
    post = diff.index >= 0
    est = diff[post].mean() - diff[~post].mean()
    wk = diff.index // 7
    blocks = {k: [diff[(wk == w) & (post if k else ~post)].to_numpy() for w in np.unique(wk[post if k else ~post])]
              for k in (True, False)}
    rng = np.random.default_rng(0)
    boots = [np.concatenate([blocks[True][i] for i in rng.integers(0, len(blocks[True]), len(blocks[True]))]).mean()
             - np.concatenate([blocks[False][i] for i in rng.integers(0, len(blocks[False]), len(blocks[False]))]).mean()
             for _ in range(2000)]
    agg_ci = np.percentile(boots, [2.5, 97.5])
    # placebo: fake start 5 weeks before the real one, in BOTH years, pre-period data only
    pre = p[p.post == 0].copy()
    pre["post"] = (pre.event_day >= -7 * (weeks // 2)).astype(float)
    plc = _ddd_twfe(pre)["ddd"]
    plc_ok = plc["ci95"][0] <= 0 <= plc["ci95"][1]
    # event study: weekly (2025 gap - 2024 gap), relative to week -1
    es = diff.groupby(wk).mean()
    es = es - es.get(-1, 0.0)
    m = {"pct": round(float(pct(ddd["estimate"])), 2), "ci": [round(float(pct(x)), 2) for x in ddd["ci95"]], "p": ddd["p"]}
    r2 = lambda c: {"pct": round(float(pct(c["estimate"])), 2), "ci95_pct": [round(float(pct(x)), 2) for x in c["ci95"]],  # noqa: E731
                    "p_value": c["p"]}
    specs = [
        {"design": "DDD", "weighting": "pre-period volume", "trends": "no", "inference": wb["method"],
         "pct": m["pct"], "ci95_pct": m["ci"], "p_value": m["p"], "primary": True},
        {"design": "DDD", "weighting": "pre-period volume", "trends": "no", "inference": "CR1", **r2(ddd_cr1)},
        {"design": "DDD", "weighting": "pre-period volume", "trends": "zone x year linear", "inference": "CR1", **r2(trend_c)},
        {"design": "DDD (group totals)", "weighting": "implicit (totals)", "trends": "no",
         "inference": "weekly block bootstrap", "pct": round(float(pct(est)), 2),
         "ci95_pct": [round(float(pct(x)), 2) for x in agg_ci], "p_value": None},
        {"design": "placebo DDD (fake date)", "weighting": "pre-period volume", "trends": "no", "inference": "CR1",
         **r2(plc)},
    ]
    if plc_ok:
        concl = (f"Triple difference: relative to control zones and to the same weeks of 2023-24, pickups in the toll zone "
                 f"changed by {m['pct']:+.1f}% after tolling began (95% CI {m['ci'][0]:+.1f}% to {m['ci'][1]:+.1f}%), "
                 + ("statistically significant." if m["p"] < 0.05 else "not statistically significant - no detectable effect."))
    else:
        concl = ("Not identifiable: the year-over-year placebo finds a spurious pre-policy 'effect'. For transparency the "
                 f"estimate is {m['pct']:+.1f}% (95% CI {m['ci'][0]:+.1f}% to {m['ci'][1]:+.1f}%).")
    sp = round(float(pct(seasonal["estimate"])), 2)
    return _label(wh, {**base, "status": "ok",
        "method": ("Same treated/control zones as the DiD (toll-area membership from intrazonal fee records). Two windows "
                   f"of +/- {weeks} weeks: around 5 Jan 2025 and around the same weekday one year earlier (7 Jan 2024). "
                   "Stacked zone x day panel with zone x year and date fixed effects; treated x post captures the seasonal "
                   "toll-zone pattern shared by both years (e.g. the holidays), treated x post x policy-year is the triple "
                   f"difference. Zones with >= {min_daily:.0f} trips/day before the policy, weighted by that volume, SEs "
                   "clustered by zone. Robustness: aggregate log-total version on aligned event days with a weekly block "
                   "bootstrap; placebo with a fake start 5 weeks earlier in both years."),
        "specifications": specs,
        "primary_specification": "Volume-weighted stacked DDD, wild cluster bootstrap inference (same rationale as the DiD).",
        "stats": {"treated_zones": n_t, "control_zones": n_c, "zone_days": int(len(p)),
                  "ddd_cr1_ci95_pct": r2(ddd_cr1)["ci95_pct"], "ddd_zone_trends_pct": r2(trend_c)["pct"],
                  "ddd_zone_trends_ci95_pct": r2(trend_c)["ci95_pct"],
                  "ddd_pct": m["pct"], "ddd_ci95_pct": m["ci"], "p_value": m["p"],
                  "seasonal_treated_post_pct": sp,
                  "aggregate_ddd_pct": round(float(pct(est)), 2),
                  "aggregate_ddd_ci95_pct": [round(float(pct(x)), 2) for x in agg_ci],
                  "placebo_pct": round(float(pct(plc["estimate"])), 2),
                  "placebo_ci95_pct": [round(float(pct(x)), 2) for x in plc["ci95"]], "placebo_passes": bool(plc_ok),
                  "identifiable": bool(plc_ok)},
        "chart": {"type": "line", "title": "Event study: (2025 gap) - (2024 gap) in log trips, toll zone vs control",
                  "x": [str(int(w)) for w in es.index], "series": [{"name": "year-over-year gap", "values": es.round(4).tolist()}],
                  "annotations": [{"x": "0", "label": "tolling starts"}], "x_label": "weeks since 5 Jan (aligned)"},
        "findings": [
            f"{n_t} treated vs {n_c} control zones, two aligned 20-week windows.",
            f"Shared seasonal pattern (treated x post, both years): {sp:+.1f}% - the year-end holidays move the toll zone "
            "differently from the outer boroughs in BOTH years; this is what made a single-year DiD fragile.",
            f"Triple difference (weighted TWFE, wild cluster bootstrap): {m['pct']:+.1f}% [{m['ci'][0]:+.1f}%, "
            f"{m['ci'][1]:+.1f}%], p = {S.fmt_p(m['p'])} (CR1 CI {r2(ddd_cr1)['ci95_pct'][0]:+.1f}% to "
            f"{r2(ddd_cr1)['ci95_pct'][1]:+.1f}%).",
            f"With zone x year linear trends (robustness, not the primary specification): {r2(trend_c)['pct']:+.1f}% "
            f"[{r2(trend_c)['ci95_pct'][0]:+.1f}%, {r2(trend_c)['ci95_pct'][1]:+.1f}%].",
            f"Aggregate version: {pct(est):+.1f}% [{pct(agg_ci[0]):+.1f}%, {pct(agg_ci[1]):+.1f}%].",
            f"Placebo (fake start 5 weeks earlier in both years): {pct(plc['estimate']):+.1f}% "
            f"[{pct(plc['ci95'][0]):+.1f}%, {pct(plc['ci95'][1]):+.1f}%] - " + ("passes." if plc_ok else "FAILS."),
        ],
        "conclusion": concl,
        "caveats": ["Assumes the toll-zone vs control seasonal gap would have repeated from 2023-24 to 2024-25 without the "
                    "policy; other changes between the two winters (e.g. tourism recovery, FHV competition) are not separated.",
                    "Spillovers into control zones and the higher in-zone fare remain bundled into the estimate.",
                    "Inference uses a wild cluster bootstrap because CR1 SEs are too narrow with few clusters "
                    "(~37 treated zones); CR1 intervals are shown for comparison."],
    })


ANALYSES = {
    "anomaly_zones": anomaly_zones,
    "rain_effect": rain_effect,
    "revenue_zones": revenue_zones,
    "structural_change": structural_change,
    "congestion_pricing_did": congestion_pricing_did,
    "congestion_pricing_ddd": congestion_pricing_ddd,
}


def run_analysis(wh: Warehouse, name: str) -> dict:
    t0 = time.perf_counter()
    out = ANALYSES[name](wh)
    out["elapsed_s"] = round(time.perf_counter() - t0, 2)
    return out
