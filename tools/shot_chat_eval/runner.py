"""Replay the short-video shot discussion dataset against a configured live model."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

from dotenv import load_dotenv
from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtWidgets import QApplication

from core.common import api_providers
from core.gui.pages.short_video.workbench import Workbench
from core.short_video.v2.models import capture_model_snapshot

from .capture import Capture, capture_messages, sanitize
from .fixtures import (
    apply_fixture_step,
    new_workbench,
    seed_project,
    seed_workbench,
    take_snapshot,
    validate_seed,
)

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "artifacts" / "short_video_chat_eval"


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description=__doc__)
    command.add_argument("--dataset", type=Path, default=DATASET)
    command.add_argument("--output", type=Path, required=True, help="Append cases to this JSONL.")
    command.add_argument("--provider", choices=api_providers.PROVIDER_LABELS)
    command.add_argument(
        "--split", choices=("development", "holdout", "all"), default="development"
    )
    command.add_argument(
        "--case-id", action="append", help="Select an explicit case ID. Repeatable."
    )
    command.add_argument("--shard-index", type=int, default=0, help="Zero-based worker index.")
    command.add_argument("--shard-count", type=int, default=1)
    command.add_argument("--limit", type=int, help="Maximum number of newly run cases.")
    command.add_argument("--timeout", type=float, default=75, help="Seconds per provider attempt.")
    command.add_argument(
        "--case-timeout", type=float, default=450, help="Seconds before cancelling a case."
    )
    command.add_argument("--direct", action="store_true", help="Use a client with trust_env=False.")
    command.add_argument(
        "--dry-run", action="store_true", help="Verify fixture/UI/preview without model requests."
    )
    command.add_argument(
        "--abort-after-errors",
        type=int,
        default=3,
        help="Stop after this many consecutive harness/transport failures.",
    )
    return command


class SessionLog:
    def __init__(self, path: Path, metadata: dict) -> None:
        self.path, self.metadata = path, metadata
        self.completed: set[str] = set()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            with path.open(encoding="utf-8") as saved:
                for number, line in enumerate(saved, 1):
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ValueError(
                            f"无法续跑，证据文件第 {number} 行不是完整的 JSON"
                        ) from exc
                    if row["agent_config"] != metadata:
                        raise ValueError("无法续跑，证据文件的代码、数据集或运行配置不同")
                    if row["case_id"] in self.completed:
                        raise ValueError(f"证据文件已有重复案例 {row['case_id']}")
                    self.completed.add(row["case_id"])

    def append(self, row: dict) -> None:
        with self.path.open("a", encoding="utf-8", newline="\n") as output:
            output.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
            output.flush()
            os.fsync(output.fileno())
        self.completed.add(row["case_id"])


def dataset_cases(path: Path, args: argparse.Namespace) -> tuple[list[dict], dict, dict]:
    manifest = json.loads((path / "fixtures.json").read_text(encoding="utf-8"))
    fixtures = {fixture["fixture_id"]: fixture for fixture in manifest["fixtures"]}
    cases = [
        json.loads(line)
        for line in (path / "cases.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.case_id:
        missing = set(args.case_id) - {case["id"] for case in cases}
        if missing:
            raise ValueError(f"未知案例 ID {sorted(missing)}")
        cases = [case for case in cases if case["id"] in args.case_id]
    elif args.split != "all":
        cases = [case for case in cases if case["split"] == args.split]
    return cases[args.shard_index :: args.shard_count], fixtures, manifest["image_assets"]


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def agent_metadata(args: argparse.Namespace, config: api_providers.APIConfig) -> dict:
    files = [args.dataset / file for file in ("fixtures.json", "cases.jsonl", "rubric.md")]
    return {
        "capture_mode": "preview" if args.dry_run else "live",
        "provider": config.provider,
        "model": config.model,
        "endpoint_sha256": sha256(config.base_url.encode()).hexdigest(),
        "transport_trust_env": not args.direct,
        "request_timeout_seconds": args.timeout,
        "case_timeout_seconds": args.case_timeout,
        "revision": git("rev-parse", "HEAD").decode().strip(),
        "runtime_diff_sha256": sha256(git("diff", "HEAD", "--", "core/")).hexdigest(),
        "dataset_sha256": {path.name: sha256(path.read_bytes()).hexdigest() for path in files},
        "harness_sha256": {
            path.name: sha256(path.read_bytes()).hexdigest()
            for name in ("runner.py", "capture.py", "fixtures.py")
            for path in (Path(__file__).with_name(name),)
        },
        "qt_platform": QApplication.platformName(),
    }


def wait_case(workbench: Workbench, timeout: float, request_timeout: float) -> bool:
    deadline = monotonic() + timeout
    cancelled_by_harness = False
    while workbench.tasks.busy("text"):
        QApplication.processEvents()
        if monotonic() > deadline:
            if cancelled_by_harness:
                raise TimeoutError("取消后工作台文字任务未终止")
            workbench.cancel_all()
            cancelled_by_harness = True
            deadline = monotonic() + request_timeout + 10
        sleep(0.02)
    QApplication.processEvents()
    return cancelled_by_harness


def terminal_reply(
    workbench: Workbench, conversation_id: str, target_text: str
) -> tuple[dict | None, str]:
    messages = workbench.chat.service().store.get(conversation_id)["messages"]
    user = next(
        (
            message
            for message in reversed(messages)
            if message["role"] == "user" and message["content"] == target_text
        ),
        None,
    )
    if user is None:
        return None, "harness_error"
    assistant = next(
        (m for m in messages if m["role"] == "assistant" and m["turn_id"] == user["turn_id"]),
        None,
    )
    if assistant is None:
        status = user["status"] if user["status"] in {"failed", "cancelled"} else "harness_error"
        return {
            "status": status,
            "content": None,
            "run_id": user["turn_id"],
            "message_id": None,
        }, status
    return {
        "status": assistant["status"],
        "content": assistant["content"],
        "run_id": assistant["turn_id"],
        "message_id": assistant["id"],
    }, assistant["status"]


def capture_confirmation(
    workbench: Workbench, reply_id: str, after_reply: dict, steps: list[dict]
) -> list[dict]:
    result = []
    for step in steps:
        status = apply_fixture_step(workbench, reply_id, after_reply["frame_card"], step)
        result.append(
            {
                "step": step,
                "status": status,
                "state": take_snapshot(
                    workbench, reply_id, original_shot_id=after_reply["shot_id"]
                ),
            }
        )
    return result


def run_case(
    case: dict,
    fixture: dict,
    assets: dict,
    args: argparse.Namespace,
    config: api_providers.APIConfig,
    metadata: dict,
) -> dict:
    state = fixture["initial_state"]
    capture = Capture(args.timeout, config.api_key, direct=args.direct)
    row = {
        "schema_version": "1.0",
        "case_id": case["id"],
        "fixture_id": case["fixture_id"],
        "split": case["split"],
        "run_id": uuid4().hex,
        "started_at": datetime.now(UTC).isoformat(),
        "project_revision": metadata["revision"],
        "agent_config": metadata,
        "request_capture": None,
        "tool_capture": None,
        "reply_capture": None,
        "ui_capture": {"before": None, "after_reply": None, "confirmation": []},
        "terminal_status": "harness_error",
    }
    start = monotonic()
    with TemporaryDirectory(prefix=f"shot-eval-{case['id']}-") as private:
        parent = Path(private)
        project = parent / "project"
        workbench = None
        try:
            repository = seed_project(project, state, args.dataset, assets)
            workbench = new_workbench(parent / "settings.ini", project, config.provider)
            snapshot = capture_model_snapshot(config.provider)
            conversation_id = seed_workbench(workbench, state, case["history"], snapshot)
            row["project_state_revision"] = repository.load()["revision"]
            before = take_snapshot(workbench)
            row["ui_capture"]["before"] = before
            validate_seed(workbench, state, before)
            workbench.chat.input.setPlainText(case["user_message"])
            if args.dry_run:
                preview, attached = workbench.chat.request_preview()
                row["preview"] = {
                    "attached": attached,
                    "messages": capture_messages(preview.request),
                    "tools": preview.tools,
                }
                row["terminal_status"] = "preview_only"
            else:
                with capture.installed():
                    row["request_capture"], row["tool_capture"] = capture.requests, capture.tools
                    workbench.chat.send()
                    row["timed_out"] = wait_case(workbench, args.case_timeout, args.timeout)
                reply, status = terminal_reply(workbench, conversation_id, case["user_message"])
                row["reply_capture"], row["terminal_status"] = reply, status
                reply_id = reply.get("message_id") if reply else None
                after_reply = take_snapshot(workbench, reply_id)
                row["ui_capture"]["after_reply"] = after_reply
                if status == "complete" and reply_id:
                    row["ui_capture"]["confirmation"] = capture_confirmation(
                        workbench,
                        reply_id,
                        after_reply,
                        case.get("confirmation_script", {}).get("after_reply", []),
                    )
        except Exception as exc:
            row["terminal_status"] = "harness_error"
            row["harness_error"] = capture.error(exc)
        finally:
            if workbench is not None:
                if workbench.tasks.busy("text"):
                    workbench.cancel_all()
                    wait_case(workbench, args.timeout + 10, args.timeout)
                workbench.close()
                workbench.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                QApplication.processEvents()
    row["elapsed_seconds"] = round(monotonic() - start, 3)
    return sanitize(row, config.api_key)


def transport_failure(row: dict) -> bool:
    returns = row["request_capture"] or []
    return row["terminal_status"] == "harness_error" or bool(
        returns and all(request["error"] for request in returns)
    )


def main() -> int:
    command = parser()
    args = command.parse_args()
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        command.error("shard-index 必须介于 0 和 shard-count - 1 之间")
    if args.timeout <= 0 or args.case_timeout <= 0 or args.abort_after_errors < 1:
        command.error("运行超时和连续错误上限必须为正数")
    if args.limit is not None and args.limit < 1:
        command.error("limit 必须为正数")
    args.dataset = args.dataset.resolve()
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.pop("NOVELWRITER_LLM_TRACE", None)
    logging.getLogger("core.gui.task").setLevel(logging.CRITICAL)
    load_dotenv(api_providers.environment_file())
    app = QApplication([])
    settings = QSettings("NovelWriter", "VideoWorkbench")
    provider = args.provider or settings.value("text_model", api_providers.DEFAULT_API_MODEL)
    if provider not in api_providers.PROVIDER_LABELS:
        provider = api_providers.DEFAULT_API_MODEL
    try:
        config = api_providers.get_config(provider)
        metadata = agent_metadata(args, config)
        cases, fixtures, assets = dataset_cases(args.dataset, args)
        run_log = SessionLog(args.output, metadata)
    except (OSError, ValueError) as exc:
        command.error(str(exc))

    selected = [case for case in cases if case["id"] not in run_log.completed]
    errors = 0
    print(
        f"{metadata['capture_mode']} {provider}/{config.model}: "
        f"{len(selected[: args.limit])} of {len(cases)} selected cases",
        flush=True,
    )
    for case in selected[: args.limit]:
        row = run_case(case, fixtures[case["fixture_id"]], assets, args, config, metadata)
        run_log.append(row)
        print(
            f"{case['id']} {row['terminal_status']} {row['elapsed_seconds']:.1f}s "
            f"requests={len(row['request_capture'] or [])} tools={len(row['tool_capture'] or [])}",
            flush=True,
        )
        errors = errors + 1 if transport_failure(row) else 0
        if errors >= args.abort_after_errors:
            print(
                f"Stopped after {errors} consecutive harness/provider failures. Evidence saved.",
                flush=True,
            )
            return 2
    app.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
