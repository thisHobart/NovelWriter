"""作品保存、并发保护、旧作品只读兼容。"""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.common.locks import project_lock
from core.generation import novel_store
from core.generation.novel import Conversation, Message, Novel, RequestRecord, Usage
from core.generation.novel_store import FILENAME, ProjectFile
from core.generation.writing import chapter_plan


def test_round_trip_all_materials_and_discussion(tmp_path):
    book = Novel(provider="deepseek")
    book.parameters.update(idea="一班渡船\n只载去世的人。", novel_title="渡船")
    book.texts.update(world="世界", characters="甲和乙", structure="相遇", scenes="渡口")
    book.chapters[10] = "  他走到江边。 \n\n　　“风大了。”\n"
    book.chapters[1] = "第一章"
    msgs = [Message("user", "为什么？"), Message("assistant", "因为……")]
    book.conversations = [Conversation("讨论", msgs, "还在输入", "风大了。"), Conversation()]
    book.record("chapter:10", RequestRecord(tuple(msgs), "deepseek", "m", "m.1", Usage(1, 2), "stop"))
    project = ProjectFile.new(tmp_path)
    project.save(book)
    assert (tmp_path / FILENAME).is_file()
    reopened, loaded = ProjectFile.open(tmp_path)
    assert loaded == book
    assert reopened == project
    assert loaded.total_tokens == 3
    assert "api_key" not in (tmp_path / FILENAME).read_text(encoding="utf8")
    loaded.texts["world"] = "新世界"
    reopened.save(loaded)
    assert ProjectFile.open(tmp_path)[1].texts["world"] == "新世界"


def test_previous_novelwriter_1_can_open_and_keep_its_discussion(tmp_path):
    book = Novel()
    book.conversations[0] = Conversation("旧讨论", [Message("user", "旧问题"), Message("assistant", "旧回复")])
    book.record("chat", RequestRecord(tuple(book.conversations[0].messages), book.provider,
                                      "m", "m", Usage(7, 1), "stop"))
    ProjectFile.new(tmp_path).save(book)
    path = tmp_path / FILENAME
    original = json.loads(path.read_bytes())
    original.pop("last_discussion")
    original["conversations"][0].pop("turns")
    raw = json.dumps(original).encode()
    path.write_bytes(raw)
    project, reopened = ProjectFile.open(tmp_path)
    assert reopened == book and path.read_bytes() == raw
    project.save(reopened)
    assert ProjectFile.open(tmp_path)[1] == book


def test_new_never_takes_over_a_nonempty_folder(tmp_path):
    project = ProjectFile.new(tmp_path)
    other = tmp_path / "another.md"
    other.write_text("other", encoding="utf8")
    with pytest.raises(ValueError, match="空目录"):
        ProjectFile.new(tmp_path)
    with pytest.raises(ValueError, match="已有其他文件"):
        project.save(Novel())
    with pytest.raises(ValueError, match="没有找到"):
        ProjectFile.open(tmp_path)
    assert not (tmp_path / FILENAME).exists()
    assert other.read_text() == "other"


def test_second_window_and_deleted_project_do_not_silently_overwrite(tmp_path):
    first = ProjectFile.new(tmp_path)
    book = Novel()
    first.save(book)
    second, copy = ProjectFile.open(tmp_path)
    book.chapters[1] = "保留第一份"
    first.save(book)
    copy.chapters[1] = "第二份"
    with pytest.raises(ValueError, match="外部修改"):
        second.save(copy)
    assert ProjectFile.open(tmp_path)[1].chapters[1] == "保留第一份"
    (tmp_path / FILENAME).unlink()
    with pytest.raises(ValueError, match="移除"):
        first.save(book)


def test_atomic_failure_keeps_old_content_and_allows_saving_again(tmp_path, monkeypatch):
    project = ProjectFile.new(tmp_path)
    book = Novel()
    project.save(book)
    path = tmp_path / FILENAME
    before = path.read_bytes()
    book.chapters[1] = "新稿"

    def fail(*args):
        raise PermissionError("目录不可写")

    with monkeypatch.context() as patch:
        patch.setattr(novel_store.os, "replace", fail)
        with pytest.raises(PermissionError):
            project.save(book)
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".novel-*.tmp"))
    project.save(book)
    assert ProjectFile.open(tmp_path)[1] == book


def test_new_allows_empty_stale_lock_but_preserves_an_unrelated_file(tmp_path):
    lock = tmp_path / novel_store.LOCKNAME
    lock.touch()
    project = ProjectFile.new(tmp_path)
    book = Novel()
    project.save(book)
    lock.write_bytes(b"keep")
    with pytest.raises(ValueError, match="锁文件异常"):
        project.save(book)
    assert lock.read_bytes() == b"keep"
    assert ProjectFile.open(tmp_path)[1] == book


def test_concurrent_save_does_not_wait_or_replace_the_project(tmp_path):
    project = ProjectFile.new(tmp_path)
    project.save(Novel())
    before = (tmp_path / FILENAME).read_bytes()
    book = Novel(chapters={1: "手动改稿"})
    with ThreadPoolExecutor(max_workers=1) as pool:
        with project_lock(str(project.root / novel_store.LOCKNAME), timeout=0):
            future = pool.submit(project.save, book)
            with pytest.raises(ValueError, match="正在被其他窗口保存"):
                future.result(timeout=3)
        assert (tmp_path / FILENAME).read_bytes() == before
    project.save(book)
    assert ProjectFile.open(tmp_path)[1] == book


@pytest.mark.parametrize("change", [
    {"format": "future"}, {"chapters": {"-2": "文"}}, {"texts": {}}, {"provider": "unknown"},
    {"conversations": [{"title": "缺字段"}]}, {"unknown_field": "不可丢失"},
    {"total_tokens": -1}, {"last_request": "unknown"}, {"conversations": {}}, {"conversations": ""},
    {"prose_style": ["文风"]},
    {"prose_style_enabled": "false"},
])
def test_invalid_project_never_falls_back_to_legacy_or_overwrites(tmp_path, change):
    ProjectFile.new(tmp_path).save(Novel())
    native = tmp_path / FILENAME
    native.write_text(json.dumps({**json.loads(native.read_bytes()), **change}), encoding="utf8")
    (tmp_path / "parameters.txt").write_text("Novel Title: old", encoding="utf8")
    before = native.read_bytes()
    with pytest.raises(ValueError, match="无法打开"):
        ProjectFile.open(tmp_path)
    assert native.read_bytes() == before


def test_legacy_project_is_loaded_without_touching_originals(tmp_path):
    old = {
        "system/parameters.txt": "Novel Title: 旧作\nGenre: Mystery\nModel: qwen\n"
                                 "Output Directory: D:\\other\nApi Key: must-not-copy\nQuality Loop: strict\n",
        "parameters.txt": "Novel Title: other",
        "story/lore/generated_lore.md": "不能过河。",
        "story/lore/lore_contract.json": '{"rules":["夜间禁行"]}',
        "story/lore/factions.json": '[{"name":"码头帮"}]',
        "story/lore/characters.json": '{"characters":[{"name":"小满"}]}',
        "story/lore/background_supporting_小满.md": "她在渡口长大。",
        "story/structure/6-act_structure_resolution.md": "终幕",
        "story/structure/6-act_structure_beginning.md": "第一幕",
        "story/structure/structure_contract.json": "old-only",
        "story/planning/chapter_outlines/chapter_outlines_6-act_structure_beginning.md": "渡口章节大纲",
        "story/planning/detailed_scene_plans/scenes_beginning_ch10.md": "场景十",
        "story/planning/detailed_scene_plans/scenes_beginning_ch2.md": "场景二",
        "story/content/chapters/chapter_1.md": "  第一章\n\n渡口。\n",
        "story/content/chapters/chapter_2.md": "第二章",
        "system/revision_chat/conversations.json": json.dumps({
            "active": "2", "sessions": [
                {"id": "1", "title": "早期", "messages": []},
                {"id": "2", "title": "新会话", "messages": [{"role": "user", "text": "建议？"}],
                 "input": "继续", "quote": {"original": "渡口"}, "drafts": [{"related": "old-only"}]},
            ],
        }),
        "system/story_ledgers/narrative_graph.json": "old-only",
        "system/revision_chat/context.sqlite3": "old-only",
        "quality/pending_review/chapter_1.json": "old-only",
    }
    for rel, text in old.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
    project, book = ProjectFile.open(tmp_path)
    assert project.root == tmp_path.resolve() and project.legacy
    assert book.parameters["novel_title"] == "旧作" and book.provider == "qwen"
    assert book.parameters["genre"] == "悬疑推理"
    assert all(x in book.texts["world"] for x in ("不能过河", "夜间禁行", "码头帮"))
    assert "小满" in book.texts["characters"] and "她在渡口长大" in book.texts["characters"]
    assert book.texts["structure"].index("第一幕") < book.texts["structure"].index("终幕")
    assert "渡口章节大纲" in book.texts["scenes"]
    assert book.texts["scenes"].index("场景二") < book.texts["scenes"].index("场景十")
    assert book.chapters[1] == old["story/content/chapters/chapter_1.md"]
    assert book.conversations[0].messages == [Message("user", "建议？")]
    assert book.conversations[0].draft == "继续" and book.conversations[0].quote == "渡口"
    assert not (tmp_path / FILENAME).exists()
    book.chapters[1] = "仅在新格式中修改"
    project.save(book)
    assert not project.legacy and ProjectFile.open(tmp_path)[1] == book
    data = (tmp_path / FILENAME).read_text(encoding="utf8")
    assert not any(term in data for term in ("must-not-copy", "old-only", "strict"))
    for rel, text in old.items():
        assert (tmp_path / rel).read_bytes() == text.encode()


def test_flat_legacy_and_short_story(tmp_path):
    (tmp_path / "parameters.txt").write_text("Genre: Sci-Fi\nModel: cli", encoding="utf8")
    folder = tmp_path / "story/content"
    folder.mkdir(parents=True)
    (folder / "prose_short_story_old.md").write_text("短篇正文", encoding="utf8")
    _, book = ProjectFile.open(tmp_path)
    assert book.parameters["genre"] == "科幻"
    assert book.chapters == {1: "短篇正文"}
    assert book.provider == "hosted-llm"


def test_legacy_plan_orders_across_acts_and_selects_the_matching_outline(tmp_path):
    files = {
        "structure/character_arcs.json": '{"goal": "找回父亲"}',
        "structure/faction_arcs.md": "封锁渡口",
        "structure/faction_arcs.json": '{"goal":"其他版本"}',
        "planning/chapter_outlines/chapter_outlines_6-act_structure_rising_action.md":
            "第 6 章 失踪\n大纲六",
        "planning/chapter_outlines/chapter_outlines_6-act_structure_first_climax.md":
            "幕说明\n第 10 章 到站\n大纲十\n第 11 章 出走\n大纲十一",
        "planning/detailed_scene_plans/scenes_6-act_structure_first_climax_ch11.md": "场景十一",
        "planning/detailed_scene_plans/scenes_6-act_structure_rising_action_ch6.md": "场景六",
        "planning/detailed_scene_plans/scenes_6-act_structure_rising_action_ch6.json": '"其他版本"',
        "planning/detailed_scene_plans/scenes_6-act_structure_first_climax_ch10.json":
            '[{"description": "石阶下积了水"}]',
        "planning/detailed_scene_plans/chapter_contract_ch10.json": '"旧契约"',
    }
    for rel, text in files.items():
        path = tmp_path / "story" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf8")
    _, book = ProjectFile.open(tmp_path)
    assert "找回父亲" in book.texts["structure"] and "封锁渡口" in book.texts["structure"]
    assert "其他版本" not in str(book.texts)
    scenes = book.texts["scenes"]
    assert scenes.index("场景六") < scenes.index("石阶下积了水") < scenes.index("场景十一")
    assert "旧契约" not in scenes
    six = chapter_plan(scenes, 6)
    assert "大纲六" in six and "场景六" in six and "幕说明" not in six
    assert six.count("【章节大纲") == 1
    ten = chapter_plan(scenes, 10)
    assert "幕说明" in ten and "到站" in ten and "石阶下积了水" in ten
    assert not any(text in ten for text in ("出走", "大纲六", "场景六", "场景十一"))
    assert ten.count("【章节大纲") == 1


def test_single_legacy_scene_keeps_its_chapter_number(tmp_path):
    folder = tmp_path / "story/planning/detailed_scene_plans"
    folder.mkdir(parents=True)
    (folder / "scenes_第12章.md").write_text("江岸相见", encoding="utf8")
    _, book = ProjectFile.open(tmp_path)
    assert "江岸相见" in chapter_plan(book.texts["scenes"], 12)
    with pytest.raises(ValueError, match="第 1 章"):
        chapter_plan(book.texts["scenes"], 1)
