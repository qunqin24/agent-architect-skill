# 03. 上下文管理、KV-Cache 与压缩（Context & Compaction）

> **模块定位**：管理模型输入窗口的字节级稳定排布、大结果落盘、Token 预算、两段式压缩与确定性兜底。  
> **前置依赖**：[01 数据模型与持久化存储](./01-data-model-and-storage.md)、[02 Agent 主循环](./02-agent-loop-and-control-flow.md)。  
> **对齐契约**：[`../assets/compaction-prompt.md`](../assets/compaction-prompt.md)、[`../assets/run-config.schema.json`](../assets/run-config.schema.json)。  
> **关联模块**：[04 工具与权限](./04-tools-permissions-and-security.md)、[05 模型适配与弱模型](./05-model-adapter-and-weak-models.md)、[06 记忆与 Skills](./06-memory-skills-and-knowledge.md)、[11 浏览器与多模态](./11-browser-computer-use-and-multimodal.md)。

---

## 1. 解决的核心问题

长程 Agent 在真实任务中往往跑 15–100+ 轮、工具输出动辄几十 KB。若上下文管理器设计简陋，会同时引爆四个问题：

1. **KV-Cache 雪崩导致成本暴涨 5–10 倍**：在系统提示词里塞当前精确时间、JSON 序列化键序不稳定、切 Plan 模式时删掉写工具，或中途换模型，都会使整个历史前缀缓存失效，每一轮重付全额 input token 与延迟。
2. **上下文中毒与爆窗**：一次 `grep` 或编译报错吐出 50 万字符直接打爆窗口；即便未爆窗，过长历史也会稀释注意力并导致弱模型指令漂移。
3. **压缩拆散工具配对与丢失约束**：朴素截断直接砍掉 `messages.slice(-10)`，把 `assistant(tool_call)` 和 `tool_result` 拆开，多数 Provider 直接返回 HTTP 400；反复摘要还会把用户的硬性约束和未解决问题洗掉。
4. **压缩本身爆窗或丢掉新消息**：当上下文已逼近上限时，再发起一次 LLM 摘要请求（不预留输出空间或带着巨量旧工具输出/thinking 块）本身就会报错，会话彻底卡死；且异步/同步压缩期间用户发来的新消息容易被旧快照覆盖丢失。

**何时必须读本模块**：构建任意多轮、工具输出大、开启 Prompt Caching、需要长对话自动压缩或处理图片/PDF/音频多模态输入的 Agent。

---

## 2. 为什么这么设计

### 2.1 KV-Cache 前缀冻结铁律
- **一线工程依据**：
  - Claude Code（Thariq @trq212）严格按 **`静态系统提示词 + 工具定义 → 项目静态上下文 → 历史消息 → 动态追加`** 从静到动排列，并对缓存命中率设告警。他们踩过的真实坑包括：在静态系统提示词里写入精确时间、工具顺序不确定、中途修改工具参数。
  - Mario Zechner（Pi 作者）指出根因：工具定义位于对话历史之前，任何变动都会让**后面的全部历史缓存失效**。
  - Manus 经过四次重构后强调：保持前缀稳定、只在末尾追加、避免中途增删工具。
  - Claude Code 切到 Plan 模式时**保留全部工具**，只追加消息说明限制并由权限层拦截写工具；不要在会话中途切模型（例如积累 10 万 tokens 的强模型会话临时切小模型问简单问题，冷缓存重建反而更贵；要用小模型就开独立子 Agent 只传交接说明）。
  - **动态工具的进阶兼容**：当 MCP 等业务必须运行时新增工具时，OpenCode v2（`ToolState.apply` + `tool_blob` SHA-256）与 Pi（`declareToolChanges`）独立收敛出了相同解法——**首部工具列表冻结，后续变更以 `tools_added / tools_removed` 差分标记追加在历史末尾**。
  - **缓存断点策略**：OpenCode v2 `cache-policy.ts`（默认断点上限 `cap = 4`）会针对模型家族特判——Qwen 忽略工具断点、Gemini 只用最后一个断点（打在消息尾部反而每步重写更贵）、OpenAI 为隐式前缀缓存。

### 2.2 大工具输出先落盘（Artifact Offloading），再考虑压缩
- **一线工程依据**：Manus 与 Cursor 会把旧/大工具输出存为文件，需要时再读回，摘要是有损的，留下路径或 URL 才能可恢复。
- **源码级精确参数参考**：
  - OpenCode v2（`tool-output.ts`）：`MAX_LINES = 2_000`、`MAX_BYTES = 50 KiB`、保留 7 天，头+尾截断且实现 `splitCharacter` 防切断 UTF-8 多字节字符。
  - Pi（`truncate.ts`）：`2_000` 行 / `50 KiB`；读文件用 `truncateHead`，Bash 用 `truncateTail`（保住末尾报错堆栈）。
  - Cline SDK（`output-limits.ts`）：按 `48_000` chars / `2_000` 行 / 单行 `2_000` chars 截断，且**刻意把截断提示与恢复路径放在保留边界处而非省略的中间**，避免二次截断把指引删掉。

### 2.3 两段式压缩 + 确定性兜底（诚实对齐源码现状）
- **事实校准**：调研的 4 个开源项目当前快照中**均未保留**独立的“先跑一轮 prune loop 再决定是否摘要”的旧设计，它们普遍采用“入库即截断落盘 + 触发时按层级裁剪或后台预计算”。
- **为什么本通用内核推荐“Stage 1 确定性裁剪 + Stage 2 同前缀结构化摘要 + Stage 3 无 LLM 兜底”**：
  1. **Stage 1（零成本裁剪旧工具输出）**：在调用 LLM 摘要之前，先把安全切点之外的历史大 `tool_result` 替换为 `[offloaded; artifact_ref=...]` 占位符，**严格保证不拆散 `assistant(tool_call)` 与 `tool_result` 配对**。这对弱模型和低成本场景常能直接省掉 50%–70% 的摘要调用。
  2. **Stage 2（复用原前缀的结构化摘要）**：吸收 Claude Code 经验——**绝不要**换另一套系统提示词和无工具列表去做摘要！保持 `system + tools + history` 前缀不变，只在末尾追加 [`../assets/compaction-prompt.md`](../assets/compaction-prompt.md) 指令，吃满已有 KV-Cache。同时吸收 Pi 的教训：若摘要响应 `finish_reason == "length"` 或 `"error"`，**坚决丢弃残缺摘要**，不覆盖有效上下文；并吸收 Cline 经验将摘要输出预算至少预留 `8_192` tokens（推理模型会消耗 thinking token）。
  3. **Stage 3（不依赖 LLM 的确定性兜底）**：吸收 Cline `basic-compaction.ts` 与 OpenCode 5 级渐进裁剪——当 LLM 摘要本身爆窗、连续缩减（`SHRINK_STEPS = [0.85, 0.7, 0.5, 0.35]`）仍失败或 Provider 不可用时，执行无 LLM 的确定性裁剪（合并相邻 user 回合、丢弃旧媒体只留最新 user 附件、保留最近 3 条 assistant 文本、插 `<SYSTEM_NOTICE>`），**保证会话永不死锁**。

### 2.4 竞态保护、水位线与新工作者验证
- **依据**（`muratcankoylan/context-compression`）：必须记录摘要覆盖到的 `covered_through_seq` 水位线；**压缩期间到达的新用户消息必须原样保留在摘要之后**，绝不能被旧快照覆盖；未完成的工具调用绝不能伪造假结果凑配对；下次压缩只合并上次切点之后的新事件，并显式保留撤销/否定结论；硬性约束优先另存到独立文件（Thariq @trq212），防止反复摘要漂移。
- **可选后台预计算**：参考 OpenCode v2（距阈值 `PRECOMPUTE_LEAD = 60_000` tokens 且 prompt cache 剩余 `>30s` 时异步预计算；尾巴增长超预算 `40%` 丢弃；连续失败 2 次暂停）。

---

## 3. 最优实现方案

### 3.1 字节级确定性前缀与请求拼装结构

```ts
export interface FrozenContextPrefix {
  system_prompt: string;             // 会话创建时冻结！严禁含精确时间戳/随机数/动态状态
  frozen_tools: CanonicalToolDef[];  // 按 name 字典序稳定排列，所有对象递归按键排序序列化
  project_static_context: string;    // 静态项目说明 + Skills 索引（仅 name + description）
  prefix_hash: string;               // sha256(canonical_json(system + tools + project_static_context))
  model_id: string;                  // 冻结绑定；会话中途严禁直接换模型
}

// 运行期请求拼装顺序（严格单调追加，除 Compaction 重建基线外绝不回改旧字节）
// [1] frozen_prefix.system_prompt
// [2] frozen_prefix.frozen_tools       (sorted by name, canonical JSON)
// [3] frozen_prefix.project_static_context
// [4] messages[compaction_start .. end] (仅包含非 display_only 消息；动态变化用末尾 <system-reminder> 追加)
```

```ts
// 字节级确定性序列化：同一语义对象无论跨进程还是跨运行，字节必须完全一致
function stable_serialize(obj: unknown): string {
  if (Array.isArray(obj)) return "[" + obj.map(stable_serialize).join(",") + "]";
  if (obj !== null && typeof obj === "object") {
    const record = obj as Record<string, unknown>;
    const keys = Object.keys(record).sort();
    return "{" + keys.map(k => JSON.stringify(k) + ":" + stable_serialize(record[k])).join(",") + "}";
  }
  return JSON.stringify(obj);
}
```

### 3.2 大工具输出落盘（Artifact Offloading）与边界安全截断

```ts
export interface TruncationPolicy {
  max_lines: number;          // 默认 2_000
  max_bytes: number;          // 默认 50 * 1024 (50 KiB)
  max_line_chars: number;     // 默认 2_000（防压缩 JS 单行炸毁窗口）
  mode: "head" | "tail" | "head_tail";
  preview_bytes: number;      // 落盘后上下文保留预览字节数，默认 4_000
}

function truncate_and_offload(
  scope: TenantScope,
  raw: string,
  policy: TruncationPolicy,
  storage: StorageAdapter
): { content: string; artifact_ref?: string; truncated: boolean } {
  const bytes = utf8_encode(raw);
  const line_count = count_lines(raw);
  const max_line = max_line_length(raw);

  if (bytes.length <= policy.max_bytes && line_count <= policy.max_lines && max_line <= policy.max_line_chars) {
    return { content: raw, truncated: false };
  }

  // 1. 全文先落盘（与上下文生命周期分离，可被 read_artifact 工具按行/偏移取回）
  const ref = storage.put_artifact(scope, bytes, { mime_type: "text/plain", byte_length: bytes.length, line_count });

  // 2. UTF-8 字符边界安全切分（绝不切在多字节字符/Emoji 中间）
  const notice = `\n[... OUTPUT TRUNCATED: total ${bytes.length} bytes, ${line_count} lines. Full content saved at artifact_id=${ref.id}, path=${ref.uri}. Use read_artifact to inspect specific ranges. ...]\n`;
  let preview: string;
  if (policy.mode === "head") {
    preview = slice_utf8_safe(bytes, 0, policy.preview_bytes) + notice;
  } else if (policy.mode === "tail") {
    preview = notice + slice_utf8_safe(bytes, max(0, bytes.length - policy.preview_bytes), bytes.length);
  } else {
    const half = Math.floor(policy.preview_bytes / 2);
    // 将 notice 放在保留边界处，防止二次截断丢失路径指引（借鉴 Cline）
    preview = slice_utf8_safe(bytes, 0, half) + notice + slice_utf8_safe(bytes, max(0, bytes.length - half), bytes.length);
  }
  return { content: preview, artifact_ref: ref.uri, truncated: true };
}
```

### 3.3 Token 预算与安全触发公式

吸收 OpenCode v2（`RESERVE_SHARE = 0.15`, `RESERVE_MIN = 16_000`, `ESTIMATE_ERROR = 0.15`）与 Cline SDK（`MAX_INPUT_UNDERESTIMATE_FACTOR = 4`, 摘要输出下限 `8_192`）：

```ts
export interface CompactionBudgetConfig {
  context_window_tokens: number;      // 未知时保守默认 128_000（OpenCode 用 200_000）
  reserve_share: number;              // 默认 0.15
  reserve_min_tokens: number;         // 默认 16_000（若 window < 2 * min，取 window * 0.25）
  summary_output_tokens: number;      // 默认 8_192（推理模型防思考耗尽）
  keep_recent_tokens: number;         // 默认 16_000..20_000
  estimate_error_margin: number;      // 默认 0.15（为字符估算留安全余量）
  max_underestimate_factor: number;   // 默认 4（防止异常估算值导致每轮误触发）
}

function estimate_context_tokens(messages: SessionMessage[], last_measured_input?: number, measured_through_seq = -1): number {
  let delta_tokens = 0;
  for (const m of messages) {
    if (m.seq <= measured_through_seq || m.display_only) continue;
    for (const p of m.parts) {
      if (p.type === "text") delta_tokens += Math.ceil(utf8_len(p.text) / 4);
      else if (p.type === "tool") delta_tokens += Math.ceil(utf8_len(JSON.stringify(p.state)) / 4);
      else if (p.type === "artifact_ref") delta_tokens += Math.ceil(utf8_len(p.preview) / 4) + 32;
      else if (p.type === "reasoning") delta_tokens += 0; // 重放时通常剔除旧 thinking 块
    }
  }
  const base = (last_measured_input ?? 0) + Math.ceil(delta_tokens * (1 + 0.15));
  return Math.min(base, (last_measured_input ?? base) * 4 + delta_tokens);
}

function should_compact(estimated: number, cfg: CompactionBudgetConfig): boolean {
  const reserve = cfg.context_window_tokens >= 2 * cfg.reserve_min_tokens
    ? Math.max(Math.floor(cfg.context_window_tokens * cfg.reserve_share), cfg.reserve_min_tokens)
    : Math.floor(cfg.context_window_tokens * 0.25);
  const trigger_threshold = cfg.context_window_tokens - reserve;
  return estimated >= trigger_threshold;
}
```

### 3.4 安全切点与多段压缩算法（不拆散配对 + 竞态保护 + 确定性兜底）

```text
// === 安全切点算法（借鉴 Pi isCutPointMessage） ===
function find_safe_cut_index(messages, keep_recent_tokens):
  // 从最新往前累加估算 tokens，返回第一个 >= keep_recent_tokens 的合法切点索引
  // 铁律：绝不能把切点放在 tool_result / 含有未闭合 tool_call 的 assistant 与其结果之间！
  accum = 0
  candidate = 0
  for i from len(messages) - 1 down to 0:
    accum += approx_tokens(messages[i])
    if accum >= keep_recent_tokens:
      candidate = i
      break
  // 向更老的方向回退，直到落在干净的回合边界（user / compaction / 无挂起工具的边界）
  while candidate > 0 and is_inside_tool_pair(messages, candidate):
    candidate -= 1
  return candidate

// === 三阶段压缩 + 竞态保护 ===
function compact_context(ctx, model_adapter, storage, overflow_recovery = false):
  snapshot_last_seq = ctx.messages.last().seq     // 锁定水位线：保护压缩期间到达的新消息！
  cut_idx = find_safe_cut_index(ctx.messages, ctx.budget.keep_recent_tokens)
  if cut_idx <= 0:
    return deterministic_basic_compact(ctx, storage, snapshot_last_seq)

  // Stage 1：确定性旧工具输出裁剪（零 LLM 成本，绝不拆散 tool_call/tool_result 配对）
  pruned_count = prune_old_tool_outputs(ctx.messages[0 .. cut_idx - 1], storage, keep_chars=500)
  if not overflow_recovery and not should_compact(estimate_context_tokens(ctx.messages), ctx.budget):
    storage.append_event("compaction.completed", { stage: "stage1_prune_only", pruned_count, covered_through_seq: ctx.messages[cut_idx - 1].seq })
    return CompactionResult(ok=true, stage="stage1")

  // Stage 2：同前缀结构化摘要（沿用 frozen_prefix，末尾追加 compaction-prompt.md）
  if not overflow_recovery:
    summary_prompt = load_asset("../assets/compaction-prompt.md")
    // 严格复用原 system + tools + history 前缀吃满 KV-Cache！
    // 若 Provider 支持，建议摘要调用单独设 cache_write=false（避免为一次性指令付费）
    shrink_ratios = [1.0, 0.85, 0.70, 0.50, 0.35]
    for ratio in shrink_ratios:
      candidate_history = prepare_history_for_summary(ctx.messages[0 .. cut_idx - 1], ratio, drop_thinking=true)
      // 严禁把未完成工具调用伪造成空结果凑配对；摘要视图里显式标注 [pending/unknown_outcome]
      resp = model_adapter.complete_same_prefix(
        system = ctx.frozen_prefix.system_prompt,
        tools  = ctx.frozen_prefix.frozen_tools,
        messages = candidate_history + [UserMessage(summary_prompt)],
        max_output_tokens = ctx.budget.summary_output_tokens
      )
      // 校验摘要完整性（借鉴 Pi）：截断或报错的摘要绝不落盘覆盖上下文！
      if resp.error == null and resp.finish_reason == "stop" and resp.content.trim() != "":
        return commit_compaction_with_race_guard(ctx, storage, cut_idx, snapshot_last_seq, resp.content, "llm_summary")
      if resp.error != null and resp.error.kind != "context_overflow":
        break   // 非溢出错误直接转 Stage 3 兜底

  // Stage 3：不依赖 LLM 的确定性兜底（借鉴 Cline basic-compaction.ts + OpenCode 5 级渐进裁剪）
  return deterministic_basic_compact(ctx, storage, snapshot_last_seq)

// === 确定性兜底（绝对不调用 LLM，永不爆窗、永不挂死） ===
function deterministic_basic_compact(ctx, storage, snapshot_last_seq):
  // 1. 丢弃所有旧的多模态附件（图片/PDF/音频），仅保留最新 1 条 user 消息的附件
  // 2. 合并相邻 user 消息，防止连续 user 角色违背模型约束
  // 3. 仅完整保留最近 3 条 assistant 文本与最近安全回合内的配对消息
  // 4. 更老的工具活动浓缩为单条 <SYSTEM_NOTICE> 列出调用工具名、文件引用与错误摘要
  // 5. 最老的 exchange 按 5 级逐级压扁（完整→截断输出→去输出→仅用户文本→省略），但最新 exchange 永不省略！
  // 6. 所有 artifact_ref 与硬性约束文件指针必须保留
  notice = build_deterministic_summary(dropped_messages)
  return commit_compaction_with_race_guard(ctx, storage, safe_cut, snapshot_last_seq, notice, "deterministic_basic")

// === 竞态保护提交：绝不丢失压缩期间到达的新消息 ===
function commit_compaction_with_race_guard(ctx, storage, cut_idx, snapshot_last_seq, summary_text, strategy):
  covered_through_seq = ctx.messages[cut_idx - 1].seq
  // 找出压缩期间并发追加的新消息（seq > snapshot_last_seq）及安全切点之后的原文（seq > covered_through_seq）
  tail_messages = ctx.storage.list_messages(ctx.scope, ctx.session_id, { after_seq: covered_through_seq })
  compaction_msg = SessionMessage(
    role = "compaction",
    parts = [{ type: "text", ordinal: 0, text: summary_text }],
    compaction_meta = { covered_through_seq, strategy, artifact_refs: extract_refs(summary_text) }
  )
  // 原始事件日志与旧消息绝不删除！仅更新活跃窗口视图指针
  storage.append_event("compaction.completed", { strategy, covered_through_seq, preserved_tail_count: len(tail_messages) })
  storage.append_message(ctx.scope, ctx.session_id, compaction_msg)
  ctx.replace_active_window([compaction_msg] + tail_messages)
  return CompactionResult(ok=true, stage=strategy)
```

### 3.5 多模态（图片 / PDF / 音频 / 视频）Token 预算与分级降采

参考 OpenCode v2 实测口径（图片 `1_500`、PDF `2_000`、音频 `650`、视频 `500` base64 chars/token；Pi 单图估算 `4_800` chars ≈ `1_200` tokens）与 `MAX_MEDIA_RECOVERIES = 4`：

| 模态 | 保守估算口径 | 分级降采策略（由轻到重） | 恢复/卸载原则 |
| --- | --- | --- | --- |
| **图片** | `1_200–1_500` tokens/张（高分大图按模型 tile 计） | L0 原图 → L1 缩至长边 `1024px` / JPEG q=75 → L2 缩至 `512px` 灰度 → L3 替换为 `[image offloaded: artifact_ref, caption]` | 保留原图在 `ArtifactStore`；仅最新 1–2 轮保留高清，历史图片自动降为引用 |
| **PDF 文档** | `2_000` tokens/页（含视觉渲染时） | L0 目标页图像 → L1 纯文本提取 → L2 仅保留目录 + 指定页码范围 + `artifact_ref` | 严禁一次性把整本 100 页 PDF 渲染为图片塞进上下文 |
| **音频** | `650` tokens/分钟（按实际估算修正） | L0 原始片段 → L1 转录文本（带时间戳） → L2 摘要 + `artifact_ref` | 原始音频落盘，上下文优先保留紧凑时间戳转录 |
| **视频** | 按采样帧数 × 单帧图片预算计 | L0 1 FPS 低分辨率帧 → L1 关键帧/0.2 FPS → L2 仅转录文本 + 关键帧 `artifact_ref` | 设硬性单次请求媒体总预算（建议 ≤ 上下文窗口 20%），超限触发 `MediaLimit` 逐级裁剪最老媒体（最多 4 轮） |

---

## 4. 正反例对比

### 反例（Bad）：破坏缓存前缀 + 拆散配对 + 无兜底摘要

```ts
// ❌ 1. 每次请求在 system prompt 里塞当前时间，KV-Cache 命中率直接归零
// ❌ 2. 切 plan 模式删掉写工具，同样炸穿缓存
// ❌ 3. 简单 messages.slice(-10)，大概率把 tool_call 和 tool_result 拆开报 400
// ❌ 4. 换用另一套 system prompt + 空 tools 发摘要请求，冷缓存贵到爆炸
function badBuildRequest(session) {
  const sys = `You are a helpful agent. Current time: ${new Date().toISOString()}`;
  const tools = session.mode === "plan" ? readOnlyTools : allTools;
  const msgs = session.messages.length > 20 ? session.messages.slice(-10) : session.messages;
  return { system: sys, tools, messages: msgs };
}
```

### 正例（Good）：冻结前缀 + `<system-reminder>` 追加 + 安全切点 + 同前缀摘要 + 确定性兜底

```ts
// ✅ 1. system、sorted canonical tools、静态项目上下文在会话启动时冻结
// ✅ 2. 时间变化与模式切换一律以末尾 <system-reminder> 追加，工具列表不变
// ✅ 3. 大工具输出入库即落盘，上下文仅留边界安全的预览 + artifact_ref
// ✅ 4. 压缩复用原前缀吃满缓存，覆盖水位线保护新消息，失败回退确定性 basic 压缩
function goodBuildRequest(ctx: ContextManager) {
  const active = ctx.get_active_window_excluding_display_only();
  return {
    system: ctx.frozen_prefix.system_prompt,
    tools: ctx.frozen_prefix.frozen_tools, // canonical sorted JSON
    messages: [ctx.frozen_prefix.project_static_message, ...active],
  };
}
function onModeChange(ctx: ContextManager, nextMode: "normal" | "plan_readonly") {
  ctx.session.mode = nextMode; // 由 PermissionGuard 代码强制执行！
  ctx.append_system_reminder(`<system-reminder>Mode changed to ${nextMode}. Write/destructive tools are blocked by policy.</system-reminder>`);
}
```

---

## 5. 分步施工指南

1. **实现 `stable_serialize` 与 `FrozenContextPrefix`**：冻结 `system_prompt`、按 `name` 排序的 `frozen_tools`、静态项目上下文与 `prefix_hash`，并加入回归断言阻止动态字段（如时间戳）混入前缀。
2. **实现动态状态追加器**：封装 `append_system_reminder(text)`（处理时间更新、文件变动、Plan 模式切换、权限提示）与可选的 `ToolDeltaPart`（仅在必须动态挂载 MCP 工具时使用）。
3. **实现 `truncate_and_offload` 与 `read_artifact` 工具**：支持 `head` / `tail` / `head_tail` 三模式、UTF-8 字符边界安全切分、单行超长保护，确保截断说明与 `artifact_ref` 位于保留边界。
4. **实现 Token 估算器与 `should_compact`**：结合实测 `input_tokens` 与增量估算（含 `0.15` 误差余量与 `4x` 防失真上限），纳入图片/PDF/音频/视频预算。
5. **实现三阶段压缩引擎**：按第 3.4 节依次完成 `find_safe_cut_index` → Stage 1 旧工具输出裁剪 → Stage 2 同前缀结构化摘要（读取 [`../assets/compaction-prompt.md`](../assets/compaction-prompt.md)，校验 `finish_reason == "stop"` 且非空，含 `SHRINK_STEPS`）→ Stage 3 确定性兜底 `deterministic_basic_compact`。
6. **实现竞态保护与硬约束外置检查**：按 `covered_through_seq` 保留压缩期间到达的新消息，确保原始事件日志未被删除；可选验证“全新工作者仅读摘要能否继续任务”。

---

## 6. 硬性验收门禁

全部通过方可进入 [04 工具与权限](./04-tools-permissions-and-security.md)：

- [ ] **KV-Cache 前缀字节稳定断言**：连续运行 5 轮，中途注入时间变化、文件变更与 `plan_readonly` 模式切换 → 相邻请求 `system_prompt`、序列化后的 `tools` 以及已有消息前缀**逐字节完全一致**，新内容仅出现在末尾。
- [ ] **JSON 键序稳定性断言**：以不同属性插入顺序注册相同 `ToolDef` → 生成的 `prefix_hash` 与序列化字符串完全相同。
- [ ] **大输出落盘与 UTF-8 安全断言**：传入包含中文、Emoji 与超长单行的 >60KB 文本 → 上下文中无乱码替换符（`U+FFFD`），保留边界含 `artifact_ref`，通过 `read_artifact` 能完整取回逐字节一致的原文。
- [ ] **不拆散工具配对断言**：把 `keep_recent_tokens` 刻意设在 `assistant(tool_calls)` 与 `tool_result` 中间 → `find_safe_cut_index` 自动回退到干净边界，压缩后无孤立 `tool_result` 或缺失配对的 `tool_call`。
- [ ] **同前缀摘要断言**：Mock 记录压缩请求 → 其 `system`、`tools` 与前置历史与前一轮普通请求完全一致，[`../assets/compaction-prompt.md`](../assets/compaction-prompt.md) 指令仅追加在末尾。
- [ ] **截断摘要拒绝与确定性兜底断言**：Mock 让摘要请求返回 `finish_reason: "length"` 及反复返回 `context_overflow` → 残缺摘要绝不写入；最终成功回退 `deterministic_basic_compact`，会话未崩溃、未丢失最新用户消息与 `artifact_ref`。
- [ ] **竞态新消息保护断言**：在摘要请求进行中向存储写入一条新用户纠正消息 → 压缩提交后，该纠正消息完整保留在 `compaction` 消息之后，未丢失。
- [ ] **原始日志无损断言**：执行 Stage 1 + Stage 2 + Stage 3 后，事件日志和旧消息仍可完整读取。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制要求 |
| --- | --- |
| “把当前日期时间放进 `system_prompt` 最顶部，模型看得更清楚。” | 这会让跨分钟/跨请求缓存全部失效。必须把时间变化放到末尾追加的 `<system-reminder>` 里。 |
| “切到只读模式就把 `write`/`shell` 从 `tools` 列表里移除，更安全。” | 工具定义在对话历史之前，删工具会炸穿全部 KV-Cache，且**不能**替代权限检查。必须保持工具列表不变，用权限层拦截 + 末尾提示。 |
| “做摘要时新开一个无工具的短提示词请求，省得带着旧工具定义。” | 你以为省了工具定义，实际损失了整段历史数十万 tokens 的缓存命中。必须复用原 `system + tools + history` 前缀只在末尾追加压缩指令。 |
| “LLM 摘要报错了就直接把异常抛给用户，让他重新开会话。” | 这意味着长任务彻底不可恢复。必须实现**不依赖 LLM 的确定性兜底压缩**（参考 Cline `basic-compaction.ts`）。 |
| “摘要模型返回了一半被 `length` 截断，凑合用着总比没有强。” | 残缺摘要会永久丢掉关键约束、文件路径和下一步。必须校验 `finish_reason == "stop"` 且非空，否则丢弃并降级。 |
| “为了省事，在压缩时给未完成的工具调用伪造一条空 `tool_result`。” | 这会欺骗模型以为工具已经执行完毕。未完成调用必须按状态标注 `[pending/unknown_outcome]`，绝不伪造结果。 |

---

## 8. 上层扩展接口

1. **压缩提示词定制**（[`../assets/compaction-prompt.md`](../assets/compaction-prompt.md)）：业务层可扩展行业专属保留节（如法务条款 ID、财务单据号），但不得删除默认必含节（目标、硬约束、决策、已完成/进行中/阻塞、下一步、关键文件与产物引用）。
2. **后台预计算插件**：对超长交互会话，可开启后台预计算策略（参考 OpenCode v2：距上限 `60_000` tokens 且缓存剩余 `>30s` 触发；尾巴超预算 `40%` 失效；连败 2 次暂停），不改变主循环接口。
3. **动态工具差分桥接**（供 [09 MCP、插件与 Hooks](./09-mcp-plugins-and-hooks.md)）：延迟加载的 MCP 工具通过 `ToolDeltaPart`（`added/removed`）挂在末尾，既支持按需工具扩展又不破坏首部缓存。
4. **硬约束文件持久化**（供 [06 记忆与 Skills](./06-memory-skills-and-knowledge.md)）：业务层的不可丢失约束和计划文件应存放在独立文件/记忆槽中，由压缩后模板引回或按需读取，避免反复摘要漂移。
5. **缓存观测指标**（供 [14 评测与运维](./14-evals-observability-and-production-ops.md)）：每次请求向事件日志输出 `cache_hit_ratio = cache_read / (input + cache_read + cache_write)` 与 `prefix_hash`，用于配置缓存退化告警。
