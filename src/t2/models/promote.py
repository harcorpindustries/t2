"""Automatic promotion: each book (cash, futures) always trades the best tested setup.

After every full neural comparison (neural workflow) the candidates of that run are:
  LightGBM alone (weight 0), the neural model alone (weight 1) and the rank blends (weights 0.5, 0.25).
Rule (the top-3 cash-book return is too noisy to rank models, so it is not used):
  1. eligible: tested on at least the live setup's years, and its worst book drop (the book as it trades, with its
     market filter, averaged over top 5/10/20 books) is no deeper than LightGBM's in the same run
     (headline-vector models too: headlines are
     embedded every evening before the signals)
  2. best: the eligible candidate with the highest walk-forward rank IC
  3. promoted when its IC beats the live setup's by more than MARGIN and it is a different setup, or at once when the
     live setup itself fails step 1 in this run; after a change
     of the stock universe (t2.features.eod.UNIVERSE) the live setup's numbers no longer compare, so the first
     full run on the new universe promotes its best setup outright (even the same one, with fresh numbers)
The live setup is a small JSON file per book on the model repo (live/<book>.json, history under live/history/).
Promoting writes it; the neural-live workflow then trains the new neural part, and the daily signals read the
weight. Without the file, DEFAULTS applies (cash: the blend promoted by hand on 2026-11-28; futures: LightGBM).

    python -m t2.models.promote check --book cash --summary reports/compare/cash/summary.json [--publish]
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import date
from pathlib import Path

MARGIN = 0.002  # rank IC; reruns of the same setup differ by about 0.0005
NN_KEYS = ("d_model", "layers", "d_state", "expand", "heads", "lookback", "dropout", "steps", "news_dims",
           "batch_stocks", "days_per_step", "lr", "weight_decay", "warmup", "valid_days", "eval_every")  # fmt: skip

DEFAULT: dict = {
    "name": "Blend 50% neural",
    "weight": 0.5,
    "config": {
        "d_model": 64,
        "lookback": 60,
        "news_dims": 0,
        "dropout": 0.3,
        "weight_decay": 0.1,
        "eval_every": 100,
        "steps": 3000,
    },
    "seeds": [0, 1, 2],
    "ic": 0.0983,
    "max_drawdown": -0.500,
    "annual_return": 0.412,
    "years": [2019, 2020, 2021, 2022, 2023, 2024, 2025, 2026],
    "run": "46126115869",
    "universe": "with-etfs",
    "promoted": "2026-11-28",
    "how": "by hand",
}


DEFAULTS: dict[str, dict] = {
    "cash": DEFAULT,
    "futures": {"name": "LightGBM alone", "weight": 0.0, "config": {}, "seeds": [], "ic": 0.0,
                "max_drawdown": -1.0, "annual_return": 0.0, "years": DEFAULT["years"], "run": "-",
                "promoted": "2026-11-28", "how": "by hand", "universe": "with-etfs"},
}  # fmt: skip


def live_path(book: str = "cash") -> str:
    return f"live/{book}.json"


def backtest_path(book: str = "cash") -> str:
    """The live setup's walk-forward daily book returns: what the paper book is checked against."""
    return f"live/{book}-backtest.json"


def _repo() -> str:
    return os.environ.get("HF_MODEL_REPO", "harcorp/t2-models")


def current(book: str = "cash") -> dict:
    """The live setup of a book: the model repo's live/<book>.json, else its default."""
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import EntryNotFoundError

    try:
        from t2.data import hf_store

        p = hf_store.retry(hf_hub_download, _repo(), live_path(book), token=os.environ.get("HF_TOKEN"))
    except EntryNotFoundError:
        return dict(DEFAULTS[book])
    return json.loads(Path(p).read_text())


def candidates(res: dict) -> list[dict]:
    """Every setup a comparison scored, with what the rule needs."""
    cfg = {k: v for k, v in res["neural"]["config"].items() if k in NN_KEYS}

    def row(name: str, weight: float, r: dict) -> dict:
        b = r.get("traded") or r["book"]  # the book as it trades (with its market filter) when the run scored it
        return {
            "name": name,
            "weight": weight,
            "config": cfg if weight else {},
            "seeds": res.get("seeds", [0]) if weight else [],
            "ic": r["overall"]["ic_mean"],
            "max_drawdown": r.get("risk_drawdown", b["overall"]["max_drawdown"]),  # risk check: avg over book sizes
            "book_drawdown": b["overall"]["max_drawdown"],
            "annual_return": b["overall"]["annual_return"],
            "years": res["years"],
            "run": str(res.get("run", "local")),
            "universe": res.get("universe", "with-etfs"),
            "daily": b.get("daily"),  # the backtest's daily book returns (kept apart from the live entry)
        }

    out = [row("LightGBM alone", 0.0, res["lightgbm"]), row("Neural alone", 1.0, res["neural"])]
    out += [row(f"Blend {b['weight']:.0%} neural", b["weight"], b) for b in res["blends"].values()]
    return out


def same_setup(a: dict, b: dict) -> bool:
    if a["weight"] != b["weight"]:
        return False
    if not a["weight"]:
        return True
    keys = set(a["config"]) | set(b["config"])
    return all(a["config"].get(k) == b["config"].get(k) for k in keys) and a.get("seeds") == b.get("seeds")


def pick(res: dict, live: dict, margin: float = MARGIN) -> tuple[dict | None, list[str]]:
    """(the setup to promote or None, the reasoning line by line)."""
    cands = candidates(res)
    lgb_dd = cands[0]["max_drawdown"]
    new_universe = res.get("universe", "with-etfs") != live.get("universe", "with-etfs")
    why, ok = [], []
    for c in cands:
        if not set(live["years"]) <= set(c["years"]):
            why.append(f"{c['name']}: tested on {len(c['years'])} years, the live setup on {len(live['years'])}")
        elif c["max_drawdown"] < lgb_dd - 1e-9:
            why.append(f"{c['name']}: worst drop {c['max_drawdown']:.1%} is deeper than LightGBM's {lgb_dd:.1%}")
        else:
            ok.append(c)
            why.append(f"{c['name']}: eligible, IC {c['ic']:.4f}, worst drop {c['max_drawdown']:.1%}")
    if not ok:
        return None, [*why, "no eligible setup: the live setup stays"]
    best = max(ok, key=lambda c: c["ic"])
    live_here = next((c for c in cands if same_setup(c, live)), None)
    if live_here is not None and live_here not in ok and not same_setup(best, live):
        return best, [*why, f"the live setup ({live['name']}) fails the risk check in this run: promote {best['name']} "
                            f"(IC {best['ic']:.4f})"]  # fmt: skip
    if new_universe:
        return best, [*why, f"new stock universe ({best['universe']}): promote {best['name']} (IC {best['ic']:.4f}) "
                            "as the new baseline"]  # fmt: skip
    if same_setup(best, live):
        return None, [*why, f"best is {best['name']}, the setup already live"]
    if best["ic"] <= live["ic"] + margin:
        return None, [*why, f"best is {best['name']} (IC {best['ic']:.4f}), not more than {margin} above the live "
                            f"setup's {live['ic']:.4f}: the live setup stays"]  # fmt: skip
    return best, [*why, f"promote {best['name']}: IC {best['ic']:.4f} vs live {live['ic']:.4f}"]


def publish(entry: dict | None, book: str = "cash", daily: dict | None = None, run: str = "") -> None:
    """Write the new live entry (and its history copy) and/or the live setup's backtest series."""
    from huggingface_hub import HfApi

    with tempfile.TemporaryDirectory() as tmp:
        files = {}
        if entry is not None:
            for sub in (live_path(book), f"live/history/{book}/{entry['promoted']}-{entry['run']}.json"):
                files[sub] = entry
        if daily:
            files[backtest_path(book)] = {"run": run, "daily": daily}
        for sub, body in files.items():
            f = Path(tmp) / sub
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(body, indent=2))
        from t2.data import hf_store

        hf_store.retry(
            HfApi(token=os.environ.get("HF_TOKEN")).upload_folder,
            repo_id=_repo(),
            folder_path=tmp,
            commit_message=f"{book}: promote {entry['name']} (run {entry['run']})"
            if entry
            else f"{book}: backtest series",
        )


def cmd_check(a: argparse.Namespace) -> None:
    res = json.loads(Path(a.summary).read_text())
    live = current(a.book)
    best, why = pick(res, live)
    lines = [
        f"### Promotion check, {a.book} book (live: {live['name']}, IC {live['ic']:.4f}, since {live['promoted']})",
        "",
    ]
    lines += [f"- {w}" for w in why]
    md = "\n".join(lines) + "\n"
    print(md)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as fh:
            fh.write(md)
    if best is None:
        # the live setup stays: refresh its backtest series when this run scored the same setup
        same = next((c for c in candidates(res) if same_setup(c, live)), None)
        if a.publish and same and same.get("daily"):
            publish(None, a.book, same["daily"], same["run"])
            print(f"published {backtest_path(a.book)}")
        return
    daily = best.pop("daily", None)
    entry = best | {"promoted": str(date.today()), "how": "automatic", "replaced": live["name"]}
    if a.publish:
        publish(entry, a.book, daily, entry["run"])
        print(f"published {live_path(a.book)}")
    if out := os.environ.get("GITHUB_OUTPUT"):
        with open(out, "a") as fh:
            fh.write(f"promoted=true\nneural_{a.book}={'true' if entry['weight'] else 'false'}\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--summary", required=True)
    c.add_argument("--book", choices=sorted(DEFAULTS), default="cash")
    c.add_argument("--publish", action="store_true")
    a = ap.parse_args(argv)
    cmd_check(a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
