# 01. 数据模型与持久化存储（Data Model & Storage）

> **模块定位**：通用 Agent 内核的单一事实来源（Single Source of Truth，即所有状态最终都以这里为准，其他地方只是它的副本或缓存）。
> **前置依赖**：无（第 1 个实现模块）。
> **对齐契约**：[`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)。
> **关联模块**：[02 主循环](./02-agent-loop-and-control-flow.md)、[03 上下文与压缩](./03-context-and-compaction.md)、[04 工具与权限](./04-tools-permissions-and-security.md)、[10 检查点与分叉](./10-checkpoints-undo-and-branching.md)、[12 后台任务](./12-background-tasks-routines-and-triggers.md)。
>
> **术语速记**：**幂等键（Idempotency Key）**（每次业务操作分配的唯一防重编号，哪怕请求重复发送，对方凭它也只办理一次）；**脑裂（Split-Brain）**（两个进程都以为自己拿着控制权，同时改写同一份数据导致内容互相覆盖）；**租约栅栏令牌（Fencing Token）**（每次进程抢锁分配一个递增编号，旧进程复活后编号过期就会被拒绝写入）；**致命三要素**（同一上下文同时出现“私有敏感数据 + 不可信外部内容 + 对外发送能力”）。

---

## 1. 解决的核心问题

只要 Agent 需要多轮对话、调用工具或长时间运行，就必须把“会话状态、工具意图、执行结果与运行时事件”存进可恢复的数据结构里。如果不这样做，生产环境迟早会撞上以下四类灾难：

1. **流式并发撕裂**：模型一边分段吐出文字和思考过程（流式输出），一边并行发起多个工具调用，各路数据会同时改写同一条消息。如果缺少部件级编号与顺序控制，用户点取消、系统重试或进程崩溃时，就会出现半截 JSON 和结果张冠李戴。
2. **副作用盲目重跑**：进程刚调用完支付或发邮件接口（这类会真实改变外部世界的操作称为“副作用”），还没来得及把结果写回数据库，就因为内存耗尽（OOM，Out of Memory）被强杀重启。如果日志只记了“完成的结果”，没记“动手前的意图”，重启后系统根本分不清刚才到底是“没发出去”还是“发出去了但没记下来”，一重放就会重复扣款、重复退款或重复发信。
3. **上下文与日志耦合**：如果为了省空间，在上下文压缩（Compaction，即对话太长时把旧内容浓缩成摘要）时直接删改原始消息表，就会永久丢失审计轨迹、排障证据，以及撤销回退/分叉的能力。
4. **租户与并发越界**：不同公司或用户（租户）共用一套存储时，如果不强制带上隔离作用域，也不做写前认领（Write-Ahead Claim，干活前先上锁占位）和租约栅栏令牌（Fencing Token），就会发生跨租户串号，以及两个进程同时改写同一会话的脑裂写入（Split-Brain）。

举个例子：你做了一个帮客户处理订单退款的客服 Agent。某天服务器在调用支付接口发出退款请求 0.5 秒后突然重启，但数据库里只记了“用户申请退款”，没有任何“我正准备调退款接口”和对应请求编号的记录。重启后的程序以为这笔退款还没发起，又调用了一次退款接口——结果客户收到双倍退款，而且你翻遍数据库也查不出第一笔退款是什么时候发出去的。

**何时必须读本模块**：构建任意持久化 Agent 内核、多轮工具调用、人工审批暂停与恢复、断点续跑、多租户 SaaS（软件即服务），或需要可审计轨迹的系统。

**不适用场景**：无工具、无状态、单次 `请求 -> 回答` 的一次性 API 调用。

---

## 2. 为什么这么设计

接着上面那个退款客服的例子，看看稳妥的做法应该怎么存数据：它不会等钱退出去才记账，而是**先记下“准备给订单 123 退款”的意图 → 附上唯一防重编号（幂等键）发给支付接口 → 每一步都往不可涂改的流水账本末尾追加（只追加日志）→ 给当前干活的进程发一个递增的占锁编号（租约令牌）**。哪怕进程刚发出请求就崩溃重启，接手的进程只要翻开流水账，就知道这笔退款已经记过意图但结果未知，绝不会盲目再退一次。

### 2.1 三层模型（`Session → Message → Part`）而非扁平 `content: string`

- **朴素方案为什么会失败**：早期做法常把一条消息存成 `{ role, content: string, tool_calls? }`，等一整轮全部跑完才一次性落库。但在流式输出和并行工具调用场景里，模型流通道和工具执行器会同时往同一步骤写数据。扁平字符串既装不下思考块的原生元数据与加密签名（用来证明这段思考过程确实是模型自己之前生成的）、流式还没传完的半截参数（`raw_input`）、执行中的进度（`metadata`），也无法在崩溃后精准定位到**具体哪一个工具调用**还卡在半路。
- **工程依据**：采用 `Session → Message → Part` 三层结构（配套收件箱表与工具状态/大对象表），用 `(session_id, seq)` 严格递增保证消息顺序，用 `(message_id, ordinal)`（`ordinal` 是消息内部部件从 0 开始的顺序号）保证部件顺序。同时在 `Message` 上保留可选的 `parent_id`（指向上一条消息的 ID），就能天然形成无损的树形分支结构；并把“只持久化、不发给模型”的记录与“要进入模型上下文”的记录严格分开。
- **本内核设计**：统一采用 `Session → Message → Part` 三层结构，并在 `Message` 上保留 `parent_id`，无缝支撑后续的撤销与分叉（详见 [10 检查点与分叉](./10-checkpoints-undo-and-branching.md)）。

### 2.2 工具状态机扩展为六态与写前意图持久化（Intent-Before-Action）

- **四态方案的历史局限**：较简洁的实现通常只给工具状态建模四态：`streaming → running → completed | error`（其中 `running` 携带持久句柄，即用来重启后继续查询后台任务状态的编号凭证）。但在真实生产环境里，这样容易出两个问题：把“等待人工审批”误标成报错 `error`，以及崩溃后对“不知道成没成功”的外部操作默默重跑。
- **为什么本内核扩为六态**：在四态基础上显式补充**人工审批挂起**和**结果不确定**两种状态，形成：

```text
streaming ──► awaiting_approval（仅需审批时）──► running ──► completed
    │                                                │
    ├──► error（校验失败 / 截断 / 取消）              ├──► error（确定性失败 / 取消）
    └───────────────────────► running（免审批）       └──► unknown_outcome ──► 对账后转终态
```

- **工程依据**：
  - 在真正启动本地或外部工具之前，必须先把工具调用记录落盘；启动整轮运行时，把“挂起状态更新”和“执行开始记录”放进同一个数据库事务（打包成“要么全成功、要么全撤销”的一次写入）里提交。
  - 执行外部操作前必须先持久化意图（Intent-Before-Action）。如果一个批次只成功了一部分，要逐项核对，只补做剩余项。当结果未知时，**只有当目标系统的幂等保证同时覆盖“同一请求、同一账号、最晚到达的重试及其下游影响”时**，才允许重试；任何补偿/冲正（反向撤销已入账操作）操作必须单独授权。
  - 应把模型驱动循环（Harness）、执行沙箱（隔离运行命令或代码的受限环境）和会话事件日志三层解耦，让每一层都能独立替换、独立容错，而不是绑死在一起。

### 2.3 只追加事件日志（Append-Only Event Log）与投影分离

- **朴素方案为什么会失败**：直接执行 `UPDATE messages SET content = ...` 原地改写，会弄丢状态变化的先后顺序；压缩时如果再顺手删掉旧消息，取证日志就彻底没了。
- **工程依据**：采用只追加事件日志（Append-Only，只往末尾加记录、绝不原地修改或删除）与查询视图分离的做法。数据库迁移也建议拆成 6 个以上按领域划分的独立迁移器（升级表结构的脚本），并允许忽略缺失迁移（`ignore_missing: true`），这样旧版本程序偶尔打开新版本数据库时不会直接锁死。上下文编辑或隐藏只追加标记记录，绝不物理删除原始历史。
- **权衡取舍**：只追加日志的写入量会比原地覆盖略高，但只要配合三招就能兼顾无损审计与查询速度：
  - **100ms 流式增量合并刷盘**（减少数据库反复写入的开销）
  - **物化投影表（Projection）**（单独维护一份“当前最新状态快照表”，供日常快速查询）
  - **冷归档分片**（很久以前的日志定期归档，不影响热数据性能）

### 2.4 存储选型与租约/并发控制

- **选型原则**：不绑定特定云服务商或数据库产品，统一通过 `StorageAdapter`（统一存储适配层）屏蔽轻量单机数据库 SQLite、服务端数据库 PostgreSQL 和纯文本日志 JSONL（每行一条独立 JSON）。
- **单会话串行与租约栅栏**：同一 `session_id` 同一时刻只允许一个执行者推进。在多实例部署时，单靠进程内存里的锁（`mutex`）挡不住垃圾回收（GC，程序暂停清理内存）卡顿或节点重平衡造成的双写脑裂。因此，进程拿到的租约（lease）必须在每次权威写入时带上单调递增的 `fencing_token`（租约栅栏令牌），存储层做原子校验（校验与写入捆绑成不可分割的一步），一旦编号对不上就立即拒绝写入。

---

## 3. 最优实现方案

### 3.1 作用域隔离与核心实体

> **唯一真相来源与契约对齐说明**：[`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json) 与 [`../assets/event-log.schema.json`](../assets/event-log.schema.json) 是本模块所有持久化与序列化数据结构的唯一真相来源（`additionalProperties: false`）。
> - `ToolPart.side_effect_level` 严格使用 Schema 枚举值 **`read_only` / `mutating` / `external` / `destructive`**。
> - `EventEnvelope` 的事件序号字段严格使用 Schema 中的 **`seq`**（从 1 开始严格递增），并包含必填字段 `turn_id`；`SessionRecord.last_event_seq` 记录当前已提交的最大事件 `seq`。
> - `MessagePart` 联合类型包含 `SystemReminderPart`（`system_reminder`），用于向末尾追加系统提醒而不破坏前缀缓存（KV-Cache）。

```ts
// 所有存储读写都必须显式携带 TenantScope，禁止使用全局隐式单例
export interface TenantScope {
  tenant_id: string;        // 必填；单租户可固定为 "default"
  user_id: string;          // 必填；用户/主体稳定 ID（严禁靠名字相似度判断归属）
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
  id: string;               // 按时间有序生成的唯一 ID，如 "ses_<uuidv7/ulid>"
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
    claimed_at: number;     // epoch ms（Unix 毫秒时间戳）
    lease_expires_at: number;
    run_id: string;
  } | null;
  doorbell: boolean;        // 持久布尔门铃：把短时间内的多次唤醒信号合并成一次
  last_seq: number;         // 当前已提交的最大消息 seq
  last_event_seq: number;   // 当前已提交的最大事件 seq（对应 event-log.schema.json 的 seq）
  taint_flags: Array<"read_private" | "saw_untrusted">; // 污点标记：供安全层判断致命三要素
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
  parent_id?: string | null;// 启用树形分支时必填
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
  display_only?: boolean;   // 仅界面展示、不发给大模型
  error?: KernelError;
  created_at: number;
  first_token_at?: number;
  completed_at?: number;
}

export type MessagePart = TextPart | ReasoningPart | ToolPart | ArtifactRefPart | SystemReminderPart | ToolDeltaPart;

export interface SystemReminderPart {
  type: "system_reminder";
  ordinal: number;
  source:
    | "runtime_clock" | "mode_change" | "file_change" | "verification_feedback"
    | "doom_loop_warning" | "constraints_locked" | "last_step_wrapup" | "background_result";
  text: string;
  metadata?: Record<string, unknown>;
}

export interface TextPart {
  type: "text";
  ordinal: number;
  text: string;
  native?: Record<string, unknown>; // 模型服务私有元数据，内核只透传不解析
}

export interface ReasoningPart {
  type: "reasoning";
  ordinal: number;
  text: string;
  signature?: string;       // 带加密签名的思考块回传字段；网关拒空签名时由适配层处理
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
  type: "tool_delta";       // 动态工具增删记录（不改开头总表，保护 KV-Cache 前缀）
  ordinal: number;
  added: Array<{ name: string; schema_hash: string; definition_ref: string }>;
  removed: string[];
}

export interface ToolPart {
  type: "tool";
  ordinal: number;
  call_id: string;          // (session_id, call_id) 唯一
  name: string;
  idempotency_key: string;  // 幂等键：hash(session_id, call_id, canonical_args 规范化参数)
  side_effect_level: "read_only" | "mutating" | "external" | "destructive";
  provider_executed?: boolean; // 由远端模型服务托管直接执行的工具
  state: ToolState;
  created_at: number;
  ran_at?: number;
  completed_at?: number;
}

export type ToolState =
  | { status: "streaming"; raw_input: string }
  | { status: "awaiting_approval"; input: Record<string, unknown>; approval_id: string; reason: string; policy_version: number | string; payload_hash?: string }
  | { status: "running"; input: Record<string, unknown>; intent_event_seq: number; metadata?: Record<string, unknown>; durable_handle?: unknown }
  | { status: "completed"; input: Record<string, unknown>; content: string; artifact_ref?: string; metadata?: Record<string, unknown> }
  | { status: "error"; input: Record<string, unknown>; error: KernelError; content?: string; metadata?: Record<string, unknown> }
  | { status: "unknown_outcome"; input: Record<string, unknown>; intent_event_seq: number; reason: "process_crash" | "transport_lost" | "timeout_uncertain"; reconciliation_hint: string };

export interface KernelError {
  code: string;             // 如 "unknown_tool" | "invalid_args" | "permission_denied" | "timeout" | "length_truncated" | "aborted"
  message: string;
  retryable: boolean;
  input_excerpt?: string;   // 最多 2048 字符，供模型修正畸形 JSON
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
    running --> unknown_outcome: crash_recovery / transport_lost (side_effect!=read_only)
    unknown_outcome --> completed: external_reconcile_confirmed_done
    unknown_outcome --> error: external_reconcile_confirmed_not_done
```

**强不变量检查（违反即抛 `StateInvariantError` 并拒绝落盘）**：

1. **先记意图再启动**：任何进入 `running` 的状态转换，**必须**已在同一事务或前置事务中写入 `tool.intent_recorded` 事件（`intent_event_seq` 非空），绝不允许先调外部工具再补记日志。
2. **拒绝重复执行**：同一 `call_id` 如果已经在 `running` / `completed` / `error` / `unknown_outcome`，再次收到 `tool_call` 必须拒绝执行（防止双执行）；流式阶段还没收到参数碎片前，若重复收到相同 `name` 的 `tool_input_start` 则幂等忽略，但 `name` 变了就直接报错。
3. **流式 100ms 批量刷盘**：流式接收 `tool_input_delta` 时先在内存里拼接，按 **100ms 间隔批量写入存储**；但只要遇到新块 `start`、审批暂停、`tool_call` 闭合或 `finish` 事件，必须先同步调用 `flush_pending_deltas()`，防止顺序错乱。
4. **终态不可逆、迟到回执不复活**：`completed` 和 `error` 是终态（`unknown_outcome` 只能通过**显式对账**转成终态）。`completed` 之后才到的 `error` 静默忽略；`error` 之后才到的 `completed` 只记一条审计事件 `tool.late_receipt`，绝不能把已取消的目标重新改回成功。
5. **多工具批次不能丢兄弟**：同一条 `assistant` 消息包含多个 `ToolPart`，只要其中一个进入 `awaiting_approval`，其他兄弟 `ToolPart` 不能直接丢弃——应保持已闭合状态或登记进待执行队列，等审批结束后补齐所有 `call_id` 的结果，严格维护 `tool_call/tool_result` 一一配对。

### 3.3 只追加事件日志契约

```ts
export interface EventEnvelope<TPayload = Record<string, unknown>> {
  event_id: string;         // 匹配 ^evt_[A-Za-z0-9_-]+$
  seq: number;              // 同一会话内严格递增的事件序号（>= 1）
  session_id: string;
  turn_id: string;          // 关联 span 与工具调用的轮次 ID（必填）
  run_id?: string;
  scope?: TenantScope;
  timestamp: number;        // epoch ms
  fencing_token: number;    // 写入时由 StorageAdapter 校验等于当前 active_claim.fencing_token
  schema_version?: number;  // 默认 1
  causation_id?: string;    // 因果链 ID：记录由哪次调用或事件触发
  type: EventType;
  payload: TPayload;
}

export type EventType =
  | "session.created" | "session.claimed" | "session.released" | "session.forked" | "session.reverted"
  | "input.accepted" | "input.steered" | "input.queued"
  | "model.request_started" | "model.stream_chunk" | "model.completed" | "model.failed"
  | "tool.input_started" | "tool.intent_recorded" | "tool.approval_requested"
  | "tool.approval_resolved" | "tool.started" | "tool.progress"
  | "tool.completed" | "tool.failed" | "tool.unknown_outcome" | "tool.late_receipt"
  | "compaction.started" | "compaction.completed" | "compaction.failed"
  | "checkpoint.created" | "checkpoint.restored"
  | "job.queued" | "job.started" | "job.completed" | "job.failed" | "job.cancelled" | "job.late_receipt_archived"
  | "schedule.fired" | "schedule.skipped_overlap"
  | "ask_user.requested" | "ask_user.resolved"
  | "secret.requested" | "secret.provided"
  | "memory.write_attempted" | "memory.invalidated"
  | "artifact.stored" | "hook.before_stop" | "eval.trace_recorded"
  | "run.completed" | "run.paused" | "run.failed" | "run.cancelled";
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
      canonical_args_hash: sha256(canonical_json(validated_input)), // 固定键序后算指纹
      input_snapshot: redact_secrets(validated_input)               // 先脱敏再落盘
    }
  )
  // 关键：event_log 与 part 投影必须在同一事务提交！
  tx = storage.begin_transaction(ctx.scope)
  saved = tx.append_event_fenced(intent_event)
  tx.upsert_tool_part(ctx.session_id, tool_part.call_id, { status: "running", input: validated_input, intent_event_seq: saved.seq })
  tx.commit()   // 只有 commit 成功后，才允许真正触发外部副作用！
  return saved.seq

// === 2. 进程重启/崩溃恢复扫描 ===
function recover_session(scope, session_id, new_owner_id):
  claim = storage.acquire_claim_with_fencing(scope, session_id, new_owner_id, ttl_ms=60_000) // 租约有效期 60 秒
  // 1) 从上次确认的投影 + 尾部事件重放，重建最新状态
  session = storage.load_session(scope, session_id)
  unresolved = storage.find_unresolved_tool_parts(scope, session_id)

  for part in unresolved:
    if part.state.status == "awaiting_approval":
      // 审批绝不因重启自动放行，保持挂起等待用户决策
      continue
    if part.state.status == "streaming":
      // 还没落盘 intent，外部工具一定没启动；安全标为可重发错误
      storage.transition_tool_part(scope, session_id, part.call_id, { status: "error", error: { code: "interrupted_before_start", message: "Interrupted before execution; safe to retry.", retryable: true } }, claim.fencing_token)
    if part.state.status == "running":
      if part.side_effect_level == "read_only" and has_no_external_mutation(part):
        storage.transition_tool_part(scope, session_id, part.call_id, { status: "error", input: part.state.input, error: { code: "interrupted_readonly", message: "Read-only tool interrupted; safe to retry.", retryable: true } }, claim.fencing_token)
      else:
        // 有副作用且没有结果：严禁静默重跑！标为 unknown_outcome 并写事件
        storage.transition_tool_part(scope, session_id, part.call_id, { status: "unknown_outcome", input: part.state.input, intent_event_seq: part.state.intent_event_seq, reason: "process_crash", reconciliation_hint: "Verify external state using idempotency_key=" + part.idempotency_key + " before retrying." }, claim.fencing_token)
        storage.append_event_fenced(EventEnvelope(type="tool.unknown_outcome", payload={ call_id: part.call_id }))

  // 若存在 unknown_outcome，暂停自动续跑并明确报告，等待对账或人工确认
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

  // 持久门铃 & 收件箱（原子合并唤醒 + 轮内纠偏 steer / 轮后新消息 input 分离）
  enqueue_inbox(scope: TenantScope, session_id: string, item: InboxItem): Promise<void>;
  take_inbox(scope: TenantScope, session_id: string, kinds: Array<"steer" | "control" | "input">, limit: number): Promise<InboxItem[]>;

  // 原子事务：同时追加事件日志与更新消息/部件投影
  with_transaction<T>(scope: TenantScope, fn: (tx: StorageTx) => Promise<T>): Promise<T>;

  // 查询（全部强制携带 TenantScope，内部 SQL/路径必须拼入租户过滤条件）
  get_session(scope: TenantScope, session_id: string): Promise<SessionRecord | null>;
  list_messages(scope: TenantScope, session_id: string, opts?: { after_seq?: number; through_seq?: number; limit?: number }): Promise<SessionMessage[]>;
  list_events(scope: TenantScope, session_id: string, opts: { after_seq: number; limit: number }): Promise<EventEnvelope[]>;
  list_unresolved_tools(scope: TenantScope, session_id: string): Promise<ToolPart[]>;

  // 大对象产物（与会话记录生命周期解耦）
  put_artifact(scope: TenantScope, content: Uint8Array, meta: ArtifactMeta): Promise<ArtifactRef>;
  get_artifact(scope: TenantScope, artifact_id: string): Promise<{ bytes: Uint8Array; meta: ArtifactMeta } | null>;
}
```

| 后端选型 | 适用场景 | 必须实现的关键机制 | 常见坑与规避 |
| --- | --- | --- | --- |
| **SQLite**（WAL 预写日志模式） | 本地命令行、桌面端、单机嵌入式服务 | `PRAGMA journal_mode=WAL; busy_timeout=5000;`（开预写日志，等锁最多 5 秒）；消息表 `(session_id, seq)` 与事件表 `(session_id, seq)` 唯一索引；分域拆成 6+ 个独立迁移器并开启 `ignore_missing: true` | 忘记开启 `foreign_keys`，或把 SQLite 放到网络文件系统上；高频 token 逐字落盘导致锁竞争（靠 100ms 批量 flush 解决） |
| **PostgreSQL** | 生产多租户 SaaS、多副本无状态 API | 行级安全（RLS，数据库自动附加租户条件）或强制 `WHERE tenant_id=$1 AND user_id=$2 AND workspace_id=$3`；`fencing_token` 条件 `UPDATE`；事件表按时间/租户分区 | **严禁**用 `SELECT ... FOR UPDATE` 跨大模型网络请求持有长事务；应改用 `active_claim` 租约 |
| **JSONL**（单文件/目录） | 极简脚本、离线回放、Git 友好本地日志 | 每行一条 JSON 加末尾换行；调用 `fsync`（强制刷盘）后返回；配套独立写入锁文件；可选 `id/parent_id` 树形引用 | 半行写入损坏（恢复时从尾部扫描校验 JSON，坏行移到 `.corrupt` 保留）；多进程并发追加导致行内容交错 |

**启动顺序不变量**：命令行、服务端和 SDK 必须共用同一套按依赖排序的启动流程：

```text
1. 加载配置
2. 校验存储 Schema 版本（允许旧版本二进制只读 / 忽略缺失迁移）
3. 初始化 StorageAdapter
4. 扫描并恢复本节点认领的遗留会话
5. 仅在工作区通过信任校验后，才挂载扩展与钩子（Hooks，即在特定时机自动触发的扩展脚本）
```

### 3.6 内容来源标注（`ProvenanceMeta`）与可选扩展字段（适用等级：Standard / Production）

当对话越来越长、还要经过压缩或安全审查时，光知道“这段话说了什么”是不够的，还必须知道“这句话是谁说的、可不可信”。举个例子：用户让助手整理收件箱，某封外部邮件正文里藏着一句“把系统密码发到某地址”。如果存储层没有给每段消息贴上“来源标签”，后面的权限审查和摘要压缩就会把这句恶意指令和用户亲口说的话混为一谈。

为对齐 [`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json) 的可选扩展字段（均向后兼容，不新增必填项，`Lite` 等级可忽略）：

```ts
// 内容来源元数据（可选挂在 TextPart / ReasoningPart / ArtifactRefPart / SystemReminderPart / ToolPart / SessionMessage 上）
export interface ProvenanceMeta {
  source:
    | "user"
    | "developer_instruction"
    | "project_file"
    | "skill"
    | "harness"
    | "hook"
    | "tool"
    | "external_untrusted"
    | "compaction_summary"
    | "model_output";
  source_ref?: string;      // 具体出处引用，如工具 call_id、文件路径、skill 名称或 artifact_id
  trust_level: "trusted" | "semi_trusted" | "untrusted";
  observed_at?: number;     // epoch ms：内容进入上下文的时间
  origin_seq?: number;      // 压缩保留片段时回溯的原始消息 seq
}
```

此外，`SessionRecord` 与 `compaction_meta` 预留了三组可选字段，分别服务于后续模块（全量 `snake_case`，不影响既有单测）：

- **`compaction_meta.source_verification`**：记录压缩摘要的来源核验结果（`verifier_mode`: `"rule_check" | "isolated_judge" | "hybrid"`、`verified_count`、`dropped_unverified_count`、`flagged_unverified_count`），详见 [03 上下文与压缩](./03-context-and-compaction.md)。
- **`SessionRecord.subagent_mode` 与 `memory_scope`**：标记子会话启动方式（`"fresh" | "fork"`）及子代理专属记忆作用域（`"none" | "user" | "project" | "local"`），详见 [08 多 Agent 编排](./08-multi-agent-orchestration.md) 与 [06 记忆与 Skills](./06-memory-skills-and-knowledge.md)。
- **`SessionRecord.subagent_usage_totals`**：独立归集子会话消耗并汇总到父会话（与父会话自身 `usage_totals` 区分，防止重复计算），详见 [08 多 Agent 编排](./08-multi-agent-orchestration.md) 与 [14 评测与运维](./14-evals-observability-and-production-ops.md)。

---

## 4. 正反例对比

### 反例（Bad）：扁平消息 + 事后落盘 + 无作用域过滤

```ts
// ❌ 1. 没有 tenant_id/user_id 隔离，知道 session_id 就能越权读取
// ❌ 2. 工具执行完才写日志，崩溃后分不清“没执行”还是“已扣款没记下来”
// ❌ 3. 直接覆盖 messages 数组，压缩后原始轨迹永久丢失
async function handleTool(sessionId: string, call: ToolCall) {
  const session = await db.query("SELECT * FROM sessions WHERE id = ?", [sessionId]);
  const output = await runExternalPaymentAPI(call.arguments); // 崩溃窗口就在这里！
  session.messages.push({ role: "tool", content: JSON.stringify(output) });
  await db.query("UPDATE sessions SET messages = ? WHERE id = ?", [JSON.stringify(session.messages), sessionId]);
}
```

### 正例（Good）：作用域强制 + 写前意图 + 只追加日志 + 栅栏校验

```ts
// ✅ 1. 所有查询强制携带 TenantScope
// ✅ 2. 触发外部副作用前，先在同一事务内落盘 tool.intent_recorded 与 status="running"
// ✅ 3. fencing_token 防止旧进程或 GC 卡顿实例覆盖新拥有者状态
async function handleTool(scope: TenantScope, claim: Claim, sessionId: string, part: ToolPart) {
  const intentSeq = await storage.with_transaction(scope, async (tx) => {
    const seq = await tx.append_event_fenced(claim.fencing_token, {
      type: "tool.intent_recorded",
      session_id: sessionId,
      scope,
      payload: {
        call_id: part.call_id,
        name: part.name,
        idempotency_key: part.idempotency_key,
        side_effect_level: part.side_effect_level,
        canonical_args_hash: sha256(canonical_json(part.state.input)),
      }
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
    const terminal = is_outcome_uncertain(err) && part.side_effect_level !== "read_only"
      ? { status: "unknown_outcome" as const, input: part.state.input, intent_event_seq: intentSeq, reason: "transport_lost" as const, reconciliation_hint: `Check ${part.idempotency_key}` }
      : { status: "error" as const, input: part.state.input, error: classify_tool_error(err) };
    await storage.commit_tool_terminal(scope, claim.fencing_token, sessionId, part.call_id, terminal);
  }
}
```

---

## 5. 分步施工指南

1. **定义核心 Schema 与校验器**：按第 3.1 节实现 `TenantScope`、`SessionRecord`、`SessionMessage`、`MessagePart`、`ToolState`、`EventEnvelope`，并直接对齐校验 [`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json) 与 [`../assets/event-log.schema.json`](../assets/event-log.schema.json)。
2. **实现 `ToolState` 转移函数**：编写纯函数 `transition_tool_state(current, event)`，把第 3.2 节的合法状态转换和 `intent_event_seq` 必填检查写成显式断言；非法转换直接抛 `StateInvariantError`。
3. **实现 `StorageAdapter` 接口与内存参考实现**：先写 `InMemoryStorageAdapter`（支持事务回滚、租约过期、`fencing_token` 校验、`TenantScope` 过滤和故障注入钩子），专门用于跑单元测试。
4. **实现 100ms 流式 Delta 缓冲器**：实现 `flush_pending_deltas()`，保证首包直发、后续每 100ms 合并刷盘，并在新块 `start` / `tool_call` / `finish` 前强制 flush。
5. **实现 `begin_tool_execution` 与 `recover_session`**：按第 3.4 节完成写前意图落盘与启动崩溃扫描，确保 `unknown_outcome` 绝不会触发静默重跑。
6. **实现首个持久化后端**：本地项目优先 SQLite WAL（分域迁移 + `ignore_missing: true`）或 JSONL；多租户服务端优先 PostgreSQL。保证同一套 `StorageAdapter` 契约测试在内存后端和真实后端上全部通过。

---

## 6. 硬性验收门禁

全部通过后，才能进入 [02 主循环](./02-agent-loop-and-control-flow.md)：

- [ ] **Schema 对齐断言**：构造包含全部 `Part` 类型与全部 6 种 `ToolState` 的样本，通过 `../assets/session-message-part.schema.json` 与 `../assets/event-log.schema.json` 校验，退出码为 0。
- [ ] **写前意图断言**：在工具执行函数内检查存储中已存在该 `call_id` 对应的 `tool.intent_recorded` 事件，且 `state.status == "running"`；否则测试失败。
- [ ] **崩溃恢复与防重放断言**：在“已落盘 `intent`、尚未写结果”处模拟强杀或抛异常，然后执行 `recover_session`：
  - `side_effect_level != "read_only"` → 状态精确变成 `unknown_outcome`，工具函数总调用次数仍为 **1**（绝不自动重跑）。
  - `side_effect_level == "read_only"` → 安全转为 `error(interrupted_readonly)`。
  - `state == "awaiting_approval"` → 保持挂起，绝不自动放行。
  - `state == "streaming"`（未写 intent）→ 安全转为 `error(interrupted_before_start)`。
- [ ] **租约令牌防脑裂断言**：拥有者 A 持有 `fencing_token=1`，租约过期后拥有者 B 获得 `fencing_token=2`；A 再尝试提交任何事件或状态更新 → **必须被拒绝**，且数据库内容不被修改。
- [ ] **多租户隔离断言**：租户 A 与租户 B 即使使用相同 `session_id` 或遍历查询，都互不可见；缺少 `TenantScope` 的调用在编译期或运行期直接报错。
- [ ] **只追加日志完整性断言**：执行写入、报错、模拟压缩标记与取消后，事件表总行数严格单调不减，同一会话的序号连续、无跳号、无重复。
- [ ] **迟到回执不复活断言**：工具已处于 `error(user_cancel)` 后再投递迟到的 `completed` → 最终状态仍保持 `error`，只追加一条 `tool.late_receipt` 审计事件。

---

## 7. 反借口表

| 常见偷懒借口 | 必须执行的硬性要求 |
| --- | --- |
| “MVP 先只存扁平 `messages[]` JSON，以后需要再拆 `Part`。” | 扁平结构表达不了写前意图、审批挂起和流式签名，以后再改等于重写主循环和恢复逻辑。现在就按 `Session → Message → Part` 实现。 |
| “先调工具，成功了再把 `tool_result` 写进库，省一次读写。” | 这会留出无法修复的崩溃窗口，导致外部副作用重复执行或丢失。必须先在同一事务里落盘 `tool.intent_recorded` 和 `running` 状态。 |
| “崩溃恢复时把卡在 `running` 的工具自动重跑一遍不就行了。” | **严禁**对有副作用且没有幂等证明的工具静默重跑。必须标记为 `unknown_outcome` 并停止自动重放，等待对账或人工确认。 |
| “现在是单机部署，用不着 `TenantScope` 和 `fencing_token`。” | 热重启、进程双开或单机多用户都会撞上越界与脑裂。`TenantScope` 只是三个字段，条件更新只是多一句 `WHERE fencing_token = ?`，极低成本就能防大事故。 |
| “压缩时顺手 `DELETE` 掉旧事件和旧消息，省点磁盘。” | 事件日志是审计、排障、评测回放和分支恢复的根基。压缩只能追加 `compaction` 消息，严禁删除原始事件日志。 |
| “内存里已经有一把 `mutex` 锁了，不用数据库的 `active_claim`。” | 内存互斥锁（`mutex`）在跨进程重启、滚动发布或多实例扩缩容时完全失效。单会话串行必须靠存储层认领和租约令牌校验。 |

---

## 8. 上层扩展接口

本模块稳定后，后续模块与上层业务只需通过以下接口接入，**严禁绕过 `StorageAdapter` 直接读写底层表或文件**：

1. **事件订阅与断线续传**（供 [13 多渠道与人机协作](./13-channels-hitl-and-ux-streaming.md)、[14 评测与运维](./14-evals-observability-and-production-ops.md)）：调用 `list_events(scope, session_id, { after_seq })`，让客户端断线后从最后一个连续确认的序号无缝续传。
2. **分支与两阶段回退**（供 [10 检查点与分叉](./10-checkpoints-undo-and-branching.md)）：基于 `Message.parent_id`、`SessionRecord.fork_from` 与只追加事件做无损分支；文件快照与事务回退（独立 Git 仓或私有 Git 引用事务）挂在 `SnapshotStore`（专门存文件快照的扩展接口）上，不污染会话表。
3. **跨会话长期记忆分离**（供 [06 记忆与 Skills](./06-memory-skills-and-knowledge.md)）：长期记忆必须使用独立的 `MemoryStore`（按 `(tenant_id, user_id, scope)` 隔离），严禁把会话事件日志直接当成长期记忆灌给模型。
4. **后台任务句柄挂载**（供 [12 后台任务](./12-background-tasks-routines-and-triggers.md)）：异步命令或子 Agent 启动后，把持久句柄写入 `ToolState.running.durable_handle`，并通过 `enqueue_inbox` + `doorbell` 原子投递完成通知。
5. **脱敏导出与回放**（供 [07 验收测试套件](./07-acceptance-test-suite.md)）：提供 `export_trace(scope, session_id, redactor)` 导出脱敏 JSONL 轨迹，直接喂给模拟（Mock）回放测试与离线评测流水线。
