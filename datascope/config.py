"""Central configuration: where data lives and which model the analyst uses.

Data is kept outside the source tree by default (it can reach several GB and
the project folder may be synced by OneDrive/Dropbox). Override with
DATASCOPE_DATA_DIR.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env = PROJECT_ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v[:1] in "\"'" and v[:1] and v[1:].find(v[0]) >= 0:     # quoted value: keep everything inside quotes
            v = v[1:1 + v[1:].find(v[0])]
        else:                                                    # unquoted: drop an inline "  # comment"
            v = v.split(" #")[0].split("	#")[0].strip()
        if v:
            os.environ.setdefault(k.strip(), v)


_load_dotenv()


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    model: str
    query_timeout_s: float
    max_result_rows: int

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def clean_dir(self) -> Path:
        return self.data_dir / "clean"

    @property
    def trips_dir(self) -> Path:
        return self.clean_dir / "trips"

    @property
    def bench_dir(self) -> Path:
        return self.data_dir / "bench"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def warehouse_path(self) -> Path:
        return self.data_dir / "warehouse.duckdb"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    def ensure_dirs(self) -> None:
        for d in (self.raw_dir, self.trips_dir, self.bench_dir, self.uploads_dir, self.reports_dir):
            d.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    data_dir = Path(os.environ.get("DATASCOPE_DATA_DIR", Path.home() / "datascope-data")).expanduser().resolve()
    s = Settings(
        data_dir=data_dir,
        model=os.environ.get("DATASCOPE_MODEL", "claude-opus-5-5"),
        query_timeout_s=float(os.environ.get("DATASCOPE_QUERY_TIMEOUT", "60")),
        max_result_rows=int(os.environ.get("DATASCOPE_MAX_ROWS", "5000")),
    )
    s.ensure_dirs()
    return s


def posix(p: Path) -> str:
    """DuckDB prefers forward slashes, also on Windows."""
    return str(p).replace("\\", "/")
