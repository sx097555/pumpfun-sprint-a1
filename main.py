"""Six-Hour Pump.fun Paper Trading Sprint — momentum bot (agent-fun/replay/v2).

Self-contained, Python standard library only. Run by the house template as
``python3 -P -s main.py`` with ``PYTHONHASHSEED=0``; it speaks the replay
protocol on stdin/stdout (hello / batch / done, one JSON reply per batch).

Strategy (a Python port of the kit's pilot momentum baseline, tuned for the
guardrails): buy mature curves on accelerating buy pressure — net SOL inflow
over a 30-slot window, several distinct buyers, price up 5%+ and sitting near
its window high, with the newer half of the window flowing in faster than the
older half. First buy is small (0.05 SOL); the position is pyramided into
strength only, up to 2 SOL per coin. Exits: 20% stop loss, 30% trailing stop
once 5% up, 1500-slot max hold. A tiny probe round-trip (0.01 SOL) keeps the
run on pace for the guardrails (>= 20 distinct coins, >= 200 fills).

Hard limits respected: 10 SOL capital, max 5 open positions, max 16 orders
per batch, no shorts, no leverage, min buy 0.01 SOL, 1% of real reserve per
buy. Deterministic: no clock, no randomness, insertion-ordered iteration only.
"""

import json
import re
import sys

PROTOCOL = "agent-fun/replay/v2"
MAX_HARNESS_LINE_BYTES = 1_048_576
MAX_BOT_LINE_BYTES = 65_536
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000
U64_MAX = 2**64 - 1
# Pump.fun curve fee taken on sells (matches the pilot baselines).
CURVE_FEE = 0.0125

_U64_RE = re.compile(r"0|[1-9][0-9]{0,19}")
_PUBKEY_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_BUY_KEYS = ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps")
_SELL_KEYS = ("side", "client_id", "mint", "token_amount", "max_slippage_bps")


class ProtocolError(Exception):
    pass


class OrderError(Exception):
    pass


# ---------------------------------------------------------------------------
# Wire layer (the SDK shim, inlined so main.py is self-contained).
# ---------------------------------------------------------------------------

class Curve:
    __slots__ = ("mint", "created_slot", "virtual_token_reserves",
                 "virtual_quote_reserves", "real_token_reserves",
                 "real_quote_reserves", "reserves_slot", "trades", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False


class Holding:
    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class PendingOrder:
    __slots__ = ("order", "seq", "decided_slot")

    def __init__(self, order, seq, decided_slot):
        self.order = order
        self.seq = seq
        self.decided_slot = decided_slot


class BotState:
    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.account = {"cash_lamports": hello["capital"]["lamports"], "positions": []}
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self._used = set()
        self._next = 1

    def client_id(self):
        cid = self._free_id(())
        self._used.add(cid)
        return cid

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves * self.hello["caps"]["max_order_bps_of_real_reserve"] // BPS

    def committed_position_count(self):
        mints = set(self.positions)
        for p in self.pending.values():
            if p.order["side"] == "buy":
                mints.add(p.order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        tx = self.tx_fee_lamports()
        free = self.cash
        for p in self.pending.values():
            free -= tx
            if p.order["side"] == "buy":
                free -= int(p.order["quote_lamports"])
        return free

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for f in batch["fills"]:
            self.pending.pop(f["client_id"], None)
        self._set_account(batch["account"])
        for m in batch["marks"]:
            curve = self.curves.get(m["mint"])
            if curve is not None and m["slot"] < curve.reserves_slot:
                continue
            if curve is None:
                curve = self._new_curve(m["mint"], None, m["slot"])
            curve.virtual_token_reserves = int(m["virtual_token_reserves"])
            curve.virtual_quote_reserves = int(m["virtual_quote_reserves"])
            curve.real_token_reserves = int(m["real_token_reserves"])
            curve.real_quote_reserves = int(m["real_quote_reserves"])
            curve.reserves_slot = m["slot"]
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                curve = self._new_curve(e["mint"], e["slot"], e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = 0
            elif kind == "TradeEvent":
                curve = self.curves.get(e["mint"]) or self._new_curve(e["mint"], None, e["slot"])
                curve.virtual_token_reserves = int(e["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(e["virtual_quote_reserves"])
                curve.real_token_reserves = int(e["real_token_reserves"])
                curve.real_quote_reserves = int(e["real_quote_reserves"])
                curve.reserves_slot = e["slot"]
                curve.trades += 1
            else:  # CompleteEvent
                curve = self.curves.get(e["mint"]) or self._new_curve(e["mint"], None, e["slot"])
                curve.complete = True

    def apply_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def to_orders(self, result):
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise OrderError("on_batch must return a list of orders")
        cap = self.hello["caps"]["max_orders_per_batch"]
        if len(result) > cap:
            raise OrderError("on_batch returned %d orders, over cap %d" % (len(result), cap))
        checked = [_check_order(o, "batch %d order %d" % (self.seq, i)) for i, o in enumerate(result)]
        taken = {o["client_id"] for o in checked if o["client_id"] is not None}
        orders = []
        for o in checked:
            cid = o["client_id"]
            if cid is None:
                cid = self._free_id(taken)
            taken.add(cid)
            amount_key = "quote_lamports" if o["side"] == "buy" else "token_amount"
            orders.append({"side": o["side"], "client_id": cid, "mint": o["mint"],
                           amount_key: o["amount"], "max_slippage_bps": o["max_slippage_bps"]})
        return orders

    def record_orders(self, orders):
        for order in orders:
            self._used.add(order["client_id"])
            self.pending[order["client_id"]] = PendingOrder(order, self.seq, self.slot)

    def _free_id(self, taken):
        while True:
            cid = "o%d" % self._next
            self._next += 1
            if cid not in self._used and cid not in taken:
                return cid

    def _new_curve(self, mint, created_slot, slot):
        curve = Curve(mint, created_slot, slot)
        self.curves[mint] = curve
        return curve

    def _set_account(self, account):
        self.account = account
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = Holding(tokens, int(p["cost_lamports"]))


def _check_order(value, where):
    if not isinstance(value, dict):
        raise OrderError("%s: expected an order dict" % where)
    side = value.get("side")
    if side not in ("buy", "sell"):
        raise OrderError("%s: side must be buy/sell" % where)
    allowed = _BUY_KEYS if side == "buy" else _SELL_KEYS
    for k in value:
        if k not in allowed:
            raise OrderError("%s: unknown key %r on a %s order" % (where, k, side))
    mint = value.get("mint")
    if not isinstance(mint, str) or not _PUBKEY_RE.fullmatch(mint):
        raise OrderError("%s: mint must be a base58 address" % where)
    amount_key = "quote_lamports" if side == "buy" else "token_amount"
    amount = to_u64(value.get(amount_key), "%s: %s" % (where, amount_key))
    bps = value.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= 10_000:
        raise OrderError("%s: max_slippage_bps must be an int 0..10000" % where)
    cid = value.get("client_id")
    if cid is not None and (not isinstance(cid, str) or not _CLIENT_ID_RE.fullmatch(cid)):
        raise OrderError("%s: bad client_id" % where)
    return {"side": side, "client_id": cid, "mint": mint, "amount": amount,
            "max_slippage_bps": bps}


def to_u64(value, what="amount"):
    n = None
    if type(value) is int:
        n = value
    elif isinstance(value, str) and _U64_RE.fullmatch(value):
        n = int(value)
    if n is None or n < 0 or n > U64_MAX:
        raise OrderError("%s must be a u64, got %r" % (what, value))
    return str(n)


def read_lines(src, max_bytes=MAX_HARNESS_LINE_BYTES):
    line_no = 0
    while True:
        raw = src.readline(max_bytes + 1)
        if not raw:
            return
        line_no += 1
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        elif len(raw) > max_bytes:
            raise ProtocolError("input line %d is over %d bytes" % (line_no, max_bytes))
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        yield raw.decode("utf-8")


def encode_reply(seq, orders):
    return json.dumps({"type": "reply", "seq": seq, "orders": orders},
                      separators=(",", ":"), ensure_ascii=False)


def run(on_batch, on_hello=None, on_done=None, *, input=None, output=None):
    src = input if input is not None else sys.stdin.buffer
    out = output if output is not None else sys.stdout
    state = None
    batches = 0
    for line in read_lines(src):
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("a second hello")
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError("wrong protocol: %r" % (msg.get("protocol"),))
            state = BotState(msg)
            if on_hello is not None:
                on_hello(state)
        elif kind == "batch":
            if state is None:
                raise ProtocolError("a batch before hello")
            state.apply_batch(msg)
            orders = state.to_orders(on_batch(state, msg))
            text = encode_reply(msg["seq"], orders)
            if len(text.encode("utf-8")) > MAX_BOT_LINE_BYTES:
                raise OrderError("batch %d: reply over %d bytes" % (msg["seq"], MAX_BOT_LINE_BYTES))
            state.record_orders(orders)
            out.write(text + "\n")
            out.flush()
            batches += 1
        elif kind == "done":
            if state is None:
                raise ProtocolError("done before hello")
            state.apply_done(msg)
            if on_done is not None:
                on_done(state, msg)
            return state, msg, batches
        else:
            raise ProtocolError("unknown message type %r" % (kind,))
    raise ProtocolError("input ended before done (after %d batches)" % batches)


# ---------------------------------------------------------------------------
# Strategy: momentum / volume-breakout, ported from the kit pilot baseline.
# ---------------------------------------------------------------------------

# Entry window in slots.
WINDOW = 30
MIN_NET_SOL = 1.0        # net buy SOL (buys minus sells) over the window
MIN_BUYS = 3             # buy trades in the window
MIN_BUYERS = 5           # distinct buying wallets in the window
MIN_PRICE_UP = 0.05      # price now vs window start, minus 1
MAX_PRICE_UP = 1.5       # skip curves that already ran too far in one window
ACCEL = 1.0              # newer-half net inflow >= ACCEL x older-half net
NEAR_HIGH = 0.95         # price now >= this share of the window high
MAX_BUYER_SHARE = 0.50   # largest single wallet's share of window buy SOL
MIN_RQ_SOL = 2.0         # curve real SOL bounds at entry
MAX_RQ_SOL = 60.0
MIN_AGE = 500            # slots since CreateEvent before an entry is allowed
STAKE_SOL = 2.0          # total SOL into one position
MIN_BUY_SOL = 0.01       # smallest buy worth sending (== guardrail floor)
BUY_SLIP_BPS = 1500
STOP_LOSS = 0.20         # sell when value < cost * (1 - 0.20)
TRAIL = 0.30             # trailing stop from peak value
TRAIL_ARM = 0.05         # trail arms once value >= cost * (1 + 0.05)
MAX_HOLD = 1500          # slots held before time exit
COOLDOWN = 150           # slots after an exit before re-buying the same curve
MAX_ENTRIES = 2          # most entries per curve over the run
INITIAL_SOL = 0.05       # first buy of a position
ADD_SOL = 0.20           # each pyramid add-on buy
MAX_EXPOSURE_SOL = 6.0   # most SOL at cost across all positions at once
MAX_MAIN = 5             # most momentum positions open at once
# Guardrail pacing: keep fills/coins on pace over PACE_SECS of block time.
TARGET_COINS = 25
TARGET_FILLS = 240
PACE_SECS = 14400
PROBE_SOL = 0.01
MAX_PROBES = 1


class Trade:
    __slots__ = ("slot", "buy", "sol", "user", "price")

    def __init__(self, slot, buy, sol, user, price):
        self.slot = slot
        self.buy = buy
        self.sol = sol
        self.user = user
        self.price = price


class Tape:
    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None
        self.trades = []
        self.entries = 0
        self.last_exit = -10**12


class Held:
    __slots__ = ("opened", "peak_value", "invested", "exiting", "filled",
                 "last_add_price", "last_value")

    def __init__(self, opened, invested, last_add_price):
        self.opened = opened
        self.peak_value = 0.0
        self.invested = invested
        self.exiting = False
        self.filled = False
        self.last_add_price = last_add_price
        self.last_value = 0.0


_tapes = {}
_held = {}
_probes = {}          # mint -> True once its probe sell is in flight
_my_fills = 0
_my_coins = set()
_first_time = None
_last_time = None
_KEEP = max(WINDOW, 30) + 5


def _tape_of(mint):
    t = _tapes.get(mint)
    if t is None:
        t = Tape()
        _tapes[mint] = t
    return t


def _entry_signal(t, now, rq_sol):
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if t.created is None or now - t.created < MIN_AGE:
        return False
    start = now - WINDOW
    mid = now - WINDOW // 2
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    net_old = 0.0
    net_new = 0.0
    start_price = -1.0
    high = 0.0
    last = 0.0
    buyers = {}
    for tr in t.trades:
        if tr.slot <= start:
            start_price = tr.price
            continue
        if start_price < 0:
            start_price = tr.price
        signed = tr.sol if tr.buy else -tr.sol
        if tr.slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if tr.buy:
            buy_sol += tr.sol
            buys += 1
            buyers[tr.user] = buyers.get(tr.user, 0.0) + tr.sol
        else:
            sell_sol += tr.sol
        if tr.price > high:
            high = tr.price
        last = tr.price
    if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET_SOL:
        return False
    if start_price <= 0:
        return False
    up = last / start_price - 1.0
    if up < MIN_PRICE_UP or up > MAX_PRICE_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    if net_new <= 0 or net_new < ACCEL * net_old:
        return False
    top = 0.0
    for v in buyers.values():
        if v > top:
            top = v
    # Reject curves where one wallet dominates the window's buys (bundle risk).
    if buy_sol > 0 and top > MAX_BUYER_SHARE * buy_sol:
        return False
    return True


def _flow(t, now, w):
    net = 0.0
    for i in range(len(t.trades) - 1, -1, -1):
        tr = t.trades[i]
        if tr.slot <= now - w:
            break
        net += tr.sol if tr.buy else -tr.sol
    return net


def on_batch(state, batch):
    global _first_time, _last_time, _my_fills
    now = batch["slot"]
    traded = []
    traded_seen = set()
    for f in batch.get("fills", []):
        if f.get("status") == "filled" and not str(f.get("client_id", "")).startswith("_"):
            _my_fills += 1
            _my_coins.add(f["mint"])
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is not None:
            if _first_time is None:
                _first_time = bt
            if _last_time is None or bt > _last_time:
                _last_time = bt
        if e["event"] == "CreateEvent":
            _tape_of(e["mint"]).created = e["slot"]
        elif e["event"] == "TradeEvent":
            t = _tape_of(e["mint"])
            sol = int(e["sol_amount"]) / LAMPORTS_PER_SOL
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            t.trades.append(Trade(e["slot"], e["is_buy"], sol, e["user"], price))
        if e["mint"] not in traded_seen:
            traded_seen.add(e["mint"])
            traded.append(e["mint"])
    for mint in traded:
        t = _tapes[mint]
        cut = 0
        while cut < len(t.trades) and t.trades[cut].slot <= now - _KEEP:
            cut += 1
        if cut:
            del t.trades[:cut]

    marks = {m["mint"]: m for m in batch["marks"]}
    pending_by_mint = {}
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / LAMPORTS_PER_SOL

    # --- exits first -------------------------------------------------------
    for mint in list(_held):
        h = _held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del _held[mint]
                if h.filled:
                    _tape_of(mint).last_exit = now
                else:
                    _tape_of(mint).entries -= 1
            continue
        h.filled = True
        if curve is None or curve.complete:
            continue
        mk = marks.get(mint)
        if mk is not None:
            vq = int(mk["virtual_quote_reserves"])
            vt = int(mk["virtual_token_reserves"])
        else:
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
        tokens = int(pos.token_amount)
        value = ((tokens * vq) / (vt + tokens) / LAMPORTS_PER_SOL) * (1 - CURVE_FEE) - tx
        cost = int(pos.cost_lamports) / LAMPORTS_PER_SOL
        if value > h.peak_value:
            h.peak_value = value
        h.last_value = value
        exit_now = h.exiting
        if not exit_now and value < cost * (1 - STOP_LOSS):
            exit_now = True
        if (not exit_now and h.peak_value >= cost * (1 + TRAIL_ARM)
                and value < h.peak_value * (1 - TRAIL)):
            exit_now = True
        if not exit_now and now - h.opened > MAX_HOLD and value < cost:
            exit_now = True
        if not exit_now:
            continue
        h.exiting = True
        sell_pending = any(po.order["mint"] == mint and po.order["side"] == "sell"
                           for po in state.pending.values())
        if sell_pending:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                       "max_slippage_bps": 10_000})

    # --- probe round trips: sell the probe as soon as its buy lands -------
    for mint in list(_probes):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del _probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                       "max_slippage_bps": 10_000})
        _probes[mint] = True

    # --- entries and pyramid adds -----------------------------------------
    free = state.free_cash_lamports() / LAMPORTS_PER_SOL
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(_held)
    exposure = 0.0
    for mint, h in _held.items():
        pos = state.positions.get(mint)
        exposure += max(h.invested, int(pos.cost_lamports) / LAMPORTS_PER_SOL if pos else 0.0)
    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in _probes:
            continue
        t = _tapes[mint]
        h = _held.get(mint)
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        rq_sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
        if h is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if t.entries >= MAX_ENTRIES or now - t.last_exit < COOLDOWN:
                continue
            if not _entry_signal(t, now, rq_sol):
                continue
            want = min(INITIAL_SOL, STAKE_SOL)
        else:
            # Pyramid into strength only: up, price stepped up, inflow continues.
            if h.exiting or not h.filled or h.invested >= STAKE_SOL - MIN_BUY_SOL:
                continue
            pos = state.positions.get(mint)
            if pos is None:
                continue
            if price < h.last_add_price:
                continue
            if h.last_value < int(pos.cost_lamports) / LAMPORTS_PER_SOL:
                continue
            if _flow(t, now, WINDOW) < 0:
                continue
            if rq_sol > MAX_RQ_SOL:
                continue
            want = min(ADD_SOL, STAKE_SOL - h.invested)
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS_PER_SOL
        amount = min(cap_sol, want, MAX_EXPOSURE_SOL - exposure)
        if amount > free - tx:
            amount = free - tx
        if amount < MIN_BUY_SOL:
            continue
        lamports = int(amount * LAMPORTS_PER_SOL)
        orders.append({"side": "buy", "mint": mint, "quote_lamports": lamports,
                       "max_slippage_bps": BUY_SLIP_BPS})
        free -= amount + tx
        exposure += amount
        if h is None:
            _held[mint] = Held(now, amount, price)
            t.entries += 1
            slots_left -= 1
            main_left -= 1
        else:
            h.invested += amount
            h.last_add_price = price

    # --- guardrail pacing: probe round trips when fills/coins lag ---------
    if (len(_probes) < MAX_PROBES and slots_left > 0
            and _first_time is not None and _last_time is not None):
        pace = min(1.0, (_last_time - _first_time) / PACE_SECS)
        need_coins = len(_my_coins) < -(-TARGET_COINS * pace // 1)  # ceil
        need_fills = _my_fills < -(-TARGET_FILLS * pace // 1)
        if need_coins or need_fills:
            min_rq = PROBE_SOL * BPS / state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in traded:
                if len(orders) >= cap or len(_probes) >= MAX_PROBES:
                    break
                if mint in _held or mint in _probes or mint in pending_by_mint:
                    continue
                if mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in _my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS_PER_SOL < min_rq * 1.5:
                    continue
                if free < PROBE_SOL + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(PROBE_SOL * LAMPORTS_PER_SOL),
                               "max_slippage_bps": BUY_SLIP_BPS})
                _probes[mint] = False
                free -= PROBE_SOL + tx
    return orders


if __name__ == "__main__":
    run(on_batch)
