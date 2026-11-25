# 主意识试用 MiniMax M3.1 Flash

2026-11-23 在 Spark 将 `minimax-m3.1-flash` 接入 `expression` 首选，通过现有 A6 通道。上游流式响应报告 `minimaxai/minimax-m3.1-flash`。用 Elysium 客户端和合成短提示测试原生工具调用，指定 `reasoning_effort=low` 的测试在约 17.9 秒完成，返回预期的工具名和参数。现有候选保留原有相对顺序，作为回退。任务输入预算为 100000 token。参数参考 [MiniMax OpenAI 兼容 API](https://platform.minimax.io/docs/api-reference/text-chat-openai.md)。

北京时间 16:08，Elysium 从 2487342 切换到 2522618，加载新路由快照 `1074a4d7a987c90e`。健康接口正常，16:08:49 主动机会调度器接入。配置变更前的私有副本在 `data/runtime/expression-minimax-flash-x1nwcii2/models.before.toml`。

16:09:26 的实际主意识请求 `#3` 命中 `minimax-m3.1-flash`，检视器确认 `extra_body.reasoning_effort=low`。请求输入估算 64707 token，成功返回原生 `action-life_send_text` 调用。
