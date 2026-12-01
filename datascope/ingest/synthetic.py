"""Synthetic taxi-trip generator.

Produces files with the *same raw schema* as NYC TLC yellow-taxi Parquet
files, so the ETL pipeline treats synthetic and real data identically.
Useful for offline development, tests, and controlled experiments, because
the generator plants known effects that the analytics engine should recover:

* a rain effect on demand (+12% trips in rainy hours),
* zone/hour demand spikes ("events"),
* a structural demand drop part-way through the date range,
* dirty records (duplicates, negative fares, null passenger counts, ...).

The planted ground truth is written next to the data (ground_truth.json) so
the analyses can be validated against it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

BOROUGHS = [
    # name, zone count, demand share
    ("EWR", 1, 0.002),
    ("Manhattan", 69, 0.80),
    ("Queens", 69, 0.10),
    ("Brooklyn", 61, 0.07),
    ("Bronx", 43, 0.02),
    ("Staten Island", 20, 0.008),
]
AIRPORT_ZONES = {132: "JFK Airport", 138: "LaGuardia Airport", 1: "Newark Airport"}

# relative demand by hour of day (weekday / weekend)
HOUR_CURVE_WD = np.array([.35, .22, .14, .10, .10, .18, .40, .70, .90, .88, .82, .85,
                          .90, .92, .95, 1.0, 1.02, 1.08, 1.12, 1.05, .95, .88, .78, .58])
HOUR_CURVE_WE = np.array([.75, .65, .52, .38, .24, .16, .18, .26, .38, .52, .64, .74,
                          .82, .86, .88, .90, .92, .95, .98, .96, .92, .90, .88, .82])
RAIN_UPLIFT = 1.12
STRUCTURAL_DROP = 0.88
CONGESTION_START = np.datetime64("2025-01-05")
CONGESTION_EFFECT = -0.08          # pickups inside the toll zone fall 8% relative to elsewhere
CRZ_ZONES = list(range(2, 32))     # synthetic "south of 60th St" Manhattan zones


@dataclass
class GroundTruth:
    rain_uplift: float = RAIN_UPLIFT
    structural_change_date: str = ""
    structural_factor: float = STRUCTURAL_DROP
    events: list[dict] = field(default_factory=list)
    congestion_effect: float | None = None      # planted DiD effect (only when the range spans 2025-01-05)
    congestion_zones: list[int] = field(default_factory=list)


def zone_table() -> pd.DataFrame:
    rows, zid = [], 1
    for borough, n, _ in BOROUGHS:
        for i in range(n):
            name = AIRPORT_ZONES.get(zid, f"{borough} Sector {i + 1:02d}")
            service = "Airports" if zid in AIRPORT_ZONES else ("Yellow Zone" if borough == "Manhattan" else "Boro Zone")
            if borough == "EWR":
                service = "EWR"
            rows.append((zid, borough, name, service))
            zid += 1
    # TLC has 263 real zones + 264/265 unknown
    rows.append((zid, "Unknown", "N/A", "N/A"))
    rows.append((zid + 1, "Unknown", "Outside of NYC", "N/A"))
    return pd.DataFrame(rows, columns=["LocationID", "Borough", "Zone", "service_zone"])


def zone_weights(zones: pd.DataFrame, rng: np.random.Generator) -> np.ndarray:
    w = np.zeros(len(zones))
    for borough, _, share in BOROUGHS:
        idx = np.where(zones["Borough"].to_numpy() == borough)[0]
        # skewed within borough: a few hot zones
        raw = rng.pareto(1.6, len(idx)) + 0.2
        w[idx] = share * raw / raw.sum()
    for z in (132, 138):
        w[z - 1] *= 6
    w[-2:] = 0.0005
    return w / w.sum()


def weather_table(start: date, end: date, rng: np.random.Generator) -> pd.DataFrame:
    hours = pd.date_range(datetime.combine(start, datetime.min.time()),
                          datetime.combine(end, datetime.min.time()), freq="h", inclusive="left")
    n = len(hours)
    rain = np.zeros(n, dtype=bool)
    state = False
    for i in range(n):  # 2-state Markov chain: rain comes in spells
        p = 0.82 if state else 0.025
        state = rng.random() < p
        rain[i] = state
    precip = np.where(rain, rng.exponential(1.8, n) + 0.2, 0.0)
    doy = hours.dayofyear.to_numpy()
    temp = 12 - 11 * np.cos(2 * np.pi * (doy - 20) / 365) + 4 * np.sin(2 * np.pi * (hours.hour.to_numpy() - 9) / 24)
    temp = temp + rng.normal(0, 2, n)
    return pd.DataFrame({"ts": hours, "temperature_c": temp.round(1), "precipitation_mm": precip.round(2)})


def _month_range(year: int, month: int) -> tuple[datetime, datetime]:
    start = datetime(year, month, 1)
    end = datetime(year + (month == 12), month % 12 + 1, 1)
    return start, end


def generate_month(year: int, month: int, n_trips: int, zones: pd.DataFrame, weights: np.ndarray,
                   weather: pd.DataFrame, gt: GroundTruth, rng: np.random.Generator) -> pd.DataFrame:
    start, end = _month_range(year, month)
    hours = pd.date_range(start, end, freq="h", inclusive="left")
    is_we = hours.day_of_week.to_numpy() >= 5
    hod = hours.hour.to_numpy()
    intensity = np.where(is_we, HOUR_CURVE_WE[hod], HOUR_CURVE_WD[hod]) * np.where(is_we, 0.92, 1.0)
    rain_map = weather.set_index("ts")["precipitation_mm"].reindex(hours).fillna(0).to_numpy() > 0
    intensity = intensity * np.where(rain_map, RAIN_UPLIFT, 1.0)
    change = pd.Timestamp(gt.structural_change_date)
    intensity = intensity * np.where(hours >= change, STRUCTURAL_DROP, 1.0)
    # n_trips is the volume of an average 30.4-day month; scale by real month length
    n_month = n_trips * len(hours) / (24 * 30.4)
    # normalise against an unaffected reference curve so rain / structural effects change the volume
    ref = np.where(is_we, HOUR_CURVE_WE[hod], HOUR_CURVE_WD[hod]) * np.where(is_we, 0.92, 1.0)
    counts = rng.poisson(intensity / ref.mean() * n_month / len(hours))

    hour_idx = np.repeat(np.arange(len(hours)), counts)
    n = len(hour_idx)
    pickup = hours.to_numpy()[hour_idx] + (rng.random(n) * 3600e9).astype("timedelta64[ns]")
    pu = rng.choice(len(zones), size=n, p=weights) + 1
    do = rng.choice(len(zones), size=n, p=weights) + 1

    # planted demand spikes (concert / game nights)
    extra = []
    for ev in gt.events:
        ts = pd.Timestamp(ev["ts"])
        if start <= ts < end:
            k = ev["extra_trips"]
            extra.append(pd.DataFrame({
                "pickup": ts.to_datetime64() + (rng.random(k) * 3600e9).astype("timedelta64[ns]"),
                "pu": np.full(k, ev["zone_id"]),
                "do": rng.choice(len(zones), size=k, p=weights) + 1,
            }))
    if extra:
        ex = pd.concat(extra)
        pickup = np.concatenate([pickup, ex["pickup"].to_numpy()])
        pu = np.concatenate([pu, ex["pu"].to_numpy()])
        do = np.concatenate([do, ex["do"].to_numpy()])
        n = len(pickup)

    # congestion pricing (planted DiD effect): thin pickups inside the zone after the start date
    in_crz = np.isin(pu, CRZ_ZONES)
    post = pickup >= CONGESTION_START
    if post.any():
        keep = ~(in_crz & post & (rng.random(n) < -CONGESTION_EFFECT))
        pickup, pu, do = pickup[keep], pu[keep], do[keep]
        in_crz, post = in_crz[keep], post[keep]
        n = len(pickup)
    cbd_fee = np.where(post & (in_crz | np.isin(do, CRZ_ZONES)), 0.75, 0.0)

    airport = np.isin(pu, list(AIRPORT_ZONES)) | np.isin(do, list(AIRPORT_ZONES))
    dist = np.where(airport, rng.lognormal(2.5, 0.35, n), rng.lognormal(0.55, 0.75, n))
    dist = np.clip(dist, 0.1, 60).round(2)
    ph = pd.DatetimeIndex(pickup).hour.to_numpy()
    rush = np.isin(ph, [7, 8, 9, 16, 17, 18, 19])
    rain_trip = pd.Series(rain_map, index=hours).reindex(pd.DatetimeIndex(pickup).floor("h")).to_numpy()
    speed = rng.normal(13, 3, n) - 3.5 * rush - 1.5 * rain_trip + 7 * airport
    speed = np.clip(speed, 3, 45)
    duration_min = dist / speed * 60 + rng.exponential(2, n)
    dropoff = pickup + (duration_min * 60e9).astype("timedelta64[ns]")

    fare = (3.0 + 2.5 * dist + 0.7 * duration_min).round(2)
    payment = rng.choice([1, 2, 3, 4], size=n, p=[0.78, 0.19, 0.02, 0.01])
    tip = np.where(payment == 1, fare * rng.normal(0.2, 0.06, n).clip(0, 0.5), 0.0).round(2)
    extra_chg = np.where(np.isin(ph, [16, 17, 18, 19]), 2.5, np.where(ph >= 20, 1.0, 0.0))
    congestion = np.where(np.isin(pu, np.arange(2, 71)), 2.5, 0.0)
    airport_fee = np.where(np.isin(pu, [132, 138]), 1.75, 0.0)
    tolls = np.where(airport & (rng.random(n) < 0.4), 6.94, 0.0)
    total = (fare + extra_chg + 0.5 + tip + tolls + 1.0 + congestion + airport_fee + cbd_fee).round(2)

    df = pd.DataFrame({
        "VendorID": rng.choice([1, 2], size=n, p=[0.3, 0.7]).astype("int32"),
        "tpep_pickup_datetime": pickup,
        "tpep_dropoff_datetime": dropoff,
        "passenger_count": rng.choice([1, 2, 3, 4, 5, 6], size=n, p=[.72, .15, .05, .03, .03, .02]).astype("float64"),
        "trip_distance": dist,
        "RatecodeID": np.where(np.isin(pu, [132]) | np.isin(do, [132]), 2.0, 1.0),
        "store_and_fwd_flag": np.where(rng.random(n) < 0.005, "Y", "N"),
        "PULocationID": pu.astype("int32"),
        "DOLocationID": do.astype("int32"),
        "payment_type": payment.astype("int64"),
        "fare_amount": fare,
        "extra": extra_chg,
        "mta_tax": 0.5,
        "tip_amount": tip,
        "tolls_amount": tolls,
        "improvement_surcharge": 1.0,
        "total_amount": total,
        "congestion_surcharge": congestion,
        "Airport_fee": airport_fee,
        "cbd_congestion_fee": cbd_fee,
    })
    return _inject_dirt(df, start, rng)


def _inject_dirt(df: pd.DataFrame, month_start: datetime, rng: np.random.Generator) -> pd.DataFrame:
    n = len(df)

    def pick(rate: float) -> np.ndarray:
        return rng.choice(n, size=int(n * rate), replace=False)

    df.loc[pick(0.003), "fare_amount"] *= -1
    df.loc[pick(0.01), "passenger_count"] = np.nan
    idx = pick(0.002)
    df.loc[idx, "tpep_dropoff_datetime"] = df.loc[idx, "tpep_pickup_datetime"] - pd.Timedelta(minutes=5)
    df.loc[pick(0.003), "trip_distance"] = 0.0
    idx = pick(0.0005)
    df.loc[idx, "tpep_pickup_datetime"] = pd.Timestamp(month_start) - pd.Timedelta(days=400)
    dup = df.iloc[pick(0.005)]
    df = pd.concat([df, dup], ignore_index=True)
    return df.sample(frac=1.0, random_state=int(rng.integers(1 << 31))).reset_index(drop=True)


def generate(raw_dir: Path, start_month: str = "2024-01", months: int = 3, trips_per_month: int = 1_000_000,
             seed: int = 42) -> dict:
    """Write raw monthly Parquet files, zone lookup and hourly weather to raw_dir."""
    rng = np.random.default_rng(seed)
    raw_dir.mkdir(parents=True, exist_ok=True)
    y, m = map(int, start_month.split("-"))
    month_list = []
    for _ in range(months):
        month_list.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    first = date(*month_list[0], 1)
    ly, lm = month_list[-1]
    last = date(ly + (lm == 12), lm % 12 + 1, 1)

    zones = zone_table()
    weights = zone_weights(zones, rng)
    weather = weather_table(first, last, rng)

    span_days = (last - first).days
    change_day = first + timedelta(days=int(span_days * 0.6))
    gt = GroundTruth(structural_change_date=change_day.isoformat())
    if first <= date(2025, 1, 5) < last:
        gt.congestion_effect = CONGESTION_EFFECT
        gt.congestion_zones = CRZ_ZONES
    hot = np.argsort(weights)[::-1][:40] + 1
    for _ in range(max(4, months * 3)):
        day = first + timedelta(days=int(rng.integers(0, span_days)))
        hour = int(rng.choice([19, 20, 21, 22]))
        zone = int(rng.choice(hot))
        gt.events.append({"ts": f"{day.isoformat()} {hour:02d}:00:00", "zone_id": zone,
                          "extra_trips": int(max(150, trips_per_month / 4000))})

    zones.to_csv(raw_dir / "taxi_zone_lookup.csv", index=False)
    weather.to_parquet(raw_dir / "weather_hourly.parquet", index=False)
    files = []
    for (yy, mm) in month_list:
        df = generate_month(yy, mm, trips_per_month, zones, weights, weather, gt, rng)
        path = raw_dir / f"yellow_tripdata_{yy}-{mm:02d}.parquet"
        df.to_parquet(path, index=False)
        files.append({"file": path.name, "rows": len(df)})
    (raw_dir / "ground_truth.json").write_text(json.dumps(gt.__dict__, indent=2), encoding="utf-8")
    return {"files": files, "ground_truth": gt.__dict__}
