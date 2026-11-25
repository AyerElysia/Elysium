# 老 Elysium 主意识输入与压缩只读审计（2026-11-12）

## 范围与数据身份

用户确认500K来自模型渠道的调用记录/账单。本次只读检查老Python Elysium，不使用DSH/ElyHarn数据代替：PID2474216、父2474214、上级tmux2474213，uid1000，cwd=/home/ayerelysia/Elysia/Elysium，.venv/bin/python main.py，自11月10日20:20:03运行。父仓代码基线a92e5dc0，仅Harness子模块已有dirty；规则SHA未变。没有新建模型请求、发消息、触发压缩、改配置、上下文或数据库，也未操作任何服务。

## 最近同次请求的体量

Inspector记录587，life_chatter，捕获北京时间16:47:32.915，trajectory完成16:48:43.830，模型Gemini-3.8-flash/provider NexusAI，request_id=req_041e17342ab74e46b0405d281f883878。19/19次当日life_chatter attempts按provider/model及完成时刻减latency对应Inspector，起始差42–74ms；不把失败和fallback合为一次。

本次79个messages、40个工具，无image/audio等多模态part。离线使用现有tiktoken0.12.0/cl100k_base计量；这不是Gemini官方精确tokenizer，不能替代渠道计费值。

| 组成 | 本地估算token | 其它计量 |
|---|---:|---|
| 系统正文 | 21,176 | 20,809字符、52,415 UTF8字节 |
| 系统message JSON | 21,621 | 与上一行是不同包装口径，不相加 |
| 历史user的role数组JSON | 36,658 | 含消息结构 |
| 历史assistant的role数组JSON | 39,314 | 含工具调用结构 |
| 历史tool的role数组JSON | 13,449 | 工具结果及结构 |
| 40个工具schema JSON | 18,035 | 63,000 UTF8字节 |
| 全部messages+tools整体compact JSON | 129,069 | 332,664 UTF8字节；整体重新编码，与分项数组的包装开销不同 |
| 完整captured params compact JSON | 129,102 | 332,775 UTF8字节 |
| Inspector internal payload估算 | 122,000 | 内部payload序列化口径，与最终wire JSON不同 |

params仅有model/max_tokens(8192)/temperature(.8)/parallel_tool_calls/tools/tool_choice等7键，没有可见额外大字段；网关内部处理不可见。系统正文约2.12万本地估算token，绝非把整条500K都当成系统提示词。

## 渠道用量与归属限制

trajectory归一化记录为prompt_tokens=515614、completion_tokens=29155、total_tokens=544769、cache_read_tokens=280555。缓存不是上下文释放，不能据缓存命中宣称相同输入已经压缩。用户账单500K是用户独立观察；账单的具体服务端request ID尚未取得，不能假设所有本地元信息已与账单逐字段一一对齐。

当日19次对照不是稳定倍率：同Gemini常规prompt/内部估算比约.748–.802，高组约2.846/3.335/3.888/4.226；D1约.656–.694。不能用固定换算把本地估算解释成渠道计费，也不能据此指责渠道虚报。最新587在已留存的当日42条attempt轨迹中无其它attempt重叠，最近另一完成早170.423秒；其它部分高值样本虽有heartbeat并行，其完成晚约42/49秒，未见相同usage三元组的直接交换证据。

源码没有把估算、cache、输出或重试加回prompt的路径。非流OpenAI响应直接提取usage（openai_client.py633–673、1372–1373）；误SSE兼容取最后非空usage（796–797）；真正流式路径不累计usage，而是未读相应尾块。request.py918–942直接使用prompt_tokens，cache另存，attempt_state避免同attempt重复落账。

但存在确切的潜在归属缺陷：registry.py107–121共享同一OpenAIChatClient实例，其_last_usage为单个可清空槽（openai_client.py950–962、1208、1373），request.py854–862经wait_for返回后再pop。锁仅保护单次读写，不能绑定并发create→pop整段。它可能串归属或丢用量；现有证据不足证明587实际发生。本链路没有为每请求独立保存原始HTTP usage，故515614目前只能严谨称为该轨迹所保存的上游归一化用量，不能称已独立抓到587的原始wire usage。

调查中曾将515614简称为“同次API实报”；后续源码补核发现上述归属与原始留档限制，最终结论按本节收紧。仍需用渠道原始request ID/usage核对真实差异，不用本地tokenizer冒充官方计量。

## 压缩确有产物，但现役路径与配置不一致

现役config/plugins/life_engine/config.toml文件mtime9月27日，明确配置stewardship=true、pressure_ratio=.75、trigger_chars=120000、target_chars=80000、min_recent_turns=2、max_rounds=0、snapshot320000、checkpoint32768B。代码实际chatter.py6424→4441–4467→trajectory.compact_request_payloads（439–470），仅按对话body字符触发，SYSTEM及工具schema前置保留、不参与该压缩。

实际调用把target固定为trigger//2=60000、保留最近4turn，没有使用配置的80000/2；force参数在chatter.py4461被丢弃。config的75% token压力说明并未接入当前主请求路径，chatter仅import build_context_pressure_notice而未调用。不能只读配置注释就宣称按token压力驱动的主体检查点已启用。

机械压缩仍在运行：trajectory.py303–323将旧工具结果超过800字符的内容截前200；336–376拼用户前120、助手/推理前160、工具参数前80字符形成compacted_trajectory_history。兼容context_compaction.py的no-op不是当前活跃入口，不能据其判断所有自动压缩都停用。

同次587按真实角色边界重建36turn，body文本+calls为112134字符/198773B，旧32组73323字符、最近4组38811字符（最新user36974字符）。现值低于120000触发阈值、高于60000代码目标；单次快照无法区分“之前压后未达标”和“压后再增长”，目标本来也非硬上限。该请求首user有2个compacted_trajectory_history开标记、1个闭标记，存在截断/嵌套痕迹，只能证明链里有机械压缩产物，不能当作两次压缩次数。

真正主体检查点通道也存在（context_stewardship.py2027–2128；chatter.py3043–3107），需主体亲写连续性、核actor/manifest/revision、先exact archive与持久快照成功，再替换；失败/stale保留旧链，提交结果未知进入recovery_required。同次587无checkpoint/control标记、无相关写检查点/read_context_group调用。11月10–12日daily日志及console尾部1MB范围没有找到成功、拒绝或维护上限记录；此范围内无主体检查点执行证据，不扩大为历史从未执行。

机械压缩实现没有before/after logger，调用方也忽略CompactionResult，因此现有日志无法直接恢复每次压缩的计数与达标情况。这也是可观测性缺口。

## 结论与后续归属

500K不是纯系统提示词大小。当前有旧机械压缩产物，但它是字符阈值/局部body处理，不是按总API输入token保证窗口目标；配置target/recent与现役调用不一致，主体token压力入口没有接好。本次不能把它描述为“完全没压缩”，也不能描述为“已按新检查点设计正常工作”。

需要分别修逐请求usage归属/原始计量留档，以及现役压缩与配置、主体检查点入口和结果观察。压缩修改涉及上下文连续性，不能以账单500K为由擅自截断或重写主体内容。本轮仅交付诊断，没有直接执行这些修复或压缩。

脱敏量化证据：/tmp/elysium-python-token-audit-x6frq6_8/audit.json，SHA256=8717bb080f729bfa9a5a145dbf70a1b8aba5b4fcda332eccb0f3307bf5d794f8；目录0700/文件0600，不含提示词、回复或凭据正文。本文不提交用户运行数据，报告保留原仓，未暂存、提交或推送。
