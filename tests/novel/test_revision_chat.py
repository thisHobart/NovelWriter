import json
from uuid import uuid4

import pytest

from core.generation import revision_chat as chat
from core.generation.chapter_acceptance import ChapterAcceptanceService
from core.generation.planning_contract import validate_planning_contract
from core.generation.story_ledger import StoryLedgerManager, source_hash

LORE = "story/lore/characters.json"
ACT = "story/structure/6-act_structure_beginning.md"
SCENE = "story/planning/detailed_scene_plans/scenes_6-act_structure_beginning_ch1.md"
CHAPTER = "story/content/chapters/chapter_1.md"


def write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def proposal(root, relative, before, after, field=None, offset=0, contract=None):
    _, text = chat.source_text(root, relative, field)
    start = text.index(before, offset)
    quote = chat.make_quote(root, relative, field, start, start + len(before))
    return {"id": uuid4().hex, "quote": quote, "replacement": after, "contract": contract}


def test_four_types_can_be_applied_together_and_undone_without_touching_duplicate_text(tmp_path):
    lore = write(tmp_path, LORE, json.dumps({"characters": [{"name": "李明", "description": "害怕海水"}]}))
    act = write(tmp_path, ACT, "主角出海。\n")
    scene = write(tmp_path, SCENE, "主角登船。\n")
    chapter = write(tmp_path, CHAPTER, "他说出海。\n\n他说出海。\n")
    previous = [file.read_bytes() for file in (lore, act, scene, chapter)]
    receipt = chat.apply_revisions(tmp_path, [
        proposal(tmp_path, LORE, "害怕", "熟悉", ["characters", 0, "description"]),
        proposal(tmp_path, ACT, "出海", "靠岸"),
        proposal(tmp_path, SCENE, "登船", "下船"),
        proposal(tmp_path, CHAPTER, "出海", "靠岸", offset=8),
    ])
    assert json.loads(lore.read_text(encoding="utf-8"))["characters"][0]["description"] == "熟悉海水"
    assert act.read_text(encoding="utf-8") == "主角靠岸。\n"
    assert scene.read_text(encoding="utf-8") == "主角下船。\n"
    assert chapter.read_text(encoding="utf-8") == "他说出海。\n\n他说靠岸。\n"
    chat.undo_revision(tmp_path, receipt)
    assert [file.read_bytes() for file in (lore, act, scene, chapter)] == previous


def test_accepted_prose_and_ledger_advance_together(tmp_path):
    chapter = write(tmp_path, CHAPTER, "雨落了下来。\n")
    ledger = StoryLedgerManager(str(tmp_path))
    ledger.initialize()
    contract = validate_planning_contract(
        {"chapter": 1, "core_question": "能否渡河", "irreversible_change": "船靠岸",
         "origin": "scene_planning"}, 1)
    ledger.save_contract(1, contract, "## 场景一\n船靠岸。")
    contract = ledger.load_contract(1)
    ChapterAcceptanceService(ledger).accept(
        1, chapter.read_text(encoding="utf-8"), contract, {}, ledger.current_revision(), str(chapter))
    receipt = chat.apply_revisions(tmp_path, [proposal(tmp_path, CHAPTER, "落了下来", "打在窗上")])
    assert ledger.load_suspense_ledger()["accepted_chapters"][0]["content_hash"] == source_hash("雨打在窗上。\n")
    chat.undo_revision(tmp_path, receipt)
    assert ledger.load_suspense_ledger()["accepted_chapters"][0]["content_hash"] == source_hash("雨落了下来。\n")


def test_legacy_scene_wording_refreshes_the_contract_and_reading_it_does_not_break_undo(tmp_path):
    scene = write(tmp_path, SCENE, "### 场景一：码头\n船靠岸。")
    ledger = StoryLedgerManager(str(tmp_path))
    original = scene.read_text(encoding="utf-8")
    contract = validate_planning_contract(
        {"chapter": 1, "core_question": "能否渡河", "irreversible_change": "船靠岸",
         "origin": "scene_planning"}, 1)
    ledger.save_contract(1, contract, original)
    receipt = chat.apply_revisions(tmp_path, [proposal(tmp_path, SCENE, "码头", "河岸")])
    revised = scene.read_text(encoding="utf-8")
    assert ledger.load_contract(1, revised)["source_hash"] == source_hash(revised)
    chat.undo_revision(tmp_path, receipt)
    assert scene.read_text(encoding="utf-8") == original
    assert ledger.load_contract(1, original)["source_hash"] == source_hash(original)


def test_stale_target_aborts_whole_group_and_stale_undo_does_not_write(tmp_path):
    act = write(tmp_path, ACT, "主角出海。")
    chapter = write(tmp_path, CHAPTER, "他出海。")
    first = proposal(tmp_path, ACT, "出海", "登船")
    stale = proposal(tmp_path, CHAPTER, "出海", "登船")
    chapter.write_text("他上山。", encoding="utf-8")
    with pytest.raises(ValueError, match="已变化"):
        chat.apply_revisions(tmp_path, [first, stale])
    assert act.read_text(encoding="utf-8") == "主角出海。"
    receipt = chat.apply_revisions(tmp_path, [first])
    act.write_text("外部修改。", encoding="utf-8")
    with pytest.raises(ValueError, match="后续编辑"):
        chat.undo_revision(tmp_path, receipt)
    assert act.read_text(encoding="utf-8") == "外部修改。"


def test_reply_creates_related_draft_only_for_unique_existing_text(tmp_path, monkeypatch):
    from core.generation.revision_index import SearchResult

    write(tmp_path, ACT, "主角出海。")
    write(tmp_path, SCENE, "他在门口等。")
    write(tmp_path, CHAPTER, "他出海。后来他出海。")
    quote = chat.make_quote(tmp_path, ACT, None, 2, 4)
    passages = []
    for relative, stage in ((SCENE, "scenes"), (CHAPTER, "chapters")):
        text = (tmp_path / relative).read_text(encoding="utf-8")
        passages.append({"file": relative, "stage": stage, "excerpt": text, "version": source_hash(text)})
    monkeypatch.setattr(chat, "search_index", lambda *_: SearchResult(passages, "", ""))
    monkeypatch.setattr(chat.ai_helper, "send_conversation", lambda *_: json.dumps({
        "reply": "改写登船动作", "replacement": "登船", "related": [
            {"file": SCENE, "original": "在门口等", "replacement": "走向码头", "reason": "同步地点"},
            {"file": CHAPTER, "original": "出海", "replacement": "登船", "reason": "同步动作"},
        ]}))
    _, drafts, warnings = chat.request_revision(tmp_path, "test", [{"role": "user", "text": "局部改写"}], quote)
    assert [draft["quote"]["file"] for draft in drafts] == [ACT, SCENE]
    assert warnings and "无法唯一定位" in warnings[0]
    assert (tmp_path / SCENE).read_text(encoding="utf-8") == "他在门口等。"
