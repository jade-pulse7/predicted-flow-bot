#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-crypto-race-01.

Copies PREDICTED.json from the bot directory (MAKEFUN_BOT_DIR, default /bot)
to the output directory (MAKEFUN_OUTPUT_DIR, default /output).
Python 3.13, stdlib only, deterministic, no network.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"

    if not src.is_file():
        print(f"error: source not found: {src}", file=sys.stderr)
        return 1

    try:
        raw = src.read_bytes()
    except Exception as exc:  # noqa: BLE001
        print(f"error: cannot read {src}: {exc}", file=sys.stderr)
        return 1

    try:
        text = raw.decode("utf-8")
        json.loads(text)
    except UnicodeDecodeError as exc:
        print(f"error: {src} is not valid UTF-8: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"error: {src} is not valid JSON: {exc}", file=sys.stderr)
        return 1

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - single-line error to stderr
        print(f"error: failed to copy {src} -> {dst}: {exc}", file=sys.stderr)
        return 1

    print(f"copied {len(raw)} bytes: {src} -> {dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
