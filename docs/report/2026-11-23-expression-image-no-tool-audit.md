# 图片会话中主意识只返回独白

2026-11-23 北京时间，在 Spark 核对检视器和生命事件账本，范围为 MiniMax 切换后至 17:16。

- 已完成的 8 个 MiniMax 请求均带 `reasoning_effort=low`，其中 4 个返回独立 `reasoning_content`，4 个未返回该字段。MiniMax 的 [官方工具调用说明](https://platform.minimax.io/docs/guides/text-m3-function-call.md) 说明按需思考，简单工具调用可能省略这个字段。Elysium 的「思考」栏展示实际取到的该字段。
- 17:02 起相关请求包含一张原生图片。试跑时 MiniMax 在本地登记为文本模型，因此媒体能力筛选把它排除，实际路由到 Gemini。17:04 曾由 Gemini 3.8 Flash 返回发送工具，平台发送确认位于账本 348362。
- 截图中的主意识请求 #36、#37、#38 走 Gemini Hydrogen，`tool_choice=auto`，实际提交 42 个工具，包含 `action-life_send_text` 和 `action-life_pass_and_wait`。三轮都只返回短正文，工具调用列表为空。#38 收到连续两轮无工具的提醒。17:08:17 触发三轮上限，没有将这些内部独白作为外部消息发送。事件位置 348370–348373 属同一轮。
- 17:06:06 丢失的是滚动上下文写入租约（epoch 6193）。#37、#38 在该日志之后仍实际发出，带同样的工具列表并收到了模型正文。租约异常与模型返回中缺少工具调用可分别核查。
- 用本地生成的合成图做了单次低思考档 A6 原生请求。MiniMax M3.1 Flash 返回 HTTP 200，实际识别了图片并返回正确工具参数，同时观察到 11 个非空 `reasoning_content` 流片段，约 48.5 秒完成。生产配置和用户会话未因此改变。
