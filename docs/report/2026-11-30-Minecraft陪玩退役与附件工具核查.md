# Minecraft 陪玩退役验收与附件工具核查

2026 年 11 月 30 日，Spark。以下时间均为北京时间。

## Minecraft 退役

- 删除 102 份受版本控制的 Minecraft 专用插件、Mineflayer 客户端、Java 桥、Windows 输入侧车和定向测试文件。移除活动控制台的陪玩页面及状态、预检、启动、停止路由，撤掉游戏专用虚拟出站路由。共享场景测试使用独立的合成场景。公开 API 的旧只读策略字段继续报告 `minecraft_exported=false`，历史资料与只读工作区文件查询仍可用。
- 现有配置归档在 `/home/ayerelysia/.elysium-life-engine-backups/minecraft-retired-20261130-awD7bhkH/minecraft-config.toml`。工作区的 Minecraft 历史目录 12 个普通文件经前后摘要核对逐字节一致。权威事件历史留存，退役文档保留原正文与时间。
- 114 项控制台、场景装配、主意识、心跳、发送和 API 定向测试通过。Ruff E9/F、JavaScript 语法、Git 差异空白检查通过。
- 21:58:08 请求原 Elysium PID 3591934 优雅退出。21:58:19 启动 PID 66416，21:58:59 生命引擎和 15 个插件完成加载。两个监听端口均由 PID 66416 持有。旧控制台接口返回 HTTP 404，请求查看器返回 HTTP 200。组件实际装配得到主意识 35 项、普通心跳 25 项，直播和语音场景的共享能力通过验证。

- 当次验收时没有该 Session 的新自然请求（`life_chatter`）。
- 当次验收时没有该 Session 的新自然请求（`life_engine_heartbeat`）。

## `tool-nucleus_save_media`

这个工具允许主意识挑选当前会话里已经收到的图片、语音、视频或普通附件，另存到工作区。默认目标为最近的媒体，默认目录为 `received/`，也可选择消息 ID 与工作区相对保存路径。结果是路径、大小、SHA-256 和媒体类型。平台为接收而生成的缓存另有独立路径。

核查当前权威 Life Event 和较早兼容账本后，找到两次实际工具调用，对应 2026 年 9 月 11 日 05:38（账本 271961–271962）和 14:13（272877–272879）。前一次指定一条消息，后一次选最近图片。两次都返回「当前会话没有找到可保存的媒体/附件，或指定 message_id 不存在」。本次查询没有成功保存的工具回执。工具定义见 [LifeSaveMediaTool](../../plugins/life_engine/core/chatter.py#L1549)。
