import sqlite3
from datetime import date, datetime

import pytest

from t2.brokers.base import Contract, Kind, Order, Product, Side, Status
from t2.brokers.breeze_orders import BreezeOrders, aggressive_limit, execute, live_allowed, request, tick_size, to_tick
from t2.trader.order_router import OrderConfig, Router, day_summary

NOW = datetime(2026, 12, 2, 9, 20)


def order(side=Side.BUY, qty=10, limit=1000.0, sym="ABC") -> Order:
    return Order(Contract(sym, Kind.EQ, tick=0.01), side, qty, limit, Product.DELIVERY, NOW)


def test_tick_bands_and_rounding_direction():
    assert [tick_size(p) for p in (100, 300, 1500, 6000, 15000, 30000)] == [0.01, 0.05, 0.1, 0.5, 1.0, 5.0]
    assert to_tick(300.02, Side.BUY) == 300.05 and to_tick(300.04, Side.SELL) == 300.0
    assert to_tick(1000.41, Side.BUY) == 1000.5 and to_tick(1000.49, Side.SELL) == 1000.4
    assert to_tick(300.05, Side.BUY) == 300.05  # already on the tick: unchanged


def test_aggressive_limit_crosses_the_touch_and_is_capped():
    q = (1000.0, NOW, 999.5, 1000.5)
    assert aggressive_limit(q, Side.BUY, 10, 0.01) == to_tick(1000.5 * 1.001, Side.BUY)
    assert aggressive_limit(q, Side.SELL, 10, 0.01) == to_tick(999.5 * 0.999, Side.SELL)
    assert aggressive_limit((1000.0, NOW), Side.BUY, 10, 0.01) == 1001.0  # no book: from the last price
    assert (
        aggressive_limit((1000.0, NOW, 990.0, 1015.0), Side.BUY, 10, 0.02) == 1016.1
    )  # 1015 x 1.001 rounded up to the 0.10 tick
    assert aggressive_limit((1000.0, NOW, None, 1015.0), Side.BUY, 10, 0.005) == 1005.0  # the chase cap wins


def test_request_is_the_exact_breeze_call():
    assert request(order(), "ABCCOD", "enter") == {
        "stock_code": "ABCCOD",
        "exchange_code": "NSE",
        "product": "cash",
        "action": "buy",
        "order_type": "limit",
        "quantity": "10",
        "price": "1000.00",
        "validity": "day",
        "user_remark": "enter",
    }
    with pytest.raises(ValueError):
        request(Order(Contract("X", Kind.FUT), Side.BUY, 1, 1.0, Product.CARRY, NOW), "X")


class FakeBreeze:
    """Fills `fill_each` shares per placement; records every call."""

    def __init__(self, fill_each: int):
        self.fill_each, self.calls, self.book = fill_each, [], {}

    def place_order(self, **kw):
        self.calls.append(("place", kw))
        oid = f"o{len(self.book) + 1}"
        q = int(kw["quantity"])
        got = min(q, self.fill_each)
        self.book[oid] = {"quantity": q, "pending": q - got, "price": float(kw["price"]), "status": "ordered"}
        if got == q:
            self.book[oid]["status"] = "executed"
        return {"Success": {"order_id": oid}, "Status": 200, "Error": None}

    def get_order_detail(self, exchange_code="", order_id=""):
        b = self.book[order_id]
        return {
            "Success": [
                {
                    "status": b["status"].title(),
                    "quantity": str(b["quantity"]),
                    "pending_quantity": str(b["pending"]),
                    "cancelled_quantity": str(b.get("cancelled", 0)),
                    "average_price": str(b["price"]),
                }
            ]
        }

    def cancel_order(self, exchange_code="", order_id=""):
        self.calls.append(("cancel", order_id))
        b = self.book[order_id]
        b["cancelled"], b["pending"], b["status"] = b["pending"], 0, "cancelled"
        return {"Success": {"message": "ok"}}


def test_dry_run_never_calls_breeze(monkeypatch):
    monkeypatch.setenv("T2_LIVE_ORDERS", "1")
    fake = FakeBreeze(10)
    b = BreezeOrders(fake, {"ABC": "ABCCOD"}, mode="dry")  # env alone does not open the gate
    sent = execute(b, order(), lambda: 1000.0, sleep=lambda _s: None)
    assert len(sent) == 1 and sent[0].order_id == "dry-1" and fake.calls == []
    monkeypatch.delenv("T2_LIVE_ORDERS")
    assert not live_allowed("live")  # config alone does not open it either


def test_live_order_is_worked_until_filled(monkeypatch):
    monkeypatch.setenv("T2_LIVE_ORDERS", "1")
    fake = FakeBreeze(fill_each=4)
    b = BreezeOrders(fake, {"ABC": "ABCCOD"}, mode="live")
    sent = execute(b, order(qty=10), lambda: 1001.0, attempts=3, sleep=lambda _s: None)
    assert [s.filled for s in sent] == [4, 4, 2]
    assert [kw["quantity"] for k, kw in fake.calls if k == "place"] == ["10", "6", "2"]
    assert [k for k, _ in fake.calls].count("cancel") == 2  # the unfilled rest is cancelled before each re-place
    assert sent[-1].status == Status.FILLED


def test_live_reject_and_unknown_symbol(monkeypatch):
    monkeypatch.setenv("T2_LIVE_ORDERS", "1")

    class Rejects(FakeBreeze):
        def place_order(self, **kw):
            self.calls.append(("place", kw))
            return {"Success": None, "Status": 500, "Error": "Insufficient balance"}

    b = BreezeOrders(Rejects(0), {"ABC": "ABCCOD"}, mode="live")
    sent = execute(b, order(), lambda: 1000.0, sleep=lambda _s: None)
    assert len(sent) == 1 and sent[0].status == Status.REJECTED and "Insufficient" in sent[0].error
    assert BreezeOrders(None, {}, "dry").place(order()).status == Status.REJECTED  # no Breeze code


def test_router_records_dry_orders_and_summary():
    con = sqlite3.connect(":memory:")
    r = Router(con, BreezeOrders(None, {"ABC": "ABCCOD"}), OrderConfig(), lambda s: None)
    assert r(order(), (1000.0, NOW, 999.5, 1000.5), 1001.0, "enter", date(2026, 12, 2)) is None
    row = con.execute("select mode, status, limit_price, paper_price, request from orders").fetchone()
    assert row[:2] == ("dry", "recorded") and row[2] == 1001.6 and '"price": "1001.60"' in row[4]
    s = day_summary(con, date(2026, 12, 2))
    assert s["orders"] == 1 and s["rejected"] == 0 and s["mode"] == "dry run"
    assert s["limit_vs_paper_bps"] == pytest.approx((1001.6 / 1001 - 1) * 1e4, abs=0.1)
