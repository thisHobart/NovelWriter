"""Single-submit image jobs. A recovery only queries or downloads the original job."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from PySide6.QtCore import QIODevice, QSaveFile
from PySide6.QtGui import QImage

from core.common.cancellation import CancelToken
from core.common.comfy import ComfyAPI

from . import workflow

DEFAULT_URL = "http://127.0.0.1:8188"


def address(url: str) -> str:
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.fragment or parts.query or parts.port == 0 or any(c.isspace() for c in url)):
        raise ValueError("请填写不含账号、密码或查询参数的 ComfyUI HTTP 地址")
    return url


@dataclass(frozen=True, eq=False)
class Picture:
    name: str
    data: bytes = field(repr=False)
    width: int
    height: int

    @classmethod
    def read(cls, name: str, data: bytes) -> Picture:
        image = QImage.fromData(data)
        if image.isNull():
            raise ValueError(f"无法读取图片：{name}")
        return cls(name, data, image.width(), image.height())

    def save(self, path: Path) -> None:
        file = QSaveFile(str(path))
        if not file.open(QIODevice.WriteOnly):
            raise OSError(file.errorString())
        if file.write(self.data) != len(self.data) or not file.commit():
            raise OSError(file.errorString())


@dataclass(frozen=True)
class Inputs:
    prompt: str
    ratio: str
    mp: int
    seed: int
    pictures: tuple[Picture, ...] = ()

    def graph(self, names: list[str] | None = None) -> dict:
        if names is None:
            names = [p.name for p in self.pictures]
        return workflow.build(self.prompt, self.ratio, self.mp, self.seed, names)


@dataclass
class Job:
    url: str
    inputs: Inputs
    request_id: str = field(default_factory=lambda: uuid4().hex)
    graph: dict | None = None
    remote_id: str | None = None
    output: dict | None = None
    phase: str = "准备"
    recoverable: bool = False
    error: str = ""
    result: Picture | None = None
    saved: Path | None = None

    def details(self) -> str:
        return json.dumps({
            "工作流": "MiniMax H3 Image · 16 GB / v1",
            "阶段": self.phase, "错误": self.error, "请求": self.request_id,
            "远端任务": self.remote_id, "提示词": self.inputs.prompt,
            "图片顺序": [p.name for p in self.inputs.pictures],
            "画幅": self.inputs.ratio, "百万像素": self.inputs.mp, "种子": self.inputs.seed,
            "结果尺寸": [self.result.width, self.result.height] if self.result else None,
            "提交内容": self.graph,
        }, ensure_ascii=False, indent=2)


class ImageService:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport

    def client(self, url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=address(url), timeout=httpx.Timeout(60, connect=5),
                                 transport=self.transport, trust_env=False)

    async def check(self, url: str) -> None:
        async with self.client(url) as http:
            status = await ComfyAPI(http).status()
            graph = workflow.build("检查", "16:9", 4, 0, ["check.png"])
            workflow.check_nodes(status["nodes"], graph)

    async def run(self, job: Job, token: CancelToken, report: Callable[[str], None],
                  *, resume: bool = False) -> Picture:
        def phase(text: str) -> None:
            job.phase = text
            token.raise_if_cancelled()
            report(text)

        if resume != job.recoverable or job.result or (not resume and job.graph is not None):
            raise ValueError("任务状态不允许重复提交或查询")
        job.error = ""
        async with self.client(job.url) as http:
            api = ComfyAPI(http)
            if not resume:
                graph = job.inputs.graph()
                phase("检查工作流")
                workflow.check_nodes((await api.status())["nodes"], graph)
                names = []
                for i, pic in enumerate(job.inputs.pictures, 1):
                    phase(f"上传图片 {i}/{len(job.inputs.pictures)}")
                    uploaded = await api.request(
                        "POST", "/upload/image",
                        files={"image": (f"{job.request_id}_{i}{Path(pic.name).suffix}", pic.data)},
                        data={"type": "input", "subfolder": "image_creation", "overwrite": "false"},
                    )
                    if uploaded.get("type") != "input" or not uploaded.get("name"):
                        raise ValueError(f"图片 {i} 上传失败")
                    names.append("/".join(filter(None, (uploaded.get("subfolder"), uploaded["name"]))))
                phase("提交图片任务")
                job.graph = job.inputs.graph(names)
                job.recoverable = True
                try:
                    response = await api.submit(job.graph, job.request_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (400, 401, 403, 404, 422):
                        job.recoverable = False
                        raise ValueError("工作流被拒绝：" + exc.response.text[:600]) from exc
                    raise
                job.remote_id = response.get("prompt_id")
            if not job.remote_id:
                phase("查找原任务")
                job.remote_id = (await api.find(job.request_id))["remote_job_id"]
                if not job.remote_id:
                    raise ValueError("提交状态待确认，请稍后查询原任务")
            while job.output is None:
                phase("查询原任务")
                state = await api.job(job.remote_id)
                if state["state"] == "finished":
                    history = state["history"]
                    status = history["status"]
                    if status["status_str"] == "error":
                        job.recoverable = False
                        reasons = [m[1].get("exception_message", "执行失败")
                                   for m in status.get("messages", []) if m[0] == "execution_error"]
                        raise ValueError("ComfyUI 执行失败：" + " ".join(reasons)[:500])
                    if not status.get("completed"):
                        raise ValueError("结果尚未就绪，请稍后查询")
                    job.recoverable = False
                    job.output = workflow.output(history)
                    job.recoverable = True
                    break
                if state["state"] == "unknown":
                    raise ValueError("任务状态待确认，请稍后查询原任务")
                phase("生成中" if state["state"] == "running" else "排队中")
                for _ in range(10):
                    token.raise_if_cancelled()
                    await asyncio.sleep(0.2)
            phase("取回图片")
            response = await http.get("/view", params={
                key: job.output.get(key, "") for key in ("filename", "subfolder", "type")
            })
            response.raise_for_status()
            data = response.content
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("SaveImage 返回的文件不是 PNG 图片")
            job.result = Picture.read(job.output["filename"], data)
            job.phase = "完成"
            job.recoverable = False
            return job.result
