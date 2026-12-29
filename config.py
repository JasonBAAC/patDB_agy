"""Configuration, environment loading, remote/local storage fallback, and logging utilities."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

logger = logging.getLogger("patentdb")


@dataclass(frozen=True)
class StorageResolution:
    path: Path
    is_remote: bool
    configured_remote: Path | None
    local_fallback: Path
    reason: str


@dataclass(frozen=True)
class Config:
    kipris_api_key: str
    uspto_api_key: str
    mongodb_uri: str
    mongodb_database: str
    data_dir: Path
    db_dir: Path
    log_dir: Path
    data_is_remote: bool = False
    db_is_remote: bool = False
    data_storage_reason: str = "local"
    db_storage_reason: str = "local"
    api_timeout: int = 60
    api_max_retries: int = 5
    kipris_rps: float = 8.0
    uspto_rps: float = 5.0
    thumbnail_max_px: int = 1024
    min_free_gb: float = 3.0
    ssl_ca_bundle: str | None = None
    ssl_seclevel: int | None = None


_SECRET_PARAM_RE = re.compile(
    r"((?:accessKey|ServiceKey|serviceKey|api_key|arg)=)[^&\s]+", re.IGNORECASE
)
_MONGO_CRED_RE = re.compile(r"(mongodb(?:\+srv)?://[^:/@\s]+:)([^@\s]+)(@)", re.IGNORECASE)


def sanitize_text(text: str) -> str:
    """Mask API keys, download tokens, and MongoDB credentials before logging."""
    masked = _SECRET_PARAM_RE.sub(r"\1***", str(text))
    masked = _MONGO_CRED_RE.sub(r"\1***\3", masked)
    return masked


def _check_unmounted_linux_mount_prefix(remote_path: Path) -> str | None:
    """Guard against writing locally under /mnt/<name> or /media/<name> when not mounted."""
    parts = remote_path.parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] in ("mnt", "media"):
        mount_root = Path("/") / parts[1] / parts[2]
        if not mount_root.exists():
            return f"mount root does not exist: {mount_root}"
        if not os.path.ismount(mount_root):
            return f"network drive is not mounted: {mount_root}"
    return None


def resolve_storage_dir(
    remote_path: Path | None,
    local_path: Path,
    label: str = "storage",
) -> StorageResolution:
    """Use remote network drive path when reachable & writable; otherwise fall back to local."""
    if remote_path is None or not str(remote_path).strip():
        local_path.mkdir(parents=True, exist_ok=True)
        return StorageResolution(
            path=local_path,
            is_remote=False,
            configured_remote=None,
            local_fallback=local_path,
            reason=f"{label}: remote path not configured; using local ({local_path})",
        )

    mount_err = _check_unmounted_linux_mount_prefix(remote_path)
    if mount_err:
        local_path.mkdir(parents=True, exist_ok=True)
        return StorageResolution(
            path=local_path,
            is_remote=False,
            configured_remote=remote_path,
            local_fallback=local_path,
            reason=f"{label}: remote unreachable ({mount_err}); fallback to local ({local_path})",
        )

    try:
        remote_path.mkdir(parents=True, exist_ok=True)
        # Verify real write/delete capability on the network drive
        with tempfile.NamedTemporaryFile(
            prefix=".patdb_probe_", dir=remote_path, delete=True
        ) as probe:
            probe.write(b"ok")
            probe.flush()
        return StorageResolution(
            path=remote_path,
            is_remote=True,
            configured_remote=remote_path,
            local_fallback=local_path,
            reason=f"{label}: remote reachable and writable ({remote_path})",
        )
    except OSError as exc:
        local_path.mkdir(parents=True, exist_ok=True)
        return StorageResolution(
            path=local_path,
            is_remote=False,
            configured_remote=remote_path,
            local_fallback=local_path,
            reason=(
                f"{label}: remote inaccessible ({remote_path}: {exc}); "
                f"fallback to local ({local_path})"
            ),
        )


def load_config(
    env_path: str | Path | None = None,
    remote_root_override: str | Path | None = None,
    remote_db_override: str | Path | None = None,
    remote_data_override: str | Path | None = None,
    log_dir_override: str | Path | None = None,
) -> Config:
    """Load settings from .env and resolve remote-with-local-fallback storage directories."""
    load_dotenv(dotenv_path=env_path)

    local_data_dir = Path(os.getenv("DATA_DIR", "data"))
    local_db_dir = Path(os.getenv("DB_DIR", "db"))
    log_dir = Path(log_dir_override or os.getenv("LOG_DIR", "logs"))

    raw_remote_root = (
        str(remote_root_override).strip()
        if remote_root_override
        else os.getenv("REMOTE_ROOT_DIR", "").strip()
    )
    remote_root = Path(raw_remote_root) if raw_remote_root else None

    raw_remote_db = (
        str(remote_db_override).strip()
        if remote_db_override
        else os.getenv("REMOTE_DB_DIR", "").strip()
    )
    raw_remote_data = (
        str(remote_data_override).strip()
        if remote_data_override
        else os.getenv("REMOTE_DATA_DIR", "").strip()
    )

    remote_db_candidate = Path(raw_remote_db) if raw_remote_db else (remote_root / "db" if remote_root else None)
    remote_data_candidate = Path(raw_remote_data) if raw_remote_data else (remote_root / "data" if remote_root else None)

    db_res = resolve_storage_dir(remote_db_candidate, local_db_dir, label="db")
    data_res = resolve_storage_dir(remote_data_candidate, local_data_dir, label="data")

    return Config(
        kipris_api_key=(
            os.getenv("KIPRIS_ACCESS_KEY") or os.getenv("KIPRIS_PLUS_API_KEY") or ""
        ).strip(),
        uspto_api_key=(
            os.getenv("USPTO_API_KEY") or os.getenv("USPTO_ODP_API_KEY") or ""
        ).strip(),
        mongodb_uri=os.getenv("MONGODB_URI", "mongodb://localhost:27017").strip(),
        mongodb_database=os.getenv("MONGODB_DATABASE", "PatentDB").strip(),
        data_dir=data_res.path,
        db_dir=db_res.path,
        log_dir=log_dir,
        data_is_remote=data_res.is_remote,
        db_is_remote=db_res.is_remote,
        data_storage_reason=data_res.reason,
        db_storage_reason=db_res.reason,
        api_timeout=int(os.getenv("API_TIMEOUT", "60")),
        api_max_retries=int(os.getenv("API_MAX_RETRIES", "5")),
        kipris_rps=float(os.getenv("KIPRIS_RPS", "8")),
        uspto_rps=float(os.getenv("USPTO_RPS", "5")),
        thumbnail_max_px=int(os.getenv("THUMBNAIL_MAX_PX", "1024")),
        min_free_gb=float(os.getenv("MIN_FREE_GB", "3.0")),
        ssl_ca_bundle=(
            os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("SSL_CERT_FILE") or ""
        ).strip()
        or None,
        ssl_seclevel=(
            int(os.getenv("SSL_SECLEVEL"))
            if (os.getenv("SSL_SECLEVEL") or "").strip().isdigit()
            else None
        ),
    )


def setup_logging(log_dir: Path, level: int = logging.INFO) -> Path:
    """Configure console + rotating file logging under log_dir/patentdb.log."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "patentdb.log"
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Avoid duplicate handlers if called multiple times (e.g., tests)
    has_stream = any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root_logger.handlers)
    if not has_stream:
        sh = logging.StreamHandler()
        sh.setLevel(level)
        sh.setFormatter(fmt)
        root_logger.addHandler(sh)

    target_str = str(log_file.resolve())
    has_file = any(
        isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == target_str
        for h in root_logger.handlers
    )
    if not has_file:
        fh = RotatingFileHandler(
            log_file, maxBytes=20 * 1024 * 1024, backupCount=10, encoding="utf-8"
        )
        fh.setLevel(level)
        fh.setFormatter(fmt)
        root_logger.addHandler(fh)

    return log_file


class DBEventLogger:
    """Structured JSONL + standard logger for every DB load lifecycle event."""

    def __init__(self, log_dir: Path, run_id: str | None = None) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.events_file = self.log_dir / "db_load_events.jsonl"
        self.run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self._logger = logging.getLogger("patentdb.db")

    def log(self, event: str, level: int = logging.INFO, **fields: Any) -> None:
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "event": event,
        }
        for k, v in fields.items():
            if isinstance(v, Path):
                record[k] = str(v)
            elif isinstance(v, str):
                record[k] = sanitize_text(v)
            else:
                record[k] = v

        try:
            with self.events_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            self._logger.warning("Failed to write db_load_events.jsonl: %s", exc)

        summary_parts = [f"{k}={record[k]}" for k in fields if record.get(k) is not None]
        self._logger.log(level, "[DB:%s] %s", event, " ".join(summary_parts))


def check_disk_space(path: Path, min_free_gb: float) -> float:
    """Return free disk space in GB and raise RuntimeError if below threshold."""
    target = path if path.exists() else Path(".")
    free_gb = shutil.disk_usage(target).free / (1024**3)
    if free_gb < min_free_gb:
        raise RuntimeError(
            f"Disk space safety stop: {free_gb:.2f}GB free < threshold {min_free_gb:.2f}GB"
        )
    return free_gb
