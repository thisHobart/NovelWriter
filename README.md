# NovelWriter

NovelWriter 是一个基于 Python 和 PySide6 的桌面创作工具。主窗顶部可切换小说创作、短视频脚本和图片创作。可以直接从任意一项开始，各自管理作品和结果。

## 快速开始

源码版需要 Python 3.11 和 Git。在仓库根目录打开 PowerShell，首次运行先创建虚拟环境并安装依赖。

```powershell
py -3.11 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe main.py
```

已安装依赖后只需执行最后一行。使用打包版时直接运行 `NovelWriter.exe`。配置文件涉及个人密钥，请勿提交或随安装包分发。

### 选择服务

- **文字生成**　在小说侧栏或短视频「服务配置」中选择第三方 API、DeepSeek 官方或千问官方。填写地址、密钥和模型，可用「获取模型」查询列表，测试连接后保存。两个工作区共享服务连接信息，各自记住选用的服务商。短视频自动审阅另需配置校验模型。详见[模型服务配置](docs/development.md#模型服务配置)。
- **图片创作**　启动安装有 MiniMax H3 模型的 ComfyUI。在「工作流配置」下选择 MiniMax H3 Image，检查连接与工作流后保存。默认地址为 `http://127.0.0.1:8188`，无需配置文字模型。

## 当前使用流程

### 小说创作

在「作品参数」选择作品目录，填写标题、题材、篇幅、主题和基调后保存。依次生成世界设定、故事结构、场景规划和章节正文。可在阶段页编辑设定、查看生成结果和处理待复审章节。重开作品后可按磁盘成果继续。

[当前页面操作](docs/novel/interaction.md#3-作品参数) · [作品文件](docs/novel/interfaces.md#3-作品文件) · [质量评估](docs/novel/development.md#3-质量评估)

六阶段 MVP 设计中，见[目标与范围](docs/novel/requirements.md#2-目标与范围)和[开发路径](docs/novel/development.md#开发路径)。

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

[合并小说稿件](core/utils/combine.py) 将 `story/content/chapters/` 下的章节合成 Markdown。文件名优先采用作品标题，缺少标题时使用 `combined_novel.md`。早期作品见 [NovelWriter-Examples](https://github.com/EdwardAThomson/NovelWriter-Examples)。

## 项目历史

NovelWriter 最初创建于 NaNoGenMo 2024 活动（[已完成](https://github.com/NaNoGenMo/2024/issues/31)）。由于作者一度无法访问 GitHub 账户，第一版代码曾被推送到另一个仓库；账户问题现已解决，原始仓库可以在这里找到：[NovelWriter](https://github.com/edthomson/NovelWriter)。

早期版本还没有实现完整自动化，但已经成功生成了一部约 52,000 字的小说《Echoes of Terra Nova》。
