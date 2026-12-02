"""Real orders through Breeze, built exactly as they would be sent. Dry-run unless two separate gates are both open.

Dry-run (the default): every order is priced, rounded to the exchange tick and turned into the exact `place_order`
request, then recorded instead of sent. Live: the same request goes to Breeze. Live needs BOTH the book config's
`orders.mode == "live"` (a reviewed config change) AND `T2_LIVE_ORDERS=1` in the server environment.

Orders are aggressive limits (Breeze and SEBI's algo rules: no market orders): buy a little above the best ask, sell
a little below the best bid, never further than `max_chase` from the last price. An order that is not filled within
`wait` seconds is cancelled and re-placed at a fresh price, up to `attempts` times.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from t2.brokers.base import Kind, Order, Product, Side, Status

# NSE equity tick sizes by price band (lower bound, tick). Re-check against the latest NSE circular before going live.
TICKS = ((20_000.0, 5.0), (10_000.0, 1.0), (5_000.0, 0.5), (1_000.0, 0.1), (250.0, 0.05), (0.0, 0.01))
MAX_SPREAD = 0.02  # a bid/ask further than this from the last price is ignored (stale or thin book)

LIVE_ENV = "T2_LIVE_ORDERS"
PRODUCTS = {Product.DELIVERY: "cash", Product.INTRADAY: "margin", Product.CARRY: "futures"}
DONE = {
    "executed": Status.FILLED,
    "cancelled": Status.CANCELLED,
    "rejected": Status.REJECTED,
    "expired": Status.CANCELLED,
}


def tick_size(price: float) -> float:
    return next(t for floor, t in TICKS if price >= floor)


def to_tick(price: float, side: Side) -> float:
    """Round to the exchange tick: buys round up, sells round down (never less aggressive than asked)."""
    t = tick_size(price)
    steps = price / t
    steps = math.ceil(steps - 1e-9) if side == Side.BUY else math.floor(steps + 1e-9)
    return round(steps * t, 2)


def aggressive_limit(q: tuple, side: Side, bps: float, max_chase: float) -> float:
    """Limit price that crosses the spread: best ask + bps for a buy, best bid - bps for a sell (else the last price),
    capped at `max_chase` from the last price so a bad quote can never produce a wild order."""
    last = float(q[0])
    touch = (q[3] if side == Side.BUY else q[2]) if len(q) >= 4 else None
    base = float(touch) if touch and abs(float(touch) / last - 1) <= MAX_SPREAD else last
    raw = base * (1 + bps / 1e4) if side == Side.BUY else base * (1 - bps / 1e4)
    cap = last * (1 + max_chase) if side == Side.BUY else last * (1 - max_chase)
    raw = min(raw, cap) if side == Side.BUY else max(raw, cap)
    return to_tick(raw, side)


def request(order: Order, stock_code: str, remark: str = "") -> dict[str, Any]:
    """The exact keyword arguments for `BreezeConnect.place_order`."""
    if order.contract.kind != Kind.EQ:
        raise ValueError(f"only cash equity orders are wired up, not {order.contract.kind.value}")
    return {
        "stock_code": stock_code,
        "exchange_code": "NSE",
        "product": PRODUCTS[order.product],
        "action": order.side.value,
        "order_type": "limit",
        "quantity": str(order.qty),
        "price": f"{order.limit:.2f}",
        "validity": "day",
        "user_remark": remark[:20],
    }


class Client(Protocol):
    def place_order(self, **kw: Any) -> Any: ...
    def get_order_detail(self, exchange_code: str = "", order_id: str = "") -> Any: ...
    def cancel_order(self, exchange_code: str = "", order_id: str = "") -> Any: ...


def live_allowed(mode: str) -> bool:
    return mode == "live" and os.environ.get(LIVE_ENV) == "1"


@dataclass
class Sent:
    """One placed (or, in dry-run, recorded) order and what came back."""

    request: dict[str, Any]
    order_id: str = ""
    status: Status = Status.OPEN
    filled: int = 0
    avg_price: float = 0.0
    error: str = ""


class BreezeOrders:
    def __init__(self, client: Client | None, codes: dict[str, str], mode: str = "dry"):
        self.live = live_allowed(mode)
        if self.live and client is None:
            raise ValueError("live orders need a Breeze client")
        self.client, self.codes, self.n = client, codes, 0

    def place(self, order: Order, remark: str = "") -> Sent:
        code = self.codes.get(order.contract.symbol)
        if code is None:
            return Sent({}, status=Status.REJECTED, error=f"no Breeze code for {order.contract.symbol}")
        req = request(order, code, remark)
        self.n += 1
        if not self.live:
            return Sent(req, order_id=f"dry-{self.n}")
        assert self.client is not None
        r = self.client.place_order(**req)
        ok = r.get("Success") if isinstance(r, dict) else None
        if not ok or not ok.get("order_id"):
            err = r.get("Error") if isinstance(r, dict) else r
            return Sent(req, status=Status.REJECTED, error=str(err)[:300])
        return Sent(req, order_id=str(ok["order_id"]))

    def refresh(self, s: Sent) -> Sent:
        """Read the order's state from Breeze (live only)."""
        if not self.live or s.status in (Status.REJECTED, Status.CANCELLED, Status.FILLED):
            return s
        assert self.client is not None
        r = self.client.get_order_detail(exchange_code="NSE", order_id=s.order_id)
        rows = r.get("Success") if isinstance(r, dict) else None
        if not rows:
            return s
        d = rows[0]
        qty = int(float(d.get("quantity") or 0))
        pending = int(float(d.get("pending_quantity") or 0))
        status = str(d.get("status") or "").lower()
        s.filled = max(0, qty - pending - int(float(d.get("cancelled_quantity") or 0)))
        s.avg_price = float(d.get("average_price") or 0) or s.avg_price
        if status in DONE:
            s.status = DONE[status]
            if s.status == Status.FILLED:
                s.filled = qty
        elif s.filled:
            s.status = Status.PARTIAL
        return s

    def cancel(self, s: Sent) -> Sent:
        if self.live and s.order_id and s.status in (Status.OPEN, Status.PARTIAL):
            assert self.client is not None
            self.client.cancel_order(exchange_code="NSE", order_id=s.order_id)
            self.refresh(s)
            if s.status in (Status.OPEN, Status.PARTIAL):
                s.status = Status.CANCELLED
        return s


def execute(
    broker: BreezeOrders,
    order: Order,
    reprice: Callable[[], float | None],
    attempts: int = 3,
    wait: float = 20.0,
    remark: str = "",
    sleep: Callable[[float], None] = time.sleep,
) -> list[Sent]:
    """Work one order: place, wait, and if it is not fully filled cancel the rest and re-place at a fresh price.

    `reprice()` returns a new aggressive limit from a fresh quote (None = no price: stop). Dry-run places once.
    Returns every placement in order; filled quantity is the sum of their `filled`.
    """
    out: list[Sent] = []
    left = order.qty
    for i in range(attempts if broker.live else 1):
        if i:
            px = reprice()
            if px is None:
                break
            order = Order(order.contract, order.side, left, px, order.product, order.created, order.tag)
        s = broker.place(order, remark)
        out.append(s)
        if not broker.live or s.status == Status.REJECTED:
            break
        sleep(wait)
        broker.refresh(s)
        if s.status != Status.FILLED:
            broker.cancel(s)
        left -= s.filled
        if left <= 0:
            break
    return out
