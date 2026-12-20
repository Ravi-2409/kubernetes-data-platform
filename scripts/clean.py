#!/usr/bin/env python3
"""Remove generated data and caches from the repo (cross-platform `make clean`)."""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGETS = ["data", "rendered", ".pytest_cache", ".ruff_cache"]


def main() -> None:
    for name in TARGETS:
        path = ROOT / name
        if path.is_dir():
            shutil.rmtree(path)
            print(f"removed {path.relative_to(ROOT)}/")
    for cache in ROOT.rglob("__pycache__"):
        if ".venv" not in cache.parts:
            shutil.rmtree(cache, ignore_errors=True)


if __name__ == "__main__":
    main()
