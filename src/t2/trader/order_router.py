"""Turns each paper-book trade into the real Breeze order that would carry it, and records it.

The paper trader calls the router for every trade that passed the risk manager and the cash check. Dry-run (the
default): the order is priced, rounded to the tick and built into the exact Breeze request, which is stored in the
`orders` table next to the paper fill, so the two can be compared every day. Live (both gates open, see
`t2.brokers.breeze_orders`): the order is sent and worked, and its real fill replaces the simulated one.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from t2.brokers.base import Order, Side, Status
from t2.brokers.breeze_orders import BreezeOrders, Sent, aggressive_limit, execute

SCHEMA = """
create table if not exists orders (ts text, day text, symbol text, side text, qty integer, limit_price real,
  paper_price real, ref_price real, bid real, ask real, mode text, attempt integer, order_id text, status text,
  filled integer, avg_price real, error text, request text, reason text, exported integer default 0);
"""


@dataclass(frozen=True)
class OrderConfig:
    mode: str = "dry"  # "dry" | "live" (live also needs T2_LIVE_ORDERS=1 on the server)
    limit_bps: float = 10.0  # how far past the touch the limit goes
    max_chase: float = 0.01  # never further than this from the last price
    attempts: int = 3
    wait: float = 20.0  # seconds before an unfilled order is cancelled and re-placed

    @classmethod
    def from_dict(cls, raw: dict | None) -> OrderConfig:
        return cls(**(raw or {}))


class Router:
    def __init__(
        self,
        con: sqlite3.Connection,
        broker: BreezeOrders,
        cfg: OrderConfig,
        quote: Callable[[str], tuple | None],
        sleep: Callable[[float], None] | None = None,
    ):
        con.executescript(SCHEMA)
        self.con, self.broker, self.cfg, self.quote = con, broker, cfg, quote
        self.sleep = sleep

    @property
    def live(self) -> bool:
        return self.broker.live

    def __call__(self, order: Order, q: tuple, paper_price: float, reason: str, day: date) -> tuple[int, float] | None:
        """Build (and in live mode work) the real order. Returns (filled qty, average price) when live, else None."""
        limit = aggressive_limit(q, order.side, self.cfg.limit_bps, self.cfg.max_chase)
        real = Order(order.contract, order.side, order.qty, limit, order.product, order.created, order.tag)

        def reprice() -> float | None:
            fresh = self.quote(order.contract.symbol)
            return aggressive_limit(fresh, order.side, self.cfg.limit_bps, self.cfg.max_chase) if fresh else None

        kw = {"sleep": self.sleep} if self.sleep else {}
        sent = execute(self.broker, real, reprice, self.cfg.attempts, self.cfg.wait, remark=reason, **kw)
        for n, s in enumerate(sent):
            self._record(order, s, q, paper_price, reason, day, n)
        self.con.commit()
        if not self.live:
            return None
        filled = sum(s.filled for s in sent)
        value = sum(s.filled * s.avg_price for s in sent)
        return filled, (value / filled if filled else 0.0)

    def _record(self, o: Order, s: Sent, q: tuple, paper: float, reason: str, day: date, n: int) -> None:
        ref = float(q[0])
        bid, ask = (q[2], q[3]) if len(q) >= 4 else (None, None)
        req = s.request
        self.con.execute(
            "insert into orders (ts, day, symbol, side, qty, limit_price, paper_price, ref_price, bid, ask, mode,"
            " attempt, order_id, status, filled, avg_price, error, request, reason) values"
            " (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                o.created.isoformat(),
                str(day),
                o.contract.symbol,
                o.side.value,
                int(req.get("quantity", o.qty)),
                float(req["price"]) if req.get("price") else None,
                paper,
                ref,
                bid,
                ask,
                "live" if self.live else "dry",
                n,
                s.order_id,
                s.status.value if self.live or s.status == Status.REJECTED else "recorded",
                s.filled,
                s.avg_price or None,
                s.error or None,
                json.dumps(req, sort_keys=True),
                reason,
            ),
        )


def day_summary(con: sqlite3.Connection, day: date) -> dict:
    """How today's real orders compare with the paper fills: count, rejects, and the limit-vs-paper gap in bps
    (positive = the real limit is more generous than the paper fill, so the order should fill at least as well)."""
    con.executescript(SCHEMA)
    rows = con.execute(
        "select side, qty, limit_price, paper_price, status from orders where day=? and attempt=0", (str(day),)
    ).fetchall()
    if not rows:
        return {}
    live = con.execute("select 1 from orders where day=? and mode='live' limit 1", (str(day),)).fetchone()
    gaps = [(lp / pp - 1) * 1e4 * (1 if side == Side.BUY.value else -1) for side, _, lp, pp, _ in rows if lp and pp]
    return {
        "mode": "live" if live else "dry run",
        "orders": len(rows),
        "rejected": sum(1 for r in rows if r[4] == Status.REJECTED.value),
        "value": round(sum(q * (lp or 0) for _, q, lp, _, _ in rows)),
        "limit_vs_paper_bps": round(sum(gaps) / len(gaps), 1) if gaps else None,
    }
