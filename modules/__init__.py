"""Shared helpers for auto_shorts_tool modules."""

import json
import logging
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config" / "config.json"
LOG_PATH = BASE_DIR / "logs" / "run.log"


def load_config(config_path: Path = CONFIG_PATH) -> dict:
    """Load JSON configuration from config/config.json."""
    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def get_logger(name: str = "auto_shorts") -> logging.Logger:
    """Return a UTF-8 logger writing to both logs/run.log and console."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    logger.setLevel(logging.INFO)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(stream_handler)

    return logger


SUPPORTED_PLATFORMS = ("tiktok", "facebook")
PLATFORM_OUTPUT_FILES = {
    "tiktok": ("video_tiktok.mp4", "caption_tiktok.txt"),
    "facebook": ("video_fb.mp4", "caption_fb.txt"),
}


def resolve_export_platforms(cfg: dict | None = None) -> list[str]:
    """Return ordered list of active export platforms from config['export_platforms']."""
    raw = (cfg or {}).get("export_platforms") if isinstance(cfg, dict) else None
    if not isinstance(raw, list) or not raw:
        return list(SUPPORTED_PLATFORMS)
    out: list[str] = []
    for entry in raw:
        norm = str(entry or "").strip().lower()
        if norm in ("fb", "facebook", "reels", "fb_reels"):
            norm = "facebook"
        elif norm in ("tt", "tiktok"):
            norm = "tiktok"
        if norm in SUPPORTED_PLATFORMS and norm not in out:
            out.append(norm)
    return out or list(SUPPORTED_PLATFORMS)
