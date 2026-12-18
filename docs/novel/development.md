# 小说创作｜开发文档

本文用于定位代码和执行验证。
整体结构见[架构设计](architecture.md)，接口见[接口设计](interfaces.md)，界面见[交互设计](interaction.md)。

## 开发路径

以[需求与验收](requirements.md#3-使用场景与验收标准)为交付依据。用户按六个阶段创作，开发按下面三个阶段推进。下面的进度仅供开发记录，不在产品中展示。

### 第一阶段 · 跑通六阶段 MVP

当前基线为 `0677514`。已移除总览并默认打开作品参数，其余目标待实现或验证。每步单独验证，保留可运行版本。

| 顺序 | 开发任务 | 完成依据 |
|---|---|---|
| 1 | 精简工作区，保留模型配置和右侧讨论。清理旧导航锁定、完成度、分步面板和重生成入口 | 可直接打开各页，旧入口不再触发任务。见文 02、08 |
| 2 | 建立单阶段生成与保存路径。先用作品参数和世界设定验证读取、提示词、模型调用、手改与保存 | 用模拟服务核对实际请求，取消、失败和关闭重开不丢稿。见文 03、05、06 |
| 3 | 拆出人物设计，依次接入故事结构、场景规划、正文创作。每接入一步就验证上游数据传递 | 修改一条世界规则，检查后续实际输入。续写核对前文。见文 01～04 |
| 4 | 核对讨论引用、任务反馈和用量。清理已替换的旧逻辑、调用关系及失效测试 | 讨论不改稿，用量缺失仍可写作。检查无额外评审、自动重试或联动请求。见文 04、07、08 |
| 5 | 用作品副本从创意走到正文，执行旧作品、短视频和图片工作区回归 | 逐项核对文 01～08，记录测试环境、结果与未验证项 |

旧功能按替换范围逐项退出。先检查引用和旧作品读取路径，再移除专用实现。保留仍有调用方的共用代码、用户文件和数据保护测试。用新行为测试替换已失效的断言。

### 第二阶段 · 逐项验证成稿效果

按作品参数、世界设定、人物设计、故事结构、场景规划、正文创作的顺序优化。每轮固定其他条件，仅改变一项，按[重建验证](#5-重建验证)留存证据。

| 优化对象 | 核对问题 |
|---|---|
| 作品参数 | 创意和用户明确要求是否传到了模型，并体现在正文中？ |
| 世界设定 | 一条关键规则是否在后续情节中得到遵守？ |
| 人物设计 | 人物的行动是否符合动机、关系和当时掌握的信息？ |
| 故事结构 | 主要转折能否从角色选择和前因推出？ |
| 场景规划 | 各场是否推进情节，有没有重复上一场或提前写掉后续事件？ |
| 正文创作 | 开头是否接上前文，表达是否自然，是否混入规划或评审用语？ |

### 第三阶段 · 按证据决定后续能力

根据具体问题评估上下文管理、版本与重新生成、进度管理、质量评审及自动化。每项先写清失败样例、预期改善和验证方法。没有验证收益前，不恢复旧机制。

## 1. 代码入口

以下是迁移前后的代码定位参考。涉及旧管线的入口和评测工具仅用于核对现有行为，不要求新流程继续依赖它们。

| 要改的东西 | 位置 |
|---|---|
| 工作区、步骤栏 | `core/gui/pages/novel/workspace.py`、`step_rail.py` |
| 各阶段页面 | `core/gui/pages/novel/*_page.py`，设定编辑窗口 `lore_editor.py`、`lore_results.py` |
| 参数读写、选项 | `core/gui/pages/novel/params_store.py`、`core/config/story_options.py`（含篇幅档案 `LENGTH_PROFILES`：每档全篇字数、章数、每章场数、每场字数、势力和人物数、写法特点） |
| 界面读产物 | `core/gui/pages/novel/services/artifacts.py` |
| 阶段入口、阶段状态 | `core/generation/stage_pipeline.py`、`workflow_status.py` |
| 参数规范化与作品要求 | `core/generation/parameters.py`、`parameter_compliance.py` |
| 世界设定 | `core/generation/lore_pipeline.py`、`lore_cast.py`、`lore_repository.py`、`lore_run.py` |
| 故事结构 / 场景规划 | `structure_pipeline.py`、`scene_pipeline.py`、`design_contract.py`、`planning_contract.py`；「场景规划」两个按钮的提示词 `planning_prompt.py`，大纲和规划里认名字、场景数范围 `planning_checks.py`（正式流程和规划检查共用），世界观冲突的检查和打回说法 `prompt_context.py`（`find_scene_world_conflicts`、`world_conflict_message`） |
| 章节循环 | `agents/writing/chapter_writing_agent.py`、`core/generation/chapter_generation_loop.py`、`chapter_acceptance.py`、`chapter_continuity.py` |
| 评审与题材档案 | `agents/review/domain_review_agent.py`、`core/generation/domain_profiles.py` |
| 账本、叙事图、待复审 | `story_ledger.py`、`narrative_graph.py`、`pending_review.py`、`plan_fault.py` |
| 提示词公用片段 | `prompt_context.py`、`scene_prompt.py`、`scene_material.py`（写一场戏的设定材料）、`prompt_material.py`（材料按块取舍） |
| 模型调用 | `core/generation/ai_helper.py`、`llm_interface/` |

## 2. 运行与测试

```powershell
# 启动
.\venv\Scripts\python.exe main.py

# 只跑小说的测试
.\venv\Scripts\python.exe -m pytest tests/novel -q

# 全量回归（含工作区依赖检查）
.\venv\Scripts\python.exe -m pytest tests -q --tb=short

# 不花调用的规划检查：只读，不调用模型；加 --chapters 逐章列一行
.\venv\Scripts\python.exe tools\check_planning.py <作品目录> --chapters
```

规划检查用「场景规划」页正式流程同一套函数拼出每一幕、每一章会收到的提示词（不发送），报告每章场景数（和篇幅档案的建议范围比，长篇、中篇每章 2–4 场，短篇 3–6 场，短视频脚本 2–3 场）、每幕大纲写了几章（和档案的每幕章数比）、场景边界（写第 N 场时应拦和实际拦的后面场次边界）、提示词每块字数和截断、内部字段、「本章必须埋下 / 引入」里其实早已存在的条目、名字为空的条目、材料篇幅放不下去掉了块的提示词、本章大纲点名却没带卡片的人物、每一幕大纲提示词带了哪几块设定材料、登记表里没有的人名和地名，以及跨章检查的结果。想看一份作品的规划现在是什么样，或者改了规划流程想对比前后，就在作品副本上跑它。

测试不调用真实模型。`tests/common/test_feature_boundaries.py` 会拦下小说与短视频之间的互相引用。

## 3. 质量评估

离线固定样例（脚本模型，不花钱）：

```powershell
.\venv\Scripts\python.exe -m core.evaluation.fixed_story_quality --output-dir quality_runs\fixed_mystery_3ch
```

真实模型按成本递增运行，前一步失败就不要继续：

```powershell
.\venv\Scripts\python.exe -m core.evaluation.live_quality_probe --output-dir quality_runs\fixed_mystery_3ch
.\venv\Scripts\python.exe -m core.evaluation.live_chapter_probe --output-dir quality_runs\live_single_chapter
.\venv\Scripts\python.exe -m core.evaluation.live_story_quality --output-dir quality_runs\live_fixed_mystery_3ch
.\venv\Scripts\python.exe -m core.evaluation.completion_audit --real-dir quality_runs\live_fixed_mystery_3ch --offline-dir quality_runs\fixed_mystery_3ch
```

真实探针在端点不可达时不发起调用；三章运行中断后重复同一命令即可从已验收部分继续。正文身体反应套语过多时，可用 `core.evaluation.live_style_polish --output-dir <目录> --chapter N` 只做语言收敛。

真人盲测（主要指标是续读意愿）：

```powershell
.\venv\Scripts\python.exe -m core.evaluation.reader_blind_test create --baseline-dir <旧版章节目录> --candidate-dir <改进版章节目录> --output-dir <盲测目录> --participants 30
.\venv\Scripts\python.exe -m core.evaluation.reader_blind_test summarize --test-dir <盲测目录>
```

`manifest.private.json` 是答案映射，不要发给读者；收齐样本前不要看中途结果。

其他工具：

- `core.evaluation.lore_acceptance_probe --run-live`：用真实窗口和真实模型验收世界设定。
- `tools/run_sandbox_chapters.py`：复制 `current_work` 到副本连写几章，报告每章重修轮数和相邻章套语；不动原项目。
- `tools/diagnose_planning.py`、`tools/diagnose_quality.py`：诊断已有项目的规划和质量记录。

## 4. 约定

- 小说代码不引用其他工作区内部实现。共用能力的归属见[项目架构](../architecture.md#2-依赖边界)，工程检查见[项目开发文档](../development.md)。
- 界面不直接调模型。旧流程使用 `stage_pipeline` 的两个入口，MVP 遵循[目标接口约定](interfaces.md#mvp-接口约定)。
- 按[维护规则](../development.md#6-文档维护)区分现有流程、设计方案和已验证结果。

## 5. 重建验证

使用独立作品副本做对照。开发验证留存样例，无需在产品中恢复旧版重新生成、版本比较或评审面板。

1. **保留基线**　用作品副本记录创意、实际生效的参数、模型与提示词，保留未经自动修订的正文。记录能取得的输入、输出及重试用量，估算与接口返回值分列。没有逐稿记录时标明无法还原。
2. **逐项比较**　每轮只改变一个因素，例如人物动机的表达方式。保持必需材料齐全，核对两次实际输入及对应正文。同一创意使用多次样例，避免把单次采样差异归因于某项功能。
3. **人工核对**　给出疑点、两处相关原文、位置和改动前后差异，允许标记「确有问题」「可以接受」「误报」「暂不判断」。统计遗漏、误报与修订引入的新问题，分别记录质量和消耗。
4. **回归**　重开作品，核对手动编辑和已验收正文未被覆盖。旧工程、短视频与图片工作区的验证与新增能力分开。

### 旧流程对照与历史样例

| 检查对象 | 验证方法 |
|---|---|
| 规划材料 | 用 `tools/check_planning.py` 核对本章人物、相邻章大纲、事实来源、后续依赖和已省略材料。名称及场景数量提示先核实误报，再决定是否阻断 |
| 场景边界 | 对照本场收束位置和后续场次禁写事件，检查提前揭示、抢写下一场和漏掉必需事实 |
| 开篇衔接 | 对照上一章结尾、时间差、人物位置和本章前三段，检查换一种说法重演已完成动作 |
| 评审与重修 | 将每项问题对应到原文，查明建议是否有事实依据、修订是否解决问题、后续章节是否因上游变更而失效 |
| 事实一致性 | 对比规划、验收对同一事实的判断，分别验证句末标点差异、真实数值冲突、身份相同但状态变化等情况 |

历史规划样例中，写作前的规划评审有 62/65 次通过。通过率本身不能证明评审有用或多余。是否移动评审时机、调整分数门槛、增加规划变更影响提示，需根据拦下的问题及误报另行判断。
