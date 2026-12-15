"""Local replay simulator for main.py against a kit dev dataset.

Approximates the house harness from the published rules: 10 SOL capital,
max 5 open positions, each buy capped at 1% of the coin's real SOL reserve,
2-slot latency between deciding an order and its fill, 125 bps trading fee
(95 protocol + 30 creator) on each side, and a 0.000105 SOL transaction fee
per order sent. Fills use constant-product bonding-curve math on the latest
known reserves; a later chain event for a coin overwrites its reserves with
the chain state (our paper fills are not on chain). Positions on completed
curves and any positions left at the end are closed at the last curve price
minus the sell fee.

Usage:
  python3 tools/sim.py <kit-dir> [--slice START_FRAC END_FRAC]
                       [--fee-mult 2] [--params '{"take_profit": 0.2}']
Prints one JSON object with net PnL, distinct round-trip coins, fills,
rejections, max drawdown and per-coin PnL concentration.
"""

import argparse
import gzip
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main as bot  # noqa: E402

LAMPORTS = 1_000_000_000
CAPITAL = 10 * LAMPORTS
TX_FEE = 105_000
FEE_BPS = 125
LATENCY = 2


def load_events(kit):
    events = []
    events_dir = os.path.join(kit, "dataset", "events")
    for name in sorted(os.listdir(events_dir)):
        if not name.endswith(".ndjson.gz"):
            continue
        with gzip.open(os.path.join(events_dir, name), "rt") as fh:
            for line in fh:
                events.append(json.loads(line))
    events.sort(key=lambda e: (e["slot"], e.get("chain_seq", 0)))
    return events


def hello():
    return {
        "type": "hello",
        "protocol": "agent-fun/replay/v2",
        "seed": "1",
        "capital": {"lamports": str(CAPITAL)},
        "caps": {
            "max_open_positions": 5,
            "max_order_bps_of_real_reserve": 100,
            "max_orders_per_batch": 16,
            "shorts": False,
            "leverage": False,
        },
        "latency_slots": LATENCY,
        "fees": {
            "protocol_bps_fallback": 95,
            "creator_bps_fallback": 30,
            "base_fee_lamports": "5000",
            "priority_fee_lamports": "100000",
            "failed_tx_bps": 200,
        },
    }


class Curve:
    __slots__ = ("vq", "vt", "real", "complete")

    def __init__(self):
        self.vq = 0
        self.vt = 0
        self.real = 0
        self.complete = False

    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0


def simulate(events, params=None, fee_mult=1.0):
    strategy = bot.Strategy(hello(), params=params)
    fee_bps = FEE_BPS * fee_mult
    cash = CAPITAL
    holdings = {}       # mint -> [tokens, cost_lamports]
    curves = {}
    pending = []        # (exec_slot, order, decision_price)
    fills_out = []      # fills to deliver in the next batch
    stats = {
        "orders": 0, "fills": 0, "rejected": 0, "reject_reasons": {},
        "buy_fills": 0, "sell_fills": 0,
    }
    coin_pnl = defaultdict(int)
    coin_buy_quote = defaultdict(int)
    coin_sold = set()
    peak_equity = CAPITAL
    max_dd = 0.0
    seq = 0

    def curve(mint):
        c = curves.get(mint)
        if c is None:
            c = Curve()
            curves[mint] = c
        return c

    def record_fill(order, slot, status, reason, quote, tokens, fee):
        fills_out.append({
            "client_id": order["client_id"], "mint": order["mint"],
            "side": order["side"], "status": status, "reason": reason,
            "decided_slot": order["_decided"], "slot": slot,
            "quote_lamports": str(int(quote)),
            "token_amount": str(int(tokens)),
            "fee_lamports": str(int(fee)),
            "tx_fee_lamports": str(TX_FEE),
            "fee_fallback": False,
        })

    def reject(order, slot, reason):
        stats["rejected"] += 1
        stats["reject_reasons"][reason] = stats["reject_reasons"].get(reason, 0) + 1
        record_fill(order, slot, "rejected", reason, 0, 0, 0)

    def execute(order, slot, decision_price):
        nonlocal cash
        mint = order["mint"]
        c = curve(mint)
        cash -= TX_FEE
        if c.complete or c.vt <= 0 or c.vq <= 0:
            return reject(order, slot, "token_complete")
        if order["side"] == "buy":
            quote = int(order["quote_lamports"])
            cap = c.real * 100 // 10_000
            if quote > cap:
                return reject(order, slot, "max_order_size")
            if mint not in holdings and len(holdings) >= 5:
                return reject(order, slot, "max_open_positions")
            if cash < quote:
                return reject(order, slot, "insufficient_cash")
            fee = int(quote * fee_bps // 10_000)
            net = quote - fee
            tokens = c.vt - (c.vt * c.vq) // (c.vq + net)
            if tokens <= 0:
                return reject(order, slot, "zero_amount")
            fill_price = quote / tokens
            if decision_price > 0 and fill_price > decision_price * (
                    1 + order["max_slippage_bps"] / 10_000):
                return reject(order, slot, "max_slippage")
            c.vq += net
            c.vt -= tokens
            c.real += net
            cash -= quote
            pos = holdings.setdefault(mint, [0, 0])
            pos[0] += tokens
            pos[1] += quote
            coin_buy_quote[mint] += quote
            stats["fills"] += 1
            stats["buy_fills"] += 1
            record_fill(order, slot, "filled", None, quote, tokens, fee)
        else:
            tokens = int(order["token_amount"])
            pos = holdings.get(mint)
            if pos is None or pos[0] < tokens or tokens <= 0:
                return reject(order, slot, "insufficient_tokens")
            gross = c.vq * tokens // (c.vt + tokens)
            if gross > c.real:
                gross = c.real
            fee = int(gross * fee_bps // 10_000)
            proceeds = gross - fee
            fill_price = proceeds / tokens if tokens else 0
            if decision_price > 0 and fill_price < decision_price * (
                    1 - order["max_slippage_bps"] / 10_000):
                return reject(order, slot, "max_slippage")
            c.vq -= gross
            c.vt += tokens
            c.real -= gross
            cash += proceeds
            cost_share = pos[1] * tokens // pos[0]
            coin_pnl[mint] += proceeds - cost_share
            pos[0] -= tokens
            pos[1] -= cost_share
            if pos[0] == 0:
                del holdings[mint]
                coin_sold.add(mint)
            stats["fills"] += 1
            stats["sell_fills"] += 1
            record_fill(order, slot, "filled", None, proceeds, tokens, fee)

    def close_position(mint, slot, tag):
        """Harness-style close (complete/flatten) at last curve price."""
        nonlocal cash
        pos = holdings.get(mint)
        if pos is None:
            return
        c = curve(mint)
        tokens, cost = pos
        gross = c.vq * tokens // (c.vt + tokens) if c.vt > 0 else 0
        if gross > c.real:
            gross = c.real
        fee = int(gross * fee_bps // 10_000)
        proceeds = gross - fee
        cash += proceeds
        coin_pnl[mint] += proceeds - cost
        coin_sold.add(mint)
        del holdings[mint]
        fills_out.append({
            "client_id": tag, "mint": mint, "side": "sell",
            "status": "filled", "reason": None, "decided_slot": slot,
            "slot": slot, "quote_lamports": str(int(proceeds)),
            "token_amount": str(int(tokens)), "fee_lamports": str(int(fee)),
            "tx_fee_lamports": "0", "fee_fallback": False,
        })

    by_slot = defaultdict(list)
    for e in events:
        by_slot[e["slot"]].append(e)

    for slot in sorted(by_slot):
        # Orders decided LATENCY slots ago fill against reserves as of the
        # end of the previous batch.
        still = []
        for exec_slot, order, dprice in pending:
            if exec_slot <= slot:
                execute(order, slot, dprice)
            else:
                still.append((exec_slot, order, dprice))
        pending = still

        batch_events = by_slot[slot]
        for e in batch_events:
            c = curve(e["mint"])
            if e["event"] == "CreateEvent":
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real = 0
            elif e["event"] == "TradeEvent":
                c.vq = int(e["virtual_quote_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real = int(e["real_quote_reserves"])
            else:
                c.complete = True
                close_position(e["mint"], slot, "_complete_0")

        batch = {
            "type": "batch", "seq": seq, "slot": slot,
            "events": batch_events, "marks": [], "fills": fills_out,
            "account": {
                "cash_lamports": str(cash),
                "positions": [
                    {"mint": m, "token_amount": str(v[0]),
                     "cost_lamports": str(v[1])}
                    for m, v in sorted(holdings.items())
                ],
            },
        }
        fills_out = []
        seq += 1
        orders = strategy.on_batch(batch)
        stats["orders"] += len(orders)
        for order in orders:
            order = dict(order)
            order["_decided"] = slot
            info = strategy.mints.get(order["mint"])
            dprice = info.price() if info is not None else 0.0
            pending.append((slot + LATENCY, order, dprice))

        equity = cash
        for mint, (tokens, _cost) in holdings.items():
            c = curve(mint)
            if c.vt > 0:
                gross = c.vq * tokens // (c.vt + tokens)
                equity += min(gross, c.real) * (1 - fee_bps / 10_000)
        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > 0:
            dd = (peak_equity - equity) / peak_equity
            if dd > max_dd:
                max_dd = dd

    last_slot = max(by_slot) if by_slot else 0
    for exec_slot, order, dprice in pending:
        execute(order, last_slot, dprice)
    for mint in sorted(list(holdings)):
        close_position(mint, last_slot, "_flatten_0")

    round_trips = [m for m in coin_sold
                   if coin_buy_quote[m] >= 10_000_000]
    pnls = sorted(coin_pnl.values(), reverse=True)
    return {
        "net_pnl_sol": round((cash - CAPITAL) / LAMPORTS, 6),
        "final_cash_sol": round(cash / LAMPORTS, 6),
        "distinct_round_trips": len(round_trips),
        "coins_traded": len(coin_buy_quote),
        "max_drawdown": round(max_dd, 4),
        "top3_coin_pnl_sol": round(sum(pnls[:3]) / LAMPORTS, 6),
        "pnl_without_top3_sol": round(
            (cash - CAPITAL - sum(pnls[:3])) / LAMPORTS, 6),
        **stats,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("kit")
    ap.add_argument("--slice", nargs=2, type=float, default=[0.0, 1.0])
    ap.add_argument("--fee-mult", type=float, default=1.0)
    ap.add_argument("--params", default=None)
    args = ap.parse_args()
    events = load_events(args.kit)
    if events:
        lo = events[0]["slot"]
        hi = events[-1]["slot"]
        start = lo + (hi - lo) * args.slice[0]
        end = lo + (hi - lo) * args.slice[1]
        events = [e for e in events if start <= e["slot"] < end] \
            if args.slice[1] < 1.0 else \
            [e for e in events if start <= e["slot"] <= end]
    params = json.loads(args.params) if args.params else None
    result = simulate(events, params=params, fee_mult=args.fee_mult)
    result["events"] = len(events)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
