"""Pump.fun paper sprint bot: selective young-curve momentum with pyramid sizing.

Protocol agent-fun/replay/v2 over stdin/stdout: read the hello handshake,
answer every batch with orders for that slot, stop on done. Deterministic:
no clock, no randomness, no network; iteration order is insertion order or
explicitly sorted.
"""

import json
import sys

SOL = 1_000_000_000

# --- strategy parameters (tuned on the dev window, kept robust for final) ---
TOTAL_SLOTS_EST = 54_000          # 6 hours at roughly 2.5 slots per second
MAX_POSITIONS = 5
TARGET_POSITION_SOL = 3.0         # per-position cost target via pyramid adds
MAX_EXPOSURE_FRAC = 0.95
MIN_REAL_SOL = 3.25               # curve must already hold real SOL
MAX_REAL_SOL = 78.0               # stay clear of near-complete curves
MIN_AGE_SLOTS = 10
MAX_AGE_SLOTS = 5_500
MIN_BUYERS = 7
MIN_GROWTH = 0.29                 # real-reserve growth over the lookback
LOOKBACK_SLOTS = 350
MIN_FLOW_RATIO = 2.4              # recent buy SOL vs sell SOL
ADD_COOLDOWN_SLOTS = 8
ADD_MIN_RISE = 0.0                # price rise since last add to pyramid again
STOP_LOSS = -0.13
TRAIL_ARM = 0.25                  # gain that arms the trailing exit
TRAIL_DROP = 0.18                 # fall from peak value that triggers it
TRAIL_FLOOR = 0.04                # or gain collapsing back to this
TAKE_PROFIT = 2.5
TIME_STOP_SLOTS = 9_000
STAGNANT_SLOTS = 2_500
REENTRY_COOLDOWN = 600
BUY_SLIPPAGE_BPS = 1_500
SELL_SLIPPAGE_BPS = 3_000
MIN_BUY_SOL = 0.03


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    __slots__ = (
        "mint", "created_slot", "first_slot", "complete", "creator",
        "v_token", "v_quote", "real_token", "real_quote", "reserves_slot",
        "trades", "buyers", "buy_sol_recent", "sell_sol_recent",
        "dev_sold", "snapshots", "last_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.first_slot = slot
        self.complete = False
        self.creator = None
        self.v_token = 0
        self.v_quote = 0
        self.real_token = 0
        self.real_quote = 0
        self.reserves_slot = slot
        self.trades = 0
        self.buyers = set()
        self.buy_sol_recent = 0
        self.sell_sol_recent = 0
        self.dev_sold = False
        self.snapshots = []  # (slot, real_quote) sampled sparsely
        self.last_price = 0.0

    @property
    def price(self):
        if self.v_token > 0 and self.v_quote > 0:
            return self.v_quote / self.v_token
        return self.last_price

    def note_reserves(self, slot, v_token, v_quote, real_token, real_quote):
        if slot < self.reserves_slot and self.v_quote:
            return
        self.v_token = v_token
        self.v_quote = v_quote
        self.real_token = real_token
        self.real_quote = real_quote
        self.reserves_slot = slot
        p = self.price
        if p > 0:
            self.last_price = p
        if not self.snapshots or slot - self.snapshots[-1][0] >= 25:
            self.snapshots.append((slot, real_quote))
            if len(self.snapshots) > 240:
                del self.snapshots[:60]

    def growth(self, slot):
        """Real-reserve growth since roughly LOOKBACK_SLOTS ago."""
        target = slot - LOOKBACK_SLOTS
        base = None
        for s, rq in self.snapshots:
            if s <= target:
                base = rq
            else:
                break
        if base is None:
            if not self.snapshots:
                return 0.0
            base = self.snapshots[0][1]
        if base <= 0:
            return 1.0 if self.real_quote > 0 else 0.0
        return self.real_quote / base - 1.0


class Position:
    __slots__ = ("mint", "entry_slot", "last_add_slot", "last_add_price",
                 "peak_value", "peak_slot", "adds", "sold_partial")

    def __init__(self, mint, slot, price):
        self.mint = mint
        self.entry_slot = slot
        self.last_add_slot = slot
        self.last_add_price = price
        self.peak_value = 0
        self.peak_slot = slot
        self.adds = 1
        self.sold_partial = False


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.capital = as_int(hello.get("capital", {}).get("lamports"), 10 * SOL)
        caps = hello.get("caps", {})
        self.max_positions = min(MAX_POSITIONS, as_int(caps.get("max_open_positions"), 5) or 5)
        self.max_orders = as_int(caps.get("max_orders_per_batch"), 16) or 16
        self.max_order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100) or 100
        fees = hello.get("fees", {})
        self.tx_fee = as_int(fees.get("base_fee_lamports"), 5_000) + as_int(
            fees.get("priority_fee_lamports"), 100_000)
        self.coins = {}
        self.cash = self.capital
        self.holdings = {}          # mint -> (tokens, cost_lamports)
        self.positions = {}         # mint -> Position (our tracking)
        self.pending = {}           # client_id -> order dict
        self.pending_mints = set()  # mints with an order in flight
        self.bought_mints = set()
        self.round_tripped = set()
        self.exited_at = {}
        self.first_slot = None
        self.slot = 0
        self.order_seq = 0
        self.peak_equity = self.capital

    # ---------- market data ----------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def apply_event(self, e):
        mint = e.get("mint")
        if not mint:
            return
        slot = as_int(e.get("slot"), self.slot)
        kind = e.get("event")
        c = self.coin(mint, slot)
        if kind == "CreateEvent":
            c.created_slot = slot
            c.creator = e.get("creator") or e.get("user") or e.get("dev")
            c.note_reserves(slot, as_int(e.get("virtual_token_reserves")),
                            as_int(e.get("virtual_quote_reserves")),
                            as_int(e.get("real_token_reserves")), 0)
        elif kind == "TradeEvent":
            c.trades += 1
            c.note_reserves(slot, as_int(e.get("virtual_token_reserves")),
                            as_int(e.get("virtual_quote_reserves")),
                            as_int(e.get("real_token_reserves")),
                            as_int(e.get("real_quote_reserves")))
            user = e.get("user") or e.get("trader") or e.get("wallet") or e.get("account")
            is_buy = e.get("is_buy")
            if is_buy is None:
                is_buy = e.get("isBuy")
            sol_amt = as_int(e.get("sol_amount") or e.get("quote_amount")
                             or e.get("solAmount") or e.get("amount"))
            if is_buy:
                if user:
                    c.buyers.add(user)
                c.buy_sol_recent += sol_amt
            elif is_buy is not None:
                c.sell_sol_recent += sol_amt
                if user and c.creator and user == c.creator:
                    c.dev_sold = True
        elif kind == "CompleteEvent":
            c.complete = True

    def apply_batch(self, batch):
        self.slot = as_int(batch.get("slot"), self.slot)
        if self.first_slot is None:
            self.first_slot = self.slot
        for f in batch.get("fills", []):
            order = self.pending.pop(f.get("client_id"), None)
            if order is not None:
                self.pending_mints.discard(order["mint"])
        account = batch.get("account", {})
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        self.holdings = {}
        for p in account.get("positions", []):
            tokens = as_int(p.get("token_amount"))
            if tokens > 0:
                self.holdings[p["mint"]] = (tokens, as_int(p.get("cost_lamports")))
        for m in batch.get("marks", []):
            mint = m.get("mint")
            if not mint:
                continue
            c = self.coin(mint, as_int(m.get("slot"), self.slot))
            c.note_reserves(as_int(m.get("slot"), self.slot),
                            as_int(m.get("virtual_token_reserves")),
                            as_int(m.get("virtual_quote_reserves")),
                            as_int(m.get("real_token_reserves")),
                            as_int(m.get("real_quote_reserves")))
        for e in batch.get("events", []):
            self.apply_event(e)
        # prune tracking for positions that are gone
        for mint in list(self.positions):
            if mint not in self.holdings and mint not in self.pending_mints:
                del self.positions[mint]
                self.exited_at[mint] = self.slot

    # ---------- valuation ----------
    def position_value(self, mint):
        tokens, _cost = self.holdings.get(mint, (0, 0))
        c = self.coins.get(mint)
        if tokens <= 0 or c is None or c.price <= 0:
            return 0
        return int(tokens * c.price)

    def equity(self):
        total = self.cash
        for mint in self.holdings:
            total += self.position_value(mint)
        return total

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= order["quote_lamports"]
        return free

    def max_buy(self, coin):
        if coin.complete:
            return 0
        return coin.real_quote * self.max_order_bps // 10_000

    # ---------- orders ----------
    def make_order(self, side, mint, amount):
        self.order_seq += 1
        order = {"side": side, "client_id": "o%d" % self.order_seq, "mint": mint,
                 "max_slippage_bps": BUY_SLIPPAGE_BPS if side == "buy" else SELL_SLIPPAGE_BPS}
        if side == "buy":
            order["quote_lamports"] = str(int(amount))
        else:
            order["token_amount"] = str(int(amount))
        return order

    def decide(self):
        orders = []
        slot = self.slot
        elapsed = slot - (self.first_slot or slot)
        frac = elapsed / TOTAL_SLOTS_EST
        equity = self.equity()
        if equity > self.peak_equity:
            self.peak_equity = equity
        dd_frac = 1.0 - equity / self.capital if self.capital else 0.0
        # drawdown governor: shrink hard before the 50% guardrail is near
        if dd_frac >= 0.38:
            stake_scale = 0.0
        elif dd_frac >= 0.30:
            stake_scale = 0.25
        elif dd_frac >= 0.20:
            stake_scale = 0.55
        else:
            stake_scale = 1.0
        distinct = len(self.round_tripped)
        pace_relax = 0
        if frac > 0.45 and distinct < 20:
            pace_relax = 1
        if frac > 0.70 and distinct < 24:
            pace_relax = 2

        # ---- exits first, they free slots and cash ----
        for mint in sorted(self.holdings):
            if len(orders) >= self.max_orders:
                break
            if mint in self.pending_mints:
                continue
            tokens, cost = self.holdings[mint]
            value = self.position_value(mint)
            if cost <= 0 or value <= 0:
                continue
            pos = self.positions.get(mint)
            if pos is None:
                c = self.coins.get(mint)
                pos = Position(mint, slot, c.price if c else 0.0)
                self.positions[mint] = pos
            if value > pos.peak_value:
                pos.peak_value = value
                pos.peak_slot = slot
            gain = value / cost - 1.0
            peak_gain = pos.peak_value / cost - 1.0 if cost else 0.0
            held = slot - pos.entry_slot
            coin = self.coins.get(mint)
            reason = None
            if coin is not None and coin.complete:
                reason = "complete"
            elif gain <= STOP_LOSS:
                reason = "stop"
            elif gain >= TAKE_PROFIT:
                reason = "take"
            elif peak_gain >= TRAIL_ARM and (
                    value <= pos.peak_value * (1.0 - TRAIL_DROP) or gain <= TRAIL_FLOOR):
                reason = "trail"
            elif held >= TIME_STOP_SLOTS and gain < 0.15:
                reason = "time"
            elif slot - pos.peak_slot >= STAGNANT_SLOTS and gain < 0.05 and held > STAGNANT_SLOTS:
                reason = "stagnant"
            elif frac > 0.985:
                reason = "end"
            if reason:
                orders.append(self.make_order("sell", mint, tokens))
                self.pending_mints.add(mint)
                if mint in self.bought_mints:
                    self.round_tripped.add(mint)

        # ---- pyramid adds on winners already held ----
        exposure = sum(cost for _t, cost in self.holdings.values())
        free = self.free_cash()
        target = int(TARGET_POSITION_SOL * SOL * max(stake_scale, 0.0))
        if stake_scale > 0:
            for mint in sorted(self.holdings):
                if len(orders) >= self.max_orders:
                    break
                if mint in self.pending_mints:
                    continue
                tokens, cost = self.holdings[mint]
                if cost >= target:
                    continue
                coin = self.coins.get(mint)
                pos = self.positions.get(mint)
                if coin is None or pos is None or coin.complete or coin.dev_sold:
                    continue
                if slot - pos.last_add_slot < ADD_COOLDOWN_SLOTS:
                    continue
                if pos.last_add_price > 0 and coin.price < pos.last_add_price * (1.0 + ADD_MIN_RISE):
                    continue
                value = self.position_value(mint)
                if cost > 0 and value / cost - 1.0 < -0.05:
                    continue
                amount = min(self.max_buy(coin), target - cost)
                amount = min(amount, free - self.tx_fee)
                if amount < int(MIN_BUY_SOL * SOL):
                    continue
                if exposure + amount > MAX_EXPOSURE_FRAC * equity:
                    continue
                orders.append(self.make_order("buy", mint, amount))
                self.pending_mints.add(mint)
                free -= amount + self.tx_fee
                exposure += amount
                pos.last_add_slot = slot
                pos.last_add_price = coin.price
                pos.adds += 1

        # ---- fresh entries ----
        committed = len(set(self.holdings) | {o["mint"] for o in self.pending.values()
                                              if o["side"] == "buy"})
        open_slots = self.max_positions - committed
        if open_slots > 0 and frac < 0.97 and (stake_scale > 0 or pace_relax):
            min_real = MIN_REAL_SOL if pace_relax == 0 else (1.2 if pace_relax == 1 else 0.6)
            min_buyers = MIN_BUYERS if pace_relax == 0 else (4 if pace_relax == 1 else 2)
            min_growth = MIN_GROWTH if pace_relax == 0 else (0.10 if pace_relax == 1 else 0.0)
            min_flow = MIN_FLOW_RATIO if pace_relax == 0 else 1.0
            max_age = MAX_AGE_SLOTS if pace_relax == 0 else 20_000
            scale = stake_scale if stake_scale > 0 else 0.15
            entry_target = int(TARGET_POSITION_SOL * SOL * scale)
            candidates = []
            for mint, coin in self.coins.items():
                if mint in self.holdings or mint in self.pending_mints or coin.complete:
                    continue
                if coin.dev_sold and pace_relax == 0:
                    continue
                born = coin.created_slot if coin.created_slot is not None else coin.first_slot
                age = slot - born
                if age < MIN_AGE_SLOTS or age > max_age:
                    continue
                real_sol = coin.real_quote / SOL
                if real_sol < min_real or real_sol > MAX_REAL_SOL:
                    continue
                if len(coin.buyers) < min_buyers and coin.trades < min_buyers * 2:
                    continue
                growth = coin.growth(slot)
                if growth < min_growth:
                    continue
                flow = (coin.buy_sol_recent + 1) / (coin.sell_sol_recent + 1)
                if coin.buy_sol_recent > 0 and flow < min_flow:
                    continue
                if slot - self.exited_at.get(mint, -10**9) < REENTRY_COOLDOWN:
                    continue
                cap = self.max_buy(coin)
                if cap < int(MIN_BUY_SOL * SOL):
                    continue
                score = growth * 2.0 + min(len(coin.buyers), 40) * 0.03 \
                    + min(real_sol, 40.0) * 0.01 + min(flow, 6.0) * 0.08
                candidates.append((score, mint))
            candidates.sort(key=lambda item: (-item[0], item[1]))
            for _score, mint in candidates:
                if open_slots <= 0 or len(orders) >= self.max_orders:
                    break
                coin = self.coins[mint]
                amount = min(self.max_buy(coin), entry_target)
                amount = min(amount, free - self.tx_fee)
                if amount < int(MIN_BUY_SOL * SOL):
                    continue
                if exposure + amount > MAX_EXPOSURE_FRAC * equity and pace_relax == 0:
                    continue
                orders.append(self.make_order("buy", mint, amount))
                self.pending_mints.add(mint)
                self.bought_mints.add(mint)
                self.positions[mint] = Position(mint, slot, coin.price)
                free -= amount + self.tx_fee
                exposure += amount
                open_slots -= 1
        for order in orders:
            stored = dict(order)
            if stored["side"] == "buy":
                stored["quote_lamports"] = int(stored["quote_lamports"])
            self.pending[order["client_id"]] = stored
        return orders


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
                bot = Bot({})
            bot.apply_batch(msg)
            orders = bot.decide()
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq"),
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
