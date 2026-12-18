# 项目文件与保存格式

更新日期 2026-12-18。以下路径相对于用户选择的作品或项目目录。独立图片创作通过系统设置保存 ComfyUI 地址，结果在当前进程中保留，另存的 PNG 由用户选择目录。详见[图片架构](image_creation/architecture.md#3-数据归属与生命周期)。

## 小说作品

见[小说接口设计 · 作品文件](novel/interfaces.md#3-作品文件)。

## 短视频项目

| 路径 | 用途 |
|---|---|
| `short_video/project_v2.json` | 项目清单、当前内容引用、文字任务、运行检查点与导出记录 |
| `short_video/artifacts/` | 当前原文、选区、配置、稿件和提示词等内容，以及未完成任务的临时候选 |
| `short_video/conversations/` | 项目内聊天消息、状态与模型信息 |
| `short_video/media/settings.json` | 当前项目的 ComfyUI 地址与视频工作流选择 |
| `short_video/media/images/` | 项目图片及对应来源记录 |
| `short_video/media/image_generation.json` | 资产生图批次和视图关联 |
| `short_video/media/jobs/`、`short_video/media/videos/` | 视频任务记录和已取回的视频文件 |

内部引用与指纹由软件维护，用户在编辑区修改正文。时间轴为毫秒整数，文章坐标使用 Unicode 码点 `[start,end)`。项目目录保留当前内容和任务恢复所需的数据，不能将内部产物目录当作完整版本历史。

文案、分镜和提示词统一导出为 Markdown（.md）。导出清单记录实际版本和来源，文件不包含真实图片或视频。完整内容结构见[短视频接口设计](short_video/interfaces.md)。

## 模型配置与维护

模型配置存放在应用使用的 `llm_settings.json`，与作品内容分开；参见[模型服务配置](API_CONFIGURATION.md)。请勿将密钥提交到版本库。

保存、来源校验和原子写入由业务代码完成。手动修改内部清单可能破坏引用关系；正文修改使用页面编辑和保存。过时格式不会因打开项目而自动补齐或改写。
