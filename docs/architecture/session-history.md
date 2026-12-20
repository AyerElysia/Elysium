# Session 记忆与 history

主意识和心跳沿用各自的滚动会话。需要补上缺失的经过时，可以从最近的一页往前翻，也可以沿原话、时间或引用找回当时发生的事。查阅只读，既不触发平台历史同步，也不确认消费、重发消息或重新执行记录里的工具。

## 一次回看的例子

有人问「刚才说到哪了」。先用 `history()` 看当前会话的最近一页。找到上个问题后，用 `history(around="那一条的 ref")` 看之后的回应。如果要核对一件事做了没有，改看 `history(view="activity", around="那一条的 ref")`。有 `turn_ref` 时再用 `history(open="该 turn_ref")` 查同一轮的输入、模型活动、调用和结果。工具请求、工具结果和平台交付凭据分别展示。平台确认不能推断为对方已读。

## 入参与返回

模型只见一个裸名 `history`。完整契约见 [history.schema.json](../../plugins/life_engine/tools/history.schema.json)。工具按运行配置设置 limit 的默认值和上限，服务端另行校验字段组合。

| 用法 | 含义 |
| --- | --- |
| `history()` | 外部对话默认看当前地点，心跳和主意识内部唤醒默认看自己的活动。页内按发生顺序阅读 |
| `history(query="明天", start="2026-12-18T00:00:00+08:00", end="2026-12-19T00:00:00+08:00")` | 片段和时间均可省略，时间含起点、不含终点，须带时区 |
| `history(view="activity", scope="self")` | 查看当前授权范围内自己的活动。也可使用已知且仍有权访问的完整 surface_ref |
| `history(around="记录引用", limit=9)` | 以记录为中心看前后，可选 view。不能再混入搜索词、范围或时间 |
| `history(open="引用")` | 单独使用，展开一条记录、一轮、已有消息来源或本 Session 的授权归档 |
| `history(cursor="上页返回的游标")` | 单独传 earlier、later 或 next_chunk 的值。长内容按分块返回，提供字节数和摘要用于检查 |

一页受条数、扫描记录数和 UTF-8 字节数共同限制。空页仍可能有更早的记录。分页固定首查时的账本上界，避免后续新事件挤乱原页。游标只存在进程内，最长一小时，缓存淘汰、服务重启或访问范围变化后需重新查询。长期保留来源用记录引用，不使用游标。

## 数据与权限

- [session_history.py](../../plugins/life_engine/service/session_history.py) 从 Life Event 账本读取，以现有消息库核验旧消息引用，以现有归档读口核验连续性引用。未复制历史正文，未新增需要同步的数据库。
- [history_links.py](../../plugins/life_engine/service/history_links.py) 依据输入回执、模型轮次、尝试及工具调用标识关联活动。新回执只记录最终请求中能验证的输入来源。旧记录关联不足时保留未知，不能用时间相邻来证明因果。展开受扫描范围限制。
- [history_view.py](../../plugins/life_engine/service/history_view.py) 控制可见内容。群聊只看本群，私聊需要明确地点才能转到同一已识别对象的其他私聊。内部信仅开放给参与 Session 的内部窗口。心跳只能看到自身活动和允许其接收的来源。引用不授予新权限。输出过滤敏感字段、思考字段和大载荷，部分工具只显示执行信息。
- 压缩说明可以保留 `[[ctxg_…]]` 引用。只接受本次释放组和上次已验证引用，写入时核验来源。内部窗口用 open 传去掉括号的完整标识，按各自归档空间读取。老检查点无需改写。
- 消息时间线仍走[运维接口](对话证据检索与平台历史同步.md)，兼容既有面板协议。已移除四个旧模型入口及其专属注册、参数、提示和测试。保留原始账本、归档读取、消息查阅和平台同步。

## 启用与回退

在 `config/plugins/life_engine/config.toml` 中配置以下字段。

```toml
[session_history]
enabled = true
page_size = 12
max_items = 50
max_bytes = 8192
scan_rows = 384
```

从 [templates](../../plugins/life_engine/templates) 将以下新增文件放入配置指定的工作区。已有同名文件时先比较，保留本机编辑。主意识和心跳各读取一份自己的说明，缺少文件时没有这段提示。压缩说明缺失时读取仓库模板。

| 文件 | 加载位置 |
| --- | --- |
| `SESSION_HISTORY_CHAT.md` | 主意识 TOOLS 后，包含内部信和回望时的使用建议 |
| `SESSION_HISTORY_HEARTBEAT.md` | 心跳 HEARTBEAT 后 |
| `SESSION_CONTINUITY.md` | 生成连续性说明时 |

将 enabled 改为 false 并重启，可同时撤下新工具及配套提示。回退不需删除文件、改写旧检查点或回滚账本。上线后分别检查两种请求的工具名、提示词次数及一次授权查阅的结果。真实交付与本地构造检查应分别记录。
