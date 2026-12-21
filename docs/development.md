# NovelWriter｜开发文档

这里维护开发环境、工程边界、公共验证与发布步骤。修改单个工作区时，结合[小说](novel/development.md)、[短视频](short_video/development.md)或[图片创作](image_creation/development.md)中的专项说明。

## 1. 启动与环境

以下 PowerShell 命令在仓库根目录执行。开发基线为 Python 3.11 和 PySide6。首次安装时按[依赖清单](../requirements.txt)获取依赖。

```powershell
# 仅在还没有项目虚拟环境时创建
py -3.11 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt

# 已安装依赖后直接运行
.\venv\Scripts\python.exe main.py
```

启动界面和运行公共测试无需提交真实生成任务。需要调用服务时先核对[模型配置](#模型服务配置)。测试使用临时作品和独立设置，避免修改日常作品、注册表设置或真实密钥。

### 模型服务配置

在[文字模型配置](interaction.md#5-文字模型配置)中保存后立即生效。读取顺序为已保存的当前服务设置、系统环境变量、`.env`。查询模型和测试连接的请求规则见[接口设计](interfaces.md#模型列表与连接测试)。

- `llm_settings.json` 按服务保存连接信息。短视频的校验模型和生图 API 在其中各有独立配置节。该文件包含密钥，不要提交或分发。
- 也可将 `.env.example` 复制为 `.env`，填写配置后重启。源码版从项目根目录读取配置，打包版从 EXE 所在目录读取。未在界面保存过的服务沿用环境配置。
- 分发时只提供 `.env.example`，由使用者填写本机配置。

| 界面选项 | 密钥 | 服务端实际模型 | API 地址 |
| --- | --- | --- | --- |
| 第三方 API | `HOSTED_LLM_API_KEY`，无鉴权服务可留空 | 必填 `HOSTED_LLM_MODEL`，可获取后选择 | `HOSTED_LLM_BASE_URL`，支持完整 HTTP/HTTPS 地址 |
| DeepSeek 官方 | `DEEPSEEK_API_KEY` | `DEEPSEEK_MODEL`，默认 `deepseek-flash` | 固定 `https://api.deepseek.com/v1` |
| 千问官方 | `DASHSCOPE_API_KEY` | `QWEN_MODEL`，默认 `qwen-plus` | `DASHSCOPE_BASE_URL`，默认北京 `https://dashscope.aliyuncs.com/compatible-mode/v1` |

第三方 API 也兼容旧 hosted-llm 配置：`HOSTED_LLM_URL=127.0.0.1` 配合 `HOSTED_LLM_PORT=8000`，
会组成 `http://127.0.0.1:8000/v1`。填写完整 `HOSTED_LLM_BASE_URL` 时优先使用该值，
地址应止于 API 基础路径，省略 `/responses` 和 `/chat/completions`。

文字服务的 `protocol` 可选 `responses` 或 `chat`。旧记录缺少该字段、仅配置环境变量或新增服务时，默认使用 `responses`。[协议适配层](../core/common/api_protocol.py)根据配置选择请求路径，失败时不切换协议。保存配置时，命名服务列表与当前使用的第三方服务副本在同一次写入中更新。

千问的密钥地域必须与地址对应，也可填写百炼控制台提供的业务空间专属地址。
实际模型名称可在 `.env` 中更换，不必重新打包。

状态显示「配置已就绪」表示本地字段检查通过，并不表示远端密钥或服务已连通。
「配置不完整」时将鼠标悬停在状态或服务选项上，可查看缺少的变量或地址错误。
任务期间服务选择及配置按钮被锁定；完成、失败或取消后恢复。

官方接口依据：[DeepSeek](https://api-docs.deepseek.com/zh-cn/)、
[千问 OpenAI 兼容接口](https://help.aliyun.com/zh/model-studio/compatibility-of-openai-with-dashscope)。

## 2. 工程位置与依赖检查

| 要修改的内容 | 从这里开始 |
|---|---|
| 启动、应用样式、主窗 | [main.py](../main.py) → [app.py](../core/gui/app.py) → [main_window.py](../core/gui/main_window.py) |
| 工作区公共约定 | [feature.py](../core/gui/feature.py)、[公共接口](interfaces.md) |
| 共用界面和后台任务 | `core/gui/` 中的主题、图标、控件、任务执行器和模型配置窗口，设计见[共用界面](interaction.md#4-共用界面) |
| 停止信号、文件锁、服务设置与工具 | `core/common/`、`core/utils/` |
| 小说创作 | [工作区入口](../core/gui/pages/novel/workspace.py)、`core/gui/pages/novel/`、`core/generation/`，见[小说代码入口](novel/development.md#1-代码入口) |
| 短视频脚本 | [工作台入口](../core/gui/pages/short_video/workbench.py)、`core/gui/pages/short_video/`、`core/short_video/v2/` |
| 图片创作 | [工作区入口](../core/gui/pages/image_creation/workspace.py)、`core/image_creation/` 和[专项验证](image_creation/development.md) |

[边界检查](../tests/common/test_feature_boundaries.py)扫描应用、业务和工具脚本的导入。工作区之间禁止互相导入，共用层不能引用业务模块，主窗从登记的入口装载工作区。

**排查边界报错**　先确认检查器把源文件和目标文件分别归到哪一层。未匹配路径目前默认归到小说模块。`tools/asset_prompt_chat_eval/` 和 `tools/shot_chat_eval/` 归入短视频模块。新增模块时要覆盖入口、业务、界面及配套工具，避免漏分或直接跳过整个目录。

## 3. 按变更范围验证

```powershell
# 主窗、配置、共用控件、文件锁和模块依赖
.\venv\Scripts\python.exe -m pytest tests/common -q --tb=short

# 按工作区验证
.\venv\Scripts\python.exe -m pytest tests/novel -q --tb=short
.\venv\Scripts\python.exe -m pytest tests/short_video -q --tb=short
.\venv\Scripts\python.exe -m pytest tests/image_creation -q --tb=short

# Windows 无屏环境下的全量回归，确保 Qt 能找到系统字体
$env:QT_QPA_PLATFORM = "offscreen"
$env:QT_QPA_FONTDIR = "$env:WINDIR\Fonts"
.\venv\Scripts\python.exe -m pytest tests -q --tb=short
```

| 变更 | 主要核对项 |
|---|---|
| 主窗和通用交互 | [主窗测试](../tests/common/test_app_shell.py)覆盖切换、任务停止、关闭和服务选择。对照[项 03～05](requirements.md#3-使用场景与验收标准)，补查表单取消与控件恢复 |
| 工作区内部 | 用对应模块测试核对加载、编辑、保存、重开和异常恢复。小说和短视频分别对应项 01、02。小说回归覆盖[文 01～10](novel/requirements.md#3-使用场景与验收标准)、[按需申请查阅](novel/development.md#100-按需申请查阅)及[章节动态管理](novel/development.md#110-章节动态管理)。后续见[小说模块分版本验证计划](novel/development.md#1x-分版本验证计划设计中) |
| 共用服务或存储 | 先运行公共测试，再验证实际使用这些能力的工作区，核对失败时其他项目和设置未变 |
| 图片创作接入 | 项 06、07 覆盖主窗接入和隔离。模块内按[图片验收场景](image_creation/requirements.md#3-使用场景与验收标准)分别记录模拟调用、真实 ComfyUI 和打包后的验证结果 |

测试报告注明运行范围、失败原因和未验证项。真实模型调用可能计费，真实媒体任务会使用显卡和磁盘。模拟服务通过只能证明请求、状态和错误处理符合预期。

## 4. 新增工作区时检查什么

1. **范围**　先在[项目需求](requirements.md)说明新入口的使用者、独立完成的任务和对原有功能的约束。业务验收放在模块目录。
2. **边界**　按[架构设计](architecture.md)确认数据归属和共用能力。在边界检查中登记模块路径和允许主窗访问的入口，核对现有模块没有新增反向依赖。
3. **接入**　实现工作区约定，更新主窗可识别的入口与切换路径。验证首次进入、再次进入、取消离开、停止、退出，以及缺少可选服务时仍能进入其他工作区。
4. **交付**　补模块测试与主窗回归，检查打包资源。更新[文档索引](../README.md#文档索引)和用户入口说明。功能真正可用后，再将「设计中」改为当前行为。

## 5. Windows 打包

打包工具单独安装。使用同一虚拟环境和[打包清单](../NovelWriter.spec)构建单文件程序。

```powershell
.\venv\Scripts\python.exe -m pip install pyinstaller
.\venv\Scripts\python.exe -m PyInstaller NovelWriter.spec
```

在独立目录中启动 `dist/NovelWriter.exe`，检查应用图标、工作区切换、模型配置、分镜 Skill 和随附工作流。新增图片模板时把资源加入清单，验证离开开发机路径仍能加载。应用包不分发用户项目、密钥或本地 ComfyUI 模型。

## 6. 文档维护

[根目录 README](../README.md#文档索引)负责快速开始和导航。项目及小说创作、短视频脚本、图片创作分别使用同名的五份文档，一级标题统一为「范围｜文档类型」。

| 文件 | 维护内容 |
|---|---|
| `requirements.md` | 用户问题、目标、范围、验收场景、待确认事项与后续方向 |
| `architecture.md` | 模块边界、依赖、数据流和设计取舍 |
| `interaction.md` | 用户入口、操作顺序、反馈和异常处理 |
| `interfaces.md` | 调用、输入输出、数据结构和保存格式 |
| `development.md` | 开发环境、代码位置、测试方法、关键验证结论及限制 |

单个工作区的问题只更新该模块受影响的文档。涉及主窗、共享服务或模块间协作时同步项目级约定。规则只在一处维护，其他文档使用相对链接。新入口交付后再更新快速开始。

将方案标为「设计中」，区分已有行为、候选功能和待验证效果。保留可复现的验证条件、结论和未通过项。逐次修改过程查 Git 历史。整理前的路线图、开发日志与专项实验原文保存在提交 `1b7ccbd` 中。用 `git ls-tree -r --name-only 1b7ccbd` 查找旧路径，再用 `git show 1b7ccbd:路径` 读取内容。

整理后检查文档内相对路径与标题锚点，检索旧文件名是否仍出现在代码注释、测试或脚本中。只改文档和注释时无需启动真实模型或媒体服务。
