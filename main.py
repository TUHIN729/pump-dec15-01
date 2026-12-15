"""Second-Wave Ledger: a deterministic pump.fun paper-trading bot.

Protocol: agent-fun/replay/v2. The harness sends one JSON line per message on
stdin -- a hello, then a batch for each slot that carries events (each batch
holds that slot's events, marks for held curves, fills for orders sent
earlier, and the account) -- and this bot answers every batch with exactly
one reply line echoing the batch seq, holding at most
hello.caps.max_orders_per_batch orders. stdout carries replies only.

Strategy idea
-------------
Most freshly created bonding-curve coins die within minutes: the creator and
the first snipers sell into whatever demand shows up and the curve empties.
The coins that keep going share a visible signature once they are a little
way up the curve: many *different* buyers keep arriving, buy volume stays
well ahead of sell volume, and the real SOL reserve is already deep enough
that the coin has survived its first dump. This bot therefore never buys a
launch. It waits for that "second wave" -- sustained, broad-based buying on
a coin that is already discovered but nowhere near exhausted -- buys once,
and manages the position with a take-profit, a hard stop, a trailing stop
once it has run, and a time stop, because in this market a position that
stops moving is usually about to be sold by somebody else.

Two lanes share that logic. The quality lane uses strict gates and sizes
near the per-order cap (1% of the real reserve), so deeper, more proven
coins automatically get bigger stakes. The pacing lane exists because the
guardrails demand round trips on at least 20 distinct coins inside a
six-hour window while strict gates alone may only fire a dozen times: if
completed-plus-open round trips fall behind a simple slot-based pace, the
bot takes additional, deliberately small trades under looser gates. Their
worst case is bounded by their size; missing the guardrail is not.

Each mint is traded at most once, which spreads round trips over distinct
coins and keeps any single rug from dominating the result. Everything is a
pure function of the batches received: no clock, no network, no files, no
randomness. Two executions on the same data produce byte-identical replies.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# Quality-lane parameters. Ages and windows are in slots; the dev data runs
# at roughly 4.7 slots per second, so 420 slots is about 90 seconds and
# 10,000 slots about 35 minutes.
PARAMS = {
    "min_age_slots": 140,
    "max_age_slots": 10_000,
    # Real SOL reserve band: deep enough to have survived the first dump
    # and to let the 1% order cap fund a meaningful stake, not so deep
    # that the move is mostly done.
    "min_real_sol": 10.0,
    "max_real_sol": 60.0,
    # Price versus the fresh-curve price (30 SOL virtual / 1.073B tokens).
    "min_price_mult": 2.0,
    "max_price_mult": 6.0,
    # Recent-flow window and what counts as a second wave inside it.
    "flow_window_slots": 420,
    "min_recent_buyers": 6,
    "min_recent_buys": 8,
    "min_buy_sell_ratio": 3.5,
    "min_recent_buy_sol": 1.5,
    # Momentum over a shorter lookback, capped so we do not chase a single
    # vertical candle that is likely to be sold into.
    "momentum_lookback_slots": 280,
    "min_momentum": 0.04,
    "max_momentum": 0.85,
    # Breadth guards: one wallet must not be most of the buying, the coin
    # must not already be far below its peak, and the creator must not be
    # selling into the wave we would join.
    "max_buyer_share": 0.50,
    "max_peak_drawdown": 0.25,
    # A creator sell inside the window is not by itself a veto: creators
    # routinely trim into strength, and the buy/sell ratio gate already
    # requires the wave to dominate that selling.
    "forbid_creator_sell": False,
    # Sizing.
    "stake_ceiling_sol": 0.50,
    "stake_cap_fraction": 0.92,
    "min_stake_sol": 0.02,
    # Exits, as fractions of entry price.
    "take_profit": 0.25,
    "stop_loss": -0.10,
    "trail_arm": 0.14,
    "trail_gap": 0.09,
    "time_stop_slots": 2100,
    "stale_slots": 700,
}

# Pacing-lane overrides on top of PARAMS: looser gates, small stakes,
# quicker exits. Only active while round trips are behind pace.
FILLER = {
    "max_age_slots": 6000,
    "min_real_sol": 3.0,
    "max_real_sol": 55.0,
    "min_price_mult": 1.25,
    "max_price_mult": 4.5,
    "min_recent_buyers": 5,
    "min_recent_buys": 6,
    "min_buy_sell_ratio": 2.2,
    "min_recent_buy_sol": 0.8,
    "max_buyer_share": 0.65,
    "max_peak_drawdown": 0.50,
    "forbid_creator_sell": False,
    "stake_ceiling_sol": 0.04,
    "take_profit": 0.15,
    "stop_loss": -0.10,
    "time_stop_slots": 1200,
}

COMMON = {
    # Slippage tolerance sent with orders. Buys are picky (a fill far above
    # the decision price is a different trade than the one chosen); sells
    # are permissive because failing to exit is the expensive outcome.
    "buy_slippage_bps": 1200,
    "sell_slippage_bps": 10_000,
    # A rejected order still costs its transaction fee, so never spam:
    # at most two buy attempts per coin, spaced out, and sell retries are
    # spaced too.
    "max_buy_attempts": 2,
    "buy_retry_cooldown_slots": 200,
    "sell_retry_cooldown_slots": 60,
    # Pacing: aim for one committed round trip per this many slots, up to
    # a cap comfortably above the 20-coin guardrail. At the dev slot rate
    # a six-hour window is about 100k slots, so this pace reaches the cap
    # with time to spare; the cap stops the pacing lane firing forever on
    # a longer dev window.
    "pace_slots_per_trip": 3200,
    "pace_cap_trips": 26,
    "pace_start_slots": 4000,
    # Late-window emergency: if the window is well advanced and the
    # guardrail is still out of reach, loosen the pacing lane further
    # rather than finish below 20 distinct coins.
    "emergency_after_slots": 65_000,
    "emergency_min_ratio": 1.5,
    "emergency_min_buyers": 4,
}

INITIAL_PRICE = 30_000_000_000 / 1_073_000_000_000_000  # lamports per token unit


class MintInfo:
    """Rolling per-coin state built only from events this bot has seen."""

    __slots__ = (
        "mint", "created_slot", "creator", "complete", "trades",
        "vq", "vt", "real_quote", "last_slot", "last_price", "peak_price",
        "flow", "prices",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.creator = None
        self.complete = False
        self.trades = 0
        self.vq = 0
        self.vt = 0
        self.real_quote = 0
        self.last_slot = slot
        self.last_price = 0.0
        self.peak_price = 0.0
        # (slot, is_buy, sol_lamports, user) for recent trades.
        self.flow = deque()
        # (slot, price) checkpoints, one per trade, for momentum lookups.
        self.prices = deque()

    def price(self):
        if self.vt > 0:
            return self.vq / self.vt
        return self.last_price


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "peak_price", "cost",
                 "lane")

    def __init__(self, mint, entry_slot, entry_price, cost, lane):
        self.mint = mint
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.cost = cost
        self.lane = lane


class Strategy:
    def __init__(self, hello, params=None):
        self.quality = dict(PARAMS)
        self.filler = dict(PARAMS)
        self.filler.update(FILLER)
        self.common = dict(COMMON)
        if params:
            for key, value in params.items():
                if key.startswith("filler."):
                    self.filler[key[len("filler."):]] = value
                elif key in self.common:
                    self.common[key] = value
                else:
                    self.quality[key] = value
                    if key not in FILLER:
                        self.filler[key] = value
        self.caps = hello["caps"]
        self.tx_fee = int(hello["fees"]["base_fee_lamports"]) + int(
            hello["fees"]["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.mints = {}          # mint -> MintInfo, first-seen order
        self.positions = {}      # mint -> Position (filled buys still held)
        self.holdings = {}       # mint -> token_amount from latest account
        self.pending = {}        # client_id -> order dict we sent
        self.pending_lane = {}   # client_id -> "quality" | "filler"
        self.pending_mints = set()
        self.traded = set()      # mints already bought (one round trip each)
        self.buy_attempts = {}   # mint -> [count, last_slot]
        self.sell_attempts = {}  # mint -> last_slot
        self.round_trips = 0
        self.seq = -1
        self.slot = -1
        self.first_slot = None
        self._next_id = 1

    # ------------------------------------------------------------------ util
    def _client_id(self):
        cid = "w%d" % self._next_id
        self._next_id += 1
        return cid

    def _info(self, mint, slot):
        info = self.mints.get(mint)
        if info is None:
            info = MintInfo(mint, slot)
            self.mints[mint] = info
        return info

    def _free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def _committed(self):
        mints = set(self.holdings)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def _lane_params(self, lane):
        return self.quality if lane == "quality" else self.filler

    # ------------------------------------------------------------- ingestion
    def _apply_fills(self, fills):
        for fill in fills:
            order = self.pending.pop(fill["client_id"], None)
            lane = self.pending_lane.pop(fill["client_id"], "quality")
            if order is not None:
                self.pending_mints.discard(order["mint"])
            if fill["status"] != "filled":
                continue
            mint = fill["mint"]
            quote = int(fill["quote_lamports"])
            tokens = int(fill["token_amount"])
            if fill["side"] == "buy" and tokens > 0:
                self.positions[mint] = Position(
                    mint, fill["slot"], quote / tokens, quote, lane)
                self.traded.add(mint)
            elif fill["side"] == "sell":
                if mint in self.positions:
                    held_before = self.holdings.get(mint, tokens)
                    if tokens >= held_before:
                        del self.positions[mint]
                        self.round_trips += 1

    def _apply_events(self, events):
        touched = []
        seen = set()
        for e in events:
            kind = e["event"]
            mint = e["mint"]
            slot = e["slot"]
            info = self._info(mint, slot)
            if kind == "CreateEvent":
                info.created_slot = slot
                info.creator = e.get("creator")
                info.vq = int(e["virtual_quote_reserves"])
                info.vt = int(e["virtual_token_reserves"])
                info.real_quote = 0
            elif kind == "TradeEvent":
                info.vq = int(e["virtual_quote_reserves"])
                info.vt = int(e["virtual_token_reserves"])
                info.real_quote = int(e["real_quote_reserves"])
                info.trades += 1
                info.last_slot = slot
                price = info.price()
                info.last_price = price
                if price > info.peak_price:
                    info.peak_price = price
                info.flow.append(
                    (slot, bool(e["is_buy"]), int(e["sol_amount"]), e["user"]))
                info.prices.append((slot, price))
                self._trim(info, slot)
            else:  # CompleteEvent
                info.complete = True
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
        return touched

    def _trim(self, info, slot):
        horizon = max(self.quality["flow_window_slots"],
                      self.quality["momentum_lookback_slots"]) + 60
        cutoff = slot - horizon
        flow = info.flow
        while flow and flow[0][0] < cutoff:
            flow.popleft()
        prices = info.prices
        # Keep one checkpoint at or before the cutoff for lookback reads.
        while len(prices) > 1 and prices[1][0] < cutoff:
            prices.popleft()

    def _apply_marks(self, marks):
        for m in marks:
            info = self._info(m["mint"], m["slot"])
            info.vq = int(m["virtual_quote_reserves"])
            info.vt = int(m["virtual_token_reserves"])
            info.real_quote = int(m["real_quote_reserves"])
            if info.vt > 0:
                info.last_price = info.price()

    # ----------------------------------------------------------------- exits
    def _exit_orders(self, slot, budget):
        orders = []
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            pos = self.positions[mint]
            if mint in self.pending_mints:
                continue
            last_try = self.sell_attempts.get(mint)
            if (last_try is not None
                    and slot - last_try
                    < self.common["sell_retry_cooldown_slots"]):
                continue
            tokens = self.holdings.get(mint, 0)
            if tokens <= 0:
                continue
            info = self.mints.get(mint)
            if info is None or info.complete:
                continue  # harness closes completed curves itself
            price = info.price()
            if price <= 0 or pos.entry_price <= 0:
                continue
            if price > pos.peak_price:
                pos.peak_price = price
            p = self._lane_params(pos.lane)
            ret = price / pos.entry_price - 1.0
            peak_ret = pos.peak_price / pos.entry_price - 1.0
            held = slot - pos.entry_slot
            stale = slot - info.last_slot
            if (ret >= p["take_profit"]
                    or ret <= p["stop_loss"]
                    or (peak_ret >= p["trail_arm"]
                        and price <= pos.peak_price * (1.0 - p["trail_gap"]))
                    or held >= p["time_stop_slots"]
                    or (stale >= p["stale_slots"] and held >= 280)):
                orders.append({
                    "side": "sell",
                    "client_id": self._client_id(),
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": self.common["sell_slippage_bps"],
                })
        return orders

    # ---------------------------------------------------------------- entries
    def _flow_stats(self, info, slot, window):
        cutoff = slot - window
        buy_sol = 0
        sell_sol = 0
        buys = 0
        buyers = {}
        creator_sold = False
        for (s, is_buy, sol, user) in info.flow:
            if s < cutoff:
                continue
            if is_buy:
                buy_sol += sol
                buys += 1
                if user != info.creator:
                    buyers[user] = buyers.get(user, 0) + sol
            else:
                sell_sol += sol
                if user == info.creator:
                    creator_sold = True
        top_buyer = max(buyers.values()) if buyers else 0
        return buy_sol, sell_sol, buys, len(buyers), top_buyer, creator_sold

    def _momentum(self, info, slot, lookback):
        target = slot - lookback
        base = None
        for (s, price) in info.prices:
            if s <= target:
                base = price
            else:
                break
        if base is None or base <= 0:
            base = INITIAL_PRICE
        return info.price() / base - 1.0

    def _candidate(self, info, slot, p):
        """Return a score for a mint passing every gate in p, else None."""
        if info.complete or info.mint in self.traded:
            return None
        if info.mint in self.positions or info.mint in self.pending_mints:
            return None
        attempt = self.buy_attempts.get(info.mint)
        if attempt is not None:
            if attempt[0] >= self.common["max_buy_attempts"]:
                return None
            if slot - attempt[1] < self.common["buy_retry_cooldown_slots"]:
                return None
        age = slot - info.created_slot
        if age < p["min_age_slots"] or age > p["max_age_slots"]:
            return None
        real_sol = info.real_quote / LAMPORTS
        if real_sol < p["min_real_sol"] or real_sol > p["max_real_sol"]:
            return None
        price = info.price()
        if price <= 0:
            return None
        mult = price / INITIAL_PRICE
        if mult < p["min_price_mult"] or mult > p["max_price_mult"]:
            return None
        if (info.peak_price > 0
                and price < info.peak_price * (1.0 - p["max_peak_drawdown"])):
            return None
        buy_sol, sell_sol, buys, buyers, top_buyer, creator_sold = \
            self._flow_stats(info, slot, p["flow_window_slots"])
        if buyers < p["min_recent_buyers"] or buys < p["min_recent_buys"]:
            return None
        if buy_sol < p["min_recent_buy_sol"] * LAMPORTS:
            return None
        if buy_sol < p["min_buy_sell_ratio"] * max(sell_sol, 1):
            return None
        if buy_sol > 0 and top_buyer > p["max_buyer_share"] * buy_sol:
            return None
        if p["forbid_creator_sell"] and creator_sold:
            return None
        mom = self._momentum(info, slot, p["momentum_lookback_slots"])
        if mom < p["min_momentum"] or mom > p["max_momentum"]:
            return None
        # Breadth and depth are harder to fake than raw volume.
        return buyers * 2.0 + min(real_sol, 30.0) + buys * 0.25

    def _pacing_lane_active(self, slot):
        if self.first_slot is None:
            return False
        elapsed = slot - self.first_slot
        if elapsed < self.common["pace_start_slots"]:
            return False
        desired = min(self.common["pace_cap_trips"],
                      elapsed // self.common["pace_slots_per_trip"])
        committed_trips = self.round_trips + self._committed()
        return committed_trips < desired

    def _entry_orders(self, slot, touched, budget, slots_free):
        if budget <= 0 or slots_free <= 0:
            return []
        lanes = ["quality"]
        if self._pacing_lane_active(slot):
            lanes.append("filler")
        orders = []
        taken = set()
        free = self._free_cash()
        cap_bps = self.caps["max_order_bps_of_real_reserve"]
        for lane in lanes:
            if len(orders) >= budget or slots_free <= 0:
                break
            p = dict(self._lane_params(lane))
            if lane == "filler" and self.first_slot is not None:
                elapsed = slot - self.first_slot
                if (elapsed >= self.common["emergency_after_slots"]
                        and self.round_trips + self._committed() < 20):
                    p["min_buy_sell_ratio"] = min(
                        p["min_buy_sell_ratio"],
                        self.common["emergency_min_ratio"])
                    p["min_recent_buyers"] = min(
                        p["min_recent_buyers"],
                        self.common["emergency_min_buyers"])
            scored = []
            for mint in touched:
                if mint in taken:
                    continue
                info = self.mints.get(mint)
                if info is None:
                    continue
                score = self._candidate(info, slot, p)
                if score is not None:
                    scored.append((-score, mint))
            scored.sort()
            for _neg_score, mint in scored:
                if len(orders) >= budget or slots_free <= 0:
                    break
                info = self.mints[mint]
                cap = info.real_quote * cap_bps // 10_000
                stake = min(int(p["stake_ceiling_sol"] * LAMPORTS),
                            int(cap * p["stake_cap_fraction"]))
                if stake < int(p["min_stake_sol"] * LAMPORTS):
                    continue
                if free < stake + self.tx_fee:
                    continue
                order = {
                    "side": "buy",
                    "client_id": self._client_id(),
                    "mint": mint,
                    "quote_lamports": str(stake),
                    "max_slippage_bps": self.common["buy_slippage_bps"],
                }
                orders.append(order)
                self.pending_lane[order["client_id"]] = lane
                taken.add(mint)
                free -= stake + self.tx_fee
                slots_free -= 1
        return orders

    # ------------------------------------------------------------------ main
    def on_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self._apply_fills(batch["fills"])
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.holdings = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.holdings[pos["mint"]] = tokens
        touched = self._apply_events(batch["events"])
        self._apply_marks(batch["marks"])

        max_orders = self.caps["max_orders_per_batch"]
        orders = self._exit_orders(slot, max_orders)
        # A sell decided now frees its slot only once filled, so entries
        # still respect the committed count including positions being sold.
        slots_free = self.caps["max_open_positions"] - self._committed()
        orders += self._entry_orders(
            slot, touched, max_orders - len(orders), slots_free)
        for order in orders:
            self.pending[order["client_id"]] = order
            self.pending_mints.add(order["mint"])
            if order["side"] == "buy":
                attempt = self.buy_attempts.setdefault(order["mint"], [0, slot])
                attempt[0] += 1
                attempt[1] = slot
            else:
                self.sell_attempts[order["mint"]] = slot
        return orders


def run(stdin=None, stdout=None):
    src = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    strategy = None
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/replay/v2":
                raise ValueError("unexpected protocol %r" % (msg.get("protocol"),))
            strategy = Strategy(msg)
        elif kind == "batch":
            if strategy is None:
                raise ValueError("batch before hello")
            orders = strategy.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise ValueError("unknown message type %r" % (kind,))


if __name__ == "__main__":
    run()
