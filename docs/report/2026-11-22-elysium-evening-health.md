# Spark Elysium 晚间健康核查

2026-11-22 19:56 至 19:59（Asia/Shanghai）。核查 Spark 最近一小时的生产记录。

- Elysium 主进程 PID 3448594 持续运行，/api/v1/health 返回 HTTP 200、alive=true、state=ready。
- NapCat 于 19:13:16、19:49:19 先后断开与 Elysium 的 WebSocket。19:13:55 恢复第一次连接。第二次出现 OneBot 心跳超时，适配器自行恢复，于 19:52:34 连接成功。截至 19:59，当前 WebSocket 已建立，NapCat 自身登录状态接口返回 isLogin=true、isOffline=false。
- 截至核查，最近一次真实 QQ 入站为 18:33:01，主意识用 gemini-4-hydrogen 完成调用，18:34:23 确认 QQ 送达。该轮早于修改 low 的重启。当前进程暂无真实 QQ 入站。使用同一 A6Gemini 路由发出无外部动作的合成请求，gemini-4-hydrogen 在 reasoning_effort=low 下正确回复，耗时 3.13 秒。
- 19:08 和 19:40 两拍心跳分别于 19:08:25、19:42:14 完成，三次模型请求都有返回。心跳在选定数据库提交 v2 Session 修订 9441 与原始游标 347420，保存了 27 条原始页及 20 条原生工具结果。读取位置之后仅见本拍自己的活动，暂无待送的主意识事件。该时段未发现心跳循环耗尽或消息发生冲突。
- 证据来自 Elysium 日志、Inspector、生命事件与技术运行态数据库、NapCat 登录检查及上游合成测试。没有执行服务变更或对外聊天动作。上次重连后的真实 QQ 收发和 low 的线上行为仍待自然来信确认。
