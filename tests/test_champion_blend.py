from datetime import date

import polars as pl

from t2.models.champion import blend_signals


def _sig() -> pl.DataFrame:
    return pl.DataFrame(
        {"date": [date(2026, 11, 27)] * 4, "symbol": ["A", "B", "C", "D"], "close": [1.0, 2.0, 3.0, 4.0],
         "score": [0.4, 0.3, 0.2, 0.1]}
    ).with_row_index("rank", offset=1)  # fmt: skip


def test_blend_reranks_by_average_percentile():
    nn = pl.DataFrame({"symbol": ["A", "B", "C", "D"], "score": [-1.0, 2.0, 3.0, 0.0]})
    out = blend_signals(_sig(), nn, 0.5)
    # lgb pct A1 B.75 C.5 D.25; nn pct A.25 B.75 C1 D.5 -> A.625 B.75 C.75 D.375
    assert out["symbol"].to_list()[0] in ("B", "C") and out["symbol"].to_list()[-1] == "D"
    assert out["rank"].to_list() == [1, 2, 3, 4]
    assert out.filter(pl.col("symbol") == "A")["lgb_score"].item() == 0.4
    assert set(out.columns) >= {"lgb_score", "nn_score", "score", "rank", "close"}


def test_blend_keeps_stocks_the_neural_model_missed():
    nn = pl.DataFrame({"symbol": ["A", "B"], "score": [0.0, 1.0]})
    out = blend_signals(_sig(), nn, 0.5)
    assert out.height == 4
    assert out.filter(pl.col("symbol") == "D")["nn_score"].is_null().all()


def test_zero_weight_keeps_lightgbm_order():
    nn = pl.DataFrame({"symbol": ["A", "B", "C", "D"], "score": [0.0, 1.0, 2.0, 3.0]})
    assert blend_signals(_sig(), nn, 0.0)["symbol"].to_list() == ["A", "B", "C", "D"]


def test_neural_ranks_only_among_the_books_stocks():
    # the neural model scored extra stocks (e.g. outside F&O): they must not shift the book's ranks
    nn = pl.DataFrame({"symbol": ["A", "B", "C", "D", "X", "Y"], "score": [4.0, 3.0, 2.0, 1.0, 9.0, 8.0]})
    out = blend_signals(_sig(), nn, 1.0)
    assert out["symbol"].to_list() == ["A", "B", "C", "D"] and out["score"].to_list() == [1.0, 0.75, 0.5, 0.25]


def test_market_on_matches_the_backtest_rule():
    from datetime import date, timedelta

    from t2.models.champion import market_on

    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(30)]
    full = pl.DataFrame({"date": days, "symbol": ["A"] * 30, "next_lr": [0.01] * 20 + [-0.05] * 10})
    on, gap = market_on(full, days[15], 5)
    assert on is True and gap is not None and gap > 0
    on, gap = market_on(full, days[25], 5)
    assert on is False and gap is not None and gap < 0
    assert market_on(full, date(2030, 1, 1), 5) == (True, None)  # unknown session: invested


def test_market_band_holds_through_a_small_dip():
    from datetime import date, timedelta

    from t2.models.champion import market_on

    moves = [0.01] * 20 + [-0.004] * 4 + [-0.05] * 5
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(len(moves))]
    full = pl.DataFrame({"date": days, "symbol": ["A"] * len(moves), "next_lr": moves})
    small_dip = days[23]  # the index has just slipped under its 5-day average
    assert market_on(full, small_dip, 5)[0] is False
    on, gap = market_on(full, small_dip, 5, band=0.01)
    assert on is True and gap is not None and -1 < gap < 0
    assert market_on(full, days[-1], 5, band=0.01)[0] is False  # a real fall still goes to cash
