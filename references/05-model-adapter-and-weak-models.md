# 05. 模型适配层与弱模型兼容（Model Adapter & Weak-Model Compatibility）

> **模块定位**：把不同大模型厂商的协议差异、能力开关、思考块加密签名（厂商用来证明推演内容未被篡改的校验码）、缓存断点规则和重试逻辑全部隔离在适配层里，并为不支持原生工具调用（模型直接输出结构化调用指令，而非普通聊天文字）或容易传错参数的轻量/弱模型提供确定性的兼容保护。  
> **前置依赖**：01 数据模型与持久化存储（按 SKILL.md §3 按需加载）、02 Agent 主循环（按 SKILL.md §3 按需加载）。  
> **对齐契约**：[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/tool-def.schema.json`](../assets/tool-def.schema.json)。  
> **关联模块**：03 上下文与压缩（按 SKILL.md §3 按需加载）、04 工具与权限（按 SKILL.md §3 按需加载）、07 Mock 验收测试（按 SKILL.md §3 按需加载）。

> **术语速览**（首次阅读本模块时可快速对照）：
> - **Token**：大模型计算文本长度和计费的基本单位，大致相当于一个英文词或 1–2 个汉字。
> - **上下文（Context）**：每次发给模型的全部信息，包括系统提示、工具定义、历史对话和工具返回结果。
> - **KV-Cache / 提示词缓存（Prompt Cache）**：服务端把前面已经计算过的相同内容前缀存下来，下一轮直接复用，省钱又提速。
> - **缓存断点（Cache Breakpoint）**：插在请求里的标记，告诉服务端“到这个位置为止的公共前缀请帮我缓存”。
> - **冷缓存**：服务端没存过这段前缀（比如换了模型或前缀变了），必须从头重新计算一遍。
> - **思考块（Reasoning / Thinking 块）**：推理模型在正式回答前生成的内部推演片段，常附带加密签名。
> - **Schema（JSON Schema）**：用 JSON 写成的格式说明书，规定工具参数有哪些字段、各是什么类型、哪些必填。
> - **Canonical JSON（规范化 JSON）**：把对象的所有键名递归按字母顺序排好后再序列化，保证同一结构每次生成的字节串一模一样。


## 目录

- [1. 解决的核心问题](#1-解决的核心问题)
- [2. 为什么这么设计](#2-为什么这么设计)
- [3. 最优实现方案](#3-最优实现方案)
- [4. 正反例对比](#4-正反例对比)
- [5. 分步施工指南](#5-分步施工指南)
- [6. 硬性验收门禁](#6-硬性验收门禁)
- [7. 反借口表](#7-反借口表)
- [8. 上层扩展接口](#8-上层扩展接口)

---

## 1. 解决的核心问题

如果想用同一套智能体（Agent）内核，同时接入旗舰推理模型和轻量小模型（甚至本地开源弱模型），适配器设计得粗糙，线上几乎一定会遇到五类故障。

举个例子：某团队一开始只接了一家大模型厂商，在主循环里随手写满了 `if (provider === "vendor_a")`（注：这里的名称只是占位示例）。后来上线第二家模型时，不仅要翻遍核心代码逐行改分支，还把旧模型的思考块原文直接发给新模型，导致请求当场报错崩溃；同时又把每分钟令牌限流误判成“对话太长”，白白把用户重要的历史上下文给压缩丢了。

具体来说，缺乏统一模型适配层会引发以下五个问题：

1. **厂商私有字段污染内核**：在主循环里硬编码特定厂商或模型前缀（如占位示例 `if (provider === "vendor_a")`、`if (model.startsWith("model_family_b"))`）。每新增一个模型就要手写 `switch` 分支，漏写一个分支就会静默降级（功能悄悄失效却不报错）或运行时崩溃。
2. **思考块丢签名或撑爆请求**：把推理模型的思考块转成纯文本会丢掉加密签名，下一轮回传直接报 `InvalidReasoning`（思考块格式或签名无效错误）；而在跨厂商切换或做历史压缩摘要时盲目重放旧思考块，摘要请求甚至可能比原对话还大。
3. **缓存断点打错位置反而更贵**：不同模型家族的缓存断点规则完全不同。如果给不支持工具断点的模型打工具断点，或给“只认最后一个断点”的模型在消息末尾盲目打点，反而会每轮重写缓存、花双倍的钱。
4. **错误误分类与中途热切模型**：把每分钟令牌数限流（TPM，Tokens Per Minute）报错里的 `"tokens exceeded"` 误判成上下文溢出；把普通报错文本里的 `"unauthorized"` 当成身份认证失败（HTTP 401，代表密钥无效或未登录）；对 TLS（保障 HTTPS 连接安全的加密协议）证书错误死循环重试；或在已经积累了 10 万 tokens 缓存的长会话中途临时切到便宜小模型，结果冷缓存全量重算，又慢又贵。
5. **弱模型不会原生调工具或反复写错参数**：不支持原生工具调用的模型会把调用写成普通聊天文本；弱模型还经常把整数 `20` 写成字符串 `"20"`、把对象序列化成一串带引号的文本（如 `"{\"a\":1}"`）、漏填必填项，或者一轮并发盲改好几个文件导致任务彻底跑偏。

**何时必须读本模块**：实现统一 `ModelAdapter`、对接新模型或中转网关、配置缓存断点、处理带加密签名的思考块、设计重试/降级/路由策略，或者让内核稳定驱动弱模型。

---

## 2. 为什么这么设计

接着第 1 节的场景看：同一个智能体内核，今天接旗舰推理模型，明天要加第二家云端模型，后天还要接入本地小模型。如果把协议转换、签名保留、缓存打点、错误分类都散落在主循环里，每换一次模型都要改一遍核心代码；而把这些差异全部收口到统一的 `ModelAdapter` 适配层里，主循环就只负责发标准请求、收标准流式事件（模型边生成边一段段吐出的数据包）。如果碰到不会原生调工具的本地小模型，就在适配层外面再挂一层可开关的“弱模型兼容包装”，主循环一行代码都不用改。

下面拆解五条关键设计原则及其工程依据。

### 2.1 穷尽式能力建模，拒绝散落的 `if/else`

- **适配层收敛协议**：生产级多厂商网关会把全部协议实现（规模可达 **58 个协议实现**）彻底封装在适配层内部。主循环内核只认识统一的规范消息、部件与流式事件。
- **编译期穷尽映射**：用编译期强制检查的映射表 `Record<ModelCapability, GatewayModelCapability | null>` 声明能力。每新增一个能力字段，编译器就会强迫每个适配器明确表态“支持、转换、还是设为 `null` 不支持”，杜绝手写 `switch` 漏分支导致的静默漂移。
- **Strict 工具模式整会话降级**：严格工具模式（Strict Tool Schema，要求服务端强约束模型输出完全符合字段定义）存在现实限额（实测约 **20 个 strict 工具、16 个可选/联合参数**，联合参数指允许多种类型之一如字符串或数字），遇到 `nullable`（允许空值）、`x-order`（自定义排序）等不支持的关键字也会报错。一旦被网关拒绝，就把该会话 ID 记入有界集合（限制最多存 `10_000` 条），**整会话降级为非 strict 模式**，避免每轮反复报错并打断 KV-Cache。

### 2.2 思考块无损透传与空签名自适应

- **同路由原样透传加密签名**：在带加密签名的思考块协议里，需要在 `reasoning` 部件上用 `native`（存放厂商原始附加信息的字段）按 `metadataKey` 原样保存签名与加密状态。同一模型路由内来回原样透传，既不报错也能保住缓存。
- **空签名自动修复**：如果某路由返回 `InvalidReasoning` 且检测到请求里带了空签名 `signature === ""`，系统应自动记住“该路由强制要求有效签名”，立刻剥离无签名思考块后重试一次，后续请求不再发空签名。
- **压缩时丢弃旧思考块**：重放的历史思考块通常并不在活跃推理上下文里。做压缩摘要序列化时，**必须主动丢弃旧思考块**，否则摘要请求体积反而可能超出原上下文窗口。

### 2.3 提示词缓存断点必须遵循四类协议特判

提示词缓存的默认断点上限设为 **`cap = 4`**，按顺序在三处打点：① 最后一个工具定义；② 系统提示词的首尾静态块；③ 对话尾部（`tail: 1`，跳过纯标记类空消息，即仅用来占位的内部消息）。

但不同协议的缓存行为差异极大，必须跨文件统一按四类协议特判：

| 统一缓存协议名称 | 标识符 | 行为特征与打点策略 |
| --- | --- | --- |
| **显式缓存断点协议（Cache Breakpoint）** | `explicit_breakpoint` | 完整启用显式断点（上限 `4`），按“工具末尾 → 系统首尾 → 消息尾部”顺序放置。 |
| **自动前缀缓存协议（Automatic Prefix Caching）** | `automatic_prefix` | 服务端自动按前缀匹配缓存，**跳过显式断点注入**。 |
| **仅支持系统提示与消息断点的缓存协议** | `system_and_message_breakpoint` | 忽略工具定义上的断点，仅启用 `targets: ["system", "messages"]`。 |
| **仅使用最后一个断点的缓存协议** | `last_breakpoint_only` | 只认请求里的最后一个断点。如果在消息尾部自动打点，每轮对话都会让该断点位置变化，导致重写整段缓存反而更贵，因此**禁止尾部自动打点**（`cache_tail_enabled: false`，对齐 `run-config.schema.json` 的 `kv_cache.cache_tail_enabled`）。 |

此外，一次性辅助请求（如压缩摘要或分支摘要）必须强制设置 `cacheRetention: "none"`（除非明确复用原前缀做原地压缩，见 03 上下文与压缩（按 SKILL.md §3 按需加载）），防止白白支付高额缓存写入费用。

### 2.4 错误深层挖掘、传输降级与禁止会话中途热切模型

- **嵌套 JSON 错误深层挖掘**：许多中转网关会把上游错误 JSON 转成字符串塞进 `message` 字段里。分类器必须递归遍历错误对象（最大深度 `MAX_WALK_DEPTH = 8`）并二次解析嵌套 JSON。
- **精准否决误判规则**：
  - 用 **`RATE_LIMIT_PATTERNS` 优先否决误伤**，防止 TPM 限流文案 `"tokens exceeded"` 被误判成 `context_overflow`（上下文溢出）。
  - **认证错误（`auth_error`）仅认 HTTP 401/403 状态码**（401 未认证、403 无权限），绝不匹配错误正文里的 `"unauthorized"` 字样。
- **精细重试与传输降级**：
  - 通用指数退避（每次失败把等待时间按倍数拉长）：2 秒起、封顶 10 秒、`recurs(10)`（最多重试 10 次）并叠加随机抖动（Jitter，打散并发请求防止同时撞上限流）。
  - 若服务端返回 `Retry-After` 响应头（告知客户端“请至少等这么久再重试”），尊重它但封顶 **`15 min`**。
  - 对 5 类 POSIX（操作系统标准接口）网络不可达错误码（`ENOTFOUND`、`EAI_AGAIN`、`ENETUNREACH`、`EHOSTUNREACH`、`ENETDOWN`）给予独立 `1 小时` 预算，单次间隔封顶 `30s`。
  - **TLS 加密证书错误永不重试**；普通超时重试上限 `MAX_TIMEOUT_RETRIES = 3`；一次性调用上限 `ONE_SHOT_RETRIES = 3` 且尊重 `x-should-retry` 响应头（服务端明确指示是否该重试的标志）。
  - WebSocket（保持不断开的双向长连接）重连从 `5s` 翻倍增至 `60s`，耗尽后**自动降级为 HTTPS**（通常搭配 SSE，即服务端单向事件流）。
  - 明确列出不可重试的终止态（`is_terminal_sampling_outcome`，判定本次生成是否已彻底终止的检查），如账单或预算超限、安全钩子拒绝。
- **禁止长会话中途热切模型**：
  - 缓存按模型严格隔离。一段已积累 100k tokens 的旗舰推理模型会话，如果为了省单步钱临时切到轻量小模型，冷缓存全量重算往往更慢更贵。
  - 实践也证明，让弱模型当主 Agent 时，它通常不知道何时该向强模型求助；需要强模型兜底时，完整复制上下文交给强模型才有效。
  - 因此**模型切换只允许发生在三个边界**：会话启动、创建独立子 Agent、或主模型持续不可用后的显式整会话迁移点。

### 2.5 弱模型兼容必须下沉到适配层，绝不污染主循环

不要为了迁就当前某一款弱模型的毛病，把主循环改造成靠正则表达式猜自由文本的状态机。这会让代码过度迎合单一模型的缺陷。

正确做法是通过**可插拔的弱模型兼容层**在适配层内完成四件事：① 确定性 XML/JSON 围栏工具协议封装（用成对标签 `<tool_call>...</tool_call>` 包裹 JSON）；② 无歧义 Schema 参数自动修复；③ 精确 Schema 校验错误自愈；④ 单步聚焦的防跑偏脚手架。随着新一代模型能力升级，只需关闭兼容开关或精简提示词即可——经验表明，升级到更强模型后删去 80% 以上的系统提示词，评测分数仍可保持不下降。

---

## 3. 最优实现方案

### 3.1 请求预处理流水线与核心接口

每次发出模型请求前，适配层按固定顺序完成四步转换：

```text
主循环标准请求 (ModelRequest)
        │
        ▼
[1. 工具定义规范化]  按 name 字典序排序 + Canonical JSON 序列化（运行中冻结不变）
        │
        ▼
[2. 思考块路由处理]  同路由透传 native 签名 / 跨路由剥离签名 / 空签名自动剔除
        │
        ▼
[3. 缓存断点放置器]  按 explicit_breakpoint / automatic_prefix /
                     system_and_message_breakpoint / last_breakpoint_only 策略打点
        │
        ▼
[4. 弱模型兼容包装]  （按需启用）XML 围栏编码 + 无歧义参数修复 + 单步串行提示
        │
        ▼
  发送至目标模型端点
```

```ts
export type PromptCacheMode =
  | "explicit_breakpoint"             // 显式缓存断点协议（Cache Breakpoint）
  | "automatic_prefix"                // 自动前缀缓存协议（Automatic Prefix Caching）
  | "system_and_message_breakpoint"   // 仅支持系统提示与消息断点的缓存协议
  | "last_breakpoint_only"            // 仅使用最后一个断点的缓存协议
  | "none";

export interface ModelCapabilities {
  nativeToolCalling: boolean;
  strictToolSchema: boolean;          // 若网关拒绝则整会话降级为 false（防缓存抖动）
  maxStrictTools: number | null;      // 例如某类协议限 20，未知填 null
  reasoningBlocks: boolean;
  reasoningRequiresSignature: boolean;
  promptCacheMode: PromptCacheMode;
  maxCacheBreakpoints: number;        // 显式断点模式下默认 4
  cacheTargets: Array<"tools" | "system" | "messages">;
  cache_tail_enabled: boolean;        // 对齐 run-config.schema.json kv_cache.cache_tail_enabled；last_breakpoint_only 协议必须设为 false
  vision: boolean;
  pdfInput: boolean;
  audioInput: boolean;
  structuredJsonSchema: boolean;
  streaming: boolean;
  maxContextTokens: number;
  maxOutputTokens: number;
}

export interface ModelRequest {
  systemBlocks: TextBlock[];          // 静态内容在前，严格保持顺序
  frozenTools: ToolDef[];             // 按 name 字典序排序，canonical JSON 序列化
  messages: CanonicalMessage[];       // 含 tool_calls / tool_result / reasoning(native)
  toolChoice?: "auto" | "none" | { name: string };
  maxOutputTokens: number;
  cacheRetention: "default" | "none"; // 一次性/独立摘要请求设为 "none"
  routeKey: string;                   // 标识 (provider, model, endpoint)，用于缓存隔离与降级记忆
}

export type StreamEvent =
  | { type: "text_delta"; text: string }
  | { type: "reasoning_delta"; text: string }
  | { type: "reasoning_end"; native?: Record<string, unknown> }
  | { type: "tool_call_delta"; callId: string; name?: string; argsChunk: string }
  | { type: "tool_call_ready"; call: ToolCall }
  | {
      type: "finish";
      reason: "stop" | "tool_calls" | "length" | "content_filter" | "error" | "aborted";
      usage: TokenUsage;
    };

export interface ModelAdapter {
  readonly routeKey: string;
  capabilities(): ModelCapabilities;
  stream(req: ModelRequest, signal: AbortSignal): AsyncIterable<StreamEvent>; // AbortSignal 用于随时取消请求
  // 阻塞调用仅作为 stream 的折叠包装，不重复实现两套协议逻辑
}
```

> **编译期防漂移**：对网关或模型能力映射，统一使用 `const CAPABILITY_MAP: Record<CapabilityKey, WireField | null>`（`WireField` 指实际发给上游 API 的字段名），禁止手写缺少 `default` 分支的 `switch`。

### 3.2 带加密签名思考块的跨厂商安全往返策略

```text
function prepare_reasoning_parts(parts, target_route_caps, source_route_key, target_route_key, route_memory):
  out = []
  same_route = (source_route_key == target_route_key)
  requires_sig = target_route_caps.reasoningRequiresSignature or route_memory.requires_signature(target_route_key)

  for part in parts:
    if part.type != "reasoning": out.append(part); continue
    if not target_route_caps.reasoningBlocks:
      continue                                       // 目标不支持推理块：直接省略，不伪造
    sig = part.native?.signature
    if same_route:
      if requires_sig and (sig == null or sig == ""):
        continue                                     // 剥离空/缺失签名块，防止 InvalidReasoning
      out.append(part)                               // 同路由原样透传 native 签名，保缓存
    else:
      // 跨厂商切换或子 Agent 交接：绝不把 A 厂商签名发给 B 厂商，剥离 native 签名
      out.append({ type: "reasoning_summary_dropped" }) // 或仅保留必要可见摘要，绝不冒充原生思考块
  return out
```

### 3.3 提示词缓存断点放置器

```text
function inject_cache_breakpoints(req: ModelRequest, caps: ModelCapabilities):
  // 一次性请求、关闭缓存、或自动前缀缓存/无缓存协议：移除全部显式断点
  if req.cacheRetention == "none"
     or caps.promptCacheMode in {"none", "automatic_prefix"}:
    return strip_all_breakpoints(req)

  // 按协议族收敛允许的目标与尾部策略
  targets = caps.cacheTargets
  allow_tail = caps.cache_tail_enabled
  if caps.promptCacheMode == "system_and_message_breakpoint":
    targets = targets.filter(t => t != "tools")      // 该协议忽略工具定义断点
  if caps.promptCacheMode == "last_breakpoint_only":
    allow_tail = false                               // 防止每步重写缓存反而更贵

  budget = caps.maxCacheBreakpoints                  // 默认 4
  // 1. 最后一个工具定义
  if budget > 0 and "tools" in targets and req.frozenTools.length > 0:
    mark_breakpoint(req.frozenTools[-1]); budget -= 1
  // 2. 系统提示词首尾静态块（只有 1 块时只打 1 个）
  if budget > 0 and "system" in targets and req.systemBlocks.length > 0:
    mark_breakpoint(req.systemBlocks[0]); budget -= 1
  if budget > 0 and "system" in targets and req.systemBlocks.length > 1:
    mark_breakpoint(req.systemBlocks[-1]); budget -= 1
  // 3. 消息尾部（跳过纯 marker/empty 消息）
  if budget > 0 and "messages" in targets and allow_tail:
    tail_idx = find_last_non_marker_message(req.messages)
    if tail_idx >= 0: mark_breakpoint(req.messages[tail_idx])
  return req
```

> **Canonical 序列化**：`frozenTools` 与其 `parameters_schema` 必须在会话启动时按键字典序递归排序后序列化，且运行期间禁止重排或修改。

### 3.4 错误分类、重试矩阵与显式隔离降级

下面展示错误进来后的判定顺序——**先挖嵌套 JSON、再判限流否决、认证严格认状态码**：

```text
收到原始错误 err
   │
   ▼
递归挖掘对象 + 解析嵌套 JSON 字符串（MAX_WALK_DEPTH = 8）
   │
   ├── 证书/握手失败 ───────────────────────────► tls_error (0 次重试，立即终止)
   ├── HTTP 401 / 403 ──────────────────────────► auth_error (0 次重试，提示刷新凭据)
   ├── 明确账单/配额耗尽或钩子拒绝 ──────────────► quota_exhausted (0 次重试，上报)
   ├── 内容安全过滤标记 ────────────────────────► content_filter (0 次重试，明确提示)
   ├── HTTP 429 或命中 RATE_LIMIT_PATTERNS ─────► rate_limit (优先于溢出判定！)
   ├── 5 类 POSIX 网络不可达码 ─────────────────► network_unreachable (1h 独立预算)
   ├── 请求超时 / 首包超时 ─────────────────────► timeout (最多 3 次)
   ├── HTTP 500/502/503/529 ────────────────────► server_error (退避；WS 可降级 HTTPS)
   ├── strict 工具超限/非法关键字 ──────────────► strict_tool_rejected (整会话降级非 strict)
   ├── InvalidReasoning 且带空 signature ───────► invalid_reasoning (剥离空签名重发 1 次)
   └── 排除限流后命中溢出特征 ──────────────────► context_overflow (移交 03 模块压缩)
```

```ts
export type ModelErrorKind =
  | "rate_limit" | "context_overflow" | "media_limit" | "payload_too_large"
  | "invalid_reasoning" | "strict_tool_rejected" | "auth_error" | "tls_error"
  | "network_unreachable" | "timeout" | "server_error" | "content_filter"
  | "quota_exhausted" | "aborted" | "unknown";
```

| 错误类别 | 精确判定规则 | 重试/恢复动作 | 上限与退避 |
| --- | --- | --- | --- |
| `tls_error` | 证书校验/握手错误码 | **永不重试** | `0` 次 |
| `auth_error` | **仅认 HTTP 401/403**（不匹配文本 `"unauthorized"`） | **永不重试**，提示刷新凭据 | `0` 次 |
| `quota_exhausted` | 明确账单/配额耗尽错误码 | **永不重试**，终止并上报 | `0` 次 |
| `content_filter` | 服务端明确内容过滤标记 | **永不重试**，返回明确提示 | `0` 次 |
| `rate_limit` | HTTP 429（限流状态码）或 `RATE_LIMIT_PATTERNS`（优先于溢出判定） | 指数退避 + jitter；尊重 `Retry-After`（封顶 `15m`） | 通用 3–10 次（`1s–15s`） |
| `network_unreachable` | `ENOTFOUND/EAI_AGAIN/ENETUNREACH/EHOSTUNREACH/ENETDOWN` | 独立长预算重试（可按部署配置缩减） | 间隔封顶 `30s`，总预算上限 `1h` |
| `timeout` | 请求超时 / 流首包超时 | 有限重试；流式中断仅在无可见输出前重发 | `maxTimeoutRetries = 3` |
| `server_error` | HTTP 500/502/503/529（服务端故障或过载，尊重 `x-should-retry`） | 指数退避；WebSocket 多次失败可降级 HTTPS | 3–10 次，封顶 `10s–15s` |
| `strict_tool_rejected` | strict 数量/关键字拒绝 | 记住该 `sessionId`（有界集合 10k），**整会话降级非 strict** | 重发 1 次 |
| `invalid_reasoning` | 报错含 reasoning 且发出过 `signature: ""` | 记住 `routeKey` 强制要求签名，剥离空签名块 | 重发 1 次 |
| `context_overflow` | 排除 `RATE_LIMIT_PATTERNS` 后匹配溢出码/语义 | 移交 03 上下文与压缩（按 SKILL.md §3 按需加载） | 压缩后重发 1 次 |

- **模型切换 / 降级铁律**：只在以下三个边界允许切换模型，并必须记录事件日志：
  1. 会话尚未发出首轮请求前的故障路由；
  2. 主模型连续重试耗尽，且明确允许重放**新前缀**的整会话迁移（重置缓存基线并重新注入 `system + tools`）；
  3. 派生独立上下文的子 Agent（显式指定不同 `model`）。
  **严禁**为了省单步费用在长会话中途临时切模型。
- **流式中断恢复**：如果已经向用户吐出部分 `text_delta` 后连接断开，**绝不静默丢弃并重发**；应标记 `finish_reason="error"` 或按协议记录中断，交由上层决定“续写”还是“通知用户”。只有在**尚未产出可见输出前**才允许自动无感重试。

### 3.5 弱模型专门兼容层（Weak-Model Compatibility Layer）

当目标模型 `capabilities().nativeToolCalling == false` 或被配置为 `profile: "weak_model"` 时，在适配层挂载该插件（**主循环代码零修改**）：

#### (a) 确定性 XML/JSON 围栏工具协议（仅限适配器内部）

在系统提示词末尾（冻结前）追加极简协议说明，要求弱模型每次只按成对闭合标签输出工具调用：

````xml
<tool_call>
{"id": "call_1", "name": "read_file", "arguments": {"path": "src/main.ts", "start_line": 1}}
</tool_call>
````

**确定性解析器规则**（严禁用正则从自然语言散文里“猜动作”）：

1. 仅识别顶层成对闭合的 `<tool_call>...</tool_call>` 块；若出现未闭合 `<tool_call>` 且 `finish_reason == "length"`，按**截断**拒执行，并产出错误提示要求拆小重发。
2. 块内优先 `JSON.parse`，仅允许单个确定性 JSON 修复步骤（剥离偶发的 ```` ```json ```` 外壳、去除尾逗号）；解析仍失败则**绝不执行**，把原文摘录（上限 `2048` chars）与精确解析错误位置回填给模型重试。
3. 未被 `<tool_call>` 包裹的文本原样作为 `text_delta`；解析出的调用严格转成标准 `ToolCall` 结构交给主循环。

#### (b) 无歧义参数自动修复

这里的“无歧义”意思是：对照 JSON Schema（描述工具参数合法格式与类型的开放标准），**有且只有唯一一种正确理解方式**时才自动转换；只要存在猜测空间，一律原样退回让模型自己改。

```text
function repair_unambiguous_args(tool_name, raw_args, schema, tool_registry, depth=0):
  if depth > 6: return raw_args                         // 递归深度上限 = 6，防调用栈溢出
  fixes = []
  // 1. 别名映射（仅当原名不存在、目标名存在且无多别名冲突时启用，如 bash/Bash -> shell）
  if not tool_registry.has(tool_name) and unique_alias_target(tool_name) != null:
    tool_name = unique_alias_target(tool_name)
    fixes.append("alias_mapped")
  // 2. 字符串化的根对象/嵌套对象 -> JSON.parse 后验证匹配 schema.type == "object"
  // 3. 字符串化的数组 -> JSON.parse 后验证匹配 schema.type == "array"
  // 4. 数字/布尔字符串 -> 原生类型（如 "20" -> 20，"false" -> false；仅当原 schema 明确不接受 string）
  // 5. 可选字段值为 null 且 schema 不允许 null -> 删除该键（转为省略）
  // 6. 封闭对象（additionalProperties: false，禁传未声明字段）-> 剔除多余未知字段并记录被剔除键名
  // 注意：凡存在联合类型歧义（如 oneOf [string, int]）或无法唯一确定，绝不猜测，原样交由校验器报错！
  return { tool_name, args, fixes }
```

> 若触发了自动修复，在 `after_tool` 返回结果末尾附带一次性轻量提示（例如 `[note: auto-repaired 'limit' from string "20" to integer 20; pass native JSON types next time]`），教模型在后续轮次纠正调用习惯。

#### (c) 防跑偏脚手架（Weak-Model Scaffolding）

- **单步聚焦**：在弱模型配置下，系统提示词与 `<system-reminder>`（运行时附加在末尾的内部提示块）约束“每轮只专注当前最小一步，先验证再推进”。同时**禁用多工具并发盲改**：把 `write/edit/shell` 强制设为单步串行，每次只允许 1 个变更调用，确认结果后再发下一步。
- **显式检查清单**：通过工作计划文件（见 06 记忆与 Skills（按 SKILL.md §3 按需加载））要求每次变更后勾销并附带真实命令输出证据。
- **Schema 精准自愈错误格式**：

```json
{
  "ok": false,
  "error_kind": "invalid_args",
  "tool": "edit_file",
  "issues": [{ "path": "$.start_line", "expected": "integer >= 1", "received": "\"abc\"" }],
  "raw_excerpt": "{...<=2048 chars...}",
  "hint": "Resend the tool call with native JSON types matching the schema."
}
```

### 3.6 空闲缓存保活、增量服务端续接与思考等级切换（适用等级：Standard / Production）

> **术语大白话**：**提示词缓存保活**就是用户离开电脑去喝杯咖啡时，系统在确认“保活花的小钱比待会儿整段重算便宜”的前提下，隔一阵轻点一下缓存给它续命，免得用户回来第一句话就按全价重算整段长对话。**服务端增量续接**就是如果模型服务方记得你上次聊到哪儿，这次只把新加的几句话发过去，不用每次把整本书再传一遍。

举个日常例子：工程师正让助手分析一个 12 万字的大型项目，聊到一半去开了 20 分钟会。如果缓存 5 分钟就过期，回来继续问一个简单问题，又要花全价和几秒钟把 12 万字从头算一遍；或者工程师觉得当前问题有点难，临时把思考等级从“轻度思考”调成“深度思考”，如果适配层因此把系统前缀或工具顺序改掉了，缓存同样会瞬间作废。

三项配套机制（开关均对齐 [`../assets/run-config.schema.json`](../assets/run-config.schema.json) 的 `kv_cache` 字段，`Lite` 等级默认关闭）：

1. **空闲期间的提示词缓存保活（`idle_keepalive_enabled` / `idle_keepalive_max_minutes`）**：
   - 仅当“**预计省下的重算成本 > 一次保活刷新成本**”且会话空闲时间未超过 `idle_keepalive_max_minutes`（默认 `30` 分钟）时，在缓存即将过期前发一次极简保活请求（不改前缀字节、不增加正式对话记录、输出预算设最小）。
   - 超过 `30` 分钟用户仍未回来、或会话已结束/暂停等待长审批、或剩余预算紧张时，立刻停止保活，防止白烧钱。
2. **只发送增量的服务端会话续接（`incremental_session_resume`）**：
   - 当上游服务支持基于会话线程 ID 的状态续接时，适配层保存 `last_synced_seq`（上次已同步给服务端的消息序号）和历史哈希指纹。下一轮只发送 `seq > last_synced_seq` 的新增消息，大幅减少网络传输体积。
   - **安全回退铁律**：一旦检测到历史被压缩重建、发生分叉/回滚、消息内容哈希变化、或服务端返回线程失效错误，立即自动回退为发送完整请求，并更新 `last_synced_seq`，确保模型看到的上下文永远与本地一致。
3. **中途改变思考等级时保留缓存（`preserve_cache_on_thinking_change`）**：
   - 在会话中途调整思考等级（如低/中/高档）时，适配层把该档位作为**独立请求控制参数**传递，**严禁改写 `system_prompt`、`frozen_tools` 或已发送的历史消息字节**（若目标协议本身需要通过消息参数变更，则在支持范围内放在不影响静态前缀边界的控制字段上），最大程度保住已积累的提示词缓存。

```text
function decide_idle_keepalive(session, cache_state, cfg, clock):
  if not cfg.kv_cache.idle_keepalive_enabled: return false
  if session.status != "idle": return false
  idle_minutes = (clock.now() - session.last_activity_at) / 60_000
  if idle_minutes >= cfg.kv_cache.idle_keepalive_max_minutes: return false   // 默认 30 分钟封顶
  if cache_state.remaining_ttl_ms > 30_000: return false                     // 尚未临近过期，无需刷新
  // 成本划算校验：预计冷缓存全量重算费用必须明显高于一次保活写入费用
  return cache_state.estimated_miss_cost_usd > cache_state.estimated_keepalive_cost_usd * 1.5
```

---

## 4. 正反例对比

### 反例 1：把 TPM 限流误判成上下文溢出 + 匹配报错文案里的 `"unauthorized"`

```ts
// ❌ 错误：粗糙字符串匹配导致严重误判和错误恢复路径
function classify(err: any) {
  const msg = String(err.message).toLowerCase();
  if (msg.includes("tokens")) return "context_overflow";     // TPM 限流被误判，白白触发压缩丢历史！
  if (msg.includes("unauthorized")) return "auth_error";     // 业务文本含“user unauthorized”误断开连接
  if (err.code === "UNABLE_TO_VERIFY_LEAF_SIGNATURE") return "retry"; // TLS 证书错误无限重试
}
```

**正例**：先做最大深度 `8` 的嵌套 JSON 挖掘提取真实状态码与结构化错误体；`RATE_LIMIT_PATTERNS` 优先否决 `context_overflow`；`auth_error` 严格只认 HTTP `401/403`；TLS 证书错误直接判为不可重试终止态。

### 反例 2：会话中途热切模型 & 给只认末断点的协议尾部打断点

```text
❌ 错误：
  - 主会话用旗舰推理模型聊到 120k tokens，突然切到轻量小模型做一次总结问答（冷缓存重算 120k tokens，反而更贵）；
  - 给所有协议统一在 messages[-1] 注入缓存断点（last_breakpoint_only 协议每轮只认最后一个断点，导致每步重写缓存）；
  - 在压缩摘要里保留前 10 轮的全部思考块原文（直接撑爆压缩请求）。
```

**正例**：要用小模型就开独立子 Agent、只传精简交接说明；根据 `ModelCapabilities` 按四类缓存协议注入断点（`last_breakpoint_only` 关尾部自动打点、`system_and_message_breakpoint` 跳工具断点、`automatic_prefix` 跳显式断点）；跨模型或压缩摘要时安全剥离 `native` 思考块。

### 反例 3：弱模型自由文本正则猜测 vs 确定性协议 + 无歧义修复

```text
❌ 错误：regex = /我要运行\s*(.+)/ 匹配模型散文并直接丢进 shell —— 幻觉举例或引用文档就能误触发破坏性命令。
✅ 正确：强制 <tool_call>{...}</tool_call> 确定性围栏解析 + 严格 JSON Schema 校验；仅做无歧义类型修复（depth ≤ 6），有歧义或未闭合截断直接拒执行并回填精确字段错误。
```

---

## 5. 分步施工指南

1. **定义统一接口与能力表**：实现 `ModelCapabilities`、`ModelRequest`、`StreamEvent`、`ModelAdapter`，用编译期穷尽映射表（`Record<Capability, WireField | null>`）杜绝漏配。
2. **实现 Canonical 序列化与 `inject_cache_breakpoints`**：保证 `frozenTools` 字典序稳定序列化，实现 `cap=4` 与四类缓存协议（`explicit_breakpoint` / `automatic_prefix` / `system_and_message_breakpoint` / `last_breakpoint_only`）特判，以及 `cacheRetention="none"` 旁路。
3. **实现思考块往返路由器**：支持 `native` 透传、跨路由剥离，以及维护 `route_memory`（遇到 `InvalidReasoning` + 空签名自动标记该路由强制要签名）。
4. **实现深层错误分类器与重试控制器**：支持嵌套 JSON 挖掘（`depth ≤ 8`）、`RATE_LIMIT_PATTERNS` 优先、`401/403` 严格状态码、TLS `0` 重试、`Retry-After` 封顶（`15 min`）、5 类网络不可达码独立预算（`1h` / 间隔 `30s`）及 WebSocket→HTTPS 降级接口。
5. **实现弱模型兼容层（独立可插拔包装器）**：封装 `<tool_call>` 围栏解析器（处理截断未闭合）、无歧义 `repair_unambiguous_args`（`depth ≤ 6` + 冲突安全别名）、精确 Schema 自愈错误格式化及单步串行防跑偏开关。
6. **接入 Strict 工具会话级降级与切换边界**：维护有界降级集合（上限 `10_000`）；仅允许在会话启动、独立子 Agent、或整会话迁移重置边界切换模型。
7. **跑通跨适配器一致性测试**：用同一个 `MockModelAdapter`（按预设脚本返回结果的假模型适配器，见 07 模块）+ 1 个弱模型模拟适配器 + 1 个旗舰推理模型真实适配器跑通全部验收门禁。

---

## 6. 硬性验收门禁

以下全部断言必须通过**本次新执行**的自动化测试：

- [ ] **能力映射穷尽性**：新增测试枚举项时编译或静态检查能强制报错提示补充映射；主循环代码中搜索不到任何硬编码厂商或模型家族名称字符串（如占位示例 `"vendor_a"` / `"model_family_b"` 对应的真实厂商名）。
- [ ] **Cache 断点协议特判**：同一请求分别输入 `explicit_breakpoint` / `system_and_message_breakpoint` / `last_breakpoint_only` / `automatic_prefix` 能力配置 → 断点数 ≤ `4`；`system_and_message_breakpoint` 不在 tools 上打点；`last_breakpoint_only` 不在消息尾部自动打点；`automatic_prefix` 与 `cacheRetention="none"` 时显式断点数为 **0**。
- [ ] **思考块签名自适应**：模拟路由返回 `InvalidReasoning`（请求含 `signature: ""`）→ 自动剥离空签名块重试 1 次成功，且该路由后续请求不再发空签名；跨路由请求绝不携带源路由 `native.signature`。
- [ ] **错误分类精准度**：
  - 嵌套在 `message` JSON 字符串内的 HTTP 429 `"tokens exceeded"` → 分类为 `rate_limit` 而非 `context_overflow`；
  - HTTP 500 文案含 `"unauthorized"` → 分类为 `server_error` 而非 `auth_error`；
  - TLS 证书错误 → 重试次数 **0**；
  - `Retry-After: 999999` → 实际等待被封顶在配置上限内。
- [ ] **Strict 工具降级防抖**：模拟首次请求返回 strict 工具超限错 → 降级非 strict 重发成功，第 2 轮直接发非 strict（不再触发 400）。
- [ ] **弱模型 XML 围栏与参数修复**：
  - 合法 `<tool_call>` 正确解析为标准 `ToolCall`；`finish_reason="length"` 且未闭合的 `<tool_call>` **0 次执行**并返回截断错误；
  - `{"limit": "20", "items": "[\"a\"]", "extra": 1}`（封闭 schema，int + string[]）→ 修复为 `{limit: 20, items: ["a"]}` 并附带纠正提示；联合类型有歧义输入 → **不猜测**，返回带路径的 `invalid_args`；递归深度 > 6 不栈溢出；
  - `bash` 别名在无冲突时映射至 `shell`，若已注册同名工具或存在歧义冲突则不映射。
- [ ] **禁止会话中途隐式切模型**：断言运行器在未触发显式迁移或子 Agent 创建时，连续多轮的 `routeKey` 必须保持恒定。

---

## 7. 反借口表

| 常见偷懒借口 | 强硬反驳与强制要求 |
| --- | --- |
| “先只对接一家 SDK，字段直接透传到主循环里，以后要换再抽” | 一旦厂商私有对象漏进主循环，迁移成本会指数级放大，且无法用 Mock 一致性测试验证。**必须**从第一天就隔离在 `ModelAdapter` 内部。 |
| “为了兼容弱模型，直接把主循环改成正则解析自然语言吧” | 自然语言正则极易误执行引用的文本或示例，彻底破坏安全与稳定性。**必须**把结构化围栏协议封死在弱模型适配层内，并严格经 Schema 校验。 |
| “简单问题临时切便宜模型回答一下，主会话省点钱” | 缓存按模型隔离；长会话热切模型导致冷缓存全量重建，成本和延迟往往反升。省钱必须通过**独立上下文子 Agent** 或**新会话路由**实现。 |
| “所有模型都用同一套缓存断点和重试逻辑就行” | 工具断点会被部分协议忽略，尾断点会让仅认末断点的协议反增成本，TLS 错误重试纯属浪费，TPM `"tokens exceeded"` 误触发压缩会毁掉上下文。**必须**按能力表与精确错误码分支。 |
| “参数修复器顺便帮模型猜一下模糊字段值吧” | 有歧义的猜测会静默改错用户意图（如误删或错改参数）。**只允许**在 JSON Schema 完全无歧义时做确定性类型修复，否则把精确错误还给模型自愈。 |
| “遇到 `InvalidReasoning` 就把所有思考功能关掉” | 关掉思考会断崖式拉低复杂任务准确率。只需按 `routeKey` 剥离空签名或跨厂商 `native` 字段，同路由有效签名必须无损保留。 |

---

## 8. 上层扩展接口

1. **新增协议 / 网关适配器**：实现 `ModelAdapter` 接口并注册 `ModelCapabilities` 映射表，跑通第 6 节一致性门禁即可零改内核上线。
2. **自定义弱模型 Profile**：业务层可按模型档位开启 `weak_model` 包装器，配置别名映射表、是否允许单轮多写工具并发、以及最大连续自愈重试次数。
3. **跨模型路由与成本网关**：在**新会话创建**与**子 Agent 分派**两个边界接入 `ModelRouter`（按任务复杂度/风险/预算选型），记录每条 `routeKey` 的缓存命中率与延迟指标（详见 14 评测与可观测性（按 SKILL.md §3 按需加载））。
4. **传输层降级钩子**：针对支持多传输（如 WebSocket / HTTPS SSE）的协议，在适配器内部维护状态机降级，对主循环保持 `StreamEvent` 契约完全透明。
5. **自定义压缩/摘要模型绑定**：若允许独立小模型摘要（关闭缓存写入 `cacheRetention="none"`），必须通过显式配置注入并复用 03 上下文与压缩（按 SKILL.md §3 按需加载） 的残缺摘要拒存护栏。
