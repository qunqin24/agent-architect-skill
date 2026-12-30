# 08. 多 Agent 编排与独立审查（Multi-Agent Orchestration）

> **模块定位**：在严格遵守“默认单 Agent”的前提下，规范按需拆分的隔离 Subagent、Manager-Worker 编排、干净上下文 Reviewer、Git Worktree 并行写入、结构化 Handoff 契约与全局预算护栏。  
> **前置依赖**：[01 数据模型与持久化](./01-data-model-and-storage.md)、[02 Agent 主循环](./02-agent-loop-and-control-flow.md)、[04 工具与权限](./04-tools-permissions-and-security.md)。  
> **对齐契约**：[`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)、[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)。  
> **关联模块**：[03 上下文与压缩](./03-context-and-compaction.md)、[10 检查点与分叉](./10-checkpoints-undo-and-branching.md)、[12 后台任务](./12-background-tasks-routines-and-triggers.md)。

---

## 1. 解决的核心问题

盲目把任务拆成“一群自由对话的角色 Agent”是生产中最昂贵、最脆弱的反模式之一；但在以下四类真实场景下，纯单 Agent 又会撞上天花板：

1. **只读探索污染主上下文**：为了回答一个定位问题翻阅 30 个文件、跑数次搜索，主窗口迅速塞满中间噪音，导致后续编码和推理严重退化。
2. **自我审查存在确认偏差**：模型不擅长审查自己的输出（长任务中出现提前收工、自我偏袒、压缩后目标漂移），用同一段历史上下文问“你确定没 Bug 吗”几乎总得到肯定答复。
3. **跨模块可并行任务耗时过长**：同时排查多个独立问题、或对互不重叠的模块做迁移改写时，串行耗时翻倍；但如果直接并行写入同一工作区，又会相互覆盖制造烂摊子。
4. **递归套娃与预算失控**：缺少深度上限、全局预算分摊和过期回复过滤时，子 Agent 相互派发任务或反复打回审查，瞬间烧光 Token 额度且无人收敛。

**何时必须读本模块**：单 Agent 在只读探索、独立审查或隔离并行写入场景确已不足，需要以“子 Agent 工具”形态扩展内核时。

**不适用场景**：普通单文件/小范围编码、问答或需要共享大量隐式设计上下文的强耦合写入任务——**默认保持单 Agent**。

---

## 2. 为什么这么设计

### 2.1 默认单 Agent + 严格触发阈值（Cognition 实战教训）
- **一线工程依据**：
  - **Cognition**（Walden Yan @walden_yan）指出核心根因：**共享消息不等于共享上下文**——每次行动都隐含风格、边界条件和架构取舍决策，多个 Agent 并行写入同一目标极易互相冲突。他们 2026 年总结的有效模式是：**写入保持单线程**，其他 Agent 只负责补充分析、提建议和审查；更大任务用“管理者拆分、子任务执行、管理者汇总”，而非让一群 Agent 自由协商。
  - **Dex Horthy** 强调：用确定性工作流调度小型 Agent 循环，优于让多个 Agent 互相交接。
  - **Peter Steinberger** 提醒：自由交接容易丢失前序推理内容，降低后续模型的输出质量。
  - **弱模型路由陷阱**：Cognition 还发现，让弱模型做主 Agent、遇难题再请教强模型往往效果不好，因为弱模型常常不知道自己何时该求助；完整复制上下文给强模型更有效，但效果上限仍取决于主模型。
- **何时值得拆（Lance Martin & Thariq / Claude Code 经验）**：
  1. 可并行的只读检索；
  2. 分别检查不同问题的代码审查；
  3. 需要大量中间过程但只返回简短结论的探索；
  4. 长任务中出现提前收工、自我偏袒或压缩后目标漂移；
  5. 独立可分的迁移类写入——**但必须放进各自的 Git Worktree，由审查者检查后再合并**。普通编码任务不需要一组审查员。

### 2.2 干净上下文独立审查器（Clean-Context Reviewer）
- **一线与源码依据**：
  - **Devin 审查 Agent**（Walden Yan）与编码 Agent **事先不共享上下文**，实测每个 PR 平均能找到 **2 个 Bug，其中约 58% 是严重问题**；关键设计在于：审查结果交回掌握用户需求的编码 Agent 筛选采纳，防止双方陷入无限来回修改或偏离需求范围。
  - **Codex Guardian**（`core/src/guardian/review_session.rs`）用独立的 `GuardianRootSnapshot`、`ReviewDeadline`、`ReviewContextPolicy`、`authorization_version` 与 `review_context_revision` 运行只读审查子会话，**禁止沿用父会话被污染的对话草稿**，且审查请求绑定被审查操作与环境快照。

### 2.3 从最终验收倒推拆分与同源证据去重
- **一线 Skill 实践依据**（`muratcankoylan/multi-agent-patterns` 与 `keli-wen/agentic-harness-patterns-skill`）：
  - 拆分前先**从最终验收标准倒推依赖图**，并**冻结共享契约与测试样例**。
  - 交接契约必须携带 `task_id`、`version`、`attempt`、读写范围、返回 Schema 和停止条件；**忽略过期版本回复**。
  - **合并同源报告**：多个子 Agent 若引用同一份上游文件/搜索结果，不能当成“多方独立印证”。
  - **为集成与验证预留预算**：绝不能把 100% Token 预算全分给 Worker。
  - **分叉深度限制**：`keli-wen` 指出分叉只允许一层（为共享提示词缓存，子 Agent 可保留分叉工具定义，但运行时拦截再次分叉）；OpenCode v2（`subagent-depth.ts`）默认限制 **`subagent_depth = 2`**。

### 2.4 异步派发防阻塞、防轮询与权限不升级
- **源码依据**：
  - **OpenCode v2**（`tool/plugin/subagent.ts`）：子 Agent 本质是**同一套单循环内核的新 `session_id` + 独立上下文 + 收窄权限**。调用立即返回 `{ sessionID, status: "running" }` 并附**禁轮询提示**，完成后向父会话 `inbox` 投递 `<background-result kind="subagent">`。禁止 `primary` 模式作为子 Agent，且不继承 `variant === "persistent"` 推理设置。
  - **Cline SDK**（`team-session-coordinator.ts`）：协调者追踪 `activeTeamRunIds` 与 `pendingTeamRunUpdates`，通过标准生命周期事件（`run_queued / started / progress / completed / failed / cancelled / interrupted` + heartbeat）汇聚结果。
  - **Codex**（`multi_agents.rs`）：暴露清晰的协调原语（`spawn_agent / send_message / wait_agent / interrupt_agent / stop_agent`）。
  - **安全底线**：子 Agent 权限**只能收窄、不得高于父 Agent**；读取不可信公开网页的子 Agent **剥夺高权限写/外发工具**（切断注入三连）。

---

## 3. 最优实现方案

### 3.1 决策矩阵：单 Agent vs 只读 Subagent vs Worktree Worker vs Reviewer

| 场景特征 | 推荐模式 | 上下文共享策略 | 工作区隔离 | 并发策略 |
| --- | --- | --- | --- | --- |
| 单文件修改、强耦合实现、普通 Bugfix | **单 Agent**（默认） | 完整会话 | 主工作区 | 串行 |
| 大范围搜索、读 10+ 文件提炼结论 | **只读 Subagent** | 全新独立上下文 + 仅传任务与约束 | 共享只读视图 | 可并行（≤ 3–5） |
| 独立模块重构/迁移且共享契约已冻结 | **Worktree Worker** | 独立上下文 + 冻结契约与测试路径 | 独立 Git Worktree + 分支 | 可并行，**单写者/分支** |
| PR/阶段产物质量与安全验收 | **Clean-Context Reviewer** | **禁止传执行者推理过程**，仅传需求/diff/产物 | 只读快照 | 独立执行，设轮次上限 |
| 侧线程探讨后将结论交回主会话 | **Handoff**（如 `/btw`） | 仅打包侧线程新建问题为 `synthetic` 消息 | 无写入 | 需 **`explicit_only`** 审批 |

### 3.2 核心数据结构与结构化 Handoff / A2A 契约

```ts
export interface SubagentTaskContract {
  taskId: string;
  parentSessionId: string;
  contractVersion: number;            // 契约/需求版本，过期回执据此丢弃
  attempt: number;                    // 从 1 开始递增
  role: "explorer" | "worker" | "reviewer";
  objective: string;                  // 单一明确目标
  constraints: string[];              // 硬约束（只读、禁改接口、风格约定等）
  inputArtifacts: Array<{ ref: string; description: string; digest?: string }>;
  allowedScope: {
    readPaths: string[];
    writePaths: string[];             // explorer/reviewer 必须为空数组 []
    allowNetwork: boolean;            // 涉及私有数据时默认 false
    maxRiskLevel: "read" | "write";   // 严禁子 Agent 越权获取 destructive/external
  };
  acceptanceCriteria: string[];       // 可验证的完成条件
  returnSchema: Record<string, unknown>; // 期望返回的结构化 JSON Schema
  budget: {
    maxTurns: number;                 // 默认 12–15
    maxTotalTokens: number;           // 从父预算池中扣减预留
    timeoutMs: number;
  };
  depth: number;                      // root=0，每次派生 +1；> maxSubagentDepth 拒绝
}

export interface SubagentResultEnvelope {
  taskId: string;
  childSessionId: string;
  contractVersion: number;
  attempt: number;
  status: "completed" | "failed" | "budget_exceeded" | "cancelled" | "stale_ignored";
  summary: string;                    // 精简自包含结论，严禁粘贴大段中间日志
  evidenceRefs: Array<{ ref: string; sourceId: string; claim: string }>; // sourceId 用于同源去重
  artifactsCreated: Array<{ ref: string; path?: string; branch?: string }>;
  structuredOutput?: Record<string, unknown>;
  usage: { totalTokens: number; costUsd: number; turns: number };
}

export interface WorktreeLease {
  leaseId: string;
  taskId: string;
  sourceRepoDir: string;              // 经 realpath 规范化
  worktreeDir: string;                // 独立路径，绝不覆盖主工作区
  branch: string;                     // e.g. "agent/<taskId>-a<attempt>"
  baseCommit: string;
  status: "active" | "ready_to_merge" | "conflict" | "cleaned";
}
```

### 3.3 编排状态机与预算分摊算法

```text
                    [Parent Manager]
                           |
      1. 冻结共享契约 & 依赖图 & 预留集成预算(>=25%)
                           |
        +------------------+------------------+
        |                  |                  |
   spawn(explorer)    spawn(worker)    spawn(reviewer)
   (depth+1, RO)      (depth+1, WT)    (depth+1, Clean RO)
        |                  |                  |
   async return        async return      async return
   {sessionID,        {sessionID,        {sessionID,
    status:"running"}  status:"running"}  status:"running"}
        |                  |                  |
   <background-result> 经 inbox 投递（校验 contractVersion + attempt）
        |                  |                  |
        +-------> 2. 管理器汇总 + 同源证据去重 <-------+
                           |
                  3. 按序合并 Worktree 分支
                  （冲突交回单一整合者，禁多写者互修）
                           |
                  4. Reviewer 独立验收（最多 N 轮）
                           |
                  5. 清理 Worktree & 回收子会话句柄
```

**全局预算分摊与防循环互调（Anti-Loop Caps）规则**：

```ts
// 1. 预算池扣减：父会话为最终整合与验证硬性预留 >= 25% 预算
const INTEGRATION_RESERVE_RATIO = 0.25;
function allocateChildBudget(parent: BudgetLedger, requestedTokens: number): number {
  const usable = parent.remainingTokens - Math.ceil(parent.totalLimit * INTEGRATION_RESERVE_RATIO);
  if (usable <= 0) throw new BudgetError("parent_reserve_exhausted");
  const granted = Math.min(requestedTokens, usable);
  parent.reservedForChildren += granted; // 原子预占，子结束时按实耗退回差额
  return granted;
}

// 2. 防循环互调与递归深度守卫（在 spawn_subagent 入口硬执行）
function guardSpawn(parent: SessionCtx, req: SubagentTaskContract, config: OrchestrationConfig) {
  if (req.depth > config.maxSubagentDepth) { // 默认 maxSubagentDepth = 1 或 2（OpenCode 为 2）
    throw new PolicyError("max_subagent_depth_exceeded");
  }
  if (req.role === "primary") {
    throw new PolicyError("primary_agent_forbidden_as_child");
  }
  // 禁止环路互调：子 Agent 不得派发回自己祖先会话或其同角色重试环
  const callEdgeKey = `${parent.role}->${req.role}:${hash(normalize(req.objective))}`;
  if (parent.ancestorEdgeCounts.get(callEdgeKey, 0) >= config.maxSameEdgeSpawns) { // 默认 2
    throw new PolicyError("anti_loop_cap_exceeded");
  }
  // 权限单调收窄：子权限 = intersect(parent.effectivePermissions, req.allowedScope)
  assertPermissionSubset(req.allowedScope, parent.effectivePermissions);
}
```

### 3.4 干净上下文独立审查器（Clean-Context Reviewer）协议

- **构造规则**：启动全新的 `session_id`（`parentHistory` 传空数组 `[]`），系统提示词加载 [`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)。
- **输入白名单**：仅允许传入 ① 原始需求与硬约束；② 冻结的验收标准；③ 待审 `git diff` / 文件产物引用与自动测试输出。**严禁传入**执行者的思考过程、辩解文本、多次试错对话草稿。
- **审查收敛协议**：
  1. Reviewer 仅具备只读工具（`read` / `grep` / `diff`），**无写入、无外发权限**。
  2. Reviewer 必须输出结构化二元发现列表（含严重级、文件行号、具体复现依据、建议验证方式）。
  3. **由掌握完整用户需求的 Manager/Coder 筛选意见**（Devin 模式）：仅修复真实 Bug/契约违背，拒绝超出范围的重构建议。
  4. **审查轮次硬上限**：默认 `max_review_rounds = 2`（最多 3）；超过仍未收敛则升级给人工审批，**严禁无限“改→审→驳回→再改”**。

### 3.5 Git Worktree 隔离并行写入与合并流程

```text
function run_parallel_workers(manager, tasks[]):
  1. validate_disjoint_write_scopes(tasks)   // 若两任务声明重叠写路径，立即退回串行
  2. base_commit = git_rev_parse("HEAD")
  3. leases = []
     for task in tasks:
       repo = realpath(task.source_repo_dir) // 防符号链接越界（OpenCode worktree/git.ts）
       wt_dir = join(worktree_root, task.task_id)
       branch = "agent/" + task.task_id + "-a" + task.attempt
       git("worktree add -b " + branch + " " + wt_dir + " " + base_commit)
       leases.append({ task, wt_dir, branch, base_commit })
  4. results = spawn_and_wait_all(leases)    // 各 Worker 仅在自身 wt_dir 写入；取消父会话时级联取消全部子任务
  5. for r in results:
       if r.contract_version != manager.current_version:
         log_audit("stale_result_ignored", r)
         continue
       if r.status != "completed":
         mark_failed_and_collect_diff(r)
         continue
       // 由单一整合者（Manager）逐分支合并，绝不并发 merge
       merge_res = git_merge_no_ff(r.branch)
       if merge_res.has_conflict:
         // 策略：保留冲突分支供单线程整合者或人工解决，绝不强行 --theirs 覆盖
         mark_conflict(r.branch, merge_res.files)
         git_merge_abort()
  6. cleanup_worktrees(only_merged_or_aborted_leases) // 确认通知父会话后再回收资源
```

### 3.6 Handoff（侧线程交接）最小契约
参照 OpenCode v2 `tool/plugin/handoff.ts`：
- 仅在明确的侧线程（side thread）允许触发，且绑定 **`explicit_only` 权限审批**（宽泛 `"*" -> allow` 不能自动放行）。
- 只打包侧线程创建**之后**的用户问题与自包含结论（剔除从父会话复制的历史），以 `synthetic` 消息、`delivery: "queue"` 投递至主会话 `inbox`，由主会话在安全边界消费。

---

## 4. 正反例对比

| 维度 | ❌ 反例（易崩溃/失控的多 Agent） | ✅ 正例（受控、确定性的编排） |
| --- | --- | --- |
| **并发写入** | 3 个 Agent 共享同一目录同时编辑 `src/app.ts` 与 `package.json` | 默认单线程写；确需并行写入时先冻结契约 + 各开独立 Git Worktree + 单整合者逐个合并 |
| **审查上下文** | 把执行者 40 轮思考和辩解全复制给同一个会话说“请自我审查” | 用全新独立上下文启动只读 Reviewer（[`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)），仅给需求、diff 与测试证据 |
| **结果回收** | 子 Agent 返回 20KB 搜索过程全文塞回父上下文，父循环用 `sleep` 轮询 | 异步返回 `{ sessionID, status: "running" }` + 禁轮询；结束通过 `inbox` 投递精简结构化摘要与 `artifact_ref` |
| **权限与预算** | 子 Agent 继承最高权限、无深度限制、无预算预留，嵌套爆账单 | `depth <= maxSubagentDepth`、权限单调收窄、父会话硬预留 ≥25% 集成预算、同边防循环上限 |
| **版本治理** | 用户中途改需求后，旧版本 Worker 迟到结果直接合并覆盖新代码 | 回收时强制核对 `contractVersion` 与 `attempt`，过期回复标 `stale_ignored` 仅入审计 |

```ts
// ❌ 反例：同步阻塞轮询 + 无契约版本 + 无权限收窄
const child = spawnAgent({ prompt: "帮我查一下并直接改好" });
while (child.status === "running") { await sleep(2000); } // 浪费轮次与超时
mergeBlindly(child.output);

// ✅ 正例：异步派发 + 结构化契约 + 版本校核 + 收窄权限
guardSpawn(parent, contract, config);
const receipt = await orchestrator.dispatch(contract); // 立即返回 { childSessionId, status: "running" }
// 父会话收到 <background-result> 事件后校验：
if (result.contractVersion !== parent.currentContractVersion) {
  eventLog.append("stale_subagent_result_ignored", result);
  return;
}
const deduped = deduplicateBySourceId(result.evidenceRefs);
```

---

## 5. 分步施工指南

1. **定义契约与深限配置**：落地 `SubagentTaskContract`、`SubagentResultEnvelope`、`WorktreeLease`；在 [`../assets/run-config.schema.json`](../assets/run-config.schema.json) 对应结构中加入 `max_subagent_depth`（默认 1–2）、`integration_reserve_ratio`（默认 0.25）、`max_review_rounds`（默认 2）。
2. **复用单循环内核实现 `SubagentRunner`**：用同一个 `AgentRunner` 实例驱动子 `session_id`，确保权限交集计算 `assertPermissionSubset` 与 `guardSpawn` 在派发前硬执行。
3. **接入异步 `inbox` 回调与级联取消**：`spawn_subagent` 立即返回 `running` 回执与禁轮询提醒；子结束/失败/超时写入父 `inbox`；父会话取消时级联终止子树下所有活跃子会话。
4. **实现 `Clean-Context Reviewer` 工具**：挂载 [`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)，强制空历史、只读权限、结构化问题列表与轮次硬上限。
5. **实现可选 `WorktreeManager`**：提供 `create / list / merge_no_ff / abort / remove`，执行 `realpath` 校验与写路径冲突预检。
6. **补充预算账本与同源去重**：原子预占/退回子预算；对汇总报告按 `sourceId` 去重后再提交给 Manager。

---

## 6. 硬性验收门禁

使用 [07 Mock-Model 验收测试套件](./07-acceptance-test-suite.md) 补充以下自动化用例，全部 `PASS` 方可启用多 Agent：

- [ ] **深度熔断**：配置 `max_subagent_depth = 2`，构造深度 3 派生请求 → 在启动前被 `max_subagent_depth_exceeded` 拦截，子会话数不增长。
- [ ] **权限单调收窄**：父 Agent 拥有 `read + write`，派发 `explorer` 请求 `write` 或 `external` → 被 `assertPermissionSubset` 拒绝或强制收窄为只读。
- [ ] **预算预留保护**：父剩余 10,000 tokens（总 20,000，预留 25%=5,000），子请求 8,000 → 实际最多批准 5,000；若已无可分配额则拒绝派发。
- [ ] **干净上下文验证**：审查子会话发出请求时，`messages` 中**绝不包含**执行者历史推理消息，仅含需求、diff 与测试输出。
- [ ] **过期回复丢弃**：派发 `contractVersion=1` 的 Worker，父升级到 `version=2` 后该 Worker 返回 → 结果标 `stale_ignored` 且未改动工作区或目标。
- [ ] **Worktree 隔离与冲突保护**：两个并行 Worker 写不同分支不相互干扰；人为制造冲突时触发 `merge_abort` 并保留分支待人工/单线程整合，绝不静默 `--theirs` 覆盖。
- [ ] **级联取消**：取消父会话时，全部子会话在规定宽限内收到中断信号并释放 Worktree 租约。
- [ ] **Handoff 显式审批**：全局 `"*" -> allow` 配置下调用 `handoff` 仍返回 `ask_user`（`explicit_only` 生效）。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制执行规则 |
| --- | --- |
| “做个产品经理/架构师/开发/测试四角色自由群聊更显得专业” | **禁止。** Cognition 实战已证自由协商与并行写入会因隐式上下文丢失制造大量冲突；默认单 Agent，确需拆分只用确定性 Manager-Worker。 |
| “直接把父会话全部消息原样传给 Reviewer 省事” | **禁止。** 同上下文审查会产生严重确认偏差；Reviewer 必须零历史草稿启动，只读需求与产物。 |
| “子 Agent 就用个 `while sleep` 等待它跑完就行” | **禁止。** 阻塞轮询既占死主循环又易触发超时；必须异步返回句柄并由 `inbox` 事件唤醒，同时写明禁轮询提示。 |
| “既然是同一个项目，让两个并行 Worker 直接写同一个目录吧” | **禁止。** 无隔离并行写入必然发生文件覆盖和竞态；必须先冻结契约并各自使用独立 Git Worktree，或直接退回串行。 |
| “把 100% 剩余 Token 都给子 Agent，不够再说” | **禁止。** 必须为父会话的整合、冲突解决和最终审查硬性预留至少 25% 预算。 |
| “为了方便，子 Agent 直接复用父 Agent 全部权限” | **禁止。** 子 Agent 权限必须按角色最小化收窄；读不可信内容的子 Agent 严禁拥有写/外发权限。 |

---

## 8. 上层扩展接口

业务层可在不改动单循环内核的前提下，通过注册以下契约接入多 Agent 能力：

- **角色预设（`AgentRolePreset`）**：注册业务专用的 `explorer` / `worker` / `reviewer` 系统提示词、允许工具子集与默认预算。
- **自定义编排策略（`OrchestrationStrategy`）**：以确定性代码编排固定流水线（如“并行检索 → 单线程写作 → 独立审查 → 门禁测试”），仅在每节点调用内核。
- **冲突与升级处理器（`EscalationHandler`）**：当 Worktree 合并冲突或 Reviewer 超过 `max_review_rounds` 未收敛时，无缝接入 [13 多渠道与人机协作](./13-channels-hitl-and-ux-streaming.md) 发起人工裁决。
- **评测与预算审计**：每次派发与回收通过统一事件总线输出（关联 `parent_session_id` / `child_session_id` / `contract_version`），供 [14 评测与生产运维](./14-evals-observability-and-production-ops.md) 做端到端成本归因。
