# NovelWriter 文档

当前版本提供**小说创作**、**短视频脚本**和**图片创作**。查找已有功能从使用指南开始，规划或开发功能从下方项目级文档开始。

## 使用与配置

[用户指南](user_guide.md) · [当前工作流程](workflow.md) · [模型服务配置](API_CONFIGURATION.md) · [项目文件与保存格式](file_formats.md)

## 项目级文档

| 需要解决的问题 | 主文档 | 主要内容 |
|---|---|---|
| 软件服务于谁，哪些需求本期交付？ | [需求分析](requirements.md) | 产品目标、范围、整体验收场景与未决事项 |
| 新能力放在哪一层？ | [架构设计](architecture.md) | 主窗、工作区、共用层、任务与数据归属 |
| 用户如何在工作区之间操作？ | [交互设计](interaction.md) | 入口、切换、未保存内容、状态栏与控件 |
| 工作区如何接入主窗？ | [接口设计](interfaces.md) | 生命周期、后台任务、状态反馈和配置通知 |
| 如何启动、修改、验证与发布？ | [开发文档](development.md) | 工程位置、依赖检查、测试、工作区接入和打包 |

## 模块级文档

| 工作区 | 需求或现有流程 | 架构 | 交互 | 接口 | 开发与验证 |
|---|---|---|---|---|---|
| 小说创作 | [现有流程](workflow.md#小说创作) | [阶段与产物](novel/architecture.md) | [页面操作](novel/interaction.md) | [阶段和作品文件](novel/interfaces.md) | [开发与质量评估](novel/development.md) |
| 短视频脚本 | [现有流程](workflow.md#短视频脚本) | [工作台与任务](short_video/architecture.md) | [编辑、对话与媒体](short_video/interaction.md) | [内容和媒体](short_video/interfaces.md) | [开发与验证](short_video/development.md) |
| 图片创作 | [需求与验收](image_creation/requirements.md) | [工作区边界](image_creation/architecture.md) | [生成、改图和另存](image_creation/interaction.md) | [H3 工作流](image_creation/interfaces.md) | [开发与验证](image_creation/development.md) |

短视频的「资产图片」按资产视图生图，「镜头」使用图片生成视频。独立图片创作支持用户直接从文字或本地底图开始，无需建立短视频项目。

## 文档维护规则

| 变更类型 | 应更新的地方 |
|---|---|
| 新增工作区、改变数据归属或主窗行为 | 先在项目级说明目标、边界和整体验收，再在所属模块展开业务细节 |
| 单个模块新增能力 | 在模块目录记录需求与验收，按影响更新架构、交互、接口或开发说明。公共约定不变时无需重复编写 |
| 当前可用的入口、配置或文件格式变化 | 同步用户指南、工作流程和对应专题文档。未交付功能标明「设计中」 |
| 计划与验证结果 | [路线图](../ROADMAP.md)记录后续方向，[开发日志](../DEVLOG.md)保存已完成变更和验证证据 |

同一条规则只在对应主文档维护，其他位置用相对链接引用。实验和阶段计划放在所属模块目录，避免把尚未验证的结论写成已交付行为。
