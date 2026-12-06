"""Loads config.toml (all settings) and the API keys (environment variables)."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.toml"


def load_dotenv(path: Path) -> None:
    """Read KEY=VALUE lines from a .env file into the environment.
    Variables already set in the environment win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    path = Path(path or os.environ.get("FUTBOT_CONFIG") or DEFAULT_CONFIG_PATH)
    load_dotenv(path.resolve().parent / ".env")
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("feeds", {})
    return cfg

