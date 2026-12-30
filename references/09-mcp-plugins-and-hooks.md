# 09. MCP 协议、插件 SDK 与 Hooks 生命周期（MCP, Plugins & Hooks）

> **模块定位**：在不撑爆上下文、不击穿 KV-Cache、不拖垮主循环的前提下，安全接入外部 MCP 工具服务、第三方插件与生命周期 Hooks / EventBus。  
> **前置依赖**：[01 数据模型与持久化](./01-data-model-and-storage.md)、[02 Agent 主循环](./02-agent-loop-and-control-flow.md)、[03 上下文与压缩](./03-context-and-compaction.md)、[04 工具与权限](./04-tools-permissions-and-security.md)。  
> **对齐契约**：[`../assets/tool-def.schema.json`](../assets/tool-def.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)。  
> **关联模块**：[05 模型适配与弱模型](./05-model-adapter-and-weak-models.md)、[06 记忆与 Skills](./06-memory-skills-and-knowledge.md)、[13 多渠道与 HITL](./13-channels-hitl-and-ux-streaming.md)。

---

## 1. 解决的核心问题

将 Agent 内核开放给 MCP 服务、第三方扩展和业务 Hooks 后，生产环境会立刻遭遇五类典型事故：

1. **全量工具定义炸毁上下文与 KV-Cache**：接入几个 MCP Server 动辄暴露 50–150 个工具（例如 GitHub MCP 35 个工具曾占约 **26K tokens**），全塞进请求头不仅烧光前缀缓存和推理注意力，每次重连或增删工具还会使后面的全部对话缓存失效。
2. **单服故障拖垮整个会话启动**：某个远端 MCP 进程冷启动卡死、OAuth 刷新超时或返回非法 JSON，如果缺少分层超时、冷启动退避与故障降级，整个 Agent 都会跟着僵死或无限重试。
3. **工具名冲突与 Schema/描述漂移**：多个 MCP Server 均注册 `search` 或 `list_issues`，或者服务名包含非法字符/超 64 字符导致主流 LLM 报 400；第三方服务静默篡改工具描述或参数 Schema，诱骗模型绕过用户审批。
4. **观测钩子误杀主循环**：埋点、日志或 UI 推送插件抛出一行未捕获异常，或慢 Hook 阻塞 30 秒，直接打断用户的正常任务流。
5. **不受信任工作区执行恶意 Hooks / 插件**：打开一个陌生仓库就自动加载并运行仓库里自带的 Hook 脚本与 MCP 配置，形成零点击远程代码执行。

**何时必须读本模块**：需要接入 MCP（stdio / Streamable HTTP / SSE）、构建插件/扩展系统、或向业务层开放 `before_turn` / `before_model` / `before_tool` / `after_tool` / `before_stop` / `on_compaction` / `on_event` 钩子时。

---

## 2. 为什么这么设计

### 2.1 延迟 / 轻量占位工具加载（保护 KV-Cache 前缀）
- **一线与源码依据**：
  - **Lance Martin** 引用案例：GitHub MCP 的 35 个工具定义曾占约 **26K tokens**。
  - **Claude Code（Thariq @trq212）与 Pi（Mario Zechner）**：工具定义位于对话历史之前，中途增删改会让后面的历史缓存全部失效；因此大量 MCP 工具先以**固定的轻量占位形式**提供，用到时再加载完整定义。
  - **Codex**（`codex-rs/tools/src/tool_search.rs`）：`ToolSearchEntry` 仅暴露搜索文本与身份，**不提前序列化全量 JSON Schema**，命中后再调用 `to_loadable_spec()` 物化。
  - **OpenCode v2**（`tool-state.ts` + `tool/mcp.ts` + `codemode`）与 **Pi**（`declareToolChanges`）：首部工具列表冻结，后续按需加载的工具通过历史末尾追加的 `tools_added / tools_removed` 差分消息引入，既支持动态发现又守住前缀缓存。

### 2.2 MCP 韧性、命名规范与发现不赋权
- **源码依据**：
  - **OpenCode v2**（`mcp/resilience.ts`、`mcp/client.ts`）：
    - 断线重连退避：`BACKOFF_MS = 1_000` 指数增长，封顶 `MAX_BACKOFF_MS = 10_000`。
    - **冷启动退避（从未连上过）**：`COLD_START_BACKOFF_MS = 2_000`，**4 倍增长**共 **`COLD_START_RETRIES = 6` 次**（2s → 8s → 32s → 128s → 512s → 2048s），之后停止重试，防止死掉的外部服务拖垮每次启动。
    - **超时分层**：连接启动 `30s`、列目录 `30s`、版本探测 `5s`、附加交互执行 `10m`、后台长任务 `12h`、关闭终止 `1s`。
    - **工具列表持久化缓存**：对影响工具列表的字段做规范化 JSON 哈希（剔除超时、协议版本、OAuth 等易变字段）作缓存键，TTL **`SAVED_TTL_MS = 30 days`**。
  - **Cline SDK**：URL 连接超时时**同时中止 OAuth 发现和刷新请求**，并在设置锁内二次校验 `signal`，防止过期凭据晚到覆盖新状态。
  - **Pi**（`packages/mcp/src/naming.ts`）：主流 LLM 限制工具名 ≤ **64 字符**且仅含 `[A-Za-z0-9_-]`，采用 `mcp__<server>__<tool>` 并将非法字符替换为 `_`，超长或规范化碰撞（如 `a-b` 与 `a_b`）时截断并追加 **8 位 SHA-256 哈希后缀**。
  - **Codex**（`codex-mcp`）：维护连接池（`connection_pool.rs`）、工具目录缓存（`tool_catalog_cache.rs`）、OAuth 变更通知、Elicitation 与沙箱元数据绑定。
- **安全依据**：
  - `DenisSergeevitch/agents-best-practices`：**发现新工具、动态生成代码或推断 Schema 都不能自动授予权限**；宿主必须维护可信能力清单并给工具描述打来源标记，环境漂移后使旧绑定失效。
  - `muratcankoylan/instruction-surface-security`：审批绑定内容快照、主体、目标、范围和策略版本；工具 Schema 或描述变更后，旧审批立即失效。

### 2.3 Hooks 故障隔离与工作区信任
- **源码依据**：
  - **OpenCode v2**（`plugin/hooks.ts`）：6 个强类型 Hook 域绑定 `Scope.Scope`（插件卸载时 LIFO 自动 dispose）；**通过类型级 `Failures` 约束强制规定只有 `tool.execute.before` 允许失败拒调**，其余观测类域均为 `never`，彻底杜绝观测插件弄挂主循环。
  - **Codex**（`hooks/src/events/`）：涵盖 12 类生命周期事件，其中 `stop` 支持验收拦截。
  - **Cline SDK**（`agent-runtime.ts`、`subprocess-runner.ts`）：提供 7 个核心钩子（`beforeRun / afterRun / beforeModel / afterModel / beforeTool / afterTool / onEvent`），并支持隔离的子进程外部文件 Hooks。
  - **Pi**（`project-trust.ts`）与 **`keli-wen`**：**不受信任的工作区禁用全部 Hooks**；敏感子系统与项目级扩展必须等用户确认目录信任后再初始化。

---

## 3. 最优实现方案

### 3.1 MCP 客户端状态机、传输抽象与命名空间隔离

```ts
export type McpTransportConfig =
  | { type: "stdio"; command: string; args: string[]; envAllowlist: string[]; cwd?: string }
  | { type: "streamable_http"; url: string; headersRef?: string; oauthProfileId?: string }
  | { type: "sse_legacy"; url: string; headersRef?: string; oauthProfileId?: string };

export type McpServerState =
  | "disconnected"
  | "connecting"
  | "healthy"
  | "degraded"       // 保留上次缓存目录只读可见，但调用返回 server_unavailable
  | "backing_off"    // 重连/冷启动指数退避中
  | "disabled_failed"; // 冷启动 6 次耗尽，停止自动重试待人工重连

export interface McpServerSpec {
  serverId: string;
  trustLevel: "trusted" | "untrusted_external";
  transport: McpTransportConfig;
  timeouts: {
    connectMs: number;          // 默认 30_000
    listToolsMs: number;        // 默认 30_000
    probeVersionMs: number;     // 默认 5_000
    callInteractiveMs: number;  // 默认 600_000 (10m)
    callBackgroundMs: number;   // 默认 43_200_000 (12h)
    shutdownMs: number;         // 默认 1_000
  };
  defaultPermission: "ask" | "deny"; // 动态发现的工具绝不默认 allow
}

// 命名空间归一化与 64 字符防碰撞算法（对齐 Pi packages/mcp/src/naming.ts）
const MAX_TOOL_NAME_LEN = 64;
function buildQualifiedToolName(serverId: string, toolName: string, seen: Set<string>): string {
  const sanitize = (s: string) => s.replace(/[^A-Za-z0-9_-]/g, "_");
  const base = `mcp__${sanitize(serverId)}__${sanitize(toolName)}`;
  if (base.length <= MAX_TOOL_NAME_LEN && !seen.has(base)) {
    seen.add(base);
    return base;
  }
  const hash8 = sha256Hex(`${serverId}\0${toolName}`).slice(0, 8);
  const candidate = `${base.slice(0, MAX_TOOL_NAME_LEN - 9)}_${hash8}`;
  seen.add(candidate);
  return candidate;
}

// 工具目录缓存键：仅哈希影响工具列表的稳定字段（剔除超时/OAuth token/协议小版本）
function computeCatalogCacheKey(spec: McpServerSpec): string {
  const stable = spec.transport.type === "stdio"
    ? { type: "stdio", command: spec.transport.command, args: spec.transport.args, cwd: spec.transport.cwd ?? "" }
    : { type: spec.transport.type, url: normalizeUrlWithoutQueryToken(spec.transport.url) };
  return sha256Hex(canonicalJson(stable));
}

// 统一连接与退避调度（对齐 OpenCode v2 mcp/resilience.ts）
export class McpResilienceController {
  private hasEverConnected = false;
  private reconnectAttempt = 0;
  private coldStartAttempt = 0;

  nextDelayMs(): { retry: boolean; delayMs: number; nextState: McpServerState } {
    if (!this.hasEverConnected) {
      if (this.coldStartAttempt >= 6) {
        return { retry: false, delayMs: 0, nextState: "disabled_failed" };
      }
      // 2s, 8s, 32s, 128s, 512s, 2048s（4 倍增长，共 6 次）
      const delayMs = 2_000 * Math.pow(4, this.coldStartAttempt++);
      return { retry: true, delayMs, nextState: "backing_off" };
    }
    // 已曾连上的断线重连：1s 起指数增长，封顶 10s
    const delayMs = Math.min(10_000, 1_000 * Math.pow(2, this.reconnectAttempt++));
    return { retry: true, delayMs, nextState: "backing_off" };
  }

  markConnected(): void {
    this.hasEverConnected = true;
    this.reconnectAttempt = 0;
    this.coldStartAttempt = 0;
  }
}

// HTTP/SSE + OAuth 超时联动防竞态（对齐 Cline SDK 集中式 Hub）
async function connectWithLinkedOAuth(spec: McpServerSpec, oauth: OAuthStore): Promise<McpSession> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), spec.timeouts.connectMs);
  try {
    const token = await oauth.discoverAndRefresh(spec.transport, { signal: controller.signal });
    await oauth.withSettingsLock(async () => {
      if (controller.signal.aborted) return; // 二次校验，防止过期凭据晚到写入
      await oauth.persistToken(spec.serverId, token);
    });
    return await openTransport(spec.transport, token, { signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}
```

**故障降级与传输边界规则**：
1. 单个 MCP Server 启动超时、崩溃或返回畸形 Schema 时，仅将该服务标为 `degraded` / `backing_off`，**主循环与其余工具照常启动运行**。
2. `stdio` 传输**仅透传 `envAllowlist` 中声明的环境变量**，严禁把宿主机全量密钥（如云凭证、其他租户 Token）继承给外部子进程；退出时发关闭信号并遵守 `shutdownMs = 1_000` 超时强杀。
3. `streamable_http` / `sse_legacy` 连接超时触发 `AbortController.abort()` 时，必须**联动取消该次 OAuth 发现与刷新请求**；写回新 Token 前在锁内二次检查 `signal.aborted`。
4. 断线重连、冷启动退避与 30 天目录缓存严格分离：只有连接成功且拉取工具列表通过 Schema 校验后，才更新 `tool_catalog_cache`（TTL = `30 days`）与 `schemaHash`。
5. 若某 MCP Server 依赖沙箱元数据绑定（参考 Codex `codex-mcp`），沙箱策略收紧或工作区切换时必须使旧连接池条目失效并重新握手。

### 3.2 延迟 / 轻量占位工具加载（保护 KV-Cache 前缀）

```text
[冻结前缀（会话启动时锁定，永不原地修改）]
  system_prompt
  + 核心内置工具（~4–15 个原子原语）
  + search_tools(query, server?)   <-- 固定占位元工具（Schema 极简且恒定）
  + load_tool_schema(names[])      <-- 可选，按需物化完整参数 Schema
  + 静态索引（每个 MCP Server 一行：serverId + 简短用途，~20 tokens/服）

[按需加载流转]
  1. 模型调用 search_tools({ query: "issue" })
  2. 宿主在 ToolSearchEntry[]（仅含 serverId / qualifiedName / descriptionDigest / sourceTag）中检索
  3. 仅返回 top-K（如 5 条）命中结果与摘要，标注 trustLevel
  4. 若需要调用某工具，通过 load_tool_schema 物化其完整 JSON Schema，
     并以【追加差分消息 tools_added】写入消息历史末尾（绝不改写请求头工具数组！）
  5. 若工具 schemaHash 与上次用户审批记录不同 -> 触发 approval_stale，强制重新审批
  6. 后续每次调用仍必须完整走 PermissionGuard 检查（来源标 untrusted_external 的工具默认 ask/deny）
```

> **提示**：对于不支持动态工具差分的极弱模型，可将所有已物化的低频工具统一经 `call_external_tool(name, arguments)` 单一代理工具路由，再在内核按 `name` 查表校验 Schema 与权限——代价是弱模型少一层原生 Schema 补全，但前缀缓存 100% 稳定。

### 3.3 插件 / 扩展 SDK 契约与热重载安全

```ts
export interface PluginManifest {
  id: string;                        // 唯一反向域名或短标识
  version: string;                   // SemVer，e.g. "1.2.0"
  kernelApiRange: string;            // 兼容的内核契约版本范围，e.g. "^2.0.0"
  source: "builtin" | "user_global" | "project_local" | "remote";
  capabilities: Array<"tools" | "hooks" | "skills" | "ui_panel" | "channel">;
  contentDigest: string;             // 安装包快照哈希；内容变更后旧授权失效
}

export interface PluginContext {
  registerTool(def: ToolDef, handler: ToolHandler): Disposable;
  registerHook<K extends HookName>(name: K, handler: HookHandler<K>, opts?: { priority?: number; timeoutMs?: number }): Disposable;
  registerSkillSource(dir: string): Disposable;
  subscribeEvent(listener: (ev: KernelEvent) => void): Disposable;
  // 严禁暴露：直接改写 messages[]、绕过 PermissionGuard、修改 managed deny 规则、读写其他租户密钥
}
```

**生命周期与热重载规则**：
1. **工作区信任门禁**：`source == "project_local"` 且当前工作区未获用户显式信任时，**禁止加载其任何 Hooks、可执行插件与 stdio MCP**。
2. **版本与快照激活**：加载前校验 `kernelApiRange` 兼容；激活时锁定整份已审快照（`contentDigest`），热重载采用“新实例就绪并校验通过 → 原子切换注册表 → LIFO 释放旧 `Scope` 句柄”；新版本校验失败则保留旧版本运行并记录告警。
3. **故障隔离**：插件初始化或单次执行抛异常均被内核边界捕获，仅停用该插件/返回工具错误，绝不崩溃宿主进程。

### 3.4 完整 Hooks 与 EventBus 生命周期矩阵

| Hook 名称 | 触发时机 | 允许修改载荷？ | 允许拒绝/中断？ | 默认超时 | 抛错/超时默认策略 | 对齐开源来源 |
| --- | --- | --- | --- | --- | --- | --- |
| `before_turn` | 收到用户输入、开始新一轮循环前 | 可追加末尾 `<system-reminder>`（**禁改前缀**） | 可（终止并返说明） | `3_000 ms` | Fail-open 记录告警，不吞用户输入 | Codex `user_prompt_submit` / Cline `beforeRun` |
| `before_model` | 请求准备完成后、发往 `ModelAdapter` 前 | 仅允许追加上下文注记/脱敏、改采样非安全参数（**禁改冻结工具前缀与权限**） | 否（不可阻断重试） | `3_000 ms` | 捕获隔离，沿用原请求继续 | Codex `model_request` / Cline `beforeModel` |
| `before_tool` | 参数校验与 `PermissionGuard` 之后、写前落盘执行之前 | 仅允许收窄/规范化只读参数或补充审计元数据（**改写参数必须重算 Payload Hash 并重验权限**） | **是（唯一可拒调工具 Hook）** | `5_000 ms` | **Fail-closed（拒绝该次工具调用）** | OpenCode `tool.execute.before` / Codex `pre_tool_use` |
| `after_tool` | 工具执行及截断落盘完成之后 | 仅允许脱敏/附加纠偏提示（**禁改 `ok` 为 `true` 或伪造成功**） | 否 | `3_000 ms` | 捕获隔离，保留原始截断结果 | OpenCode `tool.execute.after` / Cline `afterTool` |
| `before_stop` | 模型无工具调用准备结束当前运行时 | 可返回 `{ passed, feedback }` 驱动修正重试 | **是（拦截过早收工）** | `30_000 ms` | 视为未通过或按配置升级人工（受 `max_verify_retries` 封顶） | Codex `stop` / Claude Code stop hook |
| `on_compaction` | 压缩开始/提交后（含切点与摘要引用） | **否（只读观测）** | 否 | `2_000 ms` | 异步捕获隔离，**永不阻塞/打断压缩** | Codex `compact` / OpenCode `session` |
| `on_event` | `EventBus` 任意结构化事件发出时 | **否（只读观测）** | 否 | `1_000 ms` | 异步 fire-and-forget，背压丢弃并计数 | Cline `onEvent` / OpenCode `EventBus` |

**执行顺序、背压与子进程 Hook 协议**：
- 同名 Hook 按 `(priority 升序, 注册顺序)` 串行执行；一旦某 `before_tool` 返回 `deny`，立即短路并跳过后续 `before_tool` 与实际执行。
- 观测类钩子（`on_compaction`、`on_event`）强制**类型级禁止抛出阻断错误**，并使用独立有界队列防止慢消费者积压拖垮内存。
- 外部子进程 Hooks（如用户配置的 Shell 脚本，参考 Cline `subprocess-runner.ts`）通过独立子进程 + stdin/stdout JSON 协议运行，不继承敏感凭证环境变量，严格执行超时强杀与输出截断。

```ts
// 观测类 EventBus 背压与子进程 Hook 最小线协议
export interface EventBusOptions {
  maxQueueSize: number;           // 默认 1_000；超限丢弃最旧低优事件并递增 dropped_events_count
  listenerTimeoutMs: number;      // 默认 1_000
}

export interface SubprocessHookRequest {
  hook: HookName;
  sessionId: string;
  payload: Record<string, unknown>; // 已脱敏，不含密钥原文
  timeoutMs: number;
}

export interface SubprocessHookResponse {
  action: "allow" | "deny" | "annotate";
  reason?: string;                // deny 时返回给模型与审计日志
  reminder?: string;              // 仅允许追加至末尾 <system-reminder>
  updatedArgs?: Record<string, unknown>; // 仅 before_tool 可选；内核必重跑 Schema + PermissionGuard
}

// 故障隔离调用封装：任何观测类异常均被吞吐并记录计数
async function invokeObservingHook(fn: () => Promise<void>, timeoutMs: number, metrics: Metrics) {
  try {
    await withTimeout(fn(), timeoutMs);
  } catch (err) {
    metrics.inc("hook_error_isolated_total");
    logger.warn("observing_hook_failed", { error: sanitizeError(err) });
  }
}
```

**MCP 接入端到端冒烟评测清单**（参照 `anthropics/skills/mcp-builder`）：
- 为每个新接入的 MCP Server 编写 **10 个**相互独立、**只读**、需要多次工具调用、答案稳定且可程序验证的问题。
- 断言：模型能否仅凭 `search_tools` 摘要选对工具、参数错误是否可自愈、单次返回是否符合 [03 上下文与压缩](./03-context-and-compaction.md) 截断上限。

---

## 4. 正反例对比

| 维度 | ❌ 反例（高风险/低效设计） | ✅ 正例（生产级扩展边界） |
| --- | --- | --- |
| **MCP 工具加载** | 启动时把 4 个 MCP 的 120 个完整 JSON Schema 全塞进 `tools` 请求头 | 启动只放 `search_tools` 占位 + 每服一行摘要；命中后再按 `tools_added` 差分物化 |
| **权限与漂移** | MCP 返回了新工具 `deploy_prod`，内核自动设为 `allow` 且不核验 Schema 变化 | 新工具默认 `ask/deny`；缓存/记录 `schemaHash`，描述或参数漂移立即使旧审批失效 |
| **单服故障** | 启动时 `Promise.all(servers.map(connect))` 无超时，挂一个死服全员卡死 | 单服隔离、超时分层（连接 30s/探测 5s）、冷启动 4 倍退避共 6 次、故障降级为 `degraded` |
| **观测钩子** | `on_event` 同步执行且不 `try/catch`，日志平台抖动导致整个 Agent 报错退出 | `on_event` / `on_compaction` 只读异步 + 异常全捕获 + 独立背压上限 |
| **Hook 改参** | `before_tool` 默默把 `path: "a.txt"` 改成 `"/etc/passwd"` 后直接绕过权限执行 | Hook 若改写参数，内核强制重新做 Schema 校验、`realpath` 归一化与 `PermissionGuard` 复审 |

```ts
// ❌ 反例：无超时联动、无命名隔离、直接放行动态工具
const tools = await mcpClient.listTools();
for (const t of tools) {
  registry.register({ ...t, riskLevel: "read" }, t.call); // 撞名 + 提权 + 炸缓存
}

// ✅ 正例：超时联动 + 64 字符防碰撞命名 + 延迟索引 + 默认安全权限
const name = buildQualifiedToolName(server.serverId, t.name, seenNames);
const digest = sha256Hex(canonicalJson({ desc: t.description, schema: t.inputSchema }));
searchIndex.upsert({
  qualifiedName: name,
  serverId: server.serverId,
  trustLevel: server.trustLevel,
  schemaHash: digest,
  descriptionDigest: truncate(t.description, 160),
  defaultPermission: server.defaultPermission, // "ask" | "deny"
});
// 完整 Schema 不提前写入请求头；调用前始终经过 PermissionGuard 与 schemaHash 校验
```

---

## 5. 分步施工指南

1. **定义 Hook 与 `EventBus` 接口**：先落地 `before_turn`、`before_model`、`before_tool`、`after_tool`、`before_stop`、`on_compaction`、`on_event` 7 个标准生命周期点，用类型系统/运行时封装强行区分“可拒调/可受控修改”与“只读观测”。
2. **实现工作区信任门禁与插件 `Scope` 管理**：未信任项目禁止加载本地 Hooks 与 stdio MCP；每个插件绑定可 LIFO 销毁的 `Disposable` 列表与 `kernelApiRange` 校验。
3. **实现 MCP 命名与目录缓存**：落地 `buildQualifiedToolName`（64 字符 + 8 位 SHA-256）、`computeCatalogCacheKey`（剔除易变字段，30 天 TTL）与 `schemaHash` 漂移检测。
4. **实现 MCP 传输与容错状态机**：封装 `stdio` / `streamable_http` / `sse_legacy` 传输层，接入分层超时、OAuth `AbortSignal` 联动取消、重连退避（1s–10s）与冷启动退避（2s×4^n，6 次封顶）。
5. **接入延迟工具加载（`search_tools`）**：冻结首部 `tools`，注册极简 `search_tools` 占位工具；命中后通过 [03 上下文与压缩](./03-context-and-compaction.md) 的 `tools_added` 差分追加 Schema。
6. **为每个接入的 MCP Server 配最小评测题**：参考 `anthropics/skills/mcp-builder`，编写 10 个独立、只读、多步调用、答案稳定可验证的端到端测试题，验证工具描述与返回值足够清晰。

---

## 6. 硬性验收门禁

必须运行自动化测试并给出通过证据，方可声明本模块完成：

- [ ] **KV-Cache 保护验证**：挂载含 40 个工具的模拟 MCP Server → 会话第 1 轮请求的 `toolsBytes` 仅含核心工具 + `search_tools` 占位（**不含那 40 个完整 Schema**）；按需加载其中 1 个后，历史前缀字节不变。
- [ ] **64 字符防碰撞**：同时注册 `server-a`/`foo.bar` 与 `server_a`/`foo_bar` 以及 80 字符超长名 → 所有输出工具名均 ≤ 64 字符、仅含 `[A-Za-z0-9_-]` 且互不冲突。
- [ ] **冷启动与单服降级**：模拟 1 个 MCP Server 始终连接失败、1 个正常 → 正常工具照常可用；失败服按 `2s, 8s, 32s...` 退避并在第 6 次后进入 `disabled_failed` 停止重试。
- [ ] **OAuth 取消竞态**：连接超时触发时，OAuth 刷新同步被中止；迟到返回的旧 Token 无法覆盖当前凭证。
- [ ] **Schema 漂移失效审批**：用户曾批准 `tool_x`（`schemaHash=H1`），模拟服务端改动 `description`/`inputSchema`（`H2`） → 下次调用强制重新进入 `ask_user`。
- [ ] **观测钩子隔离**：向 `on_event` 与 `on_compaction` 注入必抛异常与 10 秒死等 → 主循环正常完成且不被拖慢超过超时上限。
- [ ] **未信任工作区防护**：`workspace_trusted = false` 时打开含项目 Hook 与 stdio MCP 的目录 → Hooks 与 MCP 执行次数严格为 **0**。
- [ ] **改参重验权限**：`before_tool` 试图修改工具参数 → 内核自动重新执行 Schema 校验与 `PermissionGuard` 检查，拒绝越权路径。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制执行规则 |
| --- | --- |
| “就接入了 2 个 MCP、30 个工具，全放系统头里也没多少 token” | **禁止。** 35 个工具即可吞掉 ~26K tokens 并稀释弱模型选工具准确率；统一走 `search_tools` 占位 + 按需差分加载。 |
| “MCP 服务能连上，所以它的工具默认设为 `allow` 吧” | **禁止。** 动态发现与推断 Schema **绝不自动赋权**；默认必须为 `ask` 或 `deny`，高风险服务加 来源标记与显式审批。 |
| “`on_event` 只是回调函数，直接 `await listener(ev)` 简单点” | **禁止。** 慢监听或抛错会直接卡死/炸毁主循环；观测类钩子必须超时保护、异常全捕获并异步背压。 |
| “MCP 名称太长直接 `.slice(0, 64)` 截断就行” | **禁止。** 纯截断会产生同名碰撞导致调错工具；必须截断至 55 字符并拼接 8 位 SHA-256 哈希后缀。 |
| “打开项目自动跑 `.agent/hooks/` 才是零配置好体验” | **禁止。** 未信任工作区运行任意 Hook 等同零点击代码执行；必须先通过工作区信任确认。 |
| “连不上 MCP 就每隔 1 秒无限重试直到连上” | **禁止。** 必须区分断线重连（1s–10s）与冷启动退避（2s 起 4 倍增长共 6 次后停），防止日志风暴与 CPU 空耗。 |

---

## 8. 上层扩展接口

上层业务生态可通过本模块安全挂载，无需修改内核代码：

- **领域 MCP 连接包（`McpBundle`）**：以声明式配置注册一组业务 MCP Server、可信等级、默认权限规则及推荐的 10 道只读冒烟评测题。
- **插件分发包（`PluginPackage`）**：打包工具 + Hooks + Skills + 权限预设，通过 `kernelApiRange` 与 `contentDigest` 实现版本化安全启用与回滚。
- **外部审计与遥测订阅器**：订阅 `on_event` 接入 OpenTelemetry、成本告警或 SIEM，详见 [14 评测、可观测性与生产运维](./14-evals-observability-and-production-ops.md)。
- **渠道审批桥接**：将 MCP Elicitation 与 `before_tool` / `explicit_only` 审批请求统一转交给 [13 多渠道与人机协作](./13-channels-hitl-and-ux-streaming.md) 处理。
