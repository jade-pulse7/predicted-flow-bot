#!/usr/bin/env python3
"""Offline, deterministic tests for the moving-average signal in python/bot.py.

Run with:
    python3 tests/test_bot.py

Stdlib only; no network, no filesystem/state access, no clock dependence.
"""

from __future__ import annotations

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BOT_PATH = REPO_ROOT / "python" / "bot.py"


def load_bot():
    """Load python/bot.py by path so the tests do not depend on sys.path."""
    spec = importlib.util.spec_from_file_location("predicted_flow_bot", BOT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {BOT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bot = load_bot()


def series(start: int, step: int) -> list:
    """SLOW_WINDOW closes as Decimal values, rising or falling by `step`."""
    n = bot.SLOW_WINDOW
    return [Decimal(start + step * i) for i in range(n)]


def test_constants():
    # The rule is a 12/48 SMA crossover; guard against silent constant changes.
    assert bot.FAST_WINDOW == 12, bot.FAST_WINDOW
    assert bot.SLOW_WINDOW == 48, bot.SLOW_WINDOW
    return "windows 12/48"


def test_rising_prices_are_long():
    closes = series(100, 3)  # 100, 103, ... strictly increasing
    assert bot.compute_signal(closes) == "long", bot.compute_signal(closes)
    return "rising -> long"


def test_falling_prices_are_short():
    closes = series(1000, -3)  # strictly decreasing
    assert bot.compute_signal(closes) == "short", bot.compute_signal(closes)
    return "falling -> short"


def test_flat_prices_are_neutral():
    closes = [Decimal("100")] * bot.SLOW_WINDOW  # fast == slow exactly
    assert bot.compute_signal(closes) == "flat", bot.compute_signal(closes)
    return "flat -> flat"


def test_short_history_is_ignored():
    closes = series(100, 3)[: bot.SLOW_WINDOW - 1]
    assert bot.compute_signal(closes) is None, bot.compute_signal(closes)
    assert bot.compute_signal([]) is None
    return "47 closes -> None"


def test_signal_uses_only_configured_windows():
    # Rising overall, but the last 12 closes sell off hard such that the fast
    # average sits below the 48 average -> the rule must flip to short.
    closes = [Decimal(100 + i) for i in range(bot.SLOW_WINDOW)]
    for i in range(bot.SLOW_WINDOW - bot.FAST_WINDOW, bot.SLOW_WINDOW):
        closes[i] = Decimal("10")
    assert bot.compute_signal(closes) == "short", bot.compute_signal(closes)
    # Extra leading history must not change the verdict (only last 48 count).
    padded = [Decimal("1")] * 10 + series(100, 3)
    assert bot.compute_signal(padded) == "long", bot.compute_signal(padded)
    return "window slicing"


TESTS = [
    ("constants", test_constants),
    ("rising_prices_are_long", test_rising_prices_are_long),
    ("falling_prices_are_short", test_falling_prices_are_short),
    ("flat_prices_are_neutral", test_flat_prices_are_neutral),
    ("short_history_is_ignored", test_short_history_is_ignored),
    ("signal_uses_only_configured_windows", test_signal_uses_only_configured_windows),
]


def main() -> int:
    passed = 0
    details = []
    for name, fn in TESTS:
        try:
            note = fn()
        except Exception as exc:  # noqa: BLE001
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
            details.append(f"{name}=FAIL")
        else:
            passed += 1
            details.append(f"{name}={note or 'ok'}")
    ok = passed == len(TESTS)
    print(
        f"{'PASS' if ok else 'FAIL'} {passed}/{len(TESTS)} tests: "
        + "; ".join(details)
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
