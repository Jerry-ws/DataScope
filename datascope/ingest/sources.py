"""Real public data sources and generic file ingestion.

* NYC TLC yellow-taxi monthly Parquet + zone lookup (public, no key)
* Open-Meteo historical hourly weather for New York (public, no key)
* User-provided CSV / Parquet files
"""
from __future__ import annotations

import re
import shutil
from datetime import date
from pathlib import Path

import httpx
import pandas as pd

TLC_TRIPS_URL = "https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_{ym}.parquet"
TLC_ZONES_URL = "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv"
OPEN_METEO_URL = "https://archive-api.open-meteo.com/v1/archive"
NYC_LAT, NYC_LON = 40.7128, -74.0060

USER_AGENT = "DataScope/0.1 (data-science workbench)"


def _download(url: str, dest: Path, progress=None) -> Path:
    tmp = dest.with_suffix(dest.suffix + ".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=120, headers={"User-Agent": USER_AGENT}) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        done = 0
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    tmp.replace(dest)
    return dest


def download_tlc(raw_dir: Path, months: list[str], progress=None) -> list[dict]:
    """months like ['2024-01', '2024-02']; skips files already present."""
    out = []
    zones = raw_dir / "taxi_zone_lookup.csv"
    if not zones.exists():
        _download(TLC_ZONES_URL, zones)
    for ym in months:
        if not re.fullmatch(r"\d{4}-\d{2}", ym):
            raise ValueError(f"bad month: {ym}")
        dest = raw_dir / f"yellow_tripdata_{ym}.parquet"
        if dest.exists():
            out.append({"file": dest.name, "status": "exists"})
            continue
        _download(TLC_TRIPS_URL.format(ym=ym), dest, progress)
        out.append({"file": dest.name, "status": "downloaded", "bytes": dest.stat().st_size})
    return out


def download_weather(raw_dir: Path, start: date, end: date) -> Path:
    params = {
        "latitude": NYC_LAT, "longitude": NYC_LON,
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "hourly": "temperature_2m,precipitation", "timezone": "America/New_York",
    }
    r = httpx.get(OPEN_METEO_URL, params=params, timeout=60, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    h = r.json()["hourly"]
    df = pd.DataFrame({
        "ts": pd.to_datetime(h["time"]),
        "temperature_c": h["temperature_2m"],
        "precipitation_mm": h["precipitation"],
    })
    dest = raw_dir / "weather_hourly.parquet"
    if dest.exists():  # merge with what we already have (incremental)
        old = pd.read_parquet(dest)
        df = pd.concat([old, df]).drop_duplicates("ts", keep="last").sort_values("ts")
    df.to_parquet(dest, index=False)
    return dest


SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def store_upload(uploads_dir: Path, filename: str, fileobj) -> Path:
    name = SAFE_NAME.sub("_", Path(filename).name)
    if not name.lower().endswith((".csv", ".parquet")):
        raise ValueError("only .csv and .parquet are accepted")
    dest = uploads_dir / name
    with open(dest, "wb") as f:
        shutil.copyfileobj(fileobj, f)
    return dest


def table_name_for(path: Path) -> str:
    base = SAFE_NAME.sub("_", path.stem).strip("_").lower() or "upload"
    if base[0].isdigit():
        base = "t_" + base
    return "ext_" + base
