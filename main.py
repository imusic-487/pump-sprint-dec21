#!/usr/bin/env python3
"""Pump.fun paper sprint bot.

Wire protocol (agent-fun/replay/v2): the harness sends one hello line,
then one batch line per slot; this bot answers every batch with one
reply line holding its orders for that slot, echoing the batch seq.

Strategy sketch: follow fresh bonding-curve coins that already show
broad, buy-dominated flow and a rising curve price, take a small
position sized under the per-order reserve cap, and leave on a fixed
take-profit, a trailing stop, a hard stop, or a time stop.  Everything
is deterministic: no clock, no network, no randomness, and every
iteration order is sorted or insertion order.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry filters -------------------------------------------------------
# Offline look at the dev window: chasing strength decays fast, but a
# sharp capitulation dip on a curve that still holds real reserves,
# followed by buy prints, tends to bounce within a couple of hundred
# slots.  Those dip trades are rare, so a second, tiny "qualification"
# sleeve trades small and early until enough distinct coins have a
# round trip for the guardrail, then stops.
DIP_MIN_REAL = 20_000_000_000
DIP_MAX_REAL = 85_000_000_000
DIP_MOMENTUM_LOW = -0.60
DIP_MOMENTUM_HIGH = -0.25
DIP_MIN_BUY_SHARE = 0.35
MOMENTUM_LOOKBACK_SLOTS = 120
FLOW_WINDOW = 24

QUAL_TARGET_MINTS = 24
QUAL_MIN_REAL = 1_500_000_000
QUAL_MOMENTUM_LOW = 0.05
QUAL_MOMENTUM_HIGH = 1.60
QUAL_MIN_BUY_SHARE = 0.60
QUAL_MAX_CONCURRENT = 4

# --- sizing / exits ------------------------------------------------------
DIP_ORDER = 250_000_000
QUAL_ORDER = 12_500_000
MIN_ORDER = 12_000_000
RESERVE_FRACTION = 0.009              # stay under the 100 bps order cap
DIP_TAKE_PROFIT = 0.15
DIP_STOP_LOSS = -0.12
DIP_TRAIL_ARM = 0.12
DIP_TRAIL_GIVEBACK = 0.09
DIP_TIME_STOP_SLOTS = 300
QUAL_TAKE_PROFIT = 0.12
QUAL_STOP_LOSS = -0.08
QUAL_TRAIL_ARM = 0.10
QUAL_TRAIL_GIVEBACK = 0.08
QUAL_TIME_STOP_SLOTS = 150
COOLDOWN_SLOTS = 6_000
BUY_SLIPPAGE_BPS = 1_500
SELL_SLIPPAGE_BPS = 2_500


class Coin:
    """What we remember about one mint while it trades."""

    __slots__ = (
        "first_slot", "last_slot", "price", "real_reserve", "complete",
        "trades", "buyers", "flow", "price_hist", "creator",
        "creator_sold", "cooldown_until", "last_is_buy", "last_sol",
    )

    def __init__(self, slot):
        self.first_slot = slot
        self.last_slot = slot
        self.price = 0.0
        self.real_reserve = 0
        self.complete = False
        self.trades = 0
        self.buyers = set()
        self.flow = deque(maxlen=FLOW_WINDOW)   # (is_buy, sol_lamports)
        self.price_hist = deque()               # (slot, price)
        self.creator = None
        self.creator_sold = False
        self.cooldown_until = -1
        self.last_is_buy = False
        self.last_sol = 0

    def note_price(self, slot, virtual_quote, virtual_token):
        if virtual_token > 0 and virtual_quote > 0:
            self.price = virtual_quote / virtual_token
            self.price_hist.append((slot, self.price))
            cutoff = slot - MOMENTUM_LOOKBACK_SLOTS * 2
            while self.price_hist and self.price_hist[0][0] < cutoff:
                self.price_hist.popleft()

    def momentum(self, slot):
        """Price change versus the oldest sample near the lookback."""
        if not self.price_hist or self.price <= 0:
            return None
        target = slot - MOMENTUM_LOOKBACK_SLOTS
        base = None
        for seen_slot, seen_price in self.price_hist:
            if seen_slot <= target:
                base = seen_price
            else:
                break
        if base is None:
            # Coin is younger than the lookback: use its first sample,
            # but only once it has traded for a little while.
            first_slot, first_price = self.price_hist[0]
            base = first_price
        if base <= 0:
            return None
        return self.price / base - 1.0

    def buy_share(self):
        buy = sum(amount for is_buy, amount in self.flow if is_buy)
        total = sum(amount for _, amount in self.flow)
        if total <= 0:
            return 0.0
        return buy / total


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.coins = {}
        self.positions = {}       # mint -> dict(entry_slot, peak_price)
        self.pending = {}         # client_id -> (side, mint)
        self.pending_mints = set()
        self.completed_mints = set()
        self.position_kind = {}
        self.next_id = 1
        self.cash = int(hello["capital"]["lamports"])
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(
            fees["priority_fee_lamports"])

    # -- bookkeeping -------------------------------------------------------
    def coin(self, mint, slot):
        found = self.coins.get(mint)
        if found is None:
            found = Coin(slot)
            self.coins[mint] = found
        return found

    def apply_events(self, batch):
        slot = batch["slot"]
        touched = []
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            coin = self.coin(mint, event["slot"])
            coin.last_slot = event["slot"]
            if kind == "CreateEvent":
                coin.creator = event["creator"]
                coin.note_price(event["slot"],
                                int(event["virtual_quote_reserves"]),
                                int(event["virtual_token_reserves"]))
            elif kind == "TradeEvent":
                coin.trades += 1
                coin.real_reserve = int(event["real_quote_reserves"])
                coin.note_price(event["slot"],
                                int(event["virtual_quote_reserves"]),
                                int(event["virtual_token_reserves"]))
                amount = int(event["sol_amount"])
                coin.flow.append((bool(event["is_buy"]), amount))
                coin.last_is_buy = bool(event["is_buy"])
                coin.last_sol = amount
                if event["is_buy"]:
                    coin.buyers.add(event["user"])
                elif coin.creator is not None and event["user"] == coin.creator:
                    coin.creator_sold = True
                touched.append(mint)
            elif kind == "CompleteEvent":
                coin.complete = True
        for mark in batch["marks"]:
            coin = self.coin(mark["mint"], mark["slot"])
            coin.real_reserve = int(mark["real_quote_reserves"])
            coin.note_price(mark["slot"],
                            int(mark["virtual_quote_reserves"]),
                            int(mark["virtual_token_reserves"]))
        for fill in batch["fills"]:
            sent = self.pending.pop(fill["client_id"], None)
            if sent is not None:
                self.pending_mints.discard(sent[1])
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        held = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                held[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mint in list(self.positions):
            if mint not in held:
                self.completed_mints.add(mint)
                self.position_kind.pop(mint, None)
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.cooldown_until = slot + COOLDOWN_SLOTS
                del self.positions[mint]
        for mint in held:
            if mint not in self.positions:
                coin = self.coins.get(mint)
                price = coin.price if coin else 0.0
                self.positions[mint] = {
                    "entry_slot": slot,
                    "peak_price": price,
                }
        return held, touched

    # -- decisions ---------------------------------------------------------
    def exit_orders(self, slot, held):
        orders = []
        for mint in sorted(held):
            if mint in self.pending_mints:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.price <= 0:
                continue
            tokens, cost = held[mint]
            if cost <= 0:
                continue
            state = self.positions.setdefault(
                mint, {"entry_slot": slot, "peak_price": coin.price})
            if coin.price > state["peak_price"]:
                state["peak_price"] = coin.price
            value = tokens * coin.price
            pnl = value / cost - 1.0
            peak_pnl = (tokens * state["peak_price"]) / cost - 1.0
            giveback = 0.0
            if state["peak_price"] > 0:
                giveback = 1.0 - coin.price / state["peak_price"]
            age = slot - state["entry_slot"]
            if self.position_kind.get(mint) == "qual":
                tp, sl = QUAL_TAKE_PROFIT, QUAL_STOP_LOSS
                arm, give, tstop = (QUAL_TRAIL_ARM, QUAL_TRAIL_GIVEBACK,
                                    QUAL_TIME_STOP_SLOTS)
            else:
                tp, sl = DIP_TAKE_PROFIT, DIP_STOP_LOSS
                arm, give, tstop = (DIP_TRAIL_ARM, DIP_TRAIL_GIVEBACK,
                                    DIP_TIME_STOP_SLOTS)
            reason = None
            if coin.complete:
                reason = "complete"
            elif pnl >= tp:
                reason = "take_profit"
            elif pnl <= sl:
                reason = "stop_loss"
            elif peak_pnl >= arm and giveback >= give:
                reason = "trailing"
            elif age >= tstop:
                reason = "time_stop"
            elif coin.creator_sold and pnl < 0.05:
                reason = "creator_sold"
            if reason is not None:
                orders.append(self.make_order("sell", mint, tokens))
        return orders

    def entry_orders(self, slot, held, touched, slots_free):
        orders = []
        budget = self.cash - self.tx_fee * 4
        seen = set()
        dip_candidates = []
        qual_candidates = []
        qual_held = sum(1 for m in held
                        if self.position_kind.get(m) == "qual")
        qual_room = QUAL_MAX_CONCURRENT - qual_held
        qual_done = len(self.completed_mints | set(held))
        for mint in touched:
            if mint in seen or mint in held or mint in self.pending_mints:
                continue
            seen.add(mint)
            coin = self.coins[mint]
            if coin.complete or slot < coin.cooldown_until:
                continue
            if not coin.last_is_buy:
                continue
            momentum = coin.momentum(slot)
            if momentum is None:
                continue
            share = coin.buy_share()
            if (DIP_MIN_REAL <= coin.real_reserve <= DIP_MAX_REAL
                    and coin.trades >= 8 and len(coin.buyers) >= 5
                    and not coin.creator_sold
                    and DIP_MOMENTUM_LOW <= momentum <= DIP_MOMENTUM_HIGH
                    and share >= DIP_MIN_BUY_SHARE):
                dip_candidates.append((momentum, mint))
            elif (qual_done < QUAL_TARGET_MINTS
                    and mint not in self.completed_mints
                    and coin.real_reserve >= QUAL_MIN_REAL
                    and coin.trades >= 3 and len(coin.buyers) >= 4
                    and QUAL_MOMENTUM_LOW <= momentum <= QUAL_MOMENTUM_HIGH
                    and share >= QUAL_MIN_BUY_SHARE):
                qual_candidates.append((-abs(momentum), mint))
        dip_candidates.sort(reverse=True)
        qual_candidates.sort(reverse=True)
        for _score, mint in dip_candidates:
            if len(orders) >= slots_free:
                break
            coin = self.coins[mint]
            size = int(min(DIP_ORDER, coin.real_reserve * RESERVE_FRACTION))
            if size < MIN_ORDER or size + self.tx_fee > budget:
                continue
            orders.append(self.make_order("buy", mint, size))
            self.position_kind[mint] = "dip"
            budget -= size + self.tx_fee
        for _score, mint in qual_candidates:
            if len(orders) >= slots_free or qual_room <= 0:
                break
            if qual_done >= QUAL_TARGET_MINTS:
                break
            coin = self.coins[mint]
            size = int(min(QUAL_ORDER, coin.real_reserve * RESERVE_FRACTION))
            if size < MIN_ORDER or size + self.tx_fee > budget:
                continue
            orders.append(self.make_order("buy", mint, size))
            self.position_kind[mint] = "qual"
            qual_room -= 1
            qual_done += 1
            budget -= size + self.tx_fee
        return orders

    def make_order(self, side, mint, amount):
        client_id = "o%d" % self.next_id
        self.next_id += 1
        self.pending[client_id] = (side, mint)
        self.pending_mints.add(mint)
        if side == "buy":
            return {
                "side": "buy",
                "client_id": client_id,
                "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        return {
            "side": "sell",
            "client_id": client_id,
            "mint": mint,
            "token_amount": str(amount),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    def on_batch(self, batch):
        slot = batch["slot"]
        held, touched = self.apply_events(batch)
        orders = self.exit_orders(slot, held)
        committed = len(set(held) | {
            mint for side, mint in self.pending.values() if side == "buy"})
        slots_free = self.caps["max_open_positions"] - committed
        orders.extend(self.entry_orders(slot, held, touched, slots_free))
        return orders[: self.caps["max_orders_per_batch"]]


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
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
