"""Deterministic pump.fun paper-replay bot (agent-fun/replay/v2).

Own strategy: confirmed early momentum with hard exits.
- Track every coin from its CreateEvent: distinct buyers, buy/sell flow,
  creator behaviour, price versus the create price.
- Enter only young coins that already show broad, buy-dominated flow and a
  meaningful real reserve (so the 1%-of-reserve order cap still allows a
  useful stake), with no creator sell seen.
- Exit a whole position on take-profit, stop-loss, a trailing give-back
  after a good run, a time stop, or when flow turns sell-dominated.
No clock, no randomness, no network: decisions depend only on batch data,
iterated in batch/insertion order, so two runs produce identical orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry filters
MAX_AGE_SLOTS = 450            # ~3 minutes at ~0.4s/slot
MIN_TRADES = 6
MIN_BUYERS = 4
MIN_REAL_RESERVE = 2 * SOL     # order cap (1%) then >= 0.02 SOL
MIN_PRICE_RATIO = 1.05         # up at least 5% from create
MAX_PRICE_RATIO = 2.5          # not already vertical
MIN_BUY_SHARE = 0.65           # buy SOL / total SOL flow
MAX_SINGLE_BUYER_SHARE = 0.45
CREATOR_MIN_BUY = SOL // 20    # creator put in at least 0.05 SOL
CREATOR_MAX_BUY = 2 * SOL

# Sizing / exits
STAKE = SOL * 3 // 20               # 0.15 SOL target, capped by the harness cap
MIN_STAKE = SOL // 50          # 0.02 SOL; also clears the 0.01 round-trip bar
TAKE_PROFIT = 1.22
STOP_LOSS = 0.92
TRAIL_ARM = 1.12
TRAIL_GIVEBACK = 0.93          # sell if price falls to 93% of peak once armed
TIME_STOP_SLOTS = 1200         # ~8 minutes
SLIPPAGE_BPS = 1500


class Coin:
    __slots__ = (
        "mint", "created_slot", "creator", "create_price", "buyers",
        "buyer_sol", "buy_sol", "sell_sol", "trades", "creator_buy",
        "creator_sold", "recent", "entered_slot", "peak_ratio", "done",
    )

    def __init__(self, mint, slot, creator, price):
        self.mint = mint
        self.created_slot = slot
        self.creator = creator
        self.create_price = price
        self.buyers = set()
        self.buyer_sol = {}
        self.buy_sol = 0
        self.sell_sol = 0
        self.trades = 0
        self.creator_buy = 0
        self.creator_sold = False
        self.recent = []        # (is_buy, sol) of the last trades, oldest first
        self.entered_slot = None
        self.peak_ratio = 1.0
        self.done = False       # already traded or permanently skipped


coins = {}                      # mint -> Coin, insertion ordered


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(batch):
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                coins[mint] = Coin(mint, e["slot"], e.get("creator"),
                                   vq / vt if vt else 0.0)
            continue
        coin = coins.get(mint)
        if coin is None:
            continue
        if kind == "CompleteEvent":
            coin.done = True
            continue
        if kind != "TradeEvent":
            continue
        sol = int(e["sol_amount"])
        user = e.get("user")
        coin.trades += 1
        if e["is_buy"]:
            coin.buy_sol += sol
            if user:
                coin.buyers.add(user)
                coin.buyer_sol[user] = coin.buyer_sol.get(user, 0) + sol
            if user and user == coin.creator:
                coin.creator_buy += sol
        else:
            coin.sell_sol += sol
            if user and user == coin.creator:
                coin.creator_sold = True
        coin.recent.append((bool(e["is_buy"]), sol))
        if len(coin.recent) > 12:
            coin.recent.pop(0)


def recent_buy_share(coin):
    total = sum(s for _, s in coin.recent)
    if total <= 0:
        return 0.0
    return sum(s for b, s in coin.recent if b) / total


def entry_ok(state, coin, slot):
    if coin.done or coin.entered_slot is not None:
        return False
    if slot - coin.created_slot > MAX_AGE_SLOTS:
        coin.done = True
        return False
    if coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS:
        return False
    if coin.creator_sold:
        coin.done = True
        return False
    if not (CREATOR_MIN_BUY <= coin.creator_buy <= CREATOR_MAX_BUY):
        return False
    total = coin.buy_sol + coin.sell_sol
    if total <= 0 or coin.buy_sol / total < MIN_BUY_SHARE:
        return False
    if recent_buy_share(coin) < 0.6:
        return False
    if coin.buyer_sol and max(coin.buyer_sol.values()) > MAX_SINGLE_BUYER_SHARE * coin.buy_sol:
        return False
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete or curve.real_quote_reserves < MIN_REAL_RESERVE:
        return False
    if coin.create_price <= 0:
        return False
    ratio = price_of(curve) / coin.create_price
    if ratio < MIN_PRICE_RATIO:
        return False
    if ratio > MAX_PRICE_RATIO:
        coin.done = True
        return False
    return True


def exit_orders(state, slot, budget):
    """Whole-position exits for held coins; budget = orders left this batch."""
    orders = []
    for mint in list(state.positions):
        if len(orders) >= budget:
            break
        holding = state.positions[mint]
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if holding.token_amount <= 0 or curve is None or curve.complete:
            continue
        value = holding.token_amount * price_of(curve)
        if holding.cost_lamports <= 0:
            continue
        ratio = value / holding.cost_lamports
        if coin is not None and ratio > coin.peak_ratio:
            coin.peak_ratio = ratio
        peak = coin.peak_ratio if coin is not None else ratio
        held_slots = slot - coin.entered_slot if coin is not None and coin.entered_slot is not None else 0
        flow_bad = coin is not None and coin.trades >= MIN_TRADES and recent_buy_share(coin) < 0.35
        if (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or (peak >= TRAIL_ARM and ratio <= peak * TRAIL_GIVEBACK)
            or held_slots >= TIME_STOP_SLOTS
            or (flow_bad and ratio < 1.02)
        ):
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            if coin is not None:
                coin.done = True
    return orders


def on_batch(state, batch):
    observe(batch)
    slot = batch["slot"]
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]

    orders = exit_orders(state, slot, max_orders)
    selling = {o["mint"] for o in orders}

    slots_free = caps["max_open_positions"] - state.committed_position_count() + len(selling)
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    # Candidates in creation order; strongest buy share first is avoided so
    # ordering stays a simple deterministic scan.
    for coin in list(coins.values()):
        if len(orders) >= max_orders or slots_free <= 0:
            break
        if coin.mint in state.positions or coin.mint in selling:
            continue
        if not entry_ok(state, coin, slot):
            continue
        cap = state.max_buy_lamports(coin.mint)
        amount = min(cap, STAKE)
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": coin.mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        coin.entered_slot = slot
        coin.peak_ratio = 1.0
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
