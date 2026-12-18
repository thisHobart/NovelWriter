# NovelWriter

## 项目简介

NovelWriter 是一个基于 Python 的综合性创作应用，借助大语言模型（LLM）帮助作者创作多种类型的长篇小说和短篇故事。应用使用 PySide6 图形界面，用于管理作品参数、生成世界观设定、设计故事结构、规划场景以及撰写章节正文。

项目还提供智能体框架，支持多代理协同、多级质量审阅，以及统一的多后端 LLM 接口，可以将请求路由到托管 API 或本地 CLI 工具。

顶部提供**小说创作**、**短视频脚本**和[图片创作](docs/user_guide.md#图片创作)三个并列入口。图片创作通过 ComfyUI 运行 MiniMax H3 图片工作流，可从文字或本地图片开始，连续修改并另存 PNG。各工作区与主窗的关系见[项目架构](docs/architecture.md)。

## 题材

题材可从悬疑推理、恐怖、科幻、爱情中选，也可以自己写，例如「都市悬疑」「职场甜宠」「古风权谋」；主题和基调同样可选可改，预设跟着题材换。评审规则按题材里的关键词选择：法律、悬疑 / 推理、惊悚、恐怖、科幻、奇幻、爱情 / 言情、历史、西部；都不含时用通用规则。

## LLM 后端与模型

桌面版提供三个模型服务：**第三方 API（OpenAI 兼容）**、**DeepSeek 官方**、**千问官方**。
在左侧底部的「模型服务」下拉框选择服务，点击「配置」填写地址和密钥，通过「获取模型」查询列表后选择，或手动输入模型名，再保存配置。也保留 `.env` 配置方式。
当前选项会立即用于下一次生成任务，保存作品参数后也会记住该选项。
短视频在顶部「服务配置 → 生成模型配置」单独选择服务商，不影响小说；各服务商的地址、密钥和模型两边共用。

将项目中的 `.env.example` 复制为 `.env`，按需填写后重启程序。
源码运行时放在项目根目录；EXE 运行时放在 EXE 同目录。
完整变量说明、千问地域配置及旧 hosted-llm 配置兼容方式见 [模型服务配置](docs/API_CONFIGURATION.md)。

## 核心功能

首页提供「切换到短视频脚本」，支持文章导入、两阶段改写、可编辑分镜、资产提示词、左侧 LLM 对话及 Markdown 导出。「提示词 → 资产图片」可按视图调用 Images API 生图。「提示词 → 镜头」可手动导图，选择工作流后通过本地 ComfyUI 生成视频，用系统播放器打开。详见[短视频交互设计](docs/short_video/interaction.md)和[开发文档](docs/short_video/development.md)。

小说创作的结构、接口、界面行为和开发验证见 [docs/novel/](docs/novel/architecture.md) 下的四份文档。

- **自由填写题材**：题材按作者的写法进入提示词，评审规则按题材关键词选择
- **智能人物生成**：生成包含详细背景、关系和家族关系的人物
- **动态势力系统**：根据题材生成组织、机构、社会团体、邪教等不同类型的势力
- **按篇幅分幕**：短篇、中篇、短视频脚本用三幕，长篇用六幕；每档篇幅写明全篇字数、章数、每章场数和每场字数
- **高级地点系统**：根据题材生成不同类型的地点，例如科幻题材中的行星、奇幻题材中的城市、西部题材中的领地
- **完整人物弧光**：围绕人物目标、动机、缺陷和成长过程设计人物发展
- **故事弧整合**：将人物弧光、势力政治和地点叙事结合起来
- **灵活的输出格式**：按照章节组织方式生成完整稿件
- **智能体框架**：通过多代理编排和工具选择实现智能化工作流
- **多级审阅系统**：提供场景级、章节级和批次级质量分析，并追踪质量变化
- **自动章节写作**：根据场景计划自动生成章节正文并进行质量控制
- **质量分析**：提供带有可配置阈值和数据面板的质量趋势分析
- **模型服务**：支持自定义第三方 OpenAI 兼容 API、DeepSeek 官方和千问官方 API，可查询模型列表
- **服务选择器**：在左侧底部切换模型服务，并检查所选服务的配置

### 独立质量闸与真人盲测

章节总评由三份互不替代的判断组成：章节契约合规、只看正文与上一章结尾的读者盲读、现实合理性审阅。改进前后的稿件可以用配对盲测比较，主要指标是续读意愿。离线固定样例、真实模型探针和盲测的命令见[小说开发文档](docs/novel/development.md#3-质量评估)。

## 快速开始

如果你刚开始使用 NovelWriter，可以先阅读[用户指南](./docs/user_guide.md)，其中包含从零开始创建第一部小说的完整步骤。

## 示例作品

如果想了解 NovelWriter 能够生成什么样的内容，可以查看 [NovelWriter-Examples](https://github.com/EdwardAThomson/NovelWriter-Examples) 仓库。该仓库展示了使用本应用生成的完整小说和短篇故事。

精选示例：

- **《Echoes of Terra Nova》**：52,212 字，太空歌剧，使用 OpenAI o1-preview 生成
- **《Starbound Legacy: The Awakening》**：50,339 字，太空歌剧，使用 GPT-4o 生成
- **《Project Chimera: The Whisper in the Wires》**：88,681 字，太空歌剧，使用 Gemini 1.5 生成
- **短篇故事**：包括政治戏剧和人物驱动型故事

每个示例都包含从初始参数到最终正文的完整工作流输出，展示所有中间生成步骤，说明结构化创作方式如何帮助生成连贯的长篇故事。

## 安装与配置

1. **克隆仓库：**

   ```bash
   git clone https://github.com/EdwardAThomson/NovelWriter.git
   cd NovelWriter
   ```

2. **创建虚拟环境（推荐）：**

   也可以直接使用 IDE 创建和管理虚拟环境。

   ```bash
   python -m venv venv
   source venv/bin/activate  # Windows 使用 venv\Scripts\activate
   ```

3. **安装依赖：**

   ```bash
   pip install -r requirements.txt
   ```

4. **配置模型服务：**

   将 `.env.example` 复制为 `.env`，填写所用服务的密钥、实际模型名称及地址。
   详细说明见 [模型服务配置](docs/API_CONFIGURATION.md)。

5. **运行应用：**

   ```bash
   python main.py
   ```

## 工具脚本

### `combine.py`：合并小说文件

该脚本位于 `core/utils/combine.py`，用于将生成的章节 Markdown 文件合并为一个完整的 Markdown 稿件。章节文件通常位于 `current_work/story/content/chapters/`。输出文件会根据参数文件中的小说标题命名；如果没有找到标题，则使用默认名称 `combined_novel.md`。

## 文档

- **使用软件**　[用户指南](docs/user_guide.md) · [工作流程](docs/workflow.md) · [项目文件](docs/file_formats.md)
- **了解项目**　[需求分析](docs/requirements.md) · [架构设计](docs/architecture.md) · [交互设计](docs/interaction.md) · [接口设计](docs/interfaces.md) · [开发文档](docs/development.md)
- **修改具体模块**　从[文档索引](docs/README.md#模块级文档)进入小说、短视频或图片创作的专项说明。

## 故事生成流程

三个工作区的操作流程见[工作流程](docs/workflow.md)。

### GUI 工作流

通过界面标签页逐步完成创作：

1. **作品参数（`core/gui/pages/novel/parameters_page.py`）：**
   * 填写作品标题、题材、主题和基调
   * 选择故事篇幅（短篇 / 中篇 / 长篇 / 短视频脚本），分幕、章数和每场字数随篇幅确定

2. **生成世界观设定（`core/gui/pages/novel/lore_page.py`）：**
   * 根据作品参数生成势力和组织
   * 创建带有详细背景、关系的人物
   * 构建完整的世界观元素
   * 根据题材生成具有叙事作用的人物背景

3. **故事结构（`core/gui/pages/novel/structure_page.py`）：**
   * 创建人物弧光和势力弧光
   * 按分幕生成高层故事结构
   * 为每一幕或每一部分设计详细情节大纲

4. **场景规划（`core/gui/pages/novel/scene_plan_page.py`）：**
   * 根据故事结构生成章节大纲
   * 创建包含人物互动的详细场景计划

5. **章节写作（`core/gui/pages/novel/chapter_writing_page.py`）：**
   * 根据场景计划逐步生成章节正文
   * 单独审阅和改进每个章节

### 小说生成与检查

小说页面通过 `core/gui/pages/novel/services/step_runner.py` 调用现有阶段管线；完整流程和继续操作依据磁盘产物与契约判断进度。章节生成使用 `agents/writing/chapter_writing_agent.py` 和 `core/generation/chapter_generation_loop.py`，复用现有质量检查与待复审处理。

### 短视频脚本

从首页切换到短视频脚本，按原文 → 小说推文 → 视频推广文案 → 分镜 → 资产与镜头提示词继续。左侧对话可附带当前页面资料，用户可以核对后应用分镜修改建议或首尾帧候选。图生视频由独立媒体任务执行，可直接手动导图。工作流设置位于顶部「服务配置」。

当前说明见[文档索引](./docs/README.md)和[短视频工作台架构](./docs/short_video/architecture.md)，开发历史统一见[开发日志](./DEVLOG.md)。

## 技术架构

- `core/gui/main_window.py`：主窗，只放置和切换两个功能。
- `core/gui/pages/novel/`：小说创作的工作区、步骤栏和各阶段页面。
- `core/gui/pages/short_video/`：短视频工作区和页面。
- `core/gui/`（其余）：两个功能共用的主题、控件、后台任务和模型服务配置窗口。
- `core/common/`：两个功能共用的停止信号、项目文件锁和模型服务配置读写。
- `core/generation/`：小说各阶段生成、检查与保存。
- `core/short_video/v2/`：短视频项目、Agent Loop、提示词、聊天及导出。
- `agents/`：仍在使用的基础、审阅和章节写作智能体。
- `core/config/`、`core/utils/`：配置与工具函数。
- `tests/common/`、`tests/novel/`、`tests/short_video/`：按功能分开的回归测试。

### 目录结构

```text
NovelWriter/
├── main.py
├── agents/
│   ├── base/
│   ├── review/
│   └── writing/
├── core/
│   ├── common/
│   ├── config/
│   ├── generation/
│   ├── gui/
│   │   └── pages/
│   │       ├── novel/
│   │       └── short_video/
│   ├── short_video/v2/
│   └── utils/
├── docs/
└── tests/
    ├── common/
    ├── novel/
    └── short_video/
```

作品保存在用户选择的输出目录，具体位置与格式见[项目文件](./docs/file_formats.md)。

### 项目历史

NovelWriter 最初创建于 NaNoGenMo 2024 活动（[已完成](https://github.com/NaNoGenMo/2024/issues/31)）。由于作者一度无法访问 GitHub 账户，第一版代码曾被推送到另一个仓库；账户问题现已解决，原始仓库可以在这里找到：[NovelWriter](https://github.com/edthomson/NovelWriter)。

早期版本还没有实现完整自动化，但已经成功生成了一部约 52,000 字的小说《Echoes of Terra Nova》。
