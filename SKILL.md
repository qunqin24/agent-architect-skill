---
name: 智能体架构师
description: 语言无关、模型无关（兼容强弱模型）、覆盖全形态 AI Agent 产品的生产级底座构建蓝图。在从零构建、扩展、审计或调试任何 AI Agent 内核及上层能力（主循环、上下文压缩、工具权限、记忆/Skills、多 Agent、MCP、浏览器、后台任务、多渠道 HITL、评测运维）时触发。Language-agnostic, model-agnostic blueprint to build, extend, audit, or debug AI agent kernels and extensions.
metadata:
  version: "2.0.0"
---

# 智能体架构师（Agent Architect）

本 Skill 是面向所有编程语言与强弱模型的通用 Agent 底座工程蓝图。**所有相对路径均相对于本 Skill 所在目录（含本 `SKILL.md` 的目录）**，而非用户项目目录。执行动作使用通用表述（读取文件、编辑文件、运行测试），不绑定特定宿主工具；缺少文件系统或子 Agent 能力时，按对应模块声明的降级方案执行，并保留“未独立验证/仅同会话自查”说明。

> **加载铁律**：开工时只读本文件。**每次施工只加载当前正在做的 1 个模块**及其直接对齐的资产文件，严禁一次预读全部 `references/` 撑爆上下文。

---

## 1. 模式路由（Mode Router）

收到请求后，先判定任务属于哪一种模式，按对应流程推进。若信息不全，先记录默认假设（目标语言、模型是否支持原生 Tool Calling、上下文窗口、自主级别、风险边界），不因小细节阻塞。

| 模式 | 触发场景 | 首要动作 | 禁止事项 |
| --- | --- | --- | --- |
| **`New Build`**<br>从零构建 | 新建 Agent 底座、最小可行内核（MVP）或重做架构 | 1. 选定产品形态（见 §2 矩阵）<br>2. 在用户项目根目录创建 `.agent-kernel-progress.md`<br>3. 按 `01 → 07` 严格顺序逐模块施工与验收 | 跳步；一次读完多模块；无 Mock 测试证据就宣称完成 |
| **`Extend Existing`**<br>扩展现有底座 | 在已有内核上叠加多 Agent、MCP、回滚、浏览器、后台任务、渠道或评测 | 1. 检查现有代码与项目进度文件，核对 `01–07` 基线是否满足<br>2. 从 §2 矩阵选中目标扩展模块（`08–14`）<br>3. 只实现选中模块并补齐对应回归测试 | 顺手重构无关内核；一次塞入未选中的全部扩展；擅自升级锁文件依赖 |
| **`Audit`**<br>架构审计 | 评审现有 Agent 代码、设计稿或 PR 是否违反工程不变量 | 1. 按 §4 的 12 条不变量逐项核对真实代码/配置<br>2. 按需打开对应 `references/*.md` 确认边界细节<br>3. 输出「违反项 / 文件与行号 / 风险等级 / 最小修复建议」 | **未经明确授权不得修改任何代码文件**；把推测当既定事实 |
| **`Debug`**<br>故障排查 | 定位死循环、KV-Cache 失效、工具截断、崩溃重复执行、弱模型跑偏 | 1. 按下表症状直达唯一目标模块<br>2. 输出固定 5 项：症状 / 最早出错边界 / 证据 vs 假设 / 1 个判别性检查 / 最小修复与回归测试 | 盲目重写主循环；未复现先改多处代码；跳过回归测试 |

**`Debug` 症状速查表**：

| 故障症状 | 最早排查边界 | 直达模块 |
| --- | --- | --- |
| 崩溃/重启后重复扣款、重复发消息、半截 JSON 错位 | `ToolPart` 状态机 / 持久化意图 / 租约 Fencing | [01](./references/01-data-model-and-storage.md) |
| 死循环、重试风暴、截断参数仍被执行、运行中纠正不生效 | 熔断阈值 / `finish_reason` 拦截 / steering 版本 | [02](./references/02-agent-loop-and-control-flow.md) |
| 延迟与费用暴涨、KV-Cache 命中率骤降、压缩丢关键约束 | 前缀冻结 / 大结果落盘 / 压缩切点与回退 | [03](./references/03-context-and-compaction.md) |
| 越权读写、审批后参数被篡改、提示词注入外泄私有数据 | 权限格裁决 / 载荷哈希绑定 / 致命三要素 | [04](./references/04-tools-permissions-and-security.md) |
| 弱模型输出畸形 JSON、不调工具、Reasoning 签名丢失 | 协议适配 / 文本回退解析 / 厂商续接字段 | [05](./references/05-model-adapter-and-weak-models.md) |
| 跨会话记忆串号、旧结论反复复活、Skill 占满窗口 | 主体 ID / 双时间轴失效 / 清单预算与去重 | [06](./references/06-memory-skills-and-knowledge.md) |
| 验收结果不可复现、测试误报或评测环境被 Agent 污染 | Mock 确定性 / 无效运行隔离 / 完整请求抓包 | [07](./references/07-acceptance-test-suite.md) |
| 多 Agent 互踩文件、同源报告误判多方印证、预算超支 | 单层 Fork / Worktree / Handoff / 全局预算 | [08](./references/08-multi-agent-orchestration.md) |
| MCP 撑爆上下文、第三方插件漂移越权、Hooks 误跑 | 懒加载 / 漂移检测 / 工作区信任门禁 | [09](./references/09-mcp-plugins-and-hooks.md) |
| 回滚后文件与对话错位、旧测试结论未失效、外部副作用重跑 | 双轨原子快照 / 副作用隔离 / 租约复核 | [10](./references/10-checkpoints-undo-and-branching.md) |
| 浏览器操作高耗 Token 或误点、多模态图片超窗 | 无障碍树 Refs 主轨 / 预算硬联动 | [11](./references/11-browser-computer-use-and-multimodal.md) |
| 后台任务丢日志、Cron 重入/漏跑、Webhook 重复触发 | 句柄唤醒 / 时区防重入 / 验签幂等去重 | [12](./references/12-background-tasks-routines-and-triggers.md) |
| 流式断线丢消息、跨端审批失效、语音打断误取消后端 | `seq` 续传 / 草稿与提交分离 / 语音轮次 | [13](./references/13-channels-hitl-and-ux-streaming.md) |
| 线上质量无声退化、Judge 偏置、自改进引入回归 | 错误发现 / 单模式二元 Judge / TPR·TNR 校准 | [14](./references/14-evals-observability-and-production-ops.md) |

**开工前默认假设卡**（需求未明时直接记录并继续，高风险动作默认只起草或需审批）：

| 维度 | 默认取值（除非用户明确覆写） |
| --- | --- |
| 自主级别与风险 | 低风险只读自动执行；写/发/付/删等高风险动作需审批（`ask`）或默认拒绝（`deny`） |
| 目标语言与依赖 | 沿用用户仓库现有语言、测试框架与锁文件版本；不擅自引入重型框架或升级依赖 |
| 模型能力档位 | 默认同时兼容强模型与弱模型（预留 `ModelAdapter` 文本解析兜底与确定性压缩） |
| 上下文与状态时长 | 多轮持久化会话（单会话内冻结系统前缀）；跨会话记忆默认按主体 ID 隔离 |
| 验证与降级策略 | 零 API 依赖的 Mock-Model 单测优先；无子 Agent 时标明“同会话自查”，无命令环境则输出人工核验清单 |

---

## 2. 全形态产品能力矩阵（Product-to-Module Capability Matrix）

图例：`●` 必选（缺省即影响核心可用性或安全边界）；`○` 可选/按需叠加（仅在需求明确涉及时启用）。

| Agent 产品形态 | 01 | 02 | 03 | 04 | 05 | 06 | 07 | 08 | 09 | 10 | 11 | 12 | 13 | 14 |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| **Coding Agent** | ● | ● | ● | ● | ● | ● | ● | ● | ● | ● | ○ | ○ | ○ | ● |
| **General Personal Assistant（通用个人助手）** | ● | ● | ● | ● | ● | ● | ● | ○ | ● | ● | ○ | ● | ● | ○ |
| **Browser / Desktop Computer-Use Agent** | ● | ● | ● | ● | ● | ● | ● | ○ | ○ | ● | ● | ○ | ● | ● |
| **Deep Research Agent** | ● | ● | ● | ● | ● | ● | ● | ● | ● | ○ | ● | ● | ○ | ● |
| **Multi-Channel Bot（多渠道机器人）** | ● | ● | ● | ● | ● | ● | ● | ○ | ● | ○ | ○ | ○ | ● | ● |
| **Enterprise Workflow / Support Agent（企业工作流/客服）** | ● | ● | ● | ● | ● | ● | ● | ○ | ● | ○ | ○ | ● | ● | ● |
| **Autonomous Always-On Agent（7×24 自治后台）** | ● | ● | ● | ● | ● | ● | ● | ● | ● | ● | ○ | ● | ● | ● |

> **选型约束**：`01–07` 为所有形态共享的最小安全内核，**不可裁剪**；`08–14` 按上表按需叠加，未选中的模块禁止“顺手提前实现”。若某产品新增了语音实时打断或嵌入式设备更新需求，分别在 [13](./references/13-channels-hitl-and-ux-streaming.md) 与 [11](./references/11-browser-computer-use-and-multimodal.md) 的对应约束下实现。

---

## 3. 按需阅读导航表（When to Read Which File）

**规则**：每次只读取**当前正在施工或排查的 1 个模块**及其关联资产；完成并通过验收门禁后，再打开下一行。

### 3.1 深度参考模块（`references/`，共 14 份）

| 序号与链接 | 阶段 | 触发阅读时机 | 核心产出 |
| --- | --- | --- | --- |
| [01 数据模型与存储](./references/01-data-model-and-storage.md) | 内核 | 建库、定义会话/消息/工具状态机与事件日志，或查恢复撕裂 | `Session/Message/Part` 模型、6 态 `ToolPart`、Append-Only 日志、租约 Fencing |
| [02 主循环与控制流](./references/02-agent-loop-and-control-flow.md) | 内核 | 实现执行状态机、预算熔断、取消/纠正、并发批次调度 | 单一主循环、输出截断拦截、循环检测、带版本 steering 与参数级并发分组 |
| [03 上下文与压缩](./references/03-context-and-compaction.md) | 内核 | 排布提示词前缀、落盘大输出、预算扣减与历史压缩 | 冻结前缀组装、大结果外置指针、切点结构化压缩、确定性 `basic` 兜底 |
| [04 工具、权限与安全](./references/04-tools-permissions-and-security.md) | 内核 | 注册原子工具、实现路径/Shell 隔离、权限裁决与审批绑定 | 统一工具注册表、`deny > ask > allow` 格、哈希绑定审批、OS 沙箱与致命三要素阻断 |
| [05 模型适配与弱模型](./references/05-model-adapter-and-weak-models.md) | 内核 | 接入多 LLM 厂商、处理 Reasoning 签名或兼容弱模型 | `ModelAdapter` 协议层、KV-Cache 断点、重试退避、无原生工具调用兼容脚手架 |
| [06 记忆、Skills 与检索](./references/06-memory-skills-and-knowledge.md) | 内核 | 实现长期记忆、计划文件、Skill 渐进加载或混合检索 | 三层记忆与双时间轴、草案归并、1% 预算 Skill 加载器、本地优先检索链路 |
| [07 Mock 验收测试套件](./references/07-acceptance-test-suite.md) | 内核 | 内核 `01–06` 完成验收或重构后回归验证不变量 | 零 API 确定性 Mock-Model 测试套件、反向失效测试、隔离评测与全量报告 |
| [08 多 Agent 编排](./references/08-multi-agent-orchestration.md) | 扩展 | 需并行只读探索、干净审查或隔离写入子任务时 | 协调者/单层 Fork/Worktree 模式、结构化 Handoff 契约、独立 Reviewer 与全局预算 |
| [09 MCP、插件与 Hooks](./references/09-mcp-plugins-and-hooks.md) | 扩展 | 接入外部 MCP 服务、第三方插件 SDK 或生命周期 Hooks | 懒加载/Schema 漂移检测、工作区信任门禁、可撤销插件与 fail-safe EventBus |
| [10 检查点、回滚与分叉](./references/10-checkpoints-undo-and-branching.md) | 扩展 | 需 Undo/Redo、会话分叉尝试或时间旅行回放调试时 | 对话+工作区双轨原子快照、前缀复用分叉、外部副作用隔离与失效传播 |
| [11 浏览器、桌面与多模态](./references/11-browser-computer-use-and-multimodal.md) | 扩展 | 需操作网页/桌面 GUI、解析图像文档或生成安全 UI 时 | 无障碍树 Refs+CDP 主轨、视觉按需辅轨、多模态预算联动与沙箱化渲染契约 |
| [12 后台任务与定时触发](./references/12-background-tasks-routines-and-triggers.md) | 扩展 | 需异步任务、Cron 例程、Webhook 触发或持久工作流时 | 后台 Worker 句柄与唤醒、时区/防重入调度、验签幂等触发、静默时段与熔断 |
| [13 多渠道与人机协作](./references/13-channels-hitl-and-ux-streaming.md) | 扩展 | 接入 IM/Web/CLI/语音多端、流式推送或审批 UX 时 | 统一 `ChannelAdapter`、按 `seq` 断线续传、草稿/提交分离 HITL、语音打断语义 |
| [14 评测与生产运维](./references/14-evals-observability-and-production-ops.md) | 扩展 | 搭建生产监控、错误发现、LLM-Judge 校准与受控自改进 | 轨迹脱敏采集、单一失败模式二元 Judge、TPR/TNR 校准、回归门禁与回滚 |

### 3.2 机器可读资产（`assets/`，共 8 份）

| 资产链接 | 对齐模块 | 触发读取时机与核心产出 |
| --- | --- | --- |
| [session-message-part.schema.json](./assets/session-message-part.schema.json) | 01、10、13 | 编写/校验会话、消息、多态 `Part` 与 6 态 `ToolPart` 数据结构时 |
| [event-log.schema.json](./assets/event-log.schema.json) | 01、02、04、06、07、09、10、12–14 | 定义 Append-Only 事件信封、`seq` 续传、Fencing Token 与审计事件类型时 |
| [run-config.schema.json](./assets/run-config.schema.json) | 02、03、05、07、08、11、12、14 | 配置步数/Token 预算、压缩阈值、循环检测、前缀冻结、弱模型与静默时段时 |
| [tool-def.schema.json](./assets/tool-def.schema.json) | 04、05、09、11 | 声明工具风险等级、幂等性、超时、并发策略、截断模式与懒加载元数据时 |
| [permission-rule.schema.json](./assets/permission-rule.schema.json) | 04、07–09、11–13 | 实现分层权限规则（policy/session/persistent）、参数约束与审批哈希绑定时 |
| [compaction-prompt.md](./assets/compaction-prompt.md) | 03 | 实现 LLM 上下文压缩调用（作为历史末尾追加消息，严格校验 `stop`）时 |
| [memory-consolidation-prompt.md](./assets/memory-consolidation-prompt.md) | 06 | 实现离线隔离子会话的记忆去重归并（双时间轴、先落草案区）时 |
| [reviewer-prompt.md](./assets/reviewer-prompt.md) | 08、14 | 实现干净上下文独立代码审查或单一 `failure_mode_id` 二元校准 Judge 时 |

---

## 4. 全局 12 条架构不变量（MUST / NEVER）

任何模式（`New Build` / `Extend` / `Audit` / `Debug`）都必须坚守以下硬性红线，上层扩展不得绕过：

1. **KV-Cache 前缀冻结**：`system_prompt`、`frozen_tools` 与历史前段在会话内必须字节级稳定；**NEVER** 在系统提示词中混入动态时间戳、随机数或随轮变化的工具清单（动态信息只能作为末尾追加消息注入）。
2. **Intent-Before-Action**：执行任何有副作用的外部操作或工具调用前，**MUST** 先将意图、参数与租约 Fencing Token 持久化到存储/事件日志，确保崩溃恢复时能区分“未执行”与“结果未知”。
3. **禁止截断批执行**：当模型响应 `finish_reason == "length"` 或参数 JSON 残缺时，**NEVER** 执行该批任何工具调用；必须拦截并反馈模型重试或触发缩减/压缩。
4. **工具配对完整性**：每次 `tool_call` 与 `tool_result` 必须通过唯一 ID 严格成对闭合；压缩或中断时 **NEVER** 悬空工具调用，也 **NEVER** 伪造“已成功执行”的假结果凑配对。
5. **持久化 `allow` 不覆盖显式 `deny`**：权限裁决固定遵循 `deny > ask > allow` 偏序格；**NEVER** 允许会话级或持久化 `allow` 规则、自动批准模式或子 Agent 委派绕过策略级显式 `deny` 及受保护路径。
6. **审批载荷哈希绑定**：人工审批（HITL）记录必须加密绑定规范化参数哈希、主体、目标、作用域与策略版本（防 TOCTOU）；执行前若任一字段漂移，旧审批立即失效并重新请求确认。
7. **致命三要素隔离**：同一执行上下文若同时暴露「私有敏感数据 + 不可信外部内容 + 外部通信/外泄能力」，**MUST** 触发隔离、阻断或强制审批，禁止静默直通。
8. **凭据不进上下文**：API Key、Token、密码与私密凭证 **NEVER** 写入系统提示词、工具返回值、事件日志明文或长期记忆；认证与注入必须由宿主安全层绕过 LLM 直通。
9. **错误当反馈**：工具异常、权限拒绝、参数校验失败与沙箱报错 **MUST** 转化为结构化、可操作的反馈返回给模型（并脱敏），**NEVER** 直接吞掉错误或导致主循环静默崩溃。
10. **默认单 Agent 写入串行**：能单 Agent 解决的任务不拆分；确需多 Agent 并行写入时，**MUST** 使用隔离的工作区/Worktree 与串行合入契约，**NEVER** 允许多个执行者并发覆写同一工作目录。
11. **弱模型兜底**：底层循环不得假设模型永远具备强推理与完美原生 Tool Calling；**MUST** 通过适配层提供结构化解析兜底、严格 Schema 校验、确定性 `basic` 压缩与循环熔断。
12. **验证先于宣称完成**：宣称任何模块修复或完成前，**MUST** 提供本轮新执行命令的真实输出、退出码与通过摘要；**NEVER** 用“应该能过”“之前跑过”或代码目测替代验证证据。

---

## 5. 严格顺序施工协议（Sequential Build Protocol & Hard Gate）

### 5.1 标准施工顺序

- **核心底座阶段（不可跳过、严格串行）**：`01 → 02 → 03 → 04 → 05 → 06 → 07`
- **内核验收关卡**：模块 `07` 的 Mock-Model 自动化验收套件全部通过（含关键安全测试的反向验证，确保故意违规能被捕获），方可冻结内核基线。
- **能力叠加阶段（按 §2 矩阵选中项依次推进）**：在通过 `07` 后，逐个叠加 `08–14` 中被选中的模块；每新增一个扩展模块，必须先跑通该模块单测，再重跑 `07` 内核回归测试。

### 5.2 项目进度文件 `.agent-kernel-progress.md`

所有 `New Build` 与 `Extend Existing` 任务必须在**用户项目根目录**维护 `.agent-kernel-progress.md`（**禁止写入 Skill 目录**），作为上下文压缩、中断续跑与跨模型交接的唯一施工账本。每个模块收尾时必须就地更新：

```markdown
# Agent Kernel 施工进度

- 产品形态：<如 Coding Agent / Enterprise Workflow Agent>
- 目标语言与模型档位：<如 Python / Weak-Model Fallback Enabled>
- 选中扩展模块：<如 08, 09, 10, 14（未选中项禁止实现）>
- 当前活动模块：<例如 02>

| 模块 | 状态 | 产出文件 | 最近测试命令 | 通过摘要（含退出码/提交或版本） |
| --- | --- | --- | --- | --- |
| 01 数据模型与存储 | done | src/store/... | pytest tests/test_01_*.py | 12/12 passed, exit 0, rev a1b2c3d |
| 02 主循环与控制流 | in_progress | - | - | - |
| 03–07 / 选中扩展 | pending | - | - | - |
```

状态枚举仅允许：`pending` / `in_progress` / `blocked` / `done`。每次会话恢复时，**第一步先读 `.agent-kernel-progress.md`**，只加载“当前活动模块”对应的那 1 份 `references/*.md`。

### 5.3 硬性门禁规则（Hard Gate Rule）

> **硬性门禁**：`未提供本轮新跑通的 Mock-Model 自动测试证据前，任何模块一律不得标记为完成，禁止跳步进入下一模块。`

执行闭环（单模块）：
1. 读取本模块 `references/XX-*.md` 与其对齐的 `assets/*`。
2. 编写最小实现与对应确定性 Mock-Model 测试（覆盖正常路径、边界与违规拦截）。
3. 完整运行测试命令，核验全部输出与退出码 `0`（失败则只修当前模块；连续失败 3 次输出最小故障报告并标记 `blocked`，不强行前进）。
4. 对关键安全与熔断断言执行反向验证：故意注入一次违规模拟行为，确认测试确实能报错拦截。
5. 将本轮真实命令、通过数与退出码写入 `.agent-kernel-progress.md` 后，才允许把状态改为 `done` 并打开下一模块。

**有效证据 vs 无效证据**：

| 宣称结论 | 必需的新证据（缺一不可） | 不算数 / 禁止采信 |
| --- | --- | --- |
| “模块 XX 单测通过” | 本轮完整测试命令、真实退出码 `0`、通过/失败计数 | 上一轮旧结果、“代码看起来没问题”、局部跳过用例 |
| “权限/熔断/防截断已生效” | 正向放行测试 + 反向违规拦截测试均通过 | 仅测试正常路径、仅注释写明“默认拒绝” |
| “内核基线验收完成” | `07` 全量套件退出码 `0` 且无被修改/篡改的断言文件 | 手工聊两句正常、跳过反向验证用例 |
| “弱模型兼容已就绪” | 无原生工具调用 Mock 场景跑通解析兜底、校验与熔断 | 仅用强模型试跑一次成功 |

---

## 6. 通用弱模型反借口表（Universal Anti-Rationalization Table）

出现以下任一念头时，**立即停止**，按右列不可妥协指令执行：

| 偷懒借口（常见跑偏信号） | 不可妥协的反驳与指令 |
| --- | --- |
| “先把逻辑写完，最后一起补测试。” | **禁止。** 延期测试必导致契约漂移与隐蔽回归。当前模块无本轮新跑通的 Mock-Model 测试证据前，不得标 `done`，不得读下一模块。 |
| “把动态时间戳放系统提示词里无所谓。” | **禁止。** 单个变动字节即击穿整个会话的 KV-Cache 前缀，成本与延迟成倍恶化。必须冻结系统前缀，动态时间/状态一律放末尾消息。 |
| “直接把所有 MCP 工具塞进列表省事。” | **禁止。** 全量 Schema 会撑爆上下文、污染前缀缓存并显著降低弱模型选工具准确率。必须按 [09](./references/09-mcp-plugins-and-hooks.md) 做元数据目录与懒加载，且动态发现不授予权限。 |
| “先跳过权限/压缩，后面再加。” | **禁止。** 后补的安全与压缩往往绕不开核心调用链重构，且测试期就会酿成越权与爆窗。权限格（04）与压缩回退（03）属于最小内核必选项，必须默认 fail-closed。 |
| “凭记忆把所有模块一口气写完。” | **禁止。** 弱模型靠记忆批量生成必然遗漏状态机分支、配对校验与哈希绑定。必须每次只加载 1 个模块，逐段更新 `.agent-kernel-progress.md` 并过门禁。 |
| “弱模型不支持工具调用就放弃。” | **禁止。** 本底座明确模型无关。遇到无原生 Tool Calling 或 JSON 脆弱的模型，不得改坏主循环，必须按 [05](./references/05-model-adapter-and-weak-models.md) 在适配层启用文本协议回退、Schema 修复与循环熔断。 |

---

## 交付自检清单

结束当前回合前逐项确认：
- [ ] 是否明确归类了模式（`New Build` / `Extend` / `Audit` / `Debug`）且未越权改代码（Audit 模式）？
- [ ] 是否只加载了当前必需的模块与资产，未无故预读全量 `references/`？
- [ ] 若改动了代码，是否同步更新了用户项目根目录的 `.agent-kernel-progress.md` 并附带本轮新执行测试的真实输出与退出码？
- [ ] 若仍存在未验证项或降级能力（如无命令执行环境/同会话自查），是否如实标注而非宣称已通过？
