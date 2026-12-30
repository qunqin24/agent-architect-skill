# 12. 后台任务、定时例程与事件触发（Background Tasks, Routines & Triggers）

> **模块定位**：在不阻塞交互式主循环的前提下，提供异步后台 Worker（句柄、落盘日志、完成唤醒、级联取消）、带时区/防重入/漏跑补偿的定时调度、经签名验真与幂等去重的外部事件触发、可跨重启续跑的长时持久化工作流，以及静默时段与速率/预算熔断护栏。  
> **前置依赖**：[01 数据模型与存储](./01-data-model-and-storage.md)、[02 主循环与控制流](./02-agent-loop-and-control-flow.md)、[04 工具与权限](./04-tools-permissions-and-security.md)。  
> **对齐契约**：[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)。  
> **关联模块**：[08 多 Agent 编排](./08-multi-agent-orchestration.md)、[10 检查点与分叉](./10-checkpoints-undo-and-branching.md)、[13 渠道与人机协作](./13-channels-hitl-and-ux-streaming.md)、[14 评测与运维](./14-evals-observability-and-production-ops.md)。

---

## 1. 解决的核心问题

将 Agent 从“人问一句答一句的对话框”升级为“7×24 小时值守的自动化劳动力”时，直接用 `while` 循环或同步线程一定会遇到六类生产事故：

1. **长任务阻塞对话与忙轮询**：编译、测试或子 Agent 跑 5 分钟，前台请求直接超时断开；或者模型为了等结果狂调 `sleep 10` / `check_status` 烧光几十轮预算。
2. **父子取消泄漏孤儿进程**：用户关掉会话，名下的后台 Shell、远端沙箱或子 Agent 却仍在后台悄悄跑并持续烧钱/改代码。
3. **Cron 重入雪崩与漏跑灾难**：上一轮每 5 分钟的巡检还没结束，下一轮又叠加启动导致双倍并发写入；服务器宕机 6 小时恢复后瞬间补跑 72 次，打爆 API 限流与预算。
4. **Webhook 伪造与重复投递**：未验签的 HTTP 请求可直接触发无人值守 Agent；平台重投同一 GitHub Release 事件导致重复发版、重复建单。
5. **进程重启丢状态或盲目重跑副作用**：长工作流跑到第 4 步重启，内存进度全丢；若从第 1 步重跑会把已完成的发邮件/建 PR 再干一遍；更糟的是，旧进程假死恢复后以为自己仍持有租约，与新接管进程并发脑裂写入。
6. **深夜轰炸与死循环烧钱**：定时监控在凌晨 3 点连发 50 条低优先级通知吵醒用户；某个外部异常触发器每分钟唤醒一次 Agent，一夜刷光整月 Token 预算。

**何时必须读本模块**：需要支持长耗时命令/任务异步转后台、周期性例程（Routines / Cron）、Webhook/文件监听/队列事件驱动、跨重启恢复的多步工作流，或无人值守自动运营。

**不适用场景**：所有调用均在数秒内完成且完全由人工即时触发的单轮工具服务。

---

## 2. 为什么这么设计

### 2.1 非阻塞异步转后台 + 先通知再回收
- **一线源码依据**：
  - **OpenCode v2**（`tool/plugin/shell.ts`、`session/background.ts`、`tool/plugin/subagent.ts`）：
    - 前台 Shell 默认超时 **`2 min`**（上限 `10 min`）后**自动转入后台执行**并在完成时通知模型；Code Mode 下超时则直接终止。
    - 后台子 Agent 调用立即返回 `{ sessionID, status: "running" }`，并在工具回执中**明确禁止模型轮询**；完成后通过持久 `SessionInbox` + 合并门铃 `SessionDoorbell` 投递 `<background-result kind="subagent">`。
    - **级联取消**：取消父/子会话时遍历 `descendants`，清理整棵子树名下所有未决后台 Job。
  - **Cline SDK**（`bash.ts`）：分离后台日志上限 **`MAX_DETACHED_LOG_BYTES = 10 MiB`**（保留 24 小时），进度刷出节流 **`48 ms`**，进程退出后管道排空宽限 **`1_000 ms`**（防孙进程继承 FD 挂死）。
  - **Codex**（`input_queue.rs`）：`InputQueueActivity` 区分主动插话 `Steer` 与被动邮件 `Mailbox`（低优先级后台消息不打断正在生成的回答）。
  - **`keli-wen/agentic-harness-patterns-skill`**：后台任务输出必须落盘，且**完成通知必须先可靠送达父任务（持久化进 Inbox），然后才能清理内存任务记录**，彻底消除竞态丢失。

### 2.2 无人值守安全与持久化租约栅栏
- **源码依据**：
  - **OpenCode v2**（`permission.ts`、`execution.ts`）：`Permission.Unattended` 允许后台/定时任务注入无人值守策略——未命中明确 `allow` 的 `ask` 一律**自动转 `deny`**，且绝对不能绕过已有 `deny`；停机 `shutdown` 时保留 SQLite 写前认领（claim），以便重启识别遗留任务并续跑。
  - **`muratcankoylan`（`runtime-continuity`、`hosted-agents`、`mid-run-steering`）**：
    - 外部操作前先持久化意图；恢复时先比较最新需求与上次应用需求；部分成功的批次逐项核对，仅补跑剩余项。
    - 未知结果仅在目标方幂等保证覆盖“同一请求、同一账号、最晚到达重试及下游影响”时才允许重试。
    - 远程 Worker 恢复后可能仍以为自己持有租约，必须使用 **lease + fencing token（单调递增栅栏号）** 让目标存储拒绝旧拥有者写入。
    - 迟到的任务回执只更新操作历史，**绝不能复活已撤销的目标**；沙箱停用时先保留产物、撤销凭据，再确认销毁。
  - **`anthropics/knowledge-work-plugins`（`build-agent`）**：将人工演示流程转化为定时 Routine 时，先分离固定规则、变化输入与人工判断步骤；**先用已知答案的真实案例验收通过，再开启定时运行**。

---

## 3. 最优实现方案

### 3.1 非阻塞异步后台 Worker 与完成唤醒通知

```ts
export type JobStatus = "queued" | "running" | "completed" | "failed" | "cancelled" | "timed_out" | "unknown_outcome";

export interface JobHandle {
  jobId: string;                   // "job_<ulid>"
  parentSessionId: string;
  rootSessionId: string;           // 用于子树级联取消与预算汇总
  kind: "shell" | "subagent" | "workflow" | "mcp_long_task";
  status: JobStatus;
  progress?: { percent?: number; stage?: string; updatedAt: number };
  logArtifactRef: string;          // 输出落盘路径（默认上限 10 MiB，保留 24h）
  fencingToken: number;            // 单调递增，防双执行覆盖
  leaseExpiresAt: number;
  notificationDelivered: boolean;  // 关键：为 true 前禁止回收内存/任务索引
  createdAt: number;
  completedAt?: number;
}

export interface WakeNotification {
  notificationId: string;
  targetSessionId: string;
  jobId: string;
  kind: "background_result" | "schedule_fired" | "trigger_event" | "workflow_resumed";
  delivery: "mailbox" | "steer";   // 默认 "mailbox"（不粗暴打断用户当前轮）
  status: JobStatus;
  summary: string;                 // 截断摘要（<= 2000 chars）+ logArtifactRef
  sourceCanceled?: boolean;        // 若父目标已取消，迟到回执仅归档不唤醒执行
  createdAt: number;
}
```

**核心契约（防轮询与不丢通知）**：
1. **`spawn_background(spec) -> JobHandle`**：写入 DB（状态 `queued`）并异步投递 Worker 池后**立即返回**，附带固定提示：`"Task started in background (jobId=...). Do NOT sleep or poll in a loop; you will receive a wake_notification automatically when it completes."`。
2. **可选低频进度查询 `get_job_status(jobId)`**：仅供用户主动询问进度时单次调用；同一轮内连续轮询同一 `jobId` ≥ 2 次由 [02 主循环](./02-agent-loop-and-control-flow.md) 的 Doom-Loop/护栏提醒停止等待。
3. **先送达再清理（Two-Step Finalize）**：
   ```python
   def finalize_job(job_id: str, final_status: JobStatus, summary: str, fencing_token: int):
       with db_transaction():
           job = job_store.lock(job_id)
           if job.fencingToken != fencing_token:
               return  # 旧 Worker 失租，严禁覆盖新状态
           if job.status == "cancelled":
               # 迟到回执仅写入审计历史，绝不复活已取消目标
               event_log.append("job.late_receipt_archived", {"jobId": job_id, "summary": summary})
               return
           job.status = final_status
           job.completedAt = now_ms()
           # 先在同事务内写入 target SessionInbox 并响铃（coalesced doorbell）
           if not job.notificationDelivered:
               notif = build_wake_notification(job, summary)
               session_inbox.enqueue(job.parentSessionId, notif, delivery="mailbox")
               session_doorbell.ring(job.parentSessionId)
               job.notificationDelivered = True
           job_store.save(job)
       # 确认已持久化送达后，才允许释放内存句柄
       in_memory_registry.evict(job_id)
   ```
4. **子树级联取消**：取消 `session_id` 时，查询 `descendants(session_id)` 下全部 `status in ("queued", "running")` 的 Jobs，下发协作停止信号（宽限 `5s` 后强杀进程/释放沙箱），并在销毁远端沙箱前先保存产物、撤销临时凭据。

### 3.2 定时任务调度（Cron Schedules）

```ts
export interface CronSchedule {
  scheduleId: string;
  name: string;
  cronExpr: string;                // 标准 5 段或 6 段表达式
  timezone: string;                // 必填 IANA 时区，如 "Asia/Shanghai" / "UTC"（禁隐式本地时区）
  overlapPolicy: "skip" | "queue" | "cancel_previous";  // 默认 "skip"（防重入雪崩）
  misfirePolicy: "skip" | "run_once" | "catch_up_bounded"; // 默认 "run_once"
  maxCatchUpRuns?: number;         // catch_up_bounded 时默认 <= 3
  misfireGraceMs: number;          // 超过此宽限视为漏跑（如 5 分钟）
  maxConcurrent: number;           // 默认 1
  enabled: boolean;
  dryRunVerified: boolean;         // 硬门禁：未用已知样例验证通过前禁止开启生产调度
  quietHoursPolicy?: QuietHoursPolicy;
  rateGuard: RateGuardConfig;
  taskTemplate: { agentId: string; prompt: string; maxTurns: number; maxTokens: number };
}
```

**调度三大边界规则**：
1. **显式时区与夏令时（DST）**：所有 `next_run_at` 计算必须基于 `timezone` 对应的 IANA 规则：
   - **春跳不存在时间**（如 `02:30` 被跳过）：顺延到夏令时切换后的第一个有效时刻，并记录 `dst_shifted`。
   - **秋回重复时间**（如 `01:30` 出现两次）：固定按首次出现触发，用 `(scheduleId, scheduledAtUtc)` 唯一键防重复跑两次。
2. **防重入分布式锁**：触发前先按 `scheduleId` 获取带租约锁（及唯一运行键 `(scheduleId, scheduledAtUtc)`）；若上一次运行仍活跃：
   - `skip`（默认）：跳过本次并记录 `schedule.skipped_overlap`。
   - `queue`：入队最多保留 1 个待跑槽位（不无限堆积）。
   - `cancel_previous`：仅适用于幂等只读刷新类任务，先协作取消旧任务再启新任务。
3. **漏跑补偿（Misfire Catch-up）**：服务停机重启发现错过多个触发点时：
   - `skip`：直接跳到未来下一个周期。
   - `run_once`（默认）：仅补跑最近错过的 1 次，避免雪崩。
   - `catch_up_bounded`：最多补跑 `maxCatchUpRuns` 次，且间隔受 `rateGuard` 限制。

### 3.3 事件驱动触发器（Webhook / 文件监听 / 队列 / 外部事件）

```ts
export interface TriggerConfig {
  triggerId: string;
  source: "webhook" | "file_watch" | "queue_consumer" | "github_event" | "custom";
  enabled: boolean;
  secretRef?: string;              // 安全存储引用，严禁明文硬编码密钥
  signatureHeader?: string;        // 如 "X-Hub-Signature-256"
  replayWindowSec: number;         // 时间戳防重放窗口，默认 300s
  idempotencyKeyExpr: string;      // 如 "header:X-GitHub-Delivery" 或 "body.event_id"
  dedupeTtlSec: number;            // 幂等键持久化 TTL，默认 86400s (24h)
  debounceMs?: number;             // 文件监听合并防抖，默认 500ms
  unattendedMode: true;            // 触发后强制启用 Permission.Unattended (ask -> deny)
  rateGuard: RateGuardConfig;
}
```

**外部事件接入铁律（Webhook 入口流水线）**：
```python
def handle_webhook_event(trigger: TriggerConfig, raw_body: bytes, headers: dict) -> HttpReply:
    # 1. 恒定时间签名验真（必须基于原始字节 raw_body，禁先 JSON 解析再重序列化）
    expected = hmac_sha256(secret_store.get(trigger.secretRef), raw_body)
    provided = headers.get(trigger.signatureHeader, "")
    if not constant_time_equals(expected, provided):
        metrics.inc("trigger.signature_rejected", trigger.triggerId)
        return HttpReply(401, "invalid_signature")

    # 2. 防重放时间戳窗口校验
    ts = parse_timestamp(headers.get("X-Timestamp"))
    if ts is None or abs(now_sec() - ts) > trigger.replayWindowSec:
        return HttpReply(401, "timestamp_out_of_window")

    # 3. 速率防刷与熔断器快速拒绝（在创建会话/调用模型前拦住洪水）
    if not rate_guard.allow(trigger.triggerId, trigger.rateGuard):
        return HttpReply(429, "rate_limited_or_circuit_open")

    # 4. 持久化幂等键去重（原子 INSERT IGNORE / ON CONFLICT DO NOTHING）
    dedupe_key = f"{trigger.triggerId}:{extract_key(trigger.idempotencyKeyExpr, headers, raw_body)}"
    if not dedupe_store.try_acquire(dedupe_key, ttl_sec=trigger.dedupeTtlSec):
        return HttpReply(200, "duplicate_ignored")  # 返回 200 阻止上游无限重投

    # 5. 异步入队并立即 ACK 202（严禁在 Webhook HTTP 回调里同步跑完 Agent）
    payload = parse_and_redact(raw_body)
    event_queue.enqueue(trigger.triggerId, dedupe_key, payload, taint=["saw_untrusted"], unattended=True)
    return HttpReply(202, "accepted")
```

- **文件监听（File Watch）**：必须过滤 `.git`、构建产物、临时编辑器交换文件（`*.swp`），并用 `debounceMs`（默认 `500ms`）合并连续保存事件，同时防止 Agent 自己写的文件重新触发自身（**自触发回环防护**：忽略 Agent 写锁窗口或打标签的路径）。
- **队列消费（Queue Consumer）**：先持久化处理意图再 `ack`，连续失败达阈值自动转入 `dead_letter` 队列并告警，绝不无限死循环重投。
- **污点标记**：所有外部事件载荷默认携带 `taint = ["saw_untrusted"]` 且 `unattended = true`（`ask → deny`），高权限操作只能通过独立审批队列交由人工处理。

### 3.4 持久化可恢复的长时工作流（Durable Resumable Workflows）

```ts
export type WorkflowState =
  | "pending"
  | "running"
  | "waiting_signal"               // 等待人工审批、Webhook 回调或定时器
  | "completed"
  | "failed"
  | "cancelled"
  | "dead_letter";

export interface WorkflowStepRecord {
  stepKey: string;                 // 稳定确定性键，如 "fetch_pr#1"
  idempotencyKey: string;          // "${workflowId}:${stepKey}"
  status: "pending" | "running" | "completed" | "failed" | "unknown_outcome";
  attempt: number;
  sideEffect: boolean;             // true 时崩溃重启禁盲目重放
  inputHash: string;
  outputRef?: string;              // 结果落盘或 JSON 摘要
  error?: string;
  startedAt?: number;
  completedAt?: number;
}

export interface WorkflowInstance {
  workflowId: string;
  definitionVersion: string;
  requirementVersion: number;      // 恢复时核对是否与最新用户需求一致
  state: WorkflowState;
  currentStepIndex: number;
  steps: WorkflowStepRecord[];
  ownerWorkerId?: string;
  fencingToken: number;            // 每次租约接管严格 +1
  leaseExpiresAt: number;
  heartbeatAt: number;
  nextWakeAt?: number;             // waiting_signal 超时或定时唤醒
  createdAt: number;
  updatedAt: number;
}
```

**崩溃恢复与超时接管状态机**：
1. **心跳与租约接管**：活跃 Worker 每 `leaseDuration / 3` 续约一次（默认租约 `60s`，每 `20s` 心跳）。扫表器发现 `state == "running" && leaseExpiresAt < now` 时，执行原子 CAS 接管：`ownerWorkerId = me`、`fencingToken += 1`、`leaseExpiresAt = now + leaseDuration`。旧 Worker 若复活后试图回写，存储层因 `fencingToken` 不匹配直接拒绝。
2. **断点续跑与部分批次对账**：
   - 先核对 `requirementVersion`：若用户在停机期间修改/撤销了需求，暂停并重新评估受影响步骤，不盲目续跑旧计划。
   - 跳过 `status == "completed"` 的步骤，直接从持久化 `outputRef` 读取其结果。
   - 若某步停在 `status == "running"` 且 `sideEffect == false`：安全递增 `attempt` 重跑。
   - 若某步停在 `status == "running"` 且 `sideEffect == true`：标记 `unknown_outcome`；仅当目标服务具备覆盖该 `idempotencyKey` 的端到端幂等保证（或通过只读查询核实确未发生）时才允许重试，否则进入 `waiting_signal` 请求人工对账/授权。
   - 批量操作（如给 10 位用户发报告）必须拆为子项记录状态，恢复时只补跑未成功项。

### 3.5 静默时段（Quiet Hours）与速率/预算防刷护栏

```ts
export interface QuietHoursPolicy {
  enabled: boolean;
  timezone: string;                // 如 "Asia/Shanghai"
  startLocalTime: string;          // "23:00"
  endLocalTime: string;            // "07:00"（支持跨午夜）
  behavior: "run_silently_digest" | "pause_execution"; // 默认 "run_silently_digest"
  allowUrgentSeverities: Array<"critical" | "security_alert">; // 紧急告警可穿透静默
}

export interface RateGuardConfig {
  cooldownMs: number;              // 同源最小触发间隔，如 60_000
  maxRunsPerHour: number;          // 滑动窗口上限，如 10
  maxDailyTokens: number;          // 每日 Token 硬上限
  maxDailyCostUsd: number;         // 每日成本硬上限
  circuitBreaker: {
    failureThreshold: number;      // 连续失败 N 次开路，默认 3
    openDurationMs: number;        // 熔断冷却时长，默认 15 * 60_000 (15m)
    halfOpenMaxProbes: number;     // 半开探测次数，默认 1
  };
}
```

**静默时段分流逻辑**：
- `run_silently_digest`（推荐默认）：夜间照常执行巡检、备份、总结、测试，正常产出完整报告并写入 `digest_queue`；非 `allowUrgentSeverities` 的通知全部静默挂起，次日 `endLocalTime` 合并为一条晨间摘要统一推送（对接 [13 渠道与人机协作](./13-channels-hitl-and-ux-streaming.md)）。
- 熔断器三态：`closed`（正常）→ 连续失败达 `failureThreshold` 转 `open`（直接拒绝触发并发送一次告警）→ 过 `openDurationMs` 转 `half_open`（只放行 `halfOpenMaxProbes` 次探测，成功归 `closed`，失败回 `open`）。

---

## 4. 正反例对比

### 反例 1：同步阻塞跑长任务 + 模型循环 `sleep` 查状态
```python
# BAD: 前台 HTTP 网关 60s 直接 504 断开；或者模型靠轮询烧完 20 轮预算
def bad_run_long_task(cmd):
    return run_shell(cmd, timeout=600)  # 阻塞会话锁 10 分钟

# 模型行为反例：
# Turn 3: run_shell("sleep 30 && cat job.log")
# Turn 4: run_shell("sleep 30 && cat job.log") ... 直至 max_turns
```

### 正例 1：立即返回句柄 + Inbox 持久送达后才清理
```python
# GOOD: 前台秒回句柄，后台完成后原子投递 WakeNotification 并响铃唤醒
handle = spawn_background(kind="shell", cmd="npm test", parent_session_id=sid)
# 回执明确禁轮询："Started job_123. Do NOT poll or sleep; await wake_notification."
# Worker 结束时调用 finalize_job()：校验 fencingToken -> 入队 SessionInbox -> 响铃 -> 释放内存
```

### 反例 2：无验签 Webhook + 无幂等去重 + 无防重入 Cron
```python
# BAD: 任何人都能 POST 触发无人值守 Agent；重投一次就建两次工单/发两次邮件
@app.post("/webhook/github")
def bad_hook(req):
    agent.run_sync(f"处理该事件：{req.json}")  # 未验签、未去重、同步阻塞、无污点标记
```

### 正例 2：HMAC 验真 + 持久幂等键 + 异步 `202` + `Unattended` Fail-Closed
```python
# GOOD: 见 3.3 handle_webhook_event()
# 1. 恒定时间校验 raw_body HMAC 与时间戳窗口
# 2. 速率防刷与熔断器预检
# 3. 原子 dedupe_store.try_acquire() 去重（重复返回 200）
# 4. 异步入队标记 taint=["saw_untrusted"] + unattended=True（未显式允许的 ask 自动变 deny）-> 立即返回 202
```

### 反例 3：内存 `setInterval` 跑 Cron 且忽略时区与漏跑
```python
# BAD: 服务重启全丢；跨夏令时双跑；宕机后瞬间补跑 100 次打爆限流；无预算封顶
schedule_every(minutes=5, fn=lambda: agent.run("巡检线上日志并通知用户"))
```

### 正例 3：持久 CronSchedule + IANA 时区 + 重入锁 + 有界补偿 + 静默时段
```text
GOOD:
- timezone="Asia/Shanghai", overlapPolicy="skip", misfirePolicy="run_once"
- dryRunVerified=true（先通过已知答案样例验收才允许上线）
- quietHours: 23:00–07:00 run_silently_digest（只有 critical/security_alert 穿透）
- rateGuard: 连续失败 3 次自动熔断开路 15 分钟 + 每日 Token/成本硬封顶
```

---

## 5. 分步施工指南

1. **定义持久化 Schema**：新增 `background_jobs`、`cron_schedules`、`trigger_configs`、`dedupe_keys`、`workflow_instances`、`workflow_steps`、`digest_queue`、`circuit_breakers` 表，均带 `fencing_token` 与 `lease_expires_at` 列。
2. **实现 `BackgroundJobManager`**：支持 `spawn_background`、前台超时自动转后台、磁盘日志落盘（上限 `10 MiB` / 24h）、先写入 `SessionInbox` 再驱逐内存记录的 `finalize_job`、以及基于 `descendants` 的子树级联取消。
3. **接入无人值守权限模式**：在 [04 工具与权限](./04-tools-permissions-and-security.md) 中确保 `unattended = true` 时未命中显式 `allow` 的 `ask` 自动转 `deny`，且无法覆盖任何 `deny`。
4. **实现 `CronScheduler`**：集成 IANA 时区解析（含 DST 边界处理）、`(scheduleId, scheduledAtUtc)` 防重入锁、`overlapPolicy` 与 `misfirePolicy`、以及 `dryRunVerified` 上线闸门。
5. **实现 `TriggerGateway`**：按 `3.3` 实现 Webhook HMAC 验真 + 防重放 + 幂等去重 + `202` 异步入队；实现带防抖和自触发回环防护的 `file_watch`；统一打上 `saw_untrusted` 污点。
6. **实现 `DurableWorkflowEngine`**：按 `3.4` 实现步骤检查点、心跳续约、CAS 租约接管（`fencingToken++`）、崩溃恢复与 `unknown_outcome` 对账保护。
7. **实现 `QuietHoursRouter` 与 `RateGuard`**：夜间静默入 `digest_queue`、紧急级别穿透、滑动窗口限流、每日预算封顶、三态熔断器。
8. **执行门禁测试**：覆盖并发失租、DST 切换、Webhook 重投、服务重启续跑、夜间静默与熔断开路，记录全部实测输出。

---

## 6. 硬性验收门禁

- [ ] **非阻塞与不丢通知**：启动 2s 模拟后台任务，`spawn_background` 必须在 `< 100ms` 返回句柄；任务结束时必须先验证 `SessionInbox` 已存在 `WakeNotification` 后才移除内存注册表记录。
- [ ] **级联取消与迟到回执隔离**：取消父会话时，其子会话名下所有 `queued/running` Jobs 在宽限 `5s` 内进入 `cancelled`；模拟旧 Worker 在取消后回调 `finalize_job`，仅归档审计，**不得**向 Inbox 投递唤醒执行。
- [ ] **Fencing Token 脑裂拦截**：Worker A 失租、Worker B 以 `fencingToken=2` 接管后，Worker A 用 `fencingToken=1` 提交结果或进度必须被存储层拒绝。
- [ ] **Cron 防重入、DST 与漏跑**：模拟上轮未结束触发下轮，`overlapPolicy="skip"` 跳过并发；模拟停机错过 10 次触发点，`misfirePolicy="run_once"` 重启后仅补跑 **1** 次；模拟 DST 秋回重复时刻仅触发 **1** 次；`dryRunVerified=false` 的 Schedule 拒绝启动。
- [ ] **Webhook 安全与幂等**：错误签名或过期时间戳返回 `401` 且入队数为 **0**；相同 `idempotencyKey` 连续投递 3 次，仅入队 **1** 次且后两次返回 `200 duplicate_ignored`。
- [ ] **长工作流重启续跑不重放副作用**：4 步工作流（步骤 2 为 `sideEffect=true`）在步骤 2 完成、步骤 3 运行中模拟崩溃并重启：恢复后步骤 1、2 执行次数均为 **1**，从步骤 3 继续；若崩溃在步骤 2 `running` 未落完成，恢复后必须进入 `unknown_outcome` 而非盲目重跑。
- [ ] **静默时段与无人值守权限**：在 `23:00–07:00` 触发 `info` 级别任务，任务正常执行但实时通知数为 **0**，`digest_queue` 条数为 **1**；`critical` 级别任务实时穿透发送；无人值守任务调用需审批工具时返回 `deny`。
- [ ] **速率限制与熔断器**：连续失败 3 次后熔断器转 `open`，后续触发被拒且模型调用次数为 **0**；冷却期后放行 **1** 次半开探测；达到 `maxDailyTokens` 后硬阻断当日所有非紧急自动运行。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制规则 |
|---|---|
| “后台任务直接开个线程跑完回调就行，不用写 DB” | **严禁**。进程一重启所有句柄、进度和完成通知全丢，且无法防双执行与级联取消。必须持久化 `JobHandle` 并在通知送达 `SessionInbox` 后才清理内存。 |
| “Cron 没写时区就默认服务器本地时间吧” | **严禁**。容器部署常为 UTC，本地开发常为 `+08:00`，隐式时区必然导致早 8 点变下午 4 点或 DST 双跑。必须显式绑定 IANA 时区。 |
| “Webhook 是内部工具，先跳过 HMAC 验签和去重，功能跑通再加” | **严禁**。未验签入口等于公开无鉴权远程代码执行入口，重试投递必造重复副作用。验签、重放窗口、幂等键是启用前提。 |
| “工作流重启了，大不了从第 1 步重跑一遍” | **严禁**。带有写/外发副作用的步骤重跑会造成真实资金或外部通信事故。必须按 `WorkflowStepRecord` 断点续跑并对 `unknown_outcome` 停机对账。 |
| “定时任务没法弹窗审批，干脆全部自动 `allow`” | **严禁**。无人值守场景必须启用 fail-closed（`Permission.Unattended`：未命中显式 `allow` 的 `ask` 自动变 `deny`）。 |
| “加预算和熔断器太啰嗦，测试环境先不写” | **严禁**。文件监听回环或外部故障 Storm 可以在 10 分钟内刷光一整月 API 预算。速率防刷、日预算封顶与熔断器是自动化任务出厂必选项。 |

---

## 8. 上层扩展接口

- **`JobExecutorRegistry.register(kind, executor)`**：接入远程沙箱容器（Kubernetes Job / Cloud Sandbox）、外部 CI/CD 流水线或 MCP 长任务执行器，统一沿用 `fencingToken`、落盘日志与 `finalize_job` 契约。
- **`TriggerAdapterRegistry.register(source, adapter)`**：插拔式新增 GitHub Release、Slack 事件、Kafka/SQS 队列、IMAP 邮件监控或数据库 CDC 触发器，复用统一签名/去重/污点/熔断网关。
- **`RoutineValidatorHook`**：落实“先验证再定时”原则，业务层注册已知样例断言，只有 `dryRunVerified == true` 才允许激活生产 Cron。
- **`DigestFormatter & NotificationSink`**：将静默时段积压的 `digest_queue` 格式化为晨间汇总消息，对接 [13 渠道与人机协作](./13-channels-hitl-and-ux-streaming.md) 投递至邮件、IM 或桌面通知。
- **`BudgetAndAlertObserver`**：将熔断器状态变更、漏跑告警与日预算逼近阈值事件推送给 [14 评测与运维](./14-evals-observability-and-production-ops.md) 的监控面板。
