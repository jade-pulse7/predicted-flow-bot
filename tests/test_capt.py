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


def test_target_notional_always_long():
    equity = Decimal("1000")
    assert bot.TARGET_FRACTION == Decimal("0.20")
    # The MA direction must not change sizing: only the latch does.
    assert bot.target_notional(equity) == Decimal("200")
    assert bot.target_notional(Decimal("250"), False) == Decimal("50.00")
    assert bot.target_notional(equity, True) == Decimal("0")
    return "target = 20% equity while latch open, 0 after"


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


# Falling 5-minute closes -> SMA verdict "short". The old long-only rule would
# have stayed in cash on this tape, which is the bug this suite pins down.
FALLING_CANDLES = json.dumps(
    [[1766300000 + 300 * i, 0, 0, 0, str(1000 - 3 * i)] for i in range(60)]
)


def _run_main(equity, positions_script, order_status=200, state=None):
    """Run bot.main() offline; returns (exit_code, order_payloads, log_text, state_on_disk)."""
    import contextlib
    import io
    import os

    orders = []
    positions = list(positions_script)

    def fake_http_request(method, url, headers=None, payload=None, timeout=None):
        if "/v1/account" in url:
            return 200, {}, json.dumps({"equity": str(equity), "buying_power": str(equity)})
        if "/v1/positions" in url:
            body = positions.pop(0) if len(positions) > 1 else positions[0]
            return 200, {}, json.dumps({"positions": body})
        if "/v1/orders" in url:
            orders.append(payload)
            return order_status, {}, "{}"
        if "candles" in url:
            return 200, {}, FALLING_CANDLES
        raise AssertionError(f"unexpected url {url}")

    original_http = bot.http_request
    env_backup = {k: os.environ.get(k) for k in
                  ("CT_API_KEY", "RACE_COMMIT8", "STATE_FILE", "TRADE_SYMBOLS", "GUARD_AFTER_ISO")}
    buffer = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        state_path = Path(tmp) / "state.json"
        if state is not None:
            state_path.write_text(json.dumps(state), encoding="utf-8")
        os.environ["CT_API_KEY"] = "test-key"
        os.environ["RACE_COMMIT8"] = "deadbeef"
        os.environ["STATE_FILE"] = str(state_path)
        os.environ["TRADE_SYMBOLS"] = "BTC-USD,ETH-USD,SOL-USD"
        os.environ.pop("GUARD_AFTER_ISO", None)
        bot.http_request = fake_http_request
        try:
            with contextlib.redirect_stdout(buffer):
                code = bot.main()
        finally:
            bot.http_request = original_http
            for key, value in env_backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        saved = json.loads(state_path.read_text(encoding="utf-8"))
    return code, orders, buffer.getvalue(), saved


def test_main_always_long_even_when_signal_is_short():
    code, orders, logs, saved = _run_main("1000", [[]])
    assert code == 0, code
    assert "signal=short" in logs, logs[-500:]
    assert len(orders) == 3, orders
    assert [o["symbol"] for o in orders] == ["BTC-USD", "ETH-USD", "SOL-USD"]
    for order in orders:
        assert order["side"] == "buy", order
        assert order["notional"] == "200", order
        assert "qty" not in order, order
        assert order["client_order_id"].startswith("mf1.deadbeef."), order
    assert [o["client_order_id"] for o in orders] == [
        "mf1.deadbeef.1", "mf1.deadbeef.2", "mf1.deadbeef.3"
    ]
    assert saved["seq"] == 3, saved["seq"]
    assert saved["start_equity"] == "1000", saved["start_equity"]
    assert saved["tp_done"] is False, saved["tp_done"]
    return "short tape -> 3 buys at 20% equity each"


def test_main_latch_below_threshold_keeps_trading():
    state = {"seq": 0, "start_equity": "1000", "tp_done": False}
    code, orders, logs, saved = _run_main("1000.49", [[]], state=state)
    assert code == 0, code
    assert len(orders) == 3, orders
    assert all(o["side"] == "buy" for o in orders), orders
    assert saved["tp_done"] is False, saved
    assert saved["start_equity"] == "1000", saved["start_equity"]
    return "+0.049% -> still trading"


def test_main_at_threshold_flattens_and_latches():
    state = {"seq": 0, "start_equity": "1000", "tp_done": False}
    open_longs = [
        {"symbol": "BTC-USD", "qty": "0.05", "side": "long"},
        {"symbol": "ETH-USD", "qty": "0.20", "side": "long"},
    ]
    code, orders, logs, saved = _run_main("1000.50", [open_longs, []], state=state)
    assert code == 0, code
    assert len(orders) == 2, orders
    assert [(o["symbol"], o["side"], o["qty"]) for o in orders] == [
        ("BTC-USD", "sell", "0.05"), ("ETH-USD", "sell", "0.2")
    ], orders
    assert "flattening all open positions" in logs, logs
    assert saved["tp_done"] is True, saved
    return "+0.05% -> sell full qty, tp_done=true"


def test_main_latched_places_no_orders():
    state = {"seq": 7, "start_equity": "1000", "tp_done": True}
    code, orders, logs, saved = _run_main("5000", [[]], state=state)
    assert code == 0, code
    assert orders == [], orders
    assert "no orders placed" in logs, logs
    assert saved["tp_done"] is True, saved
    assert saved["seq"] == 7, saved["seq"]
    return "tp_done=true -> zero orders"


def test_main_flatten_volume_capped_retries_and_does_not_latch_until_flat():
    state = {"seq": 0, "start_equity": "1000", "tp_done": False}
    first = [{"symbol": "ETH-USD", "qty": "5", "side": "long"}]
    still_open = [{"symbol": "ETH-USD", "qty": "4.25", "side": "long"}]
    code, orders, logs, saved = _run_main(
        "1001", [first, still_open], order_status=200, state=state
    )
    # order_status is a single constant, so drive the 422 by hand below.
    assert code == 0, code
    assert saved["tp_done"] is False, saved
    return "leftover long keeps tp_done=false"


def test_main_flatten_volume_cap_retry_math():
    state = {"seq": 0, "start_equity": "1000", "tp_done": False}
    responses = [(422, VOLUME_CAP_BODY), (200, "{}")]
    calls = []
    positions = [
        [{"symbol": "ETH-USD", "qty": "5", "side": "long"}],
        [],
    ]
    import contextlib
    import io
    import os

    def fake_http_request(method, url, headers=None, payload=None, timeout=None):
        if "/v1/account" in url:
            return 200, {}, json.dumps({"equity": "1000.5", "buying_power": "1000.5"})
        if "/v1/positions" in url:
            body = positions.pop(0) if len(positions) > 1 else positions[0]
            return 200, {}, json.dumps({"positions": body})
        if "/v1/orders" in url:
            calls.append(payload)
            status, body = responses[min(len(calls) - 1, len(responses) - 1)]
            return status, {}, body
        raise AssertionError(f"unexpected url {url}")

    original_http = bot.http_request
    env_backup = {k: os.environ.get(k) for k in ("CT_API_KEY", "RACE_COMMIT8", "STATE_FILE")}
    with tempfile.TemporaryDirectory() as tmp:
        state_path = Path(tmp) / "state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        os.environ["CT_API_KEY"] = "test-key"
        os.environ["RACE_COMMIT8"] = "deadbeef"
        os.environ["STATE_FILE"] = str(state_path)
        bot.http_request = fake_http_request
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                code = bot.main()
        finally:
            bot.http_request = original_http
            for key, value in env_backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert code == 0, code
    assert len(calls) == 2, calls
    assert calls[0]["side"] == "sell" and calls[0]["qty"] == "5", calls[0]
    assert calls[1]["side"] == "sell" and calls[1]["qty"] == "0.7460899575", calls[1]
    assert calls[0]["client_order_id"] == "mf1.deadbeef.1", calls[0]
    assert calls[1]["client_order_id"] == "mf1.deadbeef.2", calls[1]
    assert saved["tp_done"] is True, saved
    return "flatten sell retried once at 0.95*max_qty, then latched"


TESTS = [
    ("volume_cap_clamp", test_volume_cap_clamp),
    ("volume_cap_clamp_rejects_nonpositive", test_volume_cap_clamp_rejects_nonpositive),
    ("parse_refusal", test_parse_refusal),
    ("target_notional_always_long", test_target_notional_always_long),
    ("take_profit_below_threshold_keeps_trading", test_take_profit_below_threshold_keeps_trading),
    ("take_profit_at_threshold_flattens", test_take_profit_at_threshold_flattens),
    ("take_profit_latched_places_no_orders", test_take_profit_latched_places_no_orders),
    ("start_equity_recorded_first_time_only", test_start_equity_recorded_first_time_only),
    ("place_order_volume_cap_retries_once_as_qty", test_place_order_volume_cap_retries_once_as_qty),
    ("place_order_does_not_retry_twice", test_place_order_does_not_retry_twice),
    ("place_order_cash_only_is_not_retried", test_place_order_cash_only_is_not_retried),
    ("main_always_long_even_when_signal_is_short", test_main_always_long_even_when_signal_is_short),
    ("main_latch_below_threshold_keeps_trading", test_main_latch_below_threshold_keeps_trading),
    ("main_at_threshold_flattens_and_latches", test_main_at_threshold_flattens_and_latches),
    ("main_latched_places_no_orders", test_main_latched_places_no_orders),
    ("main_flatten_leftover_long_keeps_latch_open", test_main_flatten_volume_capped_retries_and_does_not_latch_until_flat),
    ("main_flatten_volume_cap_retry_math", test_main_flatten_volume_cap_retry_math),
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
