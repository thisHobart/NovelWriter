# 小说创作｜接口设计

本文说明阶段调用、作品参数和作品文件。
整体结构见[架构设计](architecture.md)，界面行为见[交互设计](interaction.md)，代码入口见[开发文档](development.md)。

## MVP 接口约定

每阶段的业务输入和输出以[六阶段创作流程](requirements.md#六阶段创作流程)为准。

| 操作 | 输入 | 输出与限制 |
|---|---|---|
| 读取材料 | 作品目录、目标阶段、正文章号（适用时） | 已确认材料及来源。缺项返回材料名称和所属阶段，不能用文件数量替代检查 |
| 生成 | 当前要求、已读取材料、模型选择 | 返回可编辑内容、本次实际提示词、模型信息及可用的用量数据。失败或取消不替换原文 |
| 保存 | 作品目录与当前作品 | 成功后界面显示保存位置和可能受影响的下游范围。失败保留当前编辑，不联动写入其他阶段 |
| 与 AI 讨论 | 发送时的作品快照、当前会话、问题、明确引用和查阅开关 | 回复和来源进入讨论区，作者决定是否修改稿件 |

用量按请求区分输入和输出。服务返回值、估算值和未提供须明确标识，缺失值不得当作零。生成记录不包含 API 密钥。

## 1. 阶段调用

入口分别在 [writing.py](../../core/generation/writing.py)、[text_model.py](../../core/generation/text_model.py) 和 [workspace.py](../../core/gui/pages/novel/workspace.py)。

| 调用 | 约定 |
|---|---|
| `build_messages(book, stage, chapter=1)` | 输入已保存的 `Novel`，返回 `tuple[Message, ...]`。按系统消息、用户消息的顺序组织完整输入。缺项抛出含页面名称或章号的 `ValueError` |
| `direct_generate(saved, stage, chapter, config, token, progress=None, *, stream=False, on_event=...)` | 直接启动带阶段范围和只读工具的 Agent。Agent 按需查阅，程序从发送时快照读取原文并回传来源。Agent 或查阅失败由工作区回退 `build_messages`。不携带讨论历史 |
| `chapter_plan(text, chapter)` | 识别行首「第 1 章 标题」、相应 Markdown 标题及旧稿的「【第 1 章场景】」。保留公共说明和同章大纲、场景。存在明确分章却找不到目标时提示补齐。没有可识别章号时原样使用整份规划 |
| `generated_chapter_text(text)` | 仅在新正文回复进入编辑区时，去除整篇外层的常见代码围栏、行首标题井号和成对的加粗星号。保留自然段与缩进。旧稿、作者编辑和讨论均不经过此处理 |
| `DiscussionSnapshot.copy(book, saved, stage, chapter)` | 从编辑缓冲复制不可变的作品资料，按已保存内容标记未保存位置。章节和材料行号按原文计算 |
| `build_context(snapshot, session, allow_tools=...)` | 构建系统规则、作品参数、讨论对象、标题目录、历史问答摘录和本轮引用与问题。可选的 `historical_quote` 只在明确追问上轮选段原话且来源有效时保存发送时的选段副本。开启查阅时由工具按需读取原文。关闭查阅时附带当前页，正文页另含本章规划。允许缺项与空问题预览 |
| `discuss(config, context, token, progress, *, on_lookup=...)` | 调用对话模型，按开关发送工具定义。返回答复或查阅申请、来源和逐次用量。工具关闭时先发一次无工具请求 |
| `display_messages(messages)` | 加上角色标识供只读展示。角色标识与窗口中的模型、用量信息不进入正文提示词 |
| `complete(config, messages, token, *, progress=None)` | 工作线程执行一次对话请求，返回 `Reply(text, request)`。可选回调报告请求状态。`notice` 提示空文、过滤或达到服务端长度上限。停止时抛出 `GenerationCancelled` |
| `Novel.record(key, request)` | 更新目标最近一次请求、作品最近请求键、实测累计或用量缺失次数。不创建稿件版本 |

### 模型协议与过程反馈

`APIConfig.protocol` 使用 `responses` 或 `chat`。公共适配层根据该字段发送 Responses API 或 Chat Completions 请求。Responses 请求使用 `input`、`store=false` 和 Responses 工具格式，Chat 请求使用 `messages` 和 Chat 工具格式。两者都转换为项目内部的文本、工具调用、用量和结束状态。

连接配置保存 `protocol` 字段。旧服务记录缺少该字段时按 `responses` 读取。正式请求不会自动切换协议。

- 工作区通过生成条件检查后显示「正在发送请求」。`complete` 在创建 SDK 请求任务后调用 `progress("正在请求模型")`。工作区补充目标名称，完整内容写入编辑区后才显示「已生成 · 未保存」。底栏的 `set_summary` 只保存一条短提示，传空字符串清除。
- `discuss` 和 `continue_with_tools` 通过 `progress(text, -1)` 报告当前动作，通过 `on_lookup(outcome)` 单独报告一条中文查阅结果。讨论面板以任务标识核对结果。授权决定、最终答复和异常沿用讨论结果处理。
- 进度不传递完整提示词、原始工具参数、搜索词、密钥、服务地址或整段作品正文。两类进度均不改变业务返回值与作品文件格式。

AI 讨论事件中的工具名称使用中文展示名称。内部名称与展示名称的对应关系如下。

| 内部工具 | 面向作者的展示示例 |
|---|---|
| `get_work_overview` | 正在查看作品目录 |
| `read_material` | 正在查阅世界设定、人物设计或正文文笔风格等指定材料 |
| `read_chapter` | 正在查阅第 3 章正文 |
| `read_chapter_plan` | 正在查看第 3 章规划 |
| `search_work` | 正在搜索作品内容 |
| `read_passage` | 正在读取第 3 章正文第 5–9 行 |

工具展示文本由调用参数生成具体材料范围。内部工具名称用于模型协议、参数校验和测试。搜索进度按已扫描材料、命中次数、去重段落和本页返回段落计数。跳过重复请求或参数校验失败时，不显示已读到材料。

### 流式任务事件

`complete`、`discuss` 和 `continue_with_tools` 支持 `stream` 和事件回调 `on_event`。协议仍由 `APIConfig.protocol` 决定。任务的业务返回值仍为 `Reply` 或 `DiscussionResult`。小说工作区默认传入 `stream=True`。

#### 事件与状态

工作区按任务标识接收 `on_event(event)`，忽略来自旧任务的事件。`kind` 标明事件类型，工具事件用 `tool` 和 `index` 标明工具及本次请求内的调用序号。只有文字增量进入预览，工具活动沿用[中文展示名称](#模型协议与过程反馈)。

| 事件 | 内容与处理 |
|---|---|
| `stream_started` | 发起生成、发送问题或获准继续查阅时，每个新任务发出一次 |
| `request_sent` | 每次模型请求发出时报告。开启新响应的预览，清除上一工具轮次的临时前言 |
| `text_delta` | `text` 只含新增的可预览文字。可能是查阅申请的 JSON 和需要本地回填的历史引用，等完整解析后再展示 |
| `tool_call_delta` | 按 `index` 标识正在组装的调用，工具名尚未确定时可省略 `tool`。原始参数和内部推理不进入预览 |
| `tool_started` | 通过授权、参数校验和重复检查后，在执行前报告工具及可展示的材料范围 |
| `tool_progress` | 搜索通过 `search` 报告累计计数，见下方[搜索与回传](#搜索与回传) |
| `tool_completed` | `executed` 标记是否成功执行。未执行的调用报告原因。无匹配属于已执行，搜索结束时附最终计数 |
| `stream_completed`、`stream_failed`、`stream_cancelled` | 各表示任务正常结束、失败或被停止。每个任务只有一个终态，终态后忽略后续事件 |

直接回答通常经过 `thinking → streaming_text → completed`。模型也可在等待响应或输出前言时转入 `tool_calling → tool_running → tool_completed`。同一响应可含多个调用，汇齐结果后再回到 `thinking`，允许多轮查阅。任一运行阶段均可失败或取消。

收到有效查阅申请时，当前任务正常结束，讨论进入等待授权状态。允许后用新的任务标识继续同一轮讨论。拒绝或取消按[讨论申请与继续](#100-讨论申请与继续)处理。模型单次响应结束、一次工具完成和整轮讨论完成分别判定。

#### 两种协议的增量映射

| 协议 | 文字与调用分片 | 完整性与用量 |
|---|---|---|
| Chat Completions | 取首个候选的 `delta.content`。按 `delta.tool_calls[].index` 分组，依到达顺序拼接各调用的标识、函数名和参数 | 检查 `finish_reason`，区分正常结束、调用工具、截断和过滤。通过 `stream_options.include_usage=true` 请求用量，继续读取可能单独到达的 `usage` 尾包 |
| Responses API（待验证） | 将 `response.output_text.delta` 映射为文字增量。遇到 `response.output_item.added` 中的函数调用项，按 `item_id` 收集对应的 `response.function_call_arguments.delta`，保留回传所需的 `call_id` | 用 `response.output_item.done` 核对完整参数，避免重复追加。以 `response.completed` 中的完整输出及用量收尾。`response.incomplete`、`response.failed` 或错误事件不能作为成功结果 |

两种协议都在整次响应确认完整后才允许执行工具。连接提前结束且缺少有效结束标记时，按未完成处理。网关在同一次请求中返回普通 JSON 时直接解析该响应，不再发起请求。按[作品文件中的用量约定](#3-作品文件)逐次计量，不按分片累加。

#### 搜索与回传

`search_work` 复用工具的开始、进度和完成事件。进度只含 `documents`（已扫描材料数）、`hits`（命中次数）、`paragraphs`（去重段落数）和 `returned`（本页已选段数）。扫描完成前各项只代表当前进度。

沿用[讨论工具](#讨论工具)的分页和调用标识配对规则。每个调用只返回一份包含 `matches` 和 `next_offset` 的完整页。同一响应的多项结果合并到下一次模型请求。进度批次不加入请求，取消时不发送半页结果。

#### 结果提交

界面只用校验后的最终业务结果更新稿件或会话。讨论确定答复后，将一对问答一次写入 `Conversation.messages`，同时记录对应的 `DiscussionTurn` 和来源。补查期间沿用[等待授权时的保存范围](architecture.md#4-存储取舍)，补查完成后仍只有一组问答。停止、失败、过滤或截断产生的临时文字和状态提示不进入历史、下轮上下文或作品文件。原有[章节定位](#110-章节定位与顺序)及文件格式保持不变。

### 生成输入与模型配置

`parameters` 为手填页。依次用 `world`、`characters`、`structure`、`scenes` 标识四份材料，前一项和更早的材料是后一项的输入。`chapters` 必须指定正整数章号，生成第 N 章时，N 大于 1 还需已保存的第 N−1 章。早于 N 的非空已保存正文按章号升序完整加入消息。

界面准备生成或预览时先对照当前编辑与已保存副本。作品未保存，或必要参数、上游材料及相关前文有未保存修改时，先提示作者保存。预览不会执行网络请求。参数和材料不变时，发送与预览使用相同的消息构建函数。已发送的消息只用于当前会话和必要的提示词预览，不提供独立的完整过程查看。

公共层通过 `get_config(provider)` 提供接口地址、协议、模型和密钥。调用 `AsyncOpenAI` 时关闭 SDK 自动重试，沿用 `request_options(provider)` 中的官方服务选项。生成和讨论均不指定输出 Token 上限，不按估算删减输入。服务异常按类型和 HTTP 状态提示，不在错误消息中回显服务响应正文。

### 1.0.0 讨论申请与继续

关闭查阅时，普通答复仍是文字。需要查证其他作品材料时，模型按[申请协议](../../core/generation/discussion_access.py)返回一个完整 JSON 对象，`type` 固定为 `request_work_access`。其余字段均为非空字符串。程序读取 `answer`（有限回答）、`missing`（缺少的依据）、`materials`（建议材料）和 `reason`（查阅理由）。工具调用、截断回复或格式错误的申请均不能授权。

| 作者决定 | 调用与记录 |
|---|---|
| 允许本轮查阅 | `continue_with_tools` 从原上下文生成带工具的请求，保持原问题、历史、引用和作品快照。合并两段内部讨论状态，保留工具调用和最终答复 |
| 仅依据现有资料回答 | `resolve_without_tools(..., cancel=False)` 使用首个响应的有限回答和证据缺口，记录为一次完整讨论 |
| 取消 | `resolve_without_tools(..., cancel=True)` 结束本轮，保留已发生的用量和本次记录，作品最近一次完整讨论不变 |

工作区只接收与待处理申请、会话匹配的一次决定。切换作品时清除申请。首个请求在收到申请时已计量，后续通过 `record_discussion(..., counted_rounds=1)` 跳过这条已计入的响应。会话始终只保留一组问答。

### 讨论工具

| 工具 | 参数及结果 |
|---|---|
| `get_work_overview` | 无参数。返回当前对象和材料目录 |
| `read_material` | `stage` 可选 `parameters`、四个材料阶段或 `prose_style`。后者读取发送时的正文文笔风格，返回原文、行号和未保存标识。空文风返回暂无内容 |
| `read_chapter` | `chapter` 为正整数。返回该章正文全文和来源 |
| `read_chapter_plan` | `chapter` 为正整数。按 `chapter_plan()` 的分章规则返回原文片段和各自位置 |
| `search_work` | `query` 为关键词，可选 `stage`、`chapter`、`offset` 和 `limit`。按字面匹配，返回完整段落和行号。同段多次命中合并，按去重后的段落分页，默认每页 20 段，最多 100 段。正文按自然换行分段，Markdown 按空行、标题和列表项分段 |
| `read_passage` | `stage`、`first_line`、`last_line`。正文另需 `chapter`。返回原文闭区间片段，扩大行号即可读取上下文 |

工具参数使用 JSON 对象。行号和章号从 1 开始。`prose_style` 仅可作为 `read_material` 的材料标识和讨论来源，不能用作页面、正文生成阶段、搜索或片段读取范围。Responses 使用 `function_call` 和 `function_call_output`，通过同一 `call_id` 配对。Chat 使用 `assistant.tool_calls` 和 `role=tool`，通过 `tool_call_id` 配对。一次响应最多接受 12 个调用，一轮讨论最多执行 8 轮工具调用。被截断或过滤的工具调用不会执行。重复调用反馈已查询，整批重复时结束。请求在失败后停止，可由作者修改问题或关闭工具后重发。

## 2. 作品参数

[数据定义](../../core/generation/novel.py)中的 `parameters` 是字符串字典。填写创作想法、标题、主题中的任一项即可满足生成的参数要求。保存草稿时可以留空。

| 键 | 页面名称 | 初始值 |
|---|---|---|
| `idea` | 创作想法及要求 | 空，允许多行 |
| `novel_title` | 作品标题 | 空 |
| `genre` | 题材 | 不限 |
| `story_length` | 故事篇幅 | 短篇小说 |
| `theme` | 主题 | 空 |
| `tone` | 基调 | 自然流畅 |

空字段和「不限」题材不进入消息。服务商与创作参数分开存放，不将连接配置拼入提示词。候选值见 [story_options.py](../../core/config/story_options.py)。

## 3. 作品文件

[ProjectFile](../../core/generation/novel_store.py) 的路径参数是作品目录。`new(directory)` 返回新存储对象，工作区随即保存空白作品。`open(directory)` 返回 `(ProjectFile, Novel)`。`save(book)` 写入整个作品，成功后更新该对象持有的文件指纹。

`novelwriter.json` 使用 UTF-8。以下为顶层字段。

| 字段 | 含义 |
|---|---|
| `format` | 固定为 `NovelWriter/1` |
| `parameters`、`provider` | 上表六个字段及服务商标识，服务商为 `hosted-llm`、`deepseek` 或 `qwen` |
| `prose_style` | 可选多行文本。默认目标省略此字段，缺失时使用 `DEFAULT_PROSE_STYLE`。保存空字符串表示关闭额外文风要求。旧版程序严格校验顶层字段，编辑过此项的文件需用新版打开 |
| `prose_style_enabled` | 可选布尔值，缺失时为真。关闭时保存为 `false`，保留文风内容。旧版程序无法打开含此字段的文件 |
| `texts` | 四个阶段键对应的完整文本 |
| `chapters` | 当前章号到正文的映射。JSON 键是正整数的十进制字符串，载入后转为整数。空字符串代表已建空白章 |
| `chapter_ids` | 可选，当前章号到稳定标识的映射。首次调整目录时建立，覆盖已写章节和只有规划的章节。标识为 32 位小写十六进制 UUID |
| `deleted_chapter_ids` | 可选，已删除章的标识列表。有效标识和已删除标识不能重复 |
| `conversations` | 会话列表，每项保存 `title`、`messages`、`draft`、`quote` 和 `turns`。会话和轮次可带 `quote_source`，记录引用阶段、章号、原文行号及未保存标识。旧记录缺少该字段时仍可读取。会话消息角色只允许 `user` 和 `assistant` |
| `requests` | 四份材料和每个 `chapter:N` 的最近生成记录。删除章节后用 `removed-chapter:标识` 保留原请求。兼容旧版的 `chat` 记录 |
| `last_discussion` | 最近一次完整讨论。记录首个请求的消息、工具定义、服务选项、模型及各次响应、调用参数、工具结果、用量和可选的 `access` 决定 |
| `last_request` | 最近一次请求的键。完整讨论使用 `discussion`。还没有记录时为空字符串 |
| `total_tokens`、`missing_usage` | 作品累计实际 Token 和没有可确认总量的请求次数 |

`RequestRecord` 保存生成所用的消息、服务商、模型、用量和结束原因，用于核对「查看提示词」与统计用量。作品文件仍可能含有生成时的前文和讨论时读到的材料，分发样稿前须检查正文、会话、`requests` 和 `last_discussion`。密钥与服务地址留在[公共配置](../interfaces.md#3-配置与通知)。

历史摘录只改变请求消息。`compact_history(history, question, budget=12000)` 按用户与 AI 的完整问答组估算 Token，保护最近 4 对，旧区最多 8 对。`conversations` 保存完整会话和回填后的回复，`last_discussion.rounds` 保留模型原始回复，包括回填前的占位行。预算和选择结果不写入作品文件，无需新增作品字段。

早期 `NovelWriter/1` 缺少 `last_discussion`、`turns` 或 `last_discussion.access` 时按空记录加载。没有申请时，后续请求沿用首次消息，依次附加工具调用与返回。

有申请时，首个请求的 `tools` 为空列表的 JSON 文本，首个响应保留原始申请。`access.decision` 为 `allowed` 时，从第二次请求起用 `access.system` 替换系统消息并提供 `access.tools` 中的工具定义。选择 `declined` 时仅有一次响应。决定只供回看，无法授权后续讨论。连接配置和模型内部推理不落盘。

`Usage.prompt`、`completion`、`total` 分别记录接口提供的输入、输出、总量。缺失项为 `null`。实际总量优先取 `total`，否则只在输入、输出齐全时求和。缺少实际总量且有文字回复时按字符估算，估算不计入累计。异常或停止后未拿到的用量无法还原，作品累计不能替代服务商账单。

### 写入保护

- 新建需使用空目录，允许已释放的空锁文件。打开时校验版本、参数、章节、会话、请求与用量。出现损坏的新版文件时直接报错，避免误用旧文件覆盖。
- 保存取得 `.novelwriter.lock` 后，核对原文件 SHA-256 指纹。其他窗口占用、内容已变或文件被移除时拒绝覆盖。
- 在同目录写入临时文件，刷新并调用 `os.fsync` 后通过 `os.replace` 替换。保存失败时保留编辑内容。已经存在的旧作文件没有写入口。

### 旧作品读取

仅在没有新版作品文件时调用 [read_legacy](../../core/generation/legacy.py)。读取时忽略原来的输出路径、模型密钥、生成记录、评审、账本和索引。只读目录内部的文件。

| 目标 | 旧目录材料 |
|---|---|
| 作品参数 | 优先 `system/parameters.txt`，其次根目录的 `parameters.txt`。已知旧标签转为中文，子题材并入题材 |
| 世界设定 | `story/lore/` 下的世界正文、势力和旧名称与规则登记表，按普通文字呈现 |
| 人物设计 | `story/lore/characters.json` 及人物背景 Markdown |
| 故事结构 | `story/structure/` 中的分幕和故事弧、`story/planning/reconciled_locations_arcs.md`。兼容单独的旧人物和势力弧 JSON |
| 场景规划 | `story/planning/` 中的章节大纲、按章号排序的详细场景和短篇规划。同名场景优先读取 Markdown |
| 正文 | `story/content/chapters/chapter_N.md`。没有章节时可将一份独立短篇作为第 1 章。重复章号或多份独立短篇提示作者先在副本中区分 |
| 讨论 | `system/revision_chat/conversations.json` 中的会话、消息、问题和引用。旧改写方案不导入 |

打开旧目录本身不写入文件。首次明确保存后，新内容以 `novelwriter.json` 为准，旧文件的后续变更不会自动合并。

### 1.1.0 章节定位与顺序

[章节管理](../../core/generation/chapter_management.py)以当前作品的编辑内容为输入。调整后保存仍使用 `NovelWriter/1`。早期程序严格检查作品字段，写入章节标识后需用 1.1.0 或更新版本打开。

| 操作 | 调用与结果 |
|---|---|
| 预览 | `preview_change(book, operation, number, target=None)` 返回 `ChapterChange`。包含原章号到新章号的对照、新增章号、预选位置、规划原文与新稿、人工核对提示 |
| 追加与插入 | `insert` 的 `number` 为新章最终章号，末尾追加采用最大章号加一。新章获得独立标识，原位置及之后顺延 |
| 移动 | `move` 的 `number` 为原章号，`target` 为目录中已有的最终位置。中间章节按顺序让位，保留旧稿已有的章号空缺 |
| 删除 | `delete` 移除目标正文和可定位的专属规划，后续章号减一。对照中原章号映射至 `None`，已删除标识不再分配 |
| 应用 | `change.apply(book)` 核对原有章节、标识及规划。若预览后已有变化，拒绝应用。否则更新编辑内容并重排 `requests` 与 `last_request` 的键。请求消息、工具返回和用量保持不变 |

正文仅改写开头与原章号匹配的章标题数字。场景规划与生成共用 [plan_groups](../../core/generation/writing.py)，在可识别的组内移动章节，保留公共说明及段内文字。自由格式规划原样保留。代码围栏里的章号不参与识别。新章没有对应的分章规划时，生成仍提示补齐。

讨论对象 `DiscussionTurn` 和位置 `DiscussionSource` 可以携带 `chapter_id`。历史章号、当时行号及引用原文保留。首次调整目录时按旧目录绑定有归属的记录，以后按标识解析。无法核实或已删除时不使用同号章节回填。章节标识不会作为工具参数或工具结果发送。

规划选段、关键词搜索和按行读取共用 `PlanIndex`。只有整段落在同一章的规划内，来源才附带章号。公共说明、跨章选段和自由格式规划保留材料行号。首次调整前先核对旧选段与原行内容，调整后只在已确认的章节内寻找该选段和相邻段落。查阅请求中的章号不能创建章节。

## 4. 1.x 业务接口（设计中）

下列约定描述[1.2.0～1.8.0](requirements.md#6-1xx-小说创作与剧情演化)各操作需要传递的信息。具体函数名、存储格式和迁移方式待实现时确定。

### 1.2.0～1.8.0 剧情变更与查证

| 操作 | 输入 | 输出及使用边界 |
|---|---|---|
| 1.2.0 分析影响 | 插入位置、事件、目标、保留条件及作品材料 | 按前文、新章、后续、回收列出原文位置、理由、建议和疑点。允许仅查看 |
| 1.3.0 联动修改 | 选中项及对应正文、规划或设定 | 每项返回目标、原文、候选稿、理由和关联项。按采纳结果列出剩余差异 |
| 1.4.0 提取章末状态 | 章节正文及来源位置 | 分开记录事件与各人物所知，标明待确认、已确认或待核对。仅复用依据仍有效的已确认项 |
| 1.5.0 局部重新生成 | 段落、场景或整章范围，原文、目标与约束 | 多份可编辑候选共用同一原文。应用时目标已变则返回差异供重选 |
| 1.6.0 查看关系 | 章节、人物或线索 | 返回关系类型、方向、出处和确认情况。证据缺口单列 |
| 1.7.0 检查连续性 | 指定范围或全书 | 返回疑点、相关原文和理由，记录作者判断。仅转交选中的修改项 |
| 1.8.0 重组结构 | 原结构、调整目标及保留条件 | 返回结构对照、章节拆合与支线安排、分批选择结果和未处理依赖 |
