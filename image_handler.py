"""Optional patent drawing & thumbnail downloader and PNG converter."""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from config import Config, sanitize_text

logger = logging.getLogger(__name__)


def resolve_image_mode(mode: str, app_count: int) -> bool:
    """Resolve --image yes|no|ask into a boolean flag."""
    m = mode.strip().lower()
    if m == "yes":
        return True
    if m == "no":
        return False
    if m == "ask":
        print("=" * 50)
        print(f"Image processing confirmation ({app_count} patents)")
        print("Download drawings and thumbnails as PNG? [y/N]: ", end="", flush=True)
        try:
            ans = input().strip().lower()
        except EOFError:
            ans = "n"
        return ans in ("y", "yes")
    raise ValueError(f"Unsupported --image mode: {mode}")


def _save_as_png(raw_bytes: bytes, dest: Path, max_px: int | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(raw_bytes)) as img:
        if img.mode not in ("RGB", "RGBA", "L"):
            img = img.convert("RGB")
        if max_px and max(img.size) > max_px:
            img.thumbnail((max_px, max_px))
        img.save(dest, format="PNG")


def fetch_images(
    config: Config,
    country: str,
    year: str,
    app_number: str,
    extra_meta: dict[str, Any],
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Download drawing/thumbnail URLs, convert to PNG, and return relative paths."""
    candidates = extra_meta.get("imageCandidates") or {}
    drawing_urls: list[str] = candidates.get("drawingUrls") or []
    thumb_url: str | None = candidates.get("thumbnailUrl")

    if not drawing_urls and not thumb_url:
        return {"drawingPath": None, "thumbnailPath": None}

    base_dir = config.data_dir / "images" / country.upper() / year / app_number
    drawing_paths: list[str] = []
    thumb_path: str | None = None

    for idx, url in enumerate(drawing_urls, start=1):
        try:
            resp = requests.get(url, headers=headers, timeout=config.api_timeout)
            resp.raise_for_status()
            if not resp.content:
                continue
            dest = base_dir / f"drawing_{idx:04d}.png"
            _save_as_png(resp.content, dest)
            drawing_paths.append(dest.as_posix())
        except Exception as exc:
            logger.warning(
                "Drawing download failed for %s (#%d): %s",
                app_number,
                idx,
                sanitize_text(str(exc)),
            )

    if thumb_url:
        try:
            resp = requests.get(thumb_url, headers=headers, timeout=config.api_timeout)
            resp.raise_for_status()
            if resp.content:
                dest = base_dir / "thumbnail.png"
                _save_as_png(resp.content, dest, max_px=config.thumbnail_max_px)
                thumb_path = dest.as_posix()
        except Exception as exc:
            logger.warning(
                "Thumbnail download failed for %s: %s",
                app_number,
                sanitize_text(str(exc)),
            )

    # PRD Q28: Fallback thumbnail to first drawing if API thumbnail wasn't provided
    if not thumb_path and drawing_paths:
        try:
            first_png = Path(drawing_paths[0]).read_bytes()
            dest = base_dir / "thumbnail.png"
            _save_as_png(first_png, dest, max_px=config.thumbnail_max_px)
            thumb_path = dest.as_posix()
        except Exception:
            pass

    return {
        "drawingPath": drawing_paths or None,
        "thumbnailPath": thumb_path,
    }
