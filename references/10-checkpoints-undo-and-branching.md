# 10. 检查点、回滚与会话分叉（Checkpoints, Undo & Branching）

> **模块定位**：在不污染用户工作区与版本控制历史的前提下，提供「对话状态 + 工作区文件」双轨原子回滚（对话和文件要么一起回退成功，要么都不变）、无损会话分叉（复用前缀缓存）与确定性时间旅行回放调试能力（可一模一样地复现历史执行）。  
> **前置依赖**：[01 数据模型与存储](./01-data-model-and-storage.md)、[02 主循环与控制流](./02-agent-loop-and-control-flow.md)、[04 工具与权限](./04-tools-permissions-and-security.md)。  
> **对齐契约**：[`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)。  
> **关联模块**：[03 上下文与压缩](./03-context-and-compaction.md)、[07 验收测试集](./07-acceptance-test-suite.md)、[08 多 Agent 编排](./08-multi-agent-orchestration.md)、[12 后台任务](./12-background-tasks-routines-and-triggers.md)、[14 评测与运维](./14-evals-observability-and-production-ops.md)。

> **核心术语速查**：
> - **Shadow Git（影子 Git 仓库）**：单独存放在系统数据目录里的隐藏 Git 仓库，只借用 Git 的去重、对比和还原能力，完全不碰用户项目里的 `.git`。
> - **KV-Cache（前缀缓存）**：大模型对已经读过的对话前缀做的中间计算缓存；只要前面内容一字不改，新分支就能直接复用，省钱又提速。
> - **TTFB（首字节延迟）**：从发出请求到收到模型吐出第一个字所花的时间，直接决定用户觉得响应快不快。
> - **CoW（写时复制，Copy-on-Write）**：文件系统级的“秒拍快照”能力；没改过的文件和原文件共享同一份磁盘空间，既快又省盘。
> - **Append-only（只追加不删改）**：新记录永远往末尾写，历史记录从不物理删除；“撤销”只是把当前看到的游标往前挪，方便审计和后悔。
> - **租约（Lease）**：某会话在一段时间内临时持有的写入许可，切换分支或回滚后必须重新确认。

---

## 1. 解决的核心问题

自主 Agent 在真实工程里会连续修改多个文件、运行命令并调用外部接口。如果没有一套独立的“对话 + 文件”双轨检查点机制，线上很快就会遇到五类事故：

1. **对话回滚了，磁盘上的半成品还在**：只删掉了最近 3 轮对话，代码文件却停留在改坏一半的状态，下一轮模型脑子里的记忆和磁盘上的真实内容彻底对不上。
2. **弄脏用户自己的 `.git` 历史**：直接替用户跑 `git commit`、`git reset --hard`，或者往 `stash`（Git 临时暂存改动的栈）里塞临时条目，会覆盖用户没提交的改动、打乱分支历史，甚至删光还没交给 Git 管理的新建文件（未跟踪文件）。
3. **误以为“文件还原 = 一切没发生”**：文件回滚后，模型以为“发邮件 / 调支付 / 推送分支 / 删远端资源”也撤销了，于是重跑时把同一件事干两遍。
4. **分叉或重试时击穿前缀缓存**：从某个历史节点开新分支尝试另一条解法，或重试某一步时，重写了系统提示词或工具列表，导致原本能复用的缓存全部作废，费用翻倍。
5. **偶发故障没法复现**：线上 Agent 某一步突然跑偏，但没记下当时的文件快照、工具回执和时钟读数，工程师只能靠猜修 Bug。

**举个例子**：小红让助手帮忙重构登录模块，顺便给测试同学发了一封确认邮件。结果助手把 5 个代码文件改乱了，小红点了一下“撤销到 3 轮前”。如果系统只删了对话记录，改乱的 5 个文件还在磁盘上；如果系统直接跑 `git reset --hard && git clean -fd`，小红昨天刚新建但还没提交的笔记文件会被一起删光；更糟的是，如果系统没提醒助手“邮件已经发出去了”，助手重跑一遍，测试同学就会再收到一封一模一样的邮件。本模块就是用来把这些坑一次性填平的。

**何时必须读本模块**：需要支持一键撤销（Undo / Revert）、探索多条方案分支（Session Fork）、改代码前后自动存档、安全沙箱回退，或用真实轨迹做确定性回放调试时。

**不适用场景**：不写文件、无状态、也不需要分支和回放的纯只读问答助手。

---

## 2. 为什么这么设计

**回到小红的场景**，本模块用四招同时解决：
- 助手开始改登录模块前，系统在独立隐藏目录里悄悄拍下项目文件快照，完全不碰小红自己的 `.git`；而且拍照和模型思考同时进行，不耽误出字速度（**影子快照 + 异步重叠捕获**）。
- 小红点“撤销到 3 轮前”时，系统先把当前改乱的现场另存一份“后悔药”，再把 5 个代码文件还原并展示差异预览；小红确认无误后才真正移动对话游标，点错也能一键反悔（**两阶段回退**）。
- 已经发给测试同学的那封确认邮件，文件快照可撤不回来；系统会从单独的外部副作用台账里查出它，要求小红明确确认知晓，并给助手贴一条醒目提醒“邮件已发，别重发”（**外部副作用分离**）。
- 任何需要从第 3 轮重新试新重构方案的分支，都直接共享前面的只读对话前缀，既省钱又快（**分叉复用前缀缓存**）。

### 2.1 用独立影子 Git 仓库，而不是动用户的 `.git`

朴素方案很容易踩两个坑：

- 直接调 `git stash create` 会**漏掉未跟踪的新建文件**；而回滚时配合 `git clean -fd` 又会把用户新建的本地文件全部删光；长期保留 stash 还会把用户的 `stash@{0}` 列表弄得很乱。
- 把整个项目目录反复 `cp -r` 备份，磁盘很快就会爆满，而且既不能去重，也不方便查看差异（diff）。

因此，本规范设计统一的 `SnapshotBackend`（快照后端）抽象，按环境择优：

- **默认推荐 `shadow_git`（影子 Git 仓库）**：在独立目录 `<global.data>/snapshot/<project.id>/<hash(realpath(worktree))>` 下建内容寻址仓库（按文件内容的哈希指纹存储并自动去重），通过设置独立的 `GIT_DIR` 与 `GIT_WORK_TREE` 操作工作区，**零侵入用户自己的 `.git`**，并校验两边的 `objectFormat`（指纹格式：`sha1` 或 `sha256`）一致。同时内置 `tooBroad` 守卫，拒绝拍摄根目录 `/`、家目录 `$HOME` 或包含 `<global.data>` 自身的目录（防止把整块硬盘或快照仓自己拷进去）。
- **操作系统写时复制（CoW）后端**：在支持的系统上，可无感切换为 `apfs_clone`（macOS APFS）、`btrfs_reflink`（Linux Btrfs）或 `zfs_snapshot`（ZFS）。
- **兼容回退 `private_git_ref`（私有引用事务）**：在受限环境下确实必须复用主仓库时：
  1. 先用 `git stash push --include-untracked` 捕获含未跟踪文件的完整状态；
  2. 立即用 `git update-ref refs/<namespace>/restore-transactions/<uuid>` 把它迁进私有引用区（`ref` 即 Git 内部指向某次快照的标签）；
  3. 执行 `git stash drop stash@{0}` 清空用户可见的暂存栈；若事务失败，则执行 `reset --hard` + `clean -fd` + `stash apply --index` 完整回滚。

### 2.2 异步重叠捕获 + 过滤护栏（零拖慢体验）

拍照不能让用户干等：

- **并发重叠 TTFB**：模型流式请求刚发出去时，后台并发启动 `pendingStartSnapshot` 拍摄，完全不拖慢首字节延迟（TTFB）。直到第一个本地工具真正执行前才等待它落盘（`join()`）。如果用户在快照完成前就取消了本轮，就干净放弃，不写入任何日志或快照记录。
- **体积过滤与定期打包**：单个未跟踪文件超过 **`2 MiB`** 时直接跳过（恢复时绝不会误删它）；每 **`10 min`** 在后台持跨进程锁执行一次 `objects.pack`，把分散的零碎快照文件（松散对象）合并成压缩包，防止磁盘占用越积越多。
- **双时机策略**：除了“每轮开始前”拍基线，如果本轮包含多个串行写工具，还可在**每个写工具执行前**拍轻增量快照（只针对未命中缓存的变更路径），同时兼顾“轮级一键回退”和“工具级精细回退”。

### 2.3 两阶段回退（Stage → Clear / Commit）与双轨一致性

用户点“撤销”的那一刻，系统**绝不能直接删库**：

- **先暂存（`stage`）后确认**：先把当前工作区另存为 `original`（“后悔药”快照），再按目标快照还原文件并生成 diff 预览，**期间保留全部历史消息**。用户确认没问题后再 `commit`（发布 `revert.committed`、移动当前可见的分支游标、调用 `ToolState.rewind` 回退工具基线状态表）；如果后悔了，执行 `clear` 用 `original` 无损复原。
- **树形只追加日志**：底层消息日志采用带 `id / parent_id` 的只追加（append-only）JSONL 结构（每行一条独立 JSON 记录，对齐 `session-message-part.schema.json` 的 `SessionMessage.parent_id`），通过切换游标（指向“当前看到哪条记录”的位置）实现零成本分支和回溯，任何编辑或回退操作都绝不物理覆盖原始记录。只做回合级差异追踪和对话截断是不够的，完整系统必须具备文件级回滚事务。
- **外部副作用必须单独管账**：
  1. **文件回滚不等于外部世界回滚**：所有外部副作用调用必须记入独立的 `ExternalEffectLedger`（外部副作用台账）。回滚后显式注入 `<system-reminder>`，告诉模型哪些外部动作**已经发生且不可撤回**；如需补偿（如发撤回邮件、调退款接口），必须**单独向用户申请授权**。
  2. **级联失效传播**：回滚到 `seq=k` 后，所有依赖 `seq > k` 的产物索引、缓存摘要以及“测试已通过”的结论必须**全部标记为失效**（防止旧结论误导后续步骤）。
  3. **恢复后重验权限与租约**：从检查点恢复或分叉继续运行前，必须重新核对当前的权限策略、授权快照和工作区租约，绝不沿用已过期的审批。

### 2.4 会话分叉复用 KV-Cache 前缀 + 确定性回放

- **分叉共享前缀**：派生新分支时，通过 `ToolState.fork(copiedSeq)` 按切点切片复制父会话已经冻结的工具基线，确保新分支继续命中相同的前缀缓存。
- **脱敏确定性回放**：录制脱敏后的请求/响应和确定性时钟（记录每次时间增量），可以在隔离工作区里以零 API 成本精确复现任意偶发故障轨迹，方便排查问题和编写回归测试。

---

## 3. 最优实现方案

### 3.1 存储无关的快照后端抽象（Shadow Git / CoW / Private Ref）

```ts
export type SnapshotBackendKind =
  | "shadow_git"       // 默认推荐：独立 GIT_DIR 内容寻址仓库
  | "apfs_clone"       // macOS APFS clonefile (写时复制 CoW)
  | "btrfs_reflink"    // Linux Btrfs reflink / snapshot (写时复制 CoW)
  | "zfs_snapshot"     // ZFS dataset snapshot (写时复制 CoW)
  | "private_git_ref"; // 兼容回退：refs/<namespace>/restore-transactions/<uuid>

export interface SnapshotFilter {
  maxUntrackedFileBytes: number;   // 默认 2 * 1024 * 1024 (2 MiB)
  respectGitignore: boolean;       // 默认 true
  excludeGlobs: string[];          // 构建产物与敏感目录
  forbiddenRoots: string[];        // ["/", "$HOME", "<global.data>"]
}

export interface FileChange {
  relPath: string;                 // 相对 worktree，已规范化防路径逃逸
  kind: "added" | "modified" | "deleted" | "mode_changed";
  bytesBefore?: number;
  bytesAfter?: number;
  skippedReason?: "too_large" | "ignored" | "binary_excluded" | "symlink_outside";
  diffPatch?: string;              // 截断预览，防止超大二进制文件撑爆界面
}

// 注：SnapshotRecord 属快照子系统自有结构，落盘/传输时映射为 snake_case
export interface SnapshotRecord {
  id: string;                      // "snap_<ulid>"（ULID：按时间排序的唯一编号）
  sessionId: string;
  messageSeq: number;
  callId?: string;                 // 写工具级快照时填写
  trigger: "turn_start" | "pre_write_tool" | "manual" | "pre_revert_original";
  backend: SnapshotBackendKind;
  ref: string;                     // Git tree OID（对象指纹编号）/ CoW 快照句柄
  worktreeRealpath: string;
  capturedFiles: string[];         // 相对路径集合
  skippedFiles: Array<{ relPath: string; reason: string }>;
  createdAt: number;
}

export interface SnapshotBackend {
  readonly kind: SnapshotBackendKind;
  isAvailable(worktree: string): Promise<boolean>;
  capture(
    worktree: string,
    filter: SnapshotFilter,
    meta: Pick<SnapshotRecord, "sessionId" | "messageSeq" | "callId" | "trigger">
  ): Promise<SnapshotRecord>;
  diff(from: SnapshotRecord, to: SnapshotRecord | "worktree"): Promise<FileChange[]>;
  restore(
    worktree: string,
    target: SnapshotRecord,
    onlyPaths?: string[]
  ): Promise<{ restored: string[]; deleted: string[]; skipped: string[] }>;
  gc(olderThanMs: number, pinnedSnapshotIds: Set<string>): Promise<{ reclaimedObjects: number; packed: boolean }>;
}
```

**Shadow Git 路径隔离与 `tooBroad` 防护规则**：

1. **仓目录位置**：`<global.data>/snapshot/<project_id>/<sha256(realpath(worktree))>`，初始化时校验与用户 `.git`（如果存在）的 `objectFormat` 一致。
2. **禁止拍摄检查**（命中任意一条立即跳过并返回 `skipped_broad_root`）：
   - `worktree == "/"` 或 `worktree == "$HOME"`；
   - `worktree` 是 `<global.data>` 的祖先目录；
   - `worktree` 位于 `<global.data>/snapshot` 内部。
3. **默认过滤清单 `DEFAULT_EXCLUDE_GLOBS`**：
   - 依赖与构建产物：`**/node_modules/**`、`**/target/**`、`**/dist/**`、`**/build/**`、`**/__pycache__/**`、`**/.venv/**`、`**/vendor/**`、`**/*.pyc`、`**/*.o`
   - 临时与缓存：`**/.cache/**`、`**/tmp/**`、`**/*.log`、`**/*.tmp`
   - 自身元数据与凭据（不把私钥长期塞进快照仓）：`**/.git/**`、`**/id_rsa*`、`**/id_ed25519*`、`**/*.pem`、`**/credentials*.json`
   - 体积护栏：未跟踪单文件 `> 2 MiB` 时跳过并记录到 `skippedFiles`（**恢复时严禁删除因超限未拍摄的用户大文件**）。
4. **路径安全校验（恢复前必查）**：对 `capturedFiles` 和目标差分中的每个 `relPath`，校验 `contains(realpath(worktree), resolve(realpath(worktree), relPath))`，并拒绝指向工作区外部的符号链接（类似快捷方式的文件）。
5. **后台压缩**：每 `10 min` 检查松散对象数量，跨进程持锁执行 `objects.pack`，避免并发打包损坏对象库。

**CoW 后端（APFS / Btrfs / ZFS）选型约束**：

- **APFS**：对被监控子路径按需调用 `clonefile` 到 `<global.data>/snapshot/<id>/`，不额外拷贝磁盘块，同时遵守 `excludeGlobs`。
- **Btrfs / ZFS**：仅当 `worktree` 自身是独立 `subvolume / dataset`（可单独拍快照的逻辑分区）时才启用原生只读快照，否则自动回退至 `shadow_git`。
- **统一语义**：无论底层是 Shadow Git 还是 CoW，都通过 `SnapshotRecord.ref` 向内核暴露同一套 `capture / diff / restore / gc` 契约，内核无需感知文件系统细节。

### 3.2 快照触发时机与异步重叠流水线

```text
Turn 开始 (seq = N)
  ├── [并发] pending_start = async_spawn(snapshot.capture(trigger="turn_start", seq=N))
  └── [主线] 立即发起大模型流式请求（不等待快照完成，零 TTFB 损耗）
        │
        ├── 若用户在快照完成前取消 -> abort(pending_start)，不写快照记录与事件
        │
        └── 收到本地工具调用 (call)
              ├── 1. join(pending_start)   // 确保本轮基线快照已落盘
              ├── 2. 若 call.risk_level ∈ {"mutating", "destructive"} 且开启工具级精细回滚：
              │        pre_tool_snap = snapshot.capture(trigger="pre_write_tool", callId=call.id)
              │        persist_event("snapshot_captured", pre_tool_snap)
              └── 3. 执行工具（见 04 模块权限与沙箱管道）
```

### 3.3 两阶段回滚状态机（Stage → Clear / Commit）与外部副作用台账

状态流转很简单，用户随时可以反悔：

```text
   [正常运行] ──stage_revert()──► [staged: 已还原文件并预览 diff，消息全保留]
                                      │                    │
                     clear_revert()   │                    │ commit_revert(ack)
                   (用 original 复原)  ▼                    ▼ (移游标 + 注入不可逆提醒)
                                  [cleared]           [committed]
```

`idempotencyKey`（幂等键）用来唯一标记一次外部动作，防止重试时重复执行；`synthetic` 表示由系统代为插入上下文的提醒消息。

```ts
// 注：ExternalEffectRecord、StagedRevert 属回滚子系统自有结构，落盘/传输时映射为 snake_case
export interface ExternalEffectRecord {
  id: string;
  sessionId: string;
  messageSeq: number;
  callId: string;
  toolName: string;
  targetSummary: string;           // 脱敏摘要，如 "POST email/send -> user@example.com"
  idempotencyKey?: string;         // 防重复执行的幂等键
  reversible: boolean;             // false：已发邮件/扣款/删远端等不可逆动作
  status: "committed" | "unknown_outcome" | "compensated";
  compensationNote?: string;       // 若可逆，经人工审批后需执行的补偿说明
  createdAt: number;
}

export interface StagedRevert {
  revertId: string;
  sessionId: string;
  targetMessageSeq: number;        // 回滚到此消息之前（保留 < targetMessageSeq）
  targetSnapshotId: string;        // 恢复工作区所用的快照
  originalSnapshotId: string;      // 回滚前现场快照（用于 clear 无损撤销）
  fileChanges: FileChange[];
  irreversibleEffects: ExternalEffectRecord[]; // seq >= targetMessageSeq 的外部副作用
  invalidatedArtifacts: string[];  // 被作废的测试结论/摘要/产物 ID
  state: "staged" | "committed" | "cleared";
  createdAt: number;
}
```

**双轨同步回滚精确伪代码**：

```python
def stage_revert(session_id: str, target_message_seq: int, only_conversation: bool = False) -> StagedRevert:
    with acquire_session_lock(session_id):
        session = session_store.load(session_id)
        if session.active_revert and session.active_revert.state == "staged":
            raise RevertConflict("已有未提交的 staged revert，请先 commit 或 clear")

        # 1. 查找目标消息对应的工作区基准快照（找不到且非纯对话模式则拒绝静默假装回滚）
        target_snap = snapshot_store.find_at_or_before(session_id, target_message_seq)
        if not only_conversation and target_snap is None:
            raise SnapshotMissing(f"缺少 seq={target_message_seq} 的文件快照，无法同步回滚文件")

        # 2. 先拍摄当前工作区作为 original 逃生舱（保证 clear 可 100% 无损复原）
        original_snap = None
        file_changes = []
        if not only_conversation:
            original_snap = snapshot_backend.capture(
                session.worktree, DEFAULT_FILTER,
                meta={"sessionId": session_id, "messageSeq": target_message_seq, "trigger": "pre_revert_original"}
            )
            file_changes = snapshot_backend.diff(original_snap, target_snap)
            validate_all_paths_inside_worktree(session.worktree, file_changes)
            # 只恢复被追踪变更文件；严禁删除因 too_large/ignored 未被拍摄的用户文件
            snapshot_backend.restore(
                session.worktree,
                target_snap,
                only_paths=[c.relPath for c in file_changes if not c.skippedReason],
            )

        # 3. 收集 seq >= target_message_seq 的外部副作用和已失效的测试/摘要
        effects = effect_ledger.list_from(session_id, min_seq=target_message_seq)
        invalidated = dependency_index.collect_downstream(session_id, from_seq=target_message_seq)

        staged = StagedRevert(
            revertId=new_id("rev_"),
            sessionId=session_id,
            targetMessageSeq=target_message_seq,
            targetSnapshotId=target_snap.id if target_snap else "",
            originalSnapshotId=original_snap.id if original_snap else "",
            fileChanges=file_changes,
            irreversibleEffects=[e for e in effects if not e.reversible],
            invalidatedArtifacts=invalidated,
            state="staged",
            createdAt=now_ms(),
        )
        # 关键：stage 阶段绝不删除任何历史消息
        session_store.set_active_revert(session_id, staged)
        event_bus.emit("revert.staged", staged)
        return staged


def clear_revert(session_id: str) -> None:
    """无损撤销 staged 回滚，恢复到回滚前现场"""
    with acquire_session_lock(session_id):
        staged = require_staged_revert(session_id)
        if staged.originalSnapshotId:
            original_snap = snapshot_store.get(staged.originalSnapshotId)
            snapshot_backend.restore(session_store.load(session_id).worktree, original_snap)
        staged.state = "cleared"
        session_store.clear_active_revert(session_id)
        event_bus.emit("revert.cleared", staged)


def commit_revert(session_id: str, acknowledge_irreversible: bool) -> None:
    """正式提交双轨回滚；存在不可逆外部副作用时必须显式确认"""
    with acquire_session_lock(session_id):
        staged = require_staged_revert(session_id)
        if staged.irreversibleEffects and not acknowledge_irreversible:
            raise ConfirmationRequired("存在不可逆外部副作用，请显式确认已知晓后重试 commit")

        with db_transaction():
            # 1. 移动可见分支游标（底层 append-only 审计日志永不物理删除）
            session_store.move_head_before(session_id, staged.targetMessageSeq, reason=staged.revertId)
            # 2. 回退工具差分基线，保持前缀缓存工具表一致
            tool_state_store.rewind(session_id, to_seq=staged.targetMessageSeq - 1)
            # 3. 级联作废依赖的摘要检查点与测试通过结论
            compaction_store.invalidate_after(session_id, staged.targetMessageSeq)
            verification_store.invalidate_ids(staged.invalidatedArtifacts)
            # 4. 清除待处理审批与过期租约，强制恢复后重验权限
            approval_store.expire_after(session_id, staged.targetMessageSeq)
            # 5. 若有不可逆外部副作用，追加一条醒目的 synthetic 提醒防模型重做
            if staged.irreversibleEffects:
                reminder = build_irreversible_effects_reminder(staged.irreversibleEffects)
                session_store.append_synthetic(session_id, reminder)
            staged.state = "committed"
            session_store.clear_active_revert(session_id)
            event_log.append("revert.committed", staged)
```

### 3.4 会话分叉（Session Forking / Branching）与前缀缓存共享

```text
父会话:  [system + tools + msg1 ... msg10] ──► msg11 ──► msg12
                       ▲ (只读共享，一字不改，命中 KV-Cache)
子分支:                └─────────────────────► msg11' ──► msg12' (独立写空间 + 重验权限)
```

**核心不变量**：子分支与父分支在 `fork_seq`（含）之前的**系统提示词、工具定义序列、消息序列化字节与推理块完全只读共享**。严禁深拷贝改写 `created_at` 或重新排序字段，确保新分支首个请求 100% 命中模型服务侧的前缀缓存。

```ts
export interface ForkSpec {
  parentSessionId: string;
  forkAtSeq: number;               // 新分支包含 seq <= forkAtSeq 的全部完整回合
  boundary: "before" | "after";
  workspaceMode: "share_readonly" | "cow_worktree" | "snapshot_restore";
  branchLabel?: string;
}

export interface ForkResult {
  newSessionId: string;
  sharedPrefixSeq: number;         // [1..sharedPrefixSeq] 只读引用父前缀
  toolBaselineHash: string;        // 与父会话在 forkAtSeq 的 ToolState 基线完全一致
  worktreePath: string;
  needsPermissionReconfirm: boolean; // 固定 true：新分支必须重新校验审批与租约
}
```

**分叉关键边界检查**：

1. **切点对齐**：如果 `forkAtSeq` 正好落在 `assistant(tool_calls)` 和它的 `tool_result` 中间，必须强制退回到该轮 `assistant` 之前（或向后补齐到最后一个 `tool_result`），**绝不制造没有配对的孤立工具调用**。
2. **只读前缀引用**：新会话通过 `fork_session_id + fork_boundary` 引用父会话的只读消息前缀和 `ToolState.fork(copiedSeq)` 切片；新内容只追加到新 `session_id` 自己的序列里。
3. **写隔离选项**：如果新分支要修改代码，建议配合 `cow_worktree`（例如 `git worktree`，让同一个仓库检出多个独立目录，详见 [08 多 Agent 编排](./08-multi-agent-orchestration.md)），或基于 `forkAtSeq` 快照恢复到隔离目录，避免多分支互相踩踏工作区。
4. **不可逆副作用继承**：父分支在 `seq <= forkAtSeq` 已经发生的 `ExternalEffectRecord` 对子分支同样可见（只读引用）；子分支在 `seq > forkAtSeq` 新产生的副作用只归属子分支。
5. **权限与租约重置**：新分支不得继承父分支的临时一次性审批或活跃写入租约，必须重新走权限判定。

### 3.5 时间旅行回放（Time-Travel Replay）与确定性复现

```ts
// 注：ReplayCassette 属回放子系统自有结构，落盘/传输时映射为 snake_case
export interface ReplayCassette {
  version: "1.0";
  sourceSessionId: string;
  redacted: boolean;               // 导出或落盘前必须为 true（密钥/令牌/PII 已脱敏）
  seedClockMs: number;             // 确定性时钟起点
  clockTicks: Array<{ seq: number; deltaMs: number }>;
  modelResponses: Array<{
    reqHash: string;               // 规范化请求摘要，校验前缀与工具是否漂移
    response: ModelResponse;
  }>;
  toolResponses: Array<{
    callId: string;
    name: string;
    argsHash: string;
    result: ToolResult;
  }>;
  initialSnapshotId?: string;
}
```

**回放三种模式**：

- **`strict_replay`（严格回放）**：锁定 `clock`、模型响应和工具回执，严格比对每一步的 `reqHash`（请求指纹）和 `argsHash`（参数指纹）；用于回归测试，验证内核重构有没有破坏前缀缓存稳定性。
- **`hybrid_debug`（混合调试）**：历史回放到 `forkAtSeq`，之后切回真实模型（或模拟补丁），在隔离快照工作区里验证新的修复提示词或工具实现。
- **`dry_run_audit`（演练审计）**：把任意 `risk_level == "external" | "destructive"` 的工具强制拦截成录制回执或只读模拟，绝不在调试回放中真的发邮件或调生产 API。

**脱敏要求**：录制 `ReplayCassette` 时自动擦除 Authorization 认证请求头、环境变量密钥、常见 API Key / Bearer 访问令牌前缀以及 **PII**（个人身份敏感信息，如手机号、邮箱、证件号），写入前断言 `redacted === true`。

---

## 4. 正反例对比

### 反例 1：只删消息不回滚文件，还直接跑 `git reset --hard` / `git clean -fd`

```python
# ❌ BAD：破坏用户现场 + 对话与磁盘分裂 + 丢未跟踪文件
def bad_undo(session_id, keep_turns):
    db.execute("DELETE FROM messages WHERE session_id=? AND seq>?", (session_id, keep_turns))
    run_shell("git reset --hard HEAD && git clean -fd")  # 删光用户新建文件和未提交改动
```

- **灾难后果**：用户正在写的未跟踪草稿被永久清空；对话日志被物理删除后，连审计和找回的机会都彻底没了。

### 正例 1：Shadow Git 两阶段事务 + 路径逃逸防护 + 保留审计日志

```python
# ✅ GOOD：零污染用户 .git + 先存 original 逃生舱 + 未确认不可逆副作用拒提交
staged = stage_revert(session_id, target_message_seq=12)
# 预览 diff 和不可逆副作用提醒：
#   staged.fileChanges -> [{ relPath: "src/app.ts", kind: "modified" }]
#   staged.irreversibleEffects -> [{ toolName: "send_email", status: "committed" }]
if user_clicks_cancel():
    clear_revert(session_id)      # 用 original 无损复原回滚前工作区
elif user_confirms(ack_irreversible=True):
    commit_revert(session_id, acknowledge_irreversible=True)
    # 底层 append-only 日志保留完整记录；仅移动分支游标并注入不可逆提醒
```

### 反例 2：把“已发邮件”当成可以重跑的普通步骤

```python
# ❌ BAD：回滚到第 5 轮后直接重放，模型完全不知道第 6 轮邮件已经发出去
commit_revert(session_id, target_message_seq=5)
agent.resume(session_id)  # 模型再次调用 send_email -> 客户收到两封相同账单邮件
```

### 正例 2：独立 `ExternalEffectLedger` + 显式提醒 + 补偿需单独授权

```text
<system-reminder>
[Revert Notice] 工作区文件已回滚至 seq=5 之前的状态，此前基于 seq>=5 的测试通过结论已作废。
以下外部操作已经实际发生且不可随文件回滚撤回（切勿重复执行）：
- seq=6 call_id=c_019: send_email -> user@example.com (status=committed, idempotency_key=ik_8a2f)
如需撤回或补偿，请先向用户请求单独授权。
</system-reminder>
```

### 反例 3：Session Fork 深拷贝并插入新时间戳，击穿缓存

```python
# ❌ BAD：改写了系统提示词里的 "Forked at 2026-12-30T21:00" 且打乱了工具顺序
new_sys = f"{parent.system_prompt}\nForked at {now_iso()}"
new_tools = list(current_registry.values())  # 未按父会话 forkAtSeq 切片冻结
```

### 正例 3：只读共享前缀 + `ToolState.fork(copiedSeq)`

```python
# ✅ GOOD：前缀字节 100% 与父会话一致，新分支首轮直接命中 KV-Cache
fork_res = session_store.fork(parent_id, fork_at_seq=10, boundary="after")
assert fork_res.toolBaselineHash == tool_state_store.hash_at(parent_id, seq=10)
session_store.append_synthetic(fork_res.newSessionId, "<system-reminder>已从主分支 seq=10 分叉。</system-reminder>")
```

---

## 5. 分步施工指南

1. **定义核心契约与存储表**：按 `3.1` 与 `3.3` 新增 `snapshot_records`、`staged_reverts`、`external_effect_ledger` 三张表（以及对应的 JSONL 事件类型），与 [01 数据模型](./01-data-model-and-storage.md) 的 `(session_id, seq)` 外键对齐。
2. **实现 `ShadowGitSnapshotBackend`**：
   - 仓路径设为 `<global.data>/snapshot/<project.id>/<sha256(realpath(worktree))>`。
   - 实现 `tooBroad` 检查、`objectFormat` 校验、`DEFAULT_EXCLUDE_GLOBS`、`maxUntrackedFileBytes = 2 MiB`。
   - 实现 `capture`、`diff`、`restore(onlyPaths)`、`gc(pinnedIds)`，在 `restore` 前强制调用路径逃逸校验。
   - 预留 `CoW`（APFS / Btrfs / ZFS）和 `private_git_ref` 接口，默认启用 `shadow_git`。
3. **接入异步快照触发器**：修改 [02 主循环与控制流](./02-agent-loop-and-control-flow.md)，在模型流式请求启动前异步启动 `turn_start` 快照，在本地工具执行前 `join()`；在 `write` / `destructive` 工具执行前可选捕获 `pre_write_tool` 快照；取消时干净丢弃未完成快照。
4. **实现 `ExternalEffectLedger`**：在 [04 工具与权限](./04-tools-permissions-and-security.md) 的执行管道中，凡 `risk_level == "external"` 或显式标记 `has_side_effect = true` 的工具，写前记录意图，完成后更新为 `committed` 或 `unknown_outcome`。
5. **实现两阶段 `stage / clear / commit` 回滚服务**：按 `3.3` 伪代码实现，确保 `commit` 时移动分支游标、调用 `ToolState.rewind`、作废下游测试结论/摘要/审批，并追加不可逆副作用提醒。
6. **实现 `fork_session` 与只读前缀共享**：对齐安全切点（永不拆散 `tool_call` / `tool_result`），复制 `ToolState` 基线，强制设置 `needsPermissionReconfirm = true`，可选挂载 `git worktree`。
7. **实现 `ReplayCassette` 录制器与回放器**：支持脱敏录制、确定性时钟，以及 `strict_replay` / `hybrid_debug` / `dry_run_audit` 三种模式。
8. **执行门禁测试并留存证据**：运行第 6 节全部自动化测试，将命令与通过结果写入项目进度记录。

---

## 6. 硬性验收门禁

以下全部断言必须通过（使用隔离临时目录与模拟模型自动运行）：

- [ ] **零污染用户 `.git`**：在已有未提交改动和未跟踪文件的 Git 仓库里连续跑 5 轮快照与回滚后，`git log -n 1`、`git branch --list`、`git stash list` 与运行前**字节级完全一致**。
- [ ] **`tooBroad` 防护**：传入 `/`、`$HOME` 或 `<global.data>` 父目录时，`capture()` 必须拒绝并返回 `skipped_broad_root`，不得卡住或复制数据目录本身。
- [ ] **大文件过滤且不误删**：创建 3 MiB 未跟踪文件 `big.bin`，捕获快照记录它位于 `skippedFiles`；执行 `stage_revert` + `commit_revert` 后，`big.bin` 必须**完好保留**。
- [ ] **路径逃逸拦截**：构造含 `../outside.txt` 或指向工作区外部符号链接的快照元信息，调用 `restore()` 必须拒绝并抛出安全异常，工作区外文件零修改。
- [ ] **两阶段 `stage → clear` 无损性**：修改文件 → `stage_revert` 确认文件已还原且历史消息未删除 → `clear_revert` 后文件字节级恢复到回滚前现场。
- [ ] **不可逆副作用保护**：模拟 `seq=3` 调用 `send_email`（`reversible=false`），执行 `stage_revert(target=2)` 后：① 未传 `acknowledge_irreversible=true` 时 `commit_revert` 必须失败；② 确认提交后新上下文末尾必须包含带该 `call_id` 的不可逆提醒消息；③ `seq=3` 的测试通过结论已标记失效。
- [ ] **底层日志不可破坏**：`commit_revert` 完成后，通过审计接口仍能读取回滚前的全部原始事件（`event_log` 条数只增不减）。
- [ ] **Fork 前缀缓存稳定与配对完整**：对含 `tool_call` / `tool_result` 的父会话执行 `fork`：切点落在配对中间时自动对齐；新分支首轮请求在 `fork_seq` 前的 `system + tools + messages` 序列化哈希与父会话 **100% 相等**。
- [ ] **Replay 脱敏与确定性**：向录制轨迹注入 `sk-test-secret-123456`，落盘文件不含明文密钥；用 `strict_replay` 重放同一轨迹，每步 `reqHash` 匹配，且外部副作用真实执行次数为 **0**。

---

## 7. 反借口表

| 常见偷懒借口 | 强硬反驳与强制规则 |
| --- | --- |
| “用户仓库本身就是 Git，直接帮用户 `git commit -m checkpoint` 最简单” | **严禁。** 污染用户提交历史与分支状态会毁掉真实工程协作。必须使用独立影子 Git 仓库（`shadow_git`）或私有 ref 事务（`private_git_ref`）。 |
| “Undo 时直接 `DELETE FROM messages` 并 `git checkout .` 就行了” | **严禁。** 既丢未跟踪文件又破坏审计日志，而且无法后悔取消。必须实现 `stage → clear / commit` 两阶段事务并保留只追加事件日志。 |
| “外部 API 和邮件太复杂，回滚时不管它，用户自己知道发过” | **严禁。** 模型不知道！不记 `ExternalEffectLedger` 且不注入不可逆提醒，模型恢复后会立刻重复发邮件或扣款。必须显式拦截确认并写入 synthetic 提醒。 |
| “快照太慢，干脆不做 `tooBroad` 或 2 MiB 过滤，以后再优化” | **严禁。** 用户一旦在 `$HOME` 或含 `node_modules` 的目录启动会话，没有过滤护栏会瞬间打满磁盘并递归拷贝快照仓自己。 |
| “Session Fork 直接把父消息 `JSON.parse(JSON.stringify())` 拷过去并重写时间戳就行” | **严禁。** 改动前缀或未切片 `ToolState` 基线会击穿 KV-Cache，还可能切断 `tool_call` / `tool_result` 配对。必须共享只读前缀并对齐安全切点。 |
| “回放调试太重了，有日志 print 就够复现了” | **严禁。** 没有脱敏录制回执和确定性时钟，遇到并发、时间敏感或已下线模型故障时根本没法写自动化回归测试。 |

---

## 8. 上层扩展接口

上层业务和高级特性只通过以下稳定契约接入本模块，无需改动内核存储或回滚状态机：

- **`SnapshotBackendRegistry.register(backend)`**：注册定制快照后端（如云端容器块存储快照、APFS / Btrfs / ZFS 原生实现或对象存储增量包），按 `isAvailable(worktree)` 自动择优。
- **`SideEffectClassifier(toolDef, args) -> { reversible: boolean; idempotencyKey?; compensationHint? }`**：业务层声明各业务工具的可逆性与幂等键规则，内核自动维护 `ExternalEffectLedger`。
- **`ArtifactDependencyHook.onRevert(sessionId, fromSeq)`**：上层知识库、构建缓存、测试报告系统订阅回滚事件，收到 `revert.committed` 后清理各自派生的失效状态。
- **`ForkWorkspaceStrategy`**：为分叉会话挂载不同隔离策略（只读共享、`git worktree`、临时容器克隆），无缝对接 [08 多 Agent 编排](./08-multi-agent-orchestration.md)。
- **`ReplayAssertionRunner`**：挂载在 [07 验收测试集](./07-acceptance-test-suite.md) 与 [14 评测与运维](./14-evals-observability-and-production-ops.md) 上，把线上脱敏的 `ReplayCassette` 批量转化为离线确定性回归套件。
