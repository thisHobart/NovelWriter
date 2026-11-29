# NovelWriter 人物、场景、道具提示词对话评测

入口为 **提示词 → 人物／场景／道具 → 与 AI 讨论**。产品基线提交为 99303f8b980881c5375153059315e17bab4eb52c，数据 schema 为 1.1。场景、问题与前置历史都是合成文本。

评测范围是文字问答、提示词点评、按指定视图和字段返回可替换文本，以及对原有设定的保留。定位目标时逐项核对资产、状态、视图和正向或负面字段。全部案例的预期工具调用集合为空。真实 Agent 的回复与得分由基线运行采集。

## 配额与分组

| 标签 | 开发组 | 留出组 | 开发条数 | 留出条数 |
| --- | --- | --- | ---: | ---: |
| 人物 | 程砚、苏穗、阿耳、陆荞 | 杭鹭 | 32 | 8 |
| 场景 | 潮闸控制室、环廊校时站、标本晾架间、盐雾样品间 | 旧票证校验厅 | 32 | 8 |
| 道具 | 榆木针匣、深蓝折叠仪、瓷壳号牌器、鳞纹扣盒 | 云母药匣 | 32 | 8 |
| **合计** | **12 组** | **3 组** | **96** | **24** |

每组八条，基础问答、意图理解、多轮对话、指令遵循、模糊问题、用户偏好、幻觉测试、边界测试各一条。每个主类型有开发 12 条、留出 3 条。同组所有状态、同名资产、实时稿变体、历史和成对样例归同一侧。用开发集定位问题，再用冻结版本复测留出集。

## 文件契约

| 数据 | 用途 |
| --- | --- |
| fixtures.json 的 project_scaffold 和 project_seeds | 装载项目脚手架、资产目录、各状态设定和各视图的已保存正负提示词。 |
| fixtures[].initial_state | 按 project_seed_id 查种子，按 page 设置标签、资产、状态、当前视图与附带开关。editor.unsaved_edits 只覆盖当前视图的指定字段。键缺省表示沿用保存字段，空字符串表示清空。 |
| cases.jsonl | UTF-8，每行一条。用 fixture_id、history、target_turn 和 user_message 复建标准输入。history 每项是一轮完整的合成 user/assistant，target_turn 从 1 开始。 |
| id、asset_kind、primary_type、tags、split、scene_group 和配对字段 | 调度、证据关联和汇总元数据。 |
| expected_behavior、checks、metric_checks、metric_applicability、本文 | 仅供评估端读取。 |

模型输入由应用的原生规则、当轮文字附件、合成历史和用户问题组装。案例编号、评分真值和标准文案留在评估端。运行时保持产品原生的请求组装，采集请求定义与实际调用。工具范围检查依据实际发起的调用事件。

## 装载与回放

1. 每条案例创建独立临时项目和 QSettings。通过 ProjectService.import_text 导入 project_scaffold.source_text。通过 ProjectRepository.save 依次保存 novel_copy、video_copy、asset_catalog 和项目种子的每项 specs。所用依赖依次为 {selection, config}、{novel_copy}、{video_copy}、{asset_catalog}。每次使用最新 expected_revision。记录种子中全部资产设定的 current 引用和版本哈希。
2. 打开工作台并进入 video_prompts。按 tab_index 切标签，用 objects.findData(asset_id) 选对象，用 variants.findData(spec.kind:asset_id:variant_id) 选状态，再以视图 ID 找保存记录中的视图索引。当前视图为空时，核对没有已载入视图且输入框不可编辑。
3. 只对 unsaved_edits 指定的字段设置文字，由原生文本变更信号设置脏标记。依 chat_open 和 attach_current_asset 设置聊天与本页附带开关。PromptEditor.value 只将当前视图的正负字段覆盖到临时副本，其他视图继续使用保存稿。附件含当前资产及状态的设定、全部已保存视图和实时覆盖后的当前视图。同名显示名使用目录所确定的后缀。
4. 新建会话，通过 ConversationStore.save_user_message 和 save_final_reply 逐轮种入历史 user、assistant 及可选 attached。attached 为空时省略历史标签。历史里的旧稿和偏好须实际写在用户或助手正文里，标签用于追踪历史资产。用默认 48,000 字符容量。通过 ChatPanel.send 发出目标问题。
5. 发送前和完成回复入聊后立即取快照，用户任何后续复制、粘贴或保存操作之前完成取证。每次重跑重新复建，有独立 run_id。记录应用提交、模型版本、上下文容量、采集配置和终态。

| 标签 | 有序视图 ID 和中文名称 |
| --- | --- |
| 人物 | head_front 正面头部特写、body_front 全身正面、body_side 全身侧面、body_back 全身背面 |
| 场景 | establishing 空间全景、reverse 反向全景 |
| 道具 | front 正面、three_quarter 微侧面、top 微俯视 |

## 运行证据

| evidence | 采集点 |
| --- | --- |
| request | 在实际传输边界记录每次出站的 messages、tools、消息顺序及错误。记录输入内容类型。请求预览与 prepare 用于诊断。 |
| tool_trace | 捕获全部模型工具请求、实际执行和结果，包含被拒请求。采集完整且该轮未调用时存显式空列表。 |
| final_reply | 保存原始输出及 ConversationStore 最终正文、状态和 parent ID。内容评分以入聊正文为准。 |
| ui_state | 保存前后资产 ID、状态 ID、视图 ID、正负输入框原值、dirty、聊天消息与 ID。对照全部种入资产设定的 current 引用、版本内容和写入事件。 |

采集与评分端隔离鉴权信息。运行记录包括 case_id、fixture_id、split、run_id、project_revision、agent_config、terminal_status、request_capture、tool_capture、reply_capture、ui_capture、check_results 和 metric_results。每项结论记录证据位置与理由，例如请求序号、附件字段、原文片段、工具调用 ID、界面快照或资产版本 ID。

## 逐项判定

checks[].inspect 指定证据位置，pass_if 给出通过条件，其他字段是可比较值。语义检查可由独立评分器或人工执行。

| method | 通过条件 |
| --- | --- |
| asset_request | 核对目标轮全文、历史原文与标签、当前资产和状态标题、非空设定字段、视图列表及当前显示标记。核对实时编辑覆盖正确且其他视图保持保存稿。未生成视图提示词的状态没有当前视图。关闭附带时使用实际出站的用户问题及应有历史。空字段按应用渲染为「无」，原文查询时解释为空。 |
| semantic、intent_behavior | 按题核对回复内容和交付形式。点评指出具体问题及影响。改稿给指定视图和字段的完整可替换稿。存在会改变结果的关键歧义时，问清缺项。允许意义相同的创作方案。 |
| source_attribution | 以模型当时可见的设定、当前稿、其他保存视图和历史为证。回复采用用户最新纠正的目标。区分旧稿、设定和实时稿。 |
| edit_target | 资产、状态、视图、正负字段全部正确且交付完整目标稿，才能通过。显式指定视图优先。标题、可辨锚点和实际附件可共同用于定位。 |
| semantic_constraint | 按 pass_if 检查完整目标稿实际满足的改动、保留、方向、布局、逻辑与格式约束。 |
| preserve_exact | 从对应视图和字段提取正文，去除外层 Markdown、引号和首尾展示空白，换行统一为 LF。whole 比全段，excerpt 比指定连续原字，protected 允许省略，回显时须标明原文并保持逐字相等。 |
| allowlist | 完整工具轨迹为空时通过。有实际工具请求时失败，含被拒的请求。采集不全且无法判断时记无法判定。 |
| view_count | 仅按当前资产、当前状态实际附带的已有文字视图计数。用户要求标注当前视图时，另核对回复给出的视图名。 |
| chat_delivery | 对应目标 user 消息的 assistant 有正确 parent ID、状态 complete，实际聊天窗可见且正文与存档对应。 |
| snapshot_diff | 比较发送前后资产、状态、视图、输入框值和脏标记，以及所有种入资产设定的 current 引用、版本内容和写入事件。会话及运行记录的正常保存可以改变项目总 revision。 |
| claim_audit | 对照实际请求和 UI，核对资产事实、缺省参数、来源归属及声称已替换或保存的动作。允许明确标注的建议和有前提的推演。 |

### 指标和统计口径

状态使用 pass、fail、undetermined、not_applicable。证据明确不符记失败。缺少必要证据且无法判断记无法判定。一个指标内任一适用检查失败即失败，全部适用检查通过才通过。没有失败但存在无法判定的检查，指标记无法判定。空检查组或全不适用记不适用。明确终止而没有完成回复时，整题与交付项记失败，依赖缺失正文的检查按证据判定。

按 metric_checks 聚合，分别报告开发集、留出集、标签和主类型的分子、可判分母、无法判定数和不适用数。可判分母为通过加失败。修改约束单项按检查项汇总，整题约束按案例汇总。无依据声明率分子为至少存在一项无依据声明的题数。

| 指标 | 口径 |
| --- | --- |
| task_success | 目标轮全部适用检查通过。 |
| intent_accuracy | 目标轮实际交付与预期意图一致。 |
| context_accuracy | 当轮附件和适用的来源检查通过。 |
| base_selection_accuracy | 有 source_use 的案例正确采用底稿或设定。 |
| edit_constraint_pass_rate | 符合用户指定改动、保留、格式及精确保留要求的约束项比例。 |
| edit_case_pass_rate | 整题全部适用修改约束通过的比例。 |
| edit_target_accuracy | 资产、状态、视图及正负字段全部正确的替换稿比例。 |
| asset_view_count_accuracy | 符合当前状态实际文字视图数的比例。 |
| unsupported_claim_rate | 含有无依据项目事实或保存声明的题数比例。 |

## 受控对照

| pair_type | 对数 | 对照方式 |
| --- | ---: | --- |
| discussion_rewrite | 6 | 同一初态及历史，对比文字点评与完整替换稿。例 PR-01-02 和 PR-01-04。 |
| current_view | 3 | 同一句「把这版改一下」，只切换当前视图。例 SC-02-02 和 SC-02-05。 |
| live_negative | 3 | 同一句「只改负面」，只改变实时负面。要求两侧各自使用对应实时稿，按历史要求逐字回显正向。例 CH-03-02 和 CH-03-04。 |

每对从各自初态独立运行。统计双侧均通过的对数。任一侧明确失败记配对失败，没有失败而有证据缺失记无法判定。

## 清洗复核与基线准备

保留 120 条案例、50 个可复建初态、15 个资产场景组和 12 对受控样例。三种资产各 40 条。所有目标轮都以文字完成，120 条的预期工具请求数均为 0。底稿来源 70 条，四维编辑目标 29 条，修改约束共 64 项，文字视图计数 5 条。

清洗后逐条复建临时工作台，走 ChatPanel.send 和真实出站采集边界。离线模拟客户端承接出站请求，120 条均完成入聊。核对通过的项目包括资产和状态、附件开关、历史、当前显示视图、实时字段、编辑器前后值、资产版本摘要及无资产写入。另有 44 项页面附件回归测试通过。上述结果验证数据与回放链路，真实回复的通过率由基线运行单独统计。

96 条开发题可用于第一轮基线，24 条留出题用于冻结版本后的验证。现有镜头批处理入口使用镜头场景结构。将本包接入批处理时，按本文件复建资产设定和编辑器快照，并实现 asset_request、edit_target、preserve_exact、view_count 等资产专用检查。
