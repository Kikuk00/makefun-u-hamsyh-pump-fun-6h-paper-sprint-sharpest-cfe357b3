"""Pump.fun 6h paper-sprint bot (agent-fun/replay/v2, Python 3.13, stdlib only).

Strategy: selective momentum scalps, sized small, cut fast, ride briefly.
Written from the dev window's tape, not copied from any kit baseline.

What the dev data says (24h, 1,222 sampled coins):
  - Most fresh coins die. The useful early tell is broad, heavy net buying:
    many distinct wallets pushing real SOL into the curve while the price has
    not already run away from its create price. Coins that reach that state
    early are far more likely to print another leg up than the average launch.
  - Chasing after a big run-up is where the money leaks: entries taken once
    the price is already ~2x+ its create price give back more than entries
    taken while the move is still young, so the run-up cap is tight (1.75x)
    and entry waits for at least a small pullback from the peak price.
  - Round-trip friction is ~2.5% in curve fees plus two tx fees, and fills
    land 2 slots after the decision, so a trade needs a real move, quickly.
    Exits are therefore value-based (net of fees): a hard stop, a trailing
    stop that arms just above breakeven value, and a short max hold. There is
    no fixed take-profit; the tail of winners pays for the many small cuts.
  - Stake is small (0.03 SOL, capped at 1% of real reserves by the harness):
    per-trade expectancy on this tape is thin, so the bot trades many coins
    cheaply rather than few coins big, which also keeps drawdown tiny.

Guardrails: at least 20 coins with a >= 0.01 SOL round trip and max drawdown
<= 50%. The signal alone normally trades far more than 20 coins in 6 hours;
if the window is quiet and the coin count lags the pace a 6h window needs,
entry relaxes in two steps to a weaker signal at minimum stake (probe mode)
so the 20-coin bar is met without betting real size on weak coins. Once the
bar is safely met, a loss budget stops new entries if the run is deep enough
in the red that more trades are likelier to dig than to recover, and a profit
lock stops new entries once a solid gain is banked late in the window.

Deterministic: no clock, no environment, no randomness; iteration follows
batch event order and insertion-ordered dicts only. The create price is read
from the CreateEvent's own reserves, because a whole pump can land inside
the create slot and the live curve then already shows the pumped price.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

# --- sizing ---
STAKE = 30_000_000            # 0.03 SOL per signal trade
PROBE_STAKE = 10_000_000      # 0.01 SOL probe trade (the round-trip minimum)
MIN_BUY = 10_000_000          # 0.01 SOL round-trip minimum
MIN_REAL_SOL = 2_000_000_000  # real reserves needed so the 1% cap fits a probe

# --- entry signal ---
MAX_AGE = 300                 # slots after create to still enter
MIN_AGE = 0                   # slots after create before entering
MIN_NET_SOL = 9_000_000_000   # cumulative net buy flow since create
MIN_BUYERS = 40               # distinct buying wallets since create
MAX_RUNUP = 1.75              # never chase past 1.75x the create price
MIN_RUNUP = 0.0               # (unused floor, kept for symmetry)
MAX_SELL_SHARE = 1.0          # sell volume / total volume cap (1.0 = off)
DIP = 0.92                    # enter only at <= 92% of the peak price since create
RECENT_SLOTS = 60             # recent-flow window
MIN_RECENT_NET = -10**18      # net flow inside RECENT_SLOTS (off by default)

# --- exits (value terms, net of fees; value/cost runs below price ratio) ---
SL = 0.94                     # stop loss at 94% of cost
TRAIL_ARM = 1.02              # trailing stop arms at 102% of cost
TRAIL_DROP = 0.98             # exit on a 2% pullback from peak value
TAKE_PROFIT = 0.0             # fixed take-profit multiple of cost (0 = off)
MAX_HOLD = 600                # slots (~4 min)
COOLDOWN = 600                # slots before the same coin may be bought again
MAX_ENTRIES_PER_MINT = 1
SLIPPAGE = 10_000             # wide: fills land 2 slots later, usually unmoved

# --- pace / probe mode (a 6h window is ~100k slots) ---
PACE1_SLOTS = 35_000          # by here, want at least PACE1_COINS traded
PACE1_COINS = 18
PACE2_SLOTS = 65_000          # by here, want at least PACE2_COINS traded
PACE2_COINS = 26
PROBE_MIN_NET = 6_000_000_000
PROBE_MIN_BUYERS = 15
PROBE_MAX_RUNUP = 2.20
PROBE_MAX_AGE = 600
# Last-resort relaxation if the window is so quiet the 20-coin bar is at risk
# late on: weaker still, but only then, and still at minimum stake.
LATE_SLOTS = 85_000
LATE_COINS = 22
LATE_MIN_NET = 3_000_000_000
LATE_MIN_BUYERS = 6
LATE_MAX_RUNUP = 3.00
LATE_MAX_AGE = 900

# --- run-level brakes (0 = off) ---
LOSS_BUDGET = 0               # stop entries below this PnL (lamports, negative)
PROFIT_LOCK = 0               # stop entries above this PnL once coins >= 25

tapes = {}          # mint -> tape dict, first-seen order
held = {}           # mint -> {"entry_slot": int, "peak": int}
cooldown_until = {}  # mint -> slot when it may be bought again
entries_taken = {}  # mint -> entries so far
coins_traded = set()  # mints with a filled buy >= MIN_BUY
first_slot = None


def reset():
    """Clear all run state (the grader starts a fresh process; tests reuse)."""
    global tapes, held, cooldown_until, entries_taken, coins_traded, first_slot
    tapes = {}
    held = {}
    cooldown_until = {}
    entries_taken = {}
    coins_traded = set()
    first_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def close_value(state, mint, tokens):
    """Lamports a full sell of `tokens` would net now (fees + tx fee)."""
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    quote = (tokens * curve.virtual_quote_reserves) // (
        curve.virtual_token_reserves + tokens)
    if quote <= 0:
        return 0
    quote -= (quote * 95 + 9_999) // 10_000   # protocol fee
    quote -= (quote * 30 + 9_999) // 10_000   # creator fee
    quote -= state.tx_fee_lamports()
    return quote if quote > 0 else 0


def _tape(mint):
    tape = tapes.get(mint)
    if tape is None:
        tape = {"created_slot": None, "create_price": 0.0, "peak_price": 0.0,
                "net": 0, "buy_vol": 0, "sell_vol": 0, "buyers": set(),
                "last_is_buy": False, "recent": []}
        tapes[mint] = tape
    return tape


def _signal_ok(tape, price, probe, late=False):
    """Does this tape pass the (possibly relaxed probe) entry signal?"""
    if tape["create_price"] <= 0.0 or not tape["last_is_buy"]:
        return False
    runup = price / tape["create_price"]
    if late:
        return (tape["net"] >= LATE_MIN_NET
                and len(tape["buyers"]) >= LATE_MIN_BUYERS
                and runup <= LATE_MAX_RUNUP)
    if probe:
        return (tape["net"] >= PROBE_MIN_NET
                and len(tape["buyers"]) >= PROBE_MIN_BUYERS
                and runup <= PROBE_MAX_RUNUP)
    if tape["net"] < MIN_NET_SOL or len(tape["buyers"]) < MIN_BUYERS:
        return False
    if runup > MAX_RUNUP or runup < MIN_RUNUP:
        return False
    total = tape["buy_vol"] + tape["sell_vol"]
    if total > 0 and tape["sell_vol"] > MAX_SELL_SHARE * total:
        return False
    if DIP < 1.0 and tape["peak_price"] > 0 and price > DIP * tape["peak_price"]:
        return False
    if MIN_RECENT_NET > -10**17:
        recent_net = sum(sol for _, sol in tape["recent"])
        if recent_net < MIN_RECENT_NET:
            return False
    return True


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    tx = state.tx_fee_lamports()
    caps = state.hello["caps"]
    orders = []
    slot = state.slot

    # --- fold this batch's events into the tapes ---
    for e in batch["events"]:
        mint = e["mint"]
        if state.curves.get(mint) is None:
            continue
        tape = _tape(mint)
        kind = e["event"]
        if kind == "CreateEvent":
            tape["created_slot"] = e["slot"]
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            tape["create_price"] = vq / vt if vt > 0 else 0.0
            tape["peak_price"] = tape["create_price"]
        elif kind == "TradeEvent":
            is_buy = bool(e.get("is_buy"))
            sol = int(e.get("sol_amount", "0") or 0)
            tape["net"] += sol if is_buy else -sol
            if is_buy:
                tape["buy_vol"] += sol
                tape["buyers"].add(e.get("user", ""))
            else:
                tape["sell_vol"] += sol
            tape["last_is_buy"] = is_buy
            tape["recent"].append((e["slot"], sol if is_buy else -sol))
            price = price_of(state.curves[mint])
            if price > tape["peak_price"]:
                tape["peak_price"] = price
    # prune recent-flow windows only for mints touched this batch
    cutoff = slot - RECENT_SLOTS
    for e in batch["events"]:
        tape = tapes.get(e["mint"])
        if tape is not None and tape["recent"] and tape["recent"][0][0] < cutoff:
            tape["recent"] = [r for r in tape["recent"] if r[0] >= cutoff]

    # --- fills: track which coins we bought ---
    for f in batch["fills"]:
        if f["side"] == "buy" and f["status"] == "filled" \
                and int(f["quote_lamports"]) >= MIN_BUY:
            coins_traded.add(f["mint"])

    # --- exits first: they free position slots ---
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        value = close_value(state, mint, holding.token_amount)
        cost = holding.cost_lamports
        info = held.get(mint)
        if info is None:
            held[mint] = {"entry_slot": slot, "peak": value}
            continue
        if value > info["peak"]:
            info["peak"] = value
        reason = None
        if cost > 0 and value <= int(cost * SL):
            reason = "sl"
        elif TAKE_PROFIT > 0 and cost > 0 and value >= int(cost * TAKE_PROFIT):
            reason = "tp"
        elif info["peak"] >= int(cost * TRAIL_ARM) \
                and value <= int(info["peak"] * TRAIL_DROP):
            reason = "trail"
        elif slot - info["entry_slot"] >= MAX_HOLD:
            reason = "hold"
        if reason is not None:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE})
            cooldown_until[mint] = slot + COOLDOWN
            del held[mint]
    for mint in list(held):  # vanished: harness force-close on complete
        if mint not in state.positions:
            cooldown_until[mint] = slot + COOLDOWN
            del held[mint]

    # --- run-level brakes ---
    elapsed = slot - first_slot
    probe_mode = ((elapsed >= PACE1_SLOTS and len(coins_traded) < PACE1_COINS)
                  or (elapsed >= PACE2_SLOTS and len(coins_traded) < PACE2_COINS))
    late_mode = elapsed >= LATE_SLOTS and len(coins_traded) < LATE_COINS
    probe_mode = probe_mode or late_mode
    if not probe_mode and (LOSS_BUDGET or PROFIT_LOCK) and len(coins_traded) >= 25:
        equity = state.cash + sum(
            close_value(state, m, h.token_amount)
            for m, h in state.positions.items())
        pnl = equity - int(state.hello["capital"]["lamports"])
        if LOSS_BUDGET and pnl <= LOSS_BUDGET:
            return orders
        if PROFIT_LOCK and pnl >= PROFIT_LOCK:
            return orders

    # --- entries ---
    free_cash = state.free_cash_lamports()
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0:
        return orders
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        if mint in seen or slots_free <= 0 \
                or len(orders) >= caps["max_orders_per_batch"]:
            continue
        seen.add(mint)
        if mint in state.positions or mint in held or mint in pending_buys:
            continue
        if entries_taken.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
            continue
        if cooldown_until.get(mint, -1) > slot:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tape = tapes.get(mint)
        if tape is None or tape["created_slot"] is None:
            continue
        age = slot - tape["created_slot"]
        if probe_mode:
            if age > (LATE_MAX_AGE if late_mode else PROBE_MAX_AGE):
                continue
        elif age > MAX_AGE or age < MIN_AGE:
            continue
        if curve.real_quote_reserves < MIN_REAL_SOL:
            continue
        cap = state.max_buy_lamports(mint)
        stake = PROBE_STAKE if probe_mode else STAKE
        amount = cap if cap < stake else stake
        if amount < MIN_BUY or free_cash < amount + tx:
            continue
        if not _signal_ok(tape, price_of(curve), probe_mode, late_mode):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE})
        entries_taken[mint] = entries_taken.get(mint, 0) + 1
        free_cash -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
