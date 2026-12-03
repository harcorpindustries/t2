from datetime import date, timedelta

import numpy as np
import polars as pl

from t2.backtest.holding import HoldConfig, run_book, stats


def frame(oracle: float, n_days: int = 60, n_sym: int = 60, seed: int = 1) -> pl.DataFrame:
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n_days):
        d = date(2025, 1, 1) + timedelta(days=i)
        for s in range(n_sym):
            gap, oc = rng.normal(0, 0.005), rng.normal(0, 0.01)
            noise = rng.normal(0, 1)
            score = oracle * (gap + oc) * 100 + noise
            rows.append((d, f"S{s:02d}", 100.0, score, oc, gap, gap + oc))
    return pl.DataFrame(rows, schema=["date", "symbol", "close", "score", "y1", "next_gap", "next_lr"], orient="row")


def test_informative_scores_beat_noise_after_costs():
    good = stats(run_book(frame(oracle=5.0), HoldConfig(k=5, exit_k=5)))
    noise = stats(run_book(frame(oracle=0.0), HoldConfig(k=5, exit_k=5)))
    assert good["net_bps"] > 0 > noise["net_bps"]


def test_buffer_cuts_trading():
    f = frame(oracle=0.0)
    tight = stats(run_book(f, HoldConfig(k=5, exit_k=5)))
    loose = stats(run_book(f, HoldConfig(k=5, exit_k=30)))
    assert loose["trades_per_day"] < tight["trades_per_day"] and loose["cost_bps"] < tight["cost_bps"]


def test_book_never_holds_more_than_k_per_side():
    daily = run_book(frame(oracle=1.0), HoldConfig(k=4, exit_k=20))
    assert (
        daily["trades"].to_list() and max(daily["trades"].to_list()) <= 4 * 4
    )  # at most full turnover: 4 exits + 4 entries per side


def test_rebalance_keeps_inside_buffer_and_refills():
    from t2.backtest.holding import rebalance

    ranked = [f"S{i}" for i in range(20)]  # S0 best ... S19 worst
    keep_l, keep_s, new_l, new_s = rebalance({"S3", "S12"}, {"S18", "S5"}, ranked, k=2, exit_k=4)
    assert keep_l == {"S3"} and keep_s == {"S18"}  # S12 / S5 fell outside the buffer
    assert new_l == ["S0"] and new_s == ["S19"]


def test_long_only_delivery_book_has_no_shorts_and_costs_more():
    f = frame(oracle=5.0)
    fut = stats(run_book(f, HoldConfig(k=5, exit_k=5)))
    lo = run_book(f, HoldConfig(k=5, exit_k=5, long_only=True, vehicle="delivery", notional=10_000))
    s = stats(lo)
    assert s["trades_per_day"] < fut["trades_per_day"]  # one side only
    assert s["cost_bps"] > fut["cost_bps"]  # delivery STT both sides + flat brokerage on a small ticket
    assert "bench_annual" in s


def test_market_trend_uses_only_past_returns():
    from t2.backtest.holding import market_trend

    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(30)]
    up = [0.01] * 20 + [-0.05] * 10  # rally, then a slide
    panel = pl.DataFrame({"date": days, "symbol": ["A"] * 30, "next_lr": up})
    on = market_trend(panel, 5)["on"].to_list()
    assert all(on[:21])  # through the rally (day 20 sees only the rally: its own drop is next_lr, unknown yet)
    assert not any(on[22:])  # after the slide starts the index sits below its average


def test_filter_off_days_hold_cash():
    f = frame(oracle=5.0)
    dates = f["date"].unique().sort()
    off = dates[20:40].to_list()
    on = run_book(f, HoldConfig(k=5, exit_k=5))
    filt = run_book(f.with_columns((~pl.col("date").is_in(off)).alias("on")), HoldConfig(k=5, exit_k=5))
    assert filt["invested"].sum() < on["invested"].sum()
    flat = filt.filter(pl.col("date").is_in(off[1:]))
    assert (flat["gross"] == 0).all() and not flat["invested"].any()
    assert stats(filt)["invested_days"] < 1.0


def test_stop_loss_sells_losers_and_waits_before_buying_again():
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(10)]
    rows = []
    for d in days:
        # A always ranks first and keeps falling 6% a day; B..F are flat
        rows.append((d, "A", 100.0, 10.0, -0.06, 0.0, -0.06))
        rows += [(d, s, 100.0, 1.0 - j / 10, 0.0, 0.0, 0.0) for j, s in enumerate("BCDEF")]
    f = pl.DataFrame(rows, schema=["date", "symbol", "close", "score", "y1", "next_gap", "next_lr"], orient="row")
    plain = run_book(f, HoldConfig(k=1, exit_k=3, long_only=True, min_hold_names=1))
    stopped = run_book(f, HoldConfig(k=1, exit_k=3, long_only=True, min_hold_names=1, stop=0.10, cooldown=5))
    assert stats(stopped)["annual_return"] > stats(plain)["annual_return"]  # A is cut after ~2 losing days
    assert stopped["trades"].sum() > plain["trades"].sum()


def test_market_trend_band_stops_flip_flopping():
    from datetime import date, timedelta

    import polars as pl

    from t2.backtest.holding import market_trend, switches

    # a market that rises, then wobbles just around its 3-day average
    moves = [0.02, 0.02, 0.02, 0.02, -0.03, 0.004, -0.006, 0.006, -0.006, 0.006, -0.03, -0.03, -0.03]
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(len(moves))]
    panel = pl.DataFrame({"date": days, "symbol": ["A"] * len(days), "next_lr": moves})
    plain, buffered = market_trend(panel, 3), market_trend(panel, 3, band=0.02)
    assert switches(buffered) < switches(plain)
    assert not buffered["on"][-1]  # a real fall still takes the book to cash
    assert market_trend(panel, 3, 0.0)["on"].to_list() == plain["on"].to_list()
