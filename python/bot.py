#!/usr/bin/env python3
"""predicted.gg 24h crypto momentum bot (paper trading).

One run = one pass over TRADE_SYMBOLS, then exit (meant to be run from cron).
Python 3.13, stdlib only.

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
from decimal import Decimal, InvalidOperation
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


def position_qty_for_symbol(payload, symbol: str) -> Decimal:
    items = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("positions", "data", "results", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                items = value
                break
    for pos in items:
        if not isinstance(pos, dict):
            continue
        psym = (
            pos.get("symbol")
            or pos.get("product_id")
            or pos.get("instrument")
            or pos.get("market")
        )
        if str(psym).upper() != symbol:
            continue
        raw = pos.get("qty")
        if raw is None:
            raw = pos.get("quantity")
        if raw is None:
            raw = pos.get("net_qty")
        if raw is None:
            raw = pos.get("position", 0)
        try:
            qty = Decimal(str(raw))
        except (InvalidOperation, ValueError):
            continue
        side = str(pos.get("side", pos.get("direction", ""))).lower()
        if side in ("short", "sell") and qty > 0:
            qty = -qty
        return qty
    return Decimal("0")


def next_client_order_id(state: dict, state_path: Path, commit8: str) -> str:
    state["seq"] = int(state.get("seq", 0)) + 1
    save_state(state_path, state)
    return f"mf1.{commit8}.{state['seq']}"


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
    opens_short: bool = False,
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
    elif status in (400, 403, 422) and opens_short:
        state["short_rejected"] = True
        log(f"{symbol}: venue rejected short order ({client_order_id}) status={status} body={body[:200]}; short_rejected flag set, staying long/flat only")
        result["short_rejected"] = True
    else:
        log(f"{symbol}: order {side} {size_field}={payload[size_field]} id={client_order_id} failed status={status} body={body[:300]}")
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
    sbp = account.get("short_buying_power") if isinstance(account, dict) else None
    log(f"account: equity={dec_str(equity)} buying_power={bp} short_buying_power={sbp}")

    state = load_state(state_file)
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
        if signal == "flat":
            log(f"{symbol}: fast==slow neutral signal; holding")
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

        short_rejected = bool(state.get("short_rejected", False))
        if signal == "long":
            target = equity * TARGET_FRACTION
        elif short_rejected:
            target = Decimal("0")
            log(f"{symbol}: short signal but short_rejected flag is set; staying long/flat")
        else:
            target = -(equity * TARGET_FRACTION)

        diff = target - current_notional
        log(
            f"{symbol}: signal={signal} price={dec_str(price)} qty={dec_str(qty)} "
            f"current_notional={dec_str(current_notional)} target={dec_str(target)}"
        )
        if abs(diff) <= threshold:
            log(f"{symbol}: within threshold ({dec_str(threshold)}); holding")
            continue

        if target > 0:
            if current_notional < target:
                place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "buy", "notional", diff,
                )
            else:
                reduce_qty = min(qty, (current_notional - target) / price) if qty > 0 else Decimal("0")
                if reduce_qty <= 0:
                    log(f"{symbol}: no held qty to reduce; holding")
                    continue
                place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "sell", "qty", reduce_qty,
                )
        elif target < 0:
            if current_notional > 0:
                # Close the long first, then open the short.
                res = place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "sell", "qty", qty,
                )
                if res.get("rate_limited") or not res.get("ok"):
                    continue
                place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "sell", "notional", abs(target), opens_short=True,
                )
            elif current_notional == 0:
                place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "sell", "notional", abs(target), opens_short=True,
                )
            elif abs(current_notional) < abs(target):
                place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "sell", "notional", abs(diff), opens_short=True,
                )
            else:
                reduce_qty = min(abs(qty), abs(diff) / price) if qty < 0 else Decimal("0")
                if reduce_qty <= 0:
                    log(f"{symbol}: no short qty to reduce; holding")
                    continue
                place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "buy", "qty", reduce_qty,
                )
        else:
            # target == 0 (short_rejected fallback): flatten any long
            if current_notional > 0 and qty > 0:
                place_order(
                    api_url, headers, commit8, state, state_file, symbol,
                    "sell", "qty", qty,
                )

    log("run complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
