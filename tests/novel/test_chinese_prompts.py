"""用户打开旧作品时，提示词里的结构和设定来源仍使用中文。"""
from core.config.story_options import act_file_stem, act_for_file
from core.generation.novel_store import ProjectFile
from core.generation.writing import build_messages
from core.localization import structure_file_label


def test_old_material_names_in_the_request_do_not_expose_paths(tmp_path):
    lore = tmp_path / "story/lore"
    lore.mkdir(parents=True)
    (tmp_path / "parameters.txt").write_text("Novel Title: 渡口", encoding="utf8")
    (lore / "generated_lore.md").write_text("白螺里。", encoding="utf8")
    (lore / "characters.json").write_text('[{"name":"沈宁","role":"protagonist"}]', encoding="utf8")
    (lore / "factions.json").write_text('[{"name":"住建局"}]', encoding="utf8")
    (lore / "background_protagonist_沈宁.md").write_text("沈宁的背景", encoding="utf8")
    _, book = ProjectFile.open(tmp_path)
    prompt = build_messages(book, "structure")[1].content
    assert all(x in prompt for x in ("世界观正文", "人物资料", "势力资料", "人物背景 · 主角 · 沈宁"))
    assert not any(x in prompt for x in ("story/lore", "protagonist", str(tmp_path)))


def test_structure_files_are_named_by_act_in_chinese():
    assert structure_file_label("story/structure/6-act_structure_first_climax.md") == "故事结构 · 第一次高潮"
    assert structure_file_label(
        "story/planning/chapter_outlines/chapter_outlines_6-act_structure_resolution.md") == "章节大纲 · 结局"
    assert structure_file_label("story/structure/3-act_structure_act_1_setup.md") == "故事结构 · 铺垫"
    assert structure_file_label("story/structure/faction_arcs.md") == "势力弧光"


def test_legacy_act_file_names():
    # 保持旧作者保存时的命名规则。
    assert act_file_stem("6-Act Structure", "Solution Finding") == "6-act_structure_solution_finding"
    assert act_file_stem("Episodic Structure", "Episode 3: Midpoint/Turning Point") == \
        "episodic_structure_episode_3_midpoint_turning_point"
    assert act_for_file("6-ACT_STRUCTURE_RESOLUTION") == (5, "Resolution")
    assert act_for_file("character_arcs") is None
