"""
Config loader: reads YAML profile + .env overrides.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

load_dotenv()

_CONFIG_DIR = Path(__file__).parent.parent.parent.parent / "config"


def load_config(profile: str | None = None) -> dict[str, Any]:
    """
    Load config for a given profile (paper / staging / prod).
    Profile is determined by:
      1. profile argument
      2. MM_MODE env var
      3. default: paper
    """
    if profile is None:
        profile = os.getenv("MM_MODE", "paper").lower()

    config_path = _CONFIG_DIR / f"{profile}.yaml"
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with config_path.open() as f:
        cfg = yaml.safe_load(f)

    cfg["_profile"] = profile
    return cfg


def get_profile(cfg: dict) -> str:
    return cfg.get("_profile", "paper")
