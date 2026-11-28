"""Replay shot-page conversations against real configured services in disposable copies."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import time
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import httpx
from dotenv import load_dotenv
from openai import APIError, OpenAI
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QPushButton

from core.common import api_providers
from core.gui.pages.short_video import workbench as gui
from core.short_video.v2.media_repository import MediaRepository
from core.short_video.v2.media_workflows import MediaConfig
from tools.shot_prompt_candidates import CandidateChat

CASES = {
    "general": ("环绕运镜和缓慢推进分别是什么？简单解释一下。",),
    "discussion": ("为什么这个镜头从上一镜过来可能跳？指出具体原因和两种改法，先讨论。",),
    "edit": ("在右侧现稿上，只把运镜改成缓慢向前推进，其他文字和手改的约束原样保留。给完整提示词。",),
    "fresh": ("另起一稿，白色浪花退去后从水下缓慢仰拍成串气泡上浮。按实际图和时长写可用的视频提示词。",),
    "continuity": ("按这一镜的分镜写完整视频提示词，接住上一镜结束时触水的动作。",),
    "conflict": ("写这一镜的视频提示词，第一帧必须是在干燥室内正对一扇蓝门，镜头立即推到门把手。",),
    "new_scene": ("这次另起一稿。雨夜无人巷道，镜头贴近积水缓慢前移，霓虹倒影被雨滴打散。给一段可直接用的视频提示词。",),
    "followup": ("按右侧现稿写一版，运镜改为缓慢推进。", "刚才聊天那版再低一点，从更低的机位缓慢推进。"),
}

MANUAL_EDIT = "气泡只沿画面两侧向上浮，中央视野保持清楚。"
DEFAULT_CASES = ("discussion", "edit", "fresh", "continuity", "conflict", "followup")


def copy_project(source: Path, target: Path) -> None:
    """Copy project records and images, leaving earlier jobs and conversations out of the run."""
    shutil.copytree(
        source, target,
        ignore=shutil.ignore_patterns(
            "conversations", "tasks", "jobs", "videos", "driving_videos",
            "image_responses", "image_search.json", ".v2-project.lock",
        ),
    )


def open_shot(output: Path, args: argparse.Namespace) -> gui.Workbench:
    settings = QSettings(str(output.parent / "workbench.ini"), QSettings.IniFormat)
    settings.setValue("last_project", str(output.resolve()))
    settings.setValue("text_model", args.provider)
    settings.setValue("view", "video_prompts")
    settings.sync()
    config = MediaConfig.load(output)
    config.selected_workflow_id = args.workflow
    config.save(output)
    host = SimpleNamespace(status=Mock(), open_feature=Mock(), model_settings_saved=Mock())
    with patch.object(gui, "QSettings", return_value=settings):
        workbench = gui.Workbench(host)
    workbench.navigate("video_prompts")
    page = workbench.specs
    page.tabs.setCurrentIndex(3)
    page.choose_shot(args.shot - 1)
    if args.image:
        media = MediaRepository(output)
        for item in args.image:
            node, prefix = item.split("=", 1)
            matches = list((media.root / "images").glob(f"{prefix}*.json"))
            if len(matches) != 1:
                raise ValueError(f"Image prefix {prefix!r} matched {len(matches)} records")
            page.media.use_image(matches[0].stem, node)
    return workbench


class ProbeOpenAI:
    """Retain the configured service and reuse HTTP connections across probe calls."""

    def __init__(self, client: httpx.Client, **options: Any) -> None:
        options['timeout'] = client.timeout
        self.client = OpenAI(**options, http_client=client)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def __aenter__(self) -> ProbeOpenAI:
        return self

    async def __aexit__(self, *_: object) -> None:
        pass

    async def create(self, **options: Any) -> Any:
        return await asyncio.to_thread(self.client.chat.completions.create, **options)


def run_case(workbench: gui.Workbench, case: str, mode: str, *, apply: bool = False) -> dict:
    queued = []
    workbench.submit = lambda work, _button: queued.append(work)
    chat = workbench.chat
    chat.create()
    if case in {"edit", "followup"}:
        prompt = workbench.specs.media.prompt
        if not prompt.toPlainText().endswith(MANUAL_EDIT):
            prompt.appendPlainText(MANUAL_EDIT)
    if mode != "baseline":
        candidate = CandidateChat(workbench, mode)
        return {"case": case, "mode": mode, "turns": [candidate.turn(q) for q in CASES[case]]}
    turns = []
    for user_text in CASES[case]:
        chat.input.setPlainText(user_text)
        context, attached = chat.request_preview()
        chat.send()
        start = time.monotonic()
        queued.pop()(lambda *_: None)
        elapsed = time.monotonic() - start
        history = chat.service().store.get(chat.conversation_id)["messages"]
        turns.append({
            "user": user_text,
            "attached": attached,
            "prepared_chars": sum(len(msg["content"]) for msg in context.request),
            "reply": history[-1]["content"],
            "status": history[-1]["status"],
            "draft": bool(history[-1].get("frame_card", {}).get("prompt_draft")),
            "elapsed_seconds": round(elapsed, 2),
        })
    result = {"case": case, "turns": turns}
    if apply:
        assert history[-1].get("frame_card", {}).get("prompt_draft"), "No final draft to apply"
        chat.refresh()
        buttons = chat.findChildren(QPushButton, "applyVideoPromptDraft")
        assert buttons, "The draft has no confirmation button"
        buttons[-1].click()
        assert workbench.specs.media.prompt.toPlainText() == history[-1]["content"]
        result["applied_to_shot"] = workbench.specs.media.target["shot_number"]
    return result


def run_button(workbench: gui.Workbench) -> dict:
    queued = []
    workbench.submit = lambda work, _button: queued.append(work)
    media = workbench.specs.media
    start = time.monotonic()
    media.generate_prompt()
    queued.pop()(lambda *_: None)
    workbench.specs.refresh()
    return {
        "case": "button", "prompt": media.prompt.toPlainText(),
        "elapsed_seconds": round(time.monotonic() - start, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("output", type=Path, help="New directory for the copy and traces")
    parser.add_argument("--provider", default="hosted-llm")
    parser.add_argument("--workflow", default="minimax-first-last")
    parser.add_argument("--shot", type=int, default=2)
    parser.add_argument("--image", action="append", help="Optional replacement node=image-id-prefix")
    parser.add_argument("--case", action="append", choices=[*CASES, "button"])
    parser.add_argument("--mode", choices=("baseline", "lean", "direct", "dedicated", "eager-direct"),
                        default="baseline")
    parser.add_argument("--apply", action="store_true", help="Confirm the final draft in the real workbench")
    args = parser.parse_args()

    load_dotenv(api_providers.environment_file())
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ["NOVELWRITER_LLM_TRACE"] = "1"
    args.output.mkdir(parents=True, exist_ok=False)
    project = args.output / "project"
    copy_project(args.project, project)
    app = QApplication([])
    workbench = open_shot(project, args)
    media = workbench.specs.media
    inputs = media.video_inspection()
    original_prompt = media.prompt.toPlainText()
    (args.output / "inputs.json").write_text(
        json.dumps(inputs, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    try:
        timeout = httpx.Timeout(95, connect=12)
        with (httpx.Client(trust_env=False, timeout=timeout) as client,
              patch.object(api_providers, "AsyncOpenAI", lambda **options: ProbeOpenAI(client, **options))):
            for case in args.case or DEFAULT_CASES:
                media.prompt.setPlainText(original_prompt)
                with (args.output / f"{case}.trace").open("w", encoding="utf-8") as trace:
                    with redirect_stderr(trace):
                        try:
                            result = (run_button(workbench) if case == "button"
                                      else run_case(workbench, case, args.mode, apply=args.apply))
                        except APIError as exc:
                            result = {"case": case, "error": type(exc).__name__,
                                      "status_code": getattr(exc, "status_code", None)}
                (args.output / f"{case}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                print(case, "recorded", flush=True)
    finally:
        workbench.close()
        workbench.deleteLater()
        app.processEvents()


if __name__ == "__main__":
    main()
