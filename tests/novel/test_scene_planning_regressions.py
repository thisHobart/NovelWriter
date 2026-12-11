import json
import logging

from core.generation import scene_pipeline
from core.generation.planning_contract import CONTRACT_END, CONTRACT_START
from core.generation.scene_pipeline import SCENE_PLAN_SAVED_PREFIX, ScenePipeline
from core.generation.stage_context import make_context
from core.generation.stage_pipeline import GenerationHost
from core.generation.story_ledger import StoryLedgerManager


SCENE = "### 场景 1：码头\n沈宁在码头接过一封信。"


def _reply(chapter, **fields):
    contract = {
        "chapter": chapter,
        "chapter_function": "advance",
        "core_question": "谁寄的信",
        "continuity": {
            "picks_up_from": "沈宁刚从保管室取出旧钥匙",
            "time_gap": "五分钟后",
            "opening_positions": [{"character": "沈宁", "location": "码头"}],
        },
        "scene_boundaries": [{"scene_number": 1, "end_state": "沈宁接过信"}],
    }
    contract.update(fields)
    return f"{SCENE}\n\n{CONTRACT_START}\n{json.dumps(contract, ensure_ascii=False)}\n{CONTRACT_END}"


def _pipeline(path, report=None):
    context = make_context(str(path), "fake", report=report)
    return ScenePipeline(GenerationHost(context, logging.getLogger(__name__))), context


def test_null_via_node_ids_enters_scene_repair(tmp_path, monkeypatch):
    prompts = []
    drafts = iter([
        _reply(1, plot_thread_updates=[{"id": "PT001", "action": "advance", "via_node_ids": None}]),
        _reply(1),
    ])

    def send(prompt, **kwargs):
        prompts.append(prompt)
        return next(drafts)

    monkeypatch.setattr(scene_pipeline, "send_prompt", send)
    pipeline, context = _pipeline(tmp_path)
    pipeline._generate_valid_scene_response("规划", "fake", 1, "", {}, output_dir=context.output_dir)
    assert len(prompts) == 2
    assert "via_node_ids 必须是节点 ID 字符串数组" in prompts[1]


def test_scene_repairs_use_local_checks_and_reuse_batched_identity_answers(tmp_path, monkeypatch):
    StoryLedgerManager(str(tmp_path)).save_contract(
        1, {"chapter": 1, "origin": "scene_planning",
            "facts_added": [{"id": "F001", "fact": "保管室钥匙", "value": "黄铜"}]},
        SCENE,
    )
    facts = [
        {"id": "F002", "fact": "旧钥匙材质", "value": "黄铜"},
        {"id": "F003", "fact": "值班时间", "value": "下午三点"},
    ]
    drafts = iter([
        _reply(2, facts_added=facts, scene_boundaries=[]),
        _reply(2, facts_added=facts, facts_confirmed=[{"id": "F004", "fact": "无关记录"}]),
        _reply(2, facts_added=facts),
    ])
    calls = []

    def send(prompt, **kwargs):
        if prompt.startswith("你只负责判断小说规划记录的语义身份"):
            queries = json.loads(prompt.split("\n\n")[1])
            assert [item["record"]["id"] for item in queries] == ["F002", "F003", "F004"]
            calls.append("识别")
            return json.dumps({"decisions": [
                {"query": 3, "relation": "different", "similarity": 0.05},
                {"query": 1, "relation": "same", "similarity": 0.97, "matched_id": "F001"},
                {"query": 2, "relation": "different", "similarity": 0.08},
            ]})
        calls.append("规划")
        return next(drafts)

    monkeypatch.setattr(scene_pipeline, "send_prompt", send)
    pipeline, context = _pipeline(tmp_path)
    _, _, contract = pipeline._generate_valid_scene_response(
        "规划", "fake", 2, "", {}, output_dir=context.output_dir
    )
    assert calls == ["规划", "规划", "识别", "规划"]
    assert [item["id"] for item in contract["facts_confirmed"]] == ["F001"]
    assert [item["id"] for item in contract["facts_added"]] == ["F003"]


def test_scene_fact_punctuation_uses_existing_definition_without_model_match(tmp_path, monkeypatch):
    fact = {"id": "F001", "fact": "保管室钥匙", "value": "黄铜"}
    StoryLedgerManager(str(tmp_path)).save_contract(
        1, {"chapter": 1, "origin": "scene_planning", "facts_added": [fact]}, SCENE
    )
    drafts = iter([_reply(2, facts_added=[dict(fact, fact="保管室钥匙。", value="黄铜。")])])
    monkeypatch.setattr(scene_pipeline, "send_prompt", lambda *args, **kwargs: next(drafts))

    pipeline, context = _pipeline(tmp_path)
    _, _, contract = pipeline._generate_valid_scene_response(
        "规划", "fake", 2, "", {}, output_dir=context.output_dir
    )

    assert contract["facts_added"] == []
    assert contract["facts_confirmed"] == [fact]


def test_long_scene_planning_reports_each_durable_save(tmp_path, monkeypatch):
    outlines = tmp_path / "story" / "planning" / "chapter_outlines"
    outlines.mkdir(parents=True)
    (outlines / "chapter_outlines_6-act_structure_beginning.md").write_text(
        "### 第 1 章：钥匙\n沈宁找到钥匙。\n### 第 2 章：信\n沈宁收到信。", encoding="utf-8"
    )
    drafts = iter([_reply(1), _reply(2)])
    monkeypatch.setattr(scene_pipeline, "send_prompt", lambda *args, **kwargs: next(drafts))
    status = []
    saves = []

    def report(text, fraction):
        status.append((text, fraction))
        if text.startswith(SCENE_PLAN_SAVED_PREFIX):
            chapter = len(saves) + 1
            markdown, = tmp_path.glob(f"story/planning/detailed_scene_plans/scenes_*_ch{chapter}.md")
            assert StoryLedgerManager(str(tmp_path)).load_contract(
                chapter, markdown.read_text(encoding="utf-8")
            )
            saves.append(text)

    pipeline, context = _pipeline(tmp_path, report=report)
    pipeline._plan_long_form_scenes(context)

    assert saves == [
        f"{SCENE_PLAN_SAVED_PREFIX} · 第 1 章（已就绪 1/2）",
        f"{SCENE_PLAN_SAVED_PREFIX} · 第 2 章（已就绪 2/2）",
    ]
    assert "第 2 章场景（已就绪 1/2）" in status[2][0]
    assert [fraction for _, fraction in status] == sorted(fraction for _, fraction in status)
