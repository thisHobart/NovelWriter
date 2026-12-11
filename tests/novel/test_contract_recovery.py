import json
import logging

import pytest

from core.evaluation.fixed_story_quality import run_fixed_story_quality
from core.generation import scene_pipeline
from core.generation.design_contract import DesignContractError, validate_lore_contract
from core.generation.stage_context import make_context
from core.generation.stage_pipeline import GenerationHost
from core.generation.story_ledger import StoryLedgerManager
from core.generation.workflow_status import BLOCKED, COMPLETE, assess_workflow


@pytest.mark.parametrize("field", ["era", "technology_level"])
@pytest.mark.parametrize("value", [None, "  ", []])
def test_lore_contract_requires_text_for_world_fields(field, value):
    contract = {
        "era": "当代",
        "technology_level": "现有潜水和水文监测技术",
        "canonical_characters": [
            {"id": "CH001", "name": "叶宁"},
            {"id": "CH002", "name": "顾桥"},
        ],
    }
    assert validate_lore_contract(contract)[field] == contract[field]
    contract[field] = value

    with pytest.raises(DesignContractError, match=field) as raised:
        validate_lore_contract(contract)

    assert raised.value.code == "missing_field"


@pytest.mark.parametrize("first_reply", ["[]", "null", '"text"'])
def test_legacy_continuity_retries_json_that_is_not_an_object(tmp_path, monkeypatch, first_reply):
    plan = tmp_path / "story" / "planning" / "scenes_ch2.md"
    plan.parent.mkdir(parents=True)
    plan_text = "沈宁站在楼梯口，决定把信送还失主。"
    plan.write_text(plan_text, encoding="utf-8")
    manager = StoryLedgerManager(str(tmp_path))
    manager.save_contract(
        2, {"chapter": 2, "origin": "scene_planning", "core_question": "如何找到失主？"}, plan_text
    )
    continuity = {
        "picks_up_from": "沈宁刚在楼梯的转角捡起一封信",
        "time_gap": "紧接上一章结尾",
        "opening_positions": [{"character": "沈宁", "location": "楼梯口"}],
    }
    expected = {"chapter_function": "advance", "continuity": continuity}
    replies = iter((first_reply, json.dumps(expected, ensure_ascii=False)))
    prompts = []

    def respond(prompt, model):
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(scene_pipeline, "send_prompt", respond)
    context = make_context(str(tmp_path), "deepseek", {})
    pipeline = scene_pipeline.ScenePipeline(GenerationHost(context, logging.getLogger(__name__)))

    assert pipeline.backfill_chapter_continuity(str(tmp_path), 2, "deepseek", {})
    assert len(prompts) == 2
    assert "章节衔接必须返回一个合法的 JSON 对象" in prompts[1]
    restored = manager.load_contract(2, plan_text)
    assert restored["continuity"] == continuity
    assert restored["chapter_function"] == "advance"
    assert restored["core_question"] == "如何找到失主？"
    assert plan.read_text(encoding="utf-8") == plan_text


def test_workflow_reports_a_legacy_thread_deadline_and_keeps_finished_chapters(tmp_path):
    contract_path = tmp_path / "story" / "structure" / "structure_contract.json"
    contract_path.parent.mkdir(parents=True)
    contract_path.write_text(
        json.dumps(
            {"sections": [{
                "section_index": 1,
                "total_sections": 1,
                "threads_opened": [{"id": "PT001", "thread": "谁放回了信？", "deadline_chapter": 1}],
            }]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    chapter = tmp_path / "story" / "content" / "chapters" / "chapter_1.md"
    chapter.parent.mkdir(parents=True)
    chapter.write_text("信在楼梯口。", encoding="utf-8")

    status = assess_workflow(str(tmp_path))

    assert status["structure"].state == BLOCKED
    assert "must_close_by_section" in status["structure"].detail
    assert status["chapters"].state == COMPLETE
    assert chapter.read_text(encoding="utf-8") == "信在楼梯口。"


def test_fixed_quality_run_reopens_with_completed_structure_and_scenes(tmp_path, caplog):
    report = run_fixed_story_quality(tmp_path)

    assert report["accepted_chapters"] == [1, 2, 3]
    assert report["ledger_revision"] == 3
    assert report["retry_count"] == 1
    assert "continuity context unavailable" not in caplog.text
    assert all(stage.is_complete for stage in assess_workflow(str(tmp_path)).values())
