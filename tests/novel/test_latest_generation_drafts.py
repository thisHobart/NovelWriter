import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.generation import scene_pipeline
from core.generation.latest_draft import read_drafts
from core.generation.lore_run import list_receipts
from core.generation.parameter_compliance import ComplianceReview
from core.generation.planning_contract import PlanningContractError
from core.generation.stage_context import make_context


def test_scene_retries_keep_last_nonempty_response_and_list_validation_problem(tmp_path, monkeypatch):
    pipeline = scene_pipeline.ScenePipeline(SimpleNamespace(
        get_output_dir=lambda: str(tmp_path), logger=logging.getLogger(__name__),
    ))
    pipeline.planning_retry_limit = 1
    model = Mock(side_effect=["梁浩走进档案室。", ""])
    monkeypatch.setattr(scene_pipeline, "send_prompt", model)
    monkeypatch.setattr(pipeline, "_validate_planning_draft", lambda *args: (
        None, [PlanningContractError("第 1 章场景 2 缺少标题")],
    ))

    with pytest.raises(PlanningContractError):
        pipeline._generate_valid_scene_response("prompt", "model", 1, "", {}, output_dir=str(tmp_path))

    [draft] = read_drafts(tmp_path, "scenes").values()
    assert draft.text == "梁浩走进档案室。"
    assert "第 1 章场景 2 缺少标题" in draft.error
    assert "大模型没有返回场景规划" in draft.error

    error = RuntimeError("Error code: 429\nRate limit reached")
    model.side_effect = error
    with pytest.raises(RuntimeError) as failure:
        pipeline._generate_valid_scene_response("prompt", "model", 1, "", {}, output_dir=str(tmp_path))
    assert failure.value is error
    [draft] = read_drafts(tmp_path, "scenes").values()
    assert draft.text == ""
    assert draft.error == str(error)


def test_lore_repeat_replaces_the_previous_generation_receipt(tmp_path):
    def generate(send):
        context = make_context(str(tmp_path), "test-model", {})
        review = ComplianceReview(context, "factions", send)
        review.run("prompt", str, str)

    generate(lambda _: "旧势力设定")
    error = RuntimeError("Error code: 401\nInvalid API key")
    with pytest.raises(RuntimeError) as failure:
        generate(Mock(side_effect=error))

    assert failure.value is error
    [receipt] = list_receipts(tmp_path)
    assert receipt["candidate"] == ""
    assert receipt["issues"] == [str(error)]
