"""The champion model: train it weekly, score every F&O stock daily.

Recipe (chosen by walk-forward experiments, see the experiment workflow): 5-day target, F&O stocks only, base EOD
features + F&O positioning + news flow, LightGBM, trained on the latest 6 years.

    python -m t2.models.champion train   --book futures|cash   # weekly -> model repo <prefix>/ (+ history)
    python -m t2.models.champion signals --book futures|cash   # daily  -> dataset <signals>/date=<session>.parquet

Two books share the code:
  futures  F&O stocks, long/short stock futures (needs a large account)
  cash     all liquid stocks, long-only cash delivery, few positions (small accounts, e.g. Rs 2.5 lakh)
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

import lightgbm as lgb
import polars as pl
from huggingface_hub import HfApi, hf_hub_download

from t2.data import hf_store
from t2.features import eod, extra
from t2.models.baseline import SEEDS, Config, features, predict, train_seeds

MODEL_REPO = os.environ.get("HF_MODEL_REPO", "harcorp/t2-models")


@dataclass(frozen=True)
class Champion:
    recipe: Config
    book: dict
    prefix: str  # model repo folder
    signals: str  # dataset folder
    blend: bool = False  # rank-blend in the neural model at the promoted weight (t2.models.promote)
    market_filter: int = 0  # days of the market trend filter stamped on the signals (0 = none)
    market_band: float = 0.0  # buffer: to cash only when the market closes this far below its average


CHAMPIONS = {
    "futures": Champion(
        Config(target="y5", train_years=6, rounds=300, universe="fno", train_universe="fno", extras=("fno", "news")),
        {"k": 10, "exit_k": 50, "notional_per_position": 500_000.0, "vehicle": "fut"},
        "champion",
        "signals",
        blend=True,  # LightGBM alone until a comparison promotes a blend (live/futures.json)
    ),
    "cash": Champion(
        Config(target="y5", train_years=6, rounds=300, universe="all", train_universe="all", extras=("fno", "news")),
        {"k": 5, "exit_k": 200, "notional_per_position": 48_000.0, "vehicle": "delivery", "long_only": True},
        "champion-cash",
        "signals-cash",
        blend=True,  # the weight is promoted automatically (live/cash.json on the model repo)
        market_filter=200,  # 2026-12-02 comparison: worst drop -36% -> -14%, Sharpe 1.90 -> 1.85
        market_band=0.01,  # 2026-12-04: switches 7.9 -> 4.9 a year, annual +30.7% -> +30.9%, worst -13.5% -> -12.5%
    ),
}


def panels(data: Path, recipe: Config) -> tuple[pl.DataFrame, pl.DataFrame]:
    """(all liquid stocks, the recipe's universe): every feature group of the recipe; F&O stocks only
    (point-in-time) for the fno universe. The neural model always scores all stocks (as it was tested)."""
    root = eod.fetch(data, fno=True)
    full = eod.build(eod.load(root))
    full = extra.add_fno(full, root)
    full = extra.add_news(full, extra.fetch_news(root))
    if recipe.universe == "fno":
        return full, full.join(eod.fno_members(root), on=["date", "symbol"])
    return full, full


def panel(data: Path, recipe: Config) -> pl.DataFrame:
    return panels(data, recipe)[1]


def git_sha() -> str:
    sha = os.environ.get("GITHUB_SHA")
    if sha:
        return sha
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def cmd_train(data: Path, name: str) -> None:
    ch = CHAMPIONS[name]
    p = panel(data, ch.recipe)
    last = p["date"].max()
    assert isinstance(last, date)
    window = p.filter(pl.col("date") >= date(last.year - ch.recipe.train_years, 1, 1))
    models = train_seeds(window, ch.recipe)
    info = hf_store.retry(hf_store.api().dataset_info, hf_store.DATASET_REPO)
    meta = {
        "name": name,
        "trained_on": str(date.today()),
        "data_last_date": str(last),
        "train_rows": window.filter(pl.col(ch.recipe.target).is_not_null()).height,
        "recipe": asdict(ch.recipe),
        "universe": eod.UNIVERSE,
        "book": ch.book,
        "features": features(ch.recipe),
        "seeds": list(SEEDS),  # model.txt is seed 0, model-<seed>.txt the others; scores are averaged
        "code_commit": git_sha(),
        "data_commit": info.sha,
    }
    with tempfile.TemporaryDirectory() as tmp:
        for sub in (ch.prefix, f"history/{name}/{last}"):
            d = Path(tmp) / sub
            d.mkdir(parents=True)
            for seed, m in zip(SEEDS, models, strict=True):
                m.save_model(str(d / ("model.txt" if seed == 0 else f"model-{seed}.txt")))
            (d / "meta.json").write_text(json.dumps(meta, indent=2))
        hf_store.retry(
            HfApi(token=os.environ.get("HF_TOKEN")).upload_folder,
            repo_id=MODEL_REPO,
            folder_path=tmp,
            commit_message=f"{name} champion: trained to {last}",
        )
    print(json.dumps(meta, indent=2))


def load_champion(name: str = "futures") -> tuple[list[lgb.Booster], dict]:
    """The champion's models (one per seed; older champions have one) and its meta."""
    token = os.environ.get("HF_TOKEN")
    prefix = CHAMPIONS[name].prefix
    meta = json.loads(Path(hf_store.retry(hf_hub_download, MODEL_REPO, f"{prefix}/meta.json", token=token)).read_text())
    files = ["model.txt" if s == 0 else f"model-{s}.txt" for s in meta.get("seeds", [0])]
    paths = [hf_store.retry(hf_hub_download, MODEL_REPO, f"{prefix}/{f}", token=token) for f in files]
    return [lgb.Booster(model_file=p) for p in paths], meta


def score_latest(p: pl.DataFrame, models: lgb.Booster | list[lgb.Booster], feats: list[str]) -> pl.DataFrame:
    last = p["date"].max()
    day = p.filter(pl.col("date") == last)
    scores = predict(models if isinstance(models, list) else [models], day.select(feats).to_numpy())
    return (
        day.select("date", "symbol", "close")
        .with_columns(pl.Series("score", scores))
        .sort("score", descending=True)
        .with_row_index("rank", offset=1)
    )


def blend_signals(sig: pl.DataFrame, nn_scores: pl.DataFrame, w: float) -> pl.DataFrame:
    """Re-rank the day's LightGBM signals by `w` x neural percentile rank + (1 - w) x LightGBM percentile rank.

    Stocks the neural model did not score keep only their LightGBM rank. The model scores are kept as
    lgb_score and nn_score."""
    pct = (pl.col("score").rank() / pl.col("score").count()).alias("r")
    nn_scores = nn_scores.join(sig.select("symbol"), on="symbol")  # ranks among the book's stocks only
    j = (
        sig.drop("rank")
        .with_columns(pct)
        .join(
            nn_scores.select("symbol", pl.col("score").alias("nn_score")).with_columns(
                (pl.col("nn_score").rank() / pl.col("nn_score").count()).alias("r_nn")
            ),
            on="symbol",
            how="left",
        )
    )
    return (
        j.with_columns(
            pl.col("score").alias("lgb_score"),
            pl.when(pl.col("r_nn").is_not_null())
            .then(w * pl.col("r_nn") + (1 - w) * pl.col("r"))
            .otherwise(pl.col("r"))
            .alias("score"),
        )
        .drop("r", "r_nn")
        .sort("score", descending=True)
        .with_row_index("rank", offset=1)
    )


def add_neural(
    sig: pl.DataFrame, p: pl.DataFrame, book: str = "cash", data: Path | None = None
) -> tuple[pl.DataFrame, str]:
    """The promoted setup: LightGBM alone (weight 0), or the blend when the neural models load and score.
    Falls back to LightGBM alone, with a warning, when they do not."""
    from t2.models import promote

    try:
        live = promote.current(book)
    except Exception as exc:
        print(f"::warning::promotion file unreadable ({type(exc).__name__}); using the default setup", flush=True)
        live = dict(promote.DEFAULTS[book])
    if not live["weight"]:
        print(f"promoted setup: {live['name']} (since {live['promoted']})", flush=True)
        return sig, "lightgbm"
    try:
        from t2.models import neural

        models = neural.load_live(book=book)
        w = float(models[0][1].get("weight", live["weight"]))  # the weight the trained models were made for
        if w != live["weight"]:
            print(f"newly promoted {live['name']} is still training; blending at {w:g} meanwhile", flush=True)
        nn_scores = neural.score_live(p, models, data)
        trained = max(m["data_last_date"] for _, m in models)
        print(f"neural: {len(models)} seeds trained to {trained}, weight {w:g}, {nn_scores.height} stocks scored")
        out = blend_signals(sig, nn_scores, w).with_columns(pl.lit(trained).alias("nn_data_last_date"))
        return out, "neural" if w == 1 else f"blend {w:g}"
    except Exception as exc:  # the blend is an upgrade: never lose the day's signals over it
        print(f"::warning::neural model unavailable ({type(exc).__name__}: {exc}); LightGBM alone", flush=True)
        return sig, "lightgbm"


def lots(root: Path, session: date) -> pl.DataFrame:
    """Near-month stock futures for the session: expiry and lot size per symbol (rolled 3+ days before expiry)."""
    fo = eod.table(root, "fo_daily").filter((pl.col("date") == session) & (pl.col("instrument") == "FUTSTK"))
    return (
        fo.filter((pl.col("expiry") - pl.col("date")).dt.total_days() >= 3)
        .sort("expiry")
        .group_by("symbol")
        .agg(
            pl.col("expiry").first().alias("fut_expiry"),
            pl.col("lot_size").first(),
            pl.col("close").first().alias("fut_close"),
        )
        .collect()
    )


def market_on(full: pl.DataFrame, session: date, days: int, band: float = 0.0) -> tuple[bool, float | None]:
    """The market trend filter for orders on the next session, and how far the market is from its average.

    Invested while the equal-weight market index is at or above its `days`-day average; with a `band`, an invested
    book only goes to cash below average x (1 - band). Same rule as the backtest (t2.backtest.holding.market_trend).
    Returns (on, distance from the average in percent at `session`'s close).
    """
    import math

    from t2.backtest.holding import market_gap, market_trend

    t = market_trend(full, days, band).filter(pl.col("date") == session)
    on = bool(t["on"][0]) if t.height else True
    g = market_gap(full, days).filter(pl.col("date") == session)
    gap = round((math.exp(g["gap"][0]) - 1) * 100, 2) if g.height and g["gap"][0] is not None else None
    buf = f", buffer {band:.0%}" if band else ""
    where = f", market {gap:+.2f}% vs its average" if gap is not None else ""
    print(f"market filter ({days} days{buf}) at {session}: {'invested' if on else 'in cash'}{where}")
    return on, gap


def cmd_signals(data: Path, name: str, max_age_days: int) -> None:
    ch = CHAMPIONS[name]
    model, meta = load_champion(name)
    full, p = panels(data, ch.recipe)
    sig = score_latest(p, model, meta["features"])
    session = sig["date"][0]
    age = (date.today() - session).days
    if age > max_age_days:
        raise SystemExit(f"stale data: latest session {session} is {age} days old (max {max_age_days})")
    used = "lightgbm"
    if ch.blend:
        sig, used = add_neural(sig, full, name, data)
    sig = sig.join(lots(data, session), on="symbol", how="left").with_columns(
        pl.lit(used).alias("model"),
        pl.lit(meta["data_last_date"]).alias("model_data_last_date"),
        pl.lit(meta["code_commit"]).alias("model_commit"),
    )
    if ch.market_filter:
        on, gap = market_on(full, session, ch.market_filter, ch.market_band)
        sig = sig.with_columns(
            pl.lit(on).alias("market_on"),
            pl.lit(ch.market_filter).alias("market_days"),
            pl.lit(gap, dtype=pl.Float64).alias("market_gap_pct"),
            pl.lit(ch.market_band, dtype=pl.Float64).alias("market_band"),
        )
    missing = sig.filter(pl.col("lot_size").is_null()).height
    print(f"signals for {session} ({used}): {sig.height} stocks ({missing} without a futures lot)")
    print(sig.head(10).select("rank", "symbol", "score", "close", "lot_size"))
    print(sig.tail(10).select("rank", "symbol", "score", "close", "lot_size"))
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / ch.signals / f"date={session}.parquet"
        out.parent.mkdir(parents=True)
        sig.write_parquet(out)
        hf_store.upload_folder(Path(tmp), f"{name} signals for {session} ({sig.height} stocks, {used})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for cmd in ("train", "signals"):
        c = sub.add_parser(cmd)
        c.add_argument("--book", choices=sorted(CHAMPIONS), default="futures")
        c.add_argument("--data", default="data/hf")
        if cmd == "signals":
            c.add_argument("--max-age-days", type=int, default=4, help="fail if the latest session is older")
    a = ap.parse_args(argv)
    if a.cmd == "train":
        cmd_train(Path(a.data), a.book)
    else:
        cmd_signals(Path(a.data), a.book, a.max_age_days)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
