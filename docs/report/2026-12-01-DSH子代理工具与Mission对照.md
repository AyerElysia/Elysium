# DSH 子代理工具与 Elysium Mission 对照

2026 年 12 月 1 日在 Spark 对照 Elysium 当前工作树，并核对 DeepSeek Harness 官方 master 的固定提交 `841f76d3c51966375ebed9b25512ebce4ac02079`。以下默认配置特指官方 Web 的 `standard` 预设。核查对象是源码和官方配置，没有向运行中的爱莉派发测试任务。

## 派活与沟通

| 标准入口 | 模型怎么用 | 结果 |
| --- | --- | --- |
| `subagent` | 必填 `description`、`prompt`，可选 `name`。任务简报应自足。 | 在新子 Session 开始任务，启动受理后立即返回名称。 |
| `subagent_fork` | 同样给出任务简报，子级获得父级已结束轮次的一次性快照。本轮刚得到的链接、文件名或约束要写入简报。 | 子级在自己的 Session 继续，后续上下文各自增长。 |
| `list_agents` | 无参数。 | 查看本地可继续子代理树、名称、活动状态及容量。 |
| `send_message` | `agent` 选定同一树中的目标，`message` 给出补充、反馈或追问。 | 工作中的本地子级在下一步接收；空闲的可继续子级可启动新一轮。成功返回收件确认。 |
| `wait_agent` | 可选 `timeout_ms`。 | 等调用者自己收件箱的新输入，可以是子级完成、消息或用户引导。已有可报告的输入立即返回。 |
| `list_subagent_models` | 查询宿主允许的模型路由。 | 官方 Web Standard 为普通派工开放模型发现和可选模型选择；fork 默认沿用父级模型选择。 |

`interrupt_agent` 由控制插件实现；基础配置和 Web Standard 显式关闭它。常规委派默认最大深度为 1，可配置。根能并行派出多个子级。[官方标准预设](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/bundle/web-app/presets/standard.patch.yml#L86-L113) · [派活参数及返回值](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/subagent/tool-subagent/src/index.ts#L218-L286) · [控制工具](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/subagent/tool-subagent-control/README.zh.md)

## Worker 自己的工具

进程内的子级拥有自己的工具注册作用域。普通 spawn 在没有指定专用预设时采用父级活动的工具组合；部署可以给 spawn 配置专用预设。fork 沿用父级组合。创建时绑定工作目录与权限；多个子级可以指向同一工作区。文件改动对共享工作区的其他参与方可见。运行时限制可写范围、网络访问和需批准的操作。

| 官方 Web Standard 的例子 | 工具或条件 |
| --- | --- |
| 文件与搜索 | `read`、`read_image`、`glob`、`grep`、`write`、`edit`、`apply_patch`。图片支持与写入权限分别校验。 |
| 命令与后台作业 | Linux/macOS 的 `bash`，Windows 的 `pwsh`；作业由 `job_list`、`job_output`、`job_kill` 管理。 |
| 网页与工作习惯 | Web 提供方就绪时有 `web_search`、`web_fetch`；预设还可提供 `skill`、`todo_write` 等能力。 |
| 沟通 | 通过 `send_message` 发进度、提问题或联系同一树中的其他成员。 |
| 条件能力 | 能看到插件配置不等于任意子级都能执行操作。例如日程管理会在执行入口检查调用深度，普通子级不能创建定时任务。 |

任务名由派活方指定。同一个名字如 `chapter-check` 只负责寻址，不能据此推断“只读”或“可写”。[子级组装](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/subagent/subagent/src/child-agent.ts#L121-L205) · [标准配置](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/bundle/web-app/presets/standard.patch.yml) · [工具目录](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/docs/tool-catalog.zh.md) · [日程的深度检查](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/schedule/tool-schedule/src/index.ts#L298)

## 一次任务怎样结束

父级模型提交简报，运行时检查权限、容量与深度，创建子 Session 后把名称还给父级。子级自行循环读模型、选工具、看结果，再决定下一步。父级可以继续聊天或结束当前轮次。直接父级在线时，运行时把子级完成通知送到它的收件箱。终态区分正常完成、中止、输出达到上限、拒绝与执行错误。刚刚向父级发过最终消息时，通知可省略重复正文。完整工具过程保留在子 Session。有人继续追问时，本地子级可从保存的 Session 恢复；外部一次性执行的后端另有边界。

一次已接受的通知与跨进程重启后必达是两种保证。DSH 的离线父级不会仅为接收完成通知而被重建；尚未写入 Session 日志的内存收件箱输入，在崩溃后也不保证重放。[子级完成投递](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/subagent/subagent/README.zh.md) · [终态实现](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/subagent/subagent/src/continuation-messages.ts#L106-L174)

## 与爱莉的 Mission 有什么关系

Elysium 当前的 `nucleus_mission` 提供 `dispatch/status/cancel`。自动模式先由 Planner 把目标拆成依赖图，Scheduler 取已经具备执行条件的任务交给 Worker，再汇总结果。手动模式可直接给任务图。活动 Mission 保存在进程内，异步任务结束后由心跳收集结果。日常主意识与普通心跳的模型工具清单目前均未挂载 Mission。[派活实现](../../plugins/life_engine/agents/mission_tool.py#L138) · [任务调度](../../plugins/life_engine/agents/scheduler.py#L143) · [后台结果收集](../../plugins/life_engine/service/core.py#L7228)

DSH 将复杂协作单独处理。可选 Team 提供 `team_task_create`、`team_task_list`、`team_task_get`、`team_task_update`，任务变为就绪仍需明确联系执行者。复杂的批量并行和脚本汇总另有 `workflow`。[Team 工具](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/team/tool-agent-team/README.zh.md) · [Workflow](https://github.com/deepseek-ai/deepseek-harness/blob/841f76d3c51966375ebed9b25512ebce4ac02079/packages/workflow/tool-workflow/README.zh.md)

讨论建议：爱莉的 Plan 继续保存她答应做的事，Goal 负责推进；需要把一段有边界的工作交出去时，再开临时子 Session。以核对小说章节为例，心跳可以只交给 Worker 三个链接和核对标准，由 Worker 回传章节、来源和不确定项。心跳决定是否足以结案，并用已有持久 Session 邮箱向主意识报告成败。Worker 是否写入正式主体文件、是否对外发言，需要按爱莉已有的执笔权与渠道授权分别决定。
