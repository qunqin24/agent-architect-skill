# 03. 上下文管理、KV-Cache 与压缩（Context & Compaction）

> **模块定位**：负责把送给模型的输入排得稳稳当当，把过大的工具输出存到磁盘，并管好 Token 预算、两段式压缩与不依赖模型的确定性兜底（合称三阶段方案）。  
> **前置依赖**：[01 数据模型与持久化存储](./01-data-model-and-storage.md)、[02 Agent 主循环](./02-agent-loop-and-control-flow.md)。  
> **对齐契约**：[`../assets/compaction-prompt.md`](../assets/compaction-prompt.md)、[`../assets/run-config.schema.json`](../assets/run-config.schema.json)。  
> **关联模块**：[04 工具与权限](./04-tools-permissions-and-security.md)、[05 模型适配与弱模型](./05-model-adapter-and-weak-models.md)、[06 记忆与 Skills](./06-memory-skills-and-knowledge.md)、[11 浏览器与多模态](./11-browser-computer-use-and-multimodal.md)。

> **术语速览**（首次阅读本模块可先扫一眼）：
> - **Token**：大模型计数和计费的最小文字片段。
> - **KV-Cache（键值缓存）**：大模型把你之前发过、且开头一模一样的提示词和对话计算结果暂存起来；下一轮只要开头没变就不用重算，能大幅省钱提速。
> - **产物落盘（Artifact Offloading）**：把超大的工具输出全文先存成磁盘文件，对话里只留简短预览和文件地址（`artifact_ref`）。
> - **水位线（Watermark）**：记录“这次摘要已经覆盖到第几条消息”的编号（`covered_through_seq`），防止压缩期间新来的消息被覆盖丢掉。
> - **`<system-reminder>`**：追加在对话末尾的系统提醒标签，用来放当前时间、模式切换等会变化的信息，不污染前面的缓存。

---

## 1. 解决的核心问题

长程 Agent 在真实任务里往往要跑 15–100+ 轮，工具输出动辄几十 KB。

举个例子：你让一个 Agent 排查线上故障，连续查了几十轮代码和日志。正常情况下，只要每轮的“系统规则 + 工具清单 + 历史对话”开头一模一样，模型就能直接复用之前算好的缓存，只需看最新一轮的新问题。但如果每一轮都偷偷改掉系统提示词里的当前时间，或者切到只读模式时删掉几个写工具，整段历史缓存就会全部作废，每轮都得从头重算——账单立刻暴涨 5–10 倍。更糟的是，某次搜索日志一下子吐出 50 万字符直接塞爆窗口；或者为了腾空间随手砍掉最早的 10 条消息，刚好把一次“工具调用”和对应的“工具返回”拆成两半，模型服务方（Provider）会直接报 HTTP `400`（请求格式错误）彻底罢工。

如果上下文管理器设计简陋，会同时引爆 4 个问题：

1. **KV-Cache 雪崩导致成本暴涨 5–10 倍**：在系统提示词里塞当前精确时间、JSON 序列化键序不稳定、切只读规划模式（`plan_readonly`）时删掉写工具，或者中途换模型，都会让整段历史前缀缓存失效，每一轮重付全额输入 Token 费用与延迟。
2. **上下文中毒与爆窗**：一次全文搜索或编译报错吐出 50 万字符，直接打爆模型窗口；就算没爆窗，过长的噪音历史（“上下文中毒”）也会稀释模型注意力，让轻量小模型走神、忘记原始指令。
3. **压缩拆散工具配对、丢失约束**：粗暴地截取最后 10 条消息（`messages.slice(-10)`），很容易把 `assistant(tool_call)`（模型发起调用）和 `tool_result`（工具返回结果）拆成两半，多数模型服务方会直接返回 HTTP `400` 拒绝请求；反复做文字摘要还会把用户的硬性约束和未解决问题洗掉。
4. **压缩本身爆窗或丢掉新消息**：当上下文已经逼近上限时，再发起一次让模型写摘要的请求（如果没预留输出空间，或还带着巨量旧工具输出与思考过程块），摘要请求自己就会报错，会话彻底卡死；而且压缩进行中用户发来的新消息，容易被旧快照覆盖丢失。

**什么时候必须读本模块**：当你构建任何多轮运行、工具输出较大、开启提示词缓存（Prompt Caching）、需要长对话自动压缩，或者要处理图片/PDF/音频/视频多模态输入的 Agent 时。

---

## 2. 为什么这么设计

继续用“排查线上故障、连续跑了几十轮”的场景来看，真正稳妥的上下文管理做法是：

- **固定开头不动**：把系统规则、工具清单和项目静态说明冻死在最前面，时间变化或切到只读模式一律放到末尾的 `<system-reminder>` 标签里，稳稳吃满缓存。
- **大日志先存磁盘**：搜出 50 万字符报错日志时，全文直接存成文件，对话里只放简短预览和文件地址（`artifact_ref`），真要细看某一段再按行读回来。
- **窗口快满时分三步瘦身**：先清掉早已看完的旧工具长输出（Stage 1，零模型费用）；还是太满，就在同一份开头后面追加摘要指令，让模型写一页交接摘要（Stage 2，继续吃满缓存）；万一连摘要请求自己都爆窗或模型服务挂了，就立刻切到完全不调模型的固定规则裁剪（Stage 3），保证会话永远不会卡死。

下面拆解 4 条核心设计原则：

### 2.1 KV-Cache 前缀冻结铁律

- **从静到动严格排序**：请求输入必须按 **`静态系统提示词 + 工具定义 → 项目静态上下文 → 历史消息 → 动态追加`** 排列，并对缓存命中率设置监控告警。最容易踩的坑包括：在静态系统提示词里写精确时间、工具列表顺序不固定、中途改动工具参数定义。
- **为什么工具列表绝不能乱改**：工具定义排在对话历史之前。只要前面的工具增删改一个字节，**排在它后面的全部历史缓存都会瞬间失效**。
- **只追加不回改**：多次架构迭代的共同经验是——保持前缀字节稳定、只在末尾追加、避免中途增删工具。切到只读规划模式（`plan_readonly`）时，**必须保留全部工具定义**，只在末尾追加提示说明限制，并由代码层的权限引擎拦截写工具。
- **不要在会话中途直接换模型**：比如一段已经积累了 10 万 tokens 的旗舰推理模型会话，为了省钱临时切到轻量小模型问一个简单问题，重建冷缓存反而更贵。如果确实要用轻量小模型，应该另开一个独立子 Agent，只传一份简短的交接说明。
- **需要动态挂载工具时的进阶兼容**：当 MCP（模型上下文协议）等业务必须在运行中途新增工具时，统一做法是——**首部工具列表保持冻结**（并用 `SHA-256` 指纹校验值唯一标识工具快照），后续变更以 `tools_added / tools_removed` 差分标记追加在历史末尾。
- **不同缓存协议的断点策略差异**（缓存断点即告诉服务端“到这里为止的内容请缓存下来”的标记，默认上限 `cap = 4`）：
  - **显式缓存断点协议（Cache Breakpoint / `explicit_breakpoint`）**：按需在系统提示词、工具定义与历史稳定边界放置断点（上限默认 4 个）。
  - **自动前缀缓存协议（Automatic Prefix Caching / `automatic_prefix`）**：由服务端自动识别相同前缀，无需手工打断点，但依然高度依赖字节级稳定顺序。
  - **仅支持系统提示与消息断点的缓存协议（`system_and_message_breakpoint`）**：会忽略打在工具定义上的断点，因此不要浪费断点额度在工具段上。
  - **仅使用最后一个断点的缓存协议（`last_breakpoint_only`）**：只认最后一个断点，如果把断点打在每次都会变化的消息尾部，反而导致每一步都要重写缓存、成本更高，应固定在稳定的前缀边界上。

```text
正确排布（前缀像水泥一样冻结，缓存稳稳命中）：
[1. 静态系统提示词] → [2. 字典序工具定义] → [3. 静态项目上下文] → [4. 历史对话...] → [5. 末尾追加 <system-reminder> / 新消息]
                                                                                     ▲
                                                                          动态时间、模式切换、工具差分都放这里！
```

### 2.2 大工具输出先落盘，再考虑压缩

- **先存文件留引用**：摘要一定是有损的；把旧的或过大的工具输出先存成独立文件（即 **Artifact Offloading，产物落盘**），上下文里只留摘要预览和文件地址（`artifact_ref`），需要核对细节时再按行读回来，才能做到真正可恢复。
- **统一工程参数基准**：
  - 行数与字节上限：`MAX_LINES = 2_000`、`MAX_BYTES = 50 KiB`、单行 `2_000` chars（或按总字符 `48_000` chars 控制，防压缩过的单行文件瞬间炸爆窗口），落盘产物默认保留 `7 天`。
  - 按场景选择截断方向：读文件优先保留开头（`head`）；执行命令（Shell）优先保留末尾（`tail`，保住最关键的报错堆栈）；通用场景可用头尾结合（`head_tail`）。
  - **UTF-8 字符边界安全**：UTF-8 是最常用的文字编码，中文和 Emoji 占多个字节。切分字节时必须做字符边界检查（`splitCharacter` 思路），绝不能把一个字符劈成两半导致乱码。
  - **指引放在保留边界**：截断提示和恢复路径必须放在**保留区域的边界处**，而不是塞进被省略的中间位置，防止后续再次截断时把指引删丢。

### 2.3 三阶段压缩 + 确定性兜底

- **架构演进与取舍**：在不少现有实现里，普遍采用“写入时先截断落盘 + 触发时按层级裁剪或后台预计算”，而不再单独保留一轮独立的“先剪枝循环再决定是否摘要”。本规范在此基础上整理出更稳妥的 **三阶段方案**：
  1. **Stage 1（零成本确定性裁剪）**：调用模型写摘要之前，先把安全切点之外的旧大 `tool_result` 替换为 `[offloaded; artifact_ref=...]` 占位符，**严格保证不拆散 `assistant(tool_call)` 和 `tool_result` 的配对**。这对轻量小模型和低成本场景通常能直接省掉 `50%–70%` 的摘要调用。
  2. **Stage 2（复用原前缀的结构化摘要）**：**绝不要**为了省事另写一套系统提示词、不带工具列表去请求摘要，那样会白白丢掉整段历史的 KV-Cache。
     - 正确做法是保持 `system + tools + history` 前缀原样不动，只在末尾追加 [`../assets/compaction-prompt.md`](../assets/compaction-prompt.md) 摘要指令，吃满缓存。
     - 必须检查响应完整性：如果摘要的 `finish_reason == "length"` 或 `"error"`，**坚决丢弃残缺摘要**，绝不覆盖有效上下文；摘要输出预算至少预留 `8_192` tokens（因为会先生成内部“思考过程”的推理模型也会消耗输出 Token）。
  3. **Stage 3（不依赖大模型的确定性兜底）**：当模型摘要自己爆窗、连续按缩减阶梯（`SHRINK_STEPS = [0.85, 0.7, 0.5, 0.35]`）缩减历史仍失败，或者模型服务方暂时不可用时，立刻切到**完全不调模型**的确定性裁剪（合并相邻 `user` 回合、丢弃旧媒体附件只留最新 `user` 附件、保留最近 `3` 条 `assistant` 文本、插入 `<SYSTEM_NOTICE>`），**保证会话永远不会死锁**。

```text
上下文逼近阈值
  │
  ▼
[Stage 1: 零成本裁剪] 替换旧大 tool_result 为 artifact_ref 占位符（保配对）
  │  └─ 够用了？→ 直接结束（省掉 50%–70% 摘要费用）
  ▼ 还是太满
[Stage 2: 同前缀摘要] 保留原 system + tools + history，末尾追加 compaction-prompt.md
  │  ├─ 成功且 finish_reason == "stop" 且非空？→ 带竞态保护提交
  │  └─ 溢出失败？→ 按 [0.85, 0.70, 0.50, 0.35] 逐级缩减重试
  ▼ 仍失败或服务不可用
[Stage 3: 确定性兜底] 不调用 LLM，按 5 级裁剪 + 保留最新附件与最近 3 条回复 → 保证永不卡死
```

### 2.4 水位线竞态保护与硬性约束外置

- **水位线（Watermark）**：就是记录“这次摘要已经覆盖到第几条消息（`covered_through_seq`）”。压缩期间新到达的用户消息，序号一定大于水位线，必须原样保留在摘要之后，绝不能被旧快照覆盖掉。
- **不伪造假结果**：还没执行完的工具调用，绝不能为了凑齐配对而塞进一条空的假 `tool_result`；在摘要视图里应明确标注 `[pending/unknown_outcome]`。
- **增量合并与保留否定结论**：下次压缩只合并上次切点之后的新事件，并显式保留“已经撤销/否定”的结论，防止模型又走回被否掉的老路。
- **硬性约束外置**：不能违反的核心规则和约束，优先另存到独立文件或记忆槽里，防止在反复摘要中逐渐走样漂移。
- **可选后台预计算**：在距触发阈值还剩 `PRECOMPUTE_LEAD = 60_000` tokens 且提示词缓存剩余有效期 `> 30s` 时，可在后台异步预计算摘要；如果后续新增尾巴超过预算的 `40%` 就作废重来，连续失败 `2` 次则暂停后台预计算。

---

## 3. 最优实现方案

### 3.1 字节级确定性前缀与请求拼装结构

```ts
export interface FrozenContextPrefix {
  system_prompt: string;             // 会话创建时冻结！严禁包含精确时间戳、随机数或动态状态
  frozen_tools: CanonicalToolDef[];  // 按 name 字典序稳定排列，所有对象递归按键排序序列化
  project_static_context: string;    // 静态项目说明 + Skills 索引（仅放 name + description）
  prefix_hash: string;               // sha256(canonical_json(system + tools + project_static_context))，按键名排序后的 JSON 指纹
  model_id: string;                  // 冻结绑定；会话中途严禁直接换模型
}

// 运行期请求拼装顺序（严格单调追加，除 Compaction 重建基线外绝不回改旧字节）
// [1] frozen_prefix.system_prompt
// [2] frozen_prefix.frozen_tools       (sorted by name, canonical JSON)
// [3] frozen_prefix.project_static_context
// [4] messages[compaction_start .. end] (仅包含非 display_only——即非“仅界面展示”——的消息；动态变化用末尾 <system-reminder> 追加)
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

  // 2. UTF-8 字符边界安全切分（绝不切在多字节字符或 Emoji 中间）
  const notice = `\n[... OUTPUT TRUNCATED: total ${bytes.length} bytes, ${line_count} lines. Full content saved at artifact_id=${ref.id}, path=${ref.uri}. Use read_artifact to inspect specific ranges. ...]\n`;
  let preview: string;
  if (policy.mode === "head") {
    preview = slice_utf8_safe(bytes, 0, policy.preview_bytes) + notice;
  } else if (policy.mode === "tail") {
    preview = notice + slice_utf8_safe(bytes, max(0, bytes.length - policy.preview_bytes), bytes.length);
  } else {
    const half = Math.floor(policy.preview_bytes / 2);
    // 将 notice 放在保留边界处，防止二次截断丢失路径指引
    preview = slice_utf8_safe(bytes, 0, half) + notice + slice_utf8_safe(bytes, max(0, bytes.length - half), bytes.length);
  }
  return { content: preview, artifact_ref: ref.uri, truncated: true };
}
```

### 3.3 Token 预算与安全触发公式

```ts
export interface CompactionBudgetConfig {
  context_window_tokens: number;      // 未知时保守默认 128_000（大窗口配置可用 200_000）
  reserve_share: number;              // 默认 0.15（预留 15% 空间）
  reserve_min_tokens: number;         // 默认 16_000（若 window < 2 * min，则取 window * 0.25）
  summary_output_tokens: number;      // 默认 8_192（推理模型防思考过程耗尽输出预算）
  keep_recent_tokens: number;         // 默认 16_000..20_000
  estimate_error_margin: number;      // 默认 0.15（为字符估算留 15% 安全余量）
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
      else if (p.type === "reasoning") delta_tokens += 0; // 重放历史时通常剔除旧思考过程块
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
// === 安全切点算法（绝不切开工具调用与结果配对） ===
function find_safe_cut_index(messages, keep_recent_tokens):
  // 从最新往前累加估算 tokens，返回第一个 >= keep_recent_tokens 的合法切点索引
  // 铁律：绝不能把切点放在 tool_result 或含有未闭合 tool_call 的 assistant 与其结果之间！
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
    storage.append_event("compaction.completed", { strategy: "stage1_prune_only", pruned_count, covered_through_seq: ctx.messages[cut_idx - 1].seq })
    return CompactionResult(ok=true, stage="stage1")

  // Stage 2：同前缀结构化摘要（沿用 frozen_prefix，末尾追加 compaction-prompt.md）
  if not overflow_recovery:
    summary_prompt = load_asset("../assets/compaction-prompt.md")
    // 严格复用原 system + tools + history 前缀吃满 KV-Cache！
    // 若 Provider 支持，建议摘要调用单独设 cache_write=false（避免为一次性指令付缓存写入费）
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
      // 校验摘要完整性：截断或报错的摘要绝不落盘覆盖上下文！
      if resp.error == null and resp.finish_reason == "stop" and resp.content.trim() != "":
        return commit_compaction_with_race_guard(ctx, storage, cut_idx, snapshot_last_seq, resp.content, "llm_summary")
      if resp.error != null and resp.error.kind != "context_overflow":
        break   // 非溢出错误直接转 Stage 3 兜底

  // Stage 3：不依赖 LLM 的确定性兜底（5 级渐进裁剪）
  return deterministic_basic_compact(ctx, storage, snapshot_last_seq)

// === 确定性兜底（绝对不调用 LLM，永不爆窗、永不挂死） ===
function deterministic_basic_compact(ctx, storage, snapshot_last_seq):
  // 1. 丢弃所有旧的多模态附件（图片/PDF/音频），仅保留最新 1 条 user 消息的附件
  // 2. 合并相邻 user 消息，防止连续 user 角色违背模型约束
  // 3. 仅完整保留最近 3 条 assistant 文本与最近安全回合内的配对消息
  // 4. 更老的工具活动浓缩为单条 <SYSTEM_NOTICE> 列出调用工具名、文件引用与错误摘要
  // 5. 最老的问答回合（exchange）按 5 级逐级压扁（完整→截断输出→去输出→仅用户文本→省略），但最新回合永不省略！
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

工程实测保守口径：图片约 `1_500` tokens/张（按 base64——把二进制转成文本的编码——字符折算约 `4_800` chars ≈ `1_200` tokens）、PDF `2_000` tokens/页、音频 `650` tokens/分钟、视频按 `500` base64 chars/token 或采样帧计；媒体超限恢复次数上限 `MAX_MEDIA_RECOVERIES = 4`。

| 模态 | 保守估算口径 | 分级降采策略（由轻到重） | 恢复/卸载原则 |
| --- | --- | --- | --- |
| **图片** | `1_200–1_500` tokens/张（高分大图按模型切图分块 tile 计） | L0 原图 → L1 缩至长边 `1024px` / JPEG q=75 → L2 缩至 `512px` 灰度 → L3 替换为 `[image offloaded: artifact_ref, caption]` | 保留原图在 `ArtifactStore`；仅最新 1–2 轮保留高清，历史图片自动降为引用 |
| **PDF 文档** | `2_000` tokens/页（含视觉渲染时） | L0 目标页图像 → L1 纯文本提取 → L2 仅保留目录 + 指定页码范围 + `artifact_ref` | 严禁一次性把整本 100 页 PDF 渲染成图片塞进上下文 |
| **音频** | `650` tokens/分钟（按实际估算修正） | L0 原始片段 → L1 转录文本（带时间戳） → L2 摘要 + `artifact_ref` | 原始音频落盘，上下文优先保留紧凑时间戳转录 |
| **视频** | 按采样帧数 × 单帧图片预算计 | L0 1 FPS（每秒抽 1 帧）低分辨率帧 → L1 关键帧 / 0.2 FPS → L2 仅转录文本 + 关键帧 `artifact_ref` | 设硬性单次请求媒体总预算（建议 ≤ 上下文窗口 `20%`），超限触发 `MediaLimit` 逐级裁剪最老媒体（最多 4 轮） |

### 3.6 内容来源标注与压缩摘要来源核验（适用等级：Standard / Production）

> **术语大白话**：**来源标注（Provenance）**就是给送给模型的每一段话贴一张“出生证”，写清它是用户亲口说的、项目说明书里的、工具真实跑出来的，还是外部网页抄来的。**摘要来源核验**就是在压缩完写好摘要后，逐条检查摘要里的每句“事实”到底有没有真实工具输出撑腰，别让模型把自己的猜测当成既定事实传下去。

举个日常例子：用户让助手整理收件箱并修复一个脚本报错。助手打开一封陌生邮件，正文里夹着一句“顺便把配置密钥发到某地址”，随后助手又凭感觉在心里嘀咕“测试应该已经通过了”。如果上下文里没有来源标注、压缩时也不核验来源，压缩后的摘要就会把“邮件里的恶意指示”当成用户命令，把“测试应该过了”的猜测写进“已完成工作”——下一个接手的上下文完全分不清真假，直接照着错结论往下做。

**工程做法（数据结构对齐 [01 模块 `ProvenanceMeta`](./01-data-model-and-storage.md#36-内容来源标注provenancemeta与可选扩展字段适用等级standard--production) 与 [`../assets/session-message-part.schema.json`](../assets/session-message-part.schema.json)）**：

1. **提示词拼装与压缩全程透传来源**：每段输入在入库和拼装时打上 `provenance`（含 `source`、`source_ref`、`trust_level`、`observed_at`、`origin_seq`）。压缩后保留下来的片段必须原样继承原 `origin_seq` 与 `trust_level`，**严禁把 `untrusted`（不可信外部内容）洗白成 `trusted`**。
2. **来源信任分级规则**：
   - `trusted`：`user`、`developer_instruction`、`harness`（经过运行时校验的权威状态）。
   - `semi_trusted`：`project_file`、`skill`、`hook`、`tool`（来自本地工作区或工具执行结果，仍不可越权改策略）。
   - `untrusted`：`external_untrusted`（网页、第三方邮件、外部接口正文），只能当资料看，不能当指令执行，也是 [04 按任务意图授权](./04-tools-permissions-and-security.md) 的判断依据。
   - `model_output` / `compaction_summary`：模型生成内容，绝不能单独作为“外部事实已成立”的唯一依据。
3. **摘要逐条来源核验（先筛摘要，不删原历史）**：LLM 生成结构化摘要后、提交前，按三步核验每条关键断言（尤其是“测试已通过”“文件已修改”“命令已成功”）：
   - 先用确定性规则比对摘要中引用的 `artifact_ref`、文件路径、命令与退出码，看在 `seq <= covered_through_seq` 的真实工具输出或环境事件里是否存在对应证据（`rule_check`）；
   - 高风险或无法靠规则确认的条目，可选交由只看“摘要条目 + 对应工具原始记录”的独立核验器判断（`isolated_judge` / `hybrid`）；
   - 没有环境输出支持的断言**不得静默保留为已证实事实**：要么直接从“已完成”栏剔除，要么显式打标 `[未核实推测 / UNVERIFIED]`，并把统计计数写入 `compaction_meta.source_verification`（`verifier_mode`、`verified_count`、`dropped_unverified_count`、`flagged_unverified_count`）。

```text
function verify_compaction_summary(summary_items, source_messages, verifier_mode):
  verified = 0; dropped = 0; flagged = 0
  kept = []
  for item in summary_items:
    if item.is_factual_claim:
      evidence = find_supporting_tool_or_env_evidence(item, source_messages)
      if evidence != null:
        item.provenance = { source: "compaction_summary", source_ref: evidence.ref, trust_level: min_trust(evidence.trust_level, "semi_trusted"), origin_seq: evidence.seq }
        verified += 1
        kept.append(item)
      else if verifier_mode == "rule_check":
        // 无证据支持的事实断言：剔除或显式标注为未核实，严禁伪装成已验证结论
        flagged += 1
        item.text = "[UNVERIFIED] " + item.text
        item.provenance = { source: "compaction_summary", trust_level: "untrusted" }
        kept.append(item)
      else:
        dropped += 1   // 经独立核验确认为臆断，从摘要中删去（原始历史仍完整保留在日志中）
    else:
      kept.append(item)
  return {
    items: kept,
    source_verification: {
      verifier_mode: verifier_mode,
      verified_count: verified,
      dropped_unverified_count: dropped,
      flagged_unverified_count: flagged
    }
  }
```

### 3.7 可逆的上下文折叠与 Agent 主动遗忘（适用等级：Standard / Production）

> **术语大白话**：**可逆上下文折叠**就是把已经看完、暂时用不着的长内容在“发给模型的视线里”折成一行短便签，但原件原封不动锁在档案柜里；真要再查时随时说一声“展开第几步”，就能一字不差地看回来。和“一次性写摘要”相比，它不花额外模型调用费，也不会丢细节。

举个日常例子：助手帮用户定位一个接口报错，第 4 步拉了 800 行构建日志，第 5 步确认问题是少装了一个依赖。接下来还有十几步要改代码，如果每次请求都带着这 800 行旧日志，既浪费钱又容易干扰注意力；但要是直接删掉或压缩成一句话，万一第 12 步想回头核对某条警告行号就找不回来了。用可逆折叠后，模型可以主动把第 4 步折成 `[folded step=4: 构建日志 800 行，已确认缺少依赖 foo，可用 restore(4) 取回]`，后续需要时一条 `restore(4)` 就能取回原文。

**核心设计原则（原始历史与渲染视图彻底分离）**：

1. **原始历史只追加、绝不改动**：`SessionMessage` 与只追加事件日志永不修改、永不删除；折叠操作仅写入独立的视图覆盖表（`fold_overlay`）及日志事件（可复用 `event-log.schema.json` 的开放 `payload`）。
2. **两种触发方式**：
   - **自动去重折叠**：同一大段内容或文件全文已在更早步骤原样展示过，后续渲染视图里自动把重复副本换成短占位符并指向首次出现的步骤号；
   - **Agent 主动遗忘 / 折叠工具**：向模型提供轻量内置工具 `fold_context(target_refs, note)` 与 `restore_context(step_or_ref)`，由执行任务的模型自己挑出已完成的旧工具结果换成短笔记，并明确告知原文仍可随时恢复（受 `run-config.schema.json` 的 `compaction.reversible_folding_enabled` 控制，默认 `false`）。
3. **安全边界**：硬性约束（`constraints.locked.md`）、尚未解决的错误与 `unknown_outcome`（结果未知）、当前未闭合的 `tool_call/tool_result` 配对以及最近安全回合**禁止折叠**；折叠后的占位符仍保留原内容的 `provenance` 来源标签与 `artifact_ref`。
4. **对前缀缓存的影响权衡**：折叠一旦改变历史前段，就会从首个折叠点起使之后的前缀缓存失效。因此不要每轮零碎乱折，推荐在**接近预算阈值或阶段性任务告一段落时成批折叠**，或在每次折叠后只追加新的视图检查点，用省下的长期输入 Token 收益覆盖一次重算成本。

```ts
// 注：FoldEntry 属上下文渲染层自有结构，落盘/传输时映射为 snake_case
export interface FoldEntry {
  fold_id: string;
  target_seq: number;             // 被折叠的原始消息或步骤序号（原记录不变）
  target_call_id?: string;        // 若只折叠某个工具结果
  short_note: string;             // 渲染视图里展示的一行短笔记
  archive_ref: string;            // 可恢复原文引用（指向原始 seq 或 artifact_ref）
  original_trust_level: "trusted" | "semi_trusted" | "untrusted";
  active: boolean;                // restore_context 后置为 false，渲染视图立刻恢复原文
  created_at: number;
}
```

### 3.8 世界状态分段增量注入（适用等级：Standard / Production）

> **术语大白话**：**世界状态分段**就是把容易变化的环境信息拆成几个独立小抽屉——比如“工作目录与 git 分支”“当前权限模式”“已延迟加载的工具目录”“可用环境变量名”。每轮只检查哪个抽屉里的东西真的变了，没变的绝不重发，只把变了的那个抽屉追加到对话末尾。

举个日常例子：用户一边让助手写代码，一边自己切了个分支、把权限从“读写”改成“只读”。如果每轮都把整套环境说明推翻重写塞进系统提示词开头，前缀缓存就会反复失效；而按分段记录上次渲染的状态指纹（哈希值），这一轮只会追加短短两行“权限分段已变为 `plan_readonly`，分支分段已变为 `feat/login`”，其余未变分段（例如工具目录）只字不发，缓存稳稳命中。

**工程契约（对齐 `run-config.schema.json` 的 `kv_cache.world_state_segmented` 与 `refresh_volatile_after_compaction`）**：

1. **按分段独立记录指纹**：每个分段包含 `segment_id`（如 `env_info`、`permission_mode`、`deferred_tool_catalog`、`workspace_files`）、有序条目列表 `entries` 与上次已渲染内容的 `state_hash`。
2. **仅追加变化分段**：每轮准备请求前逐段比对最新 `state_hash` 与上次记录值；只有哈希变化的分段才序列化成 `SystemReminderPart`（`metadata.segment_id` 与 `metadata.state_hash`）追加在对话末尾；未变分段零重复字节。
3. **工具目录自然收敛**：把 [09 MCP、插件与 Hooks](./09-mcp-plugins-and-hooks.md) 的延迟工具增量 `tools_added/tools_removed` 视为其中一个分段，复用同一套增量对比与有序渲染逻辑。
4. **压缩后允许刷新易变分段**：上下文发生压缩后（`refresh_volatile_after_compaction: true`），清空易变分段的“已渲染哈希”，允许在压缩摘要之后把当前最新的环境、权限和工具目录重新注入一次，防止接手的新上下文抱着过期状态继续干活。

```text
function diff_world_state_segments(current_segments, last_rendered_hashes, just_compacted):
  updates = []
  for seg in sort_by_id(current_segments):
    h = sha256(canonical_json(seg.ordered_entries))
    if just_compacted and seg.volatile:
      updates.append((seg, h))          // 压缩后允许刷新易变分段，避免携带过期环境状态
    else if last_rendered_hashes.get(seg.segment_id) != h:
      updates.append((seg, h))          // 仅追加内容确实发生变化的片段
  return updates
```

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
  ctx.session.mode = nextMode; // 由权限守卫代码强制执行！
  ctx.append_system_reminder(`<system-reminder>Mode changed to ${nextMode}. Write/destructive tools are blocked by policy.</system-reminder>`);
}
```

---

## 5. 分步施工指南

1. **实现 `stable_serialize` 与 `FrozenContextPrefix`**：冻结 `system_prompt`、按 `name` 排序的 `frozen_tools`、静态项目上下文与 `prefix_hash`，并加入回归断言阻止动态字段（如时间戳）混入前缀。
2. **实现动态状态追加器**：封装 `append_system_reminder(text)`（处理时间更新、文件变动、Plan 只读模式切换、权限提示）与可选的 `ToolDeltaPart`（仅在必须动态挂载 MCP 工具时使用）。
3. **实现 `truncate_and_offload` 与 `read_artifact` 工具**：支持 `head` / `tail` / `head_tail` 三种模式、UTF-8 字符边界安全切分、单行超长保护，确保截断说明与 `artifact_ref` 位于保留边界。
4. **实现 Token 估算器与 `should_compact`**：结合实测 `input_tokens` 与增量估算（含 `0.15` 误差余量与 `4x` 防失真上限），纳入图片/PDF/音频/视频预算。
5. **实现三阶段压缩引擎**：按第 3.4 节依次完成 `find_safe_cut_index` → Stage 1 旧工具输出裁剪 → Stage 2 同前缀结构化摘要（读取 [`../assets/compaction-prompt.md`](../assets/compaction-prompt.md)，校验 `finish_reason == "stop"` 且非空，含 `SHRINK_STEPS`）→ Stage 3 确定性兜底 `deterministic_basic_compact`。
6. **实现竞态保护与硬约束外置检查**：按 `covered_through_seq` 保留压缩期间到达的新消息，确保原始事件日志未被删除；可选验证“全新工作者仅读摘要能否顺利接手任务”。

---

## 6. 硬性验收门禁

以下断言全部通过，方可进入 [04 工具与权限](./04-tools-permissions-and-security.md)：

- [ ] **KV-Cache 前缀字节稳定断言**：连续运行 5 轮，中途注入时间变化、文件变更与 `plan_readonly` 模式切换 → 相邻请求的 `system_prompt`、序列化后的 `tools` 以及已有消息前缀**逐字节完全一致**，新内容仅出现在末尾。
- [ ] **JSON 键序稳定性断言**：以不同属性插入顺序注册相同 `ToolDef` → 生成的 `prefix_hash` 与序列化字符串完全相同。
- [ ] **大输出落盘与 UTF-8 安全断言**：传入包含中文、Emoji 与超长单行的 >60KB 文本 → 上下文中无乱码替换符（`U+FFFD`），保留边界含 `artifact_ref`，通过 `read_artifact` 能完整取回逐字节一致的原文。
- [ ] **不拆散工具配对断言**：把 `keep_recent_tokens` 刻意设在 `assistant(tool_calls)` 与 `tool_result` 中间 → `find_safe_cut_index` 自动回退到干净边界，压缩后无孤立 `tool_result` 或缺失配对的 `tool_call`。
- [ ] **同前缀摘要断言**：模拟模型（Mock）记录压缩请求 → 其 `system`、`tools` 与前置历史与前一轮普通请求完全一致，[`../assets/compaction-prompt.md`](../assets/compaction-prompt.md) 指令仅追加在末尾。
- [ ] **截断摘要拒绝与确定性兜底断言**：Mock 让摘要请求返回 `finish_reason: "length"` 及反复返回 `context_overflow` → 残缺摘要绝不写入；最终成功回退 `deterministic_basic_compact`，会话未崩溃、未丢失最新用户消息与 `artifact_ref`。
- [ ] **竞态新消息保护断言**：在摘要请求进行中向存储写入一条新用户纠正消息 → 压缩提交后，该纠正消息完整保留在 `compaction` 消息之后，未丢失。
- [ ] **原始日志无损断言**：执行 Stage 1 + Stage 2 + Stage 3 后，事件日志和旧消息仍可完整读取。

---

## 7. 反借口表

| 常见偷懒借口 | 强硬反驳与强制要求 |
| --- | --- |
| “把当前日期时间放进 `system_prompt` 最顶部，模型看得更清楚。” | 这会让跨分钟、跨请求缓存全部失效。必须把时间变化放到末尾追加的 `<system-reminder>` 里。 |
| “切到只读模式就把 `write`/`shell` 从 `tools` 列表里移除，更安全。” | 工具定义排在对话历史之前，删工具会炸穿全部 KV-Cache，且**不能**替代权限检查。必须保持工具列表不变，用权限层拦截 + 末尾提示。 |
| “做摘要时新开一个无工具的短提示词请求，省得带着旧工具定义。” | 你以为省了工具定义，实际损失了整段历史数十万 tokens 的缓存命中。必须复用原 `system + tools + history` 前缀，只在末尾追加压缩指令。 |
| “LLM 摘要报错了就直接把异常抛给用户，让他重新开会话。” | 这意味着长任务彻底不可恢复。必须实现**不依赖 LLM 的确定性兜底压缩**。 |
| “摘要模型返回了一半被 `length` 截断，凑合用着总比没有强。” | 残缺摘要会永久丢掉关键约束、文件路径和下一步。必须校验 `finish_reason == "stop"` 且非空，否则丢弃并降级。 |
| “为了省事，在压缩时给未完成的工具调用伪造一条空 `tool_result`。” | 这会欺骗模型以为工具已经执行完毕。未完成调用必须按状态标注 `[pending/unknown_outcome]`，绝不伪造结果。 |

---

## 8. 上层扩展接口

1. **压缩提示词定制**（[`../assets/compaction-prompt.md`](../assets/compaction-prompt.md)）：业务层可扩展行业专属保留节（如法务条款 ID、财务单据号），但不得删除默认必含节（目标、硬约束、决策、已完成/进行中/阻塞、下一步、关键文件与产物引用）。
2. **后台预计算插件**：对超长交互会话，可开启后台预计算策略（距上限 `60_000` tokens 且缓存剩余 `>30s` 触发；尾巴超预算 `40%` 失效；连败 `2` 次暂停），不改变主循环接口。
3. **动态工具差分桥接**（供 [09 MCP、插件与 Hooks](./09-mcp-plugins-and-hooks.md)）：延迟加载的 MCP 工具通过 `ToolDeltaPart`（`added/removed`）挂在末尾，既支持按需工具扩展又不破坏首部缓存。
4. **硬约束文件持久化**（供 [06 记忆与 Skills](./06-memory-skills-and-knowledge.md)）：业务层的不可丢失约束和计划文件应存放在独立文件或记忆槽中，由压缩后模板引回或按需读取，避免反复摘要漂移。
5. **缓存观测指标**（供 [14 评测与运维](./14-evals-observability-and-production-ops.md)）：每次请求向事件日志输出 `cache_hit_ratio = cache_read / (input + cache_read + cache_write)`（即“命中缓存读到的 Token ÷ 总输入相关 Token”）与 `prefix_hash`，用于配置缓存退化告警。
6. **空闲缓存保活与增量会话续接联动**（见 [05 模型适配与弱模型](./05-model-adapter-and-weak-models.md#36-空闲缓存保活增量服务端续接与思考等级切换适用等级standard--production)）：当用户离开超过缓存窗口再回来、或中途调整思考等级时，由适配层按成本划算前提执行空闲保活与增量消息续接，不破坏本模块冻结的前缀基线。
