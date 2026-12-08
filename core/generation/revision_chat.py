"""Project-scoped conversation drafts and guarded publication of local revisions."""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from core.common.cancellation import raise_if_cancelled
from core.common.locks import project_lock
from core.config.story_options import act_for_file
from core.generation import ai_helper
from core.generation.chapter_acceptance import ChapterAcceptanceService
from core.generation.design_contract import (
    chronology_orders_used,
    truths_after,
    validate_structure_contract,
    validate_structure_sequence,
)
from core.generation.helper_fns import parse_scene_sections
from core.generation.lore_repository import CHANGES, LoreRepository
from core.generation.planning_contract import (
    collect_contract_defects,
    load_planning_contracts,
    scene_boundary_defects,
    validate_planning_contract,
)
from core.generation.story_ledger import StoryLedgerManager, source_hash
from core.localization import structure_file_label

CHAT_DIR = "system/revision_chat"
STAGES = {"lore": "世界设定", "structure": "故事结构", "scenes": "场景规划", "chapters": "章节正文"}
SOURCE_DIRS = {
    "story/lore": "lore",
    "story/structure": "structure",
    "story/planning/chapter_outlines": "scenes",
    "story/planning/detailed_scene_plans": "scenes",
    "story/content/chapters": "chapters",
}


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _read(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def _digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


class ConversationStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / CHAT_DIR / "conversations.json"

    def load(self):
        return _read(self.path, {"active": None, "sessions": []})

    def reconcile(self, session):
        """Recover an apply/undo committed just before the session could be saved."""
        if session["messages"] and session["messages"][-1]["role"] == "user" and not session["input"]:
            session["input"] = session["messages"][-1]["text"]
        if not session["drafts"]:
            return
        committed = {}
        for path in (self.root / CHAT_DIR / "undo").glob("*.json"):
            entry = _read(path, {})
            committed.update((identity, path.stem) for identity in entry.get("drafts", []))
        for draft in session["drafts"]:
            if draft["id"] in committed:
                draft["receipt"] = committed[draft["id"]]
            elif draft.get("receipt") and not (self.root / CHAT_DIR / "undo" / f"{draft['receipt']}.json").is_file():
                draft.pop("receipt")

    def save(self, session):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with project_lock(str(self.path.with_suffix(".lock")), timeout=0.2):
            data = self.load()
            data["sessions"] = [session, *(s for s in data["sessions"] if s["id"] != session["id"])]
            data["active"] = session["id"]
            LoreRepository._atomic(self.path, _json(data).encode())


def chapter_number(relative):
    stem = Path(relative).stem
    match = re.search(r"(?:^|[_\- ])(?:chapter|ch)[_\- ]*(\d+)(?=$|[_\- ])|第\s*(\d+)\s*章", stem, re.I)
    return int(match.group(1) or match.group(2)) if match else 0


def source_catalog(root):
    root = Path(root).resolve()
    files = {}
    for directory, stage in SOURCE_DIRS.items():
        for path in sorted((root / directory).rglob("*")):
            if path.is_file() and path.suffix in {".md", ".json", ".txt"} and path.resolve().is_relative_to(root):
                if path.name != "structure_contract.json":
                    files[path.relative_to(root).as_posix()] = stage
    for name, stage in (("suggested_titles.md", "lore"), ("reconciled_locations_arcs.md", "structure")):
        relative = f"story/planning/{name}"
        if (root / relative).is_file() and (root / relative).resolve().is_relative_to(root):
            files[relative] = stage
    return files


def source_label(relative, stage):
    number = chapter_number(relative)
    if number and stage in {"scenes", "chapters"}:
        return f"{STAGES[stage]} · 第 {number} 章" + (" · 数据" if relative.endswith(".json") else "")
    if stage == "structure" or relative.startswith("story/planning/chapter_outlines/"):
        return structure_file_label(relative)
    stem = Path(relative).stem
    friendly = {"generated_lore": "世界观", "lore_contract": "名称与规则", "characters": "人物",
                "factions": "势力", "suggested_titles": "候选标题"}
    if stem in friendly:
        return f"{STAGES[stage]} · {friendly[stem]}"
    return f"{STAGES[stage]} · {Path(relative).stem}"


def fields(value, key=()):
    if isinstance(value, str):
        yield key, value
    elif isinstance(value, dict):
        for name, child in value.items():
            if name not in {"id", "schema_version", "origin", "source_hash"}:
                yield from fields(child, (*key, name))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from fields(child, (*key, index))


def field_value(value, key):
    for part in key:
        value = value[part]
    return value


def source_text(root, relative, key=None):
    path = LoreRepository(root).path(relative)
    raw = path.read_text(encoding="utf-8")
    value = raw if key is None else field_value(json.loads(raw), key)
    if not isinstance(value, str):
        raise ValueError("请选择文本字段")
    return raw, value


def make_quote(root, relative, key, start, end, *, version=None, original=None):
    stage = source_catalog(root).get(relative)
    if stage is None:
        raise ValueError("只能引用当前作品的已有生成结果")
    raw, value = source_text(root, relative, key)
    span = value[start:end]
    if (version is not None and version != source_hash(raw)) or (original is not None and span != original):
        raise ValueError("原文已变化，请重新引用")
    if not 0 <= start < end <= len(value) or not span.strip():
        raise ValueError("请先选中要修改的文字")
    return {"file": relative, "stage": stage, "field": key, "start": start, "end": end,
            "original": span, "version": source_hash(raw)}


def _propose(quote, value, reason, contract=None):
    if not isinstance(value, str) or not value.strip() or value == quote["original"]:
        return None
    return {"id": uuid4().hex, "quote": quote, "replacement": value, "reason": str(reason or ""),
            "contract": contract}


def _related_quote(root, relative, old, snapshot, key=None):
    value = snapshot[relative]
    if key is not None and not isinstance(key, (tuple, list)):
        return None
    candidates = fields(json.loads(value)) if relative.endswith(".json") else [(None, value)]
    matches = [(field_key, text, text.count(old)) for field_key, text in candidates
               if key is None or tuple(key) == field_key]
    if sum(count for _, _, count in matches) != 1:
        return None
    field_key, text, _ = next(item for item in matches if item[2])
    start = text.index(old)
    return make_quote(root, relative, field_key, start, start + len(old),
                      version=source_hash(value), original=old)


def request_revision(root, model, turns, quote, token=None):
    raise_if_cancelled(token)
    history = [{"role": t["role"], "content": t.get("context", t["text"])} for t in turns[-24:]]
    if not quote:
        reply = ai_helper.send_conversation(history, model)
        raise_if_cancelled(token)
        return reply, [], []
    relative = quote["file"]
    raw, _ = source_text(root, relative, quote["field"])
    if source_hash(raw) != quote["version"]:
        raise ValueError("引用的原文已变化，请重新引用后再发送。")
    catalog = source_catalog(root)
    snapshot = {rel: LoreRepository(root).path(rel).read_text(encoding="utf-8") for rel in catalog}
    keywords = set(re.findall(r"[\w\u4e00-\u9fff]{2,12}", quote["original"])[:36])
    ordered = sorted(catalog, key=lambda rel: (
        rel != relative, not (chapter_number(relative) and chapter_number(relative) == chapter_number(rel)),
        -sum(word in snapshot[rel] for word in keywords), rel))
    context = []
    budget = 78000
    for rel in ordered:
        content = snapshot[rel]
        hit = next((content.find(word) for word in sorted(keywords) if word in content), 0)
        start = max(0, hit - 550)
        excerpt = content[start:start + min(3300, budget)]
        budget -= len(excerpt)
        context.append({"file": rel, "stage": STAGES[catalog[rel]], "excerpt": excerpt})
    ledger = StoryLedgerManager(str(root))
    contract = _read(Path(ledger.chapter_contract_path(chapter_number(relative))))
    if quote["stage"] == "structure":
        contract = _read(Path(root) / "story/structure/structure_contract.json")
    prompt = (
        "你是小说局部改稿助手。只输出一个 JSON 对象，不执行写入。"
        "使用 reply 说明改法，replacement 只包含所引用文字的替换内容，不需要修改时用 null。"
        "如果正文变化会改变结构幕或场景规划契约，在 contract 返回完整新契约对象，"
        "结构幕只给受影响的一幕，场景给对应一章。仅措辞调整可保留契约。"
        "章节正文需要变更契约时，请将对应场景规划写入关联改稿，同时提供新契约。"
        "同时检查已生成的关联内容，返回 related 数组，每项有 file、original（逐字引用一处已存在内容）、"
        "replacement、reason、可选 field（JSON 字段路径）、可选完整 contract。"
        "只列出确实受影响并能给出局部替换的内容。避免整文件重写、改变未引用区域或新增文件。"
        "\n引用位置及原文\n" + _json(quote) + "\n当前内容\n" + raw[:16000]
        + "\n当前契约\n" + _json(contract)[:18000] + "\n已有生成结果\n" + _json(context)
    )
    reply = ai_helper.send_conversation([{"role": "user", "content": prompt}, *history], model)
    raise_if_cancelled(token)
    try:
        data = json.loads(reply.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip())
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return reply, [], ["本次回复没有可应用的改稿，可继续要求 AI 给出明确替换文本。"]
    proposals = []
    primary = _propose(quote, data.get("replacement"), data.get("reply"), data.get("contract"))
    if primary:
        proposals.append(primary)
    notes = []
    occupied = set()
    if primary:
        occupied.add((relative, tuple(quote["field"] or ()), quote["start"], quote["end"]))
    for item in (data.get("related") if isinstance(data.get("related"), list) else []):
        if not isinstance(item, dict):
            continue
        rel, old, key = item.get("file"), item.get("original"), item.get("field")
        if not isinstance(rel, str) or rel not in snapshot or not isinstance(old, str) or not old.strip():
            continue
        try:
            source = _related_quote(root, rel, old, snapshot, key)
        except (OSError, ValueError, TypeError, KeyError):
            source = None
        if source is None:
            notes.append(f"{source_label(rel, catalog[rel])}的关联改稿无法唯一定位，请重新引用。")
            continue
        span = (rel, tuple(source["field"] or ()), source["start"], source["end"])
        if span in occupied:
            continue
        proposal = _propose(source, item.get("replacement"), item.get("reason"), item.get("contract"))
        if proposal:
            occupied.add(span)
            proposals.append(proposal)
    return str(data.get("reply") or "已完成讨论。"), proposals, list(dict.fromkeys(notes))


def _replacements(source, group):
    end = len(source)
    for draft in sorted(group, key=lambda draft: draft["quote"]["start"], reverse=True):
        quote = draft["quote"]
        start, stop = quote["start"], quote["end"]
        if not 0 <= start < stop <= end or source[start:stop] != quote["original"]:
            raise ValueError("选段已变化或与另一处改稿重叠，请重新引用。")
        source = source[:start] + draft["replacement"] + source[stop:]
        end = start
    return source


def rebase_quote(root, quote, published, receipt, *, follow_replacement=False):
    """Move an untouched selection through an edit with a known version and exact spans."""
    relative, key = quote["file"], quote["field"]
    same_field = [draft for draft in published if draft["quote"]["file"] == relative
                  and tuple(draft["quote"]["field"] or ()) == tuple(key or ())
                  and draft["quote"]["version"] == quote["version"]]
    root = Path(root)
    entry = _read(root / CHAT_DIR / "undo" / f"{receipt}.json")
    if relative not in entry["before"] or entry["before"][relative] is None:
        return quote
    before = entry["before"][relative].replace("\r\n", "\n").replace("\r", "\n")
    if source_hash(before) != quote["version"]:
        return quote
    old = before if key is None else field_value(json.loads(before), key)
    raw, current = source_text(root, relative, key)
    if _replacements(old, same_field) != current:
        return quote
    start, end = quote["start"], quote["end"]
    shift = 0
    original = quote["original"]
    for draft in sorted(same_field, key=lambda draft: draft["quote"]["start"]):
        applied = draft["quote"]
        difference = len(draft["replacement"]) - len(applied["original"])
        if applied["end"] <= start:
            shift += difference
        elif applied["start"] < end:
            if not follow_replacement or (applied["start"], applied["end"]) != (start, end):
                return quote
            end += difference
            original = draft["replacement"]
    start, end = start + shift, end + shift
    if current[start:end] == original:
        return {**quote, "start": start, "end": end, "original": original, "version": source_hash(raw)}
    return quote


def _edits(root, drafts):
    catalog = source_catalog(root)
    by_file = defaultdict(list)
    for draft in drafts:
        quote = draft["quote"]
        if catalog.get(quote["file"]) != quote["stage"]:
            raise ValueError("改稿目标已从当前作品移除。")
        by_file[quote["file"]].append(draft)
    for relative, group in by_file.items():
        raw = LoreRepository(root).path(relative).read_text(encoding="utf-8")
        if any(draft["quote"]["version"] != source_hash(raw) for draft in group):
            raise ValueError(f"{source_label(relative, catalog[relative])}已变化，请重新引用。")
        by_field = defaultdict(list)
        for draft in group:
            key = draft["quote"]["field"]
            by_field[tuple(key) if key is not None else None].append(draft)
        if relative.endswith(".json"):
            value = json.loads(raw)
            valid_fields = dict(fields(value))
            for key, selections in by_field.items():
                if not key or key not in valid_fields:
                    raise ValueError("JSON 改稿必须定位到已有文本字段。")
                field_value(value, key[:-1])[key[-1]] = _replacements(valid_fields[key], selections)
            edited = _json(value)
        else:
            edited = _replacements(raw, by_field[None])
        if not edited.strip():
            raise ValueError("改稿后的内容不能为空。")
        contracts = [_json(d["contract"]) for d in group if d.get("contract") is not None]
        if len(set(contracts)) > 1:
            raise ValueError("同一内容有不同的契约草稿，请合并成一个改稿后再应用。")
        yield relative, catalog[relative], edited, json.loads(contracts[0]) if contracts else None


def _project_files(root):
    for relative in ("system/parameters.txt", "system/lore_edits.json", CHANGES):
        path = root / relative
        if path.is_file() and path.resolve().is_relative_to(root):
            yield relative, path.read_bytes()
    for folder in ("story", "system/story_ledgers", "system/lore_generation",
                   "system/lore_history", "quality/legal_suspense_reviews"):
        for path in sorted((root / folder).rglob("*")):
            if not path.is_file() or path.suffix not in {".md", ".json", ".txt"}:
                continue
            relative = path.relative_to(root).as_posix()
            if folder == "system/lore_history" and path.name != "state.json":
                continue
            if folder == "quality/legal_suspense_reviews" and not path.name.startswith("acceptance_"):
                continue
            if path.resolve().is_relative_to(root):
                yield relative, path.read_bytes()


def _update_structure(root, updates):
    path = root / "story/structure/structure_contract.json"
    payload = _read(path)
    changed = {}
    for relative, contract in updates:
        act = act_for_file(Path(relative).stem)
        if contract is not None:
            if act is None or not payload:
                raise ValueError("缺少可对应的全书结构契约，无法安全应用这一幕的契约改动。")
            changed[act[0] + 1] = contract
    if not payload or not updates:
        return False
    sections = payload["sections"]
    if not set(changed).issubset({int(section["section_index"]) for section in sections}):
        raise ValueError("本幕尚未进入结构契约，请先核对故事结构。")
    validated = []
    for section in sections:
        index = int(section["section_index"])
        if index in changed:
            section = validate_structure_contract(
                changed[index], index, len(sections),
                known_orders=chronology_orders_used(validated), known_truths=truths_after(validated),
            )
        validated.append(section)
    validate_structure_sequence(validated)
    if changed:
        path.write_text(_json({**payload, "sections": validated}), encoding="utf-8")
        from core.generation.stage_pipeline import seed_narrative_graph

        result = seed_narrative_graph(str(root))
        if result.get("error"):
            raise ValueError(f"无法更新结构对应的叙事图：{result['error']}")
    return bool(changed)


def _stage_edits(root, drafts):
    ledger = StoryLedgerManager(str(root))
    updates = list(_edits(root, drafts))
    lore = {relative: content for relative, stage, content, _ in updates if relative.startswith("story/lore/")}
    if lore:
        repo = LoreRepository(root)
        repo.save(repo.load_snapshot(), lore)
    structure = []
    scene_edits = []
    scenes = set()
    chapter_paths = {}
    for relative, stage, content, contract in updates:
        if relative in lore:
            continue
        path = root / relative
        number = chapter_number(relative)
        if stage == "structure":
            structure.append((relative, contract))
        if relative.startswith("story/planning/detailed_scene_plans/") and number:
            scene_edits.append((relative, number, content, contract, path.read_text(encoding="utf-8")))
        if stage == "chapters" and number:
            chapter_paths[number] = path
        path.write_text(content, encoding="utf-8", newline="\n")
    initial_defects = set()
    if scene_edits or any(contract is not None for _, contract in structure):
        initial_defects = {(error.code, str(error)) for error in collect_contract_defects(load_planning_contracts(str(root)))}
    structure_changed = _update_structure(root, structure)
    for relative, number, content, contract, old_plan in scene_edits:
        existing = _read(Path(ledger.chapter_contract_path(number)))
        if existing is not None or contract is not None:
            if existing and existing.get("source_hash") not in ("", None, source_hash(old_plan)):
                if relative.endswith(".json") and contract is None:
                    continue
                raise ValueError(f"第 {number} 章的规划与当前契约版本不一致，请重新核对原规划。")
            if contract is not None and not isinstance(contract, dict):
                raise ValueError("场景规划契约必须是 JSON 对象。")
            updated = {**(existing or {}), **(contract or {})}
            if contract:
                updated["stale"] = False
                updated["origin"] = "scene_planning"
            validated = validate_planning_contract(updated, number, require_continuity=bool(contract))
            if relative.endswith(".md"):
                scene_count = len(parse_scene_sections(content))
                old_count = len(parse_scene_sections(old_plan))
                if old_count and not scene_count:
                    raise ValueError("改稿须保留可识别的场景标题。")
                defects = scene_boundary_defects(validated, scene_count)
                if not contract and existing:
                    previous = set(scene_boundary_defects(existing, old_count))
                    defects = [defect for defect in defects if defect not in previous]
                if defects:
                    raise ValueError("\n".join(defects))
            ledger.save_contract(number, validated, content)
            scenes.add(number)
    if scenes or structure_changed:
        if structure_changed:
            for contract in load_planning_contracts(str(root)):
                ledger.load_contract(int(contract["chapter"]))
        defects = collect_contract_defects(load_planning_contracts(str(root)))
        if new_defects := [str(error) for error in defects if (error.code, str(error)) not in initial_defects]:
            raise ValueError("\n".join(new_defects))
    previous_ledger = _read(Path(ledger.suspense_ledger_path), {})
    accepted = {int(item["chapter"]): item for item in previous_ledger.get("accepted_chapters", [])}
    for number in sorted(chapter_paths.keys() | (scenes & accepted.keys())):
        path = chapter_paths.get(number)
        if path is None:
            matches = [p for p in (root / "story/content/chapters").glob("*.md") if chapter_number(p.name) == number]
            if len(matches) != 1:
                raise ValueError(f"第 {number} 章无法唯一定位，请先核对章节正文。")
            path = matches[0]
        contract = ledger.load_contract(number)
        if number in accepted and not contract:
            raise ValueError(f"第 {number} 章缺少有效的章节契约，无法更新已验收正文。")
        if contract:
            previous = accepted.get(number, {})
            ledger.initialize()
            service = ChapterAcceptanceService(ledger)
            text = path.read_text(encoding="utf-8")
            old_delta_path = previous.get("delta_path")
            old_delta = _read(LoreRepository(root).path(old_delta_path), {}) if old_delta_path else {}
            delta = service.extractor.extract(number, text, contract, ledger.current_revision(),
                                              service.resolve_profile(contract)).to_dict()
            for key in ("facts_added", "facts_confirmed", "knowledge_updates", "narrative_transitions"):
                if any(item not in delta[key] for item in old_delta.get(key, [])):
                    raise ValueError(f"第 {number} 章的改稿会移除已有连续性记录，请先核对相关契约。")
            service.accept(number, text, contract, {"average_score": previous.get("score", 0)},
                           ledger.current_revision(), str(path))


def apply_revisions(root, drafts, token=None):
    if not drafts:
        raise ValueError("请先勾选要应用的改稿")
    repo = LoreRepository(root)
    with repo.lock():
        repo._recover()
        before = dict(_project_files(repo.root))
    raise_if_cancelled(token)
    with TemporaryDirectory(prefix="novel-revision-") as folder:
        staged = Path(folder)
        for relative, data in before.items():
            path = staged / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        _stage_edits(staged, drafts)
        after = dict(_project_files(staged))
    changed = {key: after.get(key) for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    if not changed:
        raise ValueError("改稿没有可保存的变化")
    raise_if_cancelled(token)
    receipt = uuid4().hex
    backup = {key: before[key].decode() if key in before else None for key in changed}
    changes = {key: value.decode() if value is not None else None for key, value in changed.items()}
    changes[f"{CHAT_DIR}/undo/{receipt}.json"] = _json(
        {"before": backup, "after": {key: _digest(value) for key, value in changed.items()},
         "drafts": [draft["id"] for draft in drafts]})
    with repo.lock():
        repo._recover()
        if dict(_project_files(repo.root)) != before:
            raise ValueError("项目在应用改稿期间已更新，请重新核对改稿。")
        raise_if_cancelled(token)
        repo._transaction(changes, reason="revision_chat")
    return receipt


def undo_revision(root, receipt):
    if not re.fullmatch("[a-f0-9]{32}", receipt):
        raise ValueError("改稿撤销记录无效")
    repo = LoreRepository(root)
    relative = f"{CHAT_DIR}/undo/{receipt}.json"
    with repo.lock():
        repo._recover()
        entry = _read(repo.path(relative))
        if entry is None:
            raise ValueError("这次改稿已经撤销")
        for key, expected in entry["after"].items():
            path = repo.path(key)
            if _digest(path.read_bytes() if path.exists() else None) != expected:
                raise ValueError("已有后续编辑或生成，不能覆盖当前版本。")
        repo._transaction({**entry["before"], relative: None}, reason="undo_revision_chat")
