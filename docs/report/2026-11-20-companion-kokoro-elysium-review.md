# Elysium 对照评估：Private Companion 与 Kokoro Bridge

2026-11-20（北京时间） · Spark 源码核查和合成样例验证

建议先修清空上下文边界，再把每次 QQ 回复从收到到投递的过程串成一条时间线。连续发消息时的短窗口合并，等时间线有基线后再做小范围试验。两个插件都适合参考行为和测试用例，Elysium 自己的模型、工具、记忆和调度继续走原有主链。

## 范围和结果

- Elysium：`/home/ayerelysia/Elysia/Elysium`，基线 `a92e5dc0`，核查的是 Spark 当时的实际工作树（含现存修改）。
- Private Companion：`/home/ayerelysia/Elysia/Others/astrbot_plugin_private_companion`，`e0102767`。普通回复复用 AstrBot 主链；可借鉴的是连续输入合并、单轮诊断和投递状态显示。
- Kokoro Bridge：`/home/ayerelysia/Elysia/Others/ndfc_kokoro_bridge`，`0351287`。它为 Neo-MoFox 的 NDFC 做上下文恢复、备忘、等待和预约，和 TTS 无关。
- 除本报告，未改代码、配置、运行数据或服务状态。没有执行真实 `/clearctx`，没有调用线上模型或发送 QQ 消息。以下对活跃链的风险判断来自源码；数据库历史缺口另有隔离样例复现。

## P0：让 `/clearctx` 在主对话里真正生效

Kokoro 在 `handlers/context_snapshot_handler.py:115–149` 比对会话清空标记，同时拒绝清空前开始的请求链写回旧快照。Elysium 目前有两条独立缺口：

1. `plugins/commands_plugin/commands/clear_command.py:41–47` 回复清空成功；`src/core/managers/stream_manager.py:806–848` 清空流内存消息并写入 `context_cleared_at`。普通单流历史加载会按该时间过滤（同文件 `332–338`），但 LifeChatter 的跨流历史先读取消息与 `ChatStreams` 元数据，再构造历史，未应用时限（`plugins/life_engine/core/chat_history.py:273–318,346–389`）。该入口也供 Router 和冷启动使用（`plugins/life_engine/core/chatter.py:4219,6315–6326`）。
2. LifeChatter 有自己独立恢复的滚动上下文，按实例存储和恢复（`plugins/life_engine/core/chatter.py:3171–3203,3301–3348`）。快照的单条 payload 只有 `role` 与 `content`，没有可验证的来源流和清空世代（`2880–2899`）。命令边界未参与这条链的恢复、在途生成与快照提交。

复现：用伪造查询给真实跨流历史收集函数传入某流的清空时间 `20`、该流在 `10` 和 `30` 的两条消息、另一流在 `18` 的一条消息。结果是 `pre-clear,other-stream,post-clear`，旧消息从全局历史入口漏回。另用合成 payload 调用实际序列化函数，确认输出字段是 `content,role`。未访问真实聊天数据库。

落地顺序：先让全局历史过滤每条来源流的清空边界，并覆盖数据库异常时的回退路径；再给新滚动上下文按完整对话轮次记录可信的来源流、世代及来源引用，发请求、执行未发出的可见动作、保存和恢复时统一校验。旧快照含无法判定归属的内容或混合流检查点时，隔离对应投影，不能靠聊天名猜归属或只拆出某个工具结果。已经发出的消息无需假装能撤回。对外只在约定范围确实生效后确认成功；清空的是运行上下文，权威事件、长期记忆和可审计归档仍保留。

验收：清之前的不再作为普通历史或旧快照自动注入；清之后的新消息正常；清空与生成/投递/写快照交错及进程重启后结果一致；目标流外可确认不相关的轮次不受影响；工具调用和结果保持完整配对；验证单流、分类和全量操作，也验证标记读取失败及旧快照升级。

## P1：给每次 QQ 回复一条可追溯的时间线，再补协议收口

Private Companion 的 `astrbot_host/core_reply_telemetry.py:553–603` 把工具执行和首末次发送分开计时，`:48–112` 保留缓存用量未知值。Elysium 已有 LLM Inspector（`src/kernel/llm/request_inspector.py:493–550`）、provider 尝试记录（`src/kernel/llm/request.py:908–969`）和平台投递状态（`src/core/transport/message_send/message_sender.py:195–251,310–344`）。11 月 11 日的排障记录（`docs/report/2026-11-11-qq-private-reply-delay.md:21–33`）测得单次私聊回复约 100 秒，其中约 62 秒只能归为模型和表达混合阶段；不能据此认定纯推理耗时。

在现有控制台增加只读、限量、按 turn/request/attempt 关联的视图：入站 → 排队／路由 → 模型请求与回包（流式且可取得时显示首字时间）→ 实际声明、回包及成功执行的工具数 → 发送／TTS 耗时 → 平台回执。明确区分模型正文没有工具、工具未声明、参数被拒、已经等待、发送被抑制、平台状态未知和平台接口确认。接口确认不等于对方已读。按 provider 比较纯正文和工具结果；没有首字时间、缓存或回执数据就显示未知。通用诊断只留阶段、计数、关联 ID 和原因码，不记录会话原文、思考、工具参数或 QQ 账号。

另一个待测的边界：有任意结构化调用会重置无工具轮数（`plugins/life_engine/core/chatter.py:6904–6905`）；当前特定平台动作有失败计数，但普通工具重复拒绝仍可能走默认续轮（`7259–7285,7654–7681`）。对无效工具名、参数不合法、被拒绝或反复重复且没有执行进展的轮次，单独设有界收口；有效工具执行、显式等待和新外部消息分别处理。验收至少覆盖纯正文、重复非法调用、有效多工具链、明确等待、发送成功及回执未知。外发仍须由爱莉调用授权的发送工具；任何失败都不自动转发模型正文或重发状态未知的消息。

媒体动作也有具体差异：合成语音和本地媒体走通用发送 API，只拿布尔值（`plugins/life_engine/core/chatter.py:885–904,1012–1020`）；通用 API 每次建随机消息 ID（`src/app/plugin_system/api/send_api.py:376–393`），不像文字动作明确携带调用归属并取回投递状态（`chatter.py:638–672,800–836`）。将主体主动选择的语音／图片并入同一归属、稳定投递键和状态返回契约，再以合成成功、明确失败和超时未知验证。语音合成优化与是否启用语音是另外的决定。

## P2：看数据，再试连续输入合并和按需回投约定

- Private Companion 用 `astrbot_host/private_debounce.py:260–288` 做单轮认领和有硬上限的静默窗口；其默认值见 `companion_v2/conversation/private_debounce.py:36–53`（1.5–4 秒，总计最多 8 秒）。Elysium 已会在发请求前合并新未读（`plugins/life_engine/core/chatter.py:4952–5029,6382–6387`）。先用观测判断连发是否经常多启模型或抢答；如确认，再仅对同一 QQ 私聊流、同一发送者的普通纯文本试验更短、有上限的窗口，在拿全局对话锁之前完成等待。每条消息仍独立落事件账本；只有模型唤醒合并。媒体、命令、引用、不同流以及其它明确的唤醒原因走原路径。以每组消息触发的模型次数、错位回复及首条确认投递的 P50/P95 决定是否扩大；时间参数由数据决定。
- Kokoro 会把预约原因原样回投（`scheduler.py:129–149`）。Elysium 已有 `life.inner_return`、`life.self_awaken`、`life.todo_reminder` 以及 Initiative；如需改善续聊，可把主体自己写下且尚有效的约定按来源、会话和权限注入现有一次性上下文后缀（`plugins/life_engine/core/context_assembly.py:131–169`）。不用第二套备忘库或随机主动问候。Kokoro 先消费预约再尝试唤醒（`scheduler.py:129–170`），不作为我们耐久执行的参照。
- 表达可选项：Private Companion 的整段 TTS 和首段／末段模式可用于排查多段串行成本。Elysium 已有显式 `life_send_voice` 和本地合成链，先测真实瓶颈。文字协议另有一处小问题：声明单次调用传一个字符串，但兼容路径可把内嵌 JSON 数组拆成多条，并会截去 `<br>` 后内容（`plugins/life_engine/core/chatter.py:546–563,683–689`）；优先让正常正文无损、行为与声明一致，再考虑显式分段。

两套项目仅提供设计与验收参考。保留 Elysium 的主体文件、统一事件与记忆、会话权限边界、主体决定是否说话，以及只能通过明确动作外发的规则。
