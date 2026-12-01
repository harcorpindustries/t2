from t2.models import promote

YEARS = list(range(2019, 2027))


def _r(ic: float, dd: float, ret: float = 0.4) -> dict:
    return {"overall": {"ic_mean": ic}, "book": {"overall": {"max_drawdown": dd, "annual_return": ret}}}


def _res(nn=(0.093, -0.55), b5=(0.098, -0.50), b25=(0.096, -0.38), lgb=(0.0907, -0.60), news=0, years=YEARS):
    return {
        "years": years,
        "seeds": [0, 1, 2],
        "run": "123",
        "neural": _r(*nn) | {"config": {"d_model": 64, "dropout": 0.3, "news_dims": news, "seed": 0, "steps": 3000}},
        "lightgbm": _r(*lgb),
        "blends": {"0.5": {"weight": 0.5} | _r(*b5), "0.25": {"weight": 0.25} | _r(*b25)},
    }


LGB_LIVE = {"name": "LightGBM alone", "weight": 0.0, "config": {}, "seeds": [], "ic": 0.0907, "years": YEARS,
            "promoted": "x", "run": "0"}  # fmt: skip


def test_best_eligible_ic_is_promoted():
    best, why = promote.pick(_res(), LGB_LIVE)
    assert best is not None and best["weight"] == 0.5 and best["ic"] == 0.098
    assert best["config"] == {"d_model": 64, "dropout": 0.3, "news_dims": 0, "steps": 3000}  # no seed
    assert why[-1].startswith("promote")


def test_deeper_drawdown_than_lightgbm_is_not_eligible():
    best, _ = promote.pick(_res(b5=(0.099, -0.70), nn=(0.098, -0.65)), LGB_LIVE)
    assert best is not None and best["weight"] == 0.25


def test_small_gain_or_same_setup_keeps_the_live_one():
    live = dict(LGB_LIVE, ic=0.097)
    assert promote.pick(_res(), live)[0] is None  # 0.098 is not 0.002 above 0.097
    first, _ = promote.pick(_res(), LGB_LIVE)
    assert first is not None
    assert promote.pick(_res(b5=(0.12, -0.5)), first)[0] is None  # same setup again: nothing to do


def test_short_runs_are_not_eligible_and_headline_models_are():
    assert promote.pick(_res(years=[2026]), LGB_LIVE)[0] is None
    best, _ = promote.pick(_res(news=32), LGB_LIVE)
    assert best is not None and best["config"]["news_dims"] == 32


def test_lightgbm_can_win_back():
    live = promote.DEFAULTS["cash"] | {"ic": 0.08}
    best, _ = promote.pick(_res(nn=(0.05, -0.5), b5=(0.07, -0.5), b25=(0.08, -0.5), lgb=(0.0907, -0.4)), live)
    assert best is not None and best["weight"] == 0.0 and best["config"] == {}


def test_new_universe_promotes_the_best_outright():
    live = promote.DEFAULT | {"ic": 0.2}  # numbers from the old universe
    res = _res() | {"universe": "stocks-only"}
    best, why = promote.pick(res, live)
    assert best is not None and best["universe"] == "stocks-only" and "new stock universe" in why[-1]
    assert promote.pick(res, best)[0] is None  # same universe and setup afterwards: nothing to do


def test_drops_are_judged_on_the_book_as_traded():
    res = _res(b5=(0.099, -0.70))  # unfiltered, the blend's drop is deeper than LightGBM's -60%
    res["blends"]["0.5"]["traded"] = {"overall": {"max_drawdown": -0.13, "annual_return": 0.30}, "daily": {"ret": [0]}}
    res["lightgbm"]["traded"] = {"overall": {"max_drawdown": -0.31, "annual_return": 0.27}}
    best, _ = promote.pick(res, LGB_LIVE)
    assert best is not None and best["weight"] == 0.5 and best["max_drawdown"] == -0.13
    assert best["daily"] == {"ret": [0]}


def test_live_setup_failing_the_risk_check_is_replaced():
    cfg = {"d_model": 64, "dropout": 0.3, "news_dims": 0, "steps": 3000}
    nn_live = {"name": "Neural alone", "weight": 1.0, "config": cfg, "seeds": [0, 1, 2], "ic": 0.093, "years": YEARS,
               "promoted": "x", "run": "0"}  # fmt: skip
    res = _res(nn=(0.093, -0.70), b5=(0.090, -0.80), b25=(0.089, -0.80), lgb=(0.0907, -0.60))
    best, why = promote.pick(res, nn_live)
    assert best is not None and best["name"] == "LightGBM alone"
    assert "fails the risk check" in why[-1]


def test_risk_check_uses_the_averaged_drop():
    res = _res(b5=(0.099, -0.70))
    res["blends"]["0.5"]["risk_drawdown"] = -0.20
    res["lightgbm"]["risk_drawdown"] = -0.30
    best, _ = promote.pick(res, LGB_LIVE)
    assert best is not None and best["weight"] == 0.5 and best["max_drawdown"] == -0.20
