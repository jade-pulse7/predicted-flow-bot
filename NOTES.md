# Notes — second-pass review (no trading-logic changes made)

## Test coverage added
`tests/test_bot.py` covers `compute_signal` only: 12/48 SMA crossover, `flat` when
fast == slow, `None` when fewer than 48 closes, and trailing-window slicing.
Not covered (would need network/state mocks): `update_closes`, order sizing,
`position_qty_for_symbol`, 429 handling.

## Observations (left as-is, python/bot.py untouched)
1. **Short-to-long flip can overshoot target size.** In `main()` the `target > 0` branch
   computes `diff = target - current_notional` and buys `notional=diff`. If the bot is
   currently net short (`current_notional < 0`), `diff` is larger than `target` by the
   short's notional, so the resulting position exceeds the 20% target (e.g. short
   -0.2*equity -> buy 0.4*equity -> long +0.2*equity is actually correct; but partial
   shorts / price drift between fetches can leave it off-target). Worth a dedicated
   close-then-open path mirroring the `target < 0` branch if precise sizing matters.
2. **`flat` means "hold", not "flatten".** On `signal == "flat"` the loop `continue`s
   at line ~409, so existing positions are kept indefinitely while fast == slow.
   Intentional per README ("always long or short"), but untested.
3. **`short_rejected` is permanent once set.** Any 400/403/422 on a short order latches
   the flag in state for all future runs with no retry/expiry; a transient 400 for an
   unrelated reason (e.g. bad notional on one symbol) would disable shorts permanently.
4. **`qty` sign convention in `position_qty_for_symbol`**: negative only when the venue
   supplies `side`/`direction`; if the API returns a signed `qty` with `side` omitted,
   the double-negation logic could be off. Needs a live payload sample to confirm.
5. `TARGET_FRACTION = 0.20` of *equity* per symbol across 3 symbols = up to 60% gross
   exposure; fine for paper trading, documented here for clarity.
