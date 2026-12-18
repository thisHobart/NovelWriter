"""只读旧作品的创作材料，忽略旧目录配置、运行记录、评审和索引。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from core.common.api_providers import PROVIDER_LABELS
from core.config.story_options import act_for_file
from core.generation.novel import PARAMETERS, Conversation, Message, Novel
from core.localization import zh_label
from core.lore_localization import chapter_number, describe_value, file_label


def _order(path: Path) -> tuple[bool, int, str]:
    act = act_for_file(path.stem.removeprefix("chapter_outlines_"))
    number = act[0] if act else chapter_number(path.stem)
    return number is None, number or 0, path.name


def read_legacy(root: Path) -> Novel:
    def read(path: Path) -> str:
        if not path.resolve().is_relative_to(root):
            raise ValueError("旧作品中存在指向作品目录以外的文件")
        return path.read_text(encoding="utf-8-sig")

    def join(paths: list[Path]) -> str:
        blocks = []
        for path in paths:
            if not path.is_file():
                continue
            text = read(path)
            if not text.strip():
                continue
            if path.suffix == ".json":
                try:
                    text = describe_value(json.loads(text))
                except json.JSONDecodeError:
                    pass  # 保留无法解析的旧文本，交给作者处理。
            blocks.append((file_label(path.relative_to(root).as_posix()), text))
        if len(blocks) == 1 and not re.fullmatch(r"第 \d+ 章场景", blocks[0][0]):
            return blocks[0][1]
        return "\n\n".join(f"【{name}】\n{text}" for name, text in blocks)

    book = Novel()
    settings = next((p for p in (root / "system/parameters.txt", root / "parameters.txt")
                     if p.is_file()), None)
    if settings:
        values = {}
        for line in read(settings).splitlines():
            key, delimiter, value = line.partition(":")
            if delimiter:
                values[key.lower().strip().replace(" ", "_")] = value.strip()
        for key in PARAMETERS:
            if key in values:
                book.parameters[key] = zh_label(values[key])
        if values.get("subgenre"):
            book.parameters["genre"] += f"（{zh_label(values['subgenre'])}）"
        if values.get("model") in PROVIDER_LABELS:
            book.provider = values["model"]

    story = root / "story"
    lore = story / "lore"
    plans = story / "planning"
    book.texts["world"] = join([lore / "generated_lore.md", lore / "factions.json",
                                lore / "lore_contract.json"])
    book.texts["characters"] = join([
        lore / "characters.json", *sorted(lore.glob("background_*.md")),
        *sorted((lore / "backgrounds").glob("*.md")),
    ])
    structure = story / "structure"
    book.texts["structure"] = join([
        *sorted(structure.glob("*.md"), key=_order),
        *(structure / f"{arc}.json" for arc in ("character_arcs", "faction_arcs")
          if not (structure / f"{arc}.md").is_file()),
        plans / "reconciled_locations_arcs.md",
    ])
    scenes = plans / "detailed_scene_plans"
    scene_files = list(scenes.glob("*.md"))
    scene_files.extend(p for p in scenes.glob("scenes_*.json")
                       if chapter_number(p.stem) and not p.with_suffix(".md").is_file())
    book.texts["scenes"] = join([
        *sorted((plans / "chapter_outlines").glob("*.md"), key=_order),
        *sorted(scene_files, key=_order),
        *sorted(plans.glob("scenes_short_story_*.md")),
    ])
    for path in (story / "content/chapters").glob("chapter_*.md"):
        match = re.fullmatch(r"chapter_(\d+)", path.stem)
        if match and int(match[1]) > 0:
            number = int(match[1])
            if number in book.chapters:
                raise ValueError(f"旧作品包含重复的第 {number} 章，请检查文件名")
            book.chapters[number] = read(path)
    if not book.chapters:
        stories = sorted((story / "content").glob("prose_short_story_*.md"))
        if len(stories) > 1:
            raise ValueError("旧作品包含多份独立短篇，请在作品副本中保留需要打开的那一份")
        if stories:
            book.chapters[1] = read(stories[0])
    if not settings and not any(book.texts.values()) and not book.chapters:
        raise ValueError("没有找到小说作品，请选择作品所在的目录")

    history = root / "system/revision_chat/conversations.json"
    if history.is_file():
        try:
            data = json.loads(read(history))
            sessions = sorted(data["sessions"], key=lambda s: s["id"] != data.get("active"))
            book.conversations = [
                Conversation(str(s["title"]),
                             [Message(m["role"], m.get("context") or m["text"]) for m in s["messages"]
                              if m["role"] in ("user", "assistant")],
                             str(s.get("input", "")), str((s.get("quote") or {}).get("original", "")))
                for s in sessions
            ] or [Conversation()]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError("旧作品讨论记录无法读取，原文件未改动") from exc
    return book
