"""Core library modules for the OpenWrt-Bench router bench."""

from __future__ import annotations

import sys
from pathlib import Path

BENCH_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BENCH_DIR.parent
BENCH_CONFIG_DIR = BENCH_DIR / "config"
BENCH_IMAGES_DIR = BENCH_DIR / "images"
BENCH_IMAGES_CACHE_DIR = BENCH_IMAGES_DIR / ".cache"
BENCH_RUN_DIR = BENCH_DIR / "run"
BENCH_OVERLAYS_DIR = BENCH_DIR / "overlays"
SECURE_ENV_DIR = REPO_ROOT / ".secure_env"
SECURE_SSH_DIR = SECURE_ENV_DIR / "ssh"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
