"""Run isolated Qt evaluation workers and assemble their evidence in dataset order."""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path


def read_lines(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def run(
    args: argparse.Namespace,
    *,
    worker_module: str = "tools.shot_chat_eval.runner",
    worker_arguments: tuple[str, ...] = (),
) -> int:
    cases = {
        row["id"]: row for row in read_lines(args.dataset / "cases.jsonl")
        if row["split"] == args.split
    }
    selection = set(args.case_id)
    if unknown := selection.difference(cases):
        raise ValueError(f"Cases outside {args.split}: {sorted(unknown)}")
    order = [case_id for case_id in cases if not selection or case_id in selection]
    if not order:
        raise ValueError("No cases selected.")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    workers = min(args.workers, len(order))
    command = [
        sys.executable, "-X", "utf8", "-m", worker_module,
        "--dataset", str(args.dataset), "--split", args.split,
        "--provider", args.provider, "--timeout", str(args.timeout),
        "--shard-count", str(workers), *worker_arguments,
    ]
    if args.direct:
        command.append("--direct")
    for case_id in args.case_id:
        command.extend(("--case-id", case_id))
    files = [args.output_dir / f"worker-{index:02d}.jsonl" for index in range(workers)]
    with ExitStack() as stack:
        processes = []
        for index, path in enumerate(files):
            log = stack.enter_context(path.with_suffix(".log").open("ab"))
            child = subprocess.Popen([
                *command, "--shard-index", str(index), "--output", str(path)
            ], stdout=log, stderr=subprocess.STDOUT)
            processes.append(child)
        print(f"Running {len(order)} {args.split} cases in {workers} processes.", flush=True)
        try:
            codes = [child.wait() for child in processes]
        except KeyboardInterrupt:
            for child in processes:
                if child.poll() is None:
                    child.terminate()
            for child in processes:
                child.wait()
            raise

    records: dict[str, dict] = {}
    expected = set(order)
    for path in files:
        if not path.is_file():
            continue
        for record in read_lines(path):
            case_id = record["case_id"]
            if case_id not in expected or case_id in records:
                raise ValueError(f"Unexpected or duplicate case {case_id} in {path}")
            records[case_id] = record

    target = args.output_dir / "evidence.jsonl"
    temporary = target.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        for case_id in order:
            if case_id in records:
                stream.write(json.dumps(records[case_id], ensure_ascii=False) + "\n")
    temporary.replace(target)
    print(f"Recorded {len(records)}/{len(order)} cases in {target}. Worker exits {codes}.", flush=True)
    return int(len(records) != len(order) or any(codes))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/short_video_chat_eval"))
    parser.add_argument("--split", choices=("development", "holdout"), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--case-id", action="append", default=[])
    parser.add_argument("--provider", default="hosted-llm")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--direct", action="store_true")
    args = parser.parse_args()
    if args.workers < 1 or args.timeout <= 0:
        parser.error("--workers and --timeout must be positive")
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
