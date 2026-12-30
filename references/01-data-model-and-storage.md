# 01. 数据模型与持久化存储（Data Model & Storage）

> **模块定位**：通用 Agent 内核的单一事实来源（Single Source of Truth）。  
> **前置依赖**：无（第 1 个实现模块）。  
> **对齐契约**：[`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)。  
> **关联模块**：[02 主循环](./02-agent-loop-and-control-flow.md)、[03 上下文与压缩](./03-context-and-compaction.md)、[04 工具与权限](./04-tools-permissions-and-security.md)、[10 检查点与分叉](./10-checkpoints-undo-and-branching.md)、[12 后台任务](./12-background-tasks-routines-and-triggers.md)。

---

## 1. 解决的核心问题

在任何需要多轮交互、工具调用或长时间运行的 Agent 系统中，只要不把“会话状态、工具意图、执行结果与运行时事件”建模为可恢复的持久化结构，生产环境一定会遇到以下四类灾难：

1. **流式并发撕裂**：模型流式输出文本、思考块和多个并行工具调用时，各通道并发更新同一条消息。若缺少部件级标识与序号，取消、重试或崩溃会导致半截 JSON 与结果错位。
2. **副作用盲目重跑**：进程在外部 API 调用途中 OOM 或重启，日志只记录了“完成的结果”而未记录“发起前的意图”。恢复时无法区分“未执行”与“已执行但未回写”，重放会导致重复扣款、重复发邮件或重复删除文件。
3. **上下文与日志耦合**：一旦把压缩（Compaction）或裁剪当作对原始消息表的原地删除，就永久丢失审计轨迹、故障复盘证据和回退/分叉能力。
4. **租户与并发越界**：多用户、多工作区共享同一存储时，缺少强制作用域键和写前认领（write-ahead claim）/ 租约栅栏（fencing token），会出现跨租户泄漏与双进程同时驱动同一会话的脑裂写入。

**何时必须读本模块**：构建任意持久化 Agent 内核、多轮工具调用、人工审批暂停恢复、断点续跑、多租户 SaaS 或需要可审计轨迹的系统。

**不适用场景**：无工具、无状态、单次 `prompt -> completion` API 调用。

---

## 2. 为什么这么设计

### 2.1 三层模型（`Session → Message → Part`）而非扁平 `content: string`
- **朴素方案如何失败**：早期实现常把消息存成 `{ role, content: string, tool_calls? }` 并在整轮完成后一次性写入数据库。OpenCode v2 源码（`publish-stream-event.ts`）明确指出：流式 Provider 循环与并行工具执行器会同时写入同一步骤；扁平消息既无法表达推理块的厂商原生签名（`native`）、流式未闭合的参数片段（`rawInput`）和执行中进度（`metadata`），也无法在崩溃时定位到**具体哪一个工具调用**仍停留在执行中。
- **一线工程依据**：OpenCode v2 采用 SQLite `session_v2 → session_message → session_part` 三层关系模型（并配套 `session_inbox` 与 `tool_state`/`tool_blob`），以 `(session_id, seq)` 单调递增保证消息有序、以 `(message_id, ordinal)` 保证部件有序；Pi 的 JSONL v3 则在每条 entry 上引入 `id / parentId` 形成无损树形结构，并把仅持久化不入上下文的 `custom` 与进入上下文的 `custom_message` 严格分离。
- **本内核设计**：统一采纳 `Session → Message → Part` 三层结构，并在 `Message` 上保留可选的 `parent_id` 以无缝兼容分支与分叉（详见 [10 检查点与分叉](./10-checkpoints-undo-and-branching.md)）。

### 2.2 工具状态机扩展与 Intent-Before-Action（写前意图持久化）
- **事实校准**：OpenCode v2 当前源码的 `ToolState` 为四态：`streaming → running → completed | error`（`running.data` 用于保存持久句柄以便重启续等）。
- **为什么本内核扩为六态**：通用生产内核必须同时覆盖**人工审批暂停**与**崩溃后结果不确定**两种关键场景，否则弱模型或业务层容易把挂起审批误标为 `error`，或在恢复时静默重跑副作用工具。因此本规格定义：
  `streaming → awaiting_approval → running → completed | error | unknown_outcome`（其中 `awaiting_approval` 仅在需审批时经过，不需审批可从 `streaming` 在写前落盘后直接进入 `running`）。
- **一线工程依据**：
  - OpenCode v2（`step.ts`）在 fork 本地工具执行之前，必须先 `await publisher.publish(tool-call)` 完成持久化；启动运行前通过写前认领（write-ahead claim）将 `time_suspended` 与 `Execution.Started` 放在同一事务中提交。
  - `muratcankoylan/Agent-Skills-for-Context-Engineering` 的 `runtime-continuity` 强调：调用外部操作前必须持久化意图；部分成功的批次逐项核对，仅恢复剩余项；结果未知时，**仅当目标方幂等保证同时覆盖同一请求、同一账号、最晚到达的重试及其下游影响时**，才允许重试；补偿操作必须单独授权。
  - Anthropic 的 Claude Managed Agents 实践也指出：应把模型 Harness、执行沙箱与会话事件日志解耦，使任何一层可独立故障与替换。

### 2.3 只追加事件日志（Append-Only Event Log）与投影分离
- **朴素方案如何失败**：直接 `UPDATE messages SET content = ...` 原地改写，既丢失状态跃迁顺序，又在压缩或回退后毁掉取证日志。
- **一线工程依据**：Codex 采用 JSONL rollout（只追加）+ SQLite 双轨存储，并把 SQLite 拆成 6+ 个独立迁移器且刻意设置 `ignore_missing: true`，允许旧版本二进制打开新版本已迁移的数据库而不锁死客户端；Pi 使用 `context_edit` 只追加地替换或隐藏上下文内容，绝不删除历史 entry；X 平台一线共识（Lance Martin 等）强调“原始会话事件日志永不因压缩而删除”。
- **权衡取舍**：只追加日志写入放大略高于原地更新，但通过 **100ms 流式 Delta 合并落盘** + **物化投影表（`session_message` / `session_part`）** + **冷归档分片**，即可兼顾审计无损与查询性能。

### 2.4 存储选型与租约/并发控制
- **选型原则**：不绑定特定云厂商或 DB 产品，通过 `StorageAdapter` 抽象屏蔽 SQLite、Postgres 与 JSONL。
- **单会话串行与租约栅栏**：OpenClaw 实践与本内核不变量都要求同一 `session_id` 串行执行。在多实例部署中，仅靠进程内内存锁无法防止重平衡/GC 停顿造成的双写脑裂。吸收 `hosted-agents` 经验：进程持有的租约（lease）必须在每次权威写入时携带单调递增的 `fencing_token`（或 `lease_epoch`），存储层原子校验不匹配即拒绝写入。

---

## 3. 最优实现方案

### 3.1 作用域隔离与核心实体（对齐 `../assets/session-message-part.schema.json`）

```ts
// 所有存储读写都必须显式携带 TenantScope，禁止使用全局隐式单例
export interface TenantScope {
  tenant_id: string;        // 必填；单租户可固定为 "default"
  user_id: string;          // 必填；用户/主体稳定 ID（严禁靠名称相似度判断归属）
  workspace_id: string;     // 必填；项目/工作区隔离键
}

export interface TokenUsage {
  input: number;
  output: number;
  reasoning: number;        // 推理/思考 token（不可漏记）
  cache_read: number;
  cache_write: number;
}

export interface SessionRecord {
  id: string;               // 单调可排序 ID，如 "ses_<uuidv7/ulid>"
  scope: TenantScope;
  parent_session_id?: string | null;   // 子 Agent 归属
  fork_from?: { session_id: string; boundary_seq: number } | null;
  agent_id: string;
  model: { provider_id: string; model_id: string; variant?: string };
  status: "idle" | "running" | "paused_for_approval" | "completed" | "failed" | "interrupted";
  // 写前认领与分布式租约栅栏（防多进程脑裂 & 标识崩溃遗留）
  active_claim?: {
    owner_id: string;
    fencing_token: number;  // 每次获取认领单调递增
    claimed_at: number;     // epoch ms
    lease_expires_at: number;
    run_id: string;
  } | null;
  doorbell: boolean;        // 持久布尔门铃：合并并发唤醒信号（借鉴 OpenCode SessionDoorbell）
  last_seq: number;         // 当前已提交的最大消息 seq
  last_event_seq: number;   // 当前已提交的最大事件 event_seq
  taint_flags: Array<"read_private" | "saw_untrusted">;
  usage_totals: TokenUsage & { cost_usd: number };
  created_at: number;
  updated_at: number;
}

export type MessageRole = "user" | "assistant" | "system" | "synthetic" | "compaction" | "idle"; // system 仅用于末尾追加 <system-reminder> 或工具差分

export interface SessionMessage {
  id: string;               // "msg_<uuidv7/ulid>"
  session_id: string;
  scope: TenantScope;
  seq: number;              // (session_id, seq) 唯一且严格递增
  parent_id?: string | null;// 启用树形分支时必填（借鉴 Pi JSONL v3）
  role: MessageRole;
  parts: MessagePart[];
  // 仅当 role == "assistant"
  finish_reason?: "stop" | "tool_calls" | "length" | "content_filter" | "error" | "aborted" | "unknown";
  usage?: TokenUsage;
  // 仅当 role == "compaction"
  compaction_meta?: {
    covered_through_seq: number;   // 摘要覆盖到的最后一条消息 seq（水位线）
    strategy: "llm_summary" | "deterministic_basic";
    artifact_refs: string[];
  };
  display_only?: boolean;   // 仅 UI 展示、不发给 LLM（借鉴 Cline / Pi custom）
  error?: KernelError;
  created_at: number;
  first_token_at?: number;
  completed_at?: number;
}

export type MessagePart = TextPart | ReasoningPart | ToolPart | ArtifactRefPart | ToolDeltaPart;

export interface TextPart {
  type: "text";
  ordinal: number;
  text: string;
  native?: Record<string, unknown>; // 厂商私有元数据仅透传，内核不解析
}

export interface ReasoningPart {
  type: "reasoning";
  ordinal: number;
  text: string;
  signature?: string;       // 思考块回传签名；网关拒空签名时由适配层处理
  native?: Record<string, unknown>;
  completed_at?: number;
}

export interface ArtifactRefPart {
  type: "artifact_ref";
  ordinal: number;
  artifact_id: string;
  uri: string;              // 可重新读取的引用路径/URI
  mime_type: string;
  byte_length: number;
  line_count?: number;
  preview: string;          // 截断预览（含边界提示）
}

export interface ToolDeltaPart {
  type: "tool_delta";       // 动态工具增删差分（保 KV-Cache）
  ordinal: number;
  added: Array<{ name: string; schema_hash: string; definition_ref: string }>;
  removed: string[];
}

export interface ToolPart {
  type: "tool";
  ordinal: number;
  call_id: string;          // (session_id, call_id) 唯一
  name: string;
  idempotency_key: string;  // 稳定哈希：hash(session_id, call_id, canonical_args)
  side_effect_level: "read" | "write" | "external" | "destructive";
  provider_executed?: boolean; // 托管工具由远端 Provider 直接执行
  state: ToolState;
  created_at: number;
  ran_at?: number;
  completed_at?: number;
}

export type ToolState =
  | { status: "streaming"; raw_input: string }
  | { status: "awaiting_approval"; input: Record<string, unknown>; approval_id: string; reason: string; policy_version: string }
  | { status: "running"; input: Record<string, unknown>; intent_event_seq: number; metadata?: Record<string, unknown>; durable_handle?: unknown }
  | { status: "completed"; input: Record<string, unknown>; content: string; artifact_ref?: string; metadata?: Record<string, unknown> }
  | { status: "error"; input: Record<string, unknown>; error: KernelError; content?: string; metadata?: Record<string, unknown> }
  | { status: "unknown_outcome"; input: Record<string, unknown>; intent_event_seq: number; reason: "process_crash" | "transport_lost" | "timeout_uncertain"; reconciliation_hint: string };

export interface KernelError {
  code: string;             // 例如 "unknown_tool" | "invalid_args" | "permission_denied" | "timeout" | "length_truncated" | "aborted"
  message: string;
  retryable: boolean;
  input_excerpt?: string;   // 最多 2048 字符，供模型修正 malformed JSON
}
```

### 3.2 `ToolPart` 精确状态转换机

```mermaid
stateDiagram-v2
    [*] --> streaming: tool_input_start / tool_call_delta
    streaming --> error: invalid_json / length_truncated / aborted
    streaming --> awaiting_approval: intent_persisted + guard==ask_user
    streaming --> running: intent_persisted + guard==allow
    awaiting_approval --> running: approval_granted (verify snapshot & policy_ver)
    awaiting_approval --> error: approval_denied / expired / user_cancel
    running --> completed: execution_ok (result persisted)
    running --> error: deterministic_failure / permission_error / user_cancel
    running --> unknown_outcome: crash_recovery / transport_lost (side_effect!=read)
    unknown_outcome --> completed: external_reconcile_confirmed_done
    unknown_outcome --> error: external_reconcile_confirmed_not_done
```

**强不变量检查（违反即抛 `StateInvariantError` 并拒绝落盘）**：
1. 任何进入 `running` 的转移，**必须**已在同一或前置事务中写入 `tool.intent_recorded` 事件（`intent_event_seq` 非空），绝不允许先调用外部工具再写日志。
2. 同一 `call_id` 收到重复的 `tool_call`（已在 `running`/`completed`/`error`/`unknown_outcome`）必须拒绝再次执行（防双执行）；流式阶段未收到 delta 前重复收到 `tool_input_start` 且 `name` 相同则幂等忽略，`name` 变化直接报错。
3. 流式阶段 `tool_input_delta` 先在内存拼接，按 **100ms 间隔批量刷盘**；遇到新块 `start`、审批暂停、`tool_call` 闭合或 `finish` 事件前，必须先同步 `flush_pending_deltas()`，防止块顺序颠倒。
4. `completed` 或 `error` 为终态（`unknown_outcome` 仅允许通过**显式对账**转为终态）。迟到的 `error` 在 `completed` 后静默忽略；迟到的 `completed` 在 `error` 后仅记录审计事件 `tool.late_receipt`，绝不复活已取消目标（吸收 `mid-run-steering`）。
5. 同一条 `assistant` 消息含多个 `ToolPart` 且其中一个命中 `awaiting_approval` 时，不得丢弃其余兄弟 `ToolPart`：其余兄弟保持 `streaming` 已闭合状态或登记为挂起待执行队列，待审批结算后补齐全部 `call_id` 的结果，严格维护 `tool_call/tool_result` 配对。

### 3.3 只追加事件日志契约（对齐 `../assets/event-log.schema.json`）

```ts
export interface EventEnvelope<TPayload = Record<string, unknown>> {
  event_id: string; event_seq: number; session_id: string; run_id: string;
  scope: TenantScope; type: EventType;
  fencing_token: number;    // 写入时由 StorageAdapter 校验等于当前 active_claim.fencing_token
  schema_version: 1; timestamp: number; causation_id?: string;
  payload: TPayload;
}

export type EventType =
  | "session.created" | "session.claimed" | "session.released"
  | "input.accepted" | "input.steered" | "input.queued"
  | "model.request_started" | "model.stream_chunk" | "model.completed" | "model.failed"
  | "tool.input_started" | "tool.intent_recorded" | "tool.approval_requested"
  | "tool.approval_resolved" | "tool.started" | "tool.progress"
  | "tool.completed" | "tool.failed" | "tool.unknown_outcome" | "tool.late_receipt"
  | "compaction.started" | "compaction.completed" | "compaction.failed"
  | "run.completed" | "run.paused" | "run.failed" | "run.cancelled"
  | "artifact.stored" | "memory.write_attempted";
```

### 3.4 Intent-Before-Action 与崩溃恢复伪代码

```text
// === 1. 工具执行前的写前持久化（原子事务） ===
function begin_tool_execution(ctx, tool_part, validated_input):
  assert ctx.claim.fencing_token valid
  intent_event = EventEnvelope(
    type = "tool.intent_recorded",
    session_id = ctx.session_id,
    scope = ctx.scope,
    fencing_token = ctx.claim.fencing_token,
    causation_id = tool_part.call_id,
    payload = {
      call_id: tool_part.call_id,
      name: tool_part.name,
      idempotency_key: tool_part.idempotency_key,
      side_effect_level: tool_part.side_effect_level,
      canonical_args_hash: sha256(canonical_json(validated_input)),
      input_snapshot: redact_secrets(validated_input)
    }
  )
  // 关键：event_log 与 part 投影必须在同一事务提交！
  tx = storage.begin_transaction(ctx.scope)
  saved = tx.append_event_fenced(intent_event)
  tx.upsert_tool_part(ctx.session_id, tool_part.call_id, { status: "running", input: validated_input, intent_event_seq: saved.event_seq })
  tx.commit()   // commit 成功后，外部副作用才被允许触发！
  return saved.event_seq

// === 2. 进程重启/崩溃恢复扫描 ===
function recover_session(scope, session_id, new_owner_id):
  claim = storage.acquire_claim_with_fencing(scope, session_id, new_owner_id, ttl_ms=60_000)
  // 1) 从上次确认的投影 + 尾部事件重放，重建最新状态
  session = storage.load_session(scope, session_id)
  unresolved = storage.find_unresolved_tool_parts(scope, session_id)

  for part in unresolved:
    if part.state.status == "awaiting_approval":
      // 审批绝不因重启自动放行，保持挂起等待用户决策
      continue
    if part.state.status == "streaming":
      // 尚未落盘 intent，外部工具绝未启动；安全标记为可重发错误
      storage.transition_tool_part(scope, session_id, part.call_id, { status: "error", error: { code: "interrupted_before_start", message: "Interrupted before execution; safe to retry.", retryable: true } }, claim.fencing_token)
    if part.state.status == "running":
      if part.side_effect_level == "read" and has_no_external_mutation(part):
        storage.transition_tool_part(scope, session_id, part.call_id, { status: "error", error: { code: "interrupted_readonly", message: "Read-only tool interrupted; safe to retry.", retryable: true } }, claim.fencing_token)
      else:
        // 有副作用且无结果：严禁静默重跑！标记 unknown_outcome 并写事件
        storage.transition_tool_part(scope, session_id, part.call_id, { status: "unknown_outcome", intent_event_seq: part.state.intent_event_seq, reason: "process_crash", reconciliation_hint: "Verify external state using idempotency_key=" + part.idempotency_key + " before retrying." }, claim.fencing_token)
        storage.append_event_fenced(EventEnvelope(type="tool.unknown_outcome", payload={ call_id: part.call_id }))

  // 若存在 unknown_outcome，暂停自动续跑并向模型/用户显式报告，等待对账或人工确认
  if any(p.state.status == "unknown_outcome" for p in storage.find_unresolved_tool_parts(scope, session_id)):
    return RecoveryOutcome(action="pause_for_reconciliation")
  if any(p.state.status == "awaiting_approval" for p in storage.find_unresolved_tool_parts(scope, session_id)):
    return RecoveryOutcome(action="stay_paused_for_approval")
  return RecoveryOutcome(action="ready_to_resume", claim=claim)
```

### 3.5 `StorageAdapter` 抽象契约与后端选型

```ts
export interface StorageAdapter {
  // 租约与串行认领（返回单调递增 fencing_token）
  acquire_claim(scope: TenantScope, session_id: string, owner_id: string, ttl_ms: number): Promise<Claim>;
  renew_claim(scope: TenantScope, session_id: string, claim: Claim, ttl_ms: number): Promise<boolean>;
  release_claim(scope: TenantScope, session_id: string, claim: Claim, next_status: SessionRecord["status"]): Promise<void>;

  // 持久门铃 & 收件箱（原子合并唤醒 + 轮内 steer / 轮后 input 分离）
  enqueue_inbox(scope: TenantScope, session_id: string, item: InboxItem): Promise<void>;
  take_inbox(scope: TenantScope, session_id: string, kinds: Array<"steer" | "control" | "input">, limit: number): Promise<InboxItem[]>;

  // 原子事务：同时追加事件日志与更新消息/部件投影
  with_transaction<T>(scope: TenantScope, fn: (tx: StorageTx) => Promise<T>): Promise<T>;

  // 查询（全部强制携带 TenantScope，内部 SQL/路径必须拼入租户过滤条件）
  get_session(scope: TenantScope, session_id: string): Promise<SessionRecord | null>;
  list_messages(scope: TenantScope, session_id: string, opts?: { after_seq?: number; through_seq?: number; limit?: number }): Promise<SessionMessage[]>;
  list_events(scope: TenantScope, session_id: string, opts: { after_event_seq: number; limit: number }): Promise<EventEnvelope[]>;
  list_unresolved_tools(scope: TenantScope, session_id: string): Promise<ToolPart[]>;

  // 大对象产物（与会话记录生命周期解耦）
  put_artifact(scope: TenantScope, content: Uint8Array, meta: ArtifactMeta): Promise<ArtifactRef>;
  get_artifact(scope: TenantScope, artifact_id: string): Promise<{ bytes: Uint8Array; meta: ArtifactMeta } | null>;
}
```

| 后端选型 | 适用场景 | 必须实现的关键机制 | 常见坑与规避 |
| --- | --- | --- | --- |
| **SQLite**（WAL 模式） | 本地 CLI、桌面端、单机嵌入式服务 | `PRAGMA journal_mode=WAL; busy_timeout=5000;`；`(session_id, seq)` 与 `(session_id, event_seq)` 唯一索引；参考 Codex 分域迁移器 + `ignore_missing: true` | 忘记开启 `foreign_keys` 或跨网络文件系统放 SQLite；高频 token 逐字写入触发锁竞争（靠 100ms 批量 flush 解决） |
| **PostgreSQL** | 生产多租户 SaaS、多副本无状态 API | 行级安全（RLS）或强制 `WHERE tenant_id=$1 AND user_id=$2 AND workspace_id=$3`；`fencing_token` 条件 `UPDATE`；事件表按时间/租户分区 | `SELECT ... FOR UPDATE` 持有事务跨 LLM 网络请求（**严禁**！用 `active_claim` 租约代替长事务） |
| **JSONL**（单文件/目录） | 极简脚本、离线回放、Git 友好本地日志 | 每行一条 JSON + 末尾换行；`fsync` 后返回；独立锁文件（参考 Codex `writer_lock.rs`）；可选 `id/parentId` 树（参考 Pi v3） | 半行写入损坏（恢复时从尾扫描校验 JSON 完整性并保留坏行到 `.corrupt`）；多进程并发追加交错 |

**启动顺序不变量**（吸收 `keli-wen` 与 Codex）：CLI、服务端与 SDK 必须共用同一套按依赖排序的启动流程：加载配置 → 校验存储 schema 版本（兼容旧二进制只读/忽略缺失迁移）→ 初始化 `StorageAdapter` → 扫描本节点认领的遗留会话 → 仅在工作区被信任后才挂载扩展/Hooks。

---

## 4. 正反例对比

### 反例（Bad）：扁平消息 + 事后落盘 + 无作用域过滤

```ts
// ❌ 1. 无 tenant_id/user_id 隔离，任意 session_id 可越权读取
// ❌ 2. 工具执行完才写日志，进程崩溃后无法区分"未执行"还是"已扣款未回写"
// ❌ 3. 直接覆盖 messages 数组，压缩后原始轨迹永久丢失
async function handleTool(sessionId: string, call: ToolCall) {
  const session = await db.query("SELECT * FROM sessions WHERE id = ?", [sessionId]);
  const output = await runExternalPaymentAPI(call.arguments); // 崩溃窗口在这里！
  session.messages.push({ role: "tool", content: JSON.stringify(output) });
  await db.query("UPDATE sessions SET messages = ? WHERE id = ?", [JSON.stringify(session.messages), sessionId]);
}
```

### 正例（Good）：作用域强制 + 写前意图 + 只追加日志 + 栅栏校验

```ts
// ✅ 1. 所有查询强制携带 TenantScope
// ✅ 2. 外部副作用前先在事务内落盘 tool.intent_recorded 与 status="running"
// ✅ 3. fencing_token 防止旧进程/GC 停顿实例覆盖新拥有者状态
async function handleTool(scope: TenantScope, claim: Claim, sessionId: string, part: ToolPart) {
  const intentSeq = await storage.with_transaction(scope, async (tx) => {
    const seq = await tx.append_event_fenced(claim.fencing_token, {
      type: "tool.intent_recorded",
      session_id: sessionId,
      scope,
      payload: { call_id: part.call_id, name: part.name, idempotency_key: part.idempotency_key, side_effect_level: part.side_effect_level }
    });
    await tx.upsert_tool_part(sessionId, part.call_id, { status: "running", input: part.state.input, intent_event_seq: seq });
    return seq;
  });

  try {
    const res = await executor.run_with_idempotency(part, part.idempotency_key);
    await storage.with_transaction(scope, async (tx) => {
      await tx.append_event_fenced(claim.fencing_token, { type: "tool.completed", session_id: sessionId, scope, payload: { call_id: part.call_id, intent_event_seq: intentSeq, artifact_ref: res.artifact_ref } });
      await tx.upsert_tool_part(sessionId, part.call_id, { status: "completed", input: part.state.input, content: res.content, artifact_ref: res.artifact_ref });
    });
  } catch (err) {
    const terminal = is_outcome_uncertain(err) && part.side_effect_level !== "read"
      ? { status: "unknown_outcome" as const, intent_event_seq: intentSeq, reason: "transport_lost" as const, reconciliation_hint: `Check ${part.idempotency_key}` }
      : { status: "error" as const, error: classify_tool_error(err) };
    await storage.commit_tool_terminal(scope, claim.fencing_token, sessionId, part.call_id, terminal);
  }
}
```

---

## 5. 分步施工指南

1. **定义核心 Schema 与校验器**：按第 3.1 节实现 `TenantScope`、`SessionRecord`、`SessionMessage`、`MessagePart`、`ToolState`、`EventEnvelope`，并直接复用/校验 [`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json) 与 [`../assets/event-log.schema.json`](../assets/event-log.schema.json)。
2. **实现 `ToolState` 转移函数**：编写纯函数 `transition_tool_state(current, event)`，把第 3.2 节的合法转移矩阵与 `intent_event_seq` 必填校验写成显式断言，非法转移直接抛 `StateInvariantError`。
3. **实现 `StorageAdapter` 接口与内存参考实现**：先实现 `InMemoryStorageAdapter`（支持事务回滚、租约过期、`fencing_token` 校验、`TenantScope` 过滤、故障注入钩子）用于单元测试。
4. **实现 100ms 流式 Delta 缓冲器**：实现 `flush_pending_deltas()`，保证首包直发、后续按 100ms 合并刷盘，并在新块 `start` / `tool_call` / `finish` 前强制 flush。
5. **实现 `begin_tool_execution` 与 `recover_session`**：按第 3.4 节完成写前意图落盘与启动崩溃扫描，确保 `unknown_outcome` 绝不触发静默重跑。
6. **实现首个持久化后端**：本地项目优先 SQLite WAL（参考 Codex 分域迁移 + `ignore_missing: true`）或 JSONL；多租户服务端优先 Postgres。确保同一套 `StorageAdapter` 契约测试在内存后端与真实后端上全部通过。

---

## 6. 硬性验收门禁

全部通过方可进入 [02 主循环](./02-agent-loop-and-control-flow.md)：

- [ ] **Schema 对齐断言**：构造含全部 `Part` 类型与全部 6 种 `ToolState` 的样本，通过 `../assets/session-message-part.schema.json` 与 `../assets/event-log.schema.json` 校验，退出码为 0。
- [ ] **Intent-Before-Action 断言**：在工具执行函数内断言存储中已存在对应 `call_id` 的 `tool.intent_recorded` 事件且 `state.status == "running"`；否则测试失败。
- [ ] **崩溃恢复与防重放断言**：在模拟的“已落盘 `intent`、尚未写入结果”处强杀/抛异常，执行 `recover_session`：
  - `side_effect_level != "read"` → 状态精确变为 `unknown_outcome`，工具函数总调用次数仍为 **1**（绝不自动重跑）。
  - `side_effect_level == "read"` → 安全转为 `error(interrupted_readonly)`。
  - `state == "awaiting_approval"` → 保持挂起，绝不自动放行。
  - `state == "streaming"`（未写 intent）→ 安全转为 `error(interrupted_before_start)`。
- [ ] **栅栏 Token 脑裂断言**：拥有者 A 持 `fencing_token=1`，租约过期后拥有者 B 获得 `fencing_token=2`；A 再尝试提交任何事件或状态更新 → **必须被拒绝**，且不修改数据库。
- [ ] **多租户隔离断言**：租户 A 与租户 B 即使使用相同的 `session_id` 或枚举读取，均互不可见；缺失 `TenantScope` 的调用在编译期或运行期直接报错。
- [ ] **只追加日志完整性断言**：执行写入、报错、模拟压缩标记与取消后，事件表总行数严格单调不减，`(session_id, event_seq)` 连续无跳号、无重复。
- [ ] **迟到回执不复活断言**：工具已处于 `error(user_cancel)` 后投递迟到 `completed` → 工具最终状态保持 `error`，仅追加一条 `tool.late_receipt` 审计事件。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制要求 |
| --- | --- |
| “MVP 先只存扁平 `messages[]` JSON，以后需要再拆 `Part`。” | 扁平结构无法表达写前意图、审批挂起与流式签名，后续迁移等于重写主循环和恢复逻辑。现在就按 `Session → Message → Part` 实现。 |
| “先调工具，成功了再把 `tool_result` 写进数据库，少一次 IO。” | 这会制造无法修复的崩溃窗口，导致外部副作用重复执行或丢失。必须先在同一事务落盘 `tool.intent_recorded` 和 `running` 状态。 |
| “崩溃恢复时把卡在 `running` 的工具自动重跑一遍就好了。” | **严禁**对有副作用且无幂等保证证明的工具静默重跑。必须标记为 `unknown_outcome` 并停止自动重放，等待对账或人工确认。 |
| “我们现在是单机部署，不用做 `TenantScope` 和 `fencing_token`。” | 热重启、进程双开或单机多用户都会撞上越界与脑裂。`TenantScope` 只是三个字段，条件更新只是 `WHERE fencing_token = ?`，零成本防大事故。 |
| “压缩时顺便 `DELETE` 掉旧事件和旧消息，省磁盘空间。” | 事件日志是审计、调试、评测回放和分支恢复的根基。压缩只能追加 `compaction` 消息，严禁删除原始事件日志。 |
| “内存里已经有一把 `mutex` 锁，不需要数据库的 `active_claim`。” | 内存锁在跨进程重启、滚动发布或多实例扩缩容时完全失效。单会话串行必须依赖存储层认领 + 栅栏校验。 |

---

## 8. 上层扩展接口

本模块稳定后，后续模块与上层业务只需通过以下只读/注册接口接入，**不得直接绕过 `StorageAdapter` 操作底层表或文件**：

1. **事件订阅与断线续传**（供 [13 多渠道与 UX](./13-channels-hitl-and-ux-streaming.md)、[14 评测与运维](./14-evals-observability-and-production-ops.md)）：调用 `list_events(scope, session_id, { after_event_seq })` 实现客户端断线后从最后一个连续确认的序号无缝续传。
2. **分支与两阶段回退**（供 [10 检查点与分叉](./10-checkpoints-undo-and-branching.md)）：基于 `Message.parent_id`、`SessionRecord.fork_from` 与只追加事件实现零破坏分支；文件快照与事务回退（独立 Git 仓或私有 ref 事务）挂在 `SnapshotStore` 扩展接口，不污染会话表。
3. **跨会话长期记忆分离**（供 [06 记忆与 Skills](./06-memory-skills-and-knowledge.md)）：长期记忆必须使用独立 `MemoryStore`（按 `(tenant_id, user_id, scope)` 隔离），严禁把会话事件日志直接当作长期记忆灌给模型。
4. **后台任务句柄挂载**（供 [12 后台任务](./12-background-tasks-routines-and-triggers.md)）：异步命令或子 Agent 启动后，将其持久句柄写入 `ToolState.running.durable_handle`，并借用 `enqueue_inbox` + `doorbell` 原子投递完成通知。
5. **脱敏导出与回放**（供 [07 验收测试套件](./07-acceptance-test-suite.md)）：提供 `export_trace(scope, session_id, redactor)` 导出脱敏 JSONL 轨迹，直接喂给 Mock 回放测试与离线评测流水线。
