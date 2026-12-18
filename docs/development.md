# NovelWriter｜项目开发文档

这里维护开发环境、工程边界、公共验证与发布步骤。修改单个工作区时，结合[小说](novel/development.md)、[短视频](short_video/development.md)或[图片创作](image_creation/development.md)中的专项说明。

## 1. 启动与环境

以下 PowerShell 命令在仓库根目录执行。开发基线为 Python 3.11 和 PySide6。[依赖清单](../requirements.txt)包含 Git 来源的依赖，首次安装需要可用的 Git 和网络。

```powershell
# 仅在还没有项目虚拟环境时创建
py -3.11 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt

# 已安装依赖后直接运行
.\venv\Scripts\python.exe main.py
```

启动界面和运行公共测试无需提交真实生成任务。需要调用服务时先核对[模型配置](API_CONFIGURATION.md)。测试使用临时作品和独立设置，避免修改日常作品、注册表设置或真实密钥。

## 2. 工程位置与依赖检查

| 要修改的内容 | 从这里开始 |
|---|---|
| 启动、应用样式、主窗 | [main.py](../main.py) → [app.py](../core/gui/app.py) → [main_window.py](../core/gui/main_window.py) |
| 工作区公共约定 | [feature.py](../core/gui/feature.py)、[公共接口](interfaces.md) |
| 共用界面和后台任务 | `core/gui/` 中的主题、图标、控件、任务执行器和模型配置窗口，设计见[共用界面](interaction.md#4-共用界面) |
| 停止信号、文件锁、服务设置与工具 | `core/common/`、`core/utils/` |
| 小说创作 | [工作区入口](../core/gui/pages/novel/workspace.py)、`core/gui/pages/novel/`、`core/generation/`、`agents/` |
| 短视频脚本 | [工作台入口](../core/gui/pages/short_video/workbench.py)、`core/gui/pages/short_video/`、`core/short_video/v2/` |
| 图片创作 | [工作区入口](../core/gui/pages/image_creation/workspace.py)、`core/image_creation/` 和[专项验证](image_creation/development.md) |

[边界检查](../tests/common/test_feature_boundaries.py)扫描应用、业务和工具脚本的导入。工作区之间禁止互相导入，共用层不能引用业务模块，主窗从登记的入口装载工作区。当前启动完整应用做验收的 `core/evaluation/lore_acceptance_probe.py` 另有明确例外。

**排查边界报错**　先确认检查器把源文件和目标文件分别归到哪一层。未匹配路径目前默认归到小说模块。`tools/asset_prompt_chat_eval/` 和 `tools/shot_chat_eval/` 归入短视频模块。新增模块时要覆盖入口、业务、界面及配套工具，避免漏分或直接跳过整个目录。

## 3. 按变更范围验证

```powershell
# 主窗、配置、共用控件、文件锁和模块依赖
.\venv\Scripts\python.exe -m pytest tests/common -q --tb=short

# 按工作区验证
.\venv\Scripts\python.exe -m pytest tests/novel -q --tb=short
.\venv\Scripts\python.exe -m pytest tests/short_video -q --tb=short
.\venv\Scripts\python.exe -m pytest tests/image_creation -q --tb=short

# 全量回归
.\venv\Scripts\python.exe -m pytest tests -q --tb=short
```

| 变更 | 主要核对项 |
|---|---|
| 主窗和通用交互 | [主窗测试](../tests/common/test_app_shell.py)覆盖切换、任务停止、关闭和服务选择。对照[项 03～05](requirements.md#3-使用场景与验收标准)，补查表单取消与控件恢复 |
| 工作区内部 | 用对应模块测试核对加载、编辑、保存、重开和异常恢复。小说和短视频分别对应项 01、02 |
| 共用服务或存储 | 先运行公共测试，再验证实际使用这些能力的工作区，核对失败时其他项目和设置未变 |
| 图片创作接入 | 项 06、07 覆盖主窗接入和隔离。模块内按[图片验收场景](image_creation/requirements.md#3-使用场景与验收标准)分别记录模拟调用、真实 ComfyUI 和打包后的验证结果 |

测试报告注明运行范围、失败原因和未验证项。真实模型调用可能计费，真实媒体任务会使用显卡和磁盘。模拟服务通过只能证明请求、状态和错误处理符合预期。

## 4. 新增工作区时检查什么

1. **范围**　先在[项目需求](requirements.md)说明新入口的使用者、独立完成的任务和对原有功能的约束。业务验收放在模块目录。
2. **边界**　按[架构设计](architecture.md)确认数据归属和共用能力。在边界检查中登记模块路径和允许主窗访问的入口，核对现有模块没有新增反向依赖。
3. **接入**　实现工作区约定，更新主窗可识别的入口与切换路径。验证首次进入、再次进入、取消离开、停止、退出，以及缺少可选服务时仍能进入其他工作区。
4. **交付**　补模块测试与主窗回归，检查打包资源。更新[文档索引](README.md)和用户入口说明。功能真正可用后，再将「设计中」改为当前行为。

## 5. Windows 打包

打包工具单独安装。使用同一虚拟环境和[打包清单](../NovelWriter.spec)构建单文件程序。

```powershell
.\venv\Scripts\python.exe -m pip install pyinstaller
.\venv\Scripts\python.exe -m PyInstaller NovelWriter.spec
```

在独立目录中启动 `dist/NovelWriter.exe`，检查应用图标、工作区切换、模型配置、分镜 Skill 和随附工作流。新增图片模板时把资源加入清单，验证离开开发机路径仍能加载。应用包不分发用户项目、密钥或本地 ComfyUI 模型。

## 6. 文档维护

项目级文档只维护影响整个软件的决定。模块文档记录操作细节和专项验证。链接到已有说明，避免复制同一套规则。分工见[文档索引](README.md#文档维护规则)。

待执行的计划放入[路线图](../ROADMAP.md)。实际完成的工作与验证证据写入[开发日志](../DEVLOG.md)，条目标明「公共」「小说」「短视频」或「图片创作」。
