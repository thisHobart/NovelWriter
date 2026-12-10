import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from agents.review.domain_review_agent import DomainReview, DomainReviewAgent, DomainReviewError
from agents.writing.chapter_writing_agent import ChapterWritingAgent
from core.generation import pending_review
from core.generation.chapter_acceptance import ChapterAcceptanceError, ValidationIssue, ValidationReport
from core.generation.chapter_generation_loop import ChapterGenerationLoop, ChapterLoopResult, QualityGateError
from core.generation.helper_fns import publish_chapter_with_acceptance
from core.generation.story_ledger import StoryLedgerManager, source_hash


def test_rejected_chapter_is_quarantined_and_previous_file_is_restored(tmp_path):
    final_path = tmp_path / "story" / "content" / "chapters" / "chapter_2.md"
    final_path.parent.mkdir(parents=True)
    final_path.write_text("旧的已验收正文", encoding="utf-8")

    def reject(_path):
        raise RuntimeError("验收失败")

    with pytest.raises(RuntimeError, match="验收失败"):
        publish_chapter_with_acceptance(
            str(tmp_path), 2, str(final_path), "新的冲突正文", reject
        )

    assert final_path.read_text(encoding="utf-8") == "旧的已验收正文"
    rejected = list(
        (tmp_path / "quality" / "chapter_transactions" / "chapter_2").glob(
            "*/rejected.md"
        )
    )
    assert len(rejected) == 1
    assert rejected[0].read_text(encoding="utf-8") == "新的冲突正文"


def test_previous_chapter_tail_requires_matching_acceptance_hash(tmp_path):
    previous = tmp_path / "story" / "content" / "chapters" / "chapter_1.md"
    previous.parent.mkdir(parents=True)
    previous.write_text("第一章已验收结尾", encoding="utf-8")

    loop = ChapterGenerationLoop(
        str(tmp_path),
        "hosted-llm",
        require_planning_contract=True,
    )
    loop.ledger.initialize({})
    ledger_path = tmp_path / "system" / "story_ledgers" / "suspense_ledger.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger["accepted_chapters"] = [
        {"chapter": 1, "content_hash": source_hash("第一章已验收结尾")}
    ]
    ledger_path.write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")

    assert "已验收结尾" in loop._load_previous_chapter_tail(2)
    previous.write_text("磁盘上被替换的未验收正文", encoding="utf-8")

    with pytest.raises(QualityGateError, match="与验收账本不一致"):
        loop._load_previous_chapter_tail(2)


PLAN = "### 场景 1：码头\n他等一封信。\n\n### 场景 2：小屋\n她拆开信封。"


@pytest.fixture
def review_loop(tmp_path):
    reviewer = Mock(spec=DomainReviewAgent)
    reviewer.build_chapter_contract.return_value = {"chapter": 1}
    reviewer.review_plan.return_value = DomainReview(stage="plan", passed=True)
    loop = ChapterGenerationLoop(str(tmp_path), "hosted-llm", reviewer=reviewer,
                                 max_plan_retries=0, max_scene_retries=1)
    return loop, reviewer


@pytest.mark.parametrize("failure", ["grade", "unavailable"])
def test_rejected_plan_still_produces_a_draft_using_the_existing_scenes(review_loop, failure):
    loop, reviewer = review_loop
    if failure == "unavailable":
        reviewer.review_plan.side_effect = DomainReviewError("评审结果缺少评分", stage="plan")
    else:
        reviewer.review_plan.return_value = DomainReview(stage="plan", passed=False)
    generate = Mock(side_effect=["他在码头等到天黑。", "她终于拆开湿漉漉的信封。"])
    with pytest.raises(QualityGateError) as blocked:
        loop.run(1, PLAN, {}, "", generate)
    assert blocked.value.partial_scenes == ["他在码头等到天黑。", "她终于拆开湿漉漉的信封。"]
    assert not Path(loop.ledger.chapter_contract_path(1)).exists()
    reviewer.review_scene.assert_not_called()
    assert generate.call_count == 2


@pytest.mark.parametrize("failure", ["rejected", "empty revision", "unavailable verdict"])
def test_scene_review_failure_keeps_the_original_prose_and_writes_remaining_scenes(review_loop, failure):
    loop, reviewer = review_loop
    if failure == "unavailable verdict":
        reviewer.review_scene.side_effect = DomainReviewError("评审结果缺少评分", stage="scene")
    else:
        reviewer.review_scene.return_value = DomainReview(stage="scene", passed=False)
        reviewer.revise_scene.return_value = "" if failure == "empty revision" else "他还在码头等信。"
    scenes = ["他在码头等到天黑。", "她终于拆开湿漉漉的信封。"]
    generate = Mock(side_effect=scenes)
    with pytest.raises(QualityGateError) as blocked:
        loop.run(1, PLAN, {}, "", generate)
    assert blocked.value.partial_scenes == scenes
    assert generate.call_args.kwargs["previous_scene_tail"] == scenes[0]
    reviewer.review_chapter.assert_not_called()
    agent = ChapterWritingAgent(loop.output_dir, model="hosted-llm")
    result = agent._quality_gate_result(1, blocked.value)
    assert not result.success
    assert "保底稿已保存" in result.messages[0]
    draft = pending_review.load(loop.output_dir, 1)
    assert draft.prose == "\n\n---\n\n".join(scenes)
    assert Path(draft.prose_path).read_text(encoding="utf-8") == draft.prose
    assert not (Path(loop.output_dir) / "story/content/chapters/chapter_1.md").exists()


def test_empty_regeneration_preserves_an_existing_fallback(tmp_path):
    pending_review.save_fallback(str(tmp_path), 1, message="未验收", scenes=["已经生成的正文。"])
    draft, _ = pending_review.save_fallback(str(tmp_path), 1, message="未返回原文", scenes=[])
    assert draft.prose == "已经生成的正文。"
    assert Path(draft.prose_path).is_file()


def test_acceptance_conflict_leaves_the_complete_prose_in_pending_review(tmp_path):
    StoryLedgerManager(str(tmp_path)).initialize()
    agent = ChapterWritingAgent(str(tmp_path), model="hosted-llm")
    draft = ChapterLoopResult(
        scenes=["被验收拦下的第一场。", "被验收拦下的第二场。"],
        contract={"chapter": 1}, base_revision=0, plan_content=PLAN, plan_revised=False,
        plan_review=DomainReview(stage="plan", passed=True), scene_reviews=[],
    )
    report = ValidationReport(
        stage="artifact_validation",
        issues=[ValidationIssue("continuity_conflict", "正文与前文冲突", repair_target="prose")],
    )
    result = agent._acceptance_conflict_result(1, ChapterAcceptanceError(report), result=draft)
    assert not result.success
    saved = pending_review.load(str(tmp_path), 1)
    assert saved.prose == draft.chapter_content
    assert Path(saved.prose_path).read_text(encoding="utf-8") == draft.chapter_content
