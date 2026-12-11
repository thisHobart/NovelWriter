"""Integration boundary tests for the framework-independent stage runner."""
from __future__ import annotations

import ast
import logging
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from core.generation import stage_pipeline
from core.generation.errors import GenerationPipelineError
from core.generation import lore_pipeline
from core.generation.lore_cast import validate_characters
from core.generation.lore_pipeline import LorePipeline
from core.generation.parameters import CREATION_KEYS, creation_parameters, requirements_block
from core.generation.scene_pipeline import ScenePipeline
from core.generation.short_story_pipeline import ShortStoryPipeline
from core.generation.stage_context import make_context
from core.generation.structure_pipeline import StructurePipeline
from core.gui.pages.novel.services import step_runner


def test_stage_pipeline_imports_without_tkinter():
    command = [
        sys.executable,
        "-c",
        (
            "import sys; import core.generation.stage_pipeline; "
            "assert 'tkinter' not in sys.modules; "
            "assert 'core.gui' not in sys.modules; "
            "assert not any(name.startswith('PySide6') for name in sys.modules); "
            "print('headless')"
        ),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "headless"


def test_saved_parameters_are_normalized_for_generation(tmp_path):
    system = tmp_path / "system"
    system.mkdir()
    (system / "parameters.txt").write_text(
        "Genre: Mystery\n"
        "Story Length: Novel (Standard)\n"
        "Story Structure: 6-Act Structure\n"
        "Backend: api\nModel: hosted-model\n",
        encoding="utf-8",
    )

    params = stage_pipeline.load_stage_parameters(str(tmp_path))

    assert params["Genre"] == "Mystery"
    assert params["genre"] == "Mystery"
    assert params["story_structure"] == "6-Act Structure"


@pytest.mark.parametrize("use_saved_parameters", [True, False])
def test_narrative_graph_seed_binds_project_genre(tmp_path, use_saved_parameters):
    from core.generation.story_ledger import StoryLedgerManager

    parameters = {"Genre": "推理悬疑"}
    if use_saved_parameters:
        path = tmp_path / "system" / "parameters.txt"
        path.parent.mkdir()
        path.write_text("Genre: 推理悬疑\n", encoding="utf-8")
        parameters = None
    path = tmp_path / "story" / "structure" / "structure_contract.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"sections": [{
        "section_index": 1,
        "threads_opened": [{"id": "PT001", "thread": "谁改了记录？"}],
    }]}), encoding="utf-8")

    assert stage_pipeline.seed_narrative_graph(str(tmp_path), parameters)["added"] == 1
    ledger = StoryLedgerManager(str(tmp_path))
    assert ledger.locked_profile().key == "detective_mystery"


def test_old_page_fields_never_reach_the_model(tmp_path):
    """以前页面写过的作者、性别比例、子题材附加设置留在旧文件里也不进作品要求。"""
    system = tmp_path / "system"
    system.mkdir()
    (system / "parameters.txt").write_text(
        "Genre: 都市悬疑\nNovel Title: 镜中囚徒\nAuthor Name: 小林\n"
        "Gender Generation Bias String: Mostly Male (25F/75M)\nFemale Percentage: 25\n"
        "Happy Ending: True\nProtagonist Type: Career Professional\nBackend: api\n",
        encoding="utf-8",
    )
    params = stage_pipeline.load_stage_parameters(str(tmp_path))

    assert set(creation_parameters(params)) <= set(CREATION_KEYS)
    block = requirements_block(params)
    assert "题材：都市悬疑" in block and "作品标题：镜中囚徒" in block
    for leaked in ("小林", "性别", "女性", "必须体现", "不得引入", "Career", "主角类型"):
        assert leaked not in block


def test_character_cards_have_no_gender_quota():
    cards = [
        {"name": name, "role": role, "gender": "男", "age": 30, "occupation": "检察官",
         "goal": "查清旧案", "flaw": "固执", "background": "在本地长大", "description": "瘦高"}
        for name, role in (("梁浩", "protagonist"), ("郑伟川", "antagonist"))
    ]
    assert not any("占比" in defect for defect in validate_characters(cards))
    cards[0]["gender"] = "未知"
    assert any("gender" in defect for defect in validate_characters(cards))


def test_character_example_names_are_placeholders_and_copying_them_is_rejected():
    from core.generation.lore_cast import _character_prompt
    prompt = _character_prompt({"genre": "科幻"}, 5, [])
    assert "梁浩" not in prompt and "郑娜敏" not in prompt
    assert "主角姓名" in prompt and "不能照抄" in prompt
    cards = [
        {"name": name, "role": role, "gender": "男", "age": 30, "occupation": "检察官",
         "goal": "查清旧案", "flaw": "固执", "background": "在本地长大", "description": "瘦高"}
        for name, role in (("主角姓名", "protagonist"), ("郑伟川", "antagonist"))
    ]
    assert any("占位词" in defect and "主角姓名" in defect for defect in validate_characters(cards))
    cards[0]["name"] = "林知远"
    assert not any("占位词" in defect for defect in validate_characters(cards))


def test_all_pipeline_objects_construct_without_a_ui(tmp_path):
    context = make_context(
        str(tmp_path), "test-model", {"genre": "Mystery", "story_length": "Novel"}
    )
    host = stage_pipeline.GenerationHost(context, logging.getLogger("test"))

    pipelines = [
        LorePipeline(host),
        StructurePipeline(host),
        ScenePipeline(host),
        ShortStoryPipeline(host),
    ]

    assert all(pipeline.app is host for pipeline in pipelines)


def test_ui_step_work_calls_headless_runner_and_forwards_progress(monkeypatch, tmp_path):
    calls = []

    def fake_run_stage(step, output_dir, model, parameters=None, report=None):
        calls.append((step, output_dir, model, parameters))
        report("管线进度", 0.5)
        return {"step": step, "generated_files": ["story/lore/generated_lore.md"]}

    monkeypatch.setattr(step_runner, "run_stage", fake_run_stage)
    progress = []
    result = step_runner.step_work("lore", str(tmp_path), "test-model")(
        lambda text, fraction: progress.append((text, fraction))
    )

    assert calls == [("lore", str(tmp_path), "test-model", None)]
    assert result["step"] == "lore"
    assert ("管线进度", 0.5) in progress


def test_ui_action_work_forwards_action_parameters_and_chapter(monkeypatch, tmp_path):
    calls = []

    def fake_run_action(
        step, action, output_dir, model, parameters=None, report=None,
        chapter_number=None, options=None,
    ):
        calls.append(
            (step, action, output_dir, model, parameters, chapter_number, options)
        )
        report("动作进度", 0.4)
        return {"step": step, "action": action}

    monkeypatch.setattr(step_runner, "run_stage_action", fake_run_action)
    progress = []
    result = step_runner.action_work(
        "chapters",
        "rewrite",
        str(tmp_path),
        "test-model",
        parameters={"num_characters": 7},
        chapter_number=3,
        options={"reason": "作者放行"},
    )(lambda text, fraction: progress.append((text, fraction)))

    assert calls == [(
        "chapters", "rewrite", str(tmp_path), "test-model",
        {"num_characters": 7}, 3, {"reason": "作者放行"},
    )]
    assert result == {"step": "chapters", "action": "rewrite"}
    assert ("动作进度", 0.4) in progress


def test_lore_action_merges_saved_parameters_with_ui_counts(monkeypatch, tmp_path):
    system = tmp_path / "system"
    system.mkdir()
    (system / "parameters.txt").write_text(
        "Genre: Mystery\nBackend: api\nModel: test-model\n",
        encoding="utf-8",
    )
    observed = {}

    def fake_generate(self, context):
        observed["genre"] = context.parameters["genre"]
        observed["count"] = context.get("num_factions")
        target = tmp_path / "story/lore/factions.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps([{"name": "测试势力"}]), encoding="utf-8")

    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)
    monkeypatch.setattr(LorePipeline, "_generate_factions", fake_generate)

    result = stage_pipeline.run_stage_action(
        "lore",
        "factions",
        str(tmp_path),
        parameters={"num_factions": 3},
    )

    assert observed == {"genre": "Mystery", "count": 3}
    assert result["action"] == "factions"
    assert result["generated_files"] == [os.path.join("story", "lore", "factions.json")]


def _project(tmp_path):
    system = tmp_path / "system"
    system.mkdir(exist_ok=True)
    (system / "parameters.txt").write_text(
        "Genre: Mystery\nBackend: api\nModel: test-model\n", encoding="utf-8"
    )
    return str(tmp_path)


def _pending(tmp_path, *, resumable=True, asks=True, verdict_unavailable=False):
    from core.generation import pending_review

    review = {
        "stage": "chapter",
        "passed": False,
        "pass_average": 3.2,
        "average_score": 2.8,
        "repair_instructions": ["把收据时间写清楚"] if asks else [],
    }
    record = pending_review.build(
        4,
        message="第 4 章仍未通过章节级质量检查",
        review={} if verdict_unavailable else review,
        prose="一场。\n\n二场。",
        stage=(
            pending_review.STAGE_CHAPTER if resumable else pending_review.STAGE_SCENE
        ),
        snapshot={"scenes": ["一场。", "二场。"]} if resumable else {},
        verdict_unavailable=verdict_unavailable,
    )
    pending_review.save(record, str(tmp_path))
    return record


def test_review_actions_need_a_record_to_act_on(monkeypatch, tmp_path):
    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)

    with pytest.raises(stage_pipeline.StageGenerationError, match="没有待复审记录"):
        stage_pipeline.run_stage_action(
            "chapters", "waive", _project(tmp_path), chapter_number=4
        )

    with pytest.raises(stage_pipeline.StageGenerationError, match="缺少章节编号"):
        stage_pipeline.run_stage_action("chapters", "revise", _project(tmp_path))


def test_a_half_written_draft_is_sent_back_to_a_rewrite(monkeypatch, tmp_path):
    """只写到一半的稿子没有完整章节，放行和定向重修都无从谈起。"""
    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)
    _pending(tmp_path, resumable=False)

    with pytest.raises(stage_pipeline.StageGenerationError, match="请重写本章"):
        stage_pipeline.run_stage_action(
            "chapters", "waive", _project(tmp_path), chapter_number=4
        )


def test_revising_without_a_single_checked_ask_is_refused(monkeypatch, tmp_path):
    """勾选框全被划掉时重修没有依据，比空跑一轮大模型早一步说清楚。"""
    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)
    _pending(tmp_path)

    with pytest.raises(stage_pipeline.StageGenerationError, match="没有勾选"):
        stage_pipeline.run_stage_action(
            "chapters",
            "revise",
            _project(tmp_path),
            chapter_number=4,
            options={"issue_ids": []},
        )


def test_a_verdictless_draft_may_be_sent_back_without_any_checked_ask(
    monkeypatch, tmp_path
):
    """评审自己没出过结论时没有清单可勾，这条路是重跑评审，不该被当成空重修拦下。"""
    from agents.writing import chapter_writing_agent as agent_module
    from agents.base.agent import AgentResult

    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)
    _pending(tmp_path, verdict_unavailable=True)
    seen = {}

    def fake_review(self, chapter_number, action, asks=None, reason=""):
        seen.update(action=action, asks=list(asks or []))
        target = tmp_path / "story/content/chapters/chapter_4.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("重跑评审后通过的正文", encoding="utf-8")
        return AgentResult(success=True, data={}, messages=["好了"], metrics={})

    monkeypatch.setattr(
        agent_module.ChapterWritingAgent, "review_pending_chapter", fake_review
    )
    monkeypatch.setattr(
        agent_module.ChapterWritingAgent, "__init__",
        lambda self, output_dir, **kwargs: setattr(self, "output_dir", output_dir),
    )

    stage_pipeline.run_stage_action(
        "chapters",
        "revise",
        _project(tmp_path),
        chapter_number=4,
        options={"issue_ids": []},
    )

    assert seen == {"action": "revise", "asks": []}


def test_review_actions_are_handed_to_the_writing_agent(monkeypatch, tmp_path):
    """复审动作必须交给写作 agent：只有它带得起整章重生成要用的上下文。"""
    from agents.writing import chapter_writing_agent as agent_module
    from agents.base.agent import AgentResult

    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)
    record = _pending(tmp_path)
    seen = {}

    def fake_review(self, chapter_number, action, asks=None, reason=""):
        seen.update(
            chapter=chapter_number, action=action, asks=list(asks or []), reason=reason
        )
        target = tmp_path / "story/content/chapters/chapter_4.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("放行后的正文", encoding="utf-8")
        return AgentResult(success=True, data={}, messages=["好了"], metrics={})

    monkeypatch.setattr(
        agent_module.ChapterWritingAgent, "review_pending_chapter", fake_review
    )
    monkeypatch.setattr(
        agent_module.ChapterWritingAgent, "__init__",
        lambda self, output_dir, **kwargs: setattr(self, "output_dir", output_dir),
    )

    result = stage_pipeline.run_stage_action(
        "chapters",
        "waive",
        _project(tmp_path),
        chapter_number=4,
        options={"reason": "开篇节奏我认了"},
    )

    assert seen == {
        "chapter": 4, "action": "waive", "asks": [], "reason": "开篇节奏我认了",
    }
    assert result["action"] == "waive"
    assert result["generated_files"]

    stage_pipeline.run_stage_action(
        "chapters",
        "revise",
        _project(tmp_path),
        chapter_number=4,
        options={"issue_ids": [record.issues[0].id]},
    )
    assert seen["action"] == "revise"
    assert seen["asks"] == ["把收据时间写清楚"]


def test_a_failed_review_action_surfaces_the_reason(monkeypatch, tmp_path):
    from agents.writing import chapter_writing_agent as agent_module
    from agents.base.agent import AgentResult

    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)
    _pending(tmp_path)
    monkeypatch.setattr(
        agent_module.ChapterWritingAgent, "__init__",
        lambda self, output_dir, **kwargs: setattr(self, "output_dir", output_dir),
    )
    monkeypatch.setattr(
        agent_module.ChapterWritingAgent,
        "review_pending_chapter",
        lambda self, *args, **kwargs: AgentResult(
            success=False, data={}, metrics={},
            messages=["第 4 章重修后仍未通过质量检查；1 处硬伤，仍待复审"],
        ),
    )

    with pytest.raises(stage_pipeline.StageGenerationError, match="仍待复审"):
        stage_pipeline.run_stage_action(
            "chapters", "waive", _project(tmp_path), chapter_number=4
        )


def test_pipeline_error_message_is_not_swallowed_or_rewritten():
    with pytest.raises(GenerationPipelineError) as exc_info:
        lore_pipeline.show_error("世界观生成失败", "模型返回内容为空")

    assert str(exc_info.value) == "世界观生成失败：模型返回内容为空"


def test_stage_entry_methods_have_no_terminal_catch_all_wrapper():
    targets = {
        "core/generation/lore_pipeline.py": {
            "_generate_factions", "_generate_characters",
            "_generate_lore", "_suggest_titles", "_main_character_enhancement",
        },
        "core/generation/structure_pipeline.py": {
            "_generate_arcs", "_generate_faction_arcs", "_add_planets_to_arcs",
            "improve_structure", "_outline_short_story_plot",
        },
        "core/generation/scene_pipeline.py": {
            "_generate_chapter_outline", "_plan_long_form_scenes",
            "_plan_short_story_scenes",
        },
        "core/generation/short_story_pipeline.py": {"_write_short_story_prose"},
    }
    for filename, method_names in targets.items():
        tree = ast.parse(Path(filename).read_text(encoding="utf-8"))
        methods = {
            node.name: node
            for class_node in tree.body
            if isinstance(class_node, ast.ClassDef)
            for node in class_node.body
            if isinstance(node, ast.FunctionDef) and node.name in method_names
        }
        assert methods.keys() == method_names
        for method in methods.values():
            terminal = method.body[-1]
            if not isinstance(terminal, ast.Try):
                continue
            broad = [
                handler for handler in terminal.handlers
                if handler.type is None
                or isinstance(handler.type, ast.Name)
                and handler.type.id in {"Exception", "BaseException"}
            ]
            assert not broad, f"{filename}:{method.name} still swallows all exceptions"


def test_full_workflow_runs_all_headless_stages_in_order(monkeypatch, tmp_path):
    seen = []
    from core.gui.pages.novel import params_store
    params_store.save(str(tmp_path), {"genre": "Sci-Fi"})

    def fake_run_stage(step, output_dir, model, parameters=None, report=None):
        seen.append(step)
        report(f"{step}-done", 1.0)
        return {"step": step}

    monkeypatch.setattr(step_runner, "run_stage", fake_run_stage)
    step_runner.full_workflow_work(str(tmp_path))(
        lambda _text, _fraction: None
    )

    assert seen == ["lore", "structure", "scenes", "chapters"]


def _fake_lore_steps(monkeypatch, ran, draft_kinds=(), problem_kinds=(), problem_reason="attempt_limit"):
    """把世界设定的几步换成只写收据的假步骤；draft_kinds 里的那几步只留草稿，
    problem_kinds 里的那几步已保存但仍有问题（自动修到 problem_reason 为止）。"""
    import time
    from uuid import uuid4
    from core.generation.lore_pipeline import LorePipeline
    from core.generation.lore_run import save_receipt

    def step(kind, name):
        def run(self, context, *args):
            ran.append(name)
            draft = name in draft_kinds
            problem = name in problem_kinds
            record = {"id": uuid4().hex, "kind": kind,
                      "status": "draft" if draft else "needs_changes" if problem else "complete",
                      "disposition": "draft" if draft else "current", "candidate": "x",
                      "issues": ["势力数量不对"] if problem else [], "files": [], "calls": 1,
                      "created_at": time.time(), **({"exit_reason": problem_reason} if problem else {})}
            save_receipt(context.output_dir, record)
            context.extras.setdefault("lore_results", []).append(record)
        return run

    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_args: None)
    for method, kind, name in (("_generate_factions", "factions", "factions"),
                               ("_generate_characters", "characters", "characters"),
                               ("_generate_lore", "world", "lore"),
                               ("_main_character_enhancement", "background", "enhance"),
                               ("_suggest_titles", "titles", "titles"),
                               ("_repair_result", "characters", "repair")):
        monkeypatch.setattr(LorePipeline, method, step(kind, name))


def test_full_lore_run_remembers_what_is_left_and_continues_after_repair(monkeypatch, tmp_path):
    from core.generation.lore_run import list_receipts
    ran = []
    _fake_lore_steps(monkeypatch, ran, draft_kinds={"characters"})
    project = _project(tmp_path)
    stage_pipeline.run_stage_action("lore", "full", project)
    assert ran == ["factions", "characters"]                 # 停在读不出来的人物
    draft = next(r for r in list_receipts(project) if r["disposition"] == "draft")
    assert draft["remaining"] == ["lore", "enhance", "titles"]

    ran.clear()
    _fake_lore_steps(monkeypatch, ran)                       # 这次修好了
    stage_pipeline.run_stage_action("lore", "repair", project,
                                    options={"receipt_id": draft["id"], "continue": True})
    assert ran == ["repair", "lore", "enhance", "titles"]


def test_faction_repair_continues_with_character_background_generation(monkeypatch, tmp_path):
    from core.generation.lore_run import save_receipt

    project = _project(tmp_path)
    characters = tmp_path / "story" / "lore" / "characters.json"
    characters.parent.mkdir(parents=True)
    characters.write_text(
        json.dumps({"characters": [{"name": "沈宁", "role": "protagonist"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    stopped = {
        "id": "fac001", "kind": "factions", "subject": None,
        "status": "unchecked", "disposition": "draft", "candidate": "势力草稿",
        "remaining": ["enhance"], "calls": 1,
    }
    save_receipt(project, stopped)

    def repair_factions(self, context):
        assert context.extras["lore_repair"]["current_content"] == "势力草稿"
        context.extras.setdefault("lore_results", []).append({
            **stopped, "status": "complete", "disposition": "current",
        })

    def send_background(prompt, model):
        assert "沈宁" in prompt
        return "沈宁在白螺里长大。"

    monkeypatch.setattr(stage_pipeline, "set_backend", lambda *_: None)
    monkeypatch.setattr(LorePipeline, "_generate_factions", repair_factions)
    monkeypatch.setattr(LorePipeline, "_guard", lambda *_, **__: None)
    monkeypatch.setattr(lore_pipeline.ComplianceReview, "__call__", lambda *_, **__: None)
    monkeypatch.setattr(lore_pipeline, "send_prompt", send_background)

    result = stage_pipeline.run_stage_action(
        "lore", "repair", project, options={"receipt_id": stopped["id"], "continue": True},
    )

    path = "story/lore/background_protagonist_沈宁.md"
    assert path in result["generated_files"]
    assert (tmp_path / path).read_text(encoding="utf-8") == "沈宁在白螺里长大。"


def test_repair_that_still_fails_keeps_the_remaining_steps(monkeypatch, tmp_path):
    from core.generation.lore_run import list_receipts
    ran = []
    _fake_lore_steps(monkeypatch, ran, draft_kinds={"characters"})
    project = _project(tmp_path)
    stage_pipeline.run_stage_action("lore", "full", project)
    draft = next(r for r in list_receipts(project) if r["disposition"] == "draft")

    ran.clear()
    _fake_lore_steps(monkeypatch, ran, draft_kinds={"repair"})
    stage_pipeline.run_stage_action("lore", "repair", project,
                                    options={"receipt_id": draft["id"], "continue": True})
    assert ran == ["repair"]
    newest = max(list_receipts(project), key=lambda r: r["created_at"])
    assert newest["remaining"] == ["lore", "enhance", "titles"]


def test_full_lore_run_stops_where_factions_still_have_problems(monkeypatch, tmp_path):
    from core.generation.lore_run import list_receipts
    ran = []
    _fake_lore_steps(monkeypatch, ran, problem_kinds={"factions"})
    project = _project(tmp_path)
    result = stage_pipeline.run_stage_action("lore", "full", project)
    assert ran == ["factions"]                               # 人物、世界观不按有问题的势力写
    assert result["stopped"] is True
    stopped = next(r for r in list_receipts(project) if r["kind"] == "factions")
    assert stopped["remaining"] == ["characters", "lore", "enhance", "titles"]
    assert any("整段生成先停在这里" in warning for warning in result["parameter_warnings"])


@pytest.mark.parametrize("kinds, reason", [({"enhance"}, "attempt_limit"),   # 人物背景后面没有依赖
                                           ({"factions"}, "checked")])        # 检查通过、只留了提示
def test_other_problems_do_not_stop_the_full_lore_run(monkeypatch, tmp_path, kinds, reason):
    ran = []
    _fake_lore_steps(monkeypatch, ran, problem_kinds=kinds, problem_reason=reason)
    result = stage_pipeline.run_stage_action("lore", "full", _project(tmp_path))
    assert ran == ["factions", "characters", "lore", "enhance", "titles"]
    assert result["stopped"] is False


def test_repair_that_still_has_problems_keeps_the_remaining_steps(monkeypatch, tmp_path):
    from core.generation.lore_run import list_receipts
    ran = []
    _fake_lore_steps(monkeypatch, ran, problem_kinds={"characters"})
    project = _project(tmp_path)
    stage_pipeline.run_stage_action("lore", "full", project)
    stopped = next(r for r in list_receipts(project) if r["kind"] == "characters")

    ran.clear()
    _fake_lore_steps(monkeypatch, ran, problem_kinds={"repair"})
    result = stage_pipeline.run_stage_action("lore", "repair", project,
                                             options={"receipt_id": stopped["id"], "continue": True})
    assert ran == ["repair"]
    assert result["stopped"] is True
    newest = max(list_receipts(project), key=lambda r: r["created_at"])
    assert newest["remaining"] == ["lore", "enhance", "titles"]


def test_using_the_stopped_result_as_is_runs_the_rest_and_clears_it(monkeypatch, tmp_path):
    from core.generation.lore_repository import generation_label
    from core.generation.lore_run import list_receipts, needs_attention
    ran = []
    _fake_lore_steps(monkeypatch, ran, problem_kinds={"factions"})
    project = _project(tmp_path)
    stage_pipeline.run_stage_action("lore", "full", project)
    stopped = next(r for r in list_receipts(project) if r["kind"] == "factions")

    ran.clear()
    _fake_lore_steps(monkeypatch, ran)
    options = {"steps": stopped["remaining"], "accept": stopped["id"]}
    stage_pipeline.run_stage_action("lore", "continue", project, options=options)
    assert ran == ["characters", "lore", "enhance", "titles"]
    accepted = next(r for r in list_receipts(project) if r["id"] == stopped["id"])
    assert accepted["accepted"] is True and accepted["remaining"] == []
    assert accepted["issues"] == ["势力数量不对"]                # 问题照旧记着，只是不再算要处理
    assert not needs_attention(project, accepted)
    assert generation_label({"action": "continue", "options": options}) == "就用现在的，继续生成"


def test_full_workflow_stops_after_a_world_setting_that_stopped_half_way(monkeypatch, tmp_path):
    seen = []
    from core.gui.pages.novel import params_store
    params_store.save(str(tmp_path), {"genre": "Sci-Fi"})

    def fake_run_stage(step, output_dir, model, parameters=None, report=None):
        seen.append(step)
        return {"step": step, "status": "needs_changes", "stopped": step == "lore"}

    monkeypatch.setattr(step_runner, "run_stage", fake_run_stage)
    step_runner.full_workflow_work(str(tmp_path))(lambda _text, _fraction: None)
    assert seen == ["lore"]                                  # 故事结构不拿缺了的世界设定开跑


def test_plain_repair_does_not_run_later_steps(monkeypatch, tmp_path):
    from core.generation.lore_run import list_receipts
    ran = []
    _fake_lore_steps(monkeypatch, ran, draft_kinds={"characters"})
    project = _project(tmp_path)
    stage_pipeline.run_stage_action("lore", "full", project)
    draft = next(r for r in list_receipts(project) if r["disposition"] == "draft")
    ran.clear()
    _fake_lore_steps(monkeypatch, ran)
    stage_pipeline.run_stage_action("lore", "repair", project, options={"receipt_id": draft["id"]})
    assert ran == ["repair"]


def test_continue_runs_only_the_given_lore_steps_in_order(monkeypatch, tmp_path):
    ran = []
    _fake_lore_steps(monkeypatch, ran)
    project = _project(tmp_path)
    stage_pipeline.run_stage_action("lore", "continue", project, options={"steps": ["enhance", "lore"]})
    assert ran == ["lore", "enhance"]
    with pytest.raises(ValueError):
        stage_pipeline.run_stage_action("lore", "continue", project, options={"steps": ["nonsense"]})
