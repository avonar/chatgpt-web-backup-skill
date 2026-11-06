#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = []
# ///
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from codex_web_backup.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
