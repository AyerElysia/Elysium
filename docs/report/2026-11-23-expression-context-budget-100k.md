# 主意识上下文压缩阈值调整为 100K

2026-11-23 在 Spark 调整 `config/models.toml` 的 `[tasks.expression].context_tokens`，从 200000 改为 100000。使用原加载器和实际压缩阈值计算函数，确认所有 6 个主意识候选均为 100000 token。容量提醒仍按 75% 比例计算，此次对应约 75000 token。TOML 结构比较确认只修改了这个字段。

北京时间 15:45，正常停止 Elysium 854019 并通过原 tmux 窗格启动 2487342。15:45:29 的启动日志加载快照 `09c1895c2ee54689`，与新配置计算的快照一致。健康接口正常，15:45:48 主动机会调度器接入。配置变更前副本位于 `data/runtime/expression-budget-100k-i48tj6nl/models.before.toml`，权限 0600。

15:46 核查时，NapCat 状态接口报告 QQ 未登录，反向 WebSocket 尚无连接。Elysium 健康状态与新模型路由快照正常。
