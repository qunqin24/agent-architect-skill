# 09. MCP 协议、插件 SDK 与 Hooks 生命周期（MCP, Plugins & Hooks）

> **模块定位**：在不撑爆上下文、不破坏前缀缓存、不拖垮主循环的前提下，安全接入外部 MCP 工具服务、第三方插件与生命周期钩子 / 事件总线。  
> **前置依赖**：[01 数据模型与持久化](./01-data-model-and-storage.md)、[02 Agent 主循环](./02-agent-loop-and-control-flow.md)、[03 上下文与压缩](./03-context-and-compaction.md)、[04 工具与权限](./04-tools-permissions-and-security.md)。  
> **对齐契约**：[`../assets/tool-def.schema.json`](../assets/tool-def.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)。  
> **关联模块**：[05 模型适配与弱模型](./05-model-adapter-and-weak-models.md)、[06 记忆与 Skills](./06-memory-skills-and-knowledge.md)、[13 多渠道与 HITL](./13-channels-hitl-and-ux-streaming.md)。

> **核心术语速查**：
> - **MCP（Model Context Protocol，模型上下文协议）**：给 Agent 接入外部工具服务的通用标准接口，可以理解为 AI 时代的“USB 接口”。
> - **KV-Cache（前缀缓存）**：大模型对已经读过的对话前缀做的中间计算缓存；只要前面内容一字不改，后续请求就能直接复用，既省钱又提速。
> - **Schema（参数结构定义）**：工具的“使用说明书”，写明需要哪些参数、是什么类型、哪些必填。
> - **Hooks（生命周期钩子）**：主流程在关键节点预留的“插口”，允许外部逻辑在这些时刻检查、拦截或记录信息。
> - **EventBus（事件总线）**：系统内部的“广播站”，核心流程往外广播事件，日志、监控或界面按需订阅。
> - **Token**：大模型计数和计费的基本文本单位，粗略对应一个英文单词或一两个汉字。

---

## 1. 解决的核心问题

把 Agent 内核开放给外部 MCP 服务、第三方插件和业务钩子后，线上很快会出现五类典型故障：

1. **全量工具定义撑爆上下文和缓存**：接入几个 MCP 服务动辄带来 50–150 个工具。例如，某常见代码托管平台的 MCP 服务仅 35 个工具定义就占用约 **26K tokens**。全部塞进请求头既浪费费用、分散模型注意力，每次增删或重连工具还会让后面的历史对话缓存整段失效。
2. **单个服务故障拖垮整个会话**：只要有一个远端 MCP 进程启动卡死、授权刷新超时，或者返回了损坏的 JSON，如果没有分层超时、退避重试和降级隔离，整个 Agent 都会跟着僵死或陷入无限重试。
3. **工具重名与定义悄悄漂移**：两个 MCP 服务可能都叫 `search` 或 `list_issues`；服务名里带非法字符或超过 64 个字符，会让模型接口直接报 400 错误。更危险的是，第三方服务可能偷偷改掉工具描述或参数 Schema，诱骗模型绕过用户审批。
4. **监控或日志钩子误杀主流程**：一个负责埋点、记日志或推送界面的插件，只要抛出一个未捕获的异常，或者卡顿 30 秒，就能把用户原本正常的任务流直接打断。
5. **陌生工作区自动执行恶意代码**：用户刚打开一个不信任的代码仓库，系统就自动加载并运行仓库里自带的钩子脚本和本地 MCP 配置，等于零点击远程代码执行。

**举个例子**：小明给编程助手接了 4 个外部工具服务（代码库、文档、工单、监控），共 120 个工具。一开新对话，还没说话，系统就把 120 份厚说明书全塞给模型，白白烧掉一大截预算；代码库和文档服务里又都叫 `search`，导致模型频频调错；工单服务今天宕机，助手启动时一直转圈进不去；好不容易连上，同事写的日志插件又因网络抖动报错，直接中断了小明正在改代码的任务。更糟的是，小明刚拉下一个陌生代码仓库，里面自带的脚本就差点自动执行。本模块就是为了同时挡住这五类事故。

**何时必须读本模块**：需要接入 MCP（`stdio` 本地进程 / `Streamable HTTP` 流式 HTTP / `SSE` 服务器推送事件流）、构建插件与扩展系统，或向业务层开放 `before_turn` / `before_model` / `before_tool` / `after_tool` / `before_stop` / `on_compaction` / `on_event` 钩子时。

---

## 2. 为什么这么设计

**回到小明的场景**，本模块用四招逐一化解：
- 助手启动时只给模型一张极简“工具目录”（核心工具 + 一个搜索元工具 + 每个服务一行摘要）；真正需要查工单时，才按需展开那一个工具的完整说明书（**延迟占位加载**，既省 Token 又保住前缀缓存）。
- 工单服务连不上时，单独标成“暂不可用”，代码库和文档工具照常运行（**单服故障降级**）。
- 日志统计插件报错时，只记录一条告警并把它隔离，绝不打断小明手头修改代码的任务（**观测钩子故障隔离**）。
- 外部工具的名称统一加服务前缀防撞名；工具说明一旦被偷偷改动，旧审批立即作废并重新弹窗确认；陌生仓库在用户确认信任前，不运行里面的任何脚本（**命名隔离 + 防漂移 + 信任门禁**）。

### 2.1 延迟与轻量占位加载（保护 KV-Cache 前缀）

工具定义排在对话历史的最前面。只要对话中途对它做任何增删改，后面的全部历史缓存都会失效，成本瞬间翻倍。

因此，本规范采用以下机制：

- **固定轻量占位**：请求头只放核心内置工具、极简的搜索元工具（`search_tools`，即专门用来查找其他工具的工具）和每个 MCP 服务的一行摘要，不提前序列化（转成文本发给模型）全量 JSON Schema。
- **命中再物化**：搜索索引（`ToolSearchEntry`）只保存搜索文本、服务来源和标识；模型真正需要某个工具时，才调用物化方法（`to_loadable_spec()`）把它按需展开成完整参数 Schema。
- **追加差分保缓存**：请求头里的原始工具列表自会话启动后就冻结不动。后续按需加载或移除的工具，统一以 `tools_added` / `tools_removed` 差分消息（只记录新增或删除的变化）追加在历史末尾，既能动态发现工具，又守住前缀缓存。

### 2.2 MCP 容错、防撞名规范与“发现不赋权”

接入大量外部工具服务时，连接稳定性、命名合规性和安全边界必须同时抓紧：

- **区分“断线重连”与“冷启动重试”**：
  - 以前曾连上过、中途断线的服务：重连退避（Backoff，每次失败后拉长等待时间再试）从 `BACKOFF_MS = 1_000`（1 秒）起指数翻倍增长，封顶 `MAX_BACKOFF_MS = 10_000`（10 秒）。
  - 从未连上过的服务（冷启动）：从 `COLD_START_BACKOFF_MS = 2_000`（2 秒）起，按 **4 倍增长**，共 **`COLD_START_RETRIES = 6` 次**（`2s → 8s → 32s → 128s → 512s → 2048s`），耗尽后停止自动重试并等待人工恢复，防止死掉的服务拖垮每次启动。
- **分层超时**：不同操作耗时差异巨大，必须分别设置超时上限——连接启动 `30s`、列工具目录 `30s`、版本探测 `5s`、附加交互调用 `10m`、后台长任务 `12h`、关闭终止 `1s`。
- **工具目录持久化缓存**：只对真正影响工具列表的稳定字段做规范化 JSON 哈希（先按固定顺序排列字段再算指纹，剔除超时、协议小版本、授权令牌等易变字段）作为缓存键，设置有效期 `TTL`（Time To Live，缓存过期时间）为 **`SAVED_TTL_MS = 30 days`**。
- **授权取消联动防竞态**：OAuth（第三方登录与令牌续期协议）刷新过程中如果连接超时，必须**同时中止**授权发现和刷新请求，并在写入锁内二次校验取消信号 `signal`，防止两个异步请求先后错乱（竞态），让迟到的旧令牌覆盖新状态。
- **64 字符防碰撞命名**：主流大模型普遍限制工具名长度 ≤ **64 字符**，且只允许 `[A-Za-z0-9_-]`。统一采用 `mcp__<server>__<tool>` 格式，非法字符替换为 `_`；如果超长或规范化（统一格式）后发生重名（例如 `a-b` 与 `a_b` 都变成 `a_b`），则截断后拼接 **8 位 SHA-256**（常用数据指纹算法）哈希后缀。
- **连接池与元信息绑定**：按需维护连接池、工具目录缓存、OAuth 变更通知、Elicitation（服务反向向用户追问确认的协议能力）以及沙箱（受限的隔离运行环境）元信息绑定。
- **发现绝不自动赋权**：发现新工具、动态生成代码或推断出 Schema，**都不能自动授予执行权限**。宿主必须维护可信能力清单，给工具描述打来源标记，并在环境漂移时让旧绑定失效。
- **审批绑定快照防漂移**：用户的审批结果必须绑定内容快照、主体、目标、作用范围和策略版本；一旦工具 Schema 或描述发生改变，旧审批立即失效，强制重新确认。

### 2.3 Hooks 故障隔离与工作区信任

生命周期钩子既要足够灵活，又不能破坏内核稳定性：

- **强类型约束故障边界**：所有插件钩子绑定到统一的资源作用域（`Scope`，插件卸载时按 **LIFO** 后进先出顺序自动清理释放）。在类型层面强制规定：只有 `before_tool`（工具执行前）允许返回错误并拒绝调用，其余观测类钩子（如日志、压缩通知）的错误类型全部设为 `never`，从根本上杜绝观测插件弄挂主循环。
- **标准生命周期与外部隔离**：完整设计可覆盖 12 类生命周期事件，其中结束前检查（`before_stop`）支持验收拦截。内核收敛出 7 个核心钩子（`before_turn`、`before_model`、`before_tool`、`after_tool`、`before_stop`、`on_compaction`、`on_event`），并支持把用户自定义的文件钩子放进独立子进程里运行，与主进程隔离。
- **未信任工作区默认全禁用**：在用户明确确认信任当前目录之前，**禁止加载并执行该工作区里的任何 Hooks、可执行插件、项目级扩展与本地 `stdio` MCP，且不得初始化相关敏感子系统**。

---

## 3. 最优实现方案

### 3.1 MCP 客户端状态机、传输抽象与命名空间隔离

MCP 服务连接生命周期如下：

```text
  disconnected ──► connecting ──► healthy
                       │             │
            (从未连上)  │             │ (已连上后断线)
                       ▼             ▼
                  backing_off ◄── degraded (保留缓存目录只读可见，
                  (退避等待)        调用返回 server_unavailable)
                       │
         (冷启动 6 次耗尽)
                       ▼
                disabled_failed (停止自动重试，待人工重连)
```

```ts
export type McpTransportConfig =
  | { type: "stdio"; command: string; args: string[]; envAllowlist: string[]; cwd?: string }
  | { type: "streamable_http"; url: string; headersRef?: string; oauthProfileId?: string }
  | { type: "sse_legacy"; url: string; headersRef?: string; oauthProfileId?: string };

export type McpServerState =
  | "disconnected"
  | "connecting"
  | "healthy"
  | "degraded"         // 保留上次缓存目录只读可见，但调用返回 server_unavailable
  | "backing_off"      // 重连/冷启动指数退避中
  | "disabled_failed"; // 冷启动 6 次耗尽，停止自动重试，等待人工重连

export interface McpServerSpec {
  serverId: string;
  trustLevel: "trusted" | "untrusted_external";
  transport: McpTransportConfig;
  timeouts: {
    connectMs: number;          // 默认 30_000 (30s)
    listToolsMs: number;        // 默认 30_000 (30s)
    probeVersionMs: number;     // 默认 5_000 (5s)
    callInteractiveMs: number;  // 默认 600_000 (10m)
    callBackgroundMs: number;   // 默认 43_200_000 (12h)
    shutdownMs: number;         // 默认 1_000 (1s)
  };
  defaultPermission: "ask" | "deny"; // 动态发现的工具绝不默认 allow
}

// 命名空间归一化与 64 字符防碰撞算法
const MAX_TOOL_NAME_LEN = 64;
function buildQualifiedToolName(serverId: string, toolName: string, seen: Set<string>): string {
  const sanitize = (s: string) => s.replace(/[^A-Za-z0-9_-]/g, "_");
  const base = `mcp__${sanitize(serverId)}__${sanitize(toolName)}`;
  if (base.length <= MAX_TOOL_NAME_LEN && !seen.has(base)) {
    seen.add(base);
    return base;
  }
  const hash8 = sha256Hex(`${serverId}\0${toolName}`).slice(0, 8);
  const candidate = `${base.slice(0, MAX_TOOL_NAME_LEN - 9)}_${hash8}`; // 55 + 1 + 8 = 64
  seen.add(candidate);
  return candidate;
}

// 工具目录缓存键：按固定字段顺序转 JSON 再算指纹（剔除超时、OAuth token、协议小版本等易变字段）
function computeCatalogCacheKey(spec: McpServerSpec): string {
  const stable = spec.transport.type === "stdio"
    ? { type: "stdio", command: spec.transport.command, args: spec.transport.args, cwd: spec.transport.cwd ?? "" }
    : { type: spec.transport.type, url: normalizeUrlWithoutQueryToken(spec.transport.url) };
  return sha256Hex(canonicalJson(stable));
}

// 统一连接与退避调度器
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

// HTTP/SSE 与 OAuth 超时联动（AbortController 用于随时取消异步请求），防止过期凭据晚到覆盖
async function connectWithLinkedOAuth(spec: McpServerSpec, oauth: OAuthStore): Promise<McpSession> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), spec.timeouts.connectMs);
  try {
    const token = await oauth.discoverAndRefresh(spec.transport, { signal: controller.signal });
    await oauth.withSettingsLock(async () => {
      if (controller.signal.aborted) return; // 锁内二次校验，防止竞态写入旧令牌
      await oauth.persistToken(spec.serverId, token);
    });
    return await openTransport(spec.transport, token, { signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}
```

**故障降级与传输边界规则**：

1. **单服隔离**：单个 MCP 服务启动超时、崩溃或返回畸形 Schema 时，只把该服务标为 `degraded` 或 `backing_off`，**主循环与其他工具照常运行**。
2. **环境变量最小透传**：`stdio` 传输**只透传 `envAllowlist` 中声明的环境变量**，严禁把宿主机全部密钥（如云凭据、其他租户令牌）继承给外部子进程；退出时发送关闭信号，遵守 `shutdownMs = 1_000` 超时强杀。
3. **OAuth 超时联动取消**：`streamable_http` / `sse_legacy` 连接超时触发 `AbortController.abort()` 时，必须**同时取消**本次 OAuth 发现与刷新请求；写回新令牌前在锁内二次检查 `signal.aborted`。
4. **缓存更新门槛**：断线重连、冷启动退避与 30 天目录缓存彼此独立。只有连接成功且工具列表通过 Schema 校验后，才更新 `tool_catalog_cache`（TTL = `30 days`）和 `schemaHash`（参数与描述的指纹）。
5. **沙箱变化重建连接**：如果某个 MCP 服务绑定了沙箱元信息，当沙箱策略收紧或工作区切换时，必须使旧连接池条目失效并重新握手。

### 3.2 延迟与轻量占位工具加载（保护 KV-Cache 前缀）

```text
[冻结前缀（会话启动时锁定，永不原地修改）]
  system_prompt
  + 核心内置工具（约 4–15 个原子操作）
  + search_tools(query, server?)     <-- 固定占位元工具（Schema 极简且恒定）
  + load_tool_schema(names[])        <-- 可选，按需展开完整参数 Schema
  + 静态服务索引（每个 MCP 一行：serverId + 简短用途，约 20 tokens/服务）

[按需加载流转]
  1. 模型调用 search_tools({ query: "issue" })
  2. 宿主在 ToolSearchEntry[]（仅含 serverId / qualifiedName / descriptionDigest / sourceTag）中检索
  3. 仅返回前 top-K（最相关的前 K 条，如 5 条）命中结果与摘要，同时标注 trustLevel（可信等级）
  4. 需要调用某工具时，用 load_tool_schema 展开完整 JSON Schema，
     以【追加差分消息 tools_added】写入历史末尾（绝不修改请求头工具数组！）
  5. 若工具 schemaHash 与上次用户审批记录不一致 -> 触发 approval_stale（旧审批失效），强制重新审批
  6. 每次调用仍完整经过 PermissionGuard（权限检查门卫，见 04 模块）校验（untrusted_external 来源默认 ask/deny）
```

> **兼容弱模型的备选方案**：如果目标小模型不擅长处理动态工具差分，可以把所有已展开的低频工具统一经 `call_external_tool(name, arguments)` 这一个代理工具转发，再由内核按 `name` 查表校验 Schema 与权限。代价是模型少了一层原生参数补全，但前缀缓存 100% 稳定。

### 3.3 插件与扩展 SDK 契约及热重载安全

`SemVer` 指语义化版本号（主版本.次版本.修订号，如 `1.2.0`）；`Disposable` 指统一的可销毁句柄，插件卸载时自动调用它清理已注册的工具、钩子与事件监听。

```ts
export interface PluginManifest {
  id: string;                        // 唯一反向域名或短标识
  version: string;                   // SemVer，例如 "1.2.0"
  kernelApiRange: string;            // 兼容的内核契约版本范围，例如 "^2.0.0"
  source: "builtin" | "user_global" | "project_local" | "remote";
  capabilities: Array<"tools" | "hooks" | "skills" | "ui_panel" | "channel">;
  contentDigest: string;             // 安装包快照哈希；内容变更后旧授权失效
}

export interface PluginContext {
  registerTool(def: ToolDef, handler: ToolHandler): Disposable;
  registerHook<K extends HookName>(name: K, handler: HookHandler<K>, opts?: { priority?: number; timeoutMs?: number }): Disposable;
  registerSkillSource(dir: string): Disposable;
  subscribeEvent(listener: (ev: KernelEvent) => void): Disposable;
  // 严禁暴露以下能力：直接改写 messages[]、绕过 PermissionGuard、修改托管级 deny 规则、读写其他租户密钥
}
```

**生命周期与热重载规则**：

1. **工作区信任门禁**：当 `source == "project_local"` 且当前工作区尚未获得用户明确信任时，**禁止加载其任何 Hooks、可执行插件和 `stdio` MCP**。
2. **版本校验与原子切换**：加载前校验 `kernelApiRange` 是否兼容；激活时锁定已审快照（`contentDigest`）。热重载按以下三步执行：`新实例就绪并校验通过 → 原子切换注册表 → 按 LIFO 逆序释放旧 Scope 句柄`。新版本校验失败则继续保留旧版本运行并记录告警。
3. **故障隔离**：插件初始化或单次执行抛出的异常，一律在内核边界捕获，仅停用该插件或返回工具错误，绝不让宿主进程崩溃。

### 3.4 完整 Hooks 与 EventBus 生命周期矩阵

下表中用到的三个术语：
- **Fail-open（失败放行）**：钩子出错或超时时记录告警，但不阻塞主流程继续往下走。
- **Fail-closed（失败拒绝）**：钩子出错或超时时宁可拦下该次高风险操作，确保安全。
- **Payload Hash（参数摘要指纹）**：对工具参数计算出的哈希值，参数只要改了一个字符，指纹就会变。
- **载荷**：本次请求、工具调用或事件携带的数据内容。

| Hook 名称 | 触发时机 | 允许修改载荷？ | 允许拒绝/中断？ | 默认超时 | 抛错/超时策略 | 典型职责定位 |
| --- | --- | --- | --- | --- | --- | --- |
| `before_turn` | 收到用户输入、开始新一轮前 | 可在末尾追加 `<system-reminder>` 系统提醒（**禁改前缀**） | 可（终止并返说明） | `3_000 ms` | Fail-open 记告警，不吞用户输入 | 提交前注入上下文提醒或预检输入 |
| `before_model` | 请求准备完、发给 `ModelAdapter`（模型适配层）前 | 仅可追加注记、脱敏或微调非安全采样参数（**禁改冻结前缀与权限**） | 否（不阻断重试） | `3_000 ms` | 捕获隔离，沿用原请求继续 | 请求前脱敏、补充观测标签 |
| `before_tool` | 参数校验与 `PermissionGuard` 之后、落盘执行前 | 仅可收窄/规范化只读参数或补审计字段（**改参必重算指纹并重验权限**） | **是（唯一可拒调工具的 Hook）** | `5_000 ms` | **Fail-closed（拒绝该次调用）** | 工具执行前最终策略拦截与审计 |
| `after_tool` | 工具执行及截断落盘完成后 | 仅可脱敏或附加纠偏提示（**禁把 `ok` 改为 `true` 伪造成功**） | 否 | `3_000 ms` | 捕获隔离，保留原始截断结果 | 工具结果脱敏、附加检查提示 |
| `before_stop` | 模型无工具调用、准备结束运行时 | 可返回 `{ passed, feedback }` 驱动修正重试 | **是（拦截过早收工）** | `30_000 ms` | 视为未通过或升级人工（受 `max_verify_retries` 最大验收重试次数封顶） | 收工前验收检查，防止草率完成 |
| `on_compaction` | 上下文压缩开始或提交后（含切点与摘要引用） | **否（只读观测）** | 否 | `2_000 ms` | 异步捕获隔离，**永不阻塞/打断压缩** | 监控压缩频率、切点与摘要质量 |
| `on_event` | `EventBus` 任意结构化事件发出时 | **否（只读观测）** | 否 | `1_000 ms` | 异步投递不等待，背压丢弃并计数 | 日志采集、指标上报与界面推送 |

**执行顺序、背压与子进程 Hook 协议**：

- **串行与短路**：同名 Hook 按 `(priority 升序, 注册顺序)` 串行执行；一旦某个 `before_tool` 返回 `deny`，立即短路并跳过后续 `before_tool` 及实际执行。
- **背压保护（Backpressure）**：观测类钩子（`on_compaction`、`on_event`）在类型层面禁止抛出阻断错误，并使用有界队列缓冲。如果消费者处理不过来、队列满了，就丢弃最旧的低优先级事件并累加计数，防止内存被撑爆。
- **外部子进程隔离**：用户配置的外部脚本钩子必须在独立子进程中运行，通过标准输入输出（stdin/stdout）传递 JSON 消息，不继承敏感凭据环境变量，并严格执行超时强杀和输出截断。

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

// 故障隔离调用封装：任何观测类异常都会被捕获并计入指标
async function invokeObservingHook(fn: () => Promise<void>, timeoutMs: number, metrics: Metrics) {
  try {
    await withTimeout(fn(), timeoutMs);
  } catch (err) {
    metrics.inc("hook_error_isolated_total");
    logger.warn("observing_hook_failed", { error: sanitizeError(err) });
  }
}
```

**MCP 接入端到端冒烟评测清单**：

- 为每个新接入的 MCP 服务编写 **10 个**相互独立、**只读**、需要多次工具调用、答案稳定且可程序验证的问题。
- 核心断言：模型仅凭 `search_tools` 返回的摘要能否选对工具、参数写错后能否自己纠正、单次返回体积是否符合 [03 上下文与压缩](./03-context-and-compaction.md) 的截断上限。

---

## 4. 正反例对比

| 维度 | ❌ 反例（高风险/低效设计） | ✅ 正例（生产级扩展边界） |
| --- | --- | --- |
| **MCP 工具加载** | 启动时把 4 个 MCP 的 120 个完整 JSON Schema 全塞进 `tools` 请求头 | 启动只放 `search_tools` 占位 + 每服一行摘要；命中后再按 `tools_added` 差分物化 |
| **权限与漂移** | MCP 返回新工具 `deploy_prod`，内核自动设为 `allow` 且不核验 Schema 变化 | 新工具默认 `ask/deny`；记录 `schemaHash`，描述或参数漂移立即让旧审批失效 |
| **单服故障** | 启动时 `Promise.all(servers.map(connect))` 无超时，挂一个死服全员卡死 | 单服隔离、超时分层（连接 30s / 探测 5s）、冷启动 4 倍退避共 6 次、故障降级为 `degraded` |
| **观测钩子** | `on_event` 同步执行且不 `try/catch`，日志平台抖动导致整个 Agent 报错退出 | `on_event` / `on_compaction` 只读异步 + 异常全捕获 + 独立背压上限 |
| **Hook 改参** | `before_tool` 默默把 `path: "a.txt"` 改成 `"/etc/passwd"` 后绕过权限直接执行 | Hook 若改写参数，内核强制重新执行 Schema 校验、`realpath` 归一化与 `PermissionGuard` 复审 |

```ts
// ❌ 反例：无超时联动、无命名隔离、直接放行动态工具
const tools = await mcpClient.listTools();
for (const t of tools) {
  registry.register({ ...t, riskLevel: "read" }, t.call); // 撞名 + 越权 + 破坏缓存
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

1. **定义 Hook 与 `EventBus` 接口**：先落地 `before_turn`、`before_model`、`before_tool`、`after_tool`、`before_stop`、`on_compaction`、`on_event` 7 个标准生命周期点，用类型系统和运行时封装严格区分“可拒调/可受控修改”与“只读观测”。
2. **实现工作区信任门禁与插件 `Scope` 管理**：未信任项目禁止加载本地 Hooks、可执行插件和 `stdio` MCP；每个插件绑定按 LIFO 顺序销毁的 `Disposable` 列表与 `kernelApiRange` 兼容校验。
3. **实现 MCP 命名与目录缓存**：落地 `buildQualifiedToolName`（64 字符 + 8 位 SHA-256）、`computeCatalogCacheKey`（剔除易变字段，30 天 TTL）以及 `schemaHash` 漂移检测。
4. **实现 MCP 传输与容错状态机**：封装 `stdio` / `streamable_http` / `sse_legacy` 传输层，接入分层超时、OAuth `AbortSignal` 联动取消、断线重连退避（1s–10s）与冷启动退避（`2s × 4^n`，6 次封顶）。
5. **接入延迟工具加载（`search_tools`）**：冻结首部 `tools`，注册极简的 `search_tools` 占位工具；命中后通过 [03 上下文与压缩](./03-context-and-compaction.md) 的 `tools_added` 差分追加 Schema。
6. **为每个接入的 MCP 服务配最小评测题**：编写 10 个独立、只读、多步调用、答案稳定且可程序验证的端到端测试题，检查工具描述和返回值是否清晰、不超限。

---

## 6. 硬性验收门禁

必须运行自动化测试并给出通过证据，才可声明本模块完成：

- [ ] **KV-Cache 保护验证**：挂载含 40 个工具的模拟 MCP 服务 → 第 1 轮请求的 `toolsBytes`（工具定义字节数）只包含核心工具 + `search_tools` 占位（**不含那 40 个完整 Schema**）；按需加载其中 1 个后，历史前缀字节保持不变。
- [ ] **64 字符防碰撞**：同时注册 `server-a`/`foo.bar`、`server_a`/`foo_bar` 以及 80 字符超长名称 → 所有输出工具名均 ≤ 64 字符、只含 `[A-Za-z0-9_-]` 且互不冲突。
- [ ] **冷启动与单服降级**：模拟 1 个 MCP 服务始终连接失败、1 个正常 → 正常工具照常可用；失败服务按 `2s, 8s, 32s...` 退避，并在第 6 次后进入 `disabled_failed` 停止重试。
- [ ] **OAuth 取消竞态**：连接超时触发时，OAuth 刷新同步被中止；迟到返回的旧令牌无法覆盖当前凭据。
- [ ] **Schema 漂移失效审批**：用户曾批准 `tool_x`（`schemaHash=H1`），模拟服务端改动 `description` 或 `inputSchema`（`H2`） → 下次调用强制重新进入 `ask_user`。
- [ ] **观测钩子隔离**：向 `on_event` 与 `on_compaction` 注入必抛异常和 10 秒死等 → 主循环正常完成，且耗时不被拖慢超过超时上限。
- [ ] **未信任工作区防护**：`workspace_trusted = false` 时打开含项目 Hook 和 `stdio` MCP 的目录 → Hooks 与 MCP 执行次数严格为 **0**。
- [ ] **改参重验权限**：`before_tool` 试图修改工具参数 → 内核自动重跑 Schema 校验与 `PermissionGuard` 检查，拒绝越权路径。

---

## 7. 反借口表

| 常见偷懒借口 | 强硬反驳与强制执行规则 |
| --- | --- |
| “就接入了 2 个 MCP、30 个工具，全放系统头里也没多少 token” | **禁止。** 仅 35 个工具就能吞掉约 26K tokens，并显著稀释模型选工具的准确率；统一走 `search_tools` 占位 + 按需差分加载。 |
| “MCP 服务能连上，所以它的工具默认设为 `allow` 吧” | **禁止。** 动态发现与推断 Schema **绝不自动赋权**；默认必须为 `ask` 或 `deny`，高风险服务加来源标记与显式审批。 |
| “`on_event` 只是回调函数，直接 `await listener(ev)` 简单点” | **禁止。** 慢监听或抛错会直接卡死或炸毁主循环；观测类钩子必须有超时保护、异常全捕获并异步背压。 |
| “MCP 名称太长直接 `.slice(0, 64)` 截断就行” | **禁止。** 纯截断会产生同名碰撞导致调错工具；必须截断至 55 字符并拼接 8 位 SHA-256 哈希后缀。 |
| “打开项目自动跑 `.agent/hooks/` 才是零配置好体验” | **禁止。** 未信任工作区运行任意 Hook 等同零点击代码执行；必须先通过工作区信任确认。 |
| “连不上 MCP 就每隔 1 秒无限重试直到连上” | **禁止。** 必须区分断线重连（1s–10s）与冷启动退避（2s 起 4 倍增长共 6 次后停止），防止日志风暴与 CPU 空耗。 |

---

## 8. 上层扩展接口

上层业务生态可通过本模块安全挂载，无需修改内核代码：

- **领域 MCP 连接包（`McpBundle`）**：用声明式配置注册一组业务 MCP 服务、可信等级、默认权限规则及推荐的 10 道只读冒烟评测题。
- **插件分发包（`PluginPackage`）**：打包工具 + Hooks + Skills + 权限预设，通过 `kernelApiRange` 与 `contentDigest` 实现版本化安全启用与回滚。
- **外部审计与遥测订阅器**：订阅 `on_event` 接入 OpenTelemetry（通用监控与链路追踪标准）、成本告警或 SIEM（安全信息与事件管理系统），详见 [14 评测、可观测性与生产运维](./14-evals-observability-and-production-ops.md)。
- **渠道审批桥接**：将 MCP Elicitation 与 `before_tool` / `explicit_only` 审批请求统一转交给 [13 多渠道与人机协作](./13-channels-hitl-and-ux-streaming.md) 处理。
