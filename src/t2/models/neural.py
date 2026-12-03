# pyright: reportMissingImports=false, reportAttributeAccessIssue=false
"""Neural challenger: a selective state-space (Mamba-style) encoder per stock + attention across stocks.

Same recipe and same tests as the LightGBM champion (5-day rank target, all liquid stocks, base + F&O + news
inputs, 6 training years, 10-session embargo, every year scored on data the model never saw), so the two compare
like for like. Runs on GitHub Actions CPUs (workflow: neural); torch is installed there, not on the server.

Inputs per stock and day: the champion's 46 features plus, since step 2, what its headlines say: each headline's
384-number vector (t2.news.embed) averaged per session and compressed to `news_dims` numbers, with the compression
fitted only on years before the test year. LightGBM never sees the headline text.

Architecture (about 1M parameters at the defaults):
  each stock's last `lookback` days (46 + news inputs + a present flag) -> linear -> `layers` x [RMSNorm -> Mamba block,
  RMSNorm -> SwiGLU] -> last state -> RMSNorm -> attention across all stocks that day -> SwiGLU -> score
Training: each step samples trading days, scores a random subset of that day's stocks and maximises the
correlation of score and the day's target rank (directly the rank-IC the champion is judged on). The best
checkpoint on a held-out validation window (before the embargo) is kept.

Long runs are split over up to three chained jobs (GitHub stops a job at 6 hours): --budget-min stops training and
saves a checkpoint, --resume continues it, --final finishes with the best weights whatever happens.
The comparison also scores rank-averaged blends of the two models.

    python -m t2.models.neural fold --year 2024 --out reports/neural/2024
    python -m t2.models.neural compare --folds reports/neural --out reports/compare
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import time
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import torch
import torch.nn.functional as F
from torch import nn

from t2.models import seqdata
from t2.models.baseline import Config, evaluate, features, load_panels, walk_forward

RECIPE = Config(target="y5", train_years=6, universe="all", train_universe="all", extras=("fno", "news"), top_k=10)


@dataclass
class NNConfig:
    d_model: int = 128
    layers: int = 3
    d_state: int = 8
    expand: int = 2
    heads: int = 4
    lookback: int = 60
    dropout: float = 0.1
    steps: int = 10000
    news_dims: int = 32  # headline vectors compressed to this many inputs (0 = off)
    batch_stocks: int = 384
    days_per_step: int = 2
    lr: float = 1e-3
    weight_decay: float = 0.01
    warmup: int = 200
    valid_days: int = 120
    eval_every: int = 250
    seed: int = 0


# ----- model -----
class RMSNorm(nn.Module):
    def __init__(self, d: int, eps: float = 1e-6):
        super().__init__()
        self.w = nn.Parameter(torch.ones(d))
        self.eps = eps

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x * torch.rsqrt(x.pow(2).mean(-1, keepdim=True) + self.eps) * self.w


class SwiGLU(nn.Module):
    def __init__(self, d: int, hidden: int, dropout: float):
        super().__init__()
        self.w1, self.w3 = nn.Linear(d, hidden, bias=False), nn.Linear(d, hidden, bias=False)
        self.w2 = nn.Linear(hidden, d, bias=False)
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.drop(self.w2(F.silu(self.w1(x)) * self.w3(x)))


class Mamba(nn.Module):
    """Selective state-space block (Mamba-1 style) in plain PyTorch: input-dependent step size, B and C,
    diagonal A, causal depthwise convolution and a SiLU gate. The scan is a short loop over the lookback."""

    def __init__(self, d: int, d_state: int, expand: int, conv: int = 4):
        super().__init__()
        di = expand * d
        self.di, self.ds, self.dt_rank = di, d_state, math.ceil(d / 16)
        self.in_proj = nn.Linear(d, 2 * di, bias=False)
        self.conv = nn.Conv1d(di, di, conv, groups=di, padding=conv - 1)
        self.x_proj = nn.Linear(di, self.dt_rank + 2 * d_state, bias=False)
        self.dt_proj = nn.Linear(self.dt_rank, di)
        dt = torch.exp(torch.rand(di) * (math.log(0.1) - math.log(0.001)) + math.log(0.001))
        with torch.no_grad():
            self.dt_proj.bias.copy_(dt + torch.log(-torch.expm1(-dt)))  # softplus^-1: steps start in [0.001, 0.1]
        self.A_log = nn.Parameter(torch.log(torch.arange(1, d_state + 1, dtype=torch.float32)).repeat(di, 1))
        self.D = nn.Parameter(torch.ones(di))
        self.out_proj = nn.Linear(di, d, bias=False)

    def forward(self, u: torch.Tensor) -> torch.Tensor:  # (B, L, d)
        b, length, _ = u.shape
        x, z = self.in_proj(u).chunk(2, dim=-1)
        x = F.silu(self.conv(x.transpose(1, 2))[..., :length].transpose(1, 2))
        dt, bm, cm = self.x_proj(x).split([self.dt_rank, self.ds, self.ds], dim=-1)
        dt = F.softplus(self.dt_proj(dt))  # (B, L, di)
        a = -torch.exp(self.A_log)  # (di, ds)
        h = u.new_zeros(b, self.di, self.ds)
        ys = []
        for t in range(length):
            da = torch.exp(dt[:, t, :, None] * a)
            h = da * h + (dt[:, t, :, None] * bm[:, t, None, :]) * x[:, t, :, None]
            ys.append((h * cm[:, t, None, :]).sum(-1))
        y = torch.stack(ys, dim=1) + x * self.D
        return self.out_proj(y * F.silu(z))


class T2Net(nn.Module):
    def __init__(self, n_in: int, c: NNConfig):
        super().__init__()
        d = c.d_model
        self.inp = nn.Linear(n_in, d)
        self.blocks = nn.ModuleList()
        for _ in range(c.layers):
            self.blocks.append(
                nn.ModuleList(
                    [RMSNorm(d), Mamba(d, c.d_state, c.expand), RMSNorm(d), SwiGLU(d, int(d * 8 / 3), c.dropout)]
                )
            )
        self.norm = RMSNorm(d)
        self.mix_norm = RMSNorm(d)
        self.mix = nn.MultiheadAttention(d, c.heads, dropout=c.dropout, batch_first=True)
        self.ff_norm = RMSNorm(d)
        self.ff = SwiGLU(d, int(d * 8 / 3), c.dropout)
        self.head = nn.Linear(d, 1)
        self.drop = nn.Dropout(c.dropout)

    def encode(self, x: torch.Tensor) -> torch.Tensor:
        """(N, L, n_in) -> (N, d): each stock's own history."""
        h = self.inp(x)
        for n1, mamba, n2, ff in self.blocks:  # type: ignore[misc]
            h = h + self.drop(mamba(n1(h)))
            h = h + ff(n2(h))
        return self.norm(h[:, -1])

    def score(self, h: torch.Tensor) -> torch.Tensor:
        """(N, d) for one day's stocks -> (N,) scores, each stock attending to all the others."""
        q = self.mix_norm(h).unsqueeze(0)
        h = h + self.mix(q, q, q, need_weights=False)[0].squeeze(0)
        h = h + self.ff(self.ff_norm(h))
        return self.head(h).squeeze(-1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.score(self.encode(x))


def n_params(m: nn.Module) -> int:
    return sum(p.numel() for p in m.parameters())


def corr_loss(score: torch.Tensor, label: torch.Tensor) -> torch.Tensor:
    s, y = score - score.mean(), label - label.mean()
    return -(s * y).sum() / (s.norm() * y.norm() + 1e-8)


# ----- training -----
@torch.no_grad()
def predict_day(
    model: T2Net, cube: seqdata.Cube, day: int, lookback: int, chunk: int = 1024
) -> tuple[np.ndarray, np.ndarray]:
    model.eval()
    idx = np.nonzero(cube.present[day])[0]
    if not len(idx):
        return idx, np.zeros(0, dtype=np.float32)
    hs = [
        model.encode(torch.from_numpy(seqdata.windows(cube, day, lookback, idx[i : i + chunk])))
        for i in range(0, len(idx), chunk)
    ]
    return idx, model.score(torch.cat(hs)).numpy()


def valid_ic(model: T2Net, cube: seqdata.Cube, days: np.ndarray, lookback: int) -> float:
    ics = []
    for d in days:
        idx, s = predict_day(model, cube, int(d), lookback)
        ic = seqdata.rank_ic(s, cube.label[d, idx])
        if math.isfinite(ic):
            ics.append(ic)
    return float(np.mean(ics)) if ics else float("nan")


def train_fold(
    cube: seqdata.Cube,
    days: dict[str, np.ndarray],
    c: NNConfig,
    resume: dict | None = None,
    budget_s: float | None = None,
) -> tuple[T2Net, dict, dict | None]:
    """Train, keeping the checkpoint with the best validation IC.

    GitHub jobs stop at 6 hours, so long runs are split: with `budget_s`, training stops when the time is up and
    the third value is a checkpoint (`resume` continues it exactly where it stopped). It is None when finished.
    The returned model always carries the best weights seen so far."""
    torch.manual_seed(c.seed)
    rng = np.random.default_rng(c.seed)
    model = T2Net(cube.x.shape[2], c)
    opt = torch.optim.AdamW(model.parameters(), lr=c.lr, weight_decay=c.weight_decay)
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: min(1.0, (s + 1) / c.warmup) * 0.5 * (1 + math.cos(math.pi * min(1.0, s / c.steps)))
    )
    labelled = np.isfinite(cube.label) & cube.present
    train_days = np.array([d for d in days["train"] if labelled[d].sum() >= 50])
    valid_days = days["valid"][::3]
    best_ic, best_state, history, first, spent = -math.inf, None, [], 1, 0.0
    if resume:
        model.load_state_dict(resume["model"])
        opt.load_state_dict(resume["opt"])
        sched.load_state_dict(resume["sched"])
        torch.set_rng_state(resume["torch_rng"])
        rng.bit_generator.state = resume["meta"]["rng"]
        best_state = resume["best_state"] or None
        best_ic, history = resume["meta"]["best_ic"], resume["meta"]["history"]
        first, spent = resume["meta"]["step"] + 1, resume["meta"]["secs"]
    t0 = time.time()
    step, ckpt = first - 1, None
    for step in range(first, c.steps + 1):
        model.train()
        opt.zero_grad()
        total = 0.0
        for _ in range(c.days_per_step):
            d = int(rng.choice(train_days))
            ok = np.nonzero(labelled[d])[0]
            if len(ok) > c.batch_stocks:
                ok = rng.choice(ok, c.batch_stocks, replace=False)
            xb = torch.from_numpy(seqdata.windows(cube, d, c.lookback, ok))
            loss = corr_loss(model(xb), torch.from_numpy(cube.label[d, ok])) / c.days_per_step
            loss.backward()
            total += float(loss)
        nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step()
        sched.step()
        if step % c.eval_every == 0 or step == c.steps:
            ic = valid_ic(model, cube, valid_days, c.lookback) if len(valid_days) else -total
            history.append(
                {"step": step, "train_corr": -total, "valid_ic": ic, "secs": round(spent + time.time() - t0)}
            )
            print(json.dumps(history[-1]), flush=True)
            if ic > best_ic:
                best_ic, best_state = ic, {k: v.detach().clone() for k, v in model.state_dict().items()}
        if budget_s is not None and time.time() - t0 > budget_s and step < c.steps:
            ckpt = {
                "model": {k: v.detach().clone() for k, v in model.state_dict().items()},
                "opt": opt.state_dict(),
                "sched": sched.state_dict(),
                "torch_rng": torch.get_rng_state(),
                "best_state": best_state or {},
                "meta": {"step": step, "best_ic": best_ic, "history": history, "rng": rng.bit_generator.state,
                         "secs": round(spent + time.time() - t0)},
            }  # fmt: skip
            print(f"time budget reached at step {step}/{c.steps}", flush=True)
            break
    if best_state is not None:
        model.load_state_dict(best_state)
    return (
        model,
        {
            "best_valid_ic": best_ic,
            "history": history,
            "steps_done": step,
            "train_days": len(train_days),
            "params": n_params(model),
        },
        ckpt,
    )


def save_ckpt(ckpt: dict, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    torch.save({k: v for k, v in ckpt.items() if k != "meta"}, out / "ckpt.pt")
    (out / "ckpt.json").write_text(json.dumps(ckpt["meta"]))


def load_ckpt(folder: Path) -> dict | None:
    if not (folder / "ckpt.pt").exists():
        return None
    ck = torch.load(folder / "ckpt.pt", weights_only=True)
    ck["meta"] = json.loads((folder / "ckpt.json").read_text())
    return ck


def load_news_vectors(
    root: Path, sessions: list, offline: bool, years: list[int] | None = None
) -> tuple[pl.DataFrame, np.ndarray]:
    """Mean headline vector per (session, stock); `years` limits the download (daily scoring needs ~2 years)."""
    from t2.data import hf_store
    from t2.features import extra
    from t2.news import embed

    if not offline:
        if years is None:
            embed.fetch(root, table="news_emb")
        else:
            for y in years:
                hf_store.download(f"news_emb/year={y}.parquet", root)
    pick = years and {f"year={y}.parquet" for y in years}
    files = sorted(f for f in (root / "news_emb").glob("*.parquet") if not pick or f.name in pick)
    if not files:
        raise SystemExit("news_emb is not on the dataset yet: run the news-embed workflow first")
    df = pl.concat([pl.read_parquet(f) for f in files])
    keys, vecs = extra.news_emb_by_session(df, embed.from_frame(df), sessions)
    print(f"news vectors: {df.height:,} headlines -> {keys.height:,} stock-days", flush=True)
    return keys, vecs


# ----- CLI: one walk-forward year -----
def cmd_fold(a: argparse.Namespace) -> None:
    out = Path(a.out)
    prev = Path(a.resume) if a.resume else None
    if prev and (prev / "fold.json").exists():  # an earlier job already finished this year
        shutil.copytree(prev, out, dirs_exist_ok=True)
        print(f"{a.year} already finished in an earlier job", flush=True)
        return
    torch.set_num_threads(os.cpu_count() or 4)
    c = NNConfig(steps=a.steps, d_model=a.d_model, layers=a.layers, lookback=a.lookback, news_dims=a.news_dims,
                 dropout=a.dropout, weight_decay=a.weight_decay, eval_every=a.eval_every, seed=a.seed)  # fmt: skip
    t0 = time.time()
    panel, _ = load_panels(RECIPE, Path(a.data), a.offline)
    feats = features(RECIPE)
    if c.news_dims:
        sessions = panel.select(pl.col("date").unique().sort())["date"].to_list()
        keys, vecs = load_news_vectors(Path(a.data), sessions, a.offline)
        cols, names = seqdata.news_columns(keys, vecs, date(a.year, 1, 1), c.news_dims)
        panel = panel.join(cols, on=["date", "symbol"], how="left")
        feats = feats + names
    train_start = date(a.year - RECIPE.train_years, 1, 1)
    cube = seqdata.build(
        panel, feats, RECIPE.target, train_start - timedelta(days=c.lookback * 2), date(a.year, 12, 31)
    )
    days = seqdata.split_days(cube, a.year, train_start, RECIPE.embargo_days, c.valid_days)
    if not len(days["test"]):
        raise SystemExit(f"no data for {a.year}")
    seqdata.scale(cube, days["train"])
    print(f"cube {cube.x.shape} built in {time.time() - t0:.0f}s; train {len(days['train'])} days, "
          f"valid {len(days['valid'])}, test {len(days['test'])}", flush=True)  # fmt: skip
    resume = load_ckpt(prev) if prev else None
    budget = a.budget_min * 60 - (time.time() - t0) if a.budget_min else None
    model, info, ckpt = train_fold(cube, days, c, resume, budget)
    if ckpt is not None and not a.final:
        save_ckpt(ckpt, out)
        print(f"checkpoint saved at step {ckpt['meta']['step']}; the next job continues", flush=True)
        return
    rows = []
    for d in days["test"]:
        idx, s = predict_day(model, cube, int(d), c.lookback)
        rows += [(cube.dates[d], cube.symbols[i], float(v)) for i, v in zip(idx, s, strict=True)]
    preds = pl.DataFrame(rows, schema={"date": pl.Date, "symbol": pl.Utf8, "score": pl.Float64}, orient="row")
    scored = preds.join(panel.select("date", "symbol", "close", RECIPE.target), on=["date", "symbol"]).filter(
        pl.col(RECIPE.target).is_not_null()
    )
    m = {"year": a.year, "secs": round(time.time() - t0)} | evaluate(scored, RECIPE)
    out.mkdir(parents=True, exist_ok=True)
    for f in ("ckpt.pt", "ckpt.json"):
        (out / f).unlink(missing_ok=True)
    preds.write_parquet(out / "preds.parquet")
    (out / "fold.json").write_text(
        json.dumps({"metrics": m, "train": info, "config": asdict(c)}, indent=2, default=str)
    )
    torch.save(model.state_dict(), out / "model.pt")
    print(json.dumps({k: round(v, 4) if isinstance(v, float) else v for k, v in m.items()}), flush=True)


# ----- the model that trades: trained on everything so far, scored daily -----
# The architecture comes from the promoted setup (t2.models.promote: live/cash.json), applied over these defaults.
LIVE = NNConfig(d_model=64, lookback=60, news_dims=0, dropout=0.3, weight_decay=0.1, eval_every=100, steps=3000)
LIVE_PREFIX = "neural-cash"  # model repo folder: <prefix>/seed=<n>/{model.pt, live.json}


def live_prefix(book: str = "cash") -> str:
    return f"neural-{book}"


def live_cube(panel: pl.DataFrame, feats: list[str], start: date, end: date) -> seqdata.Cube:
    return seqdata.build(panel, feats, RECIPE.target, start, end)


def cmd_live(a: argparse.Namespace) -> None:
    """Train one seed of the live model on all labelled data (the champion's 6-year window) and publish it."""
    from t2.models import promote
    from t2.models.champion import MODEL_REPO, git_sha

    live = promote.current(a.book)
    prefix = live_prefix(a.book)
    if not live["weight"]:
        print(f"promoted setup is {live['name']}: no neural model to train", flush=True)
        return
    torch.set_num_threads(os.cpu_count() or 4)
    over = {"seed": a.seed} | ({"steps": a.steps} if a.steps else {})
    c = NNConfig(**(asdict(LIVE) | {k: v for k, v in live["config"].items() if k in promote.NN_KEYS} | over))
    t0 = time.time()
    panel, _ = load_panels(RECIPE, Path(a.data), a.offline)
    feats = features(RECIPE)
    last = panel["date"].max()
    assert isinstance(last, date)
    news: dict = {}
    if c.news_dims:  # the compression is fitted on every headline so far, saved with the model
        sessions = panel.select(pl.col("date").unique().sort())["date"].to_list()
        keys, vecs = load_news_vectors(Path(a.data), sessions, a.offline)
        mean, comp = seqdata.news_fit(keys, vecs, last + timedelta(days=1), c.news_dims)
        cols, names = seqdata.news_project(keys, vecs, mean, comp)
        panel = panel.join(cols, on=["date", "symbol"], how="left")
        feats = feats + names
        news = {"news_mean": mean.tolist(), "news_comp": comp.tolist()}
    train_start = date(last.year - RECIPE.train_years, 1, 1)
    cube = live_cube(panel, feats, train_start - timedelta(days=c.lookback * 2), last)
    days = seqdata.split_live(cube, train_start, RECIPE.embargo_days, c.valid_days)
    med, sc = seqdata.scale(cube, days["train"])
    print(f"cube {cube.x.shape}; train {len(days['train'])} days to {cube.dates[days['train'][-1]]}, "
          f"valid {len(days['valid'])} days to {cube.dates[days['valid'][-1]]}", flush=True)  # fmt: skip
    budget = a.budget_min * 60 - (time.time() - t0) if a.budget_min else None
    model, info, _ = train_fold(cube, days, c, None, budget)
    meta = {
        "name": prefix,
        "seed": a.seed,
        "weight": live["weight"],
        "setup": f"{live['name']} (promoted {live['promoted']}, run {live['run']})",
        "trained_on": str(date.today()),
        "data_last_date": str(last),
        "valid_last_date": str(cube.dates[days["valid"][-1]]),
        "config": asdict(c),
        "features": feats,
        "median": med.tolist(),
        "scale": sc.tolist(),
        "best_valid_ic": info["best_valid_ic"],
        "steps_done": info["steps_done"],
        "params": info["params"],
        "code_commit": git_sha(),
    } | news
    out = Path(a.out)
    for sub in (f"{prefix}/seed={a.seed}", f"history/{prefix}/{last}/seed={a.seed}"):
        d = out / sub
        d.mkdir(parents=True, exist_ok=True)
        torch.save(model.state_dict(), d / "model.pt")
        (d / "live.json").write_text(json.dumps(meta, indent=2))
    print(json.dumps({k: v for k, v in meta.items() if k not in ("median", "scale", "features")}), flush=True)
    if a.publish:
        from huggingface_hub import HfApi

        from t2.data import hf_store

        hf_store.retry(
            HfApi(token=os.environ.get("HF_TOKEN")).upload_folder,
            repo_id=MODEL_REPO,
            folder_path=str(out),
            commit_message=f"{prefix} seed {a.seed}: trained to {last}",
        )


def load_live(folder: Path | None = None, book: str = "cash") -> list[tuple[T2Net, dict]]:
    """The published live models (one per seed), from the model repo or a local folder laid out like it."""
    prefix = live_prefix(book)
    if folder is None:
        from huggingface_hub import snapshot_download

        from t2.data import hf_store
        from t2.models.champion import MODEL_REPO

        folder = Path(hf_store.retry(snapshot_download, MODEL_REPO, allow_patterns=[f"{prefix}/*/*"],
                                     token=os.environ.get("HF_TOKEN")))  # fmt: skip
    metas = [(f, json.loads(f.read_text())) for f in sorted((folder / prefix).glob("seed=*/live.json"))]
    if not metas:
        raise FileNotFoundError(f"no {prefix} models found")

    def setup(m: dict) -> str:  # seeds of one setup share everything but the seed
        return json.dumps({k: v for k, v in m["config"].items() if k != "seed"} | {"w": m.get("weight")},
                          sort_keys=True)  # fmt: skip

    newest = setup(max(metas, key=lambda fm: (fm[1]["trained_on"], fm[1]["data_last_date"]))[1])
    out = []
    for f, meta in metas:
        if setup(meta) != newest:  # a seed left over from an earlier setup (e.g. its retrain failed)
            print(f"skipping {f.parent.name}: trained for an earlier setup", flush=True)
            continue
        m = T2Net(len(meta["features"]) + 1, NNConfig(**meta["config"]))
        m.load_state_dict(torch.load(f.parent / "model.pt", weights_only=True))
        out.append((m, meta))
    return out


def score_live(panel: pl.DataFrame, models: list[tuple[T2Net, dict]], data: Path | None = None) -> pl.DataFrame:
    """(symbol, score) for the panel's latest session: each seed's daily percentile rank, averaged.
    Models with headline inputs need the recent headline vectors (downloaded into `data`)."""
    last = panel["date"].max()
    assert isinstance(last, date)
    news = None
    runs = []
    for model, meta in models:
        c = NNConfig(**meta["config"])
        start = last - timedelta(days=c.lookback * 2)
        p = panel
        if c.news_dims:
            if news is None:
                sessions = panel.select(pl.col("date").unique().sort())["date"].to_list()
                root = data or Path("data/hf")
                news = load_news_vectors(root, sessions, False, sorted({start.year, last.year}))
            cols, _ = seqdata.news_project(
                *news, np.asarray(meta["news_mean"], np.float32), np.asarray(meta["news_comp"], np.float32)
            )
            p = panel.join(cols, on=["date", "symbol"], how="left")
        cube = live_cube(p, meta["features"], start, last)
        seqdata.apply_scale(cube, np.asarray(meta["median"], np.float32), np.asarray(meta["scale"], np.float32))
        idx, s = predict_day(model, cube, len(cube.dates) - 1, c.lookback)
        runs.append((meta["seed"], pl.DataFrame({"date": [last] * len(idx), "symbol": [cube.symbols[i] for i in idx],
                                                 "score": s.astype(np.float64)})))  # fmt: skip
    return seed_average(runs).select("symbol", "score")


# ----- CLI: compare against the LightGBM champion -----
CASH_BOOK = {"k": 5, "exit_k": 200, "notional": 48_000.0, "long_only": True, "vehicle": "delivery"}  # config/paper
MARKET_FILTERS = (100, 200)  # days of the market trend filter tried on every book (0 = always invested)
RISK_KS = (5, 10, 20)  # book sizes whose worst drops (as traded) are averaged for the promotion risk check
STOPS = (0.10, 0.15)  # per-position stop-losses tried on the book as it trades (with its live market filter)
BANDS = (0.0, 0.01, 0.02)  # buffers below the market average before the filter goes to cash (against flip-flopping)


def book_setup(book: str) -> tuple[Config, dict]:
    """(LightGBM recipe, book rules) a comparison uses. The neural model is the same for both books (trained on
    all liquid stocks); the futures book scores it on F&O stocks only, against the futures champion's recipe."""
    if book == "cash":
        return RECIPE, CASH_BOOK
    from dataclasses import replace

    from t2.models.champion import CHAMPIONS

    ch = CHAMPIONS[book]
    b = ch.book
    hold = {"k": b["k"], "exit_k": b["exit_k"], "notional": b["notional_per_position"], "vehicle": b["vehicle"],
            "long_only": b.get("long_only", False)}  # fmt: skip
    return replace(ch.recipe, top_k=10), hold


def book_stats(
    preds: pl.DataFrame,
    panel: pl.DataFrame,
    hold: dict | None = None,
    market: int = 0,
    stop: float = 0.0,
    band: float = 0.0,
) -> dict:
    """The book's walk-forward results; `market` > 0 adds the market trend filter of that many days. `daily` keeps
    each day's net return, so live results can be checked against the backtest's range."""
    from t2.backtest.holding import HoldConfig, market_trend, run_book, stats, yearly
    from t2.features import eod

    df = preds.select("date", "symbol", "score").join(
        panel.select("date", "symbol", "close", "y1", *eod.NEXT), on=["date", "symbol"]
    )
    if market:
        df = df.join(market_trend(panel, market, band), on="date", how="left").with_columns(
            pl.col("on").fill_null(True)
        )
    daily = run_book(df, HoldConfig(**(hold or CASH_BOOK), stop=stop))
    return {
        "overall": stats(daily),
        "yearly": yearly(daily),
        "daily": {"date": [str(d) for d in daily["date"].to_list()], "ret": [round(x, 6) for x in daily["ret"]]},
    }


BLENDS = (0.5, 0.25)  # share of the neural score; 50/50 is the pre-declared candidate, 25% is for information


def daily_rank(p: pl.DataFrame) -> pl.DataFrame:
    """Each day's scores as percentile ranks (0..1], so two models on different scales can be averaged."""
    return p.select("date", "symbol", (pl.col("score").rank() / pl.col("score").count()).over("date").alias("r"))


def blend(nn_preds: pl.DataFrame, lgb_preds: pl.DataFrame, w: float) -> pl.DataFrame:
    """Rank-average of the two models on the stocks both scored."""
    j = daily_rank(nn_preds).join(daily_rank(lgb_preds), on=["date", "symbol"], suffix="_g")
    return j.select("date", "symbol", (w * pl.col("r") + (1 - w) * pl.col("r_g")).alias("score"))


def score_agreement(nn_preds: pl.DataFrame, lgb_preds: pl.DataFrame) -> float:
    """Mean daily rank correlation between the two models: low means their mistakes differ (good for a blend)."""
    j = daily_rank(nn_preds).join(daily_rank(lgb_preds), on=["date", "symbol"], suffix="_g")
    c = j.group_by("date").agg(pl.corr("r", "r_g").alias("c"))["c"].drop_nans().mean()
    return float(c) if isinstance(c, float) else float("nan")


def seed_average(runs: list[tuple[int, pl.DataFrame]]) -> pl.DataFrame:
    """One score per (date, symbol): the mean daily rank over the seeds trained for it (a single seed's own
    scores are kept as they are)."""
    if len({s for s, _ in runs}) <= 1:
        return pl.concat([p.select("date", "symbol", "score") for _, p in runs])
    ranked = pl.concat([daily_rank(p.select("date", "symbol", "score")).with_columns(pl.lit(s).alias("seed"))
                        for s, p in runs])  # fmt: skip
    return ranked.group_by("date", "symbol").agg(pl.col("r").mean().alias("score")).sort("date", "symbol")


def model_name(cfg: dict, seeds: int = 1) -> str:
    news = cfg.get("news_dims", 0)
    parts = [f"width {cfg.get('d_model', 128)}", f"dropout {cfg.get('dropout', 0.1):g}"]
    if news:
        parts.append(f"headline vectors {news}d")
    if seeds > 1:
        parts.append(f"{seeds} seeds averaged")
    return "Neural (Mamba + cross-stock attention; " + ", ".join(parts) + ")"


def cmd_compare(a: argparse.Namespace) -> None:
    folds = sorted(Path(a.folds).rglob("fold.json"))  # a single artifact lands without its own folder
    nn_folds = [json.loads(f.read_text()) for f in folds]
    nn_preds = seed_average(
        [
            (f["config"].get("seed", 0), pl.read_parquet(p.parent / "preds.parquet"))
            for f, p in zip(nn_folds, folds, strict=True)
        ]
    )
    years = sorted({f["metrics"]["year"] for f in nn_folds})
    seeds = sorted({f["config"].get("seed", 0) for f in nn_folds})
    recipe, hold = book_setup(a.book)
    panel, train_panel = load_panels(recipe, Path(a.data), a.offline)
    nn_preds = nn_preds.join(panel.select("date", "symbol"), on=["date", "symbol"])  # the book's stocks only
    lgb_folds, lgb_preds = walk_forward(panel, years, recipe, train_panel)
    lgb_preds = lgb_preds.select("date", "symbol", "score")

    def overall(p: pl.DataFrame) -> dict:
        s = p.join(panel.select("date", "symbol", "close", recipe.target), on=["date", "symbol"], how="inner")
        return evaluate(s.filter(pl.col(recipe.target).is_not_null()), recipe)

    def yearly_ic(p: pl.DataFrame) -> dict[int, float]:
        s = p.join(panel.select("date", "symbol", recipe.target), on=["date", "symbol"]).filter(
            pl.col(recipe.target).is_not_null()
        )
        daily = s.group_by("date").agg(pl.corr("score", recipe.target, method="spearman").alias("ic"))
        by = daily.group_by(pl.col("date").dt.year().alias("y")).agg(pl.col("ic").mean()).sort("y")
        return dict(zip(by["y"].to_list(), by["ic"].to_list(), strict=True))

    cfg = nn_folds[0]["config"]
    from t2.features import eod

    res: dict = {
        "years": years,
        "universe": eod.UNIVERSE,
        "book": a.book,
        "name": model_name(cfg, len(seeds)) + ("" if a.book == "cash" else f" [{a.book} book]"),
        "seeds": seeds,
        "neural": {
            "overall": overall(nn_preds),
            "book": book_stats(nn_preds, panel, hold),
            "folds": [f["metrics"] for f in nn_folds],
            "params": nn_folds[0]["train"]["params"],
            "steps_done": [f["train"].get("steps_done") for f in nn_folds],
            "config": cfg,
        },
        "lightgbm": {"overall": overall(lgb_preds), "book": book_stats(lgb_preds, panel, hold), "folds": lgb_folds},
        "agreement": score_agreement(nn_preds, lgb_preds),
        "blends": {},
    }
    ic_years = {"neural": yearly_ic(nn_preds), "lightgbm": yearly_ic(lgb_preds)}
    for w in BLENDS:
        b = blend(nn_preds, lgb_preds, w)
        res["blends"][f"{w:g}"] = {"weight": w, "overall": overall(b), "book": book_stats(b, panel, hold)}
        ic_years[f"blend {w:g}"] = yearly_ic(b)

    def beats(r: dict) -> bool:
        g = res["lightgbm"]
        return r["overall"]["ic_mean"] > g["overall"]["ic_mean"] and (
            r["book"]["overall"]["annual_return"] > g["book"]["overall"]["annual_return"]
        )

    scored = {"Neural": nn_preds, "LightGBM champion": lgb_preds} | {
        f"Blend {w:.0%} neural": blend(nn_preds, lgb_preds, w) for w in BLENDS
    }
    res["market_filters"] = {
        str(m): {name: book_stats(p, panel, hold, market=m)["overall"] for name, p in scored.items()}
        for m in MARKET_FILTERS
    }

    from t2.models.champion import CHAMPIONS

    live_filter = CHAMPIONS[a.book].market_filter
    live_band = CHAMPIONS[a.book].market_band
    # each candidate's book as it trades live (its book's market filter): promotion judges drops on this, and
    # its daily series is what the paper book is checked against
    for name, r in [("Neural", res["neural"]), ("LightGBM champion", res["lightgbm"])] + [
        (f"Blend {w:.0%} neural", res["blends"][f"{w:g}"]) for w in BLENDS
    ]:
        r["traded"] = (
            book_stats(scored[name], panel, hold, market=live_filter, band=live_band) if live_filter else r["book"]
        )
        # one top-5 book's worst drop swings with a few different picks; the average over book sizes does not
        r["risk_drawdown"] = sum(
            book_stats(scored[name], panel, hold | {"k": k}, market=live_filter, band=live_band)["overall"][
                "max_drawdown"
            ]
            for k in RISK_KS
        ) / len(RISK_KS)
    res["stops"] = {
        "market_filter": live_filter,
        "by": {
            str(st): {
                name: book_stats(p, panel, hold, market=live_filter, stop=st, band=live_band)["overall"]
                for name, p in scored.items()
            }
            for st in (0.0, *STOPS)
        },
    }

    if live_filter:
        from t2.backtest.holding import market_trend, switches

        res["bands"] = {
            "market_filter": live_filter,
            "switches_per_year": {},
            "by": {},
        }
        for bd in BANDS:
            tr = market_trend(panel, live_filter, bd).filter(pl.col("date").dt.year().is_in(years))
            res["bands"]["switches_per_year"][f"{bd:g}"] = switches(tr) / len(years)
            res["bands"]["by"][f"{bd:g}"] = {
                name: book_stats(p, panel, hold, market=live_filter, band=bd)["overall"] for name, p in scored.items()
            }

    primary = res["blends"][f"{BLENDS[0]:g}"]
    res["verdict"] = (
        "neural beats the champion" if beats(res["neural"])
        else f"blend {BLENDS[0]:.0%} beats the champion" if beats(primary)
        else "champion stays"
    )  # fmt: skip
    res["run"] = os.environ.get("GITHUB_RUN_ID", "local")
    res["finished"] = date.today().isoformat()

    n = res["neural"]
    lines = [
        f"## {res['name']} vs LightGBM champion ({years[0]}-{years[-1]}, {n['params']:,} parameters)",
        "",
        f"**Verdict: {res['verdict']}** (needs higher rank IC and higher {a.book}-book return; the 50/50 blend is the "
        "pre-declared blend candidate)",
        "",
        f"Daily rank agreement between the two models: {res['agreement']:.2f} (1 = identical picks)",
        "",
        f"| | rank IC | IC > 0 days | top-10 up days | {a.book} book annual | Sharpe | max drawdown |",
        "|---|---|---|---|---|---|---|",
    ]
    rows = [("Neural", n), ("LightGBM champion", res["lightgbm"])] + [
        (f"Blend {w:.0%} neural", res["blends"][f"{w:g}"]) for w in BLENDS
    ]
    for name, r in rows:
        o, b = r["overall"], r["book"]["overall"]
        lines.append(
            f"| {name} | {o['ic_mean']:.4f} | {o['ic_hit']:.0%} | {o['long_hit']:.0%} | {b['annual_return']:+.1%} | "
            f"{b['sharpe']:.2f} | {b['max_drawdown']:.1%} |"
        )
    lines += [
        "",
        f"Market trend filter ({a.book} book): in cash while the equal-weight market is below its N-day average",
        "",
        "| | filter | annual | Sharpe | max drawdown | days invested |",
        "|---|---|---|---|---|---|",
    ]
    for name, r in rows:
        b = r["book"]["overall"]
        lines.append(
            f"| {name} | none | {b['annual_return']:+.1%} | {b['sharpe']:.2f} | {b['max_drawdown']:.1%} | 100% |"
        )
        for m, by in res["market_filters"].items():
            f = by[name]
            lines.append(
                f"| | {m} days | {f['annual_return']:+.1%} | {f['sharpe']:.2f} | {f['max_drawdown']:.1%} | "
                f"{f['invested_days']:.0%} |"
            )
    filt = f"{live_filter}-day market filter" if live_filter else "no market filter"
    filt += f", {live_band:.0%} buffer" if live_filter and live_band else ""
    lines += [
        "",
        f"Stop-loss per position ({a.book} book as traded: {filt}; a stopped stock waits 20 sessions)",
        "",
        "| | stop | annual | Sharpe | max drawdown | trades/day |",
        "|---|---|---|---|---|---|",
    ]
    for name, _ in rows:
        for st, by in res["stops"]["by"].items():
            f = by[name]
            label = "none" if float(st) == 0 else f"-{float(st):.0%}"
            lines.append(
                f"| {name if float(st) == 0 else ''} | {label} | {f['annual_return']:+.1%} | {f['sharpe']:.2f} | "
                f"{f['max_drawdown']:.1%} | {f['trades_per_day']:.2f} |"
            )
    if "bands" in res:
        sw = res["bands"]["switches_per_year"]
        lines += [
            "",
            f"Buffer on the {live_filter}-day market filter ({a.book} book as traded): go to cash only when the market "
            "closes more than the buffer below its average; come back at the average",
            "",
            "| | buffer | switches/yr | annual | Sharpe | max drawdown | days invested | trades/day |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for name, _ in rows:
            for bd, by in res["bands"]["by"].items():
                f = by[name]
                lines.append(
                    f"| {name if float(bd) == 0 else ''} | {'none' if float(bd) == 0 else f'{float(bd):.0%}'} | "
                    f"{sw[bd]:.1f} | {f['annual_return']:+.1%} | {f['sharpe']:.2f} | {f['max_drawdown']:.1%} | "
                    f"{f['invested_days']:.0%} | {f['trades_per_day']:.2f} |"
                )
    cols = list(ic_years)
    lines += ["", "| year | " + " | ".join(f"{c} IC" for c in cols) + " |", "|---" * (len(cols) + 1) + "|"]
    for y in years:
        lines.append(f"| {y} | " + " | ".join(f"{ic_years[c].get(y, float('nan')):.4f}" for c in cols) + " |")
    md = "\n".join(lines) + "\n"
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(res, indent=2, default=str))
    (out / "summary.md").write_text(md)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as fh:
            fh.write(md)
    print(md)
    if a.publish:
        from huggingface_hub import HfApi

        repo = os.environ.get("HF_MODEL_REPO", "harcorp/t2-models")
        suffix = "" if a.book == "cash" else f"-{a.book}"
        from t2.data import hf_store

        hf_store.retry(
            HfApi(token=os.environ.get("HF_TOKEN")).upload_file,
            path_or_fileobj=str(out / "summary.json"),
            path_in_repo=f"experiments/neural/{res['finished']}-{res['run']}{suffix}.json",
            repo_id=repo,
            commit_message=f"neural challenger: {res['verdict']}",
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fold")
    f.add_argument("--year", type=int, required=True)
    f.add_argument("--steps", type=int, default=NNConfig.steps)
    f.add_argument("--d-model", type=int, default=NNConfig.d_model)
    f.add_argument("--layers", type=int, default=NNConfig.layers)
    f.add_argument("--lookback", type=int, default=NNConfig.lookback)
    f.add_argument("--news-dims", type=int, default=NNConfig.news_dims)
    f.add_argument("--dropout", type=float, default=NNConfig.dropout)
    f.add_argument("--weight-decay", type=float, default=NNConfig.weight_decay)
    f.add_argument("--eval-every", type=int, default=NNConfig.eval_every)
    f.add_argument("--seed", type=int, default=0)
    f.add_argument("--resume", help="folder with an earlier job's checkpoint (or finished fold) for this year")
    f.add_argument("--budget-min", type=float, help="stop training after this many minutes of the job")
    f.add_argument("--final", action="store_true", help="last job: finish with the best weights even if cut short")
    lv = sub.add_parser("live", help="train one seed of the live model on all data so far")
    lv.add_argument("--seed", type=int, default=0)
    lv.add_argument("--steps", type=int, help="override the promoted setup's training steps")
    lv.add_argument("--budget-min", type=float, help="stop training after this many minutes of the job")
    lv.add_argument("--publish", action="store_true")
    c = sub.add_parser("compare")
    c.add_argument("--folds", required=True)
    c.add_argument("--publish", action="store_true")
    c.add_argument("--book", choices=("cash", "futures"), default="cash")
    lv.add_argument("--book", choices=("cash", "futures"), default="cash")
    for p in (f, c, lv):
        p.add_argument("--data", default="data/hf")
        p.add_argument("--offline", action="store_true")
        p.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    {"fold": cmd_fold, "compare": cmd_compare, "live": cmd_live}[a.cmd](a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
