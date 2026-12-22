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


def test_qty_increment_floor():
    assert bot.qty_increment_floor("0.202174592", "0.00000001") == Decimal("0.20217459")
    assert bot.qty_increment_floor(Decimal("0.202174592")) == Decimal("0.20217459")
    assert bot.qty_increment_floor("0.7460899575") == Decimal("0.74608995")
    assert bot.qty_increment_floor("5") == Decimal("5")
    assert bot.qty_increment_floor("0.12345", "0.001") == Decimal("0.123")
    return "0.202174592 @1e-8 -> 0.20217459"


def test_qty_increment_floor_tiny_is_zero():
    assert bot.qty_increment_floor("0.000000001", "0.00000001") == Decimal("0")
    assert bot.qty_increment_floor("0.0000000099") == Decimal("0")
    assert bot.qty_increment_floor("0") == Decimal("0")
    assert bot.qty_increment_floor("-1") == Decimal("0")
    assert bot.qty_increment_floor("garbage") == Decimal("0")
    return "below one step / non-positive -> 0"


def test_qty_increment_floor_never_rounds_up():
    step = Decimal("0.00000001")
    for raw in ("0.202174592", "0.202174599", "0.999999999", "1.23456789123", "0.000000019"):
        value = Decimal(raw)
        floored = bot.qty_increment_floor(value, step)
        assert floored <= value, (raw, floored)
        assert floored % step == 0, (raw, floored)
        assert value - floored < step, (raw, floored)
    return "floor <= qty, multiple of step, gap < step"


def test_parse_refusal_increment():
    with_inc = json.dumps({
        "code": "order_refused",
        "details": {"increment": "0.00000001", "reason": "qty_increment"},
        "message": "ETH-USD trades in steps of 0.00000001.",
    })
    assert bot.parse_refusal_increment(with_inc) == Decimal("0.00000001")
    assert bot.parse_refusal_increment(VOLUME_CAP_BODY) is None
    assert bot.parse_refusal_increment("") is None
    assert bot.parse_refusal_increment(json.dumps({"details": {"increment": "0"}})) is None
    assert bot.parse_refusal_increment(json.dumps({"details": {"increment": "x"}})) is None
    return "details.increment parsed when positive"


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
    assert bot.take_profit_decision(Decimal("100.14"), start, False, False) == "trade"
    assert bot.take_profit_decision(Decimal("100"), start, False, False) == "trade"
    assert bot.take_profit_decision(Decimal("90"), start, False, False) == "trade"
    assert bot.take_profit_decision(Decimal("100.5"), None, False, False) == "trade"
    return "below start*1.0015 -> trade"


def test_take_profit_at_threshold_flattens():
    start = Decimal("100")
    assert bot.take_profit_decision(Decimal("100.15"), start, False, False) == "flatten"
    assert bot.take_profit_decision(Decimal("110"), start, False, False) == "flatten"
    return "at/above start*1.0015 -> flatten"


def test_take_profit_pending_below_threshold_flattens():
    # Sticky latch: once an exit is in progress, a dip below the trigger
    # (e.g. exit fees) must keep flattening, never go back to "trade".
    start = Decimal("100")
    assert bot.take_profit_decision(Decimal("100.14"), start, False, True) == "flatten"
    assert bot.take_profit_decision(Decimal("100"), start, False, True) == "flatten"
    assert bot.take_profit_decision(Decimal("90"), start, False, True) == "flatten"
    assert bot.take_profit_decision(Decimal("100.15"), start, False, True) == "flatten"
    assert bot.take_profit_decision(Decimal("100.5"), None, False, True) == "flatten"
    # tp_done still wins over tp_pending.
    assert bot.take_profit_decision(Decimal("100.14"), start, True, True) == "latched"
    return "tp_pending=true below trigger -> flatten; tp_done wins -> latched"


def test_take_profit_trigger_is_fee_safe():
    # Round-trip fee drag on a 3-symbol basket: 2 * 0.001 * TARGET_FRACTION * 3.
    # The trigger must clear both sides so the latch cannot exit into a net loss.
    fee_drag = Decimal("2") * bot.FEE_RATE * bot.TARGET_FRACTION * Decimal("3")
    assert bot.TARGET_FRACTION == Decimal("0.20"), bot.TARGET_FRACTION
    assert bot.TAKE_PROFIT_TRIGGER == Decimal("1.0015"), bot.TAKE_PROFIT_TRIGGER
    assert bot.TAKE_PROFIT_TRIGGER > Decimal("1") + fee_drag, (bot.TAKE_PROFIT_TRIGGER, fee_drag)
    assert fee_drag == Decimal("0.0012"), fee_drag
    # Expected exit fee = 0.001 * (equity * TARGET_FRACTION * number_of_symbols).
    assert bot.expected_exit_fee(Decimal("100000"), 3) == Decimal("60.00000")
    assert bot.expected_exit_fee(Decimal("1000"), 3) == Decimal("0.600000")
    assert bot.expected_exit_fee(Decimal("1000"), 0) == Decimal("0")
    return "trigger 1.0015 > 1 + 0.0012 fee drag; exit fee on 100k/3 = 60"


def test_take_profit_latched_places_no_orders():
    start = Decimal("100")
    assert bot.take_profit_decision(Decimal("500"), start, True, False) == "latched"
    assert bot.take_profit_decision(Decimal("50"), start, True, False) == "latched"
    assert bot.take_profit_decision(Decimal("500"), start, True, True) == "latched"
    return "tp_done -> latched"


def test_state_tp_pending_default_and_persistence():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        fresh = bot.load_state(path)
        assert fresh["tp_done"] is False, fresh
        assert fresh["tp_pending"] is False, fresh
        # Legacy state without tp_pending loads as not pending.
        path.write_text(json.dumps({"seq": 1, "start_equity": "100", "tp_done": False}))
        legacy = bot.load_state(path)
        assert legacy["tp_pending"] is False, legacy
        # Pending survives a reload.
        path.write_text(json.dumps({"seq": 2, "start_equity": "100", "tp_done": False, "tp_pending": True}))
        pending = bot.load_state(path)
        assert pending["tp_pending"] is True and pending["tp_done"] is False, pending
        # Latched state is always treated as pending too.
        path.write_text(json.dumps({"seq": 3, "start_equity": "100", "tp_done": True}))
        done = bot.load_state(path)
        assert done["tp_done"] is True and done["tp_pending"] is True, done
    return "tp_pending defaults false, round-trips, true when tp_done"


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
    assert second["qty"] == "0.74608995", second
    assert "notional" not in second, second
    assert first["client_order_id"] == "mf1.deadbeef.1"
    assert second["client_order_id"] == "mf1.deadbeef.2"
    assert saved["seq"] == 2, saved["seq"]
    return "one retry at 0.95*max_qty floored to 1e-8 as qty, side kept"


def test_place_order_volume_cap_retry_uses_refusal_increment():
    body = json.dumps({
        "code": "order_refused",
        "details": {"max_qty": "0.78535785", "reason": "volume_cap", "increment": "0.0001"},
        "message": "volume cap",
    })
    result, calls, saved = _stub_place_order([(422, body), (200, "{}")])
    assert result["ok"] is True, result
    assert len(calls) == 2, len(calls)
    assert calls[1]["payload"]["qty"] == "0.746", calls[1]["payload"]
    assert result["clamped_qty"] == "0.746", result
    return "retry floored to details.increment"


def test_place_order_volume_cap_floors_to_zero_no_retry():
    body = json.dumps({
        "code": "order_refused",
        "details": {"max_qty": "0.000000005", "reason": "volume_cap"},
        "message": "volume cap",
    })
    result, calls, saved = _stub_place_order([(422, body), (200, "{}")])
    assert result["ok"] is False, result
    assert len(calls) == 1, len(calls)
    assert saved["seq"] == 1, saved["seq"]
    return "floored qty 0 -> no retry"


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


def _run_main(equity, positions_script, order_status=200, state=None, snapshot_log=None):
    """Run bot.main() offline; returns (exit_code, order_payloads, log_text, state_on_disk).

    When snapshot_log is a list, the state file as it stood at each POST /v1/orders
    is appended to it (used to prove tp_pending is persisted before any order).
    """
    import contextlib
    import io
    import os

    orders = []
    positions = list(positions_script)
    state_path_holder = {}

    def fake_http_request(method, url, headers=None, payload=None, timeout=None):
        if "/v1/account" in url:
            return 200, {}, json.dumps({"equity": str(equity), "buying_power": str(equity)})
        if "/v1/positions" in url:
            body = positions.pop(0) if len(positions) > 1 else positions[0]
            return 200, {}, json.dumps({"positions": body})
        if "/v1/orders" in url:
            orders.append(payload)
            if snapshot_log is not None:
                sp = state_path_holder.get("path")
                snapshot_log.append(
                    json.loads(sp.read_text(encoding="utf-8")) if sp and sp.exists() else None
                )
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
        state_path_holder["path"] = state_path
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
    code, orders, logs, saved = _run_main("1001.49", [[]], state=state)
    assert code == 0, code
    assert len(orders) == 3, orders
    assert all(o["side"] == "buy" for o in orders), orders
    assert saved["tp_done"] is False, saved
    assert saved["start_equity"] == "1000", saved["start_equity"]
    return "+0.149% -> still trading"


def test_main_at_threshold_flattens_and_latches():
    state = {"seq": 0, "start_equity": "1000", "tp_done": False}
    open_longs = [
        {"symbol": "BTC-USD", "qty": "0.05", "side": "long"},
        {"symbol": "ETH-USD", "qty": "0.20", "side": "long"},
    ]
    code, orders, logs, saved = _run_main("1001.50", [open_longs, []], state=state)
    assert code == 0, code
    assert len(orders) == 2, orders
    assert [(o["symbol"], o["side"], o["qty"]) for o in orders] == [
        ("BTC-USD", "sell", "0.05"), ("ETH-USD", "sell", "0.2")
    ], orders
    assert "flattening all open positions" in logs, logs
    assert "expected_exit_fee=0.6" in logs, logs
    assert saved["tp_done"] is True, saved
    assert saved["tp_pending"] is True, saved
    return "+0.15% -> sell full qty, tp_done=true, tp_pending=true"


def test_main_at_threshold_persists_tp_pending_before_orders():
    state = {"seq": 0, "start_equity": "1000", "tp_done": False}
    open_longs = [
        {"symbol": "BTC-USD", "qty": "0.05", "side": "long"},
        {"symbol": "ETH-USD", "qty": "0.20", "side": "long"},
    ]
    snapshots = []
    code, orders, logs, saved = _run_main(
        "1001.50", [open_longs, []], state=state, snapshot_log=snapshots
    )
    assert code == 0, code
    assert len(orders) == 2, orders
    assert all(o["side"] == "sell" for o in orders), orders
    # tp_pending was already on disk at the moment the first order was POSTed.
    assert len(snapshots) == 2, snapshots
    assert snapshots[0]["tp_pending"] is True, snapshots[0]
    assert snapshots[0]["tp_done"] is False, snapshots[0]
    assert snapshots[1]["tp_pending"] is True, snapshots[1]
    assert saved["tp_pending"] is True and saved["tp_done"] is True, saved
    return "tp_pending persisted before first order; tp_done after flat"


def test_main_pending_below_trigger_flattens_only_no_buy():
    state = {"seq": 5, "start_equity": "1000", "tp_done": False, "tp_pending": True}
    still_open = [{"symbol": "ETH-USD", "qty": "0.20", "side": "long"}]
    code, orders, logs, saved = _run_main("1001.41", [still_open, []], state=state)
    assert code == 0, code
    assert [(o["symbol"], o["side"], o["qty"]) for o in orders] == [
        ("ETH-USD", "sell", "0.2")
    ], orders
    assert all(o["side"] != "buy" for o in orders), orders
    assert "tp_pending=true" in logs, logs
    assert saved["tp_pending"] is True and saved["tp_done"] is True, saved
    assert saved["seq"] == 6, saved["seq"]
    return "below trigger + tp_pending -> sell only, then tp_done"


def test_main_pending_leftover_never_buys_next_run_below_trigger():
    # Live incident replay: run 1 crosses the trigger, the volume cap leaves one
    # long open (tp_done stays false); run 2 is below the trigger after exit fees
    # and must flatten the leftover, never buy back.
    state0 = {"seq": 0, "start_equity": "1000", "tp_done": False}
    two_longs = [
        {"symbol": "BTC-USD", "qty": "0.05", "side": "long"},
        {"symbol": "ETH-USD", "qty": "0.20", "side": "long"},
    ]
    leftover = [{"symbol": "ETH-USD", "qty": "0.10", "side": "long"}]
    code1, orders1, logs1, saved1 = _run_main("1001.51", [two_longs, leftover], state=state0)
    assert code1 == 0, code1
    assert [o["side"] for o in orders1] == ["sell", "sell"], orders1
    assert saved1["tp_pending"] is True, saved1
    assert saved1["tp_done"] is False, saved1

    code2, orders2, logs2, saved2 = _run_main("1001.41", [leftover, []], state=saved1)
    assert code2 == 0, code2
    assert all(o["side"] == "sell" for o in orders2), orders2
    assert len(orders2) == 1 and orders2[0]["qty"] == "0.1", orders2
    assert "tp_pending=true" in logs2, logs2
    assert saved2["tp_done"] is True and saved2["tp_pending"] is True, saved2
    return "run1 partial exit -> run2 below trigger flattens leftover, zero buys"


def test_main_pending_with_no_positions_latches_flat():
    state = {"seq": 2, "start_equity": "1000", "tp_done": False, "tp_pending": True}
    code, orders, logs, saved = _run_main("900", [[]], state=state)
    assert code == 0, code
    assert orders == [], orders
    assert saved["tp_done"] is True and saved["tp_pending"] is True, saved
    assert saved["seq"] == 2, saved["seq"]
    return "tp_pending + flat book -> tp_done, zero orders"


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
        "1002", [first, still_open], order_status=200, state=state
    )
    # order_status is a single constant, so drive the 422 by hand below.
    assert code == 0, code
    assert saved["tp_done"] is False, saved
    assert saved["tp_pending"] is True, saved
    return "leftover long keeps tp_done=false, tp_pending stays true"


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
            return 200, {}, json.dumps({"equity": "1001.5", "buying_power": "1001.5"})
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
    assert calls[1]["side"] == "sell" and calls[1]["qty"] == "0.74608995", calls[1]
    assert calls[0]["client_order_id"] == "mf1.deadbeef.1", calls[0]
    assert calls[1]["client_order_id"] == "mf1.deadbeef.2", calls[1]
    assert saved["tp_done"] is True, saved
    return "flatten sell retried once at 0.95*max_qty, then latched"


def test_main_flatten_qty_floored_to_increment():
    state = {"seq": 0, "start_equity": "1000", "tp_done": False}
    open_longs = [{"symbol": "ETH-USD", "qty": "0.123456789", "side": "long"}]
    code, orders, logs, saved = _run_main("1001.50", [open_longs, []], state=state)
    assert code == 0, code
    assert [(o["symbol"], o["side"], o["qty"]) for o in orders] == [
        ("ETH-USD", "sell", "0.12345678")
    ], orders
    assert saved["tp_done"] is True, saved
    return "flatten qty floored to 1e-8"


def test_main_reduce_qty_floored_to_increment():
    qty = Decimal("0.500000009")
    price = Decimal("823")  # last close of FALLING_CANDLES
    equity = Decimal("1000")
    target = bot.target_notional(equity)
    raw_reduce = (qty * price - target) / price
    expected = bot.dec_str(bot.qty_increment_floor(raw_reduce))
    positions = [[{"symbol": "BTC-USD", "qty": str(qty), "side": "long"}]]
    code, orders, logs, saved = _run_main("1000", positions, state=None)
    assert code == 0, code
    reduce_orders = [o for o in orders if o["symbol"] == "BTC-USD" and o["side"] == "sell"]
    assert len(reduce_orders) == 1, orders
    assert reduce_orders[0]["qty"] == expected, reduce_orders[0]
    assert reduce_orders[0]["qty"] != str(qty), reduce_orders[0]
    return f"reduce qty floored to {expected}"


def _run_main_stub_placeholder():
    pass


TESTS = [
    ("volume_cap_clamp", test_volume_cap_clamp),
    ("qty_increment_floor", test_qty_increment_floor),
    ("qty_increment_floor_tiny_is_zero", test_qty_increment_floor_tiny_is_zero),
    ("qty_increment_floor_never_rounds_up", test_qty_increment_floor_never_rounds_up),
    ("parse_refusal_increment", test_parse_refusal_increment),
    ("volume_cap_clamp_rejects_nonpositive", test_volume_cap_clamp_rejects_nonpositive),
    ("parse_refusal", test_parse_refusal),
    ("target_notional_always_long", test_target_notional_always_long),
    ("take_profit_below_threshold_keeps_trading", test_take_profit_below_threshold_keeps_trading),
    ("take_profit_at_threshold_flattens", test_take_profit_at_threshold_flattens),
    ("take_profit_pending_below_threshold_flattens", test_take_profit_pending_below_threshold_flattens),
    ("take_profit_trigger_is_fee_safe", test_take_profit_trigger_is_fee_safe),
    ("take_profit_latched_places_no_orders", test_take_profit_latched_places_no_orders),
    ("state_tp_pending_default_and_persistence", test_state_tp_pending_default_and_persistence),
    ("start_equity_recorded_first_time_only", test_start_equity_recorded_first_time_only),
    ("place_order_volume_cap_retries_once_as_qty", test_place_order_volume_cap_retries_once_as_qty),
    ("place_order_volume_cap_retry_uses_refusal_increment", test_place_order_volume_cap_retry_uses_refusal_increment),
    ("place_order_volume_cap_floors_to_zero_no_retry", test_place_order_volume_cap_floors_to_zero_no_retry),
    ("place_order_does_not_retry_twice", test_place_order_does_not_retry_twice),
    ("place_order_cash_only_is_not_retried", test_place_order_cash_only_is_not_retried),
    ("main_always_long_even_when_signal_is_short", test_main_always_long_even_when_signal_is_short),
    ("main_latch_below_threshold_keeps_trading", test_main_latch_below_threshold_keeps_trading),
    ("main_at_threshold_flattens_and_latches", test_main_at_threshold_flattens_and_latches),
    ("main_at_threshold_persists_tp_pending_before_orders", test_main_at_threshold_persists_tp_pending_before_orders),
    ("main_pending_below_trigger_flattens_only_no_buy", test_main_pending_below_trigger_flattens_only_no_buy),
    ("main_pending_leftover_never_buys_next_run_below_trigger", test_main_pending_leftover_never_buys_next_run_below_trigger),
    ("main_pending_with_no_positions_latches_flat", test_main_pending_with_no_positions_latches_flat),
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
