"""Configuration, environment loading, and safety utilities."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    kipris_api_key: str
    uspto_api_key: str
    mongodb_uri: str
    mongodb_database: str
    data_dir: Path
    db_dir: Path
    api_timeout: int = 30
    api_max_retries: int = 3
    kipris_rps: float = 30.0
    uspto_rps: float = 5.0
    thumbnail_max_px: int = 1024
    min_free_gb: float = 3.0


def load_config(env_path: str | Path | None = None) -> Config:
    """Load settings from .env and environment variables."""
    load_dotenv(dotenv_path=env_path)
    return Config(
        kipris_api_key=(
            os.getenv("KIPRIS_ACCESS_KEY") or os.getenv("KIPRIS_PLUS_API_KEY") or ""
        ).strip(),
        uspto_api_key=(
            os.getenv("USPTO_API_KEY") or os.getenv("USPTO_ODP_API_KEY") or ""
        ).strip(),
        mongodb_uri=os.getenv("MONGODB_URI", "mongodb://localhost:27017").strip(),
        mongodb_database=os.getenv("MONGODB_DATABASE", "PatentDB").strip(),
        data_dir=Path(os.getenv("DATA_DIR", "data")),
        db_dir=Path(os.getenv("DB_DIR", "db")),
        api_timeout=int(os.getenv("API_TIMEOUT", "30")),
        api_max_retries=int(os.getenv("API_MAX_RETRIES", "3")),
        kipris_rps=float(os.getenv("KIPRIS_RPS", "30")),
        uspto_rps=float(os.getenv("USPTO_RPS", "5")),
        thumbnail_max_px=int(os.getenv("THUMBNAIL_MAX_PX", "1024")),
        min_free_gb=float(os.getenv("MIN_FREE_GB", "3.0")),
    )


_SECRET_PARAM_RE = re.compile(
    r"((?:accessKey|ServiceKey|serviceKey|api_key|arg)=)[^&\s]+", re.IGNORECASE
)


def sanitize_text(text: str) -> str:
    """Mask API keys or download tokens before logging."""
    return _SECRET_PARAM_RE.sub(r"\1***", str(text))


def check_disk_space(path: Path, min_free_gb: float) -> float:
    """Return free disk space in GB and raise RuntimeError if below threshold."""
    target = path if path.exists() else Path(".")
    free_gb = shutil.disk_usage(target).free / (1024**3)
    if free_gb < min_free_gb:
        raise RuntimeError(
            f"Disk space safety stop: {free_gb:.2f}GB free < threshold {min_free_gb:.2f}GB"
        )
    return free_gb
