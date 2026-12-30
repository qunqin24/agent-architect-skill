# 09b. 插件 SDK、EventBus 与 Hooks 生命周期（Plugins & Hooks）

> **模块定位**：在不拖垮主循环、不泄露敏感凭据、不破坏前缀缓存的前提下，安全开放第三方插件 SDK、工作区信任门禁、`EventBus` 事件总线与完整 Hooks 生命周期契约。  
> **前置依赖**：模块 01（数据模型与持久化）、模块 02（Agent 主循环）、模块 03（上下文与压缩）、模块 04（工具与权限）（均按 SKILL.md §3 导航表按需加载）。  
> **对齐契约**：[`../assets/tool-def.schema.json`](../assets/tool-def.schema.json)、[`../assets/permission-rule.schema.json`](../assets/permission-rule.schema.json)、[`../assets/event-log.schema.json`](../assets/event-log.schema.json)。  
> **关联模块**：模块 06（记忆与 Skills）、模块 09a（MCP 协议与 Code Mode）、模块 13（多渠道与 HITL）、模块 14（评测、可观测性与生产运维）（均按 SKILL.md §3 导航表按需加载）。

## 目录

- [1. 解决的核心问题](#1-解决的核心问题)
- [2. 为什么这么设计](#2-为什么这么设计)
- [3. 最优实现方案](#3-最优实现方案)
- [4. 正反例对比](#4-正反例对比)
- [5. 分步施工指南](#5-分步施工指南)
- [6. 硬性验收门禁](#6-硬性验收门禁)
- [7. 反借口表](#7-反借口表)
- [8. 上层扩展接口](#8-上层扩展接口)

> **核心术语速查**：
> - **Hooks（生命周期钩子）**：主流程在关键节点预留的“插口”，允许外部逻辑在这些时刻检查、拦截或记录信息。
> - **EventBus（事件总线）**：系统内部的“广播站”，核心流程往外广播事件，日志、监控或界面按需订阅。
> - **Scope（资源作用域） / LIFO（后进先出）**：每个插件注册的工具、钩子和监听器都挂在同一个作用域里；卸载时按注册相反顺序自动释放，避免资源泄漏。
> - **Disposable（可销毁句柄）**：统一的资源清理对象；插件停用或热重载失败时调用它收回已注册能力。
> - **SemVer（语义化版本号）**：`主版本.次版本.修订号`（如 `1.2.0`），用于校验插件与宿主内核契约是否兼容。
> - **Fail-open（失败放行）**：观测或辅助类钩子出错、超时时记录告警，但不阻塞主流程继续往下走。
> - **Fail-closed（失败拒绝 / 默认闭锁）**：安全守卫类钩子出错、超时或异常退出时宁可拦下该次高风险操作，绝不当作放行。
> - **Payload Hash（参数摘要指纹）**：对工具参数计算出的哈希值，参数只要改了一个字符，指纹就会变。
> - **背压保护（Backpressure）**：给异步事件队列设上限；消费不过来时丢弃最旧低优事件并计数，防止内存被撑爆。

---

## 1. 解决的核心问题

把 Agent 内核开放给第三方插件和业务钩子后，线上很快会出现三类典型故障（MCP 全量工具膨胀、单服宕机、命名漂移与批处理往返风暴见模块 09a，需要时按 SKILL.md §3 导航表按需加载）：

1. **监控或日志钩子误杀主流程**：一个负责埋点、记日志或推送界面的插件，只要抛出一个未捕获的异常，或者卡顿 30 秒，就能把用户原本正常的任务流直接打断。
2. **陌生工作区自动执行恶意代码**：用户刚打开一个不信任的代码仓库，系统就自动加载并运行仓库里自带的钩子脚本和本地 MCP 配置，等于零点击远程代码执行。
3. **安全守卫故障被误当放行**：用来拦截高危操作的 `before_tool` 守卫脚本一旦丢失执行权限、语法崩溃、超时或吐出畸形 JSON，如果系统只检查“退出码是不是 `2`”，守卫自身坏掉就会直接放行危险操作。

**举个例子**：小明正在改代码，同事写的日志插件因为网络抖动报错，直接中断了小明原本正常的任务流；更糟的是，小明刚拉下一个陌生代码仓库，里面自带的脚本就差点自动执行；团队还配了一个用来拦截删除数据库命令的安全守卫脚本，某天部署时不小心跑了 `chmod -x` 去掉它的可执行权限，脚本退出码变成 `126`，旧逻辑因为只认退出码 `2` 就默许放行，差点酿成事故。本模块就是为了同时挡住这三类事故。

**何时必须读本模块**：需要构建插件与扩展系统（含 Manifest 校验、热重载安全、工作区信任门禁）、实现 `EventBus` 事件总线，或向业务层开放 `before_turn` / `before_model` / `before_tool` / `after_tool` / `before_stop` / `on_compaction` / `on_event` 钩子时。

---

## 2. 为什么这么设计

**回到小明的场景**，本模块用三招逐一化解：
- 日志统计插件报错时，只记录一条告警并把它隔离，绝不打断小明手头修改代码的任务（**观测钩子故障隔离**）。
- 陌生仓库在用户确认信任之前，不加载也不执行里面的任何项目级钩子、插件与本地 `stdio` MCP（**工作区信任门禁**）。
- 安全守卫脚本只要出现崩溃、超时、启动失败或畸形输出，一律按失败拒绝（fail-closed）拦下当前工具调用，绝不让“门卫晕倒”变成“大门敞开”（**守卫故障闭锁**）。

### 2.1 插件契约、版本校验与故障隔离

插件生态既要方便扩展和热更新，又不能让第三方代码直接篡改内核不变量：

- **强约束能力边界**：通过 `PluginContext` 只开放工具、钩子、Skills 目录与事件订阅的受控注册入口；严禁插件直接改写 `messages[]`、绕过 `PermissionGuard`、修改托管级 `deny` 规则或读取其他租户密钥。
- **作用域生命周期与 LIFO 清理**：所有插件钩子、工具和事件监听统一绑定到插件专属的 `Scope`（资源作用域）；插件停用或卸载时，按 **LIFO（后进先出）** 逆序自动销毁所有 `Disposable` 句柄，防止残留监听或悬空状态。
- **快照哈希与原子热重载**：`PluginManifest` 声明 `kernelApiRange`（兼容内核契约版本范围）与 `contentDigest`（安装包快照哈希，内容变更后旧授权失效）。热重载必须先让新实例就绪并通过校验，再原子切换注册表，最后按 LIFO 释放旧 `Scope`；新版本失败时旧版本继续运行。

### 2.2 Hooks 强类型故障边界与观测/守卫分离

生命周期钩子既要足够灵活，又不能破坏内核稳定性：

- **强类型约束故障边界**：所有插件钩子绑定到统一的资源作用域（`Scope`）。在类型层面强制规定：只有 `before_tool`（工具执行前）允许返回错误并拒绝调用，其余观测类钩子（如日志、压缩通知）的错误类型全部设为 `never`，从根本上杜绝观测插件弄挂主循环。
- **标准生命周期收敛**：完整设计可覆盖 12 类生命周期事件，其中结束前检查（`before_stop`）支持验收拦截。内核收敛出 7 个核心钩子（`before_turn`、`before_model`、`before_tool`、`after_tool`、`before_stop`、`on_compaction`、`on_event`），并支持把用户自定义的文件钩子放进独立子进程里运行，与主进程隔离。
- **明确区分守卫故障与观测故障**：挂在 `before_tool` 上的守卫脚本默认为安全守卫（`is_security_guard: true`），崩溃/超时/启动失败/畸形输出一律 **fail-closed（拒绝）**；而 `on_event`、`on_compaction`、`after_tool` 等非安全观测/辅助类钩子一律 **fail-open（隔离告警）**，绝不阻塞或打断主循环。

### 2.3 未信任工作区默认全禁用

在用户明确确认信任当前目录之前，**禁止加载并执行该工作区里的任何 Hooks、可执行插件、项目级扩展与本地 `stdio` MCP，且不得初始化相关敏感子系统**。这样可以彻底阻断打开陌生仓库时的零点击远程代码执行。

---

## 3. 最优实现方案

### 3.1 插件与扩展 SDK 契约及热重载安全

`SemVer` 指语义化版本号（主版本.次版本.修订号，如 `1.2.0`）；`Disposable` 指统一的可销毁句柄，插件卸载时自动调用它清理已注册的工具、钩子与事件监听。

```ts
export interface Disposable {
  dispose(): void;
}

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

// 插件资源作用域：按 LIFO（后进先出）逆序自动清理所有已注册能力
export class PluginScope implements Disposable {
  private readonly disposables: Disposable[] = [];
  private disposed = false;

  track(d: Disposable): Disposable {
    if (this.disposed) {
      d.dispose();
      return { dispose: () => {} };
    }
    this.disposables.push(d);
    return d;
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    while (this.disposables.length > 0) {
      const item = this.disposables.pop()!;
      try {
        item.dispose();
      } catch (err) {
        logger.warn("plugin_dispose_failed", { error: sanitizeError(err) });
      }
    }
  }
}
```

**原子热重载与信任门禁流程（伪代码）**：

```text
function reload_plugin(manifest, new_factory, workspace_trusted, kernel_api_version, registry, metrics):
  // 1. 工作区信任门禁：未信任目录禁止加载任何 project_local 可执行插件与 Hooks
  if manifest.source == "project_local" and not workspace_trusted:
    metrics.inc("plugin_blocked_untrusted_workspace_total")
    return Err("workspace_not_trusted")

  // 2. 内核契约版本与内容摘要检查
  if not semver_satisfies(kernel_api_version, manifest.kernelApiRange):
    return Err("incompatible_kernel_api")
  verify_content_digest_and_approval(manifest.id, manifest.contentDigest)

  // 3. 三步原子热重载：新实例就绪并校验通过 -> 原子切换注册表 -> 按 LIFO 释放旧 Scope
  next_scope = new PluginScope()
  staged_entries = new StagedRegistry()
  try:
    ctx = create_restricted_plugin_context(next_scope, staged_entries, manifest)
    new_factory.activate(ctx)
    validate_staged_entries(staged_entries)  // 校验 Schema、权限预设与钩子超时上限
  catch err:
    // 新版本失败：立即清理临时 Scope，旧版本保持原样继续运行
    next_scope.dispose()
    metrics.inc("plugin_reload_rolled_back_total")
    logger.warn("plugin_reload_failed", { pluginId: manifest.id, error: sanitizeError(err) })
    return Err("activation_failed")

  old_scope = registry.atomic_swap(manifest.id, staged_entries, next_scope, manifest.contentDigest)
  if old_scope != null:
    old_scope.dispose()  // LIFO 逆序清理旧工具、旧钩子与旧事件订阅
  return Ok()
```

**生命周期与热重载规则**：

1. **工作区信任门禁**：当 `source == "project_local"` 且当前工作区尚未获得用户明确信任时，**禁止加载其任何 Hooks、可执行插件和 `stdio` MCP**（且不得初始化相关敏感子系统）。
2. **版本校验与原子切换**：加载前校验 `kernelApiRange` 是否兼容；激活时锁定已审快照（`contentDigest`）。热重载按以下三步执行：`新实例就绪并校验通过 → 原子切换注册表 → 按 LIFO 逆序释放旧 Scope 句柄`。新版本校验失败则继续保留旧版本运行并记录告警。
3. **故障隔离**：插件初始化或单次执行抛出的异常，一律在内核边界捕获，仅停用该插件或返回工具错误，绝不让宿主进程崩溃。

### 3.2 完整 Hooks 与 EventBus 生命周期矩阵

下表中用到的术语：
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
- **改参完整复审**：`before_tool` 若返回 `updatedArgs`，内核必须按新参数重算 `payload_hash`，重新执行 Schema 校验、`realpath` 路径归一化与 `PermissionGuard` 检查（详见模块 04，需要时按 SKILL.md §3 导航表按需加载）；如果改参后权限变为 `ask`，同样必须暂停等待人工审批。
- **背压保护（Backpressure）**：观测类钩子（`on_compaction`、`on_event`）在类型层面禁止抛出阻断错误，并使用有界队列缓冲。如果消费者处理不过来、队列满了，就丢弃最旧的低优先级事件并累加计数，防止内存被撑爆。
- **外部子进程隔离**：用户配置的外部脚本钩子必须在独立子进程中运行，通过标准输入输出（stdin/stdout）传递 JSON 消息，不继承敏感凭据环境变量，并严格执行超时强杀和输出截断。

#### 3.2.1 明确阻断信号 vs 守卫自身故障的失败语义（原 §3.4.1，适用等级：Standard / Production）

> **术语大白话**：**fail-closed（失败拒绝 / 默认闭锁）**就是“门卫自己晕倒了，大门必须先关着，不能让所有人趁乱闯进去”；**fail-open（失败放行）**则是“拍照记录员相机坏了，不影响大家正常进出”。

举个日常例子：团队写了一个安全守卫 Hook（挂在 `before_tool`），用来拦截删除数据库或外泄密钥的命令。脚本约定“返回退出码 `2` 才表示拦截”。某天有人部署时不小心跑了 `chmod -x` 去掉了它的可执行权限，或者脚本里改出了一个语法错误崩溃退出（退出码 `126` / `1`）。如果系统天真地认为“只要退出码不是 `2` 就算放行”，安全守卫一旦坏掉就会彻底形同虚设，危险命令全部溜过去！

因此，必须严格把**明确阻断信号**、**明确放行**与**守卫自身故障**拆开归类，并按 Hook 类别决定最终动作：

| 子进程 / Hook 退出或输出情形 | 归类结果 | 安全守卫类 Hook（如 `before_tool` 及策略守卫） | 非安全观测/辅助类 Hook（如 `on_event`、`on_compaction`、`after_tool`） |
| --- | --- | --- | --- |
| 结构化返回 `action: "deny"` 或退出码 **`2`** | `explicit_deny`（明确阻断） | **拒绝（`deny`）**，返回原因并记录审计 | 不适用（观测类无阻断权） |
| 退出码 `0` 且输出合法 `action: "allow"` / `"annotate"`（或约定允许的空输出） | `explicit_allow`（明确放行） | 放行（若含 `updatedArgs` 必重验 Schema 与权限） | 正常应用 |
| 其他非零退出码（如 `1`、`126`、`127`）、被信号杀死 | `guard_crash`（脚本崩溃/异常退出） | **默认拒绝（fail-closed → `deny`）** | 隔离告警（fail-open），主循环继续 |
| 丢失可执行权限（`EACCES`）、脚本不存在（`ENOENT`） | `guard_spawn_error`（启动失败） | **默认拒绝（fail-closed → `deny`）** | 隔离告警（fail-open），主循环继续 |
| 超过 `timeoutMs` 被强杀 | `guard_timeout`（执行超时） | **默认拒绝（fail-closed → `deny`）** | 隔离告警（fail-open），主循环继续 |
| 输出畸形/无法解析的 JSON、字段缺失或被截断 | `guard_bad_output`（输出解析失败） | **默认拒绝（fail-closed → `deny`）** | 隔离告警（fail-open），主循环继续 |

```text
function classify_hook_outcome(is_security_guard, spawn_err, timed_out, signal, exit_code, stdout):
  if spawn_err != null:
    return is_security_guard ? deny("guard_spawn_error: " + spawn_err.code) : isolate_warn("spawn_error")
  if timed_out or signal != null:
    return is_security_guard ? deny("guard_timeout_or_signal") : isolate_warn("timeout_or_signal")
  if exit_code == 2:
    // 明确阻断信号（退出码 2）：仅对有阻断权的安全守卫类 Hook 生效；观测/辅助类无阻断权，只记录告警
    return is_security_guard
      ? deny(extract_reason_or_default(stdout, "blocked_by_hook_exit_2"))
      : isolate_warn("non_blocking_hook_exit_2_ignored")
  if exit_code != 0:
    // 其他非零退出码（1/126/127 等）：对安全守卫绝不能当作放行！
    return is_security_guard ? deny("guard_nonzero_exit_" + exit_code) : isolate_warn("nonzero_exit_" + exit_code)
  parsed = parse_hook_json_strict(stdout)
  if parsed.is_err():
    return is_security_guard ? deny("guard_bad_output") : isolate_warn("bad_output")
  if parsed.value.action == "deny":
    // 结构化 action: "deny" 同样仅对有阻断权的安全守卫类 Hook 生效；观测/辅助类只记录告警不阻断主流程
    return is_security_guard
      ? deny(parsed.value.reason ?? "blocked_by_hook")
      : isolate_warn("non_blocking_hook_deny_ignored")
  return allow_or_annotate(parsed.value)
```

> **设计提示**：如果用户确实配置了某个“非关键提示类脚本”且不希望它故障时拦住工具调用，必须在注册时显式标为 `is_security_guard: false` 并降级到非阻断挂点（如 `after_tool` 或 `on_event`）；**凡是挂在 `before_tool` 上的守卫脚本，一律默认为 `is_security_guard: true`（fail-closed）**。

### 3.3 EventBus 背压与子进程 Hook 最小线协议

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

// 有界异步 EventBus：永不阻塞发布者，满队列时丢弃最旧低优先级事件并计数
export class BoundedEventBus {
  private readonly queue: Array<{ ev: KernelEvent; priority: "high" | "low" }> = [];
  private readonly opts: EventBusOptions;
  private droppedEventsCount = 0;

  constructor(opts: EventBusOptions) {
    this.opts = opts;
  }

  publish(ev: KernelEvent, priority: "high" | "low" = "low"): void {
    if (this.queue.length >= this.opts.maxQueueSize) {
      const dropIdx = this.queue.findIndex((item) => item.priority === "low");
      if (dropIdx >= 0) {
        this.queue.splice(dropIdx, 1);
      } else {
        this.queue.shift();
      }
      this.droppedEventsCount += 1;
    }
    this.queue.push({ ev, priority });
    this.scheduleDrain();
  }

  get droppedCount(): number {
    return this.droppedEventsCount;
  }

  private scheduleDrain(): void {
    // 异步分批派发给订阅者，每个监听器包裹 invokeObservingHook(..., this.opts.listenerTimeoutMs, metrics)
  }
}
```

**外部子进程 Hook 调用最小规则**：

1. **最小环境变量透传**：仅传入明确允许的非敏感环境变量，严禁把云凭据、模型密钥或其他租户令牌继承给外部脚本子进程。
2. **输入先脱敏、输出限字节**：向 `stdin` 写入的 `SubprocessHookRequest.payload` 必须提前脱敏；读取 `stdout` 施加硬字节上限，避免脚本无限输出拖垮宿主内存。
3. **统一走 `classify_hook_outcome`**：启动失败（`EACCES`/`ENOENT`）、超时强杀、信号退出、非零退出码（非 `2`）、输出解析失败或被截断，全部交由 §3.2.1 的 `classify_hook_outcome` 判定；安全守卫一律 `deny`，观测类一律告警隔离。

---

## 4. 正反例对比

| 维度 | ❌ 反例（高风险/脆弱设计） | ✅ 正例（生产级扩展边界） |
| --- | --- | --- |
| **观测钩子** | `on_event` 同步执行且不 `try/catch`，日志平台抖动导致整个 Agent 报错退出 | `on_event` / `on_compaction` 只读异步 + 异常全捕获 + 有界队列背压计数 |
| **Hook 改参** | `before_tool` 默默把 `path: "a.txt"` 改成 `"/etc/passwd"` 后绕过权限直接执行 | Hook 若改写参数，内核强制重新执行 Schema 校验、`realpath` 归一化、`payload_hash` 重算与 `PermissionGuard` 复审 |
| **守卫自身故障** | `before_tool` 守卫脚本退出码不是 `2`（如 `126` 权限丢失或超时）就默许放行 | 明确区分 `explicit_deny`、`explicit_allow` 与守卫故障；安全守卫崩溃/超时/启动失败/畸形输出一律 **fail-closed 拒绝** |
| **观测类误阻断** | 允许 `on_event` 或 `after_tool` 返回 `action: "deny"` 或退出码 `2` 直接杀掉任务 | 观测/辅助类钩子无阻断权；遇到 `exit_code == 2` 或 `action: "deny"` 仅记录告警并隔离，主循环继续 |
| **工作区信任** | 打开陌生代码仓库就自动运行其项目级 Hooks、插件与本地 `stdio` MCP | `workspace_trusted == false` 时默认全禁用，未确认信任前不得加载执行或初始化敏感子系统 |
| **插件热重载** | 先卸载旧插件并清空注册表，再尝试启动新插件，结果新插件报错导致服务中断 | 新实例先就绪并校验通过 → 原子切换注册表 → 按 LIFO 逆序释放旧 `Scope`；失败自动保留旧版本 |
| **插件能力边界** | 把内核 `messages[]` 引用或全局权限表直接传给第三方插件自由修改 | `PluginContext` 仅暴露受控注册入口；严禁改写历史消息、绕过 `PermissionGuard` 或修改托管级 `deny` 规则 |

```ts
// ❌ 反例：同步无隔离触发观测钩子 + 守卫失败默许放行
await listener(ev); // 日志回调慢或抛错会直接卡死/炸毁主循环
const res = spawnSync(guardScript, { input: JSON.stringify(payload) });
if (res.status === 2) return { action: "deny" };
return { action: "allow" }; // 危险！脚本 chmod -x (126)、崩溃 (1) 或超时全部被放行

// ✅ 正例：观测钩子异步隔离 + 安全守卫走 classify_hook_outcome 默认闭锁
eventBus.publish(ev, "low"); // 有界队列异步派发，监听器包裹 invokeObservingHook
const outcome = classifyHookOutcome(
  /* isSecurityGuard */ true, // 挂在 before_tool 上默认 fail-closed
  res.error,
  res.timedOut,
  res.signal,
  res.status,
  res.stdoutTruncated ? "{truncated" : res.stdout
);
if (outcome.action === "deny") return outcome;
if (outcome.updatedArgs) {
  revalidateSchemaAndPermissions(toolDef, outcome.updatedArgs); // 改参必重算指纹并重验权限
}
```

---

## 5. 分步施工指南

1. **定义 Hook 与 `EventBus` 接口**：先落地 `before_turn`、`before_model`、`before_tool`、`after_tool`、`before_stop`、`on_compaction`、`on_event` 7 个标准生命周期点，用类型系统和运行时封装严格区分“可拒调/可受控修改”与“只读观测”（观测类错误类型设为 `never`）。
2. **实现工作区信任门禁与插件 `Scope` 管理**：未信任项目禁止加载本地 Hooks、可执行插件和 `stdio` MCP（且不初始化敏感子系统）；每个插件绑定按 LIFO 顺序销毁的 `Disposable` 列表、`kernelApiRange` 兼容校验与 `contentDigest` 快照校验。
3. **实现三步原子热重载**：按“新实例就绪并校验通过 → 原子切换注册表 → LIFO 释放旧 `Scope`”实现热更新，确保新版本初始化失败时旧版本不受影响。
4. **落地 `classify_hook_outcome` 与子进程隔离协议**：实现基于 `stdin`/`stdout` JSON 的独立子进程调用封装（最小环境变量透传、入参脱敏、输出限字节、超时强杀），严格按 §3.2.1 分类 `explicit_deny`、`explicit_allow`、`guard_crash`、`guard_spawn_error`、`guard_timeout`、`guard_bad_output`；`before_tool` 默认 `is_security_guard: true`（fail-closed），观测类钩子默认 `fail-open`。
5. **实现 `before_tool` 串行短路与改参完整复审**：按 `(priority 升序, 注册顺序)` 串行执行同名 Hook；任一 `before_tool` 返回 `deny` 立即短路；返回 `updatedArgs` 时重算 `payload_hash` 并重跑 Schema 校验、`realpath` 归一化与 `PermissionGuard` 检查。
6. **实现有界异步 `EventBus` 与背压计数**：落地 `maxQueueSize`（默认 `1_000`）与 `listenerTimeoutMs`（默认 `1_000 ms`），满队列时丢弃最旧低优事件并递增 `dropped_events_count`，监听器异常统一计入 `hook_error_isolated_total`。

---

## 6. 硬性验收门禁

必须运行自动化测试并给出通过证据，才可声明本模块完成：

- [ ] **观测钩子隔离**：向 `on_event` 与 `on_compaction` 注入必抛异常和 10 秒死等 → 主循环正常完成，且耗时不被拖慢超过超时上限（`1_000 ms` / `2_000 ms`），`hook_error_isolated_total` 计数递增。
- [ ] **未信任工作区防护**：`workspace_trusted = false` 时打开含项目 Hook、可执行插件和 `stdio` MCP 的目录 → Hooks、插件与 MCP 执行次数严格为 **0**，且未初始化敏感子系统。
- [ ] **改参重验权限**：`before_tool` 试图修改工具参数（如改为敏感路径或高风险参数） → 内核自动重算 `payload_hash` 并重跑 Schema 校验、`realpath` 归一化与 `PermissionGuard` 检查，拒绝越权路径或重新进入 `ask` 审批。
- [ ] **安全守卫失败闭锁（fail-closed）矩阵**：在 `before_tool` 守卫 Hook（默认 `is_security_guard = true`）下依次模拟 6 类情形：
  - 退出码 `2` 或合法 `{ action: "deny" }` → 返回 `deny` 并记录审计；
  - 退出码 `0` 且合法 `{ action: "allow" }` → 正常放行；
  - 退出码 `1`、`126`、`127` 或被信号杀死 → **全部返回 `deny`（fail-closed）**；
  - `EACCES`（模拟 `chmod -x`）或 `ENOENT`（脚本缺失） → **全部返回 `deny`（fail-closed）**；
  - 超过 `timeoutMs` 被强杀 → **返回 `deny`（fail-closed）**；
  - 输出畸形 JSON、字段缺失或超字节截断 → **返回 `deny`（fail-closed）**。
- [ ] **非安全观测/辅助类 Hook 无阻断权（fail-open）**：在 `on_event` / `on_compaction` / `after_tool` 中分别返回退出码 `2`、结构化 `action: "deny"`、退出码 `1`、超时与畸形 JSON → **全部仅记录告警并隔离**，主流程正常完成，绝不误阻断。
- [ ] **插件原子热重载与 LIFO 清理**：
  - *用例 A（成功热重载）*：先加载 `v1` 并注册 3 个 `Disposable` 资源，再热重载为 `v2` → 新实例校验通过后原子切换，`v1` 的 3 个句柄严格按 **3 → 2 → 1（LIFO）** 顺序释放。
  - *用例 B（失败回滚）*：模拟 `v3` 初始化抛错或 `kernelApiRange` 不兼容 → 拒绝切换，`v2` 仍继续正常运行，临时 `Scope` 被彻底释放且无泄漏监听。
- [ ] **EventBus 背压保护**：设 `maxQueueSize = 10` 并向慢消费者突发写入 50 条低优事件 → 发布者不阻塞，队列长度不超过 10，`dropped_events_count == 40`，进程内存稳定。

---

## 7. 反借口表

| 常见偷懒借口 | 强硬反驳与强制执行规则 |
| --- | --- |
| “`on_event` 只是回调函数，直接 `await listener(ev)` 简单点” | **禁止。** 慢监听或抛错会直接卡死或炸毁主循环；观测类钩子必须有超时保护、异常全捕获并异步背压。 |
| “打开项目自动跑 `.agent/hooks/` 才是零配置好体验” | **禁止。** 未信任工作区运行任意 Hook 等同零点击代码执行；必须先通过工作区信任确认。 |
| “安全守卫脚本只要退出码不是 `2` 就说明没拦，直接放行就行” | **禁止。** `chmod -x`（`126`）、脚本崩溃（`1`）、超时或畸形输出绝不等于放行。凡挂在 `before_tool` 的守卫脚本默认 `is_security_guard: true`，异常一律 fail-closed 拒绝。 |
| “让 `after_tool` 或 `on_event` 也能顺手返回 `deny` 中断任务更灵活” | **禁止。** 观测与后置辅助钩子无阻断权；只有 `before_tool` 可拒绝单次工具调用，防止埋点故障误杀主流程。 |
| “`before_tool` 改完参数是插件自己决定的，不用再跑权限检查了吧” | **禁止。** 改参后必须重算 `payload_hash` 并完整重跑 Schema 校验、`realpath` 归一化与 `PermissionGuard` 检查，否则会沦为权限绕过后门。 |
| “热重载插件直接先卸旧的再装新的，代码少一半” | **禁止。** 新版本一旦激活失败会导致服务真空或丢失当前注册能力。必须先就绪校验新实例，再原子切换注册表并按 LIFO 释放旧 `Scope`。 |
| “把 `messages[]` 直接暴露给插件改起来方便” | **禁止。** 直接改写历史会破坏 KV-Cache 前缀、审计完整性与安全边界；插件只能通过 `PluginContext` 提供的受控接口扩展能力。 |

---

## 8. 上层扩展接口

上层业务生态可通过本模块安全挂载，无需修改内核代码：

- **插件分发包（`PluginPackage`）**：打包工具 + Hooks + Skills + 权限预设，通过 `kernelApiRange` 与 `contentDigest` 实现版本化安全启用与回滚。
- **外部审计与遥测订阅器**：订阅 `on_event` 接入通用分布式链路追踪与监控标准、成本告警或 SIEM（安全信息与事件管理系统），详见模块 14（评测、可观测性与生产运维，需要时按 SKILL.md §3 导航表按需加载）。
- **渠道审批桥接**：将 `before_tool` / `explicit_only` 审批请求统一转交给模块 13（多渠道与人机协作，需要时按 SKILL.md §3 导航表按需加载）处理。
- **子进程 Hook 执行器（`SubprocessHookRunner`）**：可插拔替换外部脚本隔离载体（如受限沙箱或容器化执行器），必须保留最小环境变量透传、输出字节上限、超时强杀与 §3.2.1 `classify_hook_outcome` 失败语义。
- **工作区信任提供器（`WorkspaceTrustProvider`）**：对接桌面端、终端或租户级策略仓库，在加载任何 `project_local` 插件、Hooks 与本地 `stdio` MCP 前提供不可绕过的信任判定结果。
