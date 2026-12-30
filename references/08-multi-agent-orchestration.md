# 08. 多 Agent 编排与独立审查（Multi-Agent Orchestration）

> **模块定位**：在严格遵守“默认单 Agent”的前提下，规范按需拆分的隔离 Subagent（由主 Agent 派出去干单一小任务的独立小助手）、Manager-Worker（管理者拆任务与汇总、执行者各自干活）编排、干净上下文独立审查器（不看执行者草稿、只看需求与改动挑错的审查者）、Git Worktree（基于同一仓库再开一个独立文件夹和分支，让多任务互不干扰地改文件）并行写入、结构化交接契约（写清目标、范围和返回格式的任务单）与全局预算护栏。  
> **前置依赖**：[01 数据模型与持久化](./01-data-model-and-storage.md)、[02 Agent 主循环](./02-agent-loop-and-control-flow.md)、[04 工具与权限](./04-tools-permissions-and-security.md)。  
> **对齐契约**：[`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)、[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)。  
> **关联模块**：[03 上下文与压缩](./03-context-and-compaction.md)、[10 检查点与分叉](./10-checkpoints-undo-and-branching.md)、[12 后台任务](./12-background-tasks-routines-and-triggers.md)。

> **术语速览**（首次阅读本模块时可快速对照）：
> - **Token**：大模型计算文本长度和计费的基本单位，大致相当于一个英文词或 1–2 个汉字。
> - **Git Worktree（独立工作树）**：基于同一个 Git 代码仓库额外检出的独立文件夹和分支，用来让两个任务同时改代码而不覆盖彼此文件。
> - **确认偏差**：倾向于只找证据证明自己没错，因此让模型在原对话里自我审查时很难挑出自己的 Bug。
> - **轮询（Polling）**：每隔几秒主动去问一次“跑完了吗”。异步任务应禁止轮询，改成结束后自动发通知唤醒。
> - **diff**：代码改动前后的逐行对比视图。
> - **PR（Pull Request，合并请求）**：把某分支的改动提交给主分支审核合并的请求。

---

## 1. 解决的核心问题

盲目把任务拆成“一群自由聊天的角色 Agent”是生产中最烧钱、最脆弱的反模式之一；但在四类真实场景下，纯单 Agent 又确实会撞上天花板。

举个例子：某团队想加快开发速度，同时开了“前端 Agent、后端 Agent、测试 Agent”三个角色在同一个代码目录里自由沟通改文件。结果后端刚改完接口名，前端还在用旧名字写代码，测试直接把两个人的修改覆盖掉了；更糟的是三者互相“打回重做”陷入死循环，半小时烧光一整天的 Token 额度，最后产出一堆跑不通的代码。

反过来，如果坚持单 Agent 不拆，则会遇到这四个痛点：

1. **只读探索污染主上下文**：为了定位一个小问题翻阅 30 个文件、跑好几次搜索，主对话窗口瞬间塞满中间过程噪音，后面真正写代码时推理质量断崖式下降。
2. **自我审查存在确认偏差**：模型不擅长挑自己的毛病（长任务中容易提前收工、偏袒自己的实现、压缩后目标漂移）。在同一段聊天记录里问它“你确定没 Bug 吗”，它几乎总回答“没问题”。
3. **可并行独立任务耗时过长**：同时排查多个互不相关的问题，或给互不重叠的模块做迁移改写时，串行耗时翻倍；可要是直接让多个 Agent 并行写同一目录，又会相互覆盖文件。
4. **递归套娃与预算失控**：没有深度上限、全局预算分摊和过期回复过滤时，子 Agent 会继续往下派生子 Agent，或把早已作废的旧任务结果覆盖回主分支，瞬间烧光额度且无法收敛。

**何时必须读本模块**：单 Agent 在只读探索、独立审查或隔离并行写入场景确已不足，需要以“子 Agent 工具”形态扩展内核时。

**不适用场景**：普通单文件/小范围编码、问答，或彼此强关联、依赖大量隐式设计上下文（没明写在文档里、但影响一致性的习惯与取舍）的写入任务——**默认保持单 Agent**。

---

## 2. 为什么这么设计

举个例子：高效的软件团队不是让十个人挤在一张桌子前同时改同一个 Word 文档，而是采用“项目经理 + 独立工作目录 + 第三方质检员”模式：调研员只负责查资料并交回一页简报（只读子 Agent）；真要并行改前端和后端两个独立模块，每人领一份独立文件夹和分支（Git Worktree），由项目经理逐个汇总合并；最后交给没参与编写的质检员（干净上下文审查器）冷眼挑错。

### 2.1 默认单 Agent + 严格触发阈值

- **共享消息不等于共享上下文**：每次写操作背后都隐含风格、边界条件和架构取舍。多个 Agent 并行修改同一目标极易互相打架。行之有效的原则是：**写入保持单线程**，其他 Agent 只负责补充分析、提建议和审查；更大的任务采用“管理者拆分、子任务执行、管理者汇总”，而非自由群聊协商。
- **确定性调度优于自由交接**：用确定性代码工作流调度小型 Agent 循环，远比让多个 Agent 彼此随意交接稳定；自由交接容易丢失前序推理细节，拉低后续输出质量。
- **弱模型路由陷阱**：让弱模型做主 Agent、遇到难题再请教强模型往往效果不好，因为弱模型常常判断不出自己什么时候该求助；完整复制上下文给强模型更有效，但效果上限仍取决于主模型。
- **值得拆分的五个场景**：
  1. 可并行的只读检索；
  2. 分别检查不同问题的代码审查；
  3. 需要大量中间过程、但只需返回简短结论的探索；
  4. 长任务中出现提前收工、自我偏袒或压缩后目标漂移；
  5. 独立可分的迁移类写入——**必须放进各自的 Git Worktree，由审查者检查后再合并**。普通编码任务不需要配一组审查员。

### 2.2 干净上下文独立审查器（Clean-Context Reviewer）

- **盲审更能抓出真 Bug**：让一个与编码 Agent **事先完全不共享上下文**的审查 Agent 去检查变更请求（PR），实测平均每个 PR 能找出 **2 个 Bug，其中约 58% 是严重问题**。
- **防止无限来回返工**：关键在于把审查结果交回掌握完整用户需求的编码 Agent 筛选采纳，只修真正违背契约或存在风险的问题，避免双方陷入无限修改或偏离需求范围。
- **独立快照与只读隔离**：审查会话应使用独立的起始状态快照、截止时间（deadline）、上下文策略、授权版本（`authorization_version`）和审查上下文版本号（`review_context_revision`）。这样审查期间不会被父会话的新变化干扰，**严禁沿用父会话被污染的对话草稿**，且审查请求必须绑定被审查操作与环境快照。

### 2.3 从最终验收倒推拆分与同源证据去重

- **先冻结契约再拆分**：拆分任务前先从最终验收标准倒推依赖图（哪一步必须等哪一步先完成），并**先把共用的接口格式与测试样例定死（冻结共享契约）**。
- **版本化交接与过期过滤**：交接契约必须携带 `task_id`、`version`、`attempt`、读写范围、返回 Schema 和停止条件；**忽略过期版本的迟到回复**。
- **合并同源报告**：如果多个子 Agent 引用的是同一份上游文件或同一条搜索结果，不能把它们误当成“多方独立印证”。
- **硬性预留集成预算**：绝不能把 100% Token 预算全分给执行者（Worker），必须留足用于汇总、冲突解决与验收的额度。
- **递归深度硬上限**：分叉通常只允许 1 层（为共享提示词缓存，子 Agent 可保留分叉工具定义，但运行时拦截再次分叉）；默认限制 **`subagent_depth = 2`**（即最多嵌套 2 层）。

### 2.4 异步派发防阻塞、防轮询与权限单调收窄

- **本质是同一套内核**：子 Agent 并不是另一套复杂框架，而是**同一套单循环内核的新 `session_id`（会话编号）+ 独立上下文 + 收窄后的权限**。
- **异步回执 + 禁轮询**：派发后立即返回 `{ sessionID, status: "running" }` 并附上**禁轮询提示**。子任务完成后会自动向父会话收件箱 `inbox` 投递 `<background-result kind="subagent">`。
- **禁止 `primary` 作为子 Agent**：`primary` 指直接面向用户的顶层主会话模式；子 Agent 不能冒充它，也不继承 `variant === "persistent"`（长期常驻型推理设置）。
- **标准生命周期事件**：协调者追踪活跃任务集合 `activeTeamRunIds` 与待处理更新 `pendingTeamRunUpdates`，统一发出 `run_queued / started / progress / completed / failed / cancelled / interrupted` 及 heartbeat（定期发送的“我还在运行”心跳信号）。
- **标准协调原语**：对外只暴露清晰的 5 个动作——`spawn_agent`（派发）、`send_message`（发消息）、`wait_agent`（等待回执）、`interrupt_agent`（打断）、`stop_agent`（停止）。
- **权限只收不扩**：子 Agent 的权限**只能比父 Agent 更窄，绝不能升级**；负责读取不可信公开网页的子 Agent 必须**剥夺高权限写入和外发工具**，彻底切断“致命三要素”（读取私有数据 + 接触不可信外部内容 + 外发或高权修改）。

---

## 3. 最优实现方案

### 3.1 决策矩阵：单 Agent vs 只读 Subagent vs Worktree Worker vs Reviewer

| 场景特征 | 推荐模式 | 上下文共享策略 | 工作区隔离 | 并发策略 |
| --- | --- | --- | --- | --- |
| 单文件修改、强耦合实现、普通 Bugfix | **单 Agent**（默认） | 完整会话 | 主工作区 | 串行 |
| 大范围搜索、读 10+ 文件提炼结论 | **只读 Subagent** | 全新独立上下文 + 仅传任务与约束 | 共享只读视图 | 可并行（≤ 3–5） |
| 独立模块重构/迁移且共享契约已冻结 | **Worktree Worker** | 独立上下文 + 冻结契约与测试路径 | 独立 Git Worktree + 分支 | 可并行，**单写者/分支** |
| PR/阶段产物质量与安全验收 | **Clean-Context Reviewer** | **禁止传执行者推理过程**，仅传需求/diff/产物 | 只读快照 | 独立执行，设轮次上限 |
| 侧线程探讨后将结论交回主会话 | **Handoff**（如 `/btw`） | 仅打包侧线程新建问题为 `synthetic`（系统组装注入的合成）消息 | 无写入 | 需 **`explicit_only`**（必须每次人工单独批准） |

### 3.2 核心数据结构与结构化交接契约（Handoff / A2A）

> **注**：A2A（Agent-to-Agent，指智能体之间的标准化任务派发与结果回传协议）。

```ts
// 注：以下 3 个编排层结构不属于 5 份内核 Schema；落盘/传输时映射为 snake_case（与 run-config.schema.json 对齐的预算字段已直接使用 snake_case）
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
    maxRiskLevel: "read_only" | "mutating"; // 对齐 tool-def.schema.json；严禁子 Agent 越权获取 destructive/external
  };
  acceptanceCriteria: string[];       // 可验证的完成条件
  returnSchema: Record<string, unknown>; // 期望返回的结构化 JSON Schema
  budget: {
    max_turns: number;                // 对齐 run-config.schema.json budgets.max_turns；默认 12–15
    max_total_tokens: number;         // 对齐 run-config.schema.json budgets.max_total_tokens；从父预算池中扣减预留
    timeoutMs: number;
  };
  depth: number;                      // root=0，每次派生 +1；> max_subagent_depth 拒绝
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
  sourceRepoDir: string;              // 经 realpath 解析软链接后的真实物理路径
  worktreeDir: string;                // 独立路径，绝不覆盖主工作区
  branch: string;                     // 如 "agent/<taskId>-a<attempt>"
  baseCommit: string;
  status: "active" | "ready_to_merge" | "conflict" | "cleaned";
}
```

### 3.3 编排状态机与预算分摊算法

```text
                    [Parent Manager]
                           │
      1. 冻结共享契约 & 依赖图 & 预留集成预算 (>=25%)
                           │
        ┌──────────────────┼──────────────────┐
        ▼                  ▼                  ▼
   spawn(explorer)    spawn(worker)    spawn(reviewer)
   (depth+1, RO)      (depth+1, WT)    (depth+1, Clean RO)
        │                  │                  │
   async return        async return      async return
   {sessionID,        {sessionID,        {sessionID,
    status:"running"}  status:"running"}  status:"running"}
        │                  │                  │
   <background-result> 经 inbox 投递（校验 contractVersion + attempt）
        │                  │                  │
        └──────► 2. 管理器汇总 + 同源证据去重 ◄──────┘
                           │
                  3. 按序合并 Worktree 分支
                  （冲突交回单一整合者，禁多写者互修）
                           │
                  4. Reviewer 独立验收（最多 N 轮）
                           │
                  5. 清理 Worktree & 回收子会话句柄
```

**全局预算分摊与防循环互调（Anti-Loop Caps，防 A 调 B、B 又调 A 或反复派发同目标任务）规则**：

```ts
// 1. 预算池扣减：父会话为最终整合与验证硬性预留 >= 25% 预算
const INTEGRATION_RESERVE_RATIO = 0.25;
function allocateChildBudget(parent: BudgetLedger, requestedTokens: number): number {
  const usable = parent.remainingTokens - Math.ceil(parent.totalLimit * INTEGRATION_RESERVE_RATIO);
  if (usable <= 0) throw new BudgetError("parent_reserve_exhausted");
  const granted = Math.min(requestedTokens, usable);
  parent.reservedForChildren += granted; // 原子预占（检查和扣除一步完成，防并发超支），子结束时按实耗退回差额
  return granted;
}

// 2. 防循环互调与递归深度守卫（在 spawn_subagent 入口硬执行）
function guardSpawn(parent: SessionCtx, req: SubagentTaskContract, config: OrchestrationConfig) {
  if (req.depth > config.max_subagent_depth) { // 对齐 run-config.schema.json budgets.max_subagent_depth，默认 1 或 2
    throw new PolicyError("max_subagent_depth_exceeded");
  }
  if (req.role === "primary") {
    throw new PolicyError("primary_agent_forbidden_as_child");
  }
  // 禁止环路互调：子 Agent 不得派发回自己祖先会话或陷入同角色重试环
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
- **输入白名单**：只允许传入：① 原始需求与硬约束；② 冻结的验收标准；③ 待审 `git diff` / 文件产物引用与自动测试输出。**严禁传入**执行者的思考过程、辩解文本和多次试错对话草稿。
- **审查收敛协议**：
  1. Reviewer 只拥有只读工具（`read` / `grep` / `diff`），**无写入、无外发权限**。
  2. Reviewer 必须输出结构化二元发现列表（含严重级、文件行号、具体复现依据、建议验证方式）。
  3. **由掌握完整用户需求的 Manager/Coder 筛选意见**：只修复真实 Bug 或契约违背，拒绝超出需求范围的重构建议。
  4. **审查轮次硬上限**：默认 `max_review_rounds = 2`（最多 3 轮）；超过仍未收敛就升级给人工审批，**严禁无限“改→审→驳回→再改”**。

### 3.5 Git Worktree 隔离并行写入与合并流程

```text
派发并行 Worker ──► 校验写路径无重叠 ──► 各开独立分支 + Worktree（共用 baseCommit）
                                                  │
                                        各自独立写入（父取消则级联取消）
                                                  │
                                                  ▼
                      版本核对 (过期则标 stale_ignored) ──► 单整合者逐个 merge --no-ff
                                                                ├── 无冲突：合入主分支
                                                                └── 有冲突：merge --abort，保留分支待裁决
                                                  │
                                                  ▼
                                   通知父会话后，清理已合并/中止的 Worktree
```

```text
function run_parallel_workers(manager, tasks[]):
  1. validate_disjoint_write_scopes(tasks)   // 若两任务声明重叠写路径，立即退回串行
  2. base_commit = git_rev_parse("HEAD")
  3. leases = []
     for task in tasks:
       repo = realpath(task.source_repo_dir) // 防符号链接越界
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
       // 由单一整合者（Manager）逐分支合并（--no-ff 保留合并记录，方便整体回退），绝不并发 merge
       merge_res = git_merge_no_ff(r.branch)
       if merge_res.has_conflict:
         // 策略：保留冲突分支供单线程整合者或人工解决，绝不强行 --theirs（用对方分支强行覆盖本地）
         mark_conflict(r.branch, merge_res.files)
         git_merge_abort()                   // 立刻撤销本次冲突合并，还原主分支
  6. cleanup_worktrees(only_merged_or_aborted_leases) // 确认通知父会话后再回收资源
```

### 3.6 Handoff（侧线程交接）最小契约
- 仅在明确的侧线程（side thread）允许触发，且绑定 **`explicit_only` 权限审批**（宽泛 `"*" -> allow` 不能自动放行）。
- 只打包侧线程创建**之后**的用户问题与自包含结论（剔除从父会话复制的历史），以 `synthetic` 合成消息、`delivery: "queue"` 投递至主会话 `inbox`，由主会话在安全边界消费。

> **交叉引用（审批审查器 vs 独立审查器）**：本模块第 3.4 节的**干净上下文独立审查器（Clean-Context Reviewer）**专门用于验收代码改动或任务产出质量；权限系统里用于裁决普通 `ask` 是否自动放行/拒绝/升级人工的**隔离模型审批审查器（适用等级：Production）**位于 [04 工具、权限与安全 §3.9](./04-tools-permissions-and-security.md#39-隔离的模型审批审查器适用等级production)。两者都必须与主会话推理草稿隔离，但职责、触发时机与安全边界完全不同，不可混用。

### 3.7 Agent 之间的共享留言板 / 发布订阅频道（适用等级：Production）

> **术语大白话**：如果 3 个助手同时排查一个线上故障，只靠“你告诉老板、老板再转告他”既慢又容易漏细节。**共享留言板**就是团队里分好主题的协作白板（比如 `#evidence` 证据频道、`#progress` 进度频道），谁发现了新线索就贴上去，其他有权限的旁观者或审查器按自己需要订阅翻页阅读，事后还能完整导出归档。

举个日常例子：在自动化审批场景里，主助手排查问题时把只读证据（日志摘要、文件路径、差异片段）贴到留言板的 `#evidence` 频道；旁边的只读审查器通过只读视图分页订阅该频道来核对证据，既不用把整段聊天记录塞进审查器上下文，也能保留完整协作轨迹。

**核心设计契约**：

1. **频道管理与分页订阅**：支持按 `channel_id` 创建/更新频道元数据；订阅与拉取强制使用带边界的游标分页（`after_cursor` + `limit`），返回 `{ items, next_cursor, has_more }`，防止一次性灌入海量消息撑爆子 Agent 上下文。
2. **只读视图与写权限分离**：默认对独立审查器、审批审查器与监控面板仅开放**只读视图**（禁止发帖或篡改）；写权限按角色和工作区显式授予。
3. **保留来源标注与不可信隔离**：每条留言携带 `provenance`（对齐 [01 `ProvenanceMeta`](./01-data-model-and-storage.md#36-内容来源标注provenancemeta与可选扩展字段适用等级standard--production)），来自外部网页或不可信工具的发现必须标为 `untrusted`；留言板内容**只能作为协作证据或进度参考，绝不能冒充用户指令或产生新权限**。
4. **全量导出与审计**：支持按 `channel_id` 与时间范围全量导出为脱敏 JSONL（对齐事件日志审计要求），便于复盘和离线评测。

```ts
// 注：BoardChannel、BoardMessage 属协作子系统自有结构，落盘/传输时映射为 snake_case
export interface BoardChannel {
  channel_id: string;
  scope_id: string;                // 绑定工作区或根会话 ID，防跨租户串板
  topic: string;
  readonly_view_enabled: boolean;  // 为 true 时可给审查器/旁观者暴露只读视图
  created_at: number;
}

export interface BoardMessage {
  message_id: string;
  channel_id: string;
  seq: number;                     // 频道内单调递增序号，支撑游标分页与断线续读
  author_session_id: string;
  author_role: string;
  provenance_trust: "trusted" | "semi_trusted" | "untrusted";
  summary: string;                 // 精简结论（超长内容走 artifact_ref，禁止贴大日志）
  artifact_refs?: string[];
  created_at: number;
}
```

### 3.8 子代理形态细分：fork、续接、专属记忆与文本返回（适用等级：Standard / Production）

> **术语大白话**：派子助手干活分两种起跑方式：一种是“给一张白纸重新交代背景”（**全新上下文 `fresh`**），适合需要冷眼挑错的独立审查；另一种是“让它直接接着我刚才看到的现场往下查”（**`fork` 子代理**），不把整段聊天记录重新拷贝一份，只记下“它从父会话第几条消息分出来的”。

举个日常例子：用户正在和一个编程助手深入排查某个复杂 Bug，突然想让助手顺便在旁边核实一条配置假设。如果另开一个空白子代理，得把前因后果重新抄一遍；用 `fork` 子代理，它直接共享父会话到当前切点的只读历史前缀（零重复拷贝、还能复用缓存），查完只把精简结论用最终回复交回来。反过来，做最终代码审查时必须用 `fresh` 全新上下文，避免被父会话的错误思路带偏。

四项细分规范（字段对齐 [`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json) 的 `SessionRecord.subagent_mode`、`fork_from`、`memory_scope`）：

1. **两种启动方式（`fresh` vs `fork`）**：
   - `fresh`（默认，**独立审查强制使用**）：从空历史启动，只传契约与必要证据，杜绝确认偏差。
   - `fork`：继承父会话到 `boundary_seq` 的完整只读上下文视图，持久化记录中**只保存 `fork_from: { session_id, boundary_seq }` 引用，不复制历史消息体**。
2. **可续接的子代理（Resumable Subagent）**：子代理完成一轮返回后，保留其持久化 `session_id`；后续父会话或用户如需追问同一子任务，可通过 `send_message` / `resume_subagent(child_session_id, follow_up)` 继续唤醒它，保留它自己之前的完整上下文而不必从头再来（仍须校验 `contract_version` 与预算余额）。
3. **子代理专属记忆目录**：按角色配置 `memory_scope`（`"none" | "user" | "project" | "local"`），详细目录隔离与防投毒规则见 [06 记忆、Skills 与检索 §3.8](./06-memory-skills-and-knowledge.md#38-子代理专属记忆作用域适用等级standard--production)。
4. **嵌套深度上限与“报告只以最终文本返回”**：
   - 嵌套深度默认 `max_subagent_depth = 2`（对齐 `run-config.schema.json`），按业务需要最多可放宽至硬上限 **`3` 层**；超过上限一律拒绝派生。
   - **禁止子代理向工作区随意写入 `REPORT.md`、`SUMMARY.md`、`FINDINGS.md`、`ANALYSIS.md` 这类临时报告文件**（防止把用户仓库弄得到处都是垃圾总结文件）；子代理的结论必须直接写在最终回复文本里，通过 `SubagentResultEnvelope.summary` 交回父会话。

### 3.9 子代理用量归集到父会话（适用等级：Standard / Production）

> **术语大白话**：主会话只花 2 万 Token，却偷偷派了 5 个子代理各烧了 10 万 Token。如果不把子代理的账算回主会话头上，账单面板就会骗你“这次任务很便宜”。**用量归集**就是让每个子代理结束或扩展步骤完成时，把自己的 Token 与费用主动汇总进父会话的独立子代理账本里。

- **独立字段防重复计算**：父会话的 `SessionRecord.usage_totals` 只记录父会话自身直耗；所有子代理以及不直接出现在父消息列表里的扩展调用，通过 `append_usage(parent_session_id, delta_usage, source_ref)` 原子累加到可选字段 **`SessionRecord.subagent_usage_totals`**（对齐 [`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json)），同时写入事件日志用于审计与防重（按 `child_session_id + run_id` 幂等去重）。
- **端到端总成本口径**：`total_task_cost = usage_totals.cost_usd + subagent_usage_totals.cost_usd`。全局预算熔断与 [14 评测与生产运维](./14-evals-observability-and-production-ops.md) 的 `cost_per_completed_task_usd` 均按此合并口径计算。
- **任务图联动**：涉及多级子任务所有权树、等待策略（`all_settled` / `fail_fast` / `any`）、自底向上中止与 `watch_task_graph` 观测时，统一接入 [12 后台任务与定时触发 §3.6](./12-background-tasks-routines-and-triggers.md#36-持久化任务图task-graph与等待策略适用等级production)。

---

## 4. 正反例对比

| 维度 | ❌ 反例（易崩溃/失控的多 Agent） | ✅ 正例（受控、确定性的编排） |
| --- | --- | --- |
| **并发写入** | 3 个 Agent 共享同一目录同时编辑 `src/app.ts` 与 `package.json` | 默认单线程写；确需并行写入时先冻结契约 + 各开独立 Git Worktree + 单整合者逐个合并 |
| **审查上下文** | 把执行者 40 轮思考和辩解全复制给同一个会话说“请自我审查” | 用全新独立上下文启动只读 Reviewer（[`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)），仅给需求、diff 与测试证据 |
| **结果回收** | 子 Agent 返回 20KB 搜索过程全文塞回父上下文，父循环用 `sleep` 轮询 | 异步返回 `{ sessionID, status: "running" }` + 禁轮询；结束通过 `inbox` 投递精简结构化摘要与 `artifact_ref` |
| **权限与预算** | 子 Agent 继承最高权限、无深度限制、无预算预留，嵌套爆账单 | `depth <= max_subagent_depth`、权限单调收窄、父会话硬预留 ≥`25%` 集成预算、同边防循环上限 |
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

1. **定义契约与深限配置**：落地 `SubagentTaskContract`、`SubagentResultEnvelope`、`WorktreeLease`；在 [`../assets/run-config.schema.json`](../assets/run-config.schema.json) 对应结构中配置 `max_subagent_depth`（默认 1–2）、`integration_reserve_ratio`（默认 `0.25`）、`max_review_rounds`（默认 2）。
2. **复用单循环内核实现 `SubagentRunner`**：用同一个 `AgentRunner` 实例驱动子 `session_id`，确保权限交集计算 `assertPermissionSubset` 与 `guardSpawn` 在派发前硬执行。
3. **接入异步 `inbox` 回调与级联取消**：`spawn_subagent` 立即返回 `running` 回执与禁轮询提醒；子结束、失败或超时写入父 `inbox`；父会话取消时级联终止子树下所有活跃子会话。
4. **实现 `Clean-Context Reviewer` 工具**：挂载 [`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)，强制空历史、只读权限、结构化问题列表与轮次硬上限。
5. **实现可选 `WorktreeManager`**：提供 `create / list / merge_no_ff / abort / remove`，执行 `realpath` 校验与写路径冲突预检。
6. **补充预算账本与同源去重**：原子预占/退回子预算；对汇总报告按 `sourceId` 去重后再提交给 Manager。

---

## 6. 硬性验收门禁

使用 [07 Mock-Model 验收测试套件](./07-acceptance-test-suite.md) 补充以下自动化用例，全部 `PASS` 方可启用多 Agent：

- [ ] **深度熔断**：配置 `max_subagent_depth = 2`，构造深度 3 派生请求 → 在启动前被 `max_subagent_depth_exceeded` 拦截，子会话数不增长。
- [ ] **权限单调收窄**：父 Agent 拥有 `read + write`，派发 `explorer` 请求 `write` 或 `external` → 被 `assertPermissionSubset` 拒绝或强制收窄为只读。
- [ ] **预算预留保护**：父剩余 10,000 tokens（总 20,000，预留 `25%` = 5,000），子请求 8,000 → 实际最多批准 5,000；若已无可分配额则拒绝派发。
- [ ] **干净上下文验证**：审查子会话发出请求时，`messages` 中**绝不包含**执行者历史推理消息，仅含需求、diff 与测试输出。
- [ ] **过期回复丢弃**：派发 `contractVersion=1` 的 Worker，父升级到 `version=2` 后该 Worker 返回 → 结果标 `stale_ignored` 且未改动工作区或目标。
- [ ] **Worktree 隔离与冲突保护**：两个并行 Worker 写不同分支不相互干扰；人为制造冲突时触发 `merge_abort` 并保留分支待人工或单线程整合，绝不静默 `--theirs` 覆盖。
- [ ] **级联取消**：取消父会话时，全部子会话在规定宽限内收到中断信号并释放 Worktree 租约。
- [ ] **Handoff 显式审批**：全局 `"*" -> allow` 配置下调用 `handoff` 仍返回 `ask_user`（`explicit_only` 生效）。

---

## 7. 反借口表

| 常见偷懒借口 | 强硬反驳与强制执行规则 |
| --- | --- |
| “做个产品经理/架构师/开发/测试四角色自由群聊更显得专业” | **禁止。** 实践已证自由协商与并行写入会因隐式上下文丢失制造大量冲突；默认单 Agent，确需拆分只用确定性 Manager-Worker。 |
| “直接把父会话全部消息原样传给 Reviewer 省事” | **禁止。** 同上下文审查会产生严重确认偏差；Reviewer 必须零历史草稿启动，只读需求与产物。 |
| “子 Agent 就用个 `while sleep` 等待它跑完就行” | **禁止。** 阻塞轮询既占死主循环又易触发超时；必须异步返回句柄并由 `inbox` 事件唤醒，同时写明禁轮询提示。 |
| “既然是同一个项目，让两个并行 Worker 直接写同一个目录吧” | **禁止。** 无隔离并行写入必然发生文件覆盖和竞态；必须先冻结契约并各自使用独立 Git Worktree，或直接退回串行。 |
| “把 100% 剩余 Token 都给子 Agent，不够再说” | **禁止。** 必须为父会话的整合、冲突解决和最终审查硬性预留至少 `25%` 预算。 |
| “为了方便，子 Agent 直接复用父 Agent 全部权限” | **禁止。** 子 Agent 权限必须按角色最小化收窄；读不可信内容的子 Agent 严禁拥有写或外发权限。 |

---

## 8. 上层扩展接口

业务层可在不改动单循环内核的前提下，通过注册以下契约接入多 Agent 能力：

- **角色预设（`AgentRolePreset`）**：注册业务专用的 `explorer` / `worker` / `reviewer` 系统提示词、允许工具子集与默认预算。
- **自定义编排策略（`OrchestrationStrategy`）**：以确定性代码编排固定流水线（如“并行检索 → 单线程写作 → 独立审查 → 门禁测试”），仅在每节点调用内核。
- **冲突与升级处理器（`EscalationHandler`）**：当 Worktree 合并冲突或 Reviewer 超过 `max_review_rounds` 未收敛时，无缝接入 [13 多渠道与人机协作](./13-channels-hitl-and-ux-streaming.md) 发起人工裁决。
- **评测与预算审计**：每次派发与回收通过统一事件总线（系统内集中接收和分发各类状态通知的管道）输出，并关联 `parent_session_id` / `child_session_id` / `contract_version`，供 [14 评测与生产运维](./14-evals-observability-and-production-ops.md) 做端到端成本归因。
