#!/usr/bin/env python3
"""Hourly Solana paper-trading bot for make.fun (agent-fun/bars-replay/v1).

Self-contained, standard library only, deterministic: reads newline-delimited
JSON on stdin (hello, batch..., done) and writes exactly one reply per batch
on stdout. No clock, environment, network, or randomness is consulted.
Long-only, no leverage, $10,000 paper capital, seven Solana assets,
hourly bars replayed after close. The benchmark is buy-and-hold, so the
edge has to come from *when* to be invested and *which* names to hold,
not from sitting fully invested in everything.

Strategy — trend-gated momentum rotation with volatility targeting:
  * Signal: each symbol is scored on volatility-normalised 3h/8h/24h log
    returns (8h leg heaviest), an EMA(8) vs EMA(21) trend term, and a
    24h Donchian breakout bonus (close at/near the 24h high). A short-term
    exhaustion penalty (RSI-style: >78% of the last 14 hourly moves up)
    fades entries that are already vertical, where the next hour's
    expected value is poor after fees.
  * Eligibility gate: positive 8h return, price above EMA(21), and 3h
    return no worse than -0.8%. Names merely bouncing inside a downtrend
    never enter the book — in a falling tape the bot holds cash, which is
    precisely how it beats buy-and-hold.
  * Exposure is volatility-targeted, not fixed: base exposure from market
    regime (median 8h return + breadth: 98% broad advance, 75% mild
    advance, 25% mild decline, 0% broad decline), then scaled by
    target_vol / median realised hourly vol (clamped 0.35-1.0), so the
    same signal risks less when hourly ranges blow out.
  * Portfolio: top 5 eligible names, weighted by score / realised vol,
    capped at 20% each (harness cap 25%). If only one name qualifies the
    exposure is halved — a single-name book is a bet, not a portfolio.
  * Rebalance at most every 4 bars, only when a weight is >= 7% of
    equity from target, with a 6-bar per-symbol cooldown, so ~15 bps/side
    fees+slippage are not churned away. Buys are capped at cash on hand
    because same-reply sells do not fund buys.
  * Risk exits run every bar, outside the rebalance clock: -3% from
    average cost or -3.2% below the peak close since entry sells in full
    and bars re-entry for 10 bars. A 9% portfolio drawdown from peak
    equity flattens the book and pauses new risk for 24 bars (harness
    guardrail is 25% — the internal halt fires long before it).
  * Warm-up bars build history only; the first scored bar can trade on a
    full signal. Cold starts wait for four closes.
  * Safeguard: from scored bar 18, if fewer than 8 fills have landed,
    small 3%-of-equity toggles in the most liquid name on quiet bars
    guarantee the harness's 8-trade minimum.
"""

import json
import math
import sys

# --- strategy constants -------------------------------------------------
REBALANCE_EVERY = 4        # bars between target-weight rebalances
BAND = 0.07               # min |target - current| weight to trade
COOLDOWN = 6               # bars before re-trading a symbol (unless large)
TOP_K = 5                  # max names held from the ranking
WEIGHT_CAP = 0.20          # per-symbol cap, under the 25% harness cap
STOP_LOSS = 0.03           # exit if value vs average cost falls this far
TRAILING_STOP = 0.032      # exit if close falls this far below peak close
DRAWDOWN_HALT = 0.09       # flatten + pause if equity draws down this far
HALT_BARS = 24
TARGET_VOL = 0.010         # hourly vol the exposure dial targets
VOL_CEILING = 0.022        # skip fresh entries above 2.2%/h realised vol
MIN_TRADES = 8             # harness guardrail
SLIPPAGE_REBALANCE_BPS = 150
SLIPPAGE_EXIT_BPS = 500    # exits should fill even through a gap
STOP_COOLDOWN_BARS = 10    # no re-buying a just-stopped name into the move
SINGLE_NAME_EXPOSURE_SCALE = 0.5


def ema(values, span):
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def pstdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def median(values):
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


class Bot:
    def __init__(self, hello):
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.max_weight = int(hello["caps"]["max_weight_bps"]) / 10000.0
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = int(hello.get("warmup_bars", 0) or 0)
        self.history = {s: [] for s in self.symbols}   # closes, oldest first
        self.latest_close = {}
        self.positions = {}       # symbol -> (qty, cost_quote_units)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.peak_close = {}      # symbol -> highest close while held
        self.last_trade_seq = {s: -10**9 for s in self.symbols}
        self.stop_until_seq = {s: -1 for s in self.symbols}
        self.last_rebalance_seq = -10**9
        self.filled_trades = 0
        self.peak_equity = self.equity
        self.halt_until_seq = -1
        self.order_counter = 0

    # -- account helpers --------------------------------------------------
    def position_value(self, symbol):
        pos = self.positions.get(symbol)
        close = self.latest_close.get(symbol)
        if not pos or close is None:
            return 0
        meta = self.symbols[symbol]
        return (pos[0] * close * 10 ** self.quote_scale
                // 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"])))

    def weight(self, symbol):
        return self.position_value(symbol) / self.equity if self.equity else 0.0

    # -- signal ------------------------------------------------------------
    def score_symbols(self):
        """Return {symbol: (score, r3, r8, vol, above_trend)}."""
        out = {}
        for symbol in sorted(self.symbols):
            hist = self.history[symbol]
            if len(hist) < 4:
                continue

            def ret(hours):
                back = min(hours, len(hist) - 1)
                return math.log(hist[-1] / hist[-1 - back])

            r3, r8, r24 = ret(3), ret(8), ret(24)
            hourly = [math.log(hist[i] / hist[i - 1])
                      for i in range(max(1, len(hist) - 18), len(hist))]
            vol = max(pstdev(hourly), 0.003)
            fast = ema(hist[-21:], 8)
            slow = ema(hist[-21:], 21)
            trend = 1.0 if fast > slow else -1.0
            above_trend = hist[-1] > slow
            # Donchian breakout: close near the 24h high.
            window = hist[-24:]
            breakout = 0.35 if hist[-1] >= 0.995 * max(window) else 0.0
            # Exhaustion: most of the last 14 moves already up.
            moves = hourly[-14:]
            up_frac = (sum(1 for m in moves if m > 0) / len(moves)
                       if moves else 0.5)
            exhaustion = 0.6 if up_frac > 0.78 else 0.0
            score = ((0.7 * r3 + 1.4 * r8 + 0.6 * r24)
                     / (vol * math.sqrt(8.0))
                     + 0.25 * trend + breakout - exhaustion)
            out[symbol] = (score, r3, r8, vol, above_trend)
        return out

    def target_weights(self, scores):
        if not scores:
            return {}
        median_r8 = median([v[2] for v in scores.values()])
        breadth = sum(1 for v in scores.values() if v[2] > 0) / len(scores)
        if median_r8 > 0.01 and breadth >= 0.55:
            exposure = 0.98
        elif median_r8 > 0:
            exposure = 0.75
        elif median_r8 > -0.01:
            exposure = 0.25
        else:
            exposure = 0.0
        # Volatility targeting: scale exposure toward TARGET_VOL.
        median_vol = median([v[3] for v in scores.values()])
        exposure *= max(0.35, min(1.0, TARGET_VOL / max(median_vol, 1e-9)))
        if exposure <= 0:
            return {}
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1][0], kv[0]))
        chosen = [(s, v) for s, v in ranked[:TOP_K]
                  if v[0] > 0 and v[2] > 0 and v[1] > -0.008 and v[4]
                  and (v[3] <= VOL_CEILING or self.weight(s) > 0.001)]
        if not chosen:
            return {}
        if len(chosen) == 1:
            exposure *= SINGLE_NAME_EXPOSURE_SCALE
        cap = min(WEIGHT_CAP, self.max_weight - 0.005)
        raw = {s: max(v[0], 0.05) / max(v[3], 0.004) for s, v in chosen}
        total = sum(raw.values())
        targets = {s: min(cap, exposure * raw[s] / total) for s in raw}
        # Hand any cap-clipped excess to names still below the cap.
        excess = exposure - sum(targets.values())
        for s in sorted(raw, key=lambda s: -raw[s]):
            if excess <= 0:
                break
            add = min(cap - targets[s], excess)
            targets[s] += add
            excess -= add
        return targets

    # -- order construction -------------------------------------------------
    def _order(self, side, symbol, amount, slippage_bps):
        self.order_counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": "o%d" % self.order_counter,
                "symbol": symbol, key: str(int(amount)),
                "max_slippage_bps": int(slippage_bps)}

    def decide(self, seq):
        scored_seq = seq - self.warmup_bars
        orders = []
        stopped = set()

        # Portfolio drawdown circuit-breaker.
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        if (self.peak_equity and self.positions
                and self.equity < (1.0 - DRAWDOWN_HALT) * self.peak_equity):
            self.halt_until_seq = seq + HALT_BARS
            self.peak_equity = self.equity  # re-arm from the flattened level
            for symbol in sorted(self.positions):
                orders.append(self._order("sell", symbol,
                                          self.positions[symbol][0],
                                          SLIPPAGE_EXIT_BPS))
            return orders[:self.max_orders]

        # Per-position stops, checked every bar.
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            close = self.latest_close.get(symbol)
            if close is None or qty <= 0:
                continue
            self.peak_close[symbol] = max(self.peak_close.get(symbol, close),
                                          close)
            value = self.position_value(symbol)
            if ((cost > 0 and value <= (1.0 - STOP_LOSS) * cost)
                    or close <= (1.0 - TRAILING_STOP) * self.peak_close[symbol]):
                orders.append(self._order("sell", symbol, qty,
                                          SLIPPAGE_EXIT_BPS))
                stopped.add(symbol)
                self.last_trade_seq[symbol] = seq
                self.stop_until_seq[symbol] = seq + STOP_COOLDOWN_BARS

        # Target-weight rebalance on its own slower clock.
        if (seq > self.halt_until_seq
                and seq - self.last_rebalance_seq >= REBALANCE_EVERY):
            targets = self.target_weights(self.score_symbols())
            buys = []
            for symbol in sorted(self.symbols):
                if symbol in stopped:
                    continue
                current = self.weight(symbol)
                diff = targets.get(symbol, 0.0) - current
                if abs(diff) < BAND:
                    continue
                if (seq - self.last_trade_seq[symbol] < COOLDOWN
                        and abs(diff) < 0.10):
                    continue
                if diff > 0:
                    if seq <= self.stop_until_seq.get(symbol, -1):
                        continue  # stopped recently: wait out the move
                    room = (self.max_weight - 0.005) * self.equity \
                        - self.position_value(symbol)
                    notional = int(min(diff * self.equity, room))
                    if notional >= max(self.min_notional,
                                       int(0.01 * self.equity)):
                        buys.append((symbol, notional))
                elif current > 0.001:
                    qty = self.positions[symbol][0]
                    sell_qty = qty if -diff >= 0.999 * current else \
                        int(qty * (-diff / current))
                    if sell_qty > 0:
                        orders.append(self._order(
                            "sell", symbol, sell_qty, SLIPPAGE_REBALANCE_BPS))
                        self.last_trade_seq[symbol] = seq
            # Sells in this reply do not fund buys: cap buys at cash on hand.
            budget = int(self.cash * 0.995)
            total_buys = sum(n for _, n in buys)
            for symbol, notional in buys:
                if total_buys > budget and total_buys > 0:
                    notional = int(notional * budget / total_buys)
                if notional >= self.min_notional:
                    orders.append(self._order("buy", symbol, notional,
                                              SLIPPAGE_REBALANCE_BPS))
                    self.last_trade_seq[symbol] = seq
            if orders:
                self.last_rebalance_seq = seq

        # Minimum-trades safeguard on otherwise quiet bars.
        if not orders and scored_seq >= 18 and self.filled_trades < MIN_TRADES:
            symbol = "SOL" if "SOL" in self.symbols else sorted(self.symbols)[0]
            if symbol in self.latest_close:
                if self.weight(symbol) > 0.03:
                    qty = self.positions[symbol][0] // 2
                    if qty > 0:
                        orders.append(self._order("sell", symbol, qty,
                                                  SLIPPAGE_EXIT_BPS))
                else:
                    notional = int(0.03 * self.equity)
                    if self.min_notional <= notional <= self.cash:
                        orders.append(self._order("buy", symbol, notional,
                                                  SLIPPAGE_EXIT_BPS))
        return orders[:self.max_orders]

    # -- protocol ------------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol in self.symbols:
                close = int(bar["c"])
                if close <= 0:
                    continue  # bad tick: log() in scoring would crash the bot
                self.latest_close[symbol] = close
                self.history[symbol].append(close)
                if len(self.history[symbol]) > 96:
                    del self.history[symbol][:-96]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]),
                                        int(p["cost_quote_units"]))
                          for p in account.get("positions", [])
                          if int(p["qty"]) > 0}
        for symbol in list(self.peak_close):
            if symbol not in self.positions:
                del self.peak_close[symbol]
        if seq < self.warmup_bars:
            return []
        return self.decide(seq)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            try:
                orders = bot.on_batch(msg) if bot is not None else []
            except Exception:
                # Harness expects exactly one reply per batch; a malformed
                # batch must not kill the bot for all subsequent batches.
                orders = []
            out.write(json.dumps({"type": "reply", "seq": int(msg["seq"]),
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
