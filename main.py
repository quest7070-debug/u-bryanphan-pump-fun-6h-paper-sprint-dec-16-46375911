"""Second Breath: a pump.fun paper bot that refuses the first gasp.

Most young coins spike once, on a handful of wallets, and that first
vertical move is where a late buyer becomes exit liquidity. This bot
never buys the spike. It watches each new curve's price (virtual quote
over virtual token reserves), remembers the peak, and only considers a
coin after price has exhaled -- a 12% to 45% pullback from that peak --
while a broad set of distinct buyers is still present and buy flow
still outweighs sell flow. In other words it buys the second breath,
not the first gasp, and only in small seats.

Exits are deliberately impatient: a modest take-profit, a tight stop,
a trailing give-back once the position has risen, a time stop, a
quiet-curve stop, or an exit when sellers take the flow lead. Late in
the six-hour window the entry bar lowers and seats shrink to filler
size so the twenty-coin round-trip guardrail is met with pocket
change rather than with desperate late bets.

Deterministic throughout: no clock, no randomness, every candidate
list sorted by score then mint, every exit list sorted by mint. The
hello/batch/orders/slot protocol is handled by vendor/makefun_bot.py;
this file only decides orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
BIG_SEAT = 80_000_000        # 0.08 SOL, only for the broadest second breaths
SEAT = 40_000_000            # 0.04 SOL, the ordinary seat
FILLER_SEAT = 15_000_000     # 0.015 SOL, late guardrail filler (floor is 0.01)
MIN_SEAT = 12_000_000
SLIPPAGE_BPS = 1500

# Per-mint memory, built only from events this run has seen.
peak_price = {}      # mint -> highest virtual price seen
first_price = {}     # mint -> first virtual price seen
buyers = {}          # mint -> set of buyer wallets
sellers = {}         # mint -> set of seller wallets
buy_flow = {}        # mint -> lamports bought by others
sell_flow = {}       # mint -> lamports sold by others
last_trade = {}      # mint -> slot of its latest trade
entered = set()      # mints already bought; never re-enter one
held_since = {}      # held mint -> slot first noticed held
best_ratio = {}      # held mint -> best value/cost ratio seen
start_slot = [None]
finished = [0]       # round trips noticed complete


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _remember(state, batch):
    for e in batch["events"]:
        mint = e.get("mint")
        if not mint:
            continue
        if mint not in buyers:
            buyers[mint] = set()
            sellers[mint] = set()
            buy_flow[mint] = 0
            sell_flow[mint] = 0
        if e.get("event") != "TradeEvent":
            continue
        last_trade[mint] = int(e.get("slot") or state.slot)
        amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
        user = e.get("user") or ""
        if e.get("is_buy"):
            if user:
                buyers[mint].add(user)
            buy_flow[mint] += amount
        else:
            if user:
                sellers[mint].add(user)
            sell_flow[mint] += amount
        p = _price(state.curves.get(mint))
        if p > 0:
            if mint not in first_price:
                first_price[mint] = p
            if p > peak_price.get(mint, 0.0):
                peak_price[mint] = p


def _ratio(state, mint, holding):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0 or holding.cost_lamports <= 0:
        return 1.0
    value = holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves
    return value / holding.cost_lamports


def _exits(state, orders, budget):
    for mint in list(held_since):
        if mint not in state.positions:
            del held_since[mint]
            best_ratio.pop(mint, None)
            finished[0] += 1
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        if mint not in held_since:
            held_since[mint] = state.slot
            best_ratio[mint] = 1.0
        r = _ratio(state, mint, holding)
        if r > best_ratio[mint]:
            best_ratio[mint] = r
        age = state.slot - held_since[mint]
        quiet = state.slot - last_trade.get(mint, state.slot)
        sellers_lead = sell_flow.get(mint, 0) > buy_flow.get(mint, 0) * 0.6
        leave = (
            r >= 1.30
            or r <= 0.88
            or (best_ratio[mint] >= 1.18 and r <= best_ratio[mint] * 0.92)
            or age >= 1800
            or (age >= 300 and quiet >= 400)
            or (age >= 120 and sellers_lead and r < 1.02)
        )
        curve = state.curves.get(mint)
        if leave and curve is not None and not curve.complete and budget > 0:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            budget -= 1
    return budget


def _breath(state, mint, late, very_late):
    """Score a mint's second breath, or None if it has not exhaled yet."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or curve.created_slot is None:
        return None
    age = state.slot - curve.created_slot
    if age < 60 or age > (9000 if very_late else 6000 if late else 3500):
        return None
    if state.slot - last_trade.get(mint, state.slot) > 300:
        return None            # stale price: the breath we see may already be over
    real = curve.real_quote_reserves
    if real < 3 * SOL or real > 45 * SOL:
        return None
    p = _price(curve)
    peak = peak_price.get(mint, 0.0)
    born = first_price.get(mint, 0.0)
    if p <= 0 or peak <= 0 or born <= 0:
        return None
    pullback = 1.0 - p / peak
    lo = 0.04 if very_late else 0.08 if late else 0.12
    if pullback < lo or pullback > 0.45:
        return None
    if p < born * 0.9:            # below where it started: not a breath, a collapse
        return None
    b = len(buyers.get(mint, ()))
    s = len(sellers.get(mint, ()))
    need_b = 4 if very_late else 6 if late else 10
    if b < need_b or s > b:
        return None
    bf = buy_flow.get(mint, 0)
    sf = sell_flow.get(mint, 0)
    share = bf / (bf + sf) if bf + sf > 0 else 0.0
    if share < (0.55 if very_late else 0.62 if late else 0.70):
        return None
    if curve.trades < (8 if very_late else 14 if late else 22):
        return None
    # Prefer broad buyer sets, a real but not fatal pullback, buy-led flow.
    score = b + 40.0 * share - 30.0 * abs(pullback - 0.22)
    return score, b, share


def on_batch(state, batch):
    if start_slot[0] is None:
        start_slot[0] = state.slot
    elapsed = state.slot - start_slot[0]
    _remember(state, batch)

    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = []
    budget = _exits(state, orders, budget)

    # How many distinct coins still owe the guardrail a round trip?
    owing = 24 - (finished[0] + len(state.positions) + len(entered - set(state.positions)))
    late = elapsed > 24000 and owing > 0
    very_late = elapsed > 40000 and owing > 0

    slots = caps["max_open_positions"] - state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    seen = []
    for e in batch["events"]:
        mint = e.get("mint")
        if mint and mint not in seen:
            seen.append(mint)
    ranked = []
    for mint in seen:
        if mint in entered or mint in state.positions:
            continue
        got = _breath(state, mint, late, very_late)
        if got is not None:
            ranked.append((-got[0], mint, got[1], got[2]))
    ranked.sort()

    for _neg, mint, b, share in ranked:
        if budget <= 0 or slots <= 0:
            break
        if len(entered) >= 34 and owing <= 0:
            break
        seat = BIG_SEAT if (b >= 16 and share >= 0.80) else SEAT
        if late or very_late:
            seat = min(seat, FILLER_SEAT) if b < 8 else seat
        amount = min(state.max_buy_lamports(mint), seat)
        if amount < MIN_SEAT or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        entered.add(mint)
        free -= amount + tx
        slots -= 1
        budget -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
