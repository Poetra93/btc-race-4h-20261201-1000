#!/usr/bin/env python3
"""BTC scalp bot for make.fun btc-race-4h-20261201-1000.

Speaks agent-fun/bars-replay/v1 over stdin/stdout: one JSON line per message,
one reply per batch. Python 3.13, standard library only, no network, no clock,
no files, no randomness -- every reply is a pure function of the bars seen.

Strategy (own design). The dev window's 1-minute bars are near-white-noise
with a slow drift, so short-horizon momentum chasing loses to the round-trip
cost. This bot therefore splits the job:
  * CORE: a slow dual-EMA trend filter with a wide hysteresis band. It holds
    the full cash while the trend is up, sits in cash while it is down, and
    only flips on a confirmed cross, so it rides the drift instead of
    churning. A wide stop-loss caps a crash (with a re-entry lock after it
    fires). No take-profit: the trend is the profit.
  * GRID: up to a few small ($100, the minimum) slices that trade each
    +-GRID_BPS move from the last traded price -- sell a slice on a rise,
    buy one back on a fall. While the trend is up the slices come off a full
    core position; while it is down they are small scalp longs. A $100 slice
    round trip costs ~15 bps (about $0.15), and the grid keeps the bot
    trading in either regime, which is what the 20-trade guardrail counts.
    The inventory cap bounds how far the grid can run against the trend.
  * Slice quantities are rounded UP so a slice is never worth a unit below
    the $100 minimum (a truncated slice is rejected as below_min_notional).
    Activity counters update only when a fill arrives, so a rejected order
    can never desync them from the real position. Core trades are tracked
    explicitly (core_long), so a single activity slice can never trigger one,
    and a core trade resets the activity state. At most one order per reply.
"""

import json
import sys

SYMBOL = "CBBTC"
BPS = 10_000

# --- strategy parameters (tuned on the kit's published dev window) ---
EMA_FAST = 20         # core fast EMA span, in bars
EMA_SLOW = 48         # core slow EMA span, in bars
BAND_BPS = 20         # hysteresis band around the EMA cross, in bps
CORE_SL_BPS = 150     # core stop-loss vs cost basis, in bps
SLICE_NOTIONAL = 100_000_000   # grid slice size, in quote units ($100)
MAX_SLICES = 4        # grid slices outstanding at once
GRID_BPS = 12         # grid step: trade each +-12 bps move from last trade
BUY_FRAC_BPS = 9900   # core buy spends 99% of cash, keeping a fee buffer
MAX_SLIP_BPS = 200    # max slippage allowed on any fill (2%)


def value_quote(qty, price, qty_scale, price_scale, quote_scale):
    """Quote units qty is worth at price (truncated), the protocol's value()."""
    return qty * price * (10 ** quote_scale) // (10 ** (qty_scale + price_scale))


def ema_step(ema, close, span):
    """One integer EMA step: ema += (close - ema) * 2 // (span + 1)."""
    return ema + (close - ema) * 2 // (span + 1)


class Bot:
    def __init__(self, hello, **over):
        self.hello = hello
        self.sym = next(s for s in hello["symbols"] if s["symbol"] == SYMBOL)
        self.price_scale = self.sym["price_scale"]
        self.qty_scale = self.sym["qty_scale"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = hello.get("warmup_bars", 0)
        # strategy parameters (overridable for local tuning; defaults are the entry's)
        self.ema_fast_span = over.get("ema_fast", EMA_FAST)
        self.ema_slow_span = over.get("ema_slow", EMA_SLOW)
        self.band_bps = over.get("band_bps", BAND_BPS)
        self.core_sl_bps = over.get("core_sl_bps", CORE_SL_BPS)
        self.slice_notional = over.get("slice_notional", SLICE_NOTIONAL)
        self.max_slices = over.get("max_slices", MAX_SLICES)
        self.grid_bps = over.get("grid_bps", GRID_BPS)
        self.closes = []          # CBBTC closes, oldest first
        self.ema_fast = None
        self.ema_slow = None
        self.target = 0           # core target: 1 = long, 0 = flat
        self.core_long = False    # the core position is held
        self.slices_out = 0       # grid slices sold off a long core
        self.scalp_n = 0          # grid scalp slices held long
        self.grid_ref = None      # close at the last grid trade
        self.pending = {}         # client_id -> (counter, delta), until filled
        self.sl_until_seq = -10 ** 9
        self.next_id = 1

    def _cid(self, kind):
        cid = "%s%d" % (kind, self.next_id)
        self.next_id += 1
        return cid

    def _slice_qty(self, close):
        """Quantity worth one slice at `close`, rounded UP so its value is
        never a unit below the slice notional (else below_min_notional)."""
        num = self.slice_notional * (10 ** (self.qty_scale + self.price_scale))
        den = close * (10 ** self.quote_scale)
        return -(-num // den)

    def _buy(self, notional, kind="c"):
        cid = self._cid(kind)
        return [{"side": "buy", "client_id": cid,
                 "symbol": SYMBOL, "notional_quote_units": str(notional),
                 "max_slippage_bps": MAX_SLIP_BPS}]

    def _sell_qty(self, qty, kind="c"):
        cid = self._cid(kind)
        return [{"side": "sell", "client_id": cid,
                 "symbol": SYMBOL, "qty": str(qty),
                 "max_slippage_bps": MAX_SLIP_BPS}]

    def _apply_fills(self, fills):
        """Fold the previous batch's fills into the activity counters: a
        counter moves only when its order actually filled."""
        for fl in fills or []:
            cid = fl.get("client_id")
            if cid in self.pending and fl.get("status") == "filled":
                counter, delta = self.pending[cid]
                if counter == "out":
                    self.slices_out += delta
                else:
                    self.scalp_n += delta
            if cid in self.pending:
                del self.pending[cid]

    def decide(self, batch):
        """Return the orders for this batch (a list, usually 0 or 1)."""
        seq = batch["seq"]
        if seq < self.warmup_bars:
            return []
        self._apply_fills(batch.get("fills"))
        for bar in batch["bars"]:
            if bar.get("symbol", SYMBOL) != SYMBOL:
                continue
            close = int(bar["c"])
            self.closes.append(close)
            if self.ema_fast is None:
                self.ema_fast = close
                self.ema_slow = close
                self.grid_ref = close
            else:
                self.ema_fast = ema_step(self.ema_fast, close, self.ema_fast_span)
                self.ema_slow = ema_step(self.ema_slow, close, self.ema_slow_span)
        if not self.closes:
            return []
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        positions = [p for p in account["positions"] if p["symbol"] == SYMBOL]
        held = positions[0] if positions else None
        qty = int(held["qty"]) if held is not None else 0
        cost = int(held["cost_quote_units"]) if held is not None else 0
        close = self.closes[-1]
        pos_value = value_quote(qty, close, self.qty_scale,
                                self.price_scale, self.quote_scale) if qty else 0

        # Reconcile: if the core position is gone, it is not held.
        if self.core_long and pos_value < self.slice_notional:
            self.core_long = False
            self.slices_out = 0

        # --- core trend target, with hysteresis; SL lock blocks re-entry ---
        if len(self.closes) >= self.ema_slow_span:
            if self.target == 0:
                if seq >= self.sl_until_seq and \
                        self.ema_fast * BPS > self.ema_slow * (BPS + self.band_bps):
                    self.target = 1
            else:
                if self.ema_fast * BPS < self.ema_slow * (BPS - self.band_bps):
                    self.target = 0

        # --- core stop-loss: a crash exits everything, whatever the trend says ---
        if qty and cost > 0:
            pnl_bps = (pos_value - cost) * BPS // cost
            if pnl_bps <= -self.core_sl_bps:
                self.target = 0
                self.core_long = False
                self.slices_out = 0
                self.scalp_n = 0
                self.pending.clear()
                self.sl_until_seq = seq + 60
                return self._sell_qty(qty)

        # --- core moves (explicit state: a slice can never trigger one) ---
        if self.target == 1 and not self.core_long \
                and cash >= self.min_notional:
            notional = cash * BUY_FRAC_BPS // BPS
            if notional >= self.min_notional:
                self.core_long = True
                self.scalp_n = 0
                self.grid_ref = close
                return self._buy(notional)
        if self.target == 0 and self.core_long and qty > 0:
            self.core_long = False
            self.slices_out = 0
            self.scalp_n = 0
            self.grid_ref = close
            return self._sell_qty(qty)

        # --- grid: trade each +-GRID_BPS move from the last grid trade ---
        if self.grid_ref is None:
            return []
        move_bps = (close - self.grid_ref) * BPS // self.grid_ref
        if move_bps >= self.grid_bps:
            # rise: sell a slice (off the core, or a scalp long)
            if self.target == 1 and self.core_long \
                    and self.slices_out < self.max_slices \
                    and pos_value > (self.slices_out + 1) * self.slice_notional:
                sq = self._slice_qty(close)
                if 0 < sq < qty:
                    order = self._sell_qty(sq, "a")
                    self.pending[order[0]["client_id"]] = ("out", 1)
                    self.grid_ref = close
                    return order
            if self.target == 0 and self.scalp_n > 0 and qty > 0:
                sq = min(self._slice_qty(close), qty)
                if sq > 0:
                    order = self._sell_qty(sq, "a")
                    self.pending[order[0]["client_id"]] = ("scalp", -1)
                    self.grid_ref = close
                    return order
            self.grid_ref = close
        elif move_bps <= -self.grid_bps:
            # fall: buy a slice (back onto the core, or a scalp long)
            if self.target == 1 and self.core_long and self.slices_out > 0 \
                    and cash >= self.slice_notional:
                order = self._buy(self.slice_notional, "a")
                self.pending[order[0]["client_id"]] = ("out", -1)
                self.grid_ref = close
                return order
            if self.target == 0 and self.scalp_n < self.max_slices \
                    and cash >= self.slice_notional:
                order = self._buy(self.slice_notional, "a")
                self.pending[order[0]["client_id"]] = ("scalp", 1)
                self.grid_ref = close
                return order
            self.grid_ref = close
        return []


def main():
    bot = None
    inp = sys.stdin.buffer
    out = sys.stdout
    for raw in inp:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
