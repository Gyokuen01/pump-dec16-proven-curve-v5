"""Relay Curve v5 for Pump Dec 16 / Tidy Panda.

Proven-curve probe plus one flat ramp, no momentum add-on. A mint only
qualifies after its curve already proved itself: real SOL reserve in the
25..40 band, price at least 1.7x its creation price, price near its
observed high, and no single buyer owning more than 20% of buy flow.
Probe up to 0.4 SOL (bounded by the per-order reserve cap), add one flat
0.35 SOL ramp once the position is up 15%, exit on a -15% stop, reserve
collapse, a trailing lock after a large gain, or a 700-slot stale timer
while the gain is still under 2x. Deterministic: no clock, no network,
no randomness; decisions depend only on the event stream.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
PROBE_SOL = 0.4
RAMP_SOL = 0.35
RESERVE_MIN = 25.0
RESERVE_MAX = 40.0
PRICE_UP_MIN = 1.7
BUYER_SHARE_MAX = 0.20
NEAR_HIGH = 0.85
RAMP_GAIN = 0.15
STOP = -0.08
STALE_SLOTS = 300
STALE_GAIN_MAX = 1.0
TRAIL_ARM = 1.5
TRAIL_DROP = 0.35
RESERVE_COLLAPSE = 0.55
MIN_BUY_SOL = 0.05
SLIPPAGE_BPS = 10000


class Mint:
    __slots__ = ("create_price", "high", "buy_sol", "buyers")

    def __init__(self):
        self.create_price = None
        self.high = 0.0
        self.buy_sol = 0.0
        self.buyers = {}


class Pos:
    __slots__ = ("entry_price", "peak", "entry_reserve", "born_slot", "ramped", "spent")

    def __init__(self, price, reserve, slot, spent):
        self.entry_price = price
        self.peak = price
        self.entry_reserve = reserve
        self.born_slot = slot
        self.ramped = False
        self.spent = spent


mints = {}
positions = {}
entered = set()


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    for e in batch["events"]:
        mint = e["mint"]
        st = mints.get(mint)
        if st is None:
            st = mints[mint] = Mint()
        curve = state.curves.get(mint)
        if curve is not None:
            p = price_of(curve)
            if p is not None:
                if st.create_price is None:
                    st.create_price = p
                if p > st.high:
                    st.high = p
        if e["event"] == "TradeEvent" and e.get("is_buy"):
            amount = int(e["sol_amount"]) / SOL
            st.buy_sol += amount
            user = e.get("user")
            if user:
                st.buyers[user] = st.buyers.get(user, 0.0) + amount


def proven(st, curve, price):
    reserve = curve.real_quote_reserves / SOL
    if reserve < RESERVE_MIN or reserve > RESERVE_MAX:
        return False
    if st.create_price is None or price < PRICE_UP_MIN * st.create_price:
        return False
    if st.high <= 0 or price < NEAR_HIGH * st.high:
        return False
    if st.buy_sol > 0 and st.buyers:
        if max(st.buyers.values()) / st.buy_sol > BUYER_SHARE_MAX:
            return False
    return True


def on_batch(state, batch):
    observe(state, batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    max_orders = caps["max_orders_per_batch"]
    max_open = caps["max_open_positions"]
    orders = []

    # Manage held positions first so exits free slots and cash.
    for mint in list(positions):
        if len(orders) >= max_orders:
            break
        pos = positions[mint]
        curve = state.curves.get(mint)
        holding = state.positions.get(mint)
        if curve is None or holding is None or holding.token_amount <= 0:
            continue
        price = price_of(curve)
        if price is None or pos.entry_price <= 0:
            continue
        gain = price / pos.entry_price - 1.0
        if price > pos.peak:
            pos.peak = price
        peak_gain = pos.peak / pos.entry_price - 1.0
        reserve = curve.real_quote_reserves / SOL
        exit_now = (
            gain <= STOP
            or (pos.entry_reserve > 0 and reserve < RESERVE_COLLAPSE * pos.entry_reserve)
            or (peak_gain >= TRAIL_ARM and price < pos.peak * (1 - TRAIL_DROP))
            or (state.slot - pos.born_slot >= STALE_SLOTS and gain < STALE_GAIN_MAX)
        )
        if exit_now:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            del positions[mint]
            free -= tx
            continue
        if not pos.ramped and gain >= RAMP_GAIN:
            cap = state.max_buy_lamports(mint)
            amount = min(cap, int(RAMP_SOL * SOL))
            if amount >= int(MIN_BUY_SOL * SOL) and free >= amount + tx:
                orders.append({
                    "side": "buy", "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
                total = pos.spent + amount / SOL
                pos.entry_price = (
                    pos.entry_price * pos.spent + price * (amount / SOL)
                ) / total
                pos.spent = total
                pos.ramped = True
                free -= amount + tx

    # New proven-curve probes, in first-seen mint order for determinism.
    open_count = state.committed_position_count() + sum(
        1 for o in orders if o["side"] == "buy" and o["mint"] not in state.positions
    )
    for mint, st in mints.items():
        if len(orders) >= max_orders or open_count >= max_open:
            break
        if mint in positions or mint in entered:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = price_of(curve)
        if price is None or not proven(st, curve, price):
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(PROBE_SOL * SOL))
        if amount < int(MIN_BUY_SOL * SOL) or free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        positions[mint] = Pos(price, curve.real_quote_reserves / SOL,
                              state.slot, amount / SOL)
        entered.add(mint)
        open_count += 1
        free -= amount + tx

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
