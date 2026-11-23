# 2026-11-23 主意识重载故障与在意点随机浮现

19:17 重载生命引擎后，心跳通过新服务实例继续运行。19:23 飞书入站进入主意识时，会话驱动从缓存取出了旧插件的 Chatter。旧生命引擎已关闭主体存储。驱动重建生成器时仍取同一个旧 Chatter，约每五秒重复出现 `SelectedSubjectStorageNotStarted`。

会话管理器现在用插件注册表中的实例校验活动 Chatter。实例换代后，驱动关闭已退役的生成器、丢弃旧等待状态，并保留未读消息给新 Chatter。重载竞态也会在步进前和处理结果前检查。48 个会话驱动与管理器测试通过。

19:27 对 Spark 已核实归属的 Elysium 进程 2848998 执行完整重启，恢复流程进入进程 3222600。防复发修正通过测试后再次启动进程 3237276。19:32 已确认飞书适配器、生命引擎和主动调度器完成初始化，健康接口返回 ready。截至核对时没有出现新的 `SelectedSubjectStorageNotStarted`。原消息的实际回复仍需以飞书发送回执为准。

同次部署将 Spark 原四段在意点窗口改为直接随机抽取，`care_max_per_window = 1`。聊天消息不改变已保存的抽签。260 个生命引擎定向测试通过。旧配置备份在 `/home/ayerelysia/.elysium-life-engine-backups/config.before-random-care-20261123T112748Z-yxfpiqy8.toml`。

NapCat 容器在 19:23:11 重启，产生了新的 QQ 登录二维码。Elysium 在 19:32 已开启 OneBot 监听，截至核对时没有 NapCat 客户端连接。
