# 小说创作｜接口设计

## 1. 作品数据

[Novel](../../core/generation/novel.py) 只描述一本作品。六个导航项的标识依次为 `parameters`、`world`、`characters`、`structure`、`scenes`、`chapters`。章节号从 1 起。生成对象用阶段标识或 `chapter:章号` 标识，讨论单独使用 `chat`。

| 成员 | 内容 |
|---|---|
| `parameters` | 创作想法及要求 `idea`、标题 `novel_title`、题材 `genre`、篇幅 `story_length`、主题 `theme`、基调 `tone`，均为文本 |
| `provider` | 作品选择的服务标识。地址、密钥、模型由原有[共用配置](../interfaces.md#3-配置与通知)管理 |
| `texts` | 世界设定、人物设计、故事结构、场景规划四份可编辑文本 |
| `chapters` | 正整数章号到纯文本的映射，在 JSON 中用十进制字符串作键 |
| `conversations` | 会话标题、消息列表、尚未发送的文字和引用选段 |
| `requests` | 每个对象最近一次收到响应的请求。包括消息、服务商、请求模型、返回模型、结束原因和用量。没有旧版稿件历史 |
| `last_request`、`total_tokens`、`missing_usage` | 最近请求的键、可确定的累计 Token 数和无法确定总量的次数 |

## 2. 请求与结果

[写作请求](../../core/generation/writing.py)的 `build_messages(book, stage, chapter)` 独立构造系统消息和用户消息，返回只读消息序列。预览和执行均使用这套逻辑。它不读盘、不联机、不创建文件。作品参数由作者手填，没有生成接口。

- 世界设定使用作品参数。之后每步加入此前各阶段的已保存内容。正文还按章号升序加入所选章之前的正文，排除本章和后文。第二章起需要已保存的上一章。
- 生成所需材料为空时抛出带中文说明的 `ValueError`。各页面仍可打开和手写。
- `discussion_messages(session)` 只带系统说明、本会话过往消息、本次引用和问题。引用是选取时的原文副本。
- [模型调用](../../core/generation/text_model.py)的 `complete(config, messages, token)` 在后台线程使用已解析的 `APIConfig`，一次请求返回 `Reply(text, request)`。预览所见的角色、顺序和内容与请求一致。沿用各服务商的 `request_options`，关闭 SDK 自动重试，不设置应用层 Token 上限。
- `usage.prompt`、`completion`、`total` 分别读取服务的输入、输出和合计。只有输入输出均已知时可相加补出合计。缺失用量保留为空，不当作零。可得的服务用量包含讨论和空回复。
- 等待中可协作停止，抛出 `GenerationCancelled`。服务异常不自动补发。空回复和服务端长度限制由 `Reply.notice` 说明，保留返回的可用文字。不得将 API 密钥、连接地址或请求头写入作品。

## 3. 作品文件

[ProjectFile](../../core/generation/novel_store.py) 以用户选择的目录为根。新格式是根目录下的 `novelwriter.json`，UTF-8，顶层 `format` 为 `NovelWriter/1`，其他字段见第 1 节。一个文件包含所有编辑内容，可随目录移动。

- `new(directory)` 选择新目录或空目录。`open(directory)` 返回文件对象与作品，拒绝无法识别的目录、损坏的新格式或未知版本，不自动重建。
- `save(book)` 获取项目文件锁，校验上次打开或保存时的文件摘要，再将同目录临时文件完整写入、刷盘、原子替换。外部修改、移除、锁冲突或写入异常均交给界面提示。
- [旧作品读取](../../core/generation/legacy.py)只在未找到新格式时启用。优先读 `system/parameters.txt`，再尝试根目录的 `parameters.txt`。忽略文件里保存的绝对输出路径及旧 API 字段。
- 世界与人物从 `story/lore/` 分别读取世界观、规则、势力和人物资料、背景。结构与计划从 `story/structure/`、`story/planning/` 读取。长篇使用 `story/content/chapters/chapter_N.md`，独立短篇使用 `story/content/prose_short_story_*.md`。已有讨论从 `system/revision_chat/conversations.json` 读取文字和选段。
- 旧作品第一次手动保存仅新增新格式文件。旧参数、正文、讨论、质量记录与账本不回写。以后打开以新格式为准。
