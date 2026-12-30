# 05. 模型适配层与弱模型兼容（Model Adapter & Weak-Model Compatibility）

> **模块定位**：彻底隔离不同 LLM 厂商协议、能力差异、Reasoning 签名、KV-Cache 断点与重试语义，并为不支持原生 Tool Calling 或易出错的弱模型提供确定性兼容脚手架。  
> **前置依赖**：[01 数据模型与持久化存储](./01-data-model-and-storage.md)、[02 Agent 主循环](./02-agent-loop-and-control-flow.md)。  
> **对齐契约**：[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/tool-def.schema.json`](../assets/tool-def.schema.json)。  
> **关联模块**：[03 上下文与压缩](./03-context-and-compaction.md)、[04 工具与权限](./04-tools-permissions-and-security.md)、[07 Mock 验收测试](./07-acceptance-test-suite.md)。

---

## 1. 解决的核心问题

跨厂商、跨模型（从顶级推理模型到轻量开源/本地弱模型）部署同一个 Agent 内核时，适配器设计粗糙会引发五类高频生产故障：

1. **厂商私有字段污染内核**：在主循环里写满 `if (provider === "anthropic")` / `if (model.startsWith("gemini"))`，新增模型时手写 `switch` 遗漏分支，导致能力静默退化或运行时崩溃。
2. **Reasoning / Thinking 块丢签名或撑爆请求**：把推理模型的思考块转成纯文本丢掉厂商签名，下一轮回传直接报 `InvalidReasoning`；或在跨厂商切换、压缩摘要时盲目重放旧思考块，导致摘要请求比原上下文还要大。
3. **Cache 断点打错位置反而更贵**：忽略不同模型家族的缓存断点规则（如 Qwen 忽略工具断点、Gemini 只认最后一个断点），或对一次性压缩摘要打开 cache write，白白支付高额写入成本。
4. **错误误分类与缓存雪崩式切换**：把 TPM 限流 `"tokens exceeded"` 误判成上下文溢出；把错误文本里的 `"unauthorized"` 当成 HTTP 401；对 TLS 证书错误死循环重试；或为了省钱在 100k tokens 会话中途热切小模型，导致冷缓存重建反而更贵更慢。
5. **弱模型不会原生调工具或反复写错参数**：不支持原生 Tool Calling 的模型把工具调用写成自由文本；弱模型常把整数传成 `"20"`、把对象序列化成字符串、漏必填项或并发盲改多个文件导致任务彻底跑偏。

**何时必须读本模块**：实现统一 `ModelAdapter`、对接新模型/网关、配置 Prompt Cache 断点、处理推理模型 Thinking 块、设计重试/降级/路由策略，或让内核稳定驱动弱模型。

---

## 2. 为什么这么设计

### 2.1 穷尽式能力建模，拒绝散落的 `if/else`
- **源码依据**：
  - OpenCode v2（`packages/ai/src/protocols/`）将 **58 个协议实现**完全收敛在适配层之内，内核只认识统一的规范消息、部件与事件。
  - Cline SDK（`llms/src/providers/model-capabilities.ts`）采用**编译期穷尽映射表** `Record<ModelCapability, GatewayModelCapability | null>`，新增能力时编译器强制要求每个适配器显式决定支持、转换还是置 `null`，彻底消除手写 `switch` 的静默漂移。
  - Pi（`strict-tool-rejections.ts`）针对 Claude strict tool 限额（实测约 20 个 strict 工具、16 个可选/联合参数）或非法关键字（如 `nullable`、`x-order`）触发报错后，将该会话记入有界集合（上限 `10_000`），**整会话降级为非 strict**，避免每轮试错破坏 KV-Cache。

### 2.2 Reasoning 块无损透传与空签名自适应
- **源码依据**：
  - OpenCode v2（`session-message.ts`）在 `reasoning` 部件上用 `native` 字段按 `metadataKey` 原样保存厂商签名与加密状态，做到同一模型路由内无损往返；当遇到 `InvalidReasoning` 且检测到请求带空签名 `signature === ""` 时（`step.ts:276-288, 460-467`），自动标记该路由强制要求签名并剥离无签名思考块后重试。
  - Pi（`compaction/utils.ts`）明确注释：重放的 thinking 往往不在活跃上下文中，压缩序列化时**必须主动丢弃旧 thinking 块**，否则摘要请求反而可能超出原窗口。

### 2.3 Prompt Cache 断点必须遵循模型家族特判
- **一线与源码依据**：
  - OpenCode v2（`cache-policy.ts`）默认断点上限 **`cap = 4`**，按顺序注射：① 最后一个工具定义；② 首尾两个系统提示词块；③ 对话尾部（`tail: 1`，跳过纯 marker 消息）。并严格按家族特判：
    - **Anthropic 类显式断点**：完整启用（上限 4）。
    - **Qwen**：忽略工具定义上的断点，仅 `targets: ["system", "messages"]`。
    - **Gemini**：仅使用最后一个断点；若打在消息尾部会每步重写缓存反而更贵，因此禁止盲目尾部自动打点。
    - **OpenAI**：隐式前缀缓存，跳过显式断点注入。
  - Pi（`compaction.ts`）：压缩/分支摘要请求强制 `cacheRetention: "none"`（除非复用原前缀做原地压缩，见 [03 上下文与压缩](./03-context-and-compaction.md)），避免一次性摘要白付 cache write 费。

### 2.4 错误分类深层挖掘、传输降级与禁止会话中途热切模型
- **错误分类（Cline SDK `error-classification.ts`）**：许多中转网关把上游错误 JSON 序列化后塞进 `message` 字符串。必须递归遍历错误对象（`MAX_WALK_DEPTH = 8`）并二次解析嵌套 JSON；用 **`RATE_LIMIT_PATTERNS` 否决误伤**（防止 TPM `"tokens exceeded"` 被当成 `context_overflow`）；**认证错误仅认 HTTP 401/403 状态码**，绝不匹配文本中的 `"unauthorized"`。
- **精细重试与传输降级**：
  - OpenCode v2（`model-retry.ts`）：通用退避 2s 起、封顶 10s、`recurs(10)` + jitter；`Retry-After` 封顶 `15 min`；5 类 POSIX 网络不可达码（`ENOTFOUND/EAI_AGAIN/ENETUNREACH/EHOSTUNREACH/ENETDOWN`）独立 1 小时预算（间隔封顶 `30s`）；**TLS 证书错误永不重试**；超时重试上限 `MAX_TIMEOUT_RETRIES = 3`；一次性调用 `ONE_SHOT_RETRIES = 3` 且尊重 `x-should-retry` 响应头。
  - Codex（`responses_retry.rs`）：WebSockets 重连 5s→60s 翻倍，耗尽后**自动降级 HTTPS**；明确列出不可重试终止态 `is_terminal_sampling_outcome`（如账单/预算超限、钩子拒绝）。
- **禁止会话中途切模型**：Claude Code（Thariq @trq212）提醒：缓存按模型隔离，积累 100k tokens 的强模型会话临时切小模型问简单问题，重建缓存往往更贵；Cognition 实践也证实弱模型做主 Agent 往往不知道何时求助强模型，完整复制上下文交给强模型才有效。**正确路由/Fallback 只发生在会话启动、全新子 Agent 交接，或整个主模型持续不可用后的显式迁移重置点**。

### 2.5 弱模型兼容必须下沉到适配层，绝不污染主循环
- **核心原则**（Manus 提醒不过拟合单一模型缺陷 + 通用内核红线）：不要为了迁就当前弱模型而把主循环改造成正则表达式猜文本的状态机。应通过**可插拔的弱模型兼容层**完成：① 确定性 XML/JSON 围栏工具协议封装；② 无歧义 Schema 参数自动修复（吸收 OpenCode v2 `tool-input-repair.ts`）；③ 精确 Schema 校验错误自愈；④ 防跑偏脚手架。随着模型升级，只需关闭兼容层开关或精简提示词（Anthropic 为新一代模型删去 Claude Code 80%+ 系统提示词仍无评测下降）。

---

## 3. 最优实现方案

### 3.1 统一 `ModelAdapter` 与穷尽式能力声明

```ts
export interface ModelCapabilities {
  nativeToolCalling: boolean;
  strictToolSchema: boolean;          // 若网关拒绝则整会话降级 false（防缓存抖动）
  maxStrictTools: number | null;      // 如某类模型限 20，未知填 null
  reasoningBlocks: boolean;
  reasoningRequiresSignature: boolean;
  promptCacheMode: "explicit_breakpoints" | "implicit_prefix" | "none";
  maxCacheBreakpoints: number;        // 显式模式下默认 4
  cacheTargets: Array<"tools" | "system" | "messages">;
  cacheTailEnabled: boolean;          // Gemini 设为 false 避免尾部重写更贵
  vision: boolean;
  pdfInput: boolean;
  audioInput: boolean;
  structuredJsonSchema: boolean;
  streaming: boolean;
  maxContextTokens: number;
  maxOutputTokens: number;
}

export interface ModelRequest {
  systemBlocks: TextBlock[];          // 静态在前，严格保持顺序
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
  | { type: "finish"; reason: "stop" | "tool_calls" | "length" | "content_filter" | "error" | "aborted"; usage: TokenUsage };

export interface ModelAdapter {
  readonly routeKey: string;
  capabilities(): ModelCapabilities;
  stream(req: ModelRequest, signal: AbortSignal): AsyncIterable<StreamEvent>;
  // 阻塞调用仅作为 stream 的折叠包装，不重复实现两套协议逻辑
}
```

> **编译期防漂移**：对网关或厂商能力映射，使用 `const CAPABILITY_MAP: Record<CapabilityKey, WireField | null>`，禁止手写缺 `default` 的 `switch`。

### 3.2 Reasoning 块跨厂商安全往返策略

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
        continue                                     // 剥离空/缺失签名块防 InvalidReasoning
      out.append(part)                               // 同路由原样透传 native 签名，保缓存
    else:
      // 跨厂商切换/子 Agent 交接：绝不把 A 厂商签名发给 B 厂商，剥离 native 签名
      out.append({ type: "reasoning_summary_dropped" })  // 或仅保留必要的可见摘要，不冒充原生思考块
  return out
```

### 3.3 Prompt Cache 断点放置器

```text
function inject_cache_breakpoints(req: ModelRequest, caps: ModelCapabilities):
  if req.cacheRetention == "none" or caps.promptCacheMode != "explicit_breakpoints":
    return strip_all_breakpoints(req)
  budget = caps.maxCacheBreakpoints   // 默认 4
  // 1. 最后一个工具定义（受 caps.cacheTargets 控制；Qwen 跳过）
  if budget > 0 and "tools" in caps.cacheTargets and req.frozenTools.length > 0:
    mark_breakpoint(req.frozenTools[-1]); budget -= 1
  // 2. 系统提示词首尾静态块（单块只打 1 个）
  if budget > 0 and "system" in caps.cacheTargets and req.systemBlocks.length > 0:
    mark_breakpoint(req.systemBlocks[0]); budget -= 1
  if budget > 0 and "system" in caps.cacheTargets and req.systemBlocks.length > 1:
    mark_breakpoint(req.systemBlocks[-1]); budget -= 1
  // 3. 消息尾部（跳过纯 marker/empty 消息；Gemini 设 cacheTailEnabled=false 跳过）
  if budget > 0 and "messages" in caps.cacheTargets and caps.cacheTailEnabled:
    tail_idx = find_last_non_marker_message(req.messages)
    if tail_idx >= 0: mark_breakpoint(req.messages[tail_idx])
  return req
```

> **Canonical 序列化**：`frozenTools` 与其 `parameters_schema` 必须在会话启动时按键字典序递归排序后序列化，且运行中禁止重排或修改。

### 3.4 错误分类、重试矩阵与显式隔离 Fallback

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
| `content_filter` | Provider 明确内容过滤标记 | **永不重试**，返回明确提示 | `0` 次 |
| `rate_limit` | HTTP 429 或 `RATE_LIMIT_PATTERNS`（优先于溢出判定） | 指数退避 + jitter；尊重 `Retry-After`（封顶 `15m`） | 通用 3–10 次（`1s–15s`） |
| `network_unreachable` | `ENOTFOUND/EAI_AGAIN/ENETUNREACH/EHOSTUNREACH/ENETDOWN` | 独立长预算重试（可按部署配置缩减） | 间隔封顶 `30s`，总预算上限 `1h` |
| `timeout` | 请求超时 / 流首包超时 | 有限重试；流式中断仅在无可见输出前重发 | `maxTimeoutRetries = 3` |
| `server_error` | HTTP 500/502/503/529（尊重 `x-should-retry`） | 指数退避；WS 多次失败可降级 HTTPS | 3–10 次，封顶 `10s–15s` |
| `strict_tool_rejected` | strict 数量/关键字拒绝 | 记住该 `sessionId`（有界集合 10k），**整会话降级非 strict** | 重发 1 次 |
| `invalid_reasoning` | 报错含 reasoning 且发出过 `signature: ""` | 记住 `routeKey` 强制要求签名，剥离空签名块 | 重发 1 次 |
| `context_overflow` | 排除 `RATE_LIMIT_PATTERNS` 后匹配溢出码/语义 | 移交 [03 上下文与压缩](./03-context-and-compaction.md) | 压缩后重发 1 次 |

- **Fallback / 路由铁律**：只在以下三处切换模型并记录事件日志：① 会话尚未发出首轮请求前的故障路由；② 主模型连续重试耗尽且明确允许重放**新前缀**的整会话迁移（重置缓存基线并重新注入 `system + tools`）；③ 派生独立上下文的子 Agent（显式指定不同 `model`）。**严禁**为了省单步费用在长会话中途临时切模型。
- **流式中断恢复**：若已吐出部分 `text_delta` 后连接断开，**绝不静默丢弃重新发**；标记 `finish_reason="error"` 或按协议将中断记录交由上层决定“续写/通知用户”。仅在**尚未产出可见输出前**允许自动无感重试。

### 3.5 弱模型专门兼容层（Weak-Model Compatibility Layer）

当目标模型 `capabilities().nativeToolCalling == false` 或被配置为 `profile: "weak_model"` 时，启用该适配器插件（主循环代码**零修改**）：

#### (a) 确定性 XML/JSON 围栏工具协议（仅限适配器内部）
在系统提示词末尾（冻结前）追加极简协议说明，要求弱模型每次只按如下闭合标签输出工具调用：
````xml
<tool_call>
{"id": "call_1", "name": "read_file", "arguments": {"path": "src/main.ts", "start_line": 1}}
</tool_call>
````
**确定性解析器规则**（严禁用正则从散文里“猜动作”）：
1. 仅识别顶层成对闭合的 `<tool_call>...</tool_call>` 块；若出现未闭合 `<tool_call>` 且 `finish_reason == "length"`，按**截断**拒执行并产出错误提示要求拆小重发。
2. 块内优先 `JSON.parse`，仅允许单个确定性 JSON 修复步骤（剥离偶发的 ` ```json ` 外壳、去尾逗号）；解析仍失败则**绝不执行**，把原文摘录（上限 `2048` chars）与精确 JSON 解析错误位置回填给模型重试。
3. 未被 `<tool_call>` 包裹的文本原样作为 `text_delta`；解析出的调用严格转成标准 `ToolCall` 结构交给主循环。

#### (b) 无歧义参数自动修复（吸收 OpenCode v2 `tool-input-repair.ts`）
```text
function repair_unambiguous_args(tool_name, raw_args, schema, tool_registry, depth=0):
  if depth > 6: return raw_args                         // 递归深度上限 = 6，防栈溢出
  fixes = []
  // 1. 别名映射（仅当原名不存在、目标名存在且无多别名冲突时启用，如 bash/Bash -> shell）
  if not tool_registry.has(tool_name) and unique_alias_target(tool_name) != null:
    tool_name = unique_alias_target(tool_name)
    fixes.append("alias_mapped")
  // 2. 字符串化的根对象/嵌套对象 -> JSON.parse 后验证匹配 schema.type == "object"
  // 3. 字符串化的数组 -> JSON.parse 后验证匹配 schema.type == "array"
  // 4. 数字/布尔字符串 -> 原生类型（如 "20" -> 20，"false" -> false；仅当原 schema 明确不接受 string）
  // 5. 可选字段值为 null 且 schema 不允许 null -> 删除该键（转为省略）
  // 6. 封闭对象（additionalProperties: false）-> 剔除多余未知字段并记录被剔除键名
  // 注意：凡存在联合类型歧义（如 oneOf [string, int]）或无法唯一确定，绝不猜测，原样交由校验器报错！
  return { tool_name, args, fixes }
```
> 若触发了自动修复，在 `after_tool` 返回结果末尾附带一次性轻量提示（例如 `[note: auto-repaired 'limit' from string "20" to integer 20; pass native JSON types next time]`），教模型在后续轮次纠正调用习惯。

#### (c) 防跑偏脚手架（Weak-Model Scaffolding）
- **单步聚焦**：在弱模型配置下，系统提示词与 `<system-reminder>` 限制“每轮只专注当前最小一步，先验证再推进”；**禁用多工具并发盲改**（将 `write/edit/shell` 强制单步串行，每次只允许 1 个变更调用，待确认结果后再发起下一步）。
- **显式检查清单**：通过工作计划文件（见 [06 记忆与 Skills](./06-memory-skills-and-knowledge.md)）要求每次变更后勾销并附带真实命令输出证据。
- **Schema 精准自愈错误格式**：
  ```json
  { "ok": false, "error_kind": "invalid_args", "tool": "edit_file",
    "issues": [{ "path": "$.start_line", "expected": "integer >= 1", "received": "\"abc\"" }],
    "raw_excerpt": "{...<=2048 chars...}",
    "hint": "Resend the tool call with native JSON types matching the schema." }
  ```

---

## 4. 正反例对比

### 反例 1：把 TPM 限流误判成上下文溢出 + 匹配错误文本里的 `"unauthorized"`
```ts
// ❌ 错误：粗糙字符串匹配导致严重误判和错误恢复路径
function classify(err: any) {
  const msg = String(err.message).toLowerCase();
  if (msg.includes("tokens")) return "context_overflow";     // TPM 限流被误判，白白触发压缩丢历史！
  if (msg.includes("unauthorized")) return "auth_error";     // 业务工具返回“user unauthorized”误 kill 模型连接
  if (err.code === "UNABLE_TO_VERIFY_LEAF_SIGNATURE") return "retry"; // TLS 证书错误无限重试
}
```
**正例**：先做最大深度 8 的嵌套 JSON 挖掘提取真实状态码与结构化错误体；`RATE_LIMIT_PATTERNS` 优先否决 `context_overflow`；`auth_error` 严格只认 HTTP `401/403`；TLS 证书错误直接判为不可重试终止态。

### 反例 2：会话中途切模型 & 对 Gemini 尾部打缓存断点
```text
❌ 错误：
  - 主会话用强模型聊到 120k tokens，突然切到便宜小模型做一次总结问答（冷缓存重算 120k tokens，反而更贵）；
  - 给所有模型统一在 messages[-1] 注入 cache breakpoint（Gemini 每轮只取最后一个断点，导致每步重写缓存）；
  - 在压缩摘要里保留前 10 轮的全部 thinking 原文（直接撑爆压缩请求）。
```
**正例**：用小模型就开独立子 Agent 只传精简交接说明；根据 `ModelCapabilities` 按模型家族注入断点（Gemini 关尾部自动打点、Qwen 跳工具断点、OpenAI 跳显式断点）；跨模型或压缩摘要时安全剥离 `native` reasoning 块。

### 反例 3：弱模型自由文本 regex 猜测 vs 确定性协议 + 无歧义修复
```text
❌ 错误：regex = /我要运行\s*(.+)/ 匹配模型散文并直接丢进 shell —— 幻觉举例或引用文档就能误触发破坏性命令。
✅ 正确：强制 <tool_call>{...}</tool_call> 确定性围栏解析 + 严格 JSON Schema 校验；仅做无歧义类型修复（depth ≤ 6），有歧义或未闭合截断直接拒执行并回填精确字段错误。
```

---

## 5. 分步施工指南

1. **定义统一接口与能力表**：实现 `ModelCapabilities`、`ModelRequest`、`StreamEvent`、`ModelAdapter`，用编译期穷尽映射表（`Record<Capability, WireField | null>`）杜绝漏配。
2. **实现 Canonical 序列化与 `inject_cache_breakpoints`**：保证 `frozenTools` 字典序稳定序列化，实现 `cap=4` 与 Anthropic/Qwen/Gemini/OpenAI 家族特判，以及 `cacheRetention="none"` 旁路。
3. **实现 Reasoning 往返路由器**：支持 `native` 透传、跨路由剥离，以及维护 `route_memory`（遇到 `InvalidReasoning` + 空签名自动标记该路由强制要签名）。
4. **实现深层错误分类器与重试控制器**：支持嵌套 JSON 挖掘（`depth ≤ 8`）、`RATE_LIMIT_PATTERNS` 优先、`401/403` 严格状态码、TLS 0 重试、`Retry-After` 封顶、5 类网络不可达码独立预算及 WS→HTTPS 降级接口。
5. **实现弱模型兼容层（独立可插拔包装器）**：封装 `<tool_call>` 围栏解析器（处理截断未闭合）、无歧义 `repair_unambiguous_args`（`depth ≤ 6` + 冲突安全别名）、精确 Schema 自愈错误格式化及单步串行防跑偏开关。
6. **接入 Strict 工具会话级降级与 Fallback 策略**：维护有界降级集合（上限 `10_000`）；仅允许在会话启动/独立子 Agent/整会话重置边界切换模型。
7. **跑通跨适配器一致性测试**：用同一个 `MockModelAdapter` + 1 个弱模型模拟适配器 + 1 个强模型真实适配器跑通全部验收门禁。

---

## 6. 硬性验收门禁

以下全部断言必须通过**本次新执行**的自动化测试：

- [ ] **能力映射穷尽性**：新增测试枚举项时编译/静态检查能强制报错提示补充映射；主循环代码中 `grep` 不出现任何厂商名称字符串（如 `"anthropic"` / `"openai"` / `"gemini"` / `"qwen"`）。
- [ ] **Cache 断点家族特判**：同一请求分别输入 Anthropic / Qwen / Gemini / OpenAI 能力配置 → 断点数 ≤ `4`；Qwen 不在 tools 上打点；Gemini 不在消息尾部自动打点；`cacheRetention="none"` 时断点数为 **0**。
- [ ] **Reasoning 签名自适应**：模拟路由返回 `InvalidReasoning`（请求含 `signature: ""`）→ 自动剥离空签名块重试 1 次成功，且该路由后续请求不再发空签名；跨路由请求绝不携带源路由 `native.signature`。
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
- [ ] **禁止会话中途隐式切模型**：断言运行器在未触发显式迁移/子 Agent 创建时，连续多轮的 `routeKey` 必须保持恒定。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制要求 |
| --- | --- |
| “先只对接一家 SDK，字段直接透传到主循环里，以后要换再抽” | 一旦厂商私有对象漏进主循环，迁移成本会指数级放大且无法用 Mock 一致性测试验证。**必须**从第一天就隔离在 `ModelAdapter` 内部。 |
| “为了兼容弱模型，直接把主循环改成正则解析自然语言吧” | 自然语言正则极易误执行引用的文本或示例，彻底破坏安全与稳定性。**必须**把结构化围栏协议封死在弱模型适配层内，并严格经 Schema 校验。 |
| “简单问题临时切便宜模型回答一下，主会话省点钱” | 缓存按模型隔离；长会话热切模型导致冷缓存全量重建，成本和延迟往往反升。省钱必须通过**独立上下文子 Agent** 或**新会话路由**实现。 |
| “所有模型都用同一套 `cache_control` 和重试逻辑就行” | Qwen 忽略工具断点、Gemini 尾部断点反增成本、TLS 错误重试纯属浪费、TPM `"tokens exceeded"` 误触发压缩会毁掉上下文。**必须**按能力表与精确错误码分支。 |
| “参数修复器顺便帮模型猜一下模糊字段值吧” | 有歧义的猜测会静默改错用户意图（如误删或错改参数）。**只允许**在 JSON Schema 完全无歧义时做确定性类型修复，否则把精确错误还给模型自愈。 |
| “遇到 `InvalidReasoning` 就把所有思考功能关掉” | 关掉思考会断崖式拉低复杂任务准确率。只需按 `routeKey` 剥离空签名/跨厂商 `native` 字段，同路由有效签名必须无损保留。 |

---

## 8. 上层扩展接口

1. **新增协议 / 网关适配器**：实现 `ModelAdapter` 接口并注册 `ModelCapabilities` 映射表，跑通第 6 节一致性门禁即可零改内核上线。
2. **自定义弱模型 Profile**：业务层可按模型档位开启 `weak_model` 包装器，配置别名映射表、是否允许单轮多写工具并发、以及最大连续自愈重试次数。
3. **跨模型路由与成本网关**：在**新会话创建**与**子 Agent 分派**两个边界接入 `ModelRouter`（按任务复杂度/风险/预算选型），记录每条 `routeKey` 的缓存命中率与延迟指标（详见 [14 评测与可观测性](./14-evals-observability-and-production-ops.md)）。
4. **传输层降级钩子**：针对支持多传输（如 WebSocket / HTTPS SSE）的协议，在适配器内部维护状态机降级，对主循环保持 `StreamEvent` 契约完全透明。
5. **自定义压缩/摘要模型绑定**：若允许独立小模型摘要（关闭缓存写入 `cacheRetention="none"`），必须通过显式配置注入并复用 [03 上下文与压缩](./03-context-and-compaction.md) 的残缺摘要拒存护栏。
