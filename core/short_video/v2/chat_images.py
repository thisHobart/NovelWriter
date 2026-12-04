"""Ordered chat image groups and a project-local store for their frozen bytes."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from core.common.cancellation import CancelToken

from .contracts import JsonObject
from .media_repository import MediaRepository, image_suffix
from .models import WorkspaceError, require, text
from .video_prompt import MAX_PROMPT_IMAGE_BYTES, image_part

MAX_CHAT_IMAGE_BYTES = MAX_PROMPT_IMAGE_BYTES
MAX_CHAT_IMAGES = 24
_DIGEST = re.compile(r"[0-9a-f]{64}")
_MEDIA_ID = re.compile(r"[0-9a-f]{32}")


def validate_image_groups(value: object) -> list[JsonObject]:
    """Validate manifests independently of file availability, including old chat records."""
    require(isinstance(value, list), "INVALID_INPUT", "聊天图片分组无效")
    groups = []
    for group in value:
        require(
            isinstance(group, dict)
            and group.get("source") in ("upload", "shot", "history")
            and isinstance(group.get("images"), list)
            and bool(group["images"]),
            "INVALID_INPUT",
            "聊天图片分组无效",
        )
        images = []
        for image in group["images"]:
            require(
                isinstance(image, dict)
                and isinstance(image.get("id"), str)
                and _DIGEST.fullmatch(image["id"])
                and image.get("suffix") in (".png", ".jpg", ".webp")
                and type(image.get("size")) is int
                and image["size"] > 0,
                "INVALID_INPUT",
                "聊天图片记录无效",
            )
            record = {key: image[key] for key in ("id", "suffix", "size")}
            record["name"] = text(image.get("name"), "图片文件名")
            record["label"] = text(image.get("label"), "图片标签")
            if "media_id" in image:
                media_id = image["media_id"]
                require(
                    isinstance(media_id, str) and _MEDIA_ID.fullmatch(media_id),
                    "INVALID_INPUT",
                    "镜头图片编号无效",
                )
                record["media_id"] = media_id
            images.append(record)
        groups.append({
            "label": text(group.get("label"), "图片组名称"),
            "source": group["source"],
            "images": images,
        })
    return groups


def _check_capacity(groups: list[JsonObject]) -> None:
    images = [image for group in groups for image in group["images"]]
    require(
        len(images) <= MAX_CHAT_IMAGES,
        "IMAGE_INPUT_TOO_LARGE",
        f"每轮最多发送 {MAX_CHAT_IMAGES} 张图片，请移除部分图片后重试",
    )
    require(
        sum(image["size"] for image in images) <= MAX_CHAT_IMAGE_BYTES,
        "IMAGE_INPUT_TOO_LARGE",
        f"本轮图片总大小超过 {MAX_CHAT_IMAGE_BYTES // (1024 * 1024)} MiB，请缩小或移除图片后重试",
    )


class ChatImages:
    """Keep reusable copies outside the searchable project image library."""

    def __init__(self, output_dir: str | Path) -> None:
        self.media = MediaRepository(output_dir)

    @staticmethod
    def _relative_path(image: JsonObject) -> str:
        return f"chat_images/{image['id']}{image['suffix']}"

    def path(self, image: JsonObject) -> Path:
        """Resolve a frozen image, or the media source of a shot preview not yet sent."""
        path = self.media.resolve(self._relative_path(image))
        if not path.is_file() and (media_id := image.get("media_id")):
            return self.media.resolve(self.media.image(media_id)["relative_path"])
        return path

    def import_file(self, path: str | Path, *, label: str | None = None) -> JsonObject:
        path = Path(path)
        try:
            with path.open("rb") as file:
                data = file.read(MAX_CHAT_IMAGE_BYTES + 1)
        except OSError as exc:
            raise WorkspaceError("IMAGE_INPUT_UNAVAILABLE", f"无法读取图片 {path.name}") from exc
        return self.import_bytes(data, name=path.name, label=label)

    def import_bytes(self, data: bytes, *, name: str, label: str | None = None) -> JsonObject:
        require(
            len(data) <= MAX_CHAT_IMAGE_BYTES,
            "IMAGE_INPUT_TOO_LARGE",
            f"图片 {name} 超过 {MAX_CHAT_IMAGE_BYTES // (1024 * 1024)} MiB，请缩小后重试",
        )
        image = {
            "id": hashlib.sha256(data).hexdigest(),
            "name": text(name, "图片文件名"),
            "label": text(label if label is not None else name, "图片标签"),
            "suffix": image_suffix(data),
            "size": len(data),
        }
        self.media.write_file(self._relative_path(image), data)
        return image

    def groups(
        self, manual: list[JsonObject] | None, shot: JsonObject | None = None,
    ) -> list[JsonObject]:
        """Derive the same ordered, lightweight manifest for preview and prepare."""
        require(manual is None or isinstance(manual, list), "INVALID_INPUT", "聊天图片分组无效")
        groups = list(manual) if manual is not None else []
        if shot:
            images = []
            for slot in shot["image_slots"]:
                media_id = shot["images"].get(slot["node"])
                if not media_id:
                    continue
                label = slot["reference"] or slot["label"]
                try:
                    record = self.media.image(media_id)
                    path = self.media.resolve(record["relative_path"])
                    size = path.stat().st_size
                    image = {
                        "id": record["sha256"],
                        "media_id": media_id,
                        "name": record["name"],
                        "label": label,
                        "suffix": path.suffix.lower(),
                        "size": size,
                    }
                except (OSError, ValueError, KeyError) as exc:
                    raise WorkspaceError("IMAGE_INPUT_UNAVAILABLE", f"本镜 {label} 的图片无法读取") from exc
                require(path.is_file() and size > 0, "IMAGE_INPUT_UNAVAILABLE", f"本镜 {label} 的图片无法读取")
                images.append(image)
            if images:
                groups.insert(0, {
                    "label": f"第 {shot['shot_number']} 镜用图",
                    "source": "shot",
                    "images": images,
                })
        groups = validate_image_groups(groups)
        _check_capacity(groups)
        for group in groups:
            for image in group["images"]:
                try:
                    path = self.path(image)
                    valid = path.is_file() and path.stat().st_size == image["size"]
                except (OSError, ValueError, KeyError) as exc:
                    raise WorkspaceError("IMAGE_INPUT_UNAVAILABLE", f"图片 {image['name']} 无法读取") from exc
                require(valid, "IMAGE_INPUT_UNAVAILABLE", f"图片 {image['name']} 无法读取或已经变化")
        return groups

    def request(
        self, messages: list[JsonObject], groups: list[JsonObject], token: CancelToken,
    ) -> list[JsonObject]:
        """Materialize current images just before transport and archive immutable copies."""
        if not groups:
            return messages
        groups = validate_image_groups(groups)
        _check_capacity(groups)
        parts: list[JsonObject] = [{"type": "text", "text": messages[-1]["content"]}]
        for group in groups:
            parts.append({"type": "text", "text": f"【图片组：{group['label']}】"})
            for image in group["images"]:
                token.raise_if_cancelled()
                try:
                    path = self.path(image)
                    with path.open("rb") as file:
                        data = file.read(image["size"] + 1)
                except (OSError, ValueError, KeyError) as exc:
                    raise WorkspaceError("IMAGE_INPUT_UNAVAILABLE", f"图片 {image['name']} 无法读取") from exc
                require(
                    len(data) == image["size"] and hashlib.sha256(data).hexdigest() == image["id"],
                    "STALE_INPUT",
                    f"图片 {image['name']} 已经变化，请重新添加后发送",
                )
                part = image_part(data)
                relative_path = self._relative_path(image)
                if path != self.media.resolve(relative_path):
                    self.media.write_file(relative_path, data)
                parts.extend((
                    {"type": "text", "text": f"下一张是{image['label']}（文件名：{image['name']}），以实际画面为准。"},
                    part,
                ))
        return [*messages[:-1], {"role": "user", "content": parts}]
