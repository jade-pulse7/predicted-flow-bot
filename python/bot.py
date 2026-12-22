#!/usr/bin/env python3
"""predicted.gg 24h crypto bot (paper trading, always-long basket).

One run = one pass over TRADE_SYMBOLS, then exit (meant to be run from cron).
Python 3.13, stdlib only.

The spot venue is cash-only (no shorting), so the bot never shorts and does
not let the moving-average direction size the position: while the take-profit
latch is open it is always long, targeting TARGET_FRACTION * equity in each
symbol. The 12/48 SMA is still computed and logged, as context only. Orders
above the venue's per-minute volume cap are retried once at 95% of the
reported max_qty, so the small permitted ticks accumulate the position across
runs. A take-profit latch flattens everything once equity reaches +0.15% over
the starting equity, and the bot then stays in cash and places no orders. The
latch is STICKY: as soon as the trigger is hit the run persists tp_pending=true
BEFORE sending any order, and while tp_pending is true the bot only flattens
(re-fetching positions and selling the full held qty each run) even if equity
dips back below the trigger because of exit fees; it never buys again. Once
every position qty is zero tp_done=true is set (tp_pending stays true) and the
bot places no further orders. The
trigger is set above the round-trip fee drag: predicted.gg charges 0.1% of
notional per fill, so exiting a basket sized TARGET_FRACTION * equity in each of
3 symbols costs about 0.001 * equity * 0.20 * 3 = +0.06% of equity. Latching at
+0.15% leaves roughly +0.09% after the exit fee instead of a losing day.

Env vars:
  CT_API_KEY          Bearer token for https://api.predicted.gg (required)
  RACE_COMMIT8        8 hex chars of the submitted commit (required)
  PREDICTED_API_URL   default https://api.predicted.gg
  STATE_FILE          JSON state path (default ./state.json)
  TRADE_SYMBOLS       default BTC-USD,ETH-USD,SOL-USD
  GUARD_AFTER_ISO     optional ISO-8601 UTC deadline; after it the run exits 0
                      without trading (used to stop at the race deadline)
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path

COINBASE_CANDLES_URL = (
    "https://api.exchange.coinbase.com/products/{symbol}/candles"
    "?granularity=300&limit=60"
)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
FAST_WINDOW = 12
SLOW_WINDOW = 48
MAX_CLOSES = 120
TARGET_FRACTION = Decimal("0.20")
TRADE_THRESHOLD_FRACTION = Decimal("0.10")
VOLUME_CAP_FRACTION = Decimal("0.95")
# predicted.gg charges 0.1% of notional per fill. With TARGET_FRACTION=0.20
# across 3 symbols the basket is ~60% of equity, so the exit fill alone costs
# ~0.001 * 0.20 * 3 = +0.06% of equity (~$60 on $100k). A 1.0005 trigger (+$50)
# would exit into a net loss, so latch at 1.0015 (+$150 on $100k) instead:
# ~+$150 - ~$60 exit fee = ~+$90 net.
TAKE_PROFIT_TRIGGER = Decimal("1.0015")
FEE_RATE = Decimal("0.001")  # per-side fee as a fraction of notional
QTY_INCREMENT = Decimal("0.00000001")
HTTP_TIMEOUT = 20


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def log(msg: str) -> None:
    print(f"{utc_now()} {msg}", flush=True)


def dec_str(value: Decimal) -> str:
    s = format(value, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def header_get(headers: dict, name: str):
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return value
    return None


def http_request(method: str, url: str, headers=None, payload=None, timeout=HTTP_TIMEOUT):
    """Return (status, headers_dict, body_text). status 0 = transport error."""
    data = None
    hdrs = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, dict(resp.headers.items()), body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        except Exception:
            body = ""
        hdrs_out = dict(exc.headers.items()) if exc.headers else {}
        return exc.code, hdrs_out, body
    except Exception as exc:  # transport / timeout
        return 0, {}, f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def default_state() -> dict:
    return {
        "seq": 0,
        "closes": {},
        "last_ts": {},
        "last_action": None,
        "short_rejected": False,
        "start_equity": None,
        "tp_done": False,
        "tp_pending": False,
    }


def load_state(path: Path) -> dict:
    state = default_state()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state["seq"] = int(raw.get("seq", 0) or 0)
                closes = raw.get("closes")
                if isinstance(closes, dict):
                    state["closes"] = closes
                last_ts = raw.get("last_ts")
                if isinstance(last_ts, dict):
                    state["last_ts"] = last_ts
                state["last_action"] = raw.get("last_action")
                state["short_rejected"] = bool(raw.get("short_rejected", False))
                state["start_equity"] = raw.get("start_equity")
                state["tp_done"] = bool(raw.get("tp_done", False))
                state["tp_pending"] = bool(raw.get("tp_pending", False)) or state["tp_done"]
            else:
                log(f"state: {path} is not a JSON object; starting fresh")
        except Exception as exc:
            log(f"state: failed to read {path}: {exc}; starting fresh")
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Pure strategy / order helpers
# --------------------------------------------------------------------------

def compute_signal(closes):
    if len(closes) < SLOW_WINDOW:
        return None
    fast = sum(closes[-FAST_WINDOW:]) / Decimal(FAST_WINDOW)
    slow = sum(closes[-SLOW_WINDOW:]) / Decimal(SLOW_WINDOW)
    if fast > slow:
        return "long"
    if fast < slow:
        return "short"
    return "flat"


def target_notional(equity: Decimal, tp_done: bool = False) -> Decimal:
    """Always-long target: TARGET_FRACTION * equity, regardless of MA direction.

    The venue is cash-only, so a bearish signal cannot be traded; the basket
    stays long until the take-profit latch is set, after which the target is 0
    and no orders are placed at all.
    """
    if tp_done:
        return Decimal("0")
    return equity * TARGET_FRACTION


def expected_exit_fee(equity: Decimal, number_of_symbols: int) -> Decimal:
    """Expected cost of flattening the basket at the 0.1%-per-side venue fee.

    Each symbol holds TARGET_FRACTION * equity of notional, and the exit fill
    is charged FEE_RATE (0.001) of that notional:
        exit fee = 0.001 * (equity * TARGET_FRACTION * number_of_symbols)
    e.g. $100k equity, 3 symbols -> 0.001 * (100000 * 0.20 * 3) = $60.
    """
    if number_of_symbols <= 0 or equity <= 0:
        return Decimal("0")
    return FEE_RATE * (equity * TARGET_FRACTION * Decimal(number_of_symbols))


def volume_cap_clamp(max_qty):
    """Qty to retry with after a volume_cap refusal: 0.95 * max_qty.

    Returns None when max_qty is missing, unparseable, or non-positive.
    """
    try:
        cap = Decimal(str(max_qty))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if cap <= 0:
        return None
    clamped = cap * VOLUME_CAP_FRACTION
    return clamped if clamped > 0 else None


def qty_increment_floor(qty, increment=QTY_INCREMENT) -> Decimal:
    """Floor qty DOWN to a multiple of increment (ROUND_DOWN); never rounds up.

    0 is returned when qty is non-positive, non-finite, unparseable, or below a
    single increment, so callers can skip sending an empty quantity order.
    """
    try:
        step = Decimal(str(increment))
        if not step.is_finite() or step <= 0:
            step = QTY_INCREMENT
    except (InvalidOperation, ValueError, TypeError):
        step = QTY_INCREMENT
    try:
        value = Decimal(str(qty))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")
    if not value.is_finite() or value <= 0:
        return Decimal("0")
    floored = (value / step).to_integral_value(rounding=ROUND_DOWN) * step
    return floored if floored > 0 else Decimal("0")


def parse_refusal_increment(body: str):
    """Extract details.increment as a positive Decimal from a refusal, else None."""
    try:
        data = json.loads(body)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    details = data.get("details")
    if not isinstance(details, dict):
        return None
    raw = details.get("increment")
    if raw is None:
        return None
    try:
        inc = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not inc.is_finite() or inc <= 0:
        return None
    return inc


def parse_refusal(body: str):
    """Extract (reason, max_qty) from a venue error body, or (None, None)."""
    try:
        data = json.loads(body)
    except Exception:
        return None, None
    if not isinstance(data, dict):
        return None, None
    details = data.get("details")
    if not isinstance(details, dict):
        return None, None
    return details.get("reason"), details.get("max_qty")


def take_profit_decision(
    equity: Decimal,
    start_equity,
    tp_done: bool,
    tp_pending: bool = False,
) -> str:
    """Return 'latched', 'flatten', or 'trade'.

    Pure function of (equity, start_equity, tp_done, tp_pending):
      * 'latched'  when tp_done is true (stay in cash, no orders at all);
      * 'flatten'  when tp_pending is true (an exit is already in progress, so
                   keep flattening even if equity fell back below the trigger)
                   or equity >= start_equity * TAKE_PROFIT_TRIGGER;
      * 'trade'    otherwise.
    """
    if tp_done:
        return "latched"
    if tp_pending:
        return "flatten"
    if start_equity is not None:
        try:
            start = Decimal(str(start_equity))
        except (InvalidOperation, ValueError, TypeError):
            start = None
        if start is not None and start > 0 and equity >= start * TAKE_PROFIT_TRIGGER:
            return "flatten"
    return "trade"


def ensure_start_equity(state: dict, equity: Decimal) -> Decimal:
    """Return the run-one starting equity, recording it in state the first time."""
    raw = state.get("start_equity")
    if raw is not None:
        try:
            start = Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            start = None
        if start is not None and start > 0:
            return start
    state["start_equity"] = dec_str(equity)
    return equity


# --------------------------------------------------------------------------
# Market data (Coinbase 5-minute candles, newest first in API response)
# --------------------------------------------------------------------------

def fetch_candles(symbol: str):
    url = COINBASE_CANDLES_URL.format(symbol=symbol)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    status, _, body = http_request("GET", url, headers=headers)
    if status != 200:
        log(f"{symbol}: candle fetch failed status={status} body={body[:200]}")
        return None
    try:
        rows = json.loads(body)
    except Exception as exc:
        log(f"{symbol}: candle JSON parse failed: {exc}")
        return None
    if not isinstance(rows, list) or not rows:
        log(f"{symbol}: empty candle response")
        return None
    parsed = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 5:
            continue
        try:
            ts = int(row[0])
            close = Decimal(str(row[4]))
        except (InvalidOperation, ValueError, TypeError):
            continue
        parsed.append((ts, close))
    if not parsed:
        log(f"{symbol}: no usable candles")
        return None
    parsed.sort(key=lambda item: item[0])
    return parsed


def update_closes(state: dict, symbol: str, candles) -> list:
    raw = state["closes"].get(symbol, [])
    closes = []
    if isinstance(raw, list):
        for value in raw[-MAX_CLOSES:]:
            try:
                closes.append(Decimal(str(value)))
            except (InvalidOperation, ValueError):
                continue
    try:
        last_ts = int(state["last_ts"].get(symbol, 0) or 0)
    except (TypeError, ValueError):
        last_ts = 0
    for ts, close in candles:
        if ts > last_ts:
            closes.append(close)
            last_ts = ts
    closes = closes[-MAX_CLOSES:]
    state["closes"][symbol] = [float(c) for c in closes]
    state["last_ts"][symbol] = last_ts
    return closes


# --------------------------------------------------------------------------
# predicted.gg API
# --------------------------------------------------------------------------

def api_headers(api_key: str) -> dict:
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }


def parse_equity(account):
    if not isinstance(account, dict):
        return None
    for key in ("equity", "portfolio_value", "account_value", "net_equity", "cash"):
        if account.get(key) is not None:
            try:
                return Decimal(str(account[key]))
            except (InvalidOperation, ValueError):
                continue
    return None


def _position_items(payload):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("positions", "data", "results", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _position_symbol(pos: dict):
    psym = (
        pos.get("symbol")
        or pos.get("product_id")
        or pos.get("instrument")
        or pos.get("market")
    )
    return None if psym is None else str(psym).upper()


def _position_qty(pos: dict):
    raw = pos.get("qty")
    if raw is None:
        raw = pos.get("quantity")
    if raw is None:
        raw = pos.get("net_qty")
    if raw is None:
        raw = pos.get("position", 0)
    try:
        qty = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    side = str(pos.get("side", pos.get("direction", ""))).lower()
    if side in ("short", "sell") and qty > 0:
        qty = -qty
    return qty


def position_qty_for_symbol(payload, symbol: str) -> Decimal:
    for pos in _position_items(payload):
        if not isinstance(pos, dict):
            continue
        if _position_symbol(pos) != symbol:
            continue
        qty = _position_qty(pos)
        return qty if qty is not None else Decimal("0")
    return Decimal("0")


def open_positions(payload):
    """List of (symbol, qty) for every open long position (qty > 0)."""
    out = []
    for pos in _position_items(payload):
        if not isinstance(pos, dict):
            continue
        sym = _position_symbol(pos)
        qty = _position_qty(pos)
        if sym and qty is not None and qty > 0:
            out.append((sym, qty))
    return out


def next_client_order_id(state: dict, state_path: Path, commit8: str) -> str:
    state["seq"] = int(state.get("seq", 0)) + 1
    save_state(state_path, state)
    return f"mf1.{commit8}.{state['seq']}"


def _submit_order(
    api_url: str,
    headers: dict,
    commit8: str,
    state: dict,
    state_path: Path,
    symbol: str,
    side: str,
    size_field: str,
    size_value: Decimal,
) -> dict:
    client_order_id = next_client_order_id(state, state_path, commit8)
    payload = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
        size_field: dec_str(Decimal(size_value)),
    }
    status, resp_headers, body = http_request(
        "POST", f"{api_url}/v1/orders", headers=headers, payload=payload
    )
    result = {"ok": False, "status": status, "client_order_id": client_order_id}
    if status in (200, 201, 202):
        log(f"{symbol}: order {side} {size_field}={payload[size_field]} id={client_order_id} ok status={status}")
        result["ok"] = True
    elif status == 429:
        retry_raw = header_get(resp_headers, "Retry-After")
        wait_s = 5.0
        if retry_raw is not None:
            try:
                wait_s = float(int(str(retry_raw).strip()))
            except (TypeError, ValueError):
                wait_s = 5.0
        wait_s = max(0.0, min(30.0, wait_s))
        log(f"{symbol}: order {client_order_id} rate limited (429); sleeping {wait_s:.1f}s then skipping symbol")
        result["rate_limited"] = True
        time.sleep(wait_s)
    else:
        log(f"{symbol}: order {side} {size_field}={payload[size_field]} id={client_order_id} failed status={status} body={body[:300]}")
    result["body"] = body
    state["last_action"] = {
        "ts": utc_now(),
        "symbol": symbol,
        "side": side,
        "size_field": size_field,
        "size": payload[size_field],
        "client_order_id": client_order_id,
        "status": status,
        "ok": result["ok"],
    }
    save_state(state_path, state)
    return result


def place_order(
    api_url: str,
    headers: dict,
    commit8: str,
    state: dict,
    state_path: Path,
    symbol: str,
    side: str,
    size_field: str,
    size_value: Decimal,
) -> dict:
    result = _submit_order(
        api_url, headers, commit8, state, state_path,
        symbol, side, size_field, size_value,
    )
    body = result.pop("body", "") or ""
    if result["ok"] or result["status"] != 422:
        return result
    reason, max_qty = parse_refusal(body)
    if reason != "volume_cap":
        return result
    clamped = volume_cap_clamp(max_qty)
    if clamped is None:
        log(f"{symbol}: volume_cap refusal without a positive max_qty (max_qty={max_qty!r}); not retrying")
        return result
    increment = parse_refusal_increment(body) or QTY_INCREMENT
    retry_qty = qty_increment_floor(clamped, increment)
    if retry_qty <= 0:
        log(
            f"{symbol}: volume_cap clamp qty={dec_str(clamped)} floors to 0 at "
            f"increment={dec_str(increment)}; not retrying"
        )
        return result
    log(
        f"{symbol}: volume_cap refusal on {result['client_order_id']} "
        f"(max_qty={max_qty}); clamping order to qty={dec_str(retry_qty)} "
        f"(0.95*max_qty floored to increment={dec_str(increment)}) "
        f"side={side} and retrying once"
    )
    retry = _submit_order(
        api_url, headers, commit8, state, state_path,
        symbol, side, "qty", retry_qty,
    )
    retry.pop("body", None)
    retry["volume_cap_clamped"] = True
    retry["max_qty"] = str(max_qty)
    retry["clamped_qty"] = dec_str(retry_qty)
    return retry


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> int:
    guard_after = os.environ.get("GUARD_AFTER_ISO", "").strip()
    if guard_after:
        try:
            deadline = datetime.fromisoformat(guard_after.replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
        except ValueError:
            log(f"warning: GUARD_AFTER_ISO={guard_after!r} is not a valid ISO timestamp; ignoring guard")
        else:
            if datetime.now(timezone.utc) > deadline:
                log(f"guard: current UTC time is after GUARD_AFTER_ISO={guard_after}; exiting without trading")
                return 0

    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    api_url = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").strip().rstrip("/")
    state_file = Path(os.environ.get("STATE_FILE", "state.json"))
    symbols_raw = os.environ.get("TRADE_SYMBOLS", "BTC-USD,ETH-USD,SOL-USD")
    symbols = [s.strip().upper() for s in symbols_raw.split(",") if s.strip()]

    if not api_key:
        log("error: CT_API_KEY is not set")
        return 1
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        log("error: RACE_COMMIT8 must be exactly 8 hex characters")
        return 1
    if not symbols:
        log("error: TRADE_SYMBOLS is empty")
        return 1

    headers = api_headers(api_key)
    log(f"run start: commit8={commit8} symbols={','.join(symbols)} api={api_url}")

    status, _, body = http_request("GET", f"{api_url}/v1/account", headers=headers)
    if status != 200:
        log(f"account: GET /v1/account failed status={status} body={body[:200]}")
        return 1
    try:
        account = json.loads(body)
    except Exception as exc:
        log(f"account: JSON parse failed: {exc}")
        return 1
    equity = parse_equity(account)
    if equity is None or equity <= 0:
        log(f"account: equity unavailable or non-positive (equity={equity})")
        return 1
    bp = account.get("buying_power") if isinstance(account, dict) else None
    log(f"account: equity={dec_str(equity)} buying_power={bp}")

    state = load_state(state_file)
    start_equity = ensure_start_equity(state, equity)
    save_state(state_file, state)
    tp_done = bool(state.get("tp_done", False))
    tp_pending = bool(state.get("tp_pending", False))
    log(
        f"take-profit: start_equity={dec_str(start_equity)} equity={dec_str(equity)} "
        f"tp_done={tp_done} tp_pending={tp_pending}"
    )

    tp_action = take_profit_decision(equity, start_equity, tp_done, tp_pending)
    if tp_action == "latched":
        log("take-profit: latch already set (tp_done=true); staying in cash, no orders placed")
        return 0
    if tp_action == "flatten":
        if not tp_pending:
            trigger = start_equity * TAKE_PROFIT_TRIGGER
            exit_fee = expected_exit_fee(start_equity, len(symbols))
            log(
                f"take-profit: equity={dec_str(equity)} >= trigger={dec_str(trigger)} "
                f"expected_exit_fee={dec_str(exit_fee)}; flattening all open positions"
            )
        else:
            log(
                f"take-profit: tp_pending=true; flatten-only mode at equity={dec_str(equity)} "
                f"(below or above trigger does not matter, no buys until flat)"
            )
        # Sticky latch: persist tp_pending BEFORE sending any order, so a partial
        # (volume-capped) exit or a lower equity next run can never buy back in.
        state["tp_pending"] = True
        save_state(state_file, state)
        status, _, body = http_request("GET", f"{api_url}/v1/positions", headers=headers)
        if status != 200:
            log(f"take-profit: GET /v1/positions failed status={status} body={body[:200]}; tp_pending stays true, next run retries")
            return 1
        try:
            positions_payload = json.loads(body)
        except Exception as exc:
            log(f"take-profit: positions JSON parse failed: {exc}; tp_pending stays true, next run retries")
            return 1
        positions = open_positions(positions_payload)
        if not positions:
            state["tp_done"] = True
            state["tp_pending"] = True
            save_state(state_file, state)
            log("take-profit: no open longs to flatten; tp_done=true; staying in cash")
            return 0
        all_ok = True
        for pos_symbol, pos_qty in positions:
            sell_qty = qty_increment_floor(pos_qty)
            if sell_qty <= 0:
                all_ok = False
                log(f"take-profit: flatten sell skipped for {pos_symbol} qty={dec_str(pos_qty)} floors to 0")
                continue
            res = place_order(
                api_url, headers, commit8, state, state_file, pos_symbol,
                "sell", "qty", sell_qty,
            )
            if not res.get("ok"):
                all_ok = False
                log(f"take-profit: flatten sell failed for {pos_symbol} qty={dec_str(sell_qty)} status={res.get('status')}")
        if not all_ok:
            log("take-profit: at least one flatten order failed; tp_pending stays true and tp_done stays false so the next run retries the exit")
            return 1
        # A volume-capped sell only moves 0.95 * max_qty, so confirm the book is
        # really flat before latching; otherwise the next run keeps flattening.
        remaining = None
        status, _, body = http_request("GET", f"{api_url}/v1/positions", headers=headers)
        if status == 200:
            try:
                remaining = open_positions(json.loads(body))
            except Exception as exc:
                log(f"take-profit: post-flatten positions parse failed: {exc}")
        if remaining is None:
            log("take-profit: post-flatten positions unavailable; tp_pending stays true and tp_done stays false, next run retries the exit")
            return 0
        if remaining:
            log(
                f"take-profit: {len(remaining)} long(s) still open after the flatten orders "
                f"(volume cap can split an exit); tp_pending stays true so the next run "
                f"keeps flattening and never buys"
            )
            return 0
        state["tp_done"] = True
        state["tp_pending"] = True
        save_state(state_file, state)
        log(f"take-profit: flattened {len(positions)} position(s); tp_done=true; staying in cash")
        return 0

    threshold = equity * TRADE_THRESHOLD_FRACTION

    for symbol in symbols:
        candles = fetch_candles(symbol)
        if candles is None:
            continue
        closes = update_closes(state, symbol, candles)
        save_state(state_file, state)
        if len(closes) < SLOW_WINDOW:
            log(f"{symbol}: insufficient history ({len(closes)}/{SLOW_WINDOW} closes); skipping")
            continue

        signal = compute_signal(closes)
        price = closes[-1]
        if price <= 0:
            log(f"{symbol}: invalid last price {price}; skipping")
            continue

        status, _, body = http_request("GET", f"{api_url}/v1/positions", headers=headers)
        if status != 200:
            log(f"{symbol}: GET /v1/positions failed status={status} body={body[:200]}; skipping")
            continue
        try:
            positions_payload = json.loads(body)
        except Exception as exc:
            log(f"{symbol}: positions JSON parse failed: {exc}; skipping")
            continue
        qty = position_qty_for_symbol(positions_payload, symbol)
        current_notional = qty * price
        # Always-long: the MA direction is logged for context but never sizes
        # the order, because the venue is cash-only and cannot take shorts.
        target = target_notional(equity)

        log(
            f"{symbol}: signal={signal} (context only) price={dec_str(price)} "
            f"qty={dec_str(qty)} current_notional={dec_str(current_notional)} "
            f"target={dec_str(target)}"
        )

        diff = target - current_notional
        if abs(diff) <= threshold:
            log(f"{symbol}: within threshold ({dec_str(threshold)}); holding")
            continue

        if diff > 0:
            place_order(
                api_url, headers, commit8, state, state_file, symbol,
                "buy", "notional", diff,
            )
        else:
            raw_reduce_qty = min(qty, (current_notional - target) / price) if qty > 0 else Decimal("0")
            reduce_qty = qty_increment_floor(raw_reduce_qty)
            if reduce_qty <= 0:
                log(f"{symbol}: no held qty to reduce; holding")
                continue
            place_order(
                api_url, headers, commit8, state, state_file, symbol,
                "sell", "qty", reduce_qty,
            )

    log("run complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
