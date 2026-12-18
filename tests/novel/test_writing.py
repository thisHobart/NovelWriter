"""六阶段间只传递作者明确保留的原文。"""
import pytest

from core.generation.novel import MATERIALS, STAGES, Conversation, Message, Novel
from core.generation.writing import (
    build_messages,
    discussion_messages,
    display_messages,
    generated_chapter_text,
)


@pytest.fixture
def book():
    value = Novel()
    value.parameters.update(idea="创意标记\n多行要求", novel_title="书名标记", genre="题材标记",
                            story_length="篇幅标记", theme="主题标记", tone="基调标记")
    value.texts.update({key: f"素材-{key}" for key in MATERIALS})
    value.chapters = {1: "开篇标记", 2: "第二章标记", 3: "本章标记", 4: "未来标记"}
    value.conversations[0].draft = "私下讨论"
    return value


@pytest.mark.parametrize("stage", [*MATERIALS, "chapters"])
def test_only_upstream_material_is_sent_in_full(book, stage):
    system, message = build_messages(book, stage, 3)
    assert system.role == "system" and message.role == "user"
    for value in book.parameters.values():
        assert value in message.content
    for i, key in enumerate(MATERIALS):
        required = stage == "chapters" or i < MATERIALS.index(stage)
        assert (book.texts[key] in message.content) is required
        if required:
            assert message.content.count(book.texts[key]) == 1
    assert "私下讨论" not in message.content and book.provider not in message.content
    assert "本章标记" not in message.content and "未来标记" not in message.content
    if stage == "chapters":
        assert message.content.index("开篇标记") < message.content.index("第二章标记")
        assert "只写第 3 章" in message.content
        assert "只输出纯文本" in message.content and "不要使用 Markdown" in message.content
    else:
        assert "开篇标记" not in message.content and "第二章标记" not in message.content
        assert "使用 Markdown 组织材料" in message.content
    assert STAGES[stage] in message.content


def test_parameters_are_manual_and_mandatory_material_is_checked_only_at_request(book):
    with pytest.raises(ValueError):
        build_messages(book, "parameters")
    with pytest.raises(ValueError, match="创作想法"):
        build_messages(Novel(), "world")
    book.texts["world"] = "\n"
    with pytest.raises(ValueError, match="世界设定"):
        build_messages(book, "characters")
    book.texts["world"] = "手动写入"
    assert "手动写入" in build_messages(book, "characters")[1].content
    book.chapters.pop(2)
    with pytest.raises(ValueError, match="第 2 章"):
        build_messages(book, "chapters", 3)
    assert "前文 ·" not in build_messages(book, "chapters", 1)[1].content
    with pytest.raises(ValueError, match="章号"):
        build_messages(book, "chapters", 0)


def test_author_edits_are_used_without_an_input_budget_or_rewriting_earlier_request(book):
    book.texts["world"] = "规则" * 60001 + "结束标记"
    before = build_messages(book, "structure")
    assert book.texts["world"] in display_messages(before)
    book.texts["world"] = "新规则"
    assert "结束标记" in before[1].content
    assert "新规则" in build_messages(book, "structure")[1].content
    assert book.texts["structure"] == "素材-structure"


def test_discussion_uses_whole_current_conversation_and_explicit_quote():
    turns = [Message("user", f"问题 {i}") for i in range(30)]
    session = Conversation(messages=turns, quote="场景规划\n原文🍃", draft="需要调整吗？")
    messages = discussion_messages(session)
    assert messages[0].role == "system" and messages[1:-1] == tuple(turns)
    assert session.quote in messages[-1].content and session.draft in messages[-1].content
    assert all(m.content in display_messages(messages) for m in messages)
    session.draft = " "
    with pytest.raises(ValueError, match="问题"):
        discussion_messages(session)


def test_selected_chapter_uses_its_outline_and_scenes_without_later_scenes(book):
    book.texts["scenes"] = (
        "全书说明：不写回忆。\n## 第 1 章 渡船\n上一章内容\n### 第2章：江岸\n第二章大纲\n"
        "第 3 章 入冬\n未来大纲\n【第 1 章场景】\n上一章场景\n【第 2 章场景】\n"
        "### 场景 1\n沈宁推车\n### 场景 2\n过江\n【第 3 章场景】\n未来场景"
    )
    actual = build_messages(book, "chapters", 2)[-1].content
    assert all(x in actual for x in ("全书说明", "第二章大纲", "沈宁推车", "过江", "开篇标记"))
    assert not any(x in actual for x in ("上一章内容", "上一章场景", "未来大纲", "未来场景"))
    with pytest.raises(ValueError, match="场景规划.*第 4 章"):
        build_messages(book, "chapters", 4)


def test_freeform_plan_is_preserved(book):
    book.texts["scenes"] = "序幕\n让人想起第 1 章的事。\n第一章里的人继续赶路。"
    assert book.texts["scenes"] in build_messages(book, "chapters", 2)[-1].content


def test_new_chapter_plain_text_preserves_indentation_dialogue_and_scene_breaks():
    prose = "第 1 章 渡口\n\n　　“票号 #17。”\n　　船离岸了。\n\n***\n\n  - 她没有回答。\n"
    assert generated_chapter_text(prose) == prose
    assert generated_chapter_text(
        "```markdown\n## **第 1 章 渡口**\n\n　　“票号 #17。”\n　　船离岸了。\n\n***\n\n  - 她没有回答。\n\n```\n"
    ) == prose
