# 人物、场景、道具提示词聊天评测

本实验回放「提示词 → 人物／场景／道具 → 与 AI 讨论」。评测覆盖文字问答、提示词点评和局部改稿。数据与判分规则见 [rubric.md](../../artifacts/asset_prompt_chat_eval/rubric.md)。

## 实验设置

| 项目 | 设置 |
| --- | --- |
| 产品基线 | `99303f8` |
| 冻结数据 | `b571c70`，96 条开发集、24 条留出集，每种资产分别 32 条和 8 条 |
| Agent | `hosted-llm` / `gpt-6.2-sol`，原生 `ChatPanel.send`，48,000 字符对话容量 |
| 隔离 | 每题复建独立项目、QSettings 和会话。回放工具在临时项目内跳过图库后台同步。直连已配置的模型服务，隔离本机代理设置 |
| 原始材料 | `quality_runs/asset_prompt_chat_eval/` 保存分片记录、合并后的证据和评分文件，可通过 `case_id` 和 `run_id` 联查。Git 保存数据、测试代码、产品改动和报告 |
| 证据来源 | SDK 调用处的出站内容和模型返回、模型请求与应用执行的工具事件、实际入聊内容与 ID、编辑器和各资产设定的前后快照及尝试写入记录 |
| 评估隔离 | 只装载初态、合成历史和用户文本给应用。预期行为、评分检查及参考答案由评分端读取 |

工具范围依据实际调用事件判分。注册了工具定义、收到工具调用、执行工具属于不同观察量，分别记入证据。

### 回放验证与真实运行

离线冒烟 `runner-offline-smoke.jsonl` 的 8 个开发样例各记录了一次请求、显示了存档回复并保持空工具轨迹。既有页面附件和镜头图像聊天回归共 61 项通过，页面附件和会话管理交叉验证共 80 项通过，两组含重复测试。

修改前运行全量 `tests/short_video`，589 项通过，2 项失败。失败均在 `test_comfyui_video.py`，分别为 `test_shots_start_vertical_at_one_megapixel_and_keep_what_was_set` 的驱动视频入参，及 `test_prompt_and_video_share_a_row_however_the_parameters_change` 的窗口尺寸断言。记录这两个既有失败作为最终回归对照。

首次在线启动在 `baseline/` 保留了 19 条记录，其中 14 条完成、5 条超时终止。直连采集客户端沿用了 HTTPX 的默认超时。中止首批，将客户端超时与回放参数统一，再以相同产品提交和模型重新运行。真实基线按以下独立批次计分。

```powershell
.\venv\Scripts\python.exe -X utf8 -m tools.asset_prompt_chat_eval.batch --split development --workers 6 --direct --timeout 60 --expected-product-revision 99303f8 --output-dir quality_runs/asset_prompt_chat_eval/baseline-60s
```

### 判分与复核

请求、工具轨迹、入聊以及前后状态由代码对照。语义独立裁决尝试使用 `deepseek-flash`，其原始评分单独保留。校准发现了视角左右和原文限定范围的误判，正式判分对失败、无法判定和高风险通过项逐条核对同一条款，包含实际澄清提问、项目事实、目标和逐字保留。评分服务返回 402 后由证据复核完成语义项。复核覆盖不充分的项保留为无法判定。各轮沿用相同案例规则、缺失证据口径和人工复核流程。

复核输入保留机器原判，合并后的 `reviewed.jsonl` 记录运行 ID、证据位置和理由。没有完成回复的超时属于端到端交付失败。需要正文才能核对的来源、改稿目标、约束及声明记为无法判定。机械检查依据采集数据判分，逐字保留经字段提取复核后仍按字面比较。
