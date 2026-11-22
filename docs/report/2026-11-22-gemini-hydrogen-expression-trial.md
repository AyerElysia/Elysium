# Spark 主意识试用 Gemini 4 Hydrogen

- 2026-11-22 18:17，A6Gemini 的模型接口列出 gemini-4-hydrogen。通过 Elysium 主意识现用的模型客户端和工具定义进行合成校验，原生 life_send_text 工具调用用时 6.63 秒，回填合成结果的续轮用时 2.98 秒。测试未执行发送动作。
- 约 182,198 本地估算输入 token 的图文请求在约 81 秒时超时。另一次近实际主意识长度的文本请求成功，约 148,994 本地估算输入 token，服务端报告 183,373，正确取回随机标记，用时 11.33 秒。短图文请求也正确识别图片，用时 10.8 秒。两次成功请求的上游响应均标明 gemini-4-hydrogen。
- 18:21:51 仅在 config/models.toml 登记 A6Gemini 直连的 gemini-4-hydrogen，并将其加入 expression 首位。原有模型保留顺序，gemini-3.8-flash 是第一候补。试用条目启用已验证的图片能力，本地窗口沿用主意识任务的输入和输出预算。配置快照摘要为 af331a468d75c2ca。切换前备份在 data/runtime/model-route-backups/20261122T182151+0800-hydrogen-expression/models.toml，权限 0600。需要回滚时可移除试用候选或恢复备份并重启。
- 18:22:37 通过原 elysium tmux 入口启动新进程 PID 3390822。
- 18:22:57 生命引擎与 16 个插件启动完成，QQ 接入和本地 HTTP 监听恢复。运行中控制台确认 expression 首选为 gemini-4-hydrogen。验收时请求查看器尚无重启后的主意识请求。

## Hydrogen 思考设置

- 18:37，A6Gemini 在 reasoning_effort=high 下返回独立 reasoning_content。另一条请求测试 Google 直接接口常用的嵌套 thinking_config，在本次 A6 响应中未得到可见思考。选用实际验证的 reasoning_effort=high。
- 同一主意识工具接口在 high 下返回思考及有效 life_send_text 调用，用时约 50 秒。合成工具回执的续轮约 10 秒并完成。续轮未返回独立思考字段。本次工具测试未执行对外发送。
- 18:39:44 只为 expression 中的 gemini-4-hydrogen 增加 reasoning_effort=high。配置快照 bfa6817dfcbb161a，备份在 data/runtime/model-route-backups/20261122T183944+0800-hydrogen-thinking/models.toml，权限 0600。18:39:56 通过原 elysium tmux 入口启动新 PID 3432541。
- 18:40:16 生命引擎和全部 16 个插件正常启动，QQ 接入及 HTTP 监听恢复。启动日志载入 bfa6817dfcbb161a，解析前后配置确认只有 Hydrogen 专属思考参数变化。验收时尚无重启后的主意识请求。
- 18:45:57 按用户要求将 Hydrogen 思考档位从 high 改为 low。仅此字段发生变化，配置摘要为 7f20b29f50f3e026。调整前备份在 data/runtime/model-route-backups/20261122T184557+0800-hydrogen-low/models.toml。18:46:26 原入口启动新 PID 3448594。
- 18:46:42 生命引擎和 16 个插件启动完成，QQ 与 HTTP 监听恢复。运行进程的启动日志确认载入 7f20b29f50f3e026。低档合成探测在 18 秒测试期限内未返回，待实际 QQ 请求核对。
