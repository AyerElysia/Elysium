# Spark 主意识切回 Gemini

- 2026-11-22 17:26 至 17:27，通过 Elysium 的模型客户端单独测试现有 A6Gemini 路由的 gemini-3.8-flash。合成请求取得完整的原生 life_send_text 工具调用（6.27 秒）。写回合成工具结果后，续轮正确读取回执（3.73 秒）。测试从未执行发送动作。
- 17:27:53 把 config/models.toml 的 expression 候选顺序改为 gemini-3.8-flash、gpt-6.2-sol、deepseek-v4.1-flash、gpt-6-sol、gpt-6-luna。解析前后配置并核对其它字段相同。旧配置备份于 data/runtime/model-route-backups/20261122T172753+0800-gemini-expression/models.toml，权限为 0600。回滚时可将 GPT 6.2 Sol 移回同一候选列表首位，验证配置后通过当前前台入口重启。
- 17:28 从已有 elysium tmux 窗格优雅切换进程。新 PID 3216290 载入模型配置快照 ee87c58aa719aca8，生命引擎及 16 个插件完成启动，NapCat 和 HTTP 监听恢复。运行中控制台查询 expression 确认首选 gemini-3.8-flash。
- 17:37:07，重启后的请求检视器记录主意识请求 #2 使用 gemini-3.8-flash（A6Gemini），包含 40 个工具及约 154,606 输入 token。17:37:35 轨迹记录模型调用成功，重试次数为 0。17:37:47 QQ 发送成功。17:17 的 gpt-6.2-sol 主意识请求发生在切换前。
