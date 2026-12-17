"""Second-breath dip sniper for the pump.fun 6h paper replay (agent-fun/replay/v2).

Strategy, in one breath: most fresh pump.fun coins pump once and bleed, so this
bot does not chase the first vertical move. Its main tier waits for a coin that
already proved demand (real reserves once reached 6+ SOL), then fell 28-62%
from its peak while its creator never sold and no single buyer dominates, and
buys the first bounce off the recent low with fresh buy-side dominance. Exits
are scalps: hard stop, trailing stop once in profit, stall/time stops, and
immediate exits on a dump or a creator sell. A second, minimum-size tier
trades early confirmed launches only as needed to pace toward 22 distinct
round trips of at least 0.01 SOL (the guardrail asks for 20), relaxing its
filters as the 6h window runs down so the quota is met without letting filler
trades crowd out the main tier early. Everything is deterministic: sorted
candidates, no clock, no randomness, no environment reads.

Protocol: newline-delimited JSON. Reads hello / batch / done on stdin, writes
one reply per batch echoing its seq. u64 amounts are decimal strings on the
wire. Malformed or edge inputs (zero reserves, missing fields, unknown event
kinds, null block times) are ignored rather than crashing the run.
"""

import json
import sys
from collections import Counter

SOL = 1_000_000_000
WINDOW_SECONDS = 6 * 3600
WINDOW_SLOTS = 100_800          # dev window ran ~4.67 slots/sec over 6h
QUOTA = 22                      # distinct >=0.01 SOL round trips to pace toward
CREATE_PRICE = 30e9 / 1.073e15  # virtual quote / virtual token at creation


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Curve:
    __slots__ = ("vq", "vt", "real", "created_slot", "creator", "creator_sold",
                 "complete", "peak_price", "peak_real", "trades", "hist",
                 "buy_by_user", "buy_vol")

    def __init__(self, created_slot=None, creator=None):
        self.vq = 0
        self.vt = 0
        self.real = 0
        self.created_slot = created_slot
        self.creator = creator
        self.creator_sold = False
        self.complete = False
        self.peak_price = 0.0
        self.peak_real = 0
        self.trades = 0
        self.hist = []            # (slot, price, is_buy, quote_lamports, user)
        self.buy_by_user = Counter()
        self.buy_vol = 0

    def price(self):
        return self.vq / self.vt if self.vt > 0 and self.vq > 0 else 0.0

    def top_share(self):
        if self.buy_vol <= 0 or not self.buy_by_user:
            return 1.0
        return max(self.buy_by_user.values()) / self.buy_vol

    def window(self, slot, width):
        """(buy dominance, distinct buyers, buy lamports, low price) over width slots."""
        buys = sells = 0
        buyers = set()
        low = None
        for h_slot, h_price, is_buy, quote, user in reversed(self.hist):
            if h_slot < slot - width:
                break
            if is_buy:
                buys += quote
                buyers.add(user)
            else:
                sells += quote
            if low is None or h_price < low:
                low = h_price
        dom = buys / (buys + sells) if buys + sells > 0 else 0.0
        return dom, len(buyers), buys, low


class Bot:
    def __init__(self):
        self.max_open = 5
        self.max_orders = 16
        self.max_order_bps = 100
        self.fee_bps = 125
        self.tx_fee = 105_000
        self.cash = 10 * SOL
        self.curves = {}
        self.positions = {}       # mint -> (tokens, cost_lamports) from account
        self.meta = {}            # mint -> {tier, entry_slot, peak_price}
        self.pending = {}         # client_id -> {side, mint, amount, tier}
        self.traded = set()
        self.big_bought = set()
        self.completed = set()
        self.next_id = 1
        self.first_slot = None
        self.first_time = None
        self.now_time = None

    # -- wire ------------------------------------------------------------
    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open = max(1, as_int(caps.get("max_open_positions"), 5))
        self.max_orders = max(0, as_int(caps.get("max_orders_per_batch"), 16))
        self.max_order_bps = as_int(caps.get("max_order_bps_of_real_reserve"), 100)
        fees = msg.get("fees") or {}
        self.fee_bps = as_int(fees.get("protocol_bps_fallback"), 95) + \
            as_int(fees.get("creator_bps_fallback"), 30)
        self.tx_fee = as_int(fees.get("base_fee_lamports"), 5000) + \
            as_int(fees.get("priority_fee_lamports"), 100_000)
        capital = msg.get("capital") or {}
        self.cash = as_int(capital.get("lamports"), 10 * SOL)

    def frac(self, slot):
        """Fraction of the 6h window elapsed, from event times if seen."""
        if self.first_time is not None and self.now_time is not None:
            f = (self.now_time - self.first_time) / WINDOW_SECONDS
        elif self.first_slot is not None:
            f = (slot - self.first_slot) / WINDOW_SLOTS
        else:
            f = 0.0
        return min(max(f, 0.0), 1.2)

    def curve(self, mint):
        c = self.curves.get(mint)
        if c is None:
            c = self.curves[mint] = Curve()
        return c

    def apply_batch(self, msg):
        slot = as_int(msg.get("slot"))
        if self.first_slot is None:
            self.first_slot = slot
        for fill in msg.get("fills") or []:
            if not isinstance(fill, dict):
                continue
            order = self.pending.pop(fill.get("client_id"), None)
            mint = fill.get("mint")
            if fill.get("status") != "filled" or not isinstance(mint, str):
                continue
            if fill.get("side") == "buy" and as_int(fill.get("quote_lamports")) >= 10_000_000:
                self.big_bought.add(mint)
            elif fill.get("side") == "sell" and mint in self.big_bought:
                self.completed.add(mint)
            _ = order
        account = msg.get("account") or {}
        self.cash = as_int(account.get("cash_lamports"), self.cash)
        self.positions = {}
        for pos in account.get("positions") or []:
            if isinstance(pos, dict) and isinstance(pos.get("mint"), str):
                tokens = as_int(pos.get("token_amount"))
                if tokens > 0:
                    self.positions[pos["mint"]] = (tokens, as_int(pos.get("cost_lamports")))
        for mint in list(self.meta):
            if mint not in self.positions and \
                    not any(p["mint"] == mint for p in self.pending.values()):
                del self.meta[mint]
        for mark in msg.get("marks") or []:
            if not isinstance(mark, dict) or not isinstance(mark.get("mint"), str):
                continue
            c = self.curve(mark["mint"])
            c.vq = as_int(mark.get("virtual_quote_reserves"), c.vq)
            c.vt = as_int(mark.get("virtual_token_reserves"), c.vt)
            c.real = as_int(mark.get("real_quote_reserves"), c.real)
        touched = []
        for event in msg.get("events") or []:
            if not isinstance(event, dict) or not isinstance(event.get("mint"), str):
                continue
            mint = event["mint"]
            when = event.get("block_time")
            if not isinstance(when, int):
                when = as_int(event.get("timestamp"), None)
            if isinstance(when, int) and when > 10 ** 12:
                when //= 1000  # millisecond timestamps, just in case
            if isinstance(when, int) and when > 0:
                if self.first_time is None:
                    self.first_time = when
                self.now_time = max(self.now_time or when, when)
            kind = event.get("event")
            e_slot = as_int(event.get("slot"), slot)
            if kind == "CreateEvent":
                c = self.curve(mint)
                c.created_slot = e_slot
                c.creator = event.get("creator")
                c.vq = as_int(event.get("virtual_quote_reserves"), c.vq)
                c.vt = as_int(event.get("virtual_token_reserves"), c.vt)
                c.real = 0
            elif kind == "TradeEvent":
                c = self.curve(mint)
                c.vq = as_int(event.get("virtual_quote_reserves"), c.vq)
                c.vt = as_int(event.get("virtual_token_reserves"), c.vt)
                c.real = as_int(event.get("real_quote_reserves"), c.real)
                price = c.price()
                c.peak_price = max(c.peak_price, price)
                c.peak_real = max(c.peak_real, c.real)
                c.trades += 1
                quote = as_int(event.get("quote_amount"))
                is_buy = event.get("is_buy") is True
                user = event.get("user")
                if is_buy:
                    c.buy_by_user[user] += quote
                    c.buy_vol += quote
                elif c.creator is not None and user == c.creator:
                    c.creator_sold = True
                c.hist.append((e_slot, price, is_buy, quote, user))
                if len(c.hist) > 900:
                    c.hist = c.hist[-700:]
                touched.append(mint)
            elif kind == "CompleteEvent":
                self.curve(mint).complete = True
        return slot, touched

    # -- decisions ---------------------------------------------------------
    def free_cash(self):
        free = self.cash
        for p in self.pending.values():
            free -= self.tx_fee
            if p["side"] == "buy":
                free -= p["amount"]
        return free

    def decide(self, slot, touched):
        orders = []
        frac = self.frac(slot)
        pending_mints = {p["mint"] for p in self.pending.values()}

        def add(side, mint, amount, slippage, tier):
            if len(orders) >= self.max_orders or amount <= 0:
                return False
            cid = "o%d" % self.next_id
            self.next_id += 1
            key = "quote_lamports" if side == "buy" else "token_amount"
            orders.append({"side": side, "client_id": cid, "mint": mint,
                           key: str(int(amount)), "max_slippage_bps": slippage})
            self.pending[cid] = {"side": side, "mint": mint,
                                 "amount": int(amount), "tier": tier}
            pending_mints.add(mint)
            return True

        # Exits first: scalps, stops, and an end-of-window flatten.
        for mint in sorted(self.positions):
            if mint in pending_mints:
                continue
            curve = self.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tokens, cost = self.positions[mint]
            meta = self.meta.setdefault(
                mint, {"tier": "A", "entry_slot": slot, "peak_price": curve.price()})
            price = curve.price()
            if price <= 0 or cost <= 0:
                continue
            meta["peak_price"] = max(meta["peak_price"], price)
            # Price return versus the curve price just after our buy filled,
            # approximated from cost per token net of the buy fee.
            entry_price = cost / tokens * (1 - self.fee_bps / 10_000)
            ret = price / entry_price - 1 if entry_price > 0 else 0.0
            age = slot - meta["entry_slot"]
            if meta["tier"] == "A":
                tp, sl, act, trail, stall, hold = 0.45, 0.10, 0.10, 0.08, 2000, 9000
            else:
                tp, sl, act, trail, stall, hold = 0.12, 0.08, 0.06, 0.05, 300, 2000
            peak_ret = meta["peak_price"] / entry_price - 1 if entry_price > 0 else 0.0
            reason = frac >= 0.985 or ret >= tp or ret <= -sl or age >= hold or \
                (age >= stall and ret < 0.02) or \
                (peak_ret >= act and price <= meta["peak_price"] * (1 - trail))
            if not reason and meta["tier"] == "A" and age > 50:
                if curve.creator_sold and ret < 0.10:
                    reason = True
                elif ret < 0.05:
                    # Dump: sell volume at least twice buy volume over 300 slots.
                    win = [h for h in curve.hist if h[0] >= slot - 300]
                    buys = sum(h[3] for h in win if h[2])
                    sells = sum(h[3] for h in win if not h[2])
                    reason = sells > 2 * buys and sells > 1_000_000_000
            if reason:
                add("sell", mint, tokens, 6000, meta["tier"])

        open_mints = set(self.positions) | \
            {p["mint"] for p in self.pending.values() if p["side"] == "buy"}
        if frac > 0.97 or len(open_mints) >= self.max_open:
            return orders

        # Entry candidates among coins that traded in this batch.
        cands_a, cands_b = [], []
        for mint in dict.fromkeys(touched):
            if mint in open_mints or mint in pending_mints or mint in self.traded:
                continue
            c = self.curves.get(mint)
            if c is None or c.complete or c.created_slot is None or c.price() <= 0:
                continue
            age = slot - c.created_slot
            real_sol = c.real / SOL
            dom600, buyers600, _, low600 = c.window(slot, 600)
            # Tier A: proven demand, deep dip, creator still in, bounce starting.
            if (frac <= 0.92 and age <= 30_000 and c.trades >= 20
                    and 2.0 <= real_sol <= 25.0 and c.peak_real >= 6 * SOL
                    and not c.creator_sold and dom600 >= 0.60 and buyers600 >= 4
                    and c.peak_price > 0 and low600):
                dd = 1 - c.price() / c.peak_price
                if 0.28 <= dd <= 0.62 and c.price() >= low600 * 1.03 \
                        and c.top_share() <= 0.45:
                    cands_a.append((-(dd + dom600), mint))
                    continue
            # Tier B: quota filler; filters relax as the window runs down.
            dom200, buyers200, buys200, _ = c.window(slot, 200)
            ext = c.price() / CREATE_PRICE
            ok = (age <= 200 and c.trades >= 5 and 1.3 <= real_sol <= 8.0
                  and dom200 >= 0.90 and buyers200 >= 4 and ext <= 1.8
                  and c.top_share() <= 0.45)
            if not ok and frac > 0.30:
                dom300, buyers300, _, _ = c.window(slot, 300)
                ok = (age <= 600 and c.trades >= 5 and 1.3 <= real_sol <= 10.0
                      and dom300 >= 0.80 and buyers300 >= 3 and ext <= 2.2
                      and c.top_share() <= 0.55)
            if not ok and frac > 0.60:
                ok = (age <= 3000 and c.trades >= 8 and 1.3 <= real_sol <= 15.0
                      and dom600 >= 0.65 and buyers600 >= 3)
            if not ok and frac > 0.82:
                ok = c.trades >= 3 and real_sol >= 1.4 and dom600 >= 0.50 \
                    and buyers600 >= 2
            if ok:
                cands_b.append((-(buyers200 + buys200 / SOL), mint))
        cands_a.sort()
        cands_b.sort()

        free = self.free_cash()
        for _, mint in cands_a:
            if len(open_mints) >= self.max_open:
                break
            c = self.curves[mint]
            cap = c.real * self.max_order_bps // 10_000
            amount = min(cap * 92 // 100, SOL // 4)
            if amount < 20_000_000 or amount + self.tx_fee > free:
                continue
            if add("buy", mint, amount, 3000, "A"):
                self.traded.add(mint)
                self.meta[mint] = {"tier": "A", "entry_slot": slot,
                                   "peak_price": c.price()}
                open_mints.add(mint)
                free -= amount + self.tx_fee

        projected = len(self.completed |
                        {m for m, (_, cost) in self.positions.items()
                         if cost >= 10_000_000} |
                        {p["mint"] for p in self.pending.values()
                         if p["side"] == "buy" and p["amount"] >= 10_000_000})
        pace_target = QUOTA * min(1.0, frac / 0.85) + 2
        filler_open = sum(1 for m in open_mints
                          if self.meta.get(m, {}).get("tier") == "B")
        filler_cap = 3 if frac > 0.5 else 2
        for _, mint in cands_b:
            if projected >= QUOTA or projected >= pace_target \
                    or filler_open >= filler_cap or len(open_mints) >= self.max_open:
                break
            c = self.curves[mint]
            cap = c.real * self.max_order_bps // 10_000
            amount = min(12_500_000, cap * 92 // 100)
            if amount < 10_500_000 or amount + self.tx_fee > free:
                continue
            if add("buy", mint, amount, 4000, "B"):
                self.traded.add(mint)
                self.meta[mint] = {"tier": "B", "entry_slot": slot,
                                   "peak_price": c.price()}
                open_mints.add(mint)
                projected += 1
                filler_open += 1
                free -= amount + self.tx_fee
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            seq = as_int(msg.get("seq"))
            try:
                slot, touched = bot.apply_batch(msg)
                orders = bot.decide(slot, touched)
            except Exception:
                orders = []
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
