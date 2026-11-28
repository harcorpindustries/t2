"""Thin helpers around the Hugging Face dataset repo."""

from __future__ import annotations

import os
import time
from pathlib import Path

from huggingface_hub import HfApi, hf_hub_download
from huggingface_hub.errors import EntryNotFoundError

DATASET_REPO = os.environ.get("HF_DATASET_REPO", "harcorp/t2-market-data")


def api() -> HfApi:
    return HfApi(token=os.environ.get("HF_TOKEN"))


def download(path_in_repo: str, dest_dir: Path) -> Path | None:
    """Download one file from the dataset, or None if it does not exist yet."""
    try:
        return Path(
            hf_hub_download(
                DATASET_REPO,
                path_in_repo,
                repo_type="dataset",
                local_dir=dest_dir,
                token=os.environ.get("HF_TOKEN"),
            )
        )
    except EntryNotFoundError:
        return None


def upload_folder(folder: Path, message: str, retries: int = 6) -> None:
    """Commit everything under `folder` (laid out like the repo) in one commit, with retries."""
    for i in range(retries):
        try:
            api().upload_folder(repo_id=DATASET_REPO, repo_type="dataset", folder_path=folder, commit_message=message)
            return
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(30 * (i + 1))


def retry(fn, *args, tries: int = 6, wait: float = 30.0, **kwargs):
    """Call fn, retrying with growing waits: the Hub answers 429 Too Many Requests when many jobs run at once.
    A missing file is an answer, not a failure, so it is raised at once."""
    tries, wait = 6, 30.0
    for i in range(tries):
        try:
            return fn(*args, **kwargs)
        except EntryNotFoundError:
            raise
        except Exception as exc:
            if i == tries - 1:
                raise
            print(f"hub call failed ({type(exc).__name__}), retry {i + 1} in {wait * (i + 1):.0f}s", flush=True)
            time.sleep(wait * (i + 1))
    raise AssertionError("unreachable")


def snapshot(dest: Path, patterns: list[str], retries: int = 6, wait: float = 30.0) -> Path:
    """Download the dataset files matching `patterns` into `dest`, retrying when the Hub rate-limits
    (many parallel training jobs start at once and can hit 429 Too Many Requests)."""
    from huggingface_hub import snapshot_download

    for i in range(retries):
        try:
            snapshot_download(DATASET_REPO, repo_type="dataset", local_dir=dest, allow_patterns=patterns,
                              token=os.environ.get("HF_TOKEN"), max_workers=8)  # fmt: skip
            return dest
        except Exception as exc:
            if i == retries - 1:
                raise
            print(f"download failed ({type(exc).__name__}), retry {i + 1} in {wait * (i + 1):.0f}s", flush=True)
            time.sleep(wait * (i + 1))
    return dest


FREE_PRIVATE_GB = 100.0
WARN_GB = 70.0


def dataset_size_gb() -> float:
    info = api().dataset_info(DATASET_REPO, files_metadata=True)
    return sum((s.size or 0) for s in (info.siblings or [])) / 1e9
