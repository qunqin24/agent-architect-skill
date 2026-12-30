# 13. 多渠道网关、人机协作（HITL）与流式 UX（Channels, HITL & UX Streaming）

> 前置依赖：[01 数据模型与存储](./01-data-model-and-storage.md)、[02 主循环与控制流](./02-agent-loop-and-control-flow.md)、[04 工具、权限与安全](./04-tools-permissions-and-security.md)。  
> 关联资产：[`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)。  
> 核心边界：**内核不感知任何具体前端/IM 平台**；所有渠道通过统一 `ChannelAdapter` 接入，所有敏感凭据绕过 LLM 直通安全存储。

---

## 1. 解决的核心问题

当 Agent 从本地 Demo 走向多渠道生产环境（CLI、Desktop、Web、Slack、Telegram、Email、实时语音）时，会立刻暴露五类高频故障：

1. **审批状态丢失或可被绕过**：高危操作暂停后仅存于进程内存，服务重启即丢单；或者用户拒绝/超时后，模型仍重试或靠篡改参数绕过原审批。
2. **自由文本交互解析脆弱**：让模型用 Markdown 输出选项、再用正则解析用户回复，导致漏选项、格式错乱、多意图混淆。
3. **凭据泄漏进上下文与日志**：用户在聊天框直接发送密码、卡号、OTP 验证码或 API Key，被写入会话历史、发往 LLM 并落盘进审计日志/遥测平台。
4. **渠道耦合撕裂核心循环**：在主循环里硬编码 Slack Block Kit、WebSocket JSON 或终端 ANSI 转义，每接一个新渠道都要重写权限与会话路由。
5. **流式卡顿与断线丢事件**：逐 token 写库/推送打爆 IO；移动端/弱网断线重连后漏掉关键工具状态、审批卡片或重复展示半截文本；慢客户端拖垮服务端内存。

**何时必读本模块**：需要面向真实用户交付交互式 UI、支持多渠道消息路由、涉及高风险操作人工审批、收集用户秘密凭据，或接入实时语音（Barge-in 打断）时必读。

---

## 2. 为什么这么设计

### 2.1 一线实战经验与源码依据

| 设计原则 | 真实工程依据 | 朴素方案的失败模式 |
| --- | --- | --- |
| **结构化 `AskUser` 独立工具** | **Claude Code**（`report.md`）：提问功能经历三版演进——① 塞进退出计划工具（模型混淆两种目的）；② 要求输出特定 Markdown（模型漏选项或改格式）；③ 最终拆成独立 `AskUserQuestion` 工具，调用后阻塞循环等待回答。 | 把提问混进普通回复再用正则提取，弱模型极易漏项、改标点或跳过等待直接瞎猜。 |
| **拒绝/取消走明确通道，不伪造工具成功** | **OpenCode v2**（`tool/plugin/question.ts`）：`Form.ask` 支持单选/多选、自动追加自由输入、`(Recommended)` 首项约定；用户主动 dismiss 走异常通道而非普通工具输出，避免模型继续瞎猜；非交互客户端带 `message` 的拒绝才转为 `ToolFailure` 反馈。 | 把用户点“取消/关闭”静默转成空字符串 `""`，模型误以为用户默许并继续推进破坏性操作。 |
| **不可持久化时隐藏“始终允许”** | **OpenCode v2** 提交 `fix(desktop): hide Allow always on unsavable permission notifications`：审批 UI 必须真实反映权限规则的持久化能力。 | 在无持久化上下文里仍展示“Allow always”，用户点选后下次继续弹窗或意外写入全局作用域。 |
| **统一权限内核，仅 UI 形态不同** | **keli-wen** `agentic-harness-patterns-skill`：交互界面、自动协调器和后台 Agent 共用同一套权限规则引擎，差异仅在审批呈递界面；不受信任工作区禁用全部 Hooks，敏感子系统待用户确认信任后再初始化。 | 为 Slack/Web/CLI 分别写一套 `if allow` 逻辑，产生渠道间安全策略漂移。 |
| **审批绑定载荷哈希与策略版本** | **muratcankoylan** `instruction-surface-security`：审批必须绑定内容快照、主体、目标、范围和策略版本；内容或依赖变了，旧审批自动失效。 | 只按 `tool_name` 放行，模型在等待审批后把 `rm temp.log` 偷换成 `rm -rf /` 仍复用旧票据。 |
| **重连从连续确认 `seq` 续传** | **muratcankoylan** `hosted-agents`：客户端重连后必须从最后一个连续确认的事件序号继续推送；**OpenCode v2**（`publish-stream-event.ts`）：流式 delta 首包直发、后续按 `100ms` 合批，新块 `start` 前强制 `flush`。 | 重连时靠时间戳或内存缓冲补发，出现乱序、丢包或重复执行；逐 token 写库压垮存储。 |
| **语音打断 ≠ 取消后台任务** | **DenisSergeevitch** `agents-best-practices`：实时语音必须区分“打断播放（barge-in）”与“取消后端任务”，分别设计轮次、播放修复以及音频/任务两套验收。 | 用户说一句“停一下我想插话”，系统直接杀掉运行 5 分钟的数据库迁移或后台编译。 |
| **最小化打扰的审批阈值** | **anthropics** `knowledge-work-plugins`：只对发送、付费、发布、删除以及用户曾犹豫过的步骤设审批。 | 每个 `read_file` 都弹窗，导致用户产生审批疲劳（Approval Fatigue），闭眼连点全部允许。 |

### 2.2 核心权衡

- **阻塞等待 vs 会话持久化挂起**：终端 CLI 可以本地挂起等待 stdin；生产 Web/IM/Serverless **绝不能**用长连接线程阻塞等待人工审批，必须将 `awaiting_approval` 持久化到 [01 存储](./01-data-model-and-storage.md) 并释放计算资源，审批回调到达后再以新 claim 唤醒续跑。
- **实时性 vs 吞吐成本**：纯文本 token 流可按 `100ms` 合批降低 IO（首包零延迟）；但状态跃迁事件（`tool.approval_requested`、`secret.requested`、`run.paused`、`run.completed`）**必须绕过批处理立即刷盘并推送**。
- **脱敏输入 vs 用户体验**：让用户在普通聊天框贴密钥最省事但风险最高；最优解是“一次性安全输入槽位（Masked Secret Input）+ 直通 Vault/沙箱临时环境变量”，LLM 只收到 `secret_ref` 与 `status: "provided"`。

---

## 3. 最优实现方案

### 3.1 HITL 审批卡片协议（持久化、单/批量队列、不可绕过终态）

```ts
export type ApprovalStatus =
  | "pending"          // 已持久化等待人工裁决
  | "approved_once"    // 仅本次 payload_hash 有效
  | "approved_session" // 仅本会话同匹配规则有效（高危 explicit_only 动作禁止）
  | "approved_always"  // 持久化规则（仅当渠道与策略允许 saveable=true 时开放）
  | "denied"           // 终态：不可绕过
  | "expired"          // 终态：超时自动转拒绝
  | "invalidated"      // 终态：payload_hash / policy_version / 需求版本已变化
  | "cancelled";       // 终态：用户主动取消整轮任务

export interface ApprovalCard {
  approval_id: string;            // "apr_<ulid>"
  session_id: string;
  run_id: string;
  tool_call_id: string;
  tool_name: string;
  risk_level: "read_only" | "mutating" | "external" | "destructive";
  explicit_only: boolean;         // 为 true 时 UI 必须隐藏 approved_session / approved_always
  saveable: boolean;              // 为 false 时 UI 必须隐藏 approved_always
  summary: string;                // 给人类看的单句摘要（如 "向 prod 分支强制推送"）
  preview_diff?: string;          // 变更预览或目标资源清单（已脱敏，<= 4000 chars）
  resources: string[];            // 规范化受影响资源（路径/域名/表名）
  // === 密码学绑定（对齐 04 permission-rule.schema.json）===
  payload_hash: string;           // SHA-256(canonical_json({tool_name, args, resources, policy_version}))
  policy_version: number;
  requirement_version: number;
  actor_scope: string;            // 允许裁决的角色/主体集合
  status: ApprovalStatus;
  created_at: number;
  expires_at: number;             // 默认交互 15m，异步通知 24h；到期必须转 expired
  resolved_by?: string;
  resolved_at?: number;
  decision_note?: string;         // 拒绝原因或修改建议（回传给模型调整方案）
}

export interface BatchApprovalDecision {
  batch_id: string;
  decisions: Array<{
    approval_id: string;
    expected_payload_hash: string; // 客户端回传防展示与执行不一致（TOCTOU）
    action: "approved_once" | "approved_session" | "approved_always" | "denied";
    note?: string;
  }>;
}
```

**审批状态机与不可绕过铁律**：

```mermaid
stateDiagram-v2
    [*] --> pending: 写前持久化 awaiting_approval
    pending --> approved_once: 裁决校验通过(哈希+版本+主体)
    pending --> approved_session: 裁决校验通过且 !explicit_only
    pending --> approved_always: 裁决校验通过且 saveable && !explicit_only
    pending --> denied: 人工拒绝
    pending --> expired: now() >= expires_at
    pending --> invalidated: policy/req_version 或 payload_hash 变更
    pending --> cancelled: 用户取消会话
    denied --> [*]
    expired --> [*]
    invalidated --> [*]
    cancelled --> [*]
```

1. **原子核销（防重放与 TOCTOU）**：裁决提交必须执行条件更新 `UPDATE approvals SET status=?, resolved_by=? WHERE approval_id=? AND status='pending' AND payload_hash=? AND policy_version=? AND expires_at>?`；影响行数不为 1 一律返回 `409 Conflict`。
2. **终态不可绕过**：`denied / expired / invalidated / cancelled` 为不可逆终态。若模型下一轮再次提交**相同 `payload_hash`** 且无新的人工授权上下文，内核直接按 `denied` 短路，禁止反复弹窗轰炸用户（Approval Spamming）。
3. **批量队列语义**：当一轮存在多个待批操作时，按 `approval_id` 队列持久化并逐项展示；支持**单条裁决**与**批量提交**，但批量内高危 `explicit_only` 项禁止一键全选“始终允许”。恢复运行时只有当该批次全部待批项都进入终态后，才按原始 `tool_calls` 顺序补齐结果并继续下一轮。

### 3.2 结构化用户交互原语（`AskUser` 工具）

```ts
export interface AskUserQuestion {
  id: string;
  prompt: string;
  kind: "single_select" | "multi_select" | "confirm" | "structured_form" | "text";
  required: boolean;
  options?: Array<{
    value: string;
    label: string;                // 首项推荐项约定前缀 "(Recommended) "
    description?: string;
  }>;
  allow_free_text?: boolean;      // 选择题自动允许补充说明（借鉴 OpenCode Form.ask）
  form_schema?: Record<string, unknown>; // structured_form 使用严格 JSON Schema
}

export interface AskUserResponse {
  request_id: string;
  outcome: "answered" | "dismissed" | "timed_out";
  answers?: Record<string, unknown>; // 按 question.id 映射；提交前用 JSON Schema 强校验
  dismiss_reason?: string;
}
```

- **单工具单职责**：`ask_user` 只负责向人类采集结构化输入，不混入退出计划、提交变更或发邮件等动作。
- **结果通道隔离**：
  - `outcome === "answered"` → 校验 `answers` 通过后作为正常 `tool_result` 返回给模型。
  - `outcome === "dismissed"`（用户主动关弹窗/点取消）→ 走中断或明确控制事件通知（如 `user_dismissed_question`），并按需终止当前轮，绝不伪造空答案诱导模型瞎猜。
  - `outcome === "timed_out"` → 标记 `timeout_no_response`，暂停等待后续用户消息，不代用户做默认决策（除非问题显式标注安全默认值且属于非高危场景）。
- **批内配对保护**：若同一轮模型同时发起了 `ask_user` 和其他工具调用，必须先把同批其余 `ToolPart` 登记为挂起占位，待用户答复后再补齐全部 `tool_result`，严格满足 Provider 的 `call_id` 配对要求。

### 3.3 脱敏凭据输入（Masked Secret Input — 零上下文泄漏）

```mermaid
sequenceDiagram
    participant Agent as Agent 内核 / LLM
    participant Broker as SecretBroker (运行时)
    participant GW as ChannelAdapter (UI)
    participant Vault as SecretVault / 沙箱 env

    Agent->>Broker: request_secret(name="STRIPE_API_KEY", scope="session", purpose="调用测试环境API")
    Broker->>GW: 发送 masked_secret_prompt（不含任何密文）
    Note over GW: 渲染密码框 / 一次性加密链接（Web/IM 降级）
    GW->>Vault: TLS 直传明文凭据（绕过 LLM 与 EventLog！）
    Vault-->>Broker: 返回 secret_ref="sec_9f2a" + 元数据(fingerprint/expires_at)
    Broker-->>Agent: tool_result: {status:"provided", secret_ref:"sec_9f2a", env_var:"STRIPE_API_KEY"}
    Note over Agent: LLM 全程只见到 secret_ref，绝不接触明文
```

**强安全约束**：
1. **绝对禁止进入 LLM 与日志**：脱敏输入的值禁止出现在 `SessionMessage`、`EventEnvelope.payload`、`ArtifactStore`、OTel Span 属性、错误栈摘录（`input_excerpt`）或压缩摘要中。
2. **渠道不支持掩码时的降级**：纯文本 IM（如 Slack/Telegram/Email）没有原生安全密码输入时，**严禁让用户在群聊/私聊直接回复明文**；`ChannelAdapter` 必须生成一个**短时效（如 5 分钟）、一次性、绑定 `session_id` 的 HTTPS 安全表单链接**，提交后链接立即失效并仅回传 `secret_ref`。
3. **意外明文兜底扫描**：普通用户文本入站网关时先过轻量高置信度密钥检测器（如常见 API Key 前缀、Luhn 卡号校验、PEM 私钥头），命中则**立即脱敏为 `[REDACTED_SECRET:kind]` 并提示用户改用安全输入槽位**，原始明文不落盘不送 LLM。

### 3.4 多渠道统一网关抽象（`ChannelAdapter`）

```ts
export interface ChannelCapabilities {
  supports_streaming_edit: boolean; // CLI/Web=true；Email=false；IM 受限频率编辑
  supports_rich_cards: boolean;     // 审批卡片/表单按钮
  supports_masked_input: boolean;   // 原生密码框
  supports_audio_barge_in: boolean; // 实时语音打断
  max_message_chars: number;        // 例如 Telegram=4096, Slack=3000-40000, Web=unlimited
  min_edit_interval_ms: number;     // IM 消息编辑防限流间隔，如 1000ms
}

export interface UnifiedInboundEvent {
  channel_type: "cli" | "desktop" | "web" | "slack" | "telegram" | "email" | "voice";
  external_channel_id: string;
  external_thread_id?: string;
  external_user_id: string;
  external_message_id: string;      // 用于幂等去重
  resolved_scope: { tenant_id: string; user_id: string; workspace_id: string };
  kind: "user_message" | "steer" | "approval_decision" | "ask_user_response" | "voice_barge_in" | "cancel";
  payload: Record<string, unknown>;
  received_at: number;
}

export interface ChannelAdapter {
  readonly channel_type: string;
  capabilities(): ChannelCapabilities;
  verify_and_normalize(raw_req: unknown): Promise<UnifiedInboundEvent>; // 含签名/身份校验与密钥脱敏
  resolve_session_id(ev: UnifiedInboundEvent): Promise<string>;         // 统一路由映射
  push_event(session_id: string, ev: OutboundStreamEvent): Promise<void>;
  render_approval_card(session_id: string, card: ApprovalCard): Promise<void>;
  render_ask_user(session_id: string, req: AskUserQuestion[]): Promise<void>;
  request_masked_secret(session_id: string, req: SecretRequest): Promise<void>;
}
```

- **统一身份与路由映射**：`identity_map(channel_type, external_user_id) -> internal_user_id`，`thread_route(channel_type, external_channel_id, external_thread_id) -> session_id`。**严禁**靠用户名/邮箱字符串模糊匹配合并身份，也严禁让未认证外部 sender 冒充已授权用户注入 `steer`。
- **渠道降级矩阵**：
  - `supports_rich_cards == false`（CLI/SMS/Email）→ 降级为编号纯文本 + 一次性签名的操作令牌/URL；
  - `supports_streaming_edit == false`（Email）→ 聚合整轮终态后一次性发送摘要邮件；
  - `supports_audio_barge_in == true`（Voice）→ `voice_barge_in` **只立即停止 TTS 播放并截断未播放音频缓冲**，记录已播放位置供修复上下文，除非用户明确说“取消任务”，否则后台工具与 Job 照常运行。

### 3.5 基于 `seq` 的实时流式推送、断线重连与背压控制

```ts
// 协议通用：SSE (Last-Event-ID) 与 WebSocket (resume_from_seq) 共用同一逻辑
export interface StreamFrame {
  seq: number;                    // 严格对齐 event-log.schema.json 的单调连续序号
  session_id: string;
  type: "text_delta" | "reasoning_delta" | "tool_state" | "approval_card"
      | "ask_user" | "secret_request" | "run_status" | "heartbeat" | "resync_required";
  priority: "realtime" | "control"; // control 类绝不丢弃、绝不延迟合批
  data: Record<string, unknown>;
  timestamp: number;
}
```

**断线续传与背压核心算法（语言无关伪代码）**：

```python
async def handle_stream_subscribe(conn, scope, session_id, last_confirmed_seq: int):
    # 1. 强制租户与会话鉴权（防越权订阅他人会话流）
    assert_authorized(scope, session_id)

    # 2. 确定性追赶（Catch-up）阶段：从持久化 EventLog 增量补发
    min_available = event_log.min_seq(scope, session_id)
    if last_confirmed_seq > 0 and last_confirmed_seq < min_available - 1:
        # 客户端落后太多、热窗口已归档 -> 明确通知拉取快照重建视图
        await conn.send(StreamFrame(seq=min_available, type="resync_required", priority="control",
                                    data={"snapshot_url": f"/sessions/{session_id}/snapshot"}))
        return

    replay_cursor = last_confirmed_seq
    while True:
        batch = event_log.read_after(scope, session_id, after_seq=replay_cursor, limit=200)
        if not batch:
            break
        for ev in batch:
            await send_with_backpressure(conn, to_stream_frame(ev))
            replay_cursor = ev.seq

    # 3. 切换实时订阅：使用 (replay_cursor) 去重窗口，杜绝“追赶与订阅切换间隙”丢事件
    sub = event_bus.subscribe(session_id, buffer_max=512)
    try:
        # 切换后二次扫库补齐订阅瞬间写入的间隙事件
        for ev in event_log.read_after(scope, session_id, after_seq=replay_cursor, limit=500):
            await send_with_backpressure(conn, to_stream_frame(ev))
            replay_cursor = ev.seq

        delta_buf = DeltaCoalescer(flush_ms=100)
        async for ev in sub:
            if ev.seq <= replay_cursor:
                continue  # 严格幂等去重
            if ev.priority == "control":
                # 状态跃迁/审批/完成前必须先 flush 已缓冲的 delta，保序！
                await flush_deltas(conn, delta_buf)
                await send_with_backpressure(conn, ev)
            else:
                # 若队列水位高（慢消费者），只合并相邻 text_delta，永不丢 control 帧
                if sub.occupancy_ratio() > 0.75:
                    delta_buf.coalesce_aggressive(ev)
                else:
                    delta_buf.push_or_flush_first(ev, conn)
            replay_cursor = ev.seq
    finally:
        sub.close()

async def send_with_backpressure(conn, frame):
    if conn.queued_bytes > MAX_CONN_BUFFER_BYTES:  # 如 4 MiB
        if frame.priority == "control":
            # 控制帧超限：断开慢连接，客户端重连后用 last_confirmed_seq 完整补发
            await conn.close(code=1013, reason="slow_consumer_reconnect_from_seq")
            raise SlowConsumerError()
    await conn.send(frame)
```

---

## 4. 正反例对比

### 反例 1：正则解析提问 + 审批仅绑定工具名
```python
# BAD: 脆弱自由文本解析 + 可被 TOCTOU 绕过的审批
reply = llm.complete("请用 Markdown 列出选项让用户选")
if "1." in reply:
    options = re.findall(r"\d+\.\s*(.+)", reply)   # 模型少个点号直接解析为空
if approved_tools.contains("shell"):
    run_shell(model_args)                           # 审批时是 "ls"，执行时变成 "rm -rf /"
```

### 正例 1：独立 `ask_user` + `payload_hash` 与不可逆终态审批
```python
# GOOD: 强结构工具 + 密码学载荷绑定 + 终态不可绕过
# 1. 需要用户决策 -> 调用独立 ask_user 工具，answers 经 JSON Schema 校验；dismiss 走中断通道
# 2. 需要审批 -> 持久化 ApprovalCard(payload_hash=sha256(canonical), policy_version=v)
# 3. 执行前原子核销：必须匹配 pending + payload_hash + policy_version + 未过期
# 4. denied / expired / invalidated 为终态，同哈希请求绝不二次弹窗
```

### 反例 2：让用户在聊天框粘贴 API Key
```text
BAD:
Agent: 请直接把你的数据库密码和 API Key 发到聊天框里。
User:  sk-live-9876543210abcdef...
-> 明文已写入 session_message、发送给第三方 LLM、落盘 EventLog 并被 OTel 采集！
```

### 正例 2：Masked Secret Input 直通 Vault
```text
GOOD:
Agent -> request_secret(name="PROD_API_KEY", purpose="调用支付网关", scope="session")
UI    -> 渲染密码输入槽位（IM 降级为 5 分钟一次性 HTTPS 表单链接）
Client -> TLS 直传 Vault，EventLog 与 LLM 只记录 secret_ref="sec_7c3a" 和 status="provided"
```

### 反例 3：语音打断直接强杀后台任务 + 无 `seq` 流式重连
```text
BAD:
- 用户说话打断 TTS -> 调用 cancel_session(kill_jobs=True) 杀掉正在跑的导出任务
- WebSocket 断线重连 -> 只推“之后的新消息”，中间的审批卡片和工具结果永久丢失
```

### 正例 3：双层打断 + 连续 `seq` 增量补发
```text
GOOD:
- voice_barge_in 仅暂停播放并记录播放游标；仅显式 cancel 指令才停止后台任务
- SSE Last-Event-ID / WS resume_from_seq 从持久化 EventLog 连续补发并去重，控制帧先 flush delta 绝不乱序
```

---

## 5. 分步施工指南

1. **定义审批与交互数据契约**：在存储层建 `approvals`、`ask_user_requests`、`channel_routes`、`identity_map` 四张表（或集合），字段严格对齐第 3 节与 [`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)。
2. **实现 `ApprovalService`**：编写创建、单条裁决、批量裁决、过期扫描与条件原子核销逻辑；确认终态（`denied/expired/invalidated/cancelled`）不可逆，`explicit_only` 项禁止 `approved_session/approved_always`，`saveable=false` 项禁止 `approved_always`。
3. **注册 `ask_user` 内置工具**：实现选项校验、`(Recommended)` 展示约定、`allow_free_text` 支持，以及 `answered/dismissed/timed_out` 三通道分流与批内配对占位逻辑。
4. **实现 `SecretBroker` 与脱敏扫描器**：提供 `request_masked_secret` 协议、短时效一次性表单链接生成（IM 降级）、以及入站文本常见密钥模式脱敏拦截器。
5. **抽象 `ChannelAdapter` 与网关路由**：先实现 1 个参考渠道（如 CLI 或 Web/SSE），再接入第 2 个能力差异较大的渠道（如 Slack 或 Email）验证能力降级与统一身份映射。
6. **实现 `StreamGateway`（SSE / WS）**：实现 `DeltaCoalescer`（首包直发、`100ms` 合批、控制帧前强制 `flush`）、基于 `seq` 的“追赶 → 订阅 → 二次扫库”无间隙重连与慢消费者背压断开逻辑。
7. **接入实时语音可选适配器（如启用）**：将 `voice_barge_in` 路由到播放中断控制器，与任务取消接口物理隔离。
8. **编写端到端测试并过门禁**：逐项运行第 6 节全部断言。

---

## 6. 硬性验收门禁

以下断言全部通过（Exit Code = 0）方可标记本模块完成：

- [ ] **审批载荷防篡改（TOCTOU）**：创建 `pending` 审批绑定 `hash_A` → 尝试用 `hash_B` 或旧 `policy_version` 核销，必须返回 `409 Conflict` 且工具调用次数为 `0`。
- [ ] **审批重启持久 & 终态不可绕过**：写入 `pending` 审批后模拟进程重启，审批记录仍在；裁决为 `denied` 或超时转为 `expired` 后，再次发起相同 `payload_hash` 请求不执行工具、不重弹卡片。
- [ ] **批量与边界权限**：批量提交中含 1 条合法项和 1 条 `explicit_only` 请求 `approved_always` 的项 → 后者被拒绝且不污染持久化规则表；`saveable=false` 时服务端拒绝 `approved_always`。
- [ ] **`AskUser` 三通道与配对**：`answered` 经 Schema 校验返回；`dismissed` 不伪造空字符串结果；同批含 `ask_user` + 另一工具时，恢复后两个 `call_id` 均有且仅有 1 条结果。
- [ ] **凭据零泄漏断言**：注入哨兵密钥 `SENTINEL_SECRET_XYZ_999` 走 `request_masked_secret` 及普通聊天误粘贴两条路径 → 扫描全量 `SessionMessage`、`EventLog`、`ArtifactStore` 与 Mock LLM 收到的请求体，出现次数必须为 **`0`**。
- [ ] **跨渠道隔离与能力降级**：不同 `external_user_id` 无法查看/审批对方卡片；`supports_rich_cards=false` 渠道不报错并输出可操作文本令牌。
- [ ] **`seq` 断线无隙续传与保序**：发送 `seq=1..20`（含 `text_delta` 与 `control` 帧），在 `seq=7` 断线后以 `last_confirmed_seq=7` 重连 → 客户端最终收到 `1..20` **零丢失、零重复、严格保序**，且 `control` 帧前不存在滞留未刷出的 `text_delta`。
- [ ] **背压防护**：模拟慢消费者阻塞读取 → 服务端内存缓冲不超出设定上限（如 `4 MiB`），超限后安全断开并支持按 `seq` 重连恢复。
- [ ] **语音打断隔离（若启用）**：触发 `voice_barge_in` 后播放状态立即停止，而后台运行中的 `Job` 状态仍为 `running` 且完成回数不变。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制要求 |
| --- | --- |
| “审批先放内存 Map 里，重连时让用户再点一次就行” | 进程重启会造成审批失联或重复副作用。审批卡片必须持久化到存储，且绑定 `payload_hash` 与 `policy_version`。 |
| “用户在文本框发 API Key 很方便，我就直接当普通消息收吧” | 绝对禁止。明文凭据一旦进上下文就会泄漏进供应商 API、日志、摘要和遥测。必须走 Masked Secret Input 直通 Vault，并开启入站密钥脱敏兜底。 |
| “提问功能用 Prompt 让模型输出 Markdown 列表再正则解析，省得加工具” | Claude Code 实战已证明此路必崩。必须注册独立 `ask_user` 工具并做 JSON Schema 校验，`dismissed` 单独走控制通道。 |
| “WebSocket 推送直接 `for token: send(token)`，够简单” | 无 `seq`、无合批、无背压的推送会在弱网丢审批卡片、在重负载打爆 IO 和内存。必须实现 `seq` 追赶、控制帧前 `flush` 与慢消费者保护。 |
| “Slack 和 Web 接口差异太大，我在主循环里写 `if channel == 'slack'` 最快” | 这会让内核彻底腐化并导致多渠道安全策略漂移。必须通过 `ChannelAdapter` 与能力声明矩阵隔离渠道差异。 |
| “语音打断直接发 `cancel_run` 省得维护两套状态” | 打断说话是 UI 交互，取消任务是后端状态控制。两者混为一谈会误杀正在执行的长任务，必须物理分离。 |

---

## 8. 上层扩展接口

业务层无需修改内核或 `StreamGateway`，即可通过以下接口扩展：

1. **自定义渠道插件**：实现 `ChannelAdapter` 注册到 `ChannelRegistry`（如企业微信、飞书、Discord、短信网关、车载语音端），自动获得统一审批卡片、安全凭据收集与 `seq` 流式推送。
2. **自定义审批策略与路由器（`ApprovalRouter`）**：按 `risk_level`、`amount` 或 `tenant_id` 将审批卡片路由至指定审批人、值班群或多级会签队列（不影响内核原子核销逻辑）。
3. **自定义脱敏检测器（`SecretRedactor`）**：在入站网关与日志出口注册行业专属敏感正则/校验器（如病历号、身份证号、内部合同编号）。
4. **自定义交互渲染器**：为 Web/Desktop 注册业务专属 `structured_form` 渲染组件或 Diff 对比视图，只消费标准 `ApprovalCard` / `AskUserQuestion` JSON 协议。
5. **晨间摘要投递接入**：订阅 [12 后台任务与例程](./12-background-tasks-routines-and-triggers.md) 的 `digest_queue`，在静默时段结束后通过 `ChannelAdapter` 批量推送合并报告。
