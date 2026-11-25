# Spark Elysium 无工具续轮空转调查（2026-11-19）

## 结论

此次是主对话 LifeChatter 的活锁：模型持续成功返回纯文本或占位文本，却不调用发送或等待工具；运行时把这些响应落账为独白，并不断安排下一次模型请求。它不是线程阻塞，也没有证据证明是本地工具注册整体失效。

主对话配置 `chatter.max_rounds_per_chat = 0` 明确表示无限轮。普通无工具响应分支没有独立的连续停滞预算，只有正数总轮数上限和提示词提醒。因此当模型不配合结束协议时，当前设计没有确定性的退出条件。这是防护覆盖缺口。

本次只做诊断、离线验证与文档留档；没有修改程序、配置、主体内容、正式数据库或进程状态，也没有向真实聊天发送消息或调用上游模型。连接时正式 Python Elysium 已退出。

## 范围与证据来源

- SSH 目标：`dgx-spark`，主机 `spark-f3b0`。
- 仓库：`/home/ayerelysia/Elysia/Elysium`，HEAD `a92e5dc0`；仓库已有其他任务未提交改动，包括 chatter 与 LLM 客户端，本次保留原状。
- 时间均为北京时间（UTC+08:00）；数据库和轨迹中的 UTC 时间按此换算。
- 日志：`logs/elysium-2026-11-19.log`。
- 请求轨迹：`data/training_data_lake/raw/2026-11-19.jsonl`。
- 当前主对话快照：只读查询 `data/life_storage/local.sqlite3` 的 `runtime_states`，`namespace=life_chatter.rolling_context`、`state_key=chat_global`。revision 7881，153 个 payload，最后更新 12:35:08.689。
- 文件系统的 `data/life_engine_workspace/runtime/consciousness/chat_global/rolling_context.json` 有 325 个 payload，是旧投影；此次结论以现役数据库快照为准。

## 经过

| 北京时间 | 已观察事实 | 来源 |
| --- | --- | --- |
| 12:20:50–12:20:52 | 仍能成功执行 `action-life_send_text` 并取得发送成功日志 | 当日日志；轨迹第 40 行 |
| 12:28:39 | 始源之地群聊触发主对话响应 | 当日日志 |
| 12:29:09–12:35:06 | 同一 `life_turn_occurrence_id` 连续产生 16 次主对话请求；全部 `success=true`，均无工具调用，其中 3 次返回 `__SUSPEND__` | 当日轨迹第 43–60 行中的 life_chatter 记录，间隔穿插心跳记录 |
| 12:30:18 起 | 主日志开始连续记录“纯文本独白，继续 loop”，随后反复说明将保持安静或声称没有工具 | 当日日志第 1626 行附近及后续 |
| 12:30:21、12:33:26 | 潜意识心跳调用主动休息，分别以 `self_pause_terminal` 正常结束自己的心跳工具循环；主对话仍继续 | 日志第 1630、1651 行附近 |
| 12:35:08 | 最后一次独白及快照落账；末尾保留重复的系统续轮提醒 | 日志第 1660 行；现役快照 |
| 12:35:12.447 | 收到 SIGINT 关闭信号 | 日志第 1663 行 |
| 诊断连接时 | 未发现正式 Elysium Python 进程；系统级 elysium.service 为 inactive | SSH 进程清单与 systemctl 只读查询 |
| 12:43:51；12:45 复核 | 调查期间出现新实例 PID 1038822，cwd 为同一仓库，父进程是私有 tmux `-L elysium`；独占 18000/8087。12:44:05 日志显示启动完成，12:44:07 NapCat 连接成功。该启动不是本次调查执行的操作，不能据此判断旧问题已修好 | ps、/proc、ss 与当日日志 |

## 防护为什么没有截住

1. **总轮数保护被配置为无限。** `config/plugins/life_engine/config.toml:529` 为 `max_rounds_per_chat = 0`；`plugins/life_engine/core/config.py:1187` 的 schema 和 `chatter.py:3528` 的读取逻辑都保留这一语义。默认值由 5 改为 0 的提交是 `25259846`（2026-09-12），并非今天临时变化。
2. **普通无工具分支仅提醒，不熔断。** `chatter.py:6775` 附近进入 `if not call_list`；纯文本会保留为意识活动。`:6828` 增加 `follow_up_rounds`，`:6829` 只有 `max_rounds > 0` 才检查总上限；`:6846–6864` 追加提醒，`:6866–6869` 转为 FOLLOW_UP 并返回 `Success("follow-up scheduled")`。纯文本独白也走这个分支，“连续空响应”的日志文案不能理解为只有零字符响应。
3. **重复工具/失败工具防护没有适用对象。** `chatter.py:6958–6973` 统计真实工具执行失败，`:7223–7252` 去重工具名和参数；本次工具列表为空，没有工具签名或失败回执可计数。
4. **看门狗检查存活和耗时，不检查是否取得业务进展。** `src/core/transport/distribution/loop.py:159` 每个 tick 喂狗，`:295–297` 对 Success 安排下一 tick；`chatter.py:3562–3605` 在等待模型时持续喂狗，`:3607` 的预算只约束单个模型轮。每轮几十秒内成功返回并重新取得预算，累计六分钟空转不等于单轮超时。
5. **心跳防护与主对话不共用。** `plugins/life_engine/service/core.py:11116–11134`、`:11248–11288` 的 `consecutive_no_progress` 等计数只属于心跳工具循环。本次两次 `self_pause_terminal` 是心跳正常结束，不会终止 LifeChatter 的 FOLLOW_UP。
6. **检查点维护有独立上限，但这不是维护失败。** `chatter.py:215`、`:6221`、`:6770–6799` 的四轮维护预算只在 `compression_turn_required` 为真时生效。本次普通无工具分支持续运行，不能据此声称所有循环都有四轮保护。

## “没有挂载工具”是否属实

现有证据不支持直接采信模型这句自述：事故的每次轨迹仍保留一个包含 40 项工具的 ROLE.TOOL payload，与此前成功发送的请求数量一致。所有事故请求使用配置名 `gemini-3.8-flash`、provider `A6Gemini`，没有进入 fallback。

本地发送链也没有发现本次分支会清空工具：`src/kernel/llm/request.py:805–835` 将 trimmed payload 交给客户端；同一份输入在 `:678` 附近记录轨迹；`model_client/openai_client.py:313–317` 收集工具，`:1246` 转换，`:1275–1280` 把非空工具放入 `params["tools"]` 并使用 `tool_choice="auto"`，`:1368` 发送。该模型没有开启 tool-call compatibility 模式。已检查的既有未提交改动没有改变这条工具挂载链。

但耐久轨迹将实际 schema 简写成 `[tool]`，只能证明工具项数量和存在性，不能据此证明每项定义内容完全一致。真实请求体只存在请求检视器内存队列（`request_inspector.py:548–579`），进程退出后无法取回。因此，上游是否忽略工具或改变路由，尚未证实。

供应商排查线索：事故前一次成功请求报告输入 470,308 tokens、没有 provider request ID；事故请求报告约 29k–46k 输入 tokens，并持续有 32 位十六进制 request ID。上下文变化和供应商计量均可能影响这些数字，不能仅凭差异断言换模。首尾事故上游 ID 为 `0968d4b853b67cd4af373921ef886efd` 与 `7e63789088546167b0197864728a05bc`。该 provider 直连外部服务，事故流量不经过本地 New API。

## 验证

现有 `test/plugins/life_engine/test_chatter_prompt.py:3564` 使用 `(limit, rounds) = (5,4), (0,4), (0,99)`，明确要求正数上限返回 Wait，而 0 即使第 100 次空响应也返回 Success、继续 FOLLOW_UP。它验证的是目前的无限续轮行为，没有覆盖无限任务模式下独立的连续无工具预算。

已在远端仓库运行现有的三个隔离用例，结果为 **3 passed in 0.65s**。命令如下，使用现有环境、离线、不更新依赖，并禁用 pytest 缓存；未读读取、快照保存和模型响应均使用 fake，没有真实模型请求、对外发送或正式存储写入。

```text
/home/ayerelysia/.local/bin/uv run --no-sync --offline python -B -m pytest test/plugins/life_engine/test_chatter_prompt.py::test_life_chatter_empty_turn_continues_loop_until_max_rounds -q --no-cov -n 0 -p no:cacheprovider
```

因此“测试通过”在此表示现有无限续轮语义被复现，不表示防空转能力已经修好。无代码变更，不需要重启验收；本次也未进行全仓测试。

## 修复建议与待决事项

- 为普通主对话增加独立、可配置且有界的连续无工具续轮预算或退避。允许正常长任务无限轮，不应同时允许无工具响应无限占用模型资源。
- 预算耗尽时保存完整独白和活动来源，记录明确技术停止原因，让出全局 runtime 并保留待处理工作；不要删除历史、代写主体回复或伪造主体选择了等待。
- 新输入、显式重试和恢复时应有确定的计数及退避规则，防止刚收束又被同一批旧工作立刻唤醒。
- 补充纯文本、空文本、SUSPEND、跨步续轮、恢复和正常工具进展的定向测试；保留 `max_rounds_per_chat=0` 的合法长任务语义。
- 如需确认模型为什么突然停止调用工具，需要供应商用上述 request ID 核查实际接收的 tools 和路由。当前能确定的是本地防护缺口，不能确定供应商侧的触发原因。

本次没有执行代码修复、进程重启或供应商侧追查。调查期间外部启动的新实例已按上表记录，不能当作防空转修复验收。此报告为新增工程文档，可单独删除或修订；本次没有改变运行状态，也没有提交或推送。

## 12:54 修复与上线验收

用户随后授权修复。主对话新增独立的连续无工具轮数预算，阈值为 3。普通模型响应有结构化工具调用时重置计数。纯文本、空响应和 `__SUSPEND__` 均计数。达到上限后，模型活动先按原协议落账，运行时记录 `chatter_no_tool_round_limit`，释放对话占用并等待新消息。已纳入历史的首批输入与仍在未读队列的后续输入沿用现有确认规则。主体发送和主动等待仍由模型调用相应工具。普通表达提示和续轮提醒已使用实际注册的 `action-life_send_text`。

Spark 离线通过 147 项主对话、等待状态和看门狗相关测试。新增用例覆盖三种无工具响应、工具续轮重置、独白先落账、停止后释放 owner，以及没有新输入时保持等待。Ruff F/E9 和 `git diff --check` 通过。

上线前检查了原 Python PID 1038822、父 tmux PID 1038821、仓库目录、监听端口和手工 systemd 单元状态。检查时无活动聊天流，检视器无模型请求。12:53:33 向 PID 1038822 发一次 SIGTERM，12:53:36 已完成关闭并释放 18000 和 8087。初次等待以 PID 是否存在判断退出，误把已退出但仍显示为 `Z` 的进程视为未退出，增加约 30 秒等待。确认 pane 已退出、旧 PID 无运行能力且两端口空闲后，12:54:28 在同一 tmux pane 通过原入口单次启动 PID 1072331。12:54:41 应用与主对话驱动完成启动，12:54:42 QQ 连接恢复，健康检查返回 `ready/alive=true`，两端口均由新 PID 独占。启动窗口无 ERROR 或 CRITICAL。

主对话滚动快照在新进程启动前后均为 revision 7881，SHA256 一致。启动验收截至复核时真实模型请求数为 0。防空转行为由离线回归验证，上游为什么停止工具调用仍待供应商侧证据。本次代码和架构文档保留在 Spark 工作树，未提交或推送。若需撤回，按本轮三个文件的具体改动单独反向应用，保留已有未提交改动，再沿原 tmux 入口单次重启。

## 13:20 正文越过工具协议的复查

13:20:14、13:21:38、13:22:15 三次主对话由 `A6Gemini / gemini-3.8-flash` 成功返回，耐久模型轨迹分别记录 117、210、148 字的 `response.content`，没有结构化工具调用。退出前从请求检视器确认三次请求各含 40 项工具。进程随后退出，无法再读取检视器的完整请求详情。客户端默认使用 `tool_choice=auto`，表达模型配置未启用工具兼容层。同期独立心跳模型仍能返回结构化工具调用。

主对话将直出的 assistant 正文记录为独白，发送工具才产生 QQ 投递。模型纯文本响应被请求层当作成功，所以不会触发备用模型。三轮保护于 13:22:18 记录 `chatter_no_tool_round_limit` 并收束。

使用现有 OpenAI SDK 对该渠道发送合成请求，只传两个测试工具和固定测试字串。`auto` 返回 `finish_reason=stop`、65 字符且无工具调用。明确指定 `action-life_send_text` 也返回 `stop`、87 字符且无工具调用。`required` 尝试在 20 秒内未收到响应。工具没有被执行，未向任何聊天发消息。本次可以复现渠道未遵循工具调用约束，供应商内部路由原因仍不明。没有在此次核对中切换模型配置或重启实例。

## 13:48 切换主对话模型

用户随后要求使用 `gpt-6.2-sol`。仅调整 Spark `config/models.toml` 的 `[tasks.expression].models`，将 NexusAI 的 `gpt-6.2-sol` 设为首选，Gemini 移至候选末位。原顺序与文件校验值保存在 Spark 的 `/home/ayerelysia/Elysia/.model-switch-receipts/expression-20261119T134707+0800.json`。可以按该记录恢复原顺序并使用原入口单次重启。

使用实际 `LifeSendTextAction.to_schema()` 与合成输入请求 `gpt-6.2-sol`。返回 `finish_reason=tool_calls`、一个 `action-life_send_text` 调用和空 assistant 正文。必需参数齐全，正文为测试字串。该调用未执行。

重启前核实原 PID 1240378、工作目录、私有 tmux pane、独占监听和无活动聊天流。13:47:59 发送一次 SIGTERM，13:48:04 在原 pane 通过单次入口启动 PID 1257022。模型注册表日志确认加载了校验值 `0fd43953d9cf0c93`，该配置经注册表解析后的 expression 首选为 `gpt-6.2-sol`。13:48:15 启动完成，13:48:17 QQ 连接恢复，健康检查正常。滚动快照 revision 7884 在启动前后的校验值一致，启动窗口无 ERROR 或 CRITICAL。真实 QQ 发言尚未参与本次验收。
