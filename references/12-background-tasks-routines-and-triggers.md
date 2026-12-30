# 12. 后台任务、定时例程与事件触发（Background Tasks, Routines & Triggers）

> **模块定位**：在不卡住前台对话主循环的前提下，提供一套可靠的异步后台执行体系——包括带任务句柄（查询编号）与落盘日志（把输出写到磁盘以免重启丢失）的后台工作单元（Worker）、带时区与防重入保护（上一轮没跑完就不叠加启动下一轮）的定时调度、经签名验真与幂等去重（重复请求只处理一次）的外部事件触发、崩溃重启后可断点续跑的长时工作流，以及静默时段和速率/预算熔断护栏（连续出错时自动暂停保护）。  
> **核心术语速查**：
> - **任务句柄（`jobId`）**：启动后台任务后立刻返回的“取件编号”，用来追踪状态或取消任务，不需要傻等结果。
> - **幂等 / 幂等键**：同一请求就算因网络重试被发了 3 次，系统也只执行 1 次；用来识别“是不是同一条请求”的唯一标识就是幂等键。
> - **租约令牌（`fencingToken`）**：每次某个进程接管任务时发给它的递增编号；旧进程假死恢复后拿着过期的旧编号来写入，会被存储层直接拒绝。
> - **脑裂**：旧进程以为自己还在负责任务、新进程又接管了任务，两个进程同时写入互相覆盖数据。
> - **熔断器**：像家里的漏电保护开关，连续失败达到阈值时自动“断电”拒绝新请求，等冷却期过后再试探恢复。
> - **无人值守默认闭锁（`fail-closed`）**：后台没人盯着点“同意”时，凡是需要人工询问且没被明确放行的操作，一律自动拒绝。
>
> **前置依赖**：[01 数据模型与存储](./01-data-model-and-storage.md)、[02 主循环与控制流](./02-agent-loop-and-control-flow.md)、[04 工具与权限](./04-tools-permissions-and-security.md)。  
> **对齐契约**：[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)。  
> **关联模块**：[08 多 Agent 编排](./08-multi-agent-orchestration.md)、[10 检查点与分叉](./10-checkpoints-undo-and-branching.md)、[13 渠道与人机协作](./13-channels-hitl-and-ux-streaming.md)、[14 评测与运维](./14-evals-observability-and-production-ops.md)。

---

## 1. 解决的核心问题

智能体（Agent）一旦从“你问一句、它答一句的对话框”升级为“7×24 小时自动干活的数字员工”，用简单的 `while` 循环或同步线程去硬扛，很快就会撞上六类生产事故。

> **举个例子**：小明让智能体去跑一套耗时 5 分钟的测试，又配了一个“每 5 分钟巡检线上日志”的定时任务（Cron），还接了一个代码发布后的回调通知（Webhook，即外部系统发生事件时自动发来的 HTTP 请求）。结果测试卡住了前台对话，浏览器直接超时断开；小明关掉窗口后，后台脚本却还在偷偷改文件。半夜服务器重启了 6 小时，恢复后定时任务一口气补跑了 72 次，把接口限流和整月模型额度（Token 预算）全打爆了；外部平台重投了两次“版本发布”回调，智能体甚至重复发了两次公告。

这六类事故具体表现如下：

1. **长任务阻塞对话与忙轮询**：编译、测试或子智能体跑 5 分钟，前台请求直接超时断开；或者模型为了等结果，不断调用 `sleep 10`、`check_status` 反复查询，白白烧光几十轮预算。
2. **父子取消泄漏孤儿进程**：用户关掉会话后，它名下的后台命令行进程、远端沙箱（隔离执行环境）或子智能体却仍在后台偷偷运行，持续消耗费用并修改代码。
3. **定时任务重入雪崩与漏跑灾难**：上一轮“每 5 分钟巡检”还没跑完，下一轮又启动了，造成双倍并发写入；服务器宕机 6 小时恢复后，瞬间补跑 72 次，把接口限流和预算一起打穿。
4. **外部回调伪造与重复投递**：没有验证身份签名的 HTTP 请求可以直接指挥无人值守的智能体；上游平台网络重试时重投了同一条版本发布事件，结果导致重复发版、重复建单。
5. **进程重启丢状态或盲目重跑副作用**：多步骤长任务跑到第 4 步时服务重启，内存进度全丢。若从第 1 步重跑，已经发过的邮件、建好的变更请求会被再干一遍；更糟的是，旧进程假死恢复后还以为自己持有锁，和新接管的进程同时写入，造成数据覆盖（脑裂）。
6. **深夜轰炸与死循环烧钱**：定时监控在凌晨 3 点连发 50 条低优先级提醒吵醒用户；某个外部异常触发器每分钟唤醒一次智能体，一夜之间刷光整个月的费用。

**何时必须读本模块**：需要支持长耗时命令/任务异步转后台、周期性例程（Routines / Cron）、Webhook/文件监听/队列事件驱动、跨重启恢复的多步工作流，或无人值守自动运营时。

**不适用场景**：所有操作都在几秒内完成，并且完全由人工即时触发的单轮小工具。

---

## 2. 为什么这么设计

直接回到上面小明的四个事故现场，看这套设计怎么逐一拆解：

- **跑 5 分钟的测试**：不再卡住前台对话，而是立刻写入数据库并返回任务句柄 `jobId`，转入后台运行；完成后先把通知写进持久收件箱并响铃唤醒，**确认送达后再清理内存记录**。小明关掉窗口时，系统顺着父子关系把测试和它派生的子进程一起取消。
- **每 5 分钟巡检日志的定时任务**：按“任务 ID + UTC 时间点”加锁，上一轮没跑完直接跳过下一轮（防重入）；半夜宕机 6 小时恢复后默认只补跑最近 1 次（`run_once`），绝不会一口气补跑 72 次；凌晨 `23:00–07:00` 的普通巡检结果先存进晨间汇总队列，不连发轰炸通知。
- **版本发布回调（Webhook）**：先校验签名指纹和时间戳窗口（防伪造、防重放），再按事件 ID 做持久化幂等去重；上游重投两次时直接返回 `200` 忽略，只发一次公告，并且给外部数据打上“不可信”污点标记、开启无人值守闭锁。
- **长任务跑到一半服务器重启**：每个步骤都把进度和结果落盘，且每次接管任务都让 `fencingToken` 加 1；重启后跳过已完成的步骤，旧进程复活回写会被拦截，正在执行中有副作用的步骤则标记为 `unknown_outcome` 等核对，不会盲目重发一遍。

### 2.1 非阻塞异步转后台 + 先通知再回收

```text
前台请求 ──► 写入 DB (queued) ──► 异步派发 Worker ──► 立刻返回 jobId（禁止轮询）
                                          │
                                          ▼ (执行完毕，输出落盘 <= 10 MiB)
                            事务内：校验租约令牌 fencingToken
                                   写入 SessionInbox + 响铃 Doorbell
                                   标记 notificationDelivered = true
                                          │
                                          ▼
                                安全释放内存句柄 (evict)
```

- **前台自动转后台**：前台命令行默认超时 **`2 min`**（上限 **`10 min`**）后，自动转入后台继续执行并在完成时通知模型；在代码执行模式（Code Mode，即让模型直接生成脚本跑命令）下，超时则直接终止以防失控。
- **立即返回句柄并禁轮询**：后台子智能体启动后立即返回 `{ sessionID, status: "running" }`，并在工具回执里明确禁止模型反复轮询；完成后通过持久收件箱（`SessionInbox`）和合并门铃（`SessionDoorbell`，把短时间内的多个唤醒信号合并为一次通知，避免频繁打断）投递 `<background-result kind="subagent">`。
- **级联取消整棵任务树**：取消父会话或子会话时，必须遍历它名下的所有后代会话（`descendants`），把整棵子树里尚未结束的后台任务全部清理干净。
- **日志落盘与管道排空保护**：分离后台任务的日志上限设为 **`MAX_DETACHED_LOG_BYTES = 10 MiB`**（默认保留 **24 小时**）；进度刷出节流间隔为 **`48 ms`**（防止高频日志压垮磁盘/界面）；进程退出后保留 **`1_000 ms`** 的管道排空宽限期，防止孙进程还占着文件描述符（FD，操作系统用来追踪打开的管道或文件的编号）导致程序挂死。
- **区分主动插话与被动通知**：输入队列要区分用户主动插话（`Steer`）和后台被动邮件（`Mailbox`）。低优先级的后台完成通知默认走 `Mailbox`，不要粗暴打断正在生成的回答。
- **先可靠送达、再清理内存**：后台输出必须落盘，且**完成通知必须先持久化写进父任务的收件箱，然后才能清理内存里的任务记录**，彻底消除“刚删记录还没送到就崩溃”的竞态丢失（两步抢先后顺序导致数据丢失）。

### 2.2 无人值守安全与持久化租约栅栏

- **无人值守默认闭锁（fail-closed）**：后台或定时任务运行时必须开启无人值守权限模式（`Permission.Unattended`）。简单说，凡是没有被明确标为 `allow` 的“需要询问（`ask`）”操作，一律**自动转为拒绝（`deny`）**，并且绝对不能绕过已有的 `deny` 规则；停机（`shutdown`）时保留 SQLite（轻量嵌入式数据库）里的写前认领记录（claim），以便重启后识别遗留任务并续跑。
- **意图先行与逐项对账**：调用外部系统之前先把操作意图持久化下来；服务恢复时先核对最新用户需求与上次执行时的需求是否一致；对于只成功了一部分的批量操作，逐项核对结果，只补跑剩余未完成项。
- **谨慎重试未知结果**：只有当目标服务的幂等保证（重复提交同一个请求也不会多干一遍）同时覆盖“同一请求、同一账号、最晚到达的重试以及下游影响”时，才允许自动重试结果不明的操作。
- **租约令牌（Fencing Token）防脑裂**：租约令牌就是每次进程接管任务时分配的一个严格递增编号。远端 Worker 假死恢复后可能还以为自己持有锁，但存储层只要比对令牌发现编号过期，就会直接拒绝旧进程写入。
- **迟到回执不复活已取消目标**：如果任务已被撤销，事后才迟到的完成回执只能记入审计历史，**绝不能把已取消的目标重新激活**。销毁远端沙箱前，必须先保存产物、撤销临时凭据，最后再确认销毁。
- **先验证、再定时**：把人工操作流程改造成定时例程时，先拆清楚固定规则、变化输入和人工判断步骤；**先用已知标准答案的真实案例验收通过，再开启生产定时调度**。

---

## 3. 最优实现方案

### 3.1 非阻塞异步后台 Worker 与完成唤醒通知

```ts
export type JobStatus = "queued" | "running" | "completed" | "failed" | "cancelled" | "timed_out" | "unknown_outcome";

// 注：JobHandle、WakeNotification 属后台调度子系统自有结构，落盘/传输时映射为 snake_case
export interface JobHandle {
  jobId: string;                   // 形如 "job_<ulid>"（带时间序的全局唯一 ID）
  parentSessionId: string;
  rootSessionId: string;           // 用于整棵子树级联取消与预算汇总
  kind: "shell" | "subagent" | "workflow" | "mcp_long_task";
  status: JobStatus;
  progress?: { percent?: number; stage?: string; updatedAt: number };
  logArtifactRef: string;          // 输出落盘路径（默认上限 10 MiB，保留 24h）
  fencingToken: number;            // 单调递增栅栏号，防止旧进程覆盖新状态
  leaseExpiresAt: number;          // 租约过期时间戳
  notificationDelivered: boolean;  // 关键：变为 true 前严禁回收内存/任务索引
  createdAt: number;
  completedAt?: number;
}

export interface WakeNotification {
  notificationId: string;
  targetSessionId: string;
  jobId: string;
  kind: "background_result" | "schedule_fired" | "trigger_event" | "workflow_resumed";
  delivery: "mailbox" | "steer";   // 默认 "mailbox"（不粗暴打断用户当前轮对话）
  status: JobStatus;
  summary: string;                 // 截断摘要（<= 2000 字符）+ logArtifactRef
  sourceCanceled?: boolean;        // 若父目标已取消，迟到回执仅归档、不唤醒执行
  createdAt: number;
}
```

**核心契约（防轮询与不丢通知）**：

1. **`spawn_background(spec) -> JobHandle`**：写入数据库（状态 `queued`）并异步投递给 Worker 池后**立即返回**，回执附带固定提示：`"Task started in background (jobId=...). Do NOT sleep or poll in a loop; you will receive a wake_notification automatically when it completes."`。
2. **可选低频进度查询 `get_job_status(jobId)`**：只供用户主动询问进度时单次调用。如果模型在同一轮内连续轮询同一个 `jobId` 达到 **2 次及以上**，由 [02 主循环](./02-agent-loop-and-control-flow.md) 的死循环检测（Doom-Loop）护栏提醒它停止等待。
3. **两步收尾：先送达，再清理（Two-Step Finalize）**：

```python
def finalize_job(job_id: str, final_status: JobStatus, summary: str, fencing_token: int):
    with db_transaction():
        job = job_store.lock(job_id)
        if job.fencingToken != fencing_token:
            return  # 旧 Worker 租约已失效，严禁覆盖新状态
        if job.status == "cancelled":
            # 迟到回执只写入审计历史，绝不复活已取消的目标
            event_log.append("job.late_receipt_archived", {"job_id": job_id, "summary": summary})
            return
        job.status = final_status
        job.completedAt = now_ms()
        # 在同一事务内先写入目标会话的收件箱，再按响合并门铃
        if not job.notificationDelivered:
            notif = build_wake_notification(job, summary)
            session_inbox.enqueue(job.parentSessionId, notif, delivery="mailbox")
            session_doorbell.ring(job.parentSessionId)
            job.notificationDelivered = True
        job_store.save(job)
    # 确认通知已持久化送达后，才允许释放内存句柄
    in_memory_registry.evict(job_id)
```

4. **子树级联取消**：取消 `session_id` 时，查询 `descendants(session_id)` 下全部 `status in ("queued", "running")` 的任务，下发协作停止信号（宽限 **`5s`** 后强制终止进程或释放沙箱），并在销毁远端沙箱前先保存产物、撤销临时凭据。

### 3.2 定时任务调度（Cron Schedules）

```ts
// 注：CronSchedule 属调度子系统自有结构，落盘/传输时映射为 snake_case
export interface CronSchedule {
  scheduleId: string;
  name: string;
  cronExpr: string;                // 标准 5 段或 6 段定时表达式
  timezone: string;                // 必填全球标准时区（IANA 时区），如 "Asia/Shanghai" / "UTC"（严禁隐式本地时区）
  overlapPolicy: "skip" | "queue" | "cancel_previous";  // 默认 "skip"（防重入雪崩）
  misfirePolicy: "skip" | "run_once" | "catch_up_bounded"; // 默认 "run_once"
  maxCatchUpRuns?: number;         // catch_up_bounded 模式下默认 <= 3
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

1. **显式时区与夏令时（DST）处理**：所有下次触发时间（`next_run_at`）都必须依据 `timezone` 对应的 IANA（全球标准时区库）规则计算：
   - **春季跳快导致的时间不存在**（例如某地区拨快 1 小时，导致 `02:30` 被跳过）：顺延到夏令时切换后的第一个有效时刻，并记录 `dst_shifted`。
   - **秋季拨慢导致的重复时间**（例如 `01:30` 出现两次）：固定按首次出现触发，并用 `(scheduleId, scheduledAtUtc)` 唯一键防止重复跑两次。
2. **防重入分布式锁**：触发前先按 `scheduleId` 获取带租约锁及唯一运行键 `(scheduleId, scheduledAtUtc)`。若上一轮仍在运行，按策略处理：
   - `skip`（默认）：跳过本次并记录 `schedule.skipped_overlap`。
   - `queue`：入队且最多保留 **1** 个待跑槽位，不允许无限堆积。
   - `cancel_previous`：只适用于重复执行无副作用的只读刷新类任务，先协作取消旧任务再启动新任务。
3. **漏跑补偿（Misfire Catch-up）**：服务停机重启后发现错过了多个触发点时：
   - `skip`：直接跳过错过的批次，等待未来下一个周期。
   - `run_once`（默认）：只补跑最近错过的 **1** 次，避免恢复瞬间的流量雪崩。
   - `catch_up_bounded`：最多补跑 `maxCatchUpRuns` 次（默认 `<= 3`），且每次间隔仍受 `rateGuard` 限制。

### 3.3 事件驱动触发器（Webhook / 文件监听 / 队列 / 外部事件）

```ts
// 注：TriggerConfig 属触发器子系统自有结构，落盘/传输时映射为 snake_case
export interface TriggerConfig {
  triggerId: string;
  source: "webhook" | "file_watch" | "queue_consumer" | "repo_event" | "custom";
  enabled: boolean;
  secretRef?: string;              // 安全凭据库引用，严禁明文硬编码密钥
  signatureHeader?: string;        // 签名请求头，如 "X-Event-Signature-256"
  replayWindowSec: number;         // 时间戳防重放窗口（拒绝过期旧请求），默认 300s
  idempotencyKeyExpr: string;      // 幂等键提取规则（用于识别重复事件），如 "header:X-Event-Delivery" 或 "body.event_id"
  dedupeTtlSec: number;            // 幂等键持久化保留时长（TTL），默认 86400s (24h)
  debounceMs?: number;             // 文件监听防抖时间（把连续多次保存合并成一次），默认 500ms
  unattendedMode: true;            // 触发后强制启用 Permission.Unattended（ask -> deny）
  rateGuard: RateGuardConfig;
}
```

**外部事件接入流水线**：

```text
原始 HTTP 请求
  │
  ├─► 1. 恒定时间 HMAC-SHA256 验真（基于原始字节 raw_body）──► 失败返回 401
  ├─► 2. 时间戳防重放窗口校验（默认 300s）                  ──► 过期返回 401
  ├─► 3. 速率防刷与熔断器预检                               ──► 超限返回 429
  ├─► 4. 原子持久化幂等键去重（TTL 默认 24h）               ──► 重复返回 200 (阻止重投)
  └─► 5. 脱敏后异步入队，打上 taint=["saw_untrusted"]       ──► 立即返回 202
```

> **术语说明**：**HMAC-SHA256** 是用双方约定的密钥给原始消息正文算出的防伪指纹，改一个字节指纹都会变；**恒定时间比较（constant-time equals）**是指无论两个字符串从第几个字节开始不同，耗时都完全一样，防止攻击者通过测量响应时间一点点猜出签名；**污点标记（`taint = ["saw_untrusted"]`）**是给外部数据贴上“来源不可信”标签，提醒后续权限和工具层提高警惕，防止提示词注入。

```python
def handle_webhook_event(trigger: TriggerConfig, raw_body: bytes, headers: dict) -> HttpReply:
    # 1. 恒定时间签名验真（必须直接对原始字节 raw_body 计算，禁止先解析 JSON 再重新序列化）
    expected = hmac_sha256(secret_store.get(trigger.secretRef), raw_body)
    provided = headers.get(trigger.signatureHeader, "")
    if not constant_time_equals(expected, provided):
        metrics.inc("trigger.signature_rejected", trigger.triggerId)
        return HttpReply(401, "invalid_signature")

    # 2. 防重放时间戳窗口校验（防止截获旧请求反复重发）
    ts = parse_timestamp(headers.get("X-Timestamp"))
    if ts is None or abs(now_sec() - ts) > trigger.replayWindowSec:
        return HttpReply(401, "timestamp_out_of_window")

    # 3. 速率防刷与熔断器快速拒绝（在创建会话和调用模型之前就拦住异常洪水）
    if not rate_guard.allow(trigger.triggerId, trigger.rateGuard):
        return HttpReply(429, "rate_limited_or_circuit_open")

    # 4. 持久化幂等键去重（利用数据库原子 INSERT IGNORE / ON CONFLICT DO NOTHING）
    dedupe_key = f"{trigger.triggerId}:{extract_key(trigger.idempotencyKeyExpr, headers, raw_body)}"
    if not dedupe_store.try_acquire(dedupe_key, ttl_sec=trigger.dedupeTtlSec):
        return HttpReply(200, "duplicate_ignored")  # 返回 200，避免上游平台无限重投

    # 5. 异步入队并立即确认 202（严禁在 HTTP 回调连接里同步跑完整个 Agent）
    payload = parse_and_redact(raw_body)
    event_queue.enqueue(trigger.triggerId, dedupe_key, payload, taint=["saw_untrusted"], unattended=True)
    return HttpReply(202, "accepted")
```

- **文件监听（File Watch）**：必须过滤 `.git`、构建产物以及编辑器临时交换文件（`*.swp`），并用 `debounceMs`（默认 `500ms`）合并连续保存事件。同时要做好**自触发回环防护**：忽略智能体自己写锁窗口内或打了自身标签的路径，避免它“自己改文件 → 触发自己 → 再改文件”。
- **队列消费（Queue Consumer）**：先持久化处理意图再确认消费（`ack`）；连续失败达到阈值后自动转入死信队列（`dead_letter`，专门暂存反复失败消息的隔离队列）并告警，绝不无限死循环重投。
- **污点与无人值守强制生效**：所有外部事件载荷默认携带 `taint = ["saw_untrusted"]` 且 `unattended = true`（`ask → deny`），高权限操作只能通过独立审批队列交给人工裁决。

### 3.4 持久化可恢复的长时工作流（Durable Resumable Workflows）

```ts
export type WorkflowState =
  | "pending"
  | "running"
  | "waiting_signal"               // 等待人工审批、Webhook 回调或定时器唤醒
  | "completed"
  | "failed"
  | "cancelled"
  | "dead_letter";

// 注：WorkflowStepRecord、WorkflowInstance 属工作流子系统自有结构，落盘/传输时映射为 snake_case
export interface WorkflowStepRecord {
  stepKey: string;                 // 稳定确定性键，如 "fetch_pr#1"
  idempotencyKey: string;          // "${workflowId}:${stepKey}"
  status: "pending" | "running" | "completed" | "failed" | "unknown_outcome";
  attempt: number;
  sideEffect: boolean;             // 为 true 时表示会修改外部/真实状态，崩溃重启禁盲目重放
  inputHash: string;
  outputRef?: string;              // 结果落盘路径或 JSON 摘要引用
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
  nextWakeAt?: number;             // waiting_signal 状态的超时或定时唤醒时间
  createdAt: number;
  updatedAt: number;
}
```

**崩溃恢复与超时接管状态机**：

1. **心跳与租约接管**：活跃 Worker 每隔 `leaseDuration / 3` 续约一次（默认租约 **`60s`**，每 **`20s`** 发一次心跳）。扫表器发现 `state == "running" && leaseExpiresAt < now` 时，执行原子比较并交换（CAS，即只有当前状态仍符合预期时才更新）接管：`ownerWorkerId = me`、`fencingToken += 1`、`leaseExpiresAt = now + leaseDuration`。旧 Worker 如果复活后试图回写，存储层会因为 `fencingToken` 对不上直接拒绝。
2. **断点续跑与部分批次对账**：
   - 先核对 `requirementVersion`：如果用户在停机期间修改或撤销了需求，暂停并重新评估受影响的步骤，不盲目续跑旧计划。
   - 跳过 `status == "completed"` 的步骤，直接从持久化的 `outputRef` 读取它的结果。
   - 若某步停在 `status == "running"` 且 `sideEffect == false`（无副作用）：安全递增 `attempt` 后重跑。
   - 若某步停在 `status == "running"` 且 `sideEffect == true`（有副作用）：标记为 `unknown_outcome`（结果未知）。只有当目标服务具备覆盖该 `idempotencyKey` 的端到端幂等保证，或者经只读查询核实确实尚未执行时，才允许重试；否则进入 `waiting_signal` 等待人工对账或授权。
   - 批量操作（例如给 10 位用户发送报告）必须拆分成子项分别记录状态，恢复时只补跑未成功的那几项。

### 3.5 静默时段（Quiet Hours）与速率/预算防刷护栏

```ts
// 对齐 run-config.schema.json 中的 quiet_hours 字段名（snake_case）
export interface QuietHoursPolicy {
  enabled: boolean;
  timezone: string;                // 如 "Asia/Shanghai"
  start_local_time: string;        // "23:00"
  end_local_time: string;          // "07:00"（支持跨午夜）
  behavior: "run_silently_digest" | "pause_execution"; // 默认 "run_silently_digest"
  allow_urgent_severities: Array<"critical" | "security_alert">; // 紧急告警可穿透静默
}

export interface RateGuardConfig {
  cooldownMs: number;              // 同源最小触发间隔，如 60_000 (1 分钟)
  maxRunsPerHour: number;          // 滑动窗口上限，如 10 次/小时
  maxDailyTokens: number;          // 每日 Token 硬上限
  maxDailyCostUsd: number;         // 每日成本硬上限
  circuitBreaker: {
    failureThreshold: number;      // 连续失败 N 次后开路熔断，默认 3
    openDurationMs: number;        // 熔断冷却时长，默认 15 * 60_000 (15 分钟)
    halfOpenMaxProbes: number;     // 半开试探次数，默认 1
  };
}
```

**静默时段分流逻辑**：

- 推荐默认使用 `run_silently_digest`：夜间照常执行巡检、备份、总结、测试，并把完整报告写入 `digest_queue`（汇总队列）；不属于 `allow_urgent_severities` 的通知全部静默挂起，等次日 `end_local_time` 合并为一条晨间摘要统一推送（对接 [13 渠道与人机协作](./13-channels-hitl-and-ux-streaming.md)）。

**熔断器（Circuit Breaker，像家里的漏电保护开关，连续出错时自动断电保护）三态流转**：

```text
closed（正常放行）
   │
   │ 连续失败达 failureThreshold（默认 3 次）
   ▼
open（熔断拒绝 + 发一次告警）
   │
   │ 冷却满 openDurationMs（默认 15 分钟）
   ▼
half_open（半开试探：仅放行 halfOpenMaxProbes = 1 次）
   ├──► 成功 ──► 回到 closed
   └──► 失败 ──► 退回 open，重新冷却
```

### 3.6 持久化任务图（Task Graph）与等待策略（适用等级：Production）

> **术语大白话**：当一个大任务下面拆出好几个后台小任务、小任务里又挂着孙任务时，光靠一张扁平列表很快就会乱套。**持久化任务图**就是把谁生了谁、谁等谁画成一棵存在数据库里的“家族树”——不管服务重启还是用户点取消，都能顺着树干把整支任务收拾得干干净净。

举个日常例子：发布前的主任务同时派出了“跑单元测试”“做安全扫描”“打包前端”3 个子任务，其中“跑单元测试”又拆出 2 个分片。采用 **`fail_fast`（快速失败）**策略时，一旦安全扫描发现致命漏洞失败，主任务立刻从最底层的孙任务开始逐层向上中止（**自底向上中止**），不用白等打包前端跑完；而做调研对比时则用 **`all_settled`（全员落定）**，等 3 个子任务不管成败全部收尾后再统一汇总。

**核心契约（成本归集联动 [08 §3.9](./08-multi-agent-orchestration.md#39-子代理用量归集到父会话适用等级standard--production) 与 [14 评测与运维](./14-evals-observability-and-production-ops.md)）**：

1. **任务所有权树（Ownership Tree）**：每个任务节点记录 `task_id`、`parent_task_id`、`root_task_id` 与 `children[]`；所有节点状态持久化，重启后可重建完整树形结构，杜绝孤儿后台任务。
2. **三种等待策略（Wait Policies）**：
   - **`all_settled`**：等待全部子节点进入终态（不管成功还是失败），收集全部结果后唤醒父节点汇总；
   - **`fail_fast`**：只要任一子节点失败，立刻触发其余活跃兄弟节点的自底向上中止，并快速向父节点报告失败；
   - **`any`**：只要任一子节点率先成功（常用于多路竞争探测或备选方案），立即取消其余仍在运行的子节点并返回首个成功结果。
3. **自底向上中止（Bottom-Up Abort）**：取消某个节点时，先向它最底层的叶子子节点发出中止信号并等待排空清理（回收句柄/释放沙箱/汇总已耗用量），逐层确认终态后再中止父节点，确保不会留下“爹已经停了、孙子还在偷偷扣费改文件”的孤儿进程。
4. **观测任务图（`watch_task_graph`）**：提供按 `root_task_id` 订阅任务图结构与状态变更的只读流接口（复用按 `seq` 增量推送语义），供控制台界面和监控告警实时查看整棵树的进度、阻塞点和累计成本。

```ts
// 注：TaskGraphNode 属持久化任务调度子系统自有结构，落盘/传输时映射为 snake_case
export interface TaskGraphNode {
  task_id: string;
  parent_task_id: string | null;
  root_task_id: string;
  wait_policy: "all_settled" | "fail_fast" | "any";
  status: JobStatus;
  child_task_ids: string[];
  fencing_token: number;
  updated_at: number;
}
```

---

## 4. 正反例对比

### 反例 1：同步阻塞跑长任务 + 模型循环 `sleep` 查状态

```python
# 错误做法：前台 HTTP 网关 60s 直接 504 断开；或者模型靠轮询烧完 20 轮预算
def bad_run_long_task(cmd):
    return run_shell(cmd, timeout=600)  # 独占会话锁阻塞 10 分钟

# 模型行为反例：
# Turn 3: run_shell("sleep 30 && cat job.log")
# Turn 4: run_shell("sleep 30 && cat job.log") ... 直至耗尽 max_turns
```

### 正例 1：立即返回句柄 + 收件箱持久送达后才清理

```python
# 正确做法：前台秒回句柄，后台完成后原子投递 WakeNotification 并响铃唤醒
handle = spawn_background(kind="shell", cmd="npm test", parent_session_id=sid)
# 回执明确禁止轮询："Started job_123. Do NOT poll or sleep; await wake_notification."
# Worker 结束时调用 finalize_job()：校验 fencingToken -> 入队 SessionInbox -> 响铃 -> 释放内存
```

### 反例 2：无验签 Webhook + 无幂等去重 + 无防重入 Cron

```python
# 错误做法：任何人都能 POST 触发无人值守 Agent；平台重投一次就建两次工单、发两次邮件
@app.post("/webhook/repo")
def bad_hook(req):
    agent.run_sync(f"处理该事件：{req.json}")  # 未验签、未去重、同步阻塞、无污点标记
```

### 正例 2：HMAC 验真 + 持久幂等键 + 异步 `202` + `Unattended` 故障闭锁

```python
# 正确做法：详见 3.3 handle_webhook_event()
# 1. 恒定时间校验 raw_body HMAC 与时间戳窗口
# 2. 速率防刷与熔断器预检
# 3. 原子 dedupe_store.try_acquire() 去重（重复投递返回 200）
# 4. 异步入队，标记 taint=["saw_untrusted"] + unattended=True（未显式允许的 ask 自动变 deny）-> 立即返回 202
```

### 反例 3：内存 `setInterval` 跑 Cron 且忽略时区与漏跑

```python
# 错误做法：服务重启全丢；跨夏令时双跑；宕机后瞬间补跑 100 次打爆限流；无预算封顶
schedule_every(minutes=5, fn=lambda: agent.run("巡检线上日志并通知用户"))
```

### 正例 3：持久 CronSchedule + IANA 时区 + 重入锁 + 有界补偿 + 静默时段

```text
正确做法：
- timezone="Asia/Shanghai", overlapPolicy="skip", misfirePolicy="run_once"
- dryRunVerified=true（先通过已知答案样例验收才允许上线）
- quiet_hours: 23:00–07:00 run_silently_digest（仅 critical/security_alert 穿透）
- rateGuard: 连续失败 3 次自动熔断开路 15 分钟 + 每日 Token/成本硬封顶
```

---

## 5. 分步施工指南

1. **定义持久化表结构（Schema）**：新增 `background_jobs`、`cron_schedules`、`trigger_configs`、`dedupe_keys`、`workflow_instances`、`workflow_steps`、`digest_queue`、`circuit_breakers` 表，均带上 `fencing_token` 与 `lease_expires_at` 列。
2. **实现 `BackgroundJobManager`**：支持 `spawn_background`、前台超时自动转后台、磁盘日志落盘（上限 `10 MiB` / 保留 24h）、先写入 `SessionInbox` 再驱逐内存记录的 `finalize_job`，以及基于 `descendants` 的子树级联取消。
3. **接入无人值守权限模式**：在 [04 工具与权限](./04-tools-permissions-and-security.md) 中确保 `unattended = true` 时，未命中显式 `allow` 的 `ask` 自动转 `deny`，且无法覆盖任何 `deny`。
4. **实现 `CronScheduler`**：集成 IANA 时区解析（含夏令时边界处理）、`(scheduleId, scheduledAtUtc)` 防重入锁、`overlapPolicy` 与 `misfirePolicy`，以及 `dryRunVerified` 上线闸门。
5. **实现 `TriggerGateway`**：按第 3.3 节实现 Webhook 的 HMAC 验真、防重放、幂等去重与 `202` 异步入队；实现带防抖和自触发回环防护的 `file_watch`；统一打上 `saw_untrusted` 污点标记。
6. **实现 `DurableWorkflowEngine`**：按第 3.4 节实现步骤检查点、心跳续约、CAS 租约接管（`fencingToken++`）、崩溃恢复与 `unknown_outcome` 对账保护。
7. **实现 `QuietHoursRouter` 与 `RateGuard`**：支持夜间静默写入 `digest_queue`、紧急级别穿透、滑动窗口限流、每日预算封顶以及三态熔断器。
8. **执行门禁测试**：覆盖并发失租、夏令时切换、Webhook 重投、服务重启续跑、夜间静默与熔断开路，记录全部实测输出。

---

## 6. 硬性验收门禁

- [ ] **非阻塞与不丢通知**：启动 2s 模拟后台任务，`spawn_background` 必须在 **`< 100ms`** 内返回句柄；任务结束时必须先验证 `SessionInbox` 已存在 `WakeNotification`，之后才允许移除内存注册表记录。
- [ ] **级联取消与迟到回执隔离**：取消父会话时，其子会话名下所有 `queued/running` 任务在宽限 **`5s`** 内进入 `cancelled`；模拟旧 Worker 在取消后回调 `finalize_job`，仅归档审计，**不得**向收件箱投递唤醒执行。
- [ ] **Fencing Token 脑裂拦截**：Worker A 失租、Worker B 以 `fencingToken=2` 接管后，Worker A 用 `fencingToken=1` 提交结果或进度必须被存储层拒绝。
- [ ] **Cron 防重入、DST 与漏跑**：模拟上轮未结束触发下轮，`overlapPolicy="skip"` 跳过并发；模拟停机错过 10 次触发点，`misfirePolicy="run_once"` 重启后仅补跑 **1** 次；模拟 DST 秋季拨慢的重复时刻仅触发 **1** 次；`dryRunVerified=false` 的 Schedule 拒绝启动。
- [ ] **Webhook 安全与幂等**：错误签名或过期时间戳返回 **`401`** 且入队数为 **`0`**；相同 `idempotencyKey` 连续投递 3 次，仅入队 **`1`** 次且后两次返回 **`200 duplicate_ignored`**。
- [ ] **长工作流重启续跑不重放副作用**：4 步工作流（步骤 2 为 `sideEffect=true`）在步骤 2 完成、步骤 3 运行中模拟崩溃并重启：恢复后步骤 1、2 执行次数均为 **`1`**，从步骤 3 继续；若崩溃发生在步骤 2 `running` 尚未落盘完成时，恢复后必须进入 `unknown_outcome`，而非盲目重跑。
- [ ] **静默时段与无人值守权限**：在 `23:00–07:00` 触发 `info` 级别任务，任务正常执行但实时通知数为 **`0`**，`digest_queue` 条数为 **`1`**；`critical` 级别任务实时穿透发送；无人值守任务调用需审批工具时返回 `deny`。
- [ ] **速率限制与熔断器**：连续失败 **3** 次后熔断器转 `open`，后续触发被拒且模型调用次数为 **`0`**；冷却期后放行 **`1`** 次半开探测；达到 `maxDailyTokens` 后硬阻断当日所有非紧急自动运行。

---

## 7. 反借口表

| 常见偷懒借口 | 强制规则与原因 |
|---|---|
| “后台任务直接开个线程跑完回调就行，不用写 DB” | **严禁**。进程一重启，所有句柄、进度和完成通知全丢，且无法防双执行与级联取消。必须持久化 `JobHandle`，并在通知送达 `SessionInbox` 后才清理内存。 |
| “Cron 没写时区就默认服务器本地时间吧” | **严禁**。容器部署常为 UTC，本地开发常为 `+08:00`，隐式时区必然导致早 8 点变下午 4 点或夏令时双跑。必须显式绑定 IANA 时区。 |
| “Webhook 是内部工具，先跳过 HMAC 验签和去重，功能跑通再加” | **严禁**。未验签入口等于公开无鉴权的远程触发入口（甚至可能被利用执行任意操作），上游重试必然制造重复副作用。验签、重放窗口和幂等键是启用前提。 |
| “工作流重启了，大不了从第 1 步重跑一遍” | **严禁**。带有写入或外发副作用的步骤重跑会造成真实资金或外部通信事故。必须按 `WorkflowStepRecord` 断点续跑，并对 `unknown_outcome` 停机对账。 |
| “定时任务没法弹窗审批，干脆全部自动 `allow`” | **严禁**。无人值守场景必须启用故障闭锁（`Permission.Unattended`：未命中显式 `allow` 的 `ask` 自动变 `deny`）。 |
| “加预算和熔断器太啰嗦，测试环境先不写” | **严禁**。文件监听回环或外部故障风暴可以在 10 分钟内刷光一整月模型预算。速率防刷、日预算封顶与熔断器是自动化任务的出厂必选项。 |

---

## 8. 上层扩展接口

- **`JobExecutorRegistry.register(kind, executor)`**：接入容器编排任务、云端沙箱、外部持续集成/持续交付（CI/CD）流水线或 MCP（模型上下文协议）长任务执行器，统一沿用 `fencingToken`、落盘日志与 `finalize_job` 契约。
- **`TriggerAdapterRegistry.register(source, adapter)`**：插拔式新增代码托管平台发布事件、即时通讯平台事件、分布式或托管消息队列、IMAP 邮件监控，或数据库变更数据捕获（CDC，监听数据库增删改日志的机制）触发器，复用统一的签名、去重、污点标记与熔断网关。
- **`RoutineValidatorHook`**：落实“先验证再定时”原则，业务层注册已知样例断言，只有 `dryRunVerified == true` 才允许激活生产 Cron。
- **`DigestFormatter & NotificationSink`**：将静默时段积压的 `digest_queue` 格式化为晨间汇总消息，对接 [13 渠道与人机协作](./13-channels-hitl-and-ux-streaming.md) 投递至邮件、即时通讯或桌面通知。
- **`BudgetAndAlertObserver`**：将熔断器状态变更、漏跑告警与日预算逼近阈值事件推送给 [14 评测与运维](./14-evals-observability-and-production-ops.md) 的监控面板。
