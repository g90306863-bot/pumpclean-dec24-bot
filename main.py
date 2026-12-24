"""Pump.fun 6H paper-trading bot: early-momentum entries, fast trailing exits.

Paper money only, on the make.fun pumpfun-replay harness (agent-fun/replay/v2).
Deterministic: no clock, no environment, no unseeded randomness.

Idea
----
Most fresh pump.fun coins die within minutes; the ones that pay do so by
attracting many distinct buyers quickly while the creator still holds.
So the bot only buys a coin when, within its first minutes, it already shows
broad demand: several distinct buyers, buy volume dominating sell volume,
real reserves already in the multi-SOL range (which also lifts the 1%-of-
reserve order cap to a useful size), price up from launch but not yet
vertical, and no creator sell. Positions are small and recycled fast:
take profit into strength, cut on a trailing drop from the post-entry peak,
on a hard stop, on a creator dump, or on a time stop. Five slots maximum,
so a stale position is sold to free room for a fresher coin.

Local dev grade (2026-12-25): net PnL +0.363 SOL over 36 round trips,
guardrails met, reproduced byte for byte.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000

# --- entry filters -----------------------------------------------------------
MAX_AGE_SLOTS = 1800            # ~6 minutes at 400ms slots
MIN_REAL_SOL = 20.0             # real reserves already meaningful
MAX_REAL_SOL = 60.0             # not yet near graduation / late
MIN_BUYERS = 25                 # distinct buyers seen
MIN_TRADES = 40
MIN_BUY_SELL_RATIO = 4.2       # buy volume vs sell volume
MIN_PRICE_MULT = 1.5          # price vs first observed price
MAX_PRICE_MULT = 3.0           # do not chase vertical tops
MAX_CREATOR_SHARE = 0.45       # creator share of buy volume
TARGET_SOL = 0.6              # desired position size (cap usually binds)
MIN_ORDER_LAMPORTS = 12_000_000  # keep round trips above the 0.01 SOL guardrail

# --- exit rules --------------------------------------------------------------
TAKE_PROFIT = 0.28             # +28% vs cost: sell into strength
TRAIL_DROP = 0.1              # -10% from post-entry peak value
HARD_STOP = -0.09              # -9% vs cost
TIME_STOP_SLOTS = 500         # ~12 minutes
STALE_SLOTS = 200              # no trade for ~3 minutes while held: leave

# per-mint running stats
stats = {}
# mint -> {"entry_slot": int, "peak_ratio": float, "last_trade_slot": int}
held = {}
traded_mints = set()
start_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def new_stat(slot):
    return {
        "created": slot,
        "creator": None,
        "buyers": set(),
        "sellers": set(),
        "buy_vol": 0,
        "sell_vol": 0,
        "creator_buy_vol": 0,
        "creator_sold": False,
        "trades": 0,
        "first_price": None,
        "last_trade_slot": slot,
        "recent": [],  # (slot, signed sol_amount) trimmed to a window
    }


def observe(batch):
    touched = []
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        slot = e["slot"]
        if kind == "CreateEvent":
            st = stats.get(mint) or new_stat(slot)
            st["created"] = slot
            st["creator"] = e.get("creator") or e.get("user")
            stats[mint] = st
            continue
        if kind != "TradeEvent":
            continue
        st = stats.get(mint)
        if st is None:
            st = new_stat(slot)
            stats[mint] = st
        amount = int(e["quote_amount"])
        user = e.get("user")
        st["trades"] += 1
        st["last_trade_slot"] = slot
        if st["creator"] is None:
            st["creator"] = e.get("creator")
        if e["is_buy"]:
            st["buyers"].add(user)
            st["buy_vol"] += amount
            if user == st["creator"]:
                st["creator_buy_vol"] += amount
            st["recent"].append((slot, amount))
        else:
            st["sellers"].add(user)
            st["sell_vol"] += amount
            if user == st["creator"]:
                st["creator_sold"] = True
            st["recent"].append((slot, -amount))
        if len(st["recent"]) > 80:
            st["recent"] = st["recent"][-80:]
        touched.append(mint)
    return touched


def recent_flow(st, slot, window=150):
    buy = sell = 0
    for s, amt in st["recent"]:
        if slot - s <= window:
            if amt > 0:
                buy += amt
            else:
                sell -= amt
    return buy, sell


def entry_score(state, mint, slot, loosen):
    """Return a score if the coin passes every filter, else None."""
    st = stats.get(mint)
    curve = state.curves.get(mint)
    if st is None or curve is None or curve.complete:
        return None
    if mint in held or mint in state.positions or mint in traded_mints:
        return None
    if any(p.order["side"] == "buy" and p.order["mint"] == mint
           for p in state.pending.values()):
        return None
    age = slot - st["created"]
    if age < 3 or age > MAX_AGE_SLOTS:
        return None
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < (2.5 if loosen else MIN_REAL_SOL) or real_sol > MAX_REAL_SOL:
        return None
    if st["creator_sold"]:
        return None
    if len(st["buyers"]) < (5 if loosen else MIN_BUYERS):
        return None
    if st["trades"] < (7 if loosen else MIN_TRADES):
        return None
    if st["buy_vol"] <= 0:
        return None
    ratio = st["buy_vol"] / max(st["sell_vol"], 1)
    if ratio < (1.4 if loosen else MIN_BUY_SELL_RATIO):
        return None
    if st["creator_buy_vol"] > MAX_CREATOR_SHARE * st["buy_vol"]:
        return None
    price = price_of(curve)
    if price <= 0:
        return None
    if st["first_price"] is None:
        st["first_price"] = price
    mult = price / st["first_price"]
    if mult < MIN_PRICE_MULT or mult > MAX_PRICE_MULT:
        return None
    buy_recent, sell_recent = recent_flow(st, slot)
    if buy_recent <= sell_recent:
        return None
    # broad, fast, still-rising demand scores highest
    score = (
        len(st["buyers"]) * 2.0
        + min(ratio, 6.0) * 3.0
        + min(real_sol, 40.0) * 0.35
        + (buy_recent - sell_recent) / SOL * 2.0
        - age / 300.0
    )
    return score


def exits(state, slot):
    orders = []
    for mint, pos in list(state.positions.items()):
        info = held.setdefault(
            mint, {"entry_slot": slot, "peak_ratio": 0.0, "last_trade_slot": slot})
        curve = state.curves.get(mint)
        st = stats.get(mint)
        if st is not None:
            info["last_trade_slot"] = st["last_trade_slot"]
        if curve is None or pos.cost_lamports <= 0:
            continue
        value = pos.token_amount * price_of(curve) * 0.985  # fees/impact haircut
        ratio = value / pos.cost_lamports - 1.0
        info["peak_ratio"] = max(info["peak_ratio"], ratio)
        age = slot - info["entry_slot"]
        reason = None
        if st is not None and st["creator_sold"] and ratio > -0.05:
            reason = "creator_dump"
        elif ratio >= TAKE_PROFIT:
            reason = "take_profit"
        elif info["peak_ratio"] > 0.18 and ratio <= info["peak_ratio"] - TRAIL_DROP:
            reason = "trailing"
        elif ratio <= HARD_STOP:
            reason = "hard_stop"
        elif age >= TIME_STOP_SLOTS:
            reason = "time_stop"
        elif slot - info["last_trade_slot"] >= STALE_SLOTS and age >= STALE_SLOTS:
            reason = "stale"
        if reason and not any(
                p.order["side"] == "sell" and p.order["mint"] == mint
                for p in state.pending.values()):
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": pos.token_amount,
                "max_slippage_bps": 2500,
            })
            held.pop(mint, None)
    # drop bookkeeping for positions that are gone
    for mint in list(held):
        if mint not in state.positions and not any(
                p.order["mint"] == mint for p in state.pending.values()):
            held.pop(mint, None)
    return orders


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    touched = observe(batch)
    # remember first prices for coins we may evaluate later
    for mint in touched:
        st = stats[mint]
        if st["first_price"] is None:
            curve = state.curves.get(mint)
            if curve is not None:
                p = price_of(curve)
                if p > 0:
                    st["first_price"] = p
    for f in batch["fills"]:
        if f.get("status") == "filled" and f.get("side") == "buy":
            traded_mints.add(f["mint"])
            held.setdefault(f["mint"], {
                "entry_slot": slot, "peak_ratio": 0.0, "last_trade_slot": slot})

    orders = exits(state, slot)
    max_orders = state.hello["caps"]["max_orders_per_batch"]
    max_positions = state.hello["caps"]["max_open_positions"]
    # positions freeing up this batch do not count yet; be conservative
    slots_free = max_positions - state.committed_position_count()
    if slots_free <= 0 or len(orders) >= max_orders:
        return orders[:max_orders]

    # guardrail: at least 20 distinct mints round-tripped; loosen late if short
    elapsed = slot - start_slot
    loosen = len(traded_mints) < 24 and elapsed > 30000

    candidates = []
    seen = set()
    for mint in touched:
        if mint in seen:
            continue
        seen.add(mint)
        score = entry_score(state, mint, slot, loosen)
        if score is not None:
            candidates.append((score, mint))
    candidates.sort(reverse=True)

    free_cash = state.free_cash_lamports()
    for score, mint in candidates:
        if slots_free <= 0 or len(orders) >= max_orders:
            break
        cap = state.max_buy_lamports(mint)
        size = min(cap, int(TARGET_SOL * SOL), free_cash - 2_000_000)
        if size < MIN_ORDER_LAMPORTS:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": size,
            "max_slippage_bps": 1500,
        })
        free_cash -= size + state.tx_fee_lamports()
        slots_free -= 1
        held.setdefault(mint, {
            "entry_slot": slot, "peak_ratio": 0.0, "last_trade_slot": slot})
    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
