"""Project image discovery and a rebuildable local search index."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QSize, Qt
from PySide6.QtGui import QImage, QImageReader

from core.common.cancellation import CancelToken
from core.common.locks import project_lock

from .contracts import JsonObject, TextTransport
from .llm import ScriptLLM
from .media_repository import MediaRepository
from .models import (
    WorkspaceError,
    capture_model_snapshot,
    fingerprint,
    require,
    validate_model_snapshot,
)

SETTINGS = "image_search_settings.json"
THUMBNAIL_EDGE = 512
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
FRAME_ROLES = ("first_frame", "last_frame")
SEARCH_LIMIT = 5
INVENTORY_PAGE_SIZE = 20
SEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    root TEXT, path TEXT, stamp TEXT, image_id TEXT, PRIMARY KEY(root, path)
);
CREATE TABLE IF NOT EXISTS images (
    image_id TEXT PRIMARY KEY, stamp TEXT, name TEXT, sha TEXT, caption TEXT,
    source_root TEXT, source_path TEXT, available INTEGER
);
CREATE INDEX IF NOT EXISTS image_sha ON images(sha);
CREATE VIRTUAL TABLE IF NOT EXISTS image_text USING fts5(
    image_id UNINDEXED, name, metadata, visual, tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS recognition_failure (
    sha TEXT, model TEXT, PRIMARY KEY(sha, model)
);
"""


def search_settings(media: MediaRepository) -> JsonObject:
    try:
        value = media.read(SETTINGS)
    except FileNotFoundError:
        return {"directory": "", "visual": False}
    except ValueError as exc:
        raise WorkspaceError("INVALID_INPUT", "图片搜索设置无法读取") from exc
    require(
        isinstance(value, dict)
        and isinstance(value.get("directory"), str)
        and isinstance(value.get("visual"), bool),
        "INVALID_INPUT",
        "图片搜索设置格式无效",
    )
    return value


def is_project_storage(path: Path) -> bool:
    return path.name.casefold() == "short_video" and (
        (path / "project_v2.json").is_file() or (path / "media").is_dir()
    )


def is_inside_project_storage(path: Path) -> bool:
    return any(is_project_storage(parent) for parent in (path, *path.parents))


def save_search_settings(media: MediaRepository, directory: str, visual: bool) -> None:
    path = Path(directory).resolve() if directory else None
    require(path is None or path.is_dir(), "INVALID_INPUT", "请选择可访问的图片目录")
    require(
        path is None or not is_inside_project_storage(path),
        "INVALID_INPUT",
        "请选择独立的素材文件夹。项目内部图库由各项目管理。",
    )
    media.write(SETTINGS, {"directory": str(path) if path else "", "visual": visual})


def normalized(value: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFKC", value).casefold() if char.isalnum()
    )


def words(value: str) -> list[str]:
    value = unicodedata.normalize("NFKC", value).casefold()
    parts = re.findall(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+", value)
    tokens = []
    for part in parts:
        if "\u3400" <= part[0] <= "\u9fff":
            tokens.extend(part)
            tokens.extend(part[index : index + 2] for index in range(len(part) - 1))
        else:
            tokens.append(part)
    return list(dict.fromkeys(tokens))


def thumbnail_path(media: MediaRepository, sha: str) -> Path:
    require(bool(re.fullmatch(r"[0-9a-f]{64}", sha)), "INVALID_INPUT", "图片摘要无效")
    return media.resolve(f"image_thumbnails/{sha}.jpg")


def read_thumbnail(path: Path) -> QImage:
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    size = reader.size()
    if max(size.width(), size.height()) > THUMBNAIL_EDGE:
        reader.setScaledSize(size.scaled(QSize(THUMBNAIL_EDGE, THUMBNAIL_EDGE), Qt.KeepAspectRatio))
    return reader.read()


def cached_thumbnail(media: MediaRepository, record: JsonObject) -> Path | None:
    path = thumbnail_path(media, record["sha256"])
    if path.is_file():
        return path
    image = read_thumbnail(media.resolve(record["relative_path"]))
    return store_thumbnail(media, record["sha256"], image)


def store_thumbnail(media: MediaRepository, sha: str, image: QImage) -> Path | None:
    if image.isNull():
        return None
    # Qt encodes into memory so the repository can publish the thumbnail atomically.
    buffer = QBuffer()
    buffer.open(QIODevice.WriteOnly)
    if not image.save(buffer, "JPEG", 80):
        return None
    return media.write_file(f"image_thumbnails/{sha}.jpg", bytes(buffer.data()))


def file_stamp(path: Path) -> str:
    stat = path.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}"


class ProjectImageSearch:
    def __init__(self, output_dir: str | Path) -> None:
        self.output_dir = Path(output_dir).resolve()
        self.media = MediaRepository(self.output_dir)
        self.database = self.media.resolve("image_search.sqlite3")

    def connect(self) -> sqlite3.Connection:
        self.media.root.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.database, timeout=5)
        try:
            db.row_factory = sqlite3.Row
            db.executescript(SEARCH_SCHEMA)
        except Exception:
            db.close()
            raise
        return db

    def _scan_directory(self, root: Path, db: sqlite3.Connection, token: CancelToken) -> str:
        root_key = str(root)
        previous = {
            row["path"]: row
            for row in db.execute("SELECT * FROM sources WHERE root = ?", (root_key,))
        }
        seen = set()

        def fail(error: OSError) -> None:
            raise error

        try:
            for folder, children, files in os.walk(root, onerror=fail):
                directory = Path(folder)
                children[:] = [
                    name
                    for name in children
                    if not (directory / name).is_symlink()
                    and not is_project_storage((directory / name).resolve())
                ]
                for name in files:
                    token.raise_if_cancelled()
                    path = directory / name
                    if path.suffix.lower() not in IMAGE_SUFFIXES or path.is_symlink():
                        continue
                    relative = path.relative_to(root).as_posix()
                    seen.add(relative)
                    try:
                        stamp = file_stamp(path)
                        old = previous.get(relative)
                        if old and old["stamp"] == stamp:
                            continue
                        thumbnail = read_thumbnail(path)
                        if thumbnail.isNull():
                            continue
                        with path.open("rb") as handle:
                            sha = hashlib.file_digest(handle, "sha256").hexdigest()
                        if file_stamp(path) != stamp:
                            continue
                        image_id = fingerprint([root_key, relative, sha])[:32]
                        if not self.media.resolve(f"images/{image_id}.json").is_file():
                            self.media.import_image(
                                path,
                                image_id=image_id,
                                expected_hash=sha,
                                source={
                                    "kind": "image_search_folder",
                                    "root": root_key,
                                    "path": relative,
                                },
                            )
                        if not thumbnail_path(self.media, sha).is_file():
                            store_thumbnail(self.media, sha, thumbnail)
                        db.execute(
                            "INSERT OR REPLACE INTO sources VALUES (?, ?, ?, ?)",
                            (root_key, relative, stamp, image_id),
                        )
                    except (OSError, WorkspaceError):
                        # Files still being copied are tried on the next scan.
                        continue
            db.executemany(
                "DELETE FROM sources WHERE root = ? AND path = ?",
                ((root_key, relative) for relative in previous.keys() - seen),
            )
        except OSError:
            return "项目图片目录暂时无法读取，已保留上次同步的结果"
        return ""

    def _description(self, sha: str) -> JsonObject:
        try:
            return self.media.read(f"image_descriptions/{sha}.json")
        except FileNotFoundError:
            return {}

    def _index_records(self, db: sqlite3.Connection, directory: str, token: CancelToken) -> None:
        previous = {row["image_id"]: row for row in db.execute("SELECT * FROM images")}
        active = {
            row[0]
            for row in db.execute("SELECT image_id FROM sources WHERE root = ?", (directory,))
        }
        hidden = self.media.hidden_images()
        seen = set()
        for path in self.media.resolve("images").glob("*.json"):
            token.raise_if_cancelled()
            image_id = path.stem
            seen.add(image_id)
            old = previous.get(image_id)
            stamp = file_stamp(path)
            if old and old["stamp"] == stamp:
                available = image_id not in hidden and (
                    not old["source_root"] or image_id in active
                )
                if available != bool(old["available"]):
                    db.execute(
                        "UPDATE images SET available = ? WHERE image_id = ?", (available, image_id)
                    )
                continue
            record = self.media.image(image_id)
            source = record.get("source") or {}
            root = source.get("root", "") if source.get("kind") == "image_search_folder" else ""
            source_path = source.get("path", "") if root else ""
            sha = record["sha256"]
            description = self._description(sha)
            caption = description.get("caption", "")
            available = image_id not in hidden and (not root or image_id in active)
            db.execute(
                "INSERT OR REPLACE INTO images VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (image_id, stamp, record["name"], sha, caption, root, source_path, available),
            )
            if old:
                db.execute("DELETE FROM image_text WHERE image_id = ?", (image_id,))
            labels = " ".join(value for value in source.values() if isinstance(value, str))
            labels += " " + " ".join(tag for tag in record.get("tags", []) if isinstance(tag, str))
            db.execute(
                "INSERT INTO image_text VALUES (?, ?, ?, ?)",
                (
                    image_id,
                    " ".join(words(record["name"])),
                    " ".join(words(labels)),
                    " ".join(words(caption + " " + " ".join(description.get("tags", [])))),
                ),
            )
        for image_id in previous.keys() - seen:
            db.execute("DELETE FROM images WHERE image_id = ?", (image_id,))
            db.execute("DELETE FROM image_text WHERE image_id = ?", (image_id,))

    def sync(
        self,
        model: str,
        *,
        token: CancelToken,
        retry_recognition: bool = False,
        transport: TextTransport | None = None,
        recognition_limit: int = 3,
    ) -> JsonObject:
        settings = search_settings(self.media)
        directory = settings["directory"]
        warning = ""
        if directory and is_inside_project_storage(Path(directory).resolve()):
            warning = "已跳过项目内部图库，请重新选择待同步的素材目录"
            directory = ""
        self.media.root.mkdir(parents=True, exist_ok=True)
        with project_lock(str(self.media.root / ".image-search.lock"), timeout=0):
            with closing(self.connect()) as db:
                with db:
                    if directory:
                        warning = self._scan_directory(Path(directory), db, token)
                    self._index_records(db, directory, token)
                if settings["visual"]:
                    recognition_warning = self._recognize(
                        db, model, token, retry_recognition, transport, recognition_limit
                    )
                    warning = "\n".join(filter(None, (warning, recognition_warning)))
                return {
                    "count": db.execute("SELECT COUNT(*) FROM images WHERE available").fetchone()[
                        0
                    ],
                    "pending": db.execute(
                        "SELECT COUNT(DISTINCT sha) FROM images WHERE available AND caption = ''"
                    ).fetchone()[0]
                    if settings["visual"]
                    else 0,
                    "warning": warning,
                }

    def _recognize(
        self,
        db: sqlite3.Connection,
        model: str,
        token: CancelToken,
        retry: bool,
        transport: TextTransport | None,
        limit: int,
    ) -> str:
        try:
            snapshot = capture_model_snapshot(model)
        except (WorkspaceError, ValueError):
            return "请配置聊天模型后识别图片画面"
        model_key = fingerprint(snapshot)
        if retry:
            with db:
                db.execute("DELETE FROM recognition_failure WHERE model = ?", (model_key,))
        rows = db.execute(
            """SELECT sha, MIN(image_id) AS image_id FROM images
               WHERE available AND caption = '' AND NOT EXISTS (
                 SELECT 1 FROM recognition_failure WHERE recognition_failure.sha = images.sha AND model = ?
               ) GROUP BY sha ORDER BY image_id LIMIT ?""",
            (model_key, limit),
        ).fetchall()
        for row in rows:
            token.raise_if_cancelled()
            sha = row["sha"]
            try:
                description = self._description(sha)
                if not description:
                    thumb = cached_thumbnail(self.media, self.media.image(row["image_id"]))
                    require(thumb is not None, "INVALID_INPUT", "图片无法解码")
                    data = base64.b64encode(thumb.read_bytes()).decode("ascii")
                    send = ScriptLLM(
                        model,
                        token=token,
                        transport=transport,
                        network_retries=0,
                        request_timeout=30,
                        before_request=lambda: validate_model_snapshot(snapshot),
                    )
                    response = send(
                        [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": "用中文描述画面主体、动作、场景、景别和光线。"
                                        '只返回 JSON：{"caption":"一句具体描述","tags":["关键词"]}。',
                                    },
                                    {
                                        "type": "image_url",
                                        "image_url": {"url": f"data:image/jpeg;base64,{data}"},
                                    },
                                ],
                            }
                        ]
                    )
                    value = json.loads(re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", response))
                    caption = value.get("caption") if isinstance(value, dict) else None
                    require(
                        isinstance(caption, str) and bool(caption.strip()),
                        "INVALID_OUTPUT",
                        "画面描述为空",
                    )
                    tags = value.get("tags", [])
                    description = {
                        "caption": caption.strip()[:500],
                        "tags": [tag[:50] for tag in tags[:20] if isinstance(tag, str)]
                        if isinstance(tags, list)
                        else [],
                    }
                    token.raise_if_cancelled()
                    self.media.write(f"image_descriptions/{sha}.json", description)
                with db:
                    db.execute(
                        "UPDATE images SET caption = ? WHERE sha = ?", (description["caption"], sha)
                    )
                    db.execute(
                        "UPDATE image_text SET visual = ? WHERE image_id IN (SELECT image_id FROM images WHERE sha = ?)",
                        (
                            " ".join(
                                words(description["caption"] + " " + " ".join(description["tags"]))
                            ),
                            sha,
                        ),
                    )
            except Exception:
                token.raise_if_cancelled()
                with db:
                    db.execute(
                        "INSERT OR IGNORE INTO recognition_failure VALUES (?, ?)", (sha, model_key)
                    )
        failed = db.execute(
            """SELECT COUNT(DISTINCT images.sha) FROM images JOIN recognition_failure USING(sha)
               WHERE available AND caption = '' AND model = ?""",
            (model_key,),
        ).fetchone()[0]
        return f"{failed} 张图片待重试画面识别，可点击「同步图片」" if failed else ""

    def find(self, query: str, keywords: list[str], preferred_ids: set[str]) -> list[JsonObject]:
        if not self.database.is_file():
            return []
        visual = search_settings(self.media)["visual"]
        terms = list(
            dict.fromkeys(
                term
                for value in (query, *keywords)
                for term in words(value)
                if len(term) > 1 or len(normalized(value)) == 1
            )
        )
        if not terms:
            return []
        field = "" if visual else "{name metadata}: "
        match = field + "(" + " OR ".join(f'"{term}"' for term in terms[:64]) + ")"
        with closing(self.connect()) as db:
            rows = db.execute(
                """SELECT images.*, bm25(image_text, 0, 4, 2, 1) AS rank
                   FROM image_text JOIN images USING(image_id)
                   WHERE image_text MATCH ? AND available
                   ORDER BY rank, images.image_id LIMIT 100""",
                (match,),
            ).fetchall()
        hidden = self.media.hidden_images()
        query_key = normalized(query)
        ordered = sorted(
            rows,
            key=lambda row: (
                normalized(Path(row["name"]).stem) != query_key,
                query_key not in normalized(row["name"]),
                round(row["rank"], 5),
                row["image_id"] not in preferred_ids,
                row["image_id"],
            ),
        )
        candidates = []
        for row in ordered:
            if row["image_id"] in hidden:
                continue
            record = self.media.image(row["image_id"])
            if not self.media.resolve(record["relative_path"]).is_file():
                continue
            thumb = cached_thumbnail(self.media, record)
            candidates.append(
                {
                    "image_id": row["image_id"],
                    "name": row["name"][:200],
                    "summary": (row["caption"][:200] if visual else "")
                    or ("文件名匹配" if query_key in normalized(row["name"]) else "项目素材匹配"),
                    "thumbnail": thumb.name if thumb else "",
                    "location": row["source_path"][:250],
                    "exact": normalized(Path(row["name"]).stem) == query_key,
                    "shot_asset": row["image_id"] in preferred_ids,
                }
            )
            if len(candidates) == SEARCH_LIMIT:
                break
        return candidates

    def inventory(self, *, offset: int = 0, limit: int = INVENTORY_PAGE_SIZE) -> JsonObject:
        """List usable project images, including imports that have yet to be indexed."""
        directory = search_settings(self.media)["directory"]
        synced = set()
        if directory and self.database.is_file():
            with closing(self.connect()) as db:
                sources = db.execute(
                    "SELECT path, stamp, image_id FROM sources WHERE root = ?", (directory,)
                ).fetchall()
            for row in sources:
                try:
                    if file_stamp(Path(directory) / row["path"]) == row["stamp"]:
                        synced.add(row["image_id"])
                except OSError:
                    continue
        images = [
            record
            for record in self.media.images()
            if (record.get("source") or {}).get("kind") != "image_search_folder"
            or record["image_id"] in synced
        ]
        images = [
            record for record in images if self.media.resolve(record["relative_path"]).is_file()
        ]
        images.sort(key=lambda item: (item["created_at"], item["image_id"]))
        page = images[offset : offset + limit]
        next_offset = offset + len(page) if page and offset + len(page) < len(images) else None
        return {
            "total": len(images),
            "images": [{"image_id": item["image_id"], "name": item["name"][:200]} for item in page],
            "offset": offset,
            "next_offset": next_offset,
        }

    def is_available(self, image_id: str) -> bool:
        if not self.database.is_file() or image_id in self.media.hidden_images():
            return False
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT source_root, source_path, sources.stamp FROM images
                   LEFT JOIN sources ON sources.image_id = images.image_id AND root = source_root
                   WHERE images.image_id = ? AND available""",
                (image_id,),
            ).fetchone()
        if not row:
            return False
        root = row["source_root"]
        if not root:
            return True
        try:
            return (
                root == search_settings(self.media)["directory"]
                and file_stamp(Path(root) / row["source_path"]) == row["stamp"]
            )
        except OSError:
            return False
