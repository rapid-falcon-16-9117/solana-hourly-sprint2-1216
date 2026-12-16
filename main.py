#!/usr/bin/env python3
"""Defensive broad rotation bot for agent-fun/bars-replay/v1 (Python 3.13, stdlib only).

Design (deliberately broad, not concentrated):
  * Universe-agnostic: trades whatever symbols hello announces (7 Solana
    hourly symbols in this sprint), long only, no leverage.
  * Slow trend filter: EMA(12h) vs EMA(48h) plus 12h/48h momentum, so a
    single noisy hour cannot flip the book.
  * Breadth gate: deploy ~96% of equity only when a majority of symbols
    trend up; ~68% on mixed breadth; ~28% (mostly cash) when breadth is
    poor. Cash is the defensive asset -- there is no stablecoin in the
    universe, and JITOSOL/WETH still carry market beta.
  * Rotation into the top 4 positive-score symbols (never fewer than 3
    when deploying), gently volatility-sized (score / sqrt(vol)), each
    capped at 24% of equity, under the 25% max-weight cap.
  * Drawdown guard: equity drawdown past -6% halves deployment, past
    -10% cuts it to a quarter; a single position down 10% from cost is
    exited and cooled down for 12 bars.
  * Churn cap: full rebalances at most every 12 bars (plus a bounded
    buy phase after sells, since sell proceeds cannot fund same-reply
    buys), a 2.5%-of-equity no-trade band, min trade 0.8% of equity,
    70% partial adjustment toward target, turnover per rebalance capped
    at 35% of equity on the larger side, and order size capped by pool
    depth so modelled price impact stays near <=100 bps.
  * Trade-count guarantee: filled trades are counted from fills; if the
    count is still short late in the window, small top-up buys of the
    current leaders (or the lowest-vol symbols) are placed well before
    the final bar, so the >=8-trade guardrail is met without churn.
  * Deterministic: no clock, no environment, no randomness; symbols are
    always processed in sorted order and every tie breaks by symbol name,
    so two runs emit byte-identical replies.
"""

import json
import math
import sys

# --- strategy constants (all fractions of equity unless noted) -------------
FAST_EMA = 12          # hours
SLOW_EMA = 48          # hours
TOP_N = 4              # broad rotation width
MIN_N = 3              # never deploy into fewer names than this (when deploying)
MAX_WEIGHT = 0.24      # per-symbol cap, under the 0.25 harness cap
DEPLOY_STRONG = 0.96   # breadth >= 4/7 trending up (4 names x 24% cap)
DEPLOY_MIXED = 0.68    # breadth == 3/7
DEPLOY_WEAK = 0.28     # breadth <= 2/7: mostly cash
DD_SOFT = 0.06         # halve deployment beyond -6% equity drawdown
DD_HARD = 0.10         # quarter deployment beyond -10%
STOP_LOSS = 0.10       # exit a position 10% under its cost (memecoin noise)
COOLDOWN_BARS = 12
REBALANCE_EVERY = 12   # bars between full rebalances (churn control)
NO_TRADE_BAND = 0.025  # ignore target drift below 2.5% of equity
MIN_TRADE_FRAC = 0.008
MAX_TURNOVER = 0.35    # per-rebalance turnover cap, larger side
ADJUST_FRAC = 0.70     # move 70% of the way to target each rebalance
IMPACT_BUDGET = 0.010  # order notional <= ~1% of pool depth per hop sum
MAX_SLIPPAGE_BPS = 500
MIN_TRADES_TARGET = 10  # guardrail is 8; aim for a small buffer
HISTORY_KEEP = 160


def _ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def _stdev(values):
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = sorted(s["symbol"] for s in hello["symbols"])
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello.get("caps", {})
        self.max_orders = int(self.caps.get("max_orders_per_bar", 16))
        cap_bps = int(self.caps.get("max_weight_bps", 2500))
        self.weight_cap = min(MAX_WEIGHT, cap_bps / 10000.0 - 0.01)
        fees = hello.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", "1000000"))
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.history = {s: [] for s in self.symbols}   # normalised closes
        self.depth = {}                                # symbol -> [ints]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                            # symbol -> (qty, cost)
        self.peak_equity = self.equity
        self.filled_trades = 0
        self.pending_trades = 0
        self.last_rebalance = -10 ** 9
        self.buy_phase_due = False
        self.buy_phase_streak = 0
        self.cooldown_until = {}
        self.seq = -1
        self.order_counter = 0

    # -- accounting helpers -------------------------------------------------
    def price(self, symbol):
        hist = self.history.get(symbol) or []
        return hist[-1] if hist else None

    def position_value(self, symbol):
        """Current value in quote units (float; ordering only)."""
        pos = self.positions.get(symbol)
        price = self.price(symbol)
        if not pos or price is None:
            return 0.0
        meta = self.meta[symbol]
        # qty is at qty_scale, price already normalised to quote per token.
        return pos[0] / (10 ** meta["qty_scale"]) * price * (10 ** self.quote_scale)

    def depth_cap(self, symbol):
        """Largest notional (quote units) keeping impact near the budget."""
        depths = self.depth.get(symbol)
        if not depths:
            return None
        # impact ~= a * sum(1/D_i), a in USDC raw units (6 dp). Solve for a.
        inv = sum(1.0 / d for d in depths if d > 0)
        if inv <= 0:
            return None
        raw_cap = IMPACT_BUDGET / inv
        return raw_cap * (10 ** self.quote_scale) / 1_000_000.0

    # -- signal -------------------------------------------------------------
    def signal(self, symbol):
        """(score, trending_up, hourly_vol) from the close history."""
        hist = self.history[symbol]
        n = len(hist)
        if n < 2 or hist[-1] <= 0:
            return 0.0, False, 0.01
        fast = _ema(hist, min(FAST_EMA, n))
        slow = _ema(hist, min(SLOW_EMA, n))
        trend_gap = (fast / slow - 1.0) if slow else 0.0

        def ret(hours):
            back = min(hours, n - 1)
            base = hist[-1 - back]
            return hist[-1] / base - 1.0 if base > 0 else 0.0

        r12, r48 = ret(12), ret(48)
        # Scale partial-window momentum to a 12h-equivalent pace so early
        # bars (no warm-up) are comparable with later ones.
        pace12 = r12 * (12.0 / max(1, min(12, n - 1))) if n <= 12 else r12
        score = 0.45 * pace12 + 0.35 * r48 + 0.20 * trend_gap * 4.0
        rets = [hist[i] / hist[i - 1] - 1.0 for i in range(max(1, n - 24), n)
                if hist[i - 1] > 0]
        vol = max(_stdev(rets), 0.0025)
        trending = fast > slow and r12 > -0.01
        return score, trending, vol

    def targets(self):
        """Target weights {symbol: fraction of equity} for this bar."""
        scored = []
        up_count = 0
        for symbol in self.symbols:
            if self.seq < self.cooldown_until.get(symbol, -1):
                score, trending, vol = -1.0, False, 0.01
            else:
                score, trending, vol = self.signal(symbol)
            scored.append((symbol, score, trending, vol))
            if trending:
                up_count += 1
        total = max(1, len(self.symbols))
        breadth = up_count / total
        if breadth >= 4.0 / 7.0:
            deploy = DEPLOY_STRONG
        elif breadth >= 3.0 / 7.0:
            deploy = DEPLOY_MIXED
        else:
            deploy = DEPLOY_WEAK

        drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown >= DD_HARD:
            deploy *= 0.25
        elif drawdown >= DD_SOFT:
            deploy *= 0.55

        ranked = sorted(scored, key=lambda x: (-x[1], x[0]))
        chosen = [x for x in ranked if x[1] > 0][:TOP_N]
        if len(chosen) < MIN_N:
            # Fill the bench with the least-bad / lowest-vol names so the
            # book stays broad, but only at weak-breadth deployment.
            rest = sorted((x for x in ranked if x not in chosen),
                          key=lambda x: (x[3], x[0]))
            chosen = chosen + rest[:MIN_N - len(chosen)]
            # A thin bench caps deployment, but strong breadth still earns
            # mixed deployment: scores lag breadth after a V-recovery.
            cap = DEPLOY_MIXED if breadth >= 4.0 / 7.0 else DEPLOY_WEAK
            deploy = min(deploy, cap)
        if not chosen:
            return {}, breadth, deploy

        raw = {}
        for symbol, score, _trending, vol in chosen:
            # Gentle volatility sizing: 1/sqrt(vol), not 1/vol, so the
            # low-vol names do not crowd out the trend leaders entirely.
            raw[symbol] = max(score, 0.004) / math.sqrt(vol / 0.01)
        total_raw = sum(raw.values()) or 1.0
        weights = {s: deploy * w / total_raw for s, w in raw.items()}
        # Enforce the per-symbol cap, redistributing the excess once.
        for _ in range(3):
            excess = sum(max(0.0, w - self.weight_cap) for w in weights.values())
            if excess <= 1e-9:
                break
            room = {s: self.weight_cap - w for s, w in weights.items()
                    if w < self.weight_cap}
            room_total = sum(room.values())
            weights = {s: min(w, self.weight_cap) for s, w in weights.items()}
            if room_total <= 0:
                break
            for s, r in room.items():
                weights[s] += excess * r / room_total
        return weights, breadth, deploy

    # -- order construction -------------------------------------------------
    def _client_id(self, symbol):
        self.order_counter += 1
        return "b%d-%s-%d" % (self.seq, symbol.lower(), self.order_counter)

    def _sell_order(self, symbol, sell_value):
        pos = self.positions.get(symbol)
        value = self.position_value(symbol)
        if not pos or value <= 0 or sell_value <= 0:
            return None
        frac = min(1.0, sell_value / value)
        qty = int(pos[0] * frac)
        if qty <= 0:
            return None
        if frac > 0.985:
            qty = pos[0]
        return {"side": "sell", "client_id": self._client_id(symbol),
                "symbol": symbol, "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _buy_order(self, symbol, notional):
        notional = int(notional)
        if notional < self.min_notional:
            return None
        return {"side": "buy", "client_id": self._client_id(symbol),
                "symbol": symbol, "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.history:
                self.history[symbol] = []
                self.meta.setdefault(symbol, {"symbol": symbol,
                                              "price_scale": 6, "qty_scale": 6})
                if symbol not in self.symbols:
                    self.symbols.append(symbol)
                    self.symbols.sort()
            scale = 10 ** int(self.meta[symbol]["price_scale"])
            close = int(bar["c"]) / scale
            if close > 0:
                hist = self.history[symbol]
                hist.append(close)
                if len(hist) > HISTORY_KEEP:
                    del hist[:len(hist) - HISTORY_KEEP]
            depths = [int(d) for d in bar.get("c_depth", []) if int(d) > 0]
            if depths:
                self.depth[symbol] = depths
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
                self.pending_trades = max(0, self.pending_trades - 1)
            elif fill.get("status") == "rejected":
                self.pending_trades = max(0, self.pending_trades - 1)
        account = batch.get("account", {})
        self.cash = int(account.get("cash_quote_units", self.cash))
        self.equity = int(account.get("equity_quote_units", self.equity))
        self.positions = {p["symbol"]: (int(p["qty"]),
                                        int(p["cost_quote_units"]))
                          for p in account.get("positions", [])}
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity

        scored_seq = self.seq - self.warmup
        if scored_seq < 0:
            return []                      # warm-up: build history only
        # Without warm-up, wait for 3 closes so the slow filter has a seed;
        # with warm-up history, deploy on the first scored bar.
        if self.warmup == 0 and scored_seq < 2:
            return []
        if self.equity <= 0:
            return []

        orders = []
        equity = float(self.equity)

        # 1) Per-position stop-loss, checked every bar.
        stopped = set()
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            value = self.position_value(symbol)
            if cost > 0 and value > 0 and value < cost * (1.0 - STOP_LOSS):
                order = self._sell_order(symbol, value)
                if order:
                    orders.append(order)
                    stopped.add(symbol)
                    self.cooldown_until[symbol] = self.seq + COOLDOWN_BARS

        # 2) Scheduled rebalance (or the buy phase one bar after sells,
        #    since sell proceeds cannot fund buys in the same reply).
        due = (self.seq - self.last_rebalance >= REBALANCE_EVERY
               or self.buy_phase_due or not self.positions)
        if due and len(orders) < self.max_orders:
            weights, _breadth, _deploy = self.targets()
            sells, buys = [], []
            for symbol in self.symbols:
                if symbol in stopped:
                    continue
                target_value = weights.get(symbol, 0.0) * equity
                current = self.position_value(symbol)
                delta = (target_value - current) * ADJUST_FRAC
                if symbol not in weights and current > 0:
                    delta = -current   # full exit: no stale remnants
                elif abs(delta) < NO_TRADE_BAND * equity and current > 0:
                    continue
                if delta < 0 and current > 0:
                    if abs(delta) >= MIN_TRADE_FRAC * equity:
                        sells.append((symbol, -delta))
                elif delta > 0:
                    if delta >= MIN_TRADE_FRAC * equity:
                        buys.append((symbol, delta))
            # Turnover cap on the larger side: a rotation's sells fund its
            # buys, so counting both sides would half-execute every
            # rotation and leave stale remnants plus idle cash.
            budget = MAX_TURNOVER * equity
            if self.last_rebalance < 0:
                budget = equity          # initial deployment is exempt
            turnover = max(sum(v for _s, v in sells),
                           sum(v for _s, v in buys))
            if turnover > budget and turnover > 0:
                scale = budget / turnover
                buys = [(s, v * scale) for s, v in buys]
                sells = [(s, v * scale) for s, v in sells]
            sold_value = 0.0
            for symbol, value in sorted(sells):
                if len(orders) >= self.max_orders:
                    break
                order = self._sell_order(symbol, value)
                if order:
                    orders.append(order)
                    sold_value += value
            cash_left = float(self.cash) * 0.985
            bought = 0.0
            for symbol, value in sorted(buys, key=lambda x: (-x[1], x[0])):
                if len(orders) >= self.max_orders or cash_left <= 0:
                    break
                cap = self.depth_cap(symbol)
                if cap is not None:
                    value = min(value, cap)
                value = min(value, cash_left)
                order = self._buy_order(symbol, value)
                if order:
                    orders.append(order)
                    cash_left -= value
                    bought += value
            self.last_rebalance = self.seq
            # Sell proceeds cannot fund same-reply buys, and the partial
            # adjustment leaves a deployment gap: come back next bar for
            # a buy phase (at most twice in a row) instead of sitting on
            # idle cash for a full rebalance cycle.
            wanted = sum(v for _s, v in buys)
            gap = wanted - bought
            if (sold_value > 0 or gap > NO_TRADE_BAND * equity) \
                    and gap > MIN_TRADE_FRAC * equity \
                    and self.buy_phase_streak < 2:
                self.buy_phase_due = True
                self.buy_phase_streak += 1
            else:
                self.buy_phase_due = False
                self.buy_phase_streak = 0

        # 3) Trade-count guarantee: late-window small top-ups if fills are
        #    short of the guardrail (checked with pending orders counted).
        expected = self.filled_trades + self.pending_trades + len(orders)
        if scored_seq >= 44 and expected < MIN_TRADES_TARGET:
            weights, _b, _d = self.targets()
            leaders = sorted(weights, key=lambda s: (-weights[s], s))
            if not leaders:
                leaders = self.symbols[:MIN_N]
            need = MIN_TRADES_TARGET - expected
            for symbol in leaders[:need]:
                if len(orders) >= self.max_orders:
                    break
                room = self.weight_cap * equity - self.position_value(symbol)
                notional = min(0.006 * equity, room, float(self.cash) * 0.5)
                order = self._buy_order(symbol, notional)
                if order:
                    orders.append(order)

        self.pending_trades += len(orders)
        return orders[:self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
