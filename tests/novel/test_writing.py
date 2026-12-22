"""六阶段间只传递作者明确保留的原文。"""
import pytest

from core.generation.novel import DEFAULT_PROSE_STYLE, MATERIALS, STAGES, Novel
from core.generation.writing import (
    CHARACTER_DESIGN_INSTRUCTION,
    DIRECT_CONTENT_RULES,
    SCENE_PLANNING_INSTRUCTION,
    STORY_STRUCTURE_INSTRUCTION,
    WORLD_SETTING_INSTRUCTION,
    build_messages,
    build_idea_messages,
    chapter_plan,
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
        assert "使用 Markdown 格式输出" in message.content
    assert STAGES[stage] in message.content


def test_world_prompt_is_story_driven_and_shared_expression_rules_apply(book):
    message = build_messages(book, "world")[1].content
    assert WORLD_SETTING_INSTRUCTION in message
    assert all(term in message for term in ("故事前提", "表层日常秩序", "关键限制", "冲突来源", "故事用途"))
    assert "法律条款" in message
    assert DIRECT_CONTENT_RULES not in message


@pytest.mark.parametrize(("stage", "instruction", "terms"), [
    ("characters", CHARACTER_DESIGN_INSTRUCTION, ("具体姓名", "表里反差", "说话口吻", "目标", "阻力", "关键关系", "代价", "禁止复述世界设定原文")),
    ("structure", STORY_STRUCTURE_INSTRUCTION, ("因果链", "关键选择", "中段转折", "结局后果", "禁止把世界设定的限制条款和人物背景再复述一遍")),
    ("scenes", SCENE_PLANNING_INSTRUCTION, ("表面事件", "暗线推进", "场景目标", "当前阻力", "转折", "下一场")),
])
def test_design_stage_prompts_have_distinct_story_contracts(book, stage, instruction, terms):
    message = build_messages(book, stage)[1].content
    assert instruction in message
    assert all(term in message for term in terms)
    assert DIRECT_CONTENT_RULES not in message


def test_chapter_prompt_allows_literary_details_and_forbids_reciting_settings(book):
    message = build_messages(book, "chapters", 1)[1].content
    assert "合理生活细节" in message
    assert "严禁让人物直接念出大纲、规则条款或设定术语" in message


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


def test_idea_messages_are_structured_and_do_not_invent_details(book):
    messages = build_idea_messages(book.parameters)
    assert messages[0].role == "system"
    assert all(section in messages[1].content for section in (
        "核心定位与基调", "舞台与设定支点", "核心人物与张力", "主线方向与收束", "内容说明",
    ))
    assert "留待后续阶段展开" in messages[1].content


def test_prose_style_is_only_for_chapter_generation(book):
    from copy import deepcopy

    from core.generation.discussion_context import DiscussionSnapshot, build_context

    assert [line.partition(" · ")[0] for line in DEFAULT_PROSE_STYLE.splitlines()] == [
        "语言风格", "句式结构", "描写方式", "情绪表达", "对话风格",
        "叙述节奏", "修辞偏好", "段落习惯", "禁用表达", "AI 痕迹控制",
    ]
    saved = deepcopy(book)
    original = build_messages(book, "chapters", 3)[1].content
    assert original.count(DEFAULT_PROSE_STYLE) == 1
    book.prose_style = "文风测试标记\n对白简短，留出沉默。"
    assert book.affected_by_edits(saved) == ["正文创作"]
    for stage in MATERIALS:
        assert build_messages(book, stage) == build_messages(saved, stage)
        assert DEFAULT_PROSE_STYLE not in build_messages(book, stage)[1].content
    snapshot = DiscussionSnapshot.copy(book, saved, "parameters", None)
    assert not snapshot.document("parameters").unsaved
    for tools in (True, False):
        context = build_context(snapshot, book.conversations[0], allow_tools=tools)
        assert "文风测试标记" not in display_messages(context.messages)
    message = build_messages(book, "chapters", 3)[1].content
    assert message.count(book.prose_style) == 1 and DEFAULT_PROSE_STYLE not in message
    assert message.index("第二章标记") < message.index(book.prose_style) < message.index("只写第 3 章")
    book.prose_style = "  \n"
    assert "正文文笔风格" not in build_messages(book, "chapters", 3)[1].content


def test_author_edits_are_used_without_an_input_budget_or_rewriting_earlier_request(book):
    book.texts["world"] = "规则" * 60001 + "结束标记"
    before = build_messages(book, "structure")
    assert book.texts["world"] in display_messages(before)
    book.texts["world"] = "新规则"
    assert "结束标记" in before[1].content
    assert "新规则" in build_messages(book, "structure")[1].content
    assert book.texts["structure"] == "素材-structure"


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


def test_mixed_outline_and_scene_groups_keep_public_notes_for_selected_chapter():
    text = (
        "全书说明：不写回忆。\n## 第 1 章 旧票\n第 1 章事件。\n【第 1 章场景】\n核对旧票。\n"
        "## 第 2 章 潮痕\n第 2 章事件。\n【第 2 章场景】\n确认潮汐。\n"
        "## 第 3 章 离岸\n第 3 章后续。\n【第 3 章场景】\n独自离岸。"
    )
    actual = chapter_plan(text, 2)
    assert "全书说明：不写回忆。" in actual
    assert all(value in actual for value in ("第 2 章 潮痕", "第 2 章事件。", "确认潮汐。"))
    assert all(value not in actual for value in ("旧票", "第 1 章事件。", "离岸", "第 3 章后续。"))


def test_freeform_plan_is_preserved(book):
    book.texts["scenes"] = "序幕\n让人想起第 1 章的事。\n第一章里的人继续赶路。"
    assert book.texts["scenes"] in build_messages(book, "chapters", 2)[-1].content


def test_new_chapter_plain_text_preserves_indentation_dialogue_and_scene_breaks():
    prose = "第 1 章 渡口\n\n　　“票号 #17。”\n　　船离岸了。\n\n***\n\n  - 她没有回答。\n"
    assert generated_chapter_text(prose) == prose
    assert generated_chapter_text(
        "```markdown\n## **第 1 章 渡口**\n\n　　“票号 #17。”\n　　船离岸了。\n\n***\n\n  - 她没有回答。\n\n```\n"
    ) == prose
