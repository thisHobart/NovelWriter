# NovelWriter

NovelWriter 是一个基于 Python 和 PySide6 的桌面创作工具。主窗顶部可切换小说创作、短视频脚本和图片创作。可以直接从任意一项开始，各自管理作品和结果。

## 快速开始

源码版使用 Python 3.11。在仓库根目录打开 PowerShell，首次运行先创建虚拟环境并安装依赖。

```powershell
py -3.11 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe main.py
```

已安装依赖后只需执行最后一行。使用打包版时直接运行 `NovelWriter.exe`。配置文件涉及个人密钥，请勿提交或随安装包分发。

### 选择服务

- **文字生成**　在小说侧栏或短视频「服务配置」中选择服务商，填写基础地址、密钥和模型。「接口协议」默认选中 Responses API。服务只支持 `/chat/completions` 时，请从下拉框选择 Chat Completions，测试连接后保存。两个工作区共享服务连接信息，各自记住选用的服务商。短视频自动审阅另需配置校验模型。详见[模型服务配置](docs/development.md#模型服务配置)。
- **图片创作**　启动安装有 MiniMax H3 模型的 ComfyUI。在「工作流配置」下选择 MiniMax H3 Image，检查连接与工作流后保存。默认地址为 `http://127.0.0.1:8188`，无需配置文字模型。

## 当前使用流程

### 小说创作

1. 点左侧「新建」选择空目录，或用「打开」选择已有作品目录。在「作品参数」手填创作想法，按需修改默认值，点「保存作品」。
2. 依次进入世界设定、人物设计、故事结构、场景规划。在空白页「查看提示词」并「生成」。核对页面上的 Markdown 内容并保存后，再手动进入下一页。
3. 在「正文创作」选择章号，一次写一章。后续章会读取对应规划和已保存的前文。可在「作品参数」下方手动调整「正文文笔风格」，保存后用于新生成的正文。取消「启用」并保存可保留文字，同时停用正文文风和讨论中的文风查阅。
4. 在右侧「与 AI 讨论」直接提问或引用选段。改写、续写或润色正文时，AI 可按需读取「正文文笔风格」。未勾选「允许 AI 查阅当前作品」时需先申请，可仅允许本轮查阅、保留现有资料能支持的回答或取消。勾选后可直接查阅。回复下可查看来源。

保存作品会写入目录中的 `novelwriter.json`，其中包含文本、讨论和实际请求，请按私人稿件保管。打开旧作品不会改动原文件，首次保存会在原目录新增这份文件。

生成时，底栏依次显示发送请求、请求中和生成结果。点状态文字可查看简短摘要。右侧「与 AI 讨论」在本轮问题下显示思考、查阅和答复状态，工具动作使用中文。详见[过程反馈分层](docs/novel/requirements.md#过程反馈分层)。

[页面操作](docs/novel/interaction.md) · [作品文件](docs/novel/interfaces.md#3-作品文件) · [验收标准](docs/novel/requirements.md#3-使用场景与验收标准) · [开发与验证](docs/novel/development.md#开发路径)

### 短视频脚本

新建项目或打开已有项目，粘贴原文或导入 TXT、Markdown，选择范围后生成小说推文和视频推广文案。确认稿件后生成分镜，编辑镜头、整理资产与提示词，按需导出 Markdown。可在「提示词 → 资产图片」为指定视图生图，或在「镜头」使用本地图片和 ComfyUI 生成视频。

[页面操作](docs/short_video/interaction.md) · [项目文件](docs/short_video/interfaces.md#短视频项目) · [任务恢复](docs/short_video/architecture.md#3-agent-loop-与恢复)

### 图片创作

在「图片生成」输入描述并选择画幅和分辨率。在「图片编辑」添加底图和参考图，或选中生成结果继续修改。点缩略图下方的编号即可在提示词中插入图片引用。创作记录仅在本次运行中保留，退出前请将需要的结果另存为 PNG。远端提交后若断线，先查询原任务。

[页面操作与记录删除](docs/image_creation/interaction.md) · [工作流与输出](docs/image_creation/interfaces.md)

## 文档索引

| 范围 | 需求与验收 | 系统设计 | 页面操作 | 数据与调用 | 运行与验证 |
|---|---|---|---|---|---|
| 项目共用 | [需求分析](docs/requirements.md) | [架构设计](docs/architecture.md) | [交互设计](docs/interaction.md) | [接口设计](docs/interfaces.md) | [开发文档](docs/development.md) |
| 小说创作 | [需求分析](docs/novel/requirements.md) | [架构设计](docs/novel/architecture.md) | [交互设计](docs/novel/interaction.md) | [接口设计](docs/novel/interfaces.md) | [开发文档](docs/novel/development.md) |
| 短视频脚本 | [需求分析](docs/short_video/requirements.md) | [架构设计](docs/short_video/architecture.md) | [交互设计](docs/short_video/interaction.md) | [接口设计](docs/short_video/interfaces.md) | [开发文档](docs/short_video/development.md) |
| 图片创作 | [需求分析](docs/image_creation/requirements.md) | [架构设计](docs/image_creation/architecture.md) | [交互设计](docs/image_creation/interaction.md) | [接口设计](docs/image_creation/interfaces.md) | [开发文档](docs/image_creation/development.md) |

项目级文档维护跨工作区约定，模块目录只维护各自的业务规则。设计中的功能见各模块需求分析，实际入口以现有交互文档为准。参见[文档维护规则](docs/development.md#6-文档维护)。

## 工具与示例

[合并旧版小说稿件](core/utils/combine.py) 只读取旧目录 `story/content/chapters/` 下的 Markdown，无法读取新版 `novelwriter.json` 中的修改。早期作品见 [NovelWriter-Examples](https://github.com/EdwardAThomson/NovelWriter-Examples)。

## 项目历史

NovelWriter 最初创建于 NaNoGenMo 2024 活动（[已完成](https://github.com/NaNoGenMo/2024/issues/31)）。由于作者一度无法访问 GitHub 账户，第一版代码曾被推送到另一个仓库；账户问题现已解决，原始仓库可以在这里找到：[NovelWriter](https://github.com/edthomson/NovelWriter)。

早期版本还没有实现完整自动化，但已经成功生成了一部约 52,000 字的小说《Echoes of Terra Nova》。
