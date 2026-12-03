from datetime import date, datetime

import polars as pl
import pytest

from t2.brokers.base import Side
from t2.trader import paper_live as pl_live
from t2.trader.paper_live import BookConfig, connect, plan, positions, run_close, run_open
from t2.trader.risk import Limits

TODAY = date(2026, 12, 1)
NOW = datetime(2026, 12, 1, 9, 20)


def cfg() -> BookConfig:
    lim = Limits(
        capital=12_000_000.0,
        max_order_value=2e6,
        max_position_value=2e6,
        max_open_positions=30,
        max_daily_loss=1e6,
        max_price_deviation=0.05,
        allow_kinds=("fut",),
        allow_products=("carry",),
    )
    return BookConfig(
        capital=3_000_000,
        k=2,
        exit_k=3,
        notional_per_position=500_000,
        slippage_bps=5,
        roll_days=2,
        risk=lim,
    )


def signals(order: list[str], d: date = date(2026, 11, 30)) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "date": [d] * len(order),
            "symbol": order,
            "rank": list(range(1, len(order) + 1)),
            "close": [1000.0] * len(order),
            "lot_size": [250] * len(order),
            "fut_expiry": [date(2026, 12, 29)] * len(order),
        }
    )


def quotes(prices: dict[str, float], when: datetime = NOW):
    return lambda syms: {s: (prices.get(s, 1000.0), when) for s in syms}


def test_plan_enters_top_and_bottom_in_whole_lots():
    intents = plan({}, signals(list("ABCDEFGH")), cfg(), TODAY)
    got = {(i["symbol"], i["qty"]) for i in intents}
    assert got == {("A", 500), ("B", 500), ("H", -500), ("G", -500)}  # 2 lots of 250 at Rs 1000 = Rs 5 lakh


def test_plan_rolls_near_expiry():
    held = {"A": {"qty": 500, "avg_price": 990.0, "lot_size": 250, "expiry": "2026-12-02", "opened": "x"}}
    intents = plan(held, signals(list("ABCDEFGH")), cfg(), TODAY)
    reasons = [i["reason"] for i in intents if i["symbol"] == "A"]
    assert reasons == ["roll_close", "roll_open"]


def test_open_and_close_day(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    monkeypatch.setattr(pl_live, "export", lambda con: None)
    con = connect(tmp_path / "paper.db")
    c = cfg()
    r = run_open(con, c, quotes({}), NOW)
    assert r["filled"] == 4 and r["blocked"] == 0
    assert run_open(con, c, quotes({}), NOW)["skipped"].startswith("already")
    held = positions(con)
    assert held["A"]["qty"] == 500 and held["H"]["qty"] == -500
    out = run_close(
        con, c, quotes({"A": 1010.0, "B": 1000.0, "G": 1000.0, "H": 990.0}), NOW.replace(hour=15, minute=35)
    )
    # long A +10/share, short H +10/share on 500 each, minus slippage paid on entry
    assert out["open_pnl"] == pytest.approx(500 * (1010 - 1000.5) + 500 * (1000 - 990) - 500 * 0.5 * 3, abs=1)


def test_kill_file_blocks_new_positions(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    (tmp_path / "KILL").touch()
    r = run_open(connect(tmp_path / "paper.db"), cfg(), quotes({}), NOW)
    assert r["filled"] == 0 and r["blocked"] == 4


def test_holiday_and_stale_signals_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    con = connect(tmp_path / "paper.db")
    assert "market closed" in run_open(con, cfg(), quotes({}, when=datetime(2026, 11, 30, 15, 29)), NOW)["skipped"]
    monkeypatch.setattr(
        pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH"), d=date(2026, 11, 20))
    )
    assert "stale" in run_open(con, cfg(), quotes({}), NOW)["skipped"]


def test_config_file_loads():
    c = BookConfig.load()  # the Rs 2.5 lakh paper account: long-only cash book following the cash champion
    assert c.capital == 250_000 and c.vehicle == "delivery" and c.long_only and c.signals == "signals-cash"
    assert c.risk.allow_kinds == ("eq",) and c.risk.allow_products == ("delivery",)
    assert c.k * c.notional_per_position <= c.capital


def delivery_cfg() -> BookConfig:
    lim = Limits(
        capital=60_000.0,
        max_order_value=15_000,
        max_position_value=15_000,
        max_open_positions=6,
        max_daily_loss=5_000,
        max_price_deviation=0.05,
        allow_kinds=("eq",),
        allow_products=("delivery",),
    )
    return BookConfig(
        capital=50_000,
        k=3,
        exit_k=4,
        notional_per_position=10_000,
        slippage_bps=5,
        roll_days=0,
        risk=lim,
        vehicle="delivery",
        long_only=True,
    )


def test_delivery_book_pays_cash_and_marks_shares(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(
        pl_live,
        "latest_signals",
        lambda today, folder="signals": signals(list("ABCDEFGH")).with_columns(
            pl.lit(None, dtype=pl.Int64).alias("lot_size")
        ),
    )  # cash book: no futures lot needed
    monkeypatch.setattr(pl_live, "export", lambda con: None)
    con = connect(tmp_path / "paper.db")
    c = delivery_cfg()
    r = run_open(con, c, quotes({}), NOW)
    held = positions(con)
    assert (
        r["filled"] == 3 and set(held) == {"A", "B", "C"} and all(p["qty"] == 10 for p in held.values())
    )  # 10k / 1000
    cash_left = pl_live.cash(con, c)
    assert cash_left == pytest.approx(50_000 - 3 * 10 * 1000.5 - r["charges"])
    out = run_close(con, c, quotes({"A": 1100.0, "B": 1000.0, "C": 900.0}), NOW.replace(hour=15, minute=35))
    assert out["equity"] == pytest.approx(cash_left + 10 * (1100 + 1000 + 900))


def test_delivery_book_never_spends_more_than_cash(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    c = delivery_cfg()
    c = BookConfig(**{**c.__dict__, "capital": 15_000})
    r = run_open(connect(tmp_path / "paper.db"), c, quotes({}), NOW)
    assert r["filled"] == 1 and r["blocked"] == 2


def test_flatten_sells_everything_and_clears(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    con = connect(tmp_path / "paper.db")
    run_open(con, cfg(), quotes({}), NOW)
    assert len(positions(con)) == 4
    (tmp_path / "FLATTEN").touch()
    (tmp_path / "KILL").touch()  # exits still pass with the kill switch on
    nxt = datetime(2026, 12, 2, 9, 20)
    r = run_open(con, cfg(), quotes({}, nxt), nxt)
    assert r["filled"] == 4 and positions(con) == {} and not (tmp_path / "FLATTEN").exists()


def test_alert_summaries():
    from t2 import alerts

    assert "skipped" in alerts.open_summary({"skipped": "market closed"})
    assert "2 filled" in alerts.open_summary({"filled": 2, "blocked": 0, "charges": 40.0, "signal_date": "x"})
    assert "day -Rs 300" in alerts.close_summary({"equity": 49700.0, "positions": 3}, 50000.0)
    assert alerts.send("x") is False  # not configured: never raises, never sends


def test_quote_once_retries_then_gives_up(monkeypatch):
    from t2.trader import paper_live

    monkeypatch.setattr(paper_live.time_mod, "sleep", lambda _s: None)
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 2:
            raise Exception("Error in get_quotes(): Expecting value: line 1 column 1 (char 0)")
        return {"Success": [{"ltp": 1.0}]}

    assert paper_live.quote_once(flaky) == {"Success": [{"ltp": 1.0}]}
    assert len(calls) == 2

    def broken():
        raise Exception("empty body")

    assert paper_live.quote_once(broken, tries=3) is None


def test_fund_tops_up_cash_and_history_once(tmp_path):
    from dataclasses import replace

    from t2.trader.paper_live import connect, fund

    con = connect(tmp_path / "paper.db")
    con.execute("insert into account values ('cash', 30000)")  # an old account, funded with FIRST_CAPITAL
    con.execute("insert into days (day, cash, equity) values ('2026-11-27', 30000, 49500)")
    big = replace(delivery_cfg(), capital=250_000)
    assert fund(con, big, NOW) == 200_000
    assert con.execute("select v from account where k='cash'").fetchone()[0] == 230_000
    assert con.execute("select cash, equity from days").fetchone() == (230_000, 249_500)
    assert con.execute("select kind from events").fetchone()[0] == "deposit"
    assert fund(con, big, NOW) == 0  # idempotent


def test_fund_new_account_needs_no_deposit(tmp_path):
    from t2.trader.paper_live import connect, fund

    con = connect(tmp_path / "paper.db")
    assert fund(con, delivery_cfg(), NOW) == 0
    assert con.execute("select v from account where k='funded'").fetchone()[0] == 50_000


def test_fill_price_crosses_the_spread():
    from t2.trader.paper_live import fill_price

    q = (100.0, NOW, 99.9, 100.2)
    assert fill_price(q, Side.BUY, 5) == round(100.2 * 1.0005, 2)
    assert fill_price(q, Side.SELL, 5) == round(99.9 * 0.9995, 2)
    assert fill_price((100.0, NOW), Side.BUY, 0) == 100.0  # no book: last price
    assert fill_price((100.0, NOW, 0.0, 130.0), Side.BUY, 0) == 100.0  # far-off ask ignored
    assert fill_price((100.0, NOW, None, None), Side.SELL, 0) == 100.0


def test_fills_record_the_last_price(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    con = pl_live.connect(tmp_path / "paper.db")
    con.execute("alter table trades drop column ref_price")  # an old database
    con.close()
    con = pl_live.connect(tmp_path / "paper.db")
    assert "ref_price" in {r[1] for r in con.execute("pragma table_info(trades)")}


def test_market_filter_off_sells_everything_and_buys_nothing():
    from dataclasses import replace

    c = replace(delivery_cfg(), market_filter=True)
    held = {"A": {"qty": 10, "avg_price": 1000.0, "lot_size": 1, "expiry": None}}
    off = signals(list("BCDEF")).with_columns(pl.lit(False).alias("market_on"))
    assert plan(held, off, c, TODAY) == [{"symbol": "A", "qty": -10, "reason": "market filter"}]
    on = off.with_columns(pl.lit(True).alias("market_on"))
    assert any(i["qty"] > 0 for i in plan(held, on, c, TODAY))
    assert any(i["qty"] > 0 for i in plan(held, off, delivery_cfg(), TODAY))  # filter not enabled: ignored
    assert plan({}, off, c, TODAY) == []


def test_open_routes_every_trade_and_dry_run_errors_do_not_stop_the_book(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    con = connect(tmp_path / "paper.db")
    seen = []

    def route(order, q, paper_price, reason, day):
        seen.append((order.contract.symbol, order.side.value, order.qty, reason))
        if order.contract.symbol == "A":
            raise RuntimeError("bad code")
        return None

    r = run_open(con, delivery_cfg(), quotes({}), NOW, route=route)
    assert r["filled"] == 3 and {s for s, *_ in seen} == {"A", "B", "C"}
    assert con.execute("select count(*) from events where kind='order_error'").fetchone()[0] == 1


def test_open_follows_real_fills_when_live(tmp_path, monkeypatch):
    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    con = connect(tmp_path / "paper.db")

    def route(order, q, paper_price, reason, day):
        return {"A": (10, 1002.0), "B": (4, 1001.0), "C": (0, 0.0)}[order.contract.symbol]

    r = run_open(con, delivery_cfg(), quotes({}), NOW, route=route)
    held = positions(con)
    assert r["filled"] == 2 and r["blocked"] == 1
    assert held["A"]["avg_price"] == 1002.0 and held["B"]["qty"] == 4 and "C" not in held


def test_open_summary_shows_the_dry_run():
    from t2 import alerts

    msg = alerts.open_summary(
        {
            "filled": 3,
            "blocked": 0,
            "charges": 30.0,
            "signal_date": "x",
            "orders": {"mode": "dry run", "orders": 3, "rejected": 0, "value": 144000, "limit_vs_paper_bps": 5.2},
        }
    )
    assert "real orders (dry run): 3 built, 0 rejected" in msg and "+5.2 bps" in msg


def test_many_orders_are_paced_under_the_per_second_limit(tmp_path, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(pl_live, "DATA", tmp_path)
    monkeypatch.setattr(pl_live, "latest_signals", lambda today, folder="signals": signals(list("ABCDEFGH")))
    lim = replace(delivery_cfg().risk, max_orders_per_sec=2)
    c = replace(delivery_cfg(), capital=60_000, k=5, exit_k=6, risk=lim)  # room for five 10k buys plus charges
    r = run_open(connect(tmp_path / "paper.db"), c, quotes({}), NOW)
    assert r["filled"] == 5 and r["blocked"] == 0  # five orders at 2 per second: none blocked by the rate limit
