"""Local image imports, immutable video jobs and downloaded output files."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from core.common.locks import project_lock

from .contracts import JsonObject
from .models import WorkspaceError, encode, require, timestamp
from .storage import atomic_write_text

# Image records stay as imported; the picker's removed entries are listed separately.
HIDDEN_IMAGES = "hidden_images.json"
VIDEO_FILE_SUFFIXES = {".mp4", ".mov", ".webm", ".mkv"}


class MediaRepository:
    def __init__(self, output_dir: str | Path) -> None:
        self.root = Path(output_dir).resolve() / "short_video" / "media"

    def resolve(self, relative_path: str) -> Path:
        path = (self.root / relative_path).resolve()
        require(
            path.is_relative_to(self.root.resolve()), "INVALID_INPUT", "媒体文件路径超出项目目录"
        )
        return path

    def read(self, relative_path: str) -> JsonObject:
        return json.loads(self.resolve(relative_path).read_text(encoding="utf-8"))

    def write(self, relative_path: str, value: JsonObject) -> None:
        atomic_write_text(self.resolve(relative_path), encode(value))

    def write_file(self, relative_path: str, data: bytes) -> Path:
        require(bool(data), "INVALID_OUTPUT", "媒体输出文件为空")
        destination = self.resolve(relative_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        finally:
            if temporary and temporary.exists():
                temporary.unlink()
        return destination

    def import_image(
        self,
        path: str | Path,
        *,
        source: JsonObject | None = None,
        image_id: str | None = None,
        expected_hash: str | None = None,
    ) -> JsonObject:
        """Manual UI and future image workflows share this completed-file import contract."""
        path = Path(path)
        image_id = self._image_id(image_id)
        folder = self.resolve("images")
        folder.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        temporary = None
        try:
            with path.open("rb") as incoming:
                suffix = image_suffix(incoming.read(12))
                incoming.seek(0)
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as outgoing:
                    temporary = Path(outgoing.name)
                    for chunk in iter(lambda: incoming.read(1024 * 1024), b""):
                        digest.update(chunk)
                        outgoing.write(chunk)
                    outgoing.flush()
                    os.fsync(outgoing.fileno())
            sha = digest.hexdigest()
            require(
                expected_hash is None or expected_hash == sha,
                "STALE_INPUT",
                "图片正在修改，请稍后同步",
            )
            relative_path = f"images/{image_id}{suffix}"
            os.replace(temporary, self.resolve(relative_path))
            return self._image_record(image_id, relative_path, path.name, sha, source)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def save_image(
        self,
        data: bytes,
        *,
        name: str,
        source: JsonObject | None = None,
        image_id: str | None = None,
    ) -> JsonObject:
        suffix = image_suffix(data)
        image_id = self._image_id(image_id)
        relative_path = f"images/{image_id}{suffix}"
        self.write_file(relative_path, data)
        return self._image_record(
            image_id, relative_path, name, hashlib.sha256(data).hexdigest(), source
        )

    @staticmethod
    def _image_id(image_id: str | None) -> str:
        image_id = image_id or uuid4().hex
        require(
            len(image_id) == 32 and all(c in "0123456789abcdef" for c in image_id),
            "INVALID_INPUT",
            "图片编号无效",
        )
        return image_id

    def _image_record(
        self, image_id: str, relative_path: str, name: str, sha: str, source: JsonObject | None
    ) -> JsonObject:
        record = {
            "image_id": image_id,
            "name": name,
            "relative_path": relative_path,
            "sha256": sha,
            "created_at": timestamp(),
            "source": source if source is not None else {"kind": "manual"},
        }
        self.write(f"images/{image_id}.json", record)
        return record

    def images(self, *, include_hidden: bool = False) -> list[JsonObject]:
        hidden = set() if include_hidden else self.hidden_images()
        records = []
        for path in (self.root / "images").glob("*.json"):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["image_id"] not in hidden:
                records.append(record)
        return sorted(records, key=lambda record: record["created_at"])

    def hidden_images(self) -> set[str]:
        path = self.root / HIDDEN_IMAGES
        if not path.exists():
            return set()
        return set(json.loads(path.read_text(encoding="utf-8"))["image_ids"])

    def set_image_hidden(self, image_id: str, hidden: bool) -> None:
        """Hide only from the reference picker; asset views and video jobs keep the file."""
        self.image(image_id)
        with project_lock(str(self.root / "media.lock")):
            image_ids = self.hidden_images()
            if hidden:
                image_ids.add(image_id)
            else:
                image_ids.discard(image_id)
            self.write(HIDDEN_IMAGES, {"image_ids": sorted(image_ids)})

    def image(self, image_id: str) -> JsonObject:
        return self.read(f"images/{image_id}.json")

    def import_driving_video(self, path: str | Path) -> JsonObject:
        source = Path(path)
        suffix = source.suffix.lower()
        video_id = uuid4().hex
        relative_path = f"driving_videos/{video_id}{suffix}"
        destination = self.resolve(relative_path)
        digest = hashlib.sha256()
        with source.open("rb") as input_file:
            header = input_file.read(12)
            require(
                suffix in VIDEO_FILE_SUFFIXES
                and (header[4:8] == b"ftyp" or header.startswith(b"\x1aE\xdf\xa3")),
                "INVALID_INPUT",
                "请选择有效的 MP4、MOV、WebM 或 MKV 视频",
            )
            input_file.seek(0)
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    dir=destination.parent, delete=False
                ) as output_file:
                    temporary = Path(output_file.name)
                    while chunk := input_file.read(1024 * 1024):
                        digest.update(chunk)
                        output_file.write(chunk)
                    output_file.flush()
                    os.fsync(output_file.fileno())
                os.replace(temporary, destination)
            finally:
                if temporary and temporary.exists():
                    temporary.unlink()
        record = {
            "video_id": video_id,
            "name": source.name,
            "relative_path": relative_path,
            "sha256": digest.hexdigest(),
        }
        self.write(f"driving_videos/{video_id}.json", record)
        return record

    def driving_video(self, video_id: str) -> JsonObject:
        require(
            len(video_id) == 32 and all(c in "0123456789abcdef" for c in video_id),
            "INVALID_INPUT",
            "原视频编号无效",
        )
        return self.read(f"driving_videos/{video_id}.json")

    def jobs(self) -> list[JsonObject]:
        records = []
        for path in (self.root / "jobs").glob("*.json"):
            records.append(json.loads(path.read_text(encoding="utf-8")))
        return sorted(records, key=lambda record: record["created_at"])

    def job(self, job_id: str) -> JsonObject:
        return self.read(f"jobs/{job_id}.json")

    def save_job(self, job: JsonObject) -> None:
        with project_lock(str(self.root / "media.lock")):
            job["updated_at"] = timestamp()
            self.write(f"jobs/{job['job_id']}.json", job)

    def video_output_path(self, job_id: str, index: int, suffix: str) -> str:
        """Name outputs by the frozen generation start, independent of download retries."""
        job = self.job(job_id)
        created = datetime.fromisoformat(job["created_at"]).astimezone(timezone(timedelta(hours=8)))
        number = job["input_snapshot"].get("target", {}).get("shot_number")
        if job["input_snapshot"].get("tracking_preview") is True:
            label = "动作预览"
        else:
            label = f"镜头{number:02d}" if type(number) is int and number > 0 else "视频"
        return f"videos/{created:%Y-%m-%d_%H-%M-%S}_{label}_{job_id[:8]}_{index + 1:02d}{suffix}"


def image_suffix(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    raise WorkspaceError("INVALID_INPUT", "请选择 PNG、JPEG 或 WebP 图片")
