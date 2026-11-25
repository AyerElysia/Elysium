# LLM 内核（LLM Kernel）

> 文档状态：权威文档。
> 代码位置：`src/kernel/llm/` 与 `src/kernel/config/models_loader.py`。
> 本文是 LLM 基础设施的权威文档；凡与本文冲突，以本文和当前代码为准。

---

## 0. 一句话定位

LLM 内核是所有模型调用的统一基础设施：负责模型注册与任务路由、请求生命周期管理、负载均衡与故障转移、多模态能力验证、token 预算控制、指标监控，以及训练数据轨迹收集。上层（生命引擎、插件、工具）通过 `LLMRequest` 或快捷 `chat()/stream()` API 使用它，无需关心底层 provider 差异。

---

## 1. 总体架构

```
┌─────────────────────────────────────────────────────────────────┐
│                      上层调用者                                    │
│  life_engine / plugins / tools / chat() / stream()               │
├─────────────────────────────────────────────────────────────────┤
│                      快捷 API 层  (api.py)                        │
│  chat() / stream() → _resolve_model_set() → LLMRequest           │
├─────────────────────────────────────────────────────────────────┤
│                      请求层  (request.py / response.py)           │
│  LLMRequest.send() → Policy Session → Provider Client            │
│  LLMResponse（awaitable + async iterator）                        │
├─────────────────────────────────────────────────────────────────┤
│                      策略层  (policy/)                            │
│  FailoverPolicy / LoadBalancedPolicy / RoundRobinPolicy           │
├─────────────────────────────────────────────────────────────────┤
│                      能力层                                       │
│  media_capabilities.py  token_counter.py  context.py              │
├─────────────────────────────────────────────────────────────────┤
│                      观测层                                       │
│  monitor.py (MetricsCollector)  trajectory_collector.py           │
├─────────────────────────────────────────────────────────────────┤
│                      Provider 客户端  (model_client.py)           │
│  OpenAI-compatible / Anthropic / Gemini / 本地                    │
└─────────────────────────────────────────────────────────────────┘
```

---

## 2. 模型注册与任务路由

### 2.1 单一生产路由权威

`config/models.toml` 是生产环境自动任务路由的唯一权威，定义 Provider、模型注册和每个任务的有序主备链。它由部署者维护且不进入 Git；仓库不再提供模型路由示例，也不在 bootstrap 时生成它。`test/fixtures/model_registry.toml` 只含虚拟模型，用于验证解析与继承，禁止部署或视为生产路由基线。

旧 `config/model.toml` 只保留给显式迁移工具和独立旧 API，生产启动流程不再读取它；运行时组件、快捷 `chat()/stream()` 以及插件任务 API 全部直接使用 `models.toml`，不得在新注册表出错时静默切换到旧文件。缺文件、TOML 非法、未知字段、Provider/模型引用错误、重复候选、预算非法或缺少生产任务都会让启动显式失败。生产强制任务不含 `live`：直播场景复用 `expression`（`actor` 别名），不得再登记一条平行的直播模型链。

### 2.2 解析链

```python
def _resolve_model_set(routing_name: str) -> list[dict]:
    # models.toml task → 按数组顺序返回主备链
    # models.toml registered model → 返回单模型集合
    # 未定义 → 显式失败，并报告安全的 snapshot digest
```

### 2.3 ModelEntry 结构

每个模型注册条目（`types.py`）：

```python
class ModelEntry(TypedDict):
    api_provider: str          # 提供商标识
    base_url: str              # API 端点
    model_identifier: str      # 模型名（如 "mimo-v2.5-pro"）
    api_key: str               # API 密钥
    client_type: str           # 客户端类型
    max_retry: int             # 最大重试次数
    timeout: float             # 单候选 attempt 超时（秒；task 可覆盖 Provider）
    retry_interval: float      # 重试间隔
    price_in: float            # 输入价格
    price_out: float           # 输出价格
    temperature: float         # 温度
    max_tokens: int            # 最大输出 token
    max_context: int           # 上下文窗口上限
    tool_call_compat: bool     # 工具调用兼容模式
    extra_params: dict         # 额外参数
    media_capabilities: dict   # 模态能力声明
    routing_task: str          # 规范任务名（任务路由时存在）
    routing_model_alias: str   # models.toml 中的模型键
    routing_priority: int      # 原始任务数组下标
    routing_snapshot: str      # 不含密钥的路由快照摘要
    context_tokens: int        # 任务级输入上下文预算（任务路由时存在）
```

### 2.4 任务预算与路由验证

输入上下文预算、输出预算、单候选 attempt 上限和候选顺序都以本机 `config/models.toml` 及启动时加载的脱敏 snapshot 为准。文档不复制一份易过期的“当前预算表”；测试夹具中的数字仅用于验证解析与任务级覆盖，不是部署推荐值。

具体模型身份与主备顺序只在 `config/models.toml` 的任务数组中维护；Python 常量、测试与文档不得复制另一份模型名单。测试只验证 TOML 顺序能被原样保留、所有引用有效且能力约束成立。

生成型任务的 `tokens` 同时覆盖隐式思考与最终正文；`context_tokens` 是任务级输入预算。预算随任务路由条目传递，故障转移到另一模型时保持不变，最终有效值取任务预算与“模型 `ctx` 减去输出保留量”的较小者。模型表只声明硬能力，不再承载任务压缩阈值。

`tasks.<name>.attempt_timeout_seconds` 是该任务中**单个候选模型的一次尝试上限**。它存在时覆盖 Provider 的通用 `timeout`，并应用到该任务的全部候选；不存在时继续继承 Provider 值。它不是一次逻辑任务的总 deadline，也不会作为 `extra_params` 发送给上游。后台认知任务可以据此获得更充足的单次推理时间，而前台表达、路由和实时链路不随之被全局放慢。字段只接受正有限整数或浮点数；布尔值、字符串、零、负数和 NaN/Inf 均在加载时 fail closed。

单候选 attempt 使用唯一的 monotonic 绝对 deadline。对于 `force_stream_mode` 模型的非流式调用，`client.create()` 与随后的流预收集共同消耗这一份预算，预收集只能使用剩余时间，不能重新领取完整时限；预算耗尽时不会再创建下一阶段协程。调用方明确请求 `stream=True` 时，attempt 只约束连接建立与响应握手，返回后的长流仍由调用方消费，并继续使用既有流读取保护。

一次后台逻辑任务仍须由领域消费者持有独立、可取消的 monotonic 总 deadline。单候选 attempt、模型故障转移、响应消费和退避只能共同消耗该总预算，不能在每一阶段重新领取完整时限。`learning` 是独立的后台高强度认知路由；`core` 继续服务高频 Heartbeat，二者不再因为共享任务名而被迫使用同一完成时限。

推理强度和请求级能力也由任务配置统一管理。`tasks.<name>.extra` 会合并到该任务的所有候选，`tasks.<name>.model_extra` 用于同一任务内不同协议的精确覆盖；优先级为 `models.<name>.extra < tasks.<name>.extra < tasks.<name>.model_extra.<model>`。覆盖只能引用本任务已注册候选，并与预算一起进入路由快照摘要；不得在 Python 中按模型名硬编码另一套任务策略。

各任务的推理强度只由 `config/models.toml` 的 `extra` / `model_extra` 决定：`core` 服务心跳与主体连续性，`expression` 服务前台表达，`router` 只做快速路由判断。具体思考档位不得在文档或 Python 里另写一份当前名单。任务上下文预算以 TOML 为准，当前生成型惯例是 `expression` 输入 200000；`core` 的输入预算以生产注册表为准。

并发能力遵循“最大安全并发”，而不是全局串行。LLM 请求层没有读取旧 `model.toml` 的 `concurrency_count`，也不使用全局单并发信号量；独立任务可同时进行。`expression` 显式传递 `parallel_tool_calls=true`，Life Chatter 将同一模型响应中连续的、互不依赖的安全只读工具并发执行，并按原顺序回收结果；写入、发送、操作和其他有副作用的调用仍严格串行。主意识运行锁只保护同一主体的因果顺序，不得扩展成对心跳、记忆见证、路由或其他实例的全局限流。

自动任务的首选与后备顺序只由 `config/models.toml` 决定，本文不复制当前生产名单。当前 DeepSeek flash 走 A6 的 `deepseek-v4.1-flash`（V4.1 Flash，原生视觉），不要把它映射成已删除的 OpenCode `deepseek-v4-flash`。若任务数组再次使用旧公共别名 `deepseek-v4-flash`，本地中转站必须把它映射到火山方舟 Coding Plan 的 `ark-code-latest`；直接请求上游同名模型得到的是预览版，禁止当作正式路由。`expression` 承载聊天表达并可接收图像，其自动候选必须显式声明视觉能力；纯文本模型不得单独承担表达层。`vision` 任务同样继续使用多模态候选。

具体 GPT 后备优先级与跨模型族回退顺序同样只由 `config/models.toml` 决定。候选模型必须通过本地中转站的模型列表、真实 completion、格式遵循、工具调用与重复转发探针；中转站内部只启用通过验收的渠道，固定失败或客户端不兼容的渠道不得为了“全部打开”而进入生产路由。

**MiMo 渠道不变量：** `mimo-v2.5` 与 `mimo-v2.5-pro` 只能由小米 / MiMoCN 渠道提供 ability（当前生产为 New API channel `MiMoCN-2`，上游 `xiaomimimo.com`）。OpenCode、Console Go、Zen Go 渠道禁止登记这两个模型名。同名模型在 OpenCode 上会在小米限流时被 Retry 打到 Console Go，并触发 `MissingSessionID`。运维脚本：`scripts/pin_mimo_to_xiaomi_channel.py`。

**OpenCode 会话头不变量：** Console Go 上游要求 `x-opencode-session`。2026-09-11 已删除 New API 渠道 48（`OpenCode-Go-New-1`），生产不再走 OpenCode。若再接入 Console Go / Zen Go，该头只允许写在那个 OpenCode 渠道的 `header_override`。禁止加到小米渠道，禁止用它把 MiMo 接回 OpenCode。

真实心跳和记忆见证曾产生约 53 万与 99 万 prompt tokens 的单条聚合载荷，超过当前 GPT 注册的 30 万上下文窗口，并造成三个 GPT 候选连续 500/503/504 或超时。根因是心跳的潜意识正文先经过字符预算，随后追加的 `transient_world_perception` 没有共享同一总预算；两部分又被合并成唯一一条 user 消息，旧裁剪器只会删除较早的完整问答组，最后一组因此被原样发送。现在 `core` 以 100000 tokens 为硬任务预算，`expression` 使用 200000 tokens 保留主意识长对话；`witness` 同样按 100000 tokens 限制输入，因此无需为此前的超窗故障永久移除 GPT。历史组裁剪后若最后一条普通文本仍超限，内核会保留指令头与最新尾部并插入明确省略标记；若超限来自不可切断的 system、tool 或结构化结果，则请求显式失败，不再静默发送巨型载荷。

模型注册和一次验收都不代表永久健康。渠道增删、端点迁移或持续 5xx/超时出现后，必须重新执行端到端探针；确认故障的 ability 应退出生产路由，恢复后再按同一准入门槛启用。这样既保留 Luna 的成本优势，也不会让单条坏渠道成为每条生命消息的固定失败前置步骤。

GPT 5.6 保留 `ctx=300000` 作为硬窗口声明。任务级预算必须给输出留出空间：当前 `expression` 的 200000 输入加 32000 输出低于 300000，`core` 的 100000 输入则更适合高频心跳。加载器会验证每个生成任务的 `context_tokens + tokens` 不超过任一候选模型的 `ctx`，并把任务预算纳入秘密无关的路由快照；改变预算会产生新的 snapshot digest，便于从日志追溯具体配置代次。

### 2.5 验证、原子发布与可观测性

加载器先在局部变量中完成整份文件的结构和引用验证，全部通过后才原子替换全局注册表。显式重载失败时，上一代有效快照继续保留；启动阶段首次加载失败则终止启动，不存在部分路由。

快照内部不可变，并生成只依赖已启用任务链、任务预算与温度、任务级 attempt 上限、任务推理/并发参数、模型能力以及 Provider 重试策略的摘要；API Key、端点和未启用模型不进入摘要或路由日志。启动日志输出一次完整任务优先链。每个任务条目携带 `routing_task`、`routing_priority` 和 `routing_snapshot`，选择日志与训练轨迹因此能够回答“配置首选是谁、实际选择谁、哪些模型因冷却被跳过”。启动预检只检查快照中自动任务实际引用的 Provider，不再检查旧配置或未启用 Provider。

---

## 3. 请求生命周期

### 3.1 LLMRequest

`request.py`（860+ 行）是核心请求对象：

```python
@dataclass
class LLMRequest:
    model_set: list[dict]       # 模型列表
    request_name: str           # 请求标识（用于监控/轨迹）
    payloads: list[LLMPayload]  # 消息载荷
    policy: Policy | None       # 重试策略
    trajectory_metadata: dict   # 轨迹元数据
    trace_id: str | None        # 跨续轮的轨迹关联身份
    stream_id: str | None       # 主体流身份
    heartbeat_run_id: str | None
    call_id: str | None         # 工具/因果调用身份
```

### 3.2 send() 流程

```
send()
  │
  ├── 1. 验证 model_set
  ├── 2. 生成 request_id / trace_id
  ├── 3. 提取工具定义（_extract_tools）
  ├── 4. 多模态过滤（filter_model_set_for_media）
  ├── 5. 创建 Policy Session
  │
  ▼ 重试循环
  ├── 6. session.first() / session.next_after_error()
  ├── 7. 上下文预算裁剪（_maybe_trim_payloads_for_model）
  ├── 8. Provider Client 调用
  ├── 9. 成功 → record_success() → 返回 LLMResponse
  │       失败 → 分类异常 → 判断是否可重试 → 继续/抛出
  │
  ▼ 每次尝试
  └── 10. record_attempt() → 轨迹收集器
```

### 3.3 LLMResponse

`response.py` 返回的响应对象：
- **可 await**：`await response` 获取完整文本
- **可异步迭代**：`async for chunk in response` 流式获取
- **工具调用**：`response.call_list` 获取 ToolCall 列表
- **链式追加**：`response.add_payload()` 继续对话
- **自动追加**：`send(auto_append_response=True)` 将回复追加到上下文

#### 3.3.1 工具续轮的轨迹身份

`LLMResponse.send()` 创建的是新的 `LLMRequest`，因此每一轮仍会生成独立的
`request_id`，每次 provider 尝试也仍会生成独立的 `attempt_id`。与此同时，续轮会从
当前 `_upper` 请求继承 `trace_id`、`stream_id`、`heartbeat_run_id`、`call_id`，并在
实际发送时浅拷贝 `trajectory_metadata`。这使同一主体的一次 reasoning、工具参数、工具
结果与续轮回复能够被审计为同一条轨迹，而不会把不同请求或重试尝试合并成同一个事件。

继承边界只包含 content-free 关联身份与元数据；payload、reasoning、工具正文不会被注入
`trajectory_metadata`。元数据顶层字典不共享可变引用，续轮修改不会回写上一轮。调用方可
在调用 `response.send()` 前更新当前 `_upper.trajectory_metadata`，发送瞬间的值才是续轮
快照。

### 3.4 上下文管理（LLMContextManager）

`context.py` 提供长生命周期上下文管理：
- **Reminder 机制**：注册动态提示词，每次 send 前自动注入/更新
- **Payload 验证**：确保消息序列合法（system 在前、tool_result 跟随 tool_call）
- **预算管理**：`reminder_bucket` 控制各提醒的字符配额

---

## 4. 策略层（Policy）

### 4.1 策略协议

```python
class Policy(Protocol):
    def new_session(self, *, model_set, request_name) -> PolicySession

class PolicySession(Protocol):
    def first(self) -> ModelStep           # 首次选择
    def next_after_error(self, error) -> ModelStep  # 失败后选择
    def record_success(self, *, latency, tokens)    # 成功反馈
```

`ModelStep.model = None` 表示策略耗尽，停止重试。

### 4.2 三种策略

| 策略 | 行为 | 适用场景 |
| --- | --- | --- |
| `FailoverPolicy` | 按列表顺序，失败切下一个 | 默认策略，简单可靠 |
| `LoadBalancedPolicy` | 评分选最优，失败施加惩罚 | 多模型任务（core/expression） |
| `RoundRobinPolicy` | 轮转 | 均匀分散 |

### 4.3 FailoverPolicy 冷却与恢复

可恢复的网络错误、超时、限流与普通 HTTP 5xx 会按 `request_name + provider + endpoint + model` 进入跨请求冷却。首次冷却为 30 秒，连续失败按 30/60/120/240/300 秒渐进退避，成功探测后立即清零。这使本地中转站的短暂 503 不会造成五分钟假宕机，又不会在上游持续故障时高频重试。鉴权、配置等永久错误不进入冷却，每次请求都会明确暴露。

本地 New API 返回结构化错误码 `system_cpu_overloaded`、`system_memory_overloaded` 或 `system_disk_overloaded` 时，故障范围是整个 `provider + endpoint`，不是某个模型。策略会对该网关建立跨 `request_name` 冷却，跳过所有仍指向同一中转端点的候选；只有配置了不同端点时才继续故障转移。原始状态码和错误码继续向上保留，周期任务据此延迟重试，不把暂时过载伪装成空结果。

正常请求仍从任务数组第一个模型开始。若前置模型处于冷却期，策略按原顺序选择第一个可用候选，并在 INFO 日志中记录任务、快照摘要、配置首选、实际选择、原始优先级和被跳过模型；无跳过的普通选择只记录 DEBUG。所有候选冷却异常同样携带任务与快照摘要，因此“没有从第一模型开始”始终可以追溯到具体路由代次和健康状态。

Conversation Router 的 `router → agent` 技术降级保留任务身份，但传输失败后不会再次请求 Provider、端点和模型 ID 都相同的候选。备用任务只有包含新的传输候选时才继续；如果前一任务只是返回空正文或非法决策结构而非传输失败，仍允许使用备用任务的不同预算重新判断。

开发测试与运行系统可能共处同一台 WSL 主机。默认 pytest worker 固定为 2，避免 `-n auto` 占满全部 CPU 并触发 New API 的资源保护；独立 CI 如需更高并行度可以在命令行显式覆盖。

### 4.4 LoadBalancedPolicy 评分算法

```
score = total_tokens
      + penalty × PENALTY_WEIGHT
      + (usage_penalty + request_count) × USAGE_PENALTY_WEIGHT
      + avg_latency × LATENCY_WEIGHT
```

- **total_tokens**：累计 token 用量（越多越不优先）
- **penalty**：失败惩罚（关键错误 ×3，服务器错误 ×2）
- **usage_penalty**：短期并发惩罚（选中时 +1，完成时 -1）
- **request_count**：历史请求数
- **avg_latency**：平均延迟

评分最低者被选中。无统计数据的模型获得最高优先级（评分 0）。

### 4.5 失败惩罚机制

| 错误类型 | 惩罚倍率 |
| --- | --- |
| NetworkConnectionError / TimeoutError | ×3（关键） |
| HTTPError / ServerError | ×2（服务器） |
| 其他 | ×1（默认） |

惩罚累积后模型被标记为 failed，从候选池移除。`should_retry_same_model()` 判断是否允许同模型重试。

---

## 5. 多模态能力验证

**文件**：`media_capabilities.py`

### 5.1 MediaCapabilities 合约

```python
class MediaCapabilities(TypedDict):
    modalities: list[str]              # 支持的模态 ["text", "image", "audio", "video"]
    accepted_mime_types: dict[str, list[str]]  # 各模态接受的 MIME 类型
    max_item_bytes: int | None         # 单项大小上限
    max_request_bytes: int | None      # 单次请求总大小上限
    max_count: int | None              # 最大附件数
    max_audio_seconds: float | None    # 音频时长上限
    max_video_seconds: float | None    # 视频时长上限
    wire_profile: str | None           # 传输协议
```

### 5.2 验证流程

```
请求含媒体附件
    │
    ├── extract_media_refs(payloads) → 提取所有 MediaRef
    ├── filter_model_set_for_media(model_set, media_refs)
    │       → 只保留声明支持对应模态的模型
    │
    ├── 无兼容模型 → 抛出 MediaLimitError
    │
    ▼ 有兼容模型
    normalize_media_capabilities(model.media_capabilities)
        → 严格验证，缺失能力默认 text-only（fail-closed）
```

---

## 6. Token 计数与预算控制

**文件**：`token_counter.py`

### 6.1 计数策略

| 优先级 | 方法 | 精度 |
| --- | --- | --- |
| 1 | tiktoken（`encoding_for_model`） | 按本地已知模型编码估算 |
| 2 | tiktoken（`cl100k_base` 通用） | 近似 |
| 3 | Fallback（`len(text) // 2`） | 粗糙保底 |

### 6.2 上下文预算裁剪

`LLMRequest._maybe_trim_payloads_for_model()`：
- 计算模型有效上下文预算（`max_context` - 输出预留）
- 基础裁剪按完整对话组进行，保护系统提示词、工具定义和当前输入。
- 老系统主意识安装自己的硬窗口恢复钩子。达到容量比例时提供临时提醒，硬窗口需要缩减时才使用单次恢复投影。主体提交并归档的检查点决定滚动链的实际释放。 [主体上下文连续性与自述检查点](主体上下文连续性与自述检查点.md)

---

## 7. 监控与指标

**文件**：`monitor.py`

### 7.1 MetricsCollector

- **线程安全**：RLock 保护
- **内存 + JSON 双写**：`data/llm_metrics.json` 持久化
- **进程重启恢复**：启动时从 JSON 恢复历史
- **定期刷盘**：后台线程每 5 秒写入

### 7.2 收集的指标

每次请求记录（`RequestMetrics`）：
- model_name / request_name
- latency（延迟）
- tokens_in / tokens_out
- cost
- success / error / error_type
- stream / retry_count / model_index

OpenAI 兼容调用把用量绑定到该次请求返回的对象。非流式从同一响应提取，流式在消费完成时使用该迭代器最后提供的用量。未提供 usage 时，渠道用量字段留空。缓存读取与写入各自保留，输入统计直接取 `prompt_tokens`。检视器仍用本地估算展示完整输入体量。

成功或失败轨迹可携带该次实际收到的计量字段。归一化计量记录在 `usage`，上游数值字段与可用请求 ID 分别记录在 `metadata.provider_usage_reported` 和 `metadata.provider_request_id`。存在本地检视器记录时，`metadata.inspector_request_id` 将轨迹和该次本地估算关联起来。采集范围只包含允许的 token 计量字段与请求 ID，供渠道账单逐条核对。

### 7.3 模型统计（ModelStats）

按模型聚合：total_requests、success_rate、avg_latency、avg_cost、error_types 分布。

---

## 8. 轨迹收集

**文件**：`trajectory_collector.py` + `trajectory_types.py`

### 8.1 设计

- **Append-only JSONL**：`data/training_data_lake/raw/YYYY-MM-DD.jsonl`
- **纯文本**：所有媒体字节/data URL/本地路径一律 redact 为 `[removed]`
- **独立记录**：每行一个 JSON 文档，无跨行依赖
- **异步写入**：后台线程 + 队列，不阻塞请求

### 8.2 记录字段

```
schema_version, trace_id, attempt_id, request_id,
parent_attempt_id, timestamp, request_name, task_name,
task_tags, stream_id, heartbeat_run_id, call_id,
model, model_identifier, api_provider, policy_meta,
messages, response, tool_results, usage,
latency_s, success, error, error_type,
metadata, extensions
```

### 8.3 配置

通过环境变量或内核配置控制：
- 启用/禁用
- 基础路径（默认 `data/training_data_lake`）
- 刷盘间隔
- 队列上限

---

## 9. Embedding 与 Rerank

### 9.1 EmbeddingRequest

```python
@dataclass
class EmbeddingRequest:
    model_set: ModelSet
    inputs: list[str]      # 待向量化文本
    request_name: str
```

用于：记忆索引、语义匹配（学习系统）、向量检索。

### 9.2 RerankRequest

```python
@dataclass
class RerankRequest:
    model_set: ModelSet
    query: str             # 查询
    documents: list[Any]   # 待排序文档
    top_n: int | None      # 返回前 N
```

用于：检索结果重排序。

---

## 10. 快捷 API

**文件**：`api.py`

```python
# 单轮
resp = await chat("你好", model="expression")

# 流式
async for chunk in stream("写一首诗"):
    print(chunk.delta, end="")

# 多轮
resp = await chat([
    {"role": "system", "content": "你是助手"},
    {"role": "user", "content": "你好"},
])

# 带工具
resp = await chat("查天气", tools=[weather_schema])
```

返回 `ChatResponse`（text + tool_calls + usage + model）。

---

## 11. 文件索引

| 文件 | 行数 | 职责 |
| --- | --- | --- |
| `api.py` | ~300 | 快捷 API（chat/stream）+ 路由解析 |
| `request.py` | 860+ | LLMRequest 核心（send 循环、轨迹、裁剪） |
| `response.py` | ~420 | LLMResponse（awaitable、流式、链式） |
| `context.py` | ~430 | LLMContextManager（Reminder、验证） |
| `types.py` | ~50 | ModelEntry / RequestType 定义 |
| `monitor.py` | ~400 | MetricsCollector（指标收集+持久化） |
| `media_capabilities.py` | ~300 | 多模态能力验证 |
| `token_counter.py` | ~150 | Token 计数（tiktoken + fallback） |
| `trajectory_collector.py` | ~200 | 训练数据轨迹收集器 |
| `trajectory_types.py` | ~200 | 轨迹记录类型与 redact |
| `embedding_request.py` | ~100 | Embedding 请求 |
| `rerank_request.py` | ~100 | Rerank 请求 |
| `exceptions.py` | ~150 | 异常分类（可重试/不可重试） |
| `policy/__init__.py` | ~50 | 策略工厂 |
| `policy/base.py` | ~40 | Policy/PolicySession 协议 |
| `policy/failover.py` | ~90 | 故障转移策略 |
| `policy/load_balanced.py` | ~370 | 负载均衡策略（评分算法） |
| `policy/round_robin.py` | ~50 | 轮转策略 |
