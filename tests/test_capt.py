#!/usr/bin/env python3
"""Offline tests for the volume-cap clamp and take-profit latch helpers.

Run with:
    python3 tests/test_capt.py

Stdlib only; no network. The order-retry test stubs bot.http_request and uses
a temporary STATE_FILE directory.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BOT_PATH = REPO_ROOT / "python" / "bot.py"

VOLUME_CAP_BODY = json.dumps(
    {
        "code": "order_refused",
        "details": {"max_qty": "0.78535785", "reason": "volume_cap"},
        "message": "An order is at most 10% of ETH-USD's traded volume over the last minute",
    }
)
CASH_ONLY_BODY = json.dumps(
    {
        "code": "order_refused",
        "details": {"max_qty": "0", "reason": "cash_only"},
        "message": "Crypto spot is cash only",
    }
)


def load_bot():
    spec = importlib.util.spec_from_file_location("predicted_flow_bot_capt", BOT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {BOT_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bot = load_bot()


def test_volume_cap_clamp():
    assert bot.volume_cap_clamp("0.78535785") == Decimal("0.7460899575")
    assert bot.volume_cap_clamp(Decimal("1")) == Decimal("0.95")
    assert bot.volume_cap_clamp("2") == Decimal("1.90")
    return "qty = 0.95 * max_qty"


def test_volume_cap_clamp_rejects_nonpositive():
    assert bot.volume_cap_clamp("0") is None
    assert bot.volume_cap_clamp("-5") is None
    assert bot.volume_cap_clamp(None) is None
    assert bot.volume_cap_clamp("not-a-number") is None
    return "0/negative/garbage -> None"


def test_parse_refusal():
    assert bot.parse_refusal(VOLUME_CAP_BODY) == ("volume_cap", "0.78535785")
    assert bot.parse_refusal(CASH_ONLY_BODY) == ("cash_only", "0")
    assert bot.parse_refusal("") == (None, None)
    assert bot.parse_refusal("not json") == (None, None)
    return "reason + max_qty parsed"


def test_target_notional_long_only():
    equity = Decimal("1000")
    assert bot.target_notional("long", equity) == Decimal("200")
    assert bot.target_notional("short", equity) == Decimal("0")
    assert bot.target_notional("flat", equity) == Decimal("0")
    assert bot.target_notional(None, equity) == Decimal("0")
    return "long->20% equity, short/flat->0"


def test_take_profit_below_threshold_keeps_trading():
    start = Decimal("100")
    assert bot.take_profit_decision(Decimal("100.04"), start, False) == "trade"
    assert bot.take_profit_decision(Decimal("100"), start, False) == "trade"
    assert bot.take_profit_decision(Decimal("90"), start, False) == "trade"
    assert bot.take_profit_decision(Decimal("100.5"), None, False) == "trade"
    return "below start*1.0005 -> trade"


def test_take_profit_at_threshold_flattens():
    start = Decimal("100")
    assert bot.take_profit_decision(Decimal("100.05"), start, False) == "flatten"
    assert bot.take_profit_decision(Decimal("110"), start, False) == "flatten"
    return "at/above start*1.0005 -> flatten"


def test_take_profit_latched_places_no_orders():
    start = Decimal("100")
    assert bot.take_profit_decision(Decimal("500"), start, True) == "latched"
    assert bot.take_profit_decision(Decimal("50"), start, True) == "latched"
    return "latched -> latched"


def test_start_equity_recorded_first_time_only():
    state = {}
    assert bot.ensure_start_equity(state, Decimal("100")) == Decimal("100")
    assert state["start_equity"] == "100"
    assert bot.ensure_start_equity(state, Decimal("250")) == Decimal("100")
    assert state["start_equity"] == "100"
    return "first equity kept"


def _stub_place_order(responses):
    """Run bot.place_order against a scripted list of (status, body) replies."""
    calls = []

    def fake_http_request(method, url, headers=None, payload=None, timeout=None):
        calls.append({"method": method, "url": url, "payload": payload})
        status, body = responses[min(len(calls) - 1, len(responses) - 1)]
        return status, {}, body

    original = bot.http_request
    bot.http_request = fake_http_request
    try:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state = bot.default_state()
            result = bot.place_order(
                "https://api.predicted.gg", {}, "deadbeef", state, state_path,
                "ETH-USD", "buy", "notional", Decimal("500"),
            )
            saved = json.loads(state_path.read_text(encoding="utf-8"))
    finally:
        bot.http_request = original
    return result, calls, saved


def test_place_order_volume_cap_retries_once_as_qty():
    result, calls, saved = _stub_place_order([(422, VOLUME_CAP_BODY), (200, "{}")])
    assert result["ok"] is True, result
    assert result.get("volume_cap_clamped") is True, result
    assert len(calls) == 2, len(calls)
    first, second = calls[0]["payload"], calls[1]["payload"]
    assert first["notional"] == "500"
    assert first["side"] == "buy"
    assert second["side"] == "buy"
    assert second["qty"] == "0.7460899575", second
    assert "notional" not in second, second
    assert first["client_order_id"] == "mf1.deadbeef.1"
    assert second["client_order_id"] == "mf1.deadbeef.2"
    assert saved["seq"] == 2, saved["seq"]
    return "one retry at 0.95*max_qty as qty, side kept"


def test_place_order_does_not_retry_twice():
    result, calls, saved = _stub_place_order(
        [(422, VOLUME_CAP_BODY), (422, VOLUME_CAP_BODY), (200, "{}")]
    )
    assert result["ok"] is False, result
    assert len(calls) == 2, len(calls)
    assert saved["seq"] == 2, saved["seq"]
    return "max one retry per call"


def test_place_order_cash_only_is_not_retried():
    result, calls, saved = _stub_place_order([(422, CASH_ONLY_BODY), (200, "{}")])
    assert result["ok"] is False, result
    assert len(calls) == 1, len(calls)
    assert saved["seq"] == 1, saved["seq"]
    return "cash_only -> no retry"


TESTS = [
    ("volume_cap_clamp", test_volume_cap_clamp),
    ("volume_cap_clamp_rejects_nonpositive", test_volume_cap_clamp_rejects_nonpositive),
    ("parse_refusal", test_parse_refusal),
    ("target_notional_long_only", test_target_notional_long_only),
    ("take_profit_below_threshold_keeps_trading", test_take_profit_below_threshold_keeps_trading),
    ("take_profit_at_threshold_flattens", test_take_profit_at_threshold_flattens),
    ("take_profit_latched_places_no_orders", test_take_profit_latched_places_no_orders),
    ("start_equity_recorded_first_time_only", test_start_equity_recorded_first_time_only),
    ("place_order_volume_cap_retries_once_as_qty", test_place_order_volume_cap_retries_once_as_qty),
    ("place_order_does_not_retry_twice", test_place_order_does_not_retry_twice),
    ("place_order_cash_only_is_not_retried", test_place_order_cash_only_is_not_retried),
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
