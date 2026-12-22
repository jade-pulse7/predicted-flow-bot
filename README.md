# predicted-crypto-race-01 — predicted-flow-bot

Entry for make.fun's **predicted-crypto-race-01**: a paper-trading crypto momentum bot that races a live
trading bot on predicted.gg for 24 hours. It trades BTC-USD, ETH-USD and SOL-USD on 5-minute Coinbase
candles using a 12/48 simple moving average crossover. The venue is a cash-only spot venue, so the bot is
long-only: it always keeps the take-profit latch open and targets +20% of equity per symbol across all
three symbols (the MA direction is logged as context only). It exits at a fee-aware, sticky take-profit
latch: when equity >= starting equity * 1.0015 (+0.15% of starting equity) it persists `tp_pending=true`
in state before sending any order, flattens every position (re-fetching and selling the full held qty on
each run while the per-minute volume cap splits the exit), and only sets `tp_done=true` once every
position qty is zero. While `tp_pending` is true the bot only flattens — never buys — regardless of
whether equity later dips back below the trigger because of exit fees, so it cannot buy back the
positions it just sold; with `tp_done` set it stays in cash and places no further orders. The trigger
clears the venue's
0.1%-per-side fill fee: the exit fill on a ~60% basket costs about 0.001 * (equity * 0.20 * 3) = +0.06% of
equity (~$60 on $100k), so latching at +0.15% (~$150 on $100k) leaves roughly +$90 after the exit fee.
Orders refused for exceeding the per-minute volume cap are retried once at 95% of the venue's
`details.max_qty`; every order it sends is tagged with a `mf1.<commit8>.<n>` client order id.

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/jade-pulse7/predicted-flow-bot/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/jade-pulse7/predicted-flow-bot/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-race-01)

## How to run

Sandbox entrypoint (offline, no network, stdlib only):

    python3 main.py

It copies `PREDICTED.json` from `MAKEFUN_BOT_DIR` (default `/bot`) into `MAKEFUN_OUTPUT_DIR`
(default `/output`), validating that the source exists and is valid UTF-8 JSON first. On success it prints
`copied <N> bytes: <src> -> <dst>`. Exit code 0 on success, 1 with a one-line error on stderr otherwise.

Live bot, one pass over the symbols per invocation (run it from cron), Python 3.13, stdlib only:

    CT_API_KEY=<predicted.gg bearer token> \
    RACE_COMMIT8=<8 hex chars of the submitted commit> \
    PREDICTED_API_URL=https://api.predicted.gg \
    STATE_FILE=/var/lib/predicted-flow-bot/state.json \
    TRADE_SYMBOLS=BTC-USD,ETH-USD,SOL-USD \
    GUARD_AFTER_ISO=2026-12-23T12:00:00Z \
    python3 python/bot.py

| Variable | Default | Meaning |
| --- | --- | --- |
| `CT_API_KEY` | — (required) | Bearer token for the predicted.gg API |
| `RACE_COMMIT8` | — (required) | 8 hex chars of the submitted commit, used in `client_order_id` |
| `PREDICTED_API_URL` | `https://api.predicted.gg` | API base URL |
| `STATE_FILE` | `state.json` | JSON state: bounded closes per symbol, monotonic `seq`, last action |
| `TRADE_SYMBOLS` | `BTC-USD,ETH-USD,SOL-USD` | Comma-separated symbols |
| `GUARD_AFTER_ISO` | unset | ISO-8601 UTC deadline; after it the run prints a line and exits 0 without trading |

Order ids are `mf1.<commit8>.<seq>`; `seq` is incremented and persisted before each POST so ids never
repeat. HTTP 429 is handled by sleeping `Retry-After` integer seconds (non-integer or missing values fall
back to 5s, capped at 30s) and skipping that symbol for the run.
A 422 refusal with `details.reason == "volume_cap"` and a positive `details.max_qty` is retried once as a
quantity order for `0.95 * max_qty` with the side unchanged; the retry is never repeated for that call.

## Tests

Two offline, deterministic suites using only the Python standard library:

    python3 tests/test_bot.py
    python3 tests/test_capt.py

`tests/test_bot.py` checks the moving-average signal rules (rising closes -> `long`, falling closes ->
`short`, perfectly flat closes -> neutral `flat`, fewer than `SLOW_WINDOW` (48) closes -> `None`, and
trailing 12/48 slicing). `tests/test_capt.py` checks the volume-cap clamp (`0.95 * max_qty`, rejects
non-positive values), the take-profit latch decision (below threshold keeps trading, at/above
`start_equity * 1.0015` flattens and latches, `tp_done` is latched, `tp_pending` below the trigger stays
flatten-only, `tp_pending` persists to state before the first order and `tp_done` is only set once the book
is flat), that the trigger is strictly above
the round-trip fee drag `1 + 2 * 0.001 * TARGET_FRACTION * 3` with `expected_exit_fee` = `0.001 * (equity *
TARGET_FRACTION * number_of_symbols)`, long-only target sizing, and the single volume-cap retry via a stubbed
HTTP layer. Each prints one `PASS n/n tests: ...` line and exits non-zero on failure.

Paper trading only. No real money.
