"""Replay character, location and prop prompt discussions through the native workbench."""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from openai import AsyncOpenAI
from PySide6.QtCore import QCoreApplication, QEvent, QSettings
from PySide6.QtWidgets import QApplication

from core.common import api_providers
from core.gui.pages.short_video.image_search_settings import ImageSearchSync
from core.short_video.v2 import service_settings
from core.short_video.v2.models import capture_model_snapshot
from tools.shot_chat_eval.capture import Capture, capture_messages, sanitize
from tools.shot_chat_eval.fixtures import new_workbench
from tools.shot_chat_eval.runner import SessionLog, git, parser, transport_failure, wait_case

from .fixtures import (
    observe_spec_writes,
    seed_project,
    seed_workbench,
    take_snapshot,
    terminal_reply,
    validate_seed,
)

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "artifacts" / "asset_prompt_chat_eval"
OFFLINE_CONFIG = api_providers.APIConfig(
    "hosted-llm", "https://asset-eval.invalid/v1", "asset-fixture-offline", "offline-fixture-key"
)
OFFLINE_TEXT = "离线传输验证回复，仅验证出站请求和界面快照。"


@contextmanager
def offline_provider(enabled: bool) -> Iterator[None]:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host != "asset-eval.invalid":
            raise ValueError("离线回放收到了意外的外部地址")
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl_fixture",
                "object": "chat.completion",
                "created": 1,
                "model": OFFLINE_CONFIG.model,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": OFFLINE_TEXT},
                    }
                ],
            },
        )

    def client(**kwargs: object) -> AsyncOpenAI:
        transport = httpx.MockTransport(respond)
        return AsyncOpenAI(
            **kwargs, http_client=httpx.AsyncClient(transport=transport, trust_env=False)
        )

    with ExitStack() as stack:
        if enabled:
            stack.enter_context(
                patch.object(api_providers, "get_config", return_value=OFFLINE_CONFIG)
            )
            stack.enter_context(
                patch.object(service_settings, "get_review_config", return_value=OFFLINE_CONFIG)
            )
            stack.enter_context(patch.object(api_providers, "AsyncOpenAI", new=client))
        yield


def dataset_cases(args: argparse.Namespace) -> tuple[list[dict], dict]:
    dataset = args.dataset
    manifest = json.loads((dataset / "fixtures.json").read_text(encoding="utf-8"))
    candidates = [
        json.loads(line)
        for line in (dataset / "cases.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if args.split != "all":
        candidates = [case for case in candidates if case["split"] == args.split]
    if args.case_id:
        missing = set(args.case_id) - {case["id"] for case in candidates}
        if missing:
            raise ValueError(f"案例不存在或不属于本次分组 {sorted(missing)}")
        candidates = [case for case in candidates if case["id"] in args.case_id]
    return candidates[args.shard_index :: args.shard_count], manifest


def agent_metadata(args: argparse.Namespace, config: api_providers.APIConfig) -> dict:
    head = git("rev-parse", "HEAD").decode().strip()
    product_revision = head
    if args.expected_product_revision:
        product_revision = git("rev-parse", args.expected_product_revision).decode().strip()
    diff = git("diff", product_revision, "--", "core/")
    if args.expected_product_revision and diff:
        raise ValueError("当前产品 core/ 与指定基线版本不一致")
    sources = [
        Path(__file__),
        Path(__file__).with_name("fixtures.py"),
        ROOT / "tools/shot_chat_eval/capture.py",
        ROOT / "tools/shot_chat_eval/runner.py",
        ROOT / "tools/shot_chat_eval/fixtures.py",
    ]
    return {
        "capture_mode": "offline" if args.offline_smoke else "preview" if args.dry_run else "live",
        "provider": config.provider,
        "model": config.model,
        "endpoint_sha256": sha256(config.base_url.encode()).hexdigest(),
        "transport_trust_env": not (args.direct or args.offline_smoke),
        "request_timeout_seconds": args.timeout,
        "case_timeout_seconds": args.case_timeout,
        "max_context_chars": 48_000,
        "revision": product_revision,
        "runtime_diff_sha256": sha256(diff).hexdigest(),
        "dataset_sha256": {
            filename: sha256((args.dataset / filename).read_bytes()).hexdigest()
            for filename in ("fixtures.json", "cases.jsonl", "rubric.md")
        },
        "harness_sha256": {
            path.relative_to(ROOT).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in sources
        },
        "qt_platform": QApplication.platformName(),
    }


def run_case(
    case: dict,
    state: dict,
    manifest: dict,
    args: argparse.Namespace,
    config: api_providers.APIConfig,
    metadata: dict,
) -> dict:
    capture = Capture(args.timeout, config.api_key, direct=args.direct)
    ui = {"before": None, "after_reply": None, "spec_writes": None, "confirmation": []}
    row = {
        "schema_version": "1.0",
        "case_id": case["id"],
        "fixture_id": case["fixture_id"],
        "split": case["split"],
        "asset_kind": case["asset_kind"],
        "run_id": uuid4().hex,
        "started_at": datetime.now(UTC).isoformat(),
        "project_revision": metadata["revision"],
        "agent_config": metadata,
        "request_capture": None,
        "tool_capture": None,
        "reply_capture": None,
        "native_transcript": None,
        "ui_capture": ui,
        "terminal_status": "harness_error",
    }
    started = monotonic()
    with TemporaryDirectory(prefix=f"asset-eval-{case['id']}-") as directory:
        temp = Path(directory)
        project = temp / "project"
        workbench = None
        try:
            seed = manifest["project_seeds"][state["project_seed_id"]]
            repo = seed_project(project, manifest["project_scaffold"], seed)
            with patch.object(ImageSearchSync, "start", autospec=True, return_value=None):
                workbench = new_workbench(temp / "settings.ini", project, config.provider)
            conv_id = seed_workbench(
                workbench, state, case, capture_model_snapshot(config.provider)
            )
            chat = workbench.chat
            row["project_state_revision"] = repo.load()["revision"]
            ui["before"] = take_snapshot(workbench)
            validate_seed(state, case, ui["before"])
            chat.input.setPlainText(case["user_message"])
            if args.dry_run:
                preview, attached = chat.request_preview()
                row["preview"] = {
                    "attached": attached,
                    "messages": capture_messages(preview.request),
                    "tools": preview.tools,
                }
                row["terminal_status"] = "preview_only"
            else:
                ui["spec_writes"] = []
                with capture.installed(), observe_spec_writes(repo, ui["spec_writes"]):
                    row["request_capture"], row["tool_capture"] = capture.requests, capture.tools
                    chat.send()
                    row["timed_out"] = wait_case(workbench, args.case_timeout, args.timeout)
                messages = chat.service().store.get(conv_id)["messages"]
                row["native_transcript"] = messages
                reply, status = terminal_reply(messages, 2 * len(case["history"]))
                row["reply_capture"], row["terminal_status"] = reply, status
                ui["after_reply"] = take_snapshot(
                    workbench, reply if reply and reply["message_id"] else None
                )
            row["project_state_revision_after"] = repo.load()["revision"]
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
    row["elapsed_seconds"] = round(monotonic() - started, 3)
    return sanitize(row, config.api_key)


def main() -> int:
    command = parser()
    command.description = __doc__
    command.set_defaults(dataset=DATASET)
    command.add_argument(
        "--offline-smoke", action="store_true", help="Use a local mock HTTP client."
    )
    command.add_argument(
        "--expected-product-revision", help="Require core/ to match this Git revision."
    )
    args = command.parse_args()
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        command.error("shard-index 必须介于 0 和 shard-count - 1 之间")
    if args.timeout <= 0 or args.case_timeout <= 0 or args.abort_after_errors < 1:
        command.error("运行超时和连续错误上限必须为正数")
    if args.limit is not None and args.limit < 1:
        command.error("limit 必须为正数")
    if args.offline_smoke and (args.direct or args.dry_run):
        command.error("offline-smoke 不能与 direct 或 dry-run 同时使用")
    args.dataset = args.dataset.resolve()
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.pop("NOVELWRITER_LLM_TRACE", None)
    logging.getLogger("core.gui.task").setLevel(logging.CRITICAL)
    if not args.offline_smoke:
        load_dotenv(api_providers.environment_file())
    app = QApplication([])
    with offline_provider(args.offline_smoke):
        settings = QSettings("NovelWriter", "VideoWorkbench")
        provider = args.provider or settings.value("text_model", api_providers.DEFAULT_API_MODEL)
        if args.offline_smoke or provider not in api_providers.PROVIDER_LABELS:
            provider = api_providers.DEFAULT_API_MODEL
        try:
            config = api_providers.get_config(provider)
            metadata = agent_metadata(args, config)
            cases, manifest = dataset_cases(args)
            log = SessionLog(args.output, metadata)
        except (OSError, ValueError) as exc:
            command.error(str(exc))
        fixtures = {item["fixture_id"]: item["initial_state"] for item in manifest["fixtures"]}
        selected = [case for case in cases if case["id"] not in log.completed][: args.limit]
        errors = 0
        print(
            f"{metadata['capture_mode']} {provider}/{config.model}: "
            f"{len(selected)} of {len(cases)} selected cases",
            flush=True,
        )
        for case in selected:
            row = run_case(case, fixtures[case["fixture_id"]], manifest, args, config, metadata)
            log.append(row)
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
