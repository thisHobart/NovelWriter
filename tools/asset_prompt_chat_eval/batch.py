"""Run isolated asset-prompt discussion workers and merge evidence in dataset order."""

from __future__ import annotations

import argparse
from pathlib import Path

from tools.shot_chat_eval.batch import run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/asset_prompt_chat_eval"))
    parser.add_argument("--split", choices=("development", "holdout"), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--case-id", action="append", default=[])
    parser.add_argument("--provider", default="hosted-llm")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--direct", action="store_true")
    parser.add_argument("--expected-product-revision")
    args = parser.parse_args()
    if args.workers < 1 or args.timeout <= 0:
        parser.error("--workers and --timeout must be positive")
    worker_arguments = (
        ("--expected-product-revision", args.expected_product_revision)
        if args.expected_product_revision
        else ()
    )
    return run(
        args, worker_module="tools.asset_prompt_chat_eval.runner", worker_arguments=worker_arguments
    )


if __name__ == "__main__":
    raise SystemExit(main())
