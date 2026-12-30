---
name: agent-architect
description: Builds, extends, audits, or debugs language-agnostic, model-agnostic AI Agent runtime kernels and extensions (main loop, KV-Cache compaction, tool permissions, memory/skills, multi-agent, MCP/Code Mode, plugins/hooks, checkpoints, browser/multimodal, background routines, multi-channel HITL, evals). Trigger on requests like「从零搭一个 AI Agent」「做编程助手/数字员工」「审计 Agent 权限和上下文压缩」「build an AI agent kernel」「design agent loop/compaction/permissions」. 不适用于：只写普通 Skill、单纯调 prompt、调用现成 SDK 搭简单对话包装、或与 Agent 运行时内核无关的常规业务开发 / Not for writing standalone skills, prompt tweaking, thin API chat wrappers, or non-agent app code.
metadata:
  version: "2.1.0"
---

# 智能体架构师（Agent Architect）

语言无关、模型无关（兼容旗舰推理模型与轻量小模型）的 AI Agent 底座工程蓝图，目标是搭出**不丢状态、不越权、不失控、省成本**的智能体内核。

**路径约定**：下文相对路径均相对于本 `SKILL.md` 所在目录，而非用户项目目录。缺少文件系统或子 Agent 能力时按模块降级方案执行，并如实注明“未独立验证 / 仅同会话自查”。

> **加载铁律**：开工时只读本文件。**每次施工只加载当前正在做的 1 个模块**及其直接对齐的资产文件，严禁一次预读全部 `references/`。

---

## 1. 模式路由（Mode Router）

先判定任务模式；信息不全时记录默认假设并继续（默认假设卡与 Debug 症状速查表见 [00 手册](./references/00-matrix-glossary-and-debug.md)）。

| 模式 | 触发场景 | 首要动作 | 禁止事项 |
| --- | --- | --- | --- |
| **`New Build`** | 从零搭建 / 重做内核 | 选工程等级（§2）→ 查产品形态矩阵（00 手册）→ 在用户项目根目录建 `.agent-kernel-progress.md` → 串行施工 | 跳步；多模块预读；无 Mock-Model 证据标 `done` |
| **`Extend Existing`** | 现有内核叠加新能力 | 核对基线（`Standard`/`Production` 查 `01–07`；`Lite` 补最小前置）→ 选中目标扩展并加回归测试 | 顺手重构无关内核；塞入未选中扩展；升级锁文件 |
| **`Audit`** | 评审代码 / 设计稿 | 只读对照 §4 十二条红线，输出「违反项 / 文件与行号 / 风险等级 / 最小修复建议」 | 未经授权修改任何代码；把推测当事实 |
| **`Debug`** | 排查线上 / 测试故障 | 查 `00 手册` 症状表直达唯一模块，输出固定 5 项：症状 / 最早出错边界 / 证据 vs 假设 / 判别检查 / 最小修复与回归 | 盲目重写主循环；未复现多处乱改；跳过回归测试 |

---

## 2. 工程等级（Engineering Profiles）

| 等级 | 适用场景 | 必需模块与状态 | 明确不强制 | 不可妥协底线 |
| --- | --- | --- | --- | --- |
| **`Lite`** | 个人脚本、CLI 原型、PoC | `02 核心` + `04 核心` + `07 核心`（内存/单文件状态） | 重型持久化、压缩、双时间轴记忆、多 Agent、MCP、评测 | `deny > ask > allow`、截断拒执行整批、凭据不进上下文 |
| **`Standard`** | 内部/团队正式产品 | 完整 `01–07` + 按需挑 1–2 个 `08–14` 扩展 | 未用到的扩展（禁止提前堆砌） | §4 全部 12 条不变量 |
| **`Production`** | 多租户 SaaS、7×24 自治、商用 | 完整 `01–07` + 按形态矩阵叠加全部对应扩展 | 矩阵标 `○` 且业务不涉及项 | §4 全部 12 条不变量与完整验收门禁 |

> 完整 **8×15 全形态产品能力矩阵**（覆盖 7 类产品形态、`01`–`14` 含 `09a` 与 `09b`）见 [00 手册](./references/00-matrix-glossary-and-debug.md)。

---

## 3. 按需阅读导航表

### 3.1 参考模块（`references/`，共 16 份）

| 模块 | 阶段 | 触发时机与核心产出 |
| --- | --- | --- |
| [00 矩阵、术语与排查](./references/00-matrix-glossary-and-debug.md) | 查表 | 查术语速记、Debug 症状表、默认假设卡、8×15 产品矩阵、进度模板与反借口表 |
| [01 数据模型与存储](./references/01-data-model-and-storage.md) | 内核 | `Session/Message/Part`、6 态 `ToolPart`、Append-Only 日志、租约令牌与 `ProvenanceMeta` |
| [02 主循环与控制流](./references/02-agent-loop-and-control-flow.md) | 内核 | 单一主循环、截断拦截、循环熔断、带版本 `Steering` 与并发分组 |
| [03 上下文与压缩](./references/03-context-and-compaction.md) | 内核 | 前缀冻结、大结果落盘、结构化压缩与核验、可逆折叠、世界状态增量注入 |
| [04 工具、权限与安全](./references/04-tools-permissions-and-security.md) | 内核 | 工具注册、`deny > ask > allow`、哈希审批、致命三要素隔离、任务意图授权 |
| [05 模型适配与轻量小模型](./references/05-model-adapter-and-weak-models.md) | 内核 | `ModelAdapter`、思考块签名、空闲缓存保活与增量续接、无原生工具调用兜底 |
| [06 记忆、Skills 与检索](./references/06-memory-skills-and-knowledge.md) | 内核 | 双时间轴记忆、草案归并、子代理记忆作用域、1% 预算 Skill 加载、本地检索 |
| [07 Mock 验收测试套件](./references/07-acceptance-test-suite.md) | 内核 | 零 API 确定性 Mock-Model 测试（T01–T27）、反向违规验证与隔离评测 |
| [08 多 Agent 编排](./references/08-multi-agent-orchestration.md) | 扩展 | `fresh`/`fork` 子代理、Worktree、留言板、独立审查与用量归集 |
| [09a MCP 与受限代码编排](./references/09a-mcp-and-code-mode.md) | 扩展 | MCP 懒加载目录、Code Mode 真隔离解释器、权限穿透、三重硬预算与不重放 |
| [09b 插件与生命周期 Hooks](./references/09b-plugins-and-hooks.md) | 扩展 | 插件 SDK、信任门禁、定义漂移检测、守卫 Hook 默认拒绝（`fail-closed`） |
| [10 检查点、回滚与分叉](./references/10-checkpoints-undo-and-branching.md) | 扩展 | 对话+工作区双轨原子快照、共享前缀分叉、外部副作用隔离与失效传播 |
| [11 浏览器、桌面与多模态](./references/11-browser-computer-use-and-multimodal.md) | 扩展 | 无障碍树 Refs/CDP 主方案、截图辅轨、多模态预算联动与隔离渲染 |
| [12 后台任务与定时触发](./references/12-background-tasks-routines-and-triggers.md) | 扩展 | 后台句柄、持久化任务图、自底向上中止、时区 Cron 防重入、Webhook 验签去重 |
| [13 多渠道与人机协作](./references/13-channels-hitl-and-ux-streaming.md) | 扩展 | `ChannelAdapter`、按 `seq` 续传、草稿/提交分离审批、语音打断语义 |
| [14 评测与生产运维](./references/14-evals-observability-and-production-ops.md) | 扩展 | 轨迹脱敏、子代理成本归因、单一失败模式二元 Judge、TPR/TNR 校准与回归门禁 |

### 3.2 机器可读资产（`assets/`，共 8 份）

> **唯一真相来源**：所有落盘/传输 JSON 一律严格对齐对应 Schema 的 `snake_case` 字段、枚举与必填项。

| 资产 | 对齐模块 | 核心用途 |
| --- | --- | --- |
| [session-message-part.schema.json](./assets/session-message-part.schema.json) | 01、10、13 | 会话、消息、`Part` 与 6 态 `ToolPart` |
| [event-log.schema.json](./assets/event-log.schema.json) | 01、02、04、06、07、09a/09b、10、12–14 | 只追加事件信封、`seq` 续传、租约令牌与审计事件 |
| [run-config.schema.json](./assets/run-config.schema.json) | 02、03、05、07、08、11、12、14 | 预算、压缩阈值、熔断、前缀冻结与静默时段 |
| [tool-def.schema.json](./assets/tool-def.schema.json) | 04、05、09a/09b、11 | 风险等级、幂等性、超时、并发策略与懒加载元数据 |
| [permission-rule.schema.json](./assets/permission-rule.schema.json) | 04、07–08、09a/09b、11–13 | 分层权限规则、参数约束与审批哈希绑定 |
| [compaction-prompt.md](./assets/compaction-prompt.md) | 03 | 末尾追加压缩调用提示词（校验 `stop`） |
| [memory-consolidation-prompt.md](./assets/memory-consolidation-prompt.md) | 06 | 隔离子会话记忆归并提示词（先落草案区） |
| [reviewer-prompt.md](./assets/reviewer-prompt.md) | 08、14 | 独立代码审查与二元校准 Judge 提示词 |

---

## 4. 全局 12 条架构不变量

所有模式与上层扩展均不得突破以下硬性红线：

1. **KV-Cache 前缀冻结**：`system_prompt`、`frozen_tools` 与历史前段单会话内字节级稳定；动态信息只能放末尾新消息。
2. **先记意图再动手**：执行有副作用的工具前必须先写入意图、参数与租约令牌（Fencing Token），崩溃后可区分未执行与结果未知。
3. **禁止执行截断批次**：`finish_reason == "length"` 或参数 JSON 不完整时，严禁执行该批任何工具调用，拦截反馈重试或压缩。
4. **工具调用配对完整**：`tool_call` 与 `tool_result` 须按唯一 ID 严格成对闭合；严禁悬空或伪造假成功结果。
5. **允许永不覆盖拒绝**：权限裁决固定 `deny > ask > allow`；会话/持久 `allow`、自动批准与子代理均不得绕过策略级显式 `deny`。
6. **审批与参数哈希绑定**：HITL 审批须用加密哈希绑定规范化参数、主体、目标、作用域与策略版本（防 TOCTOU）；任一变化即作废重审。
7. **致命三要素隔离**：同一上下文同时具备「私有敏感数据 + 不可信外部内容 + 对外发送能力」时必须隔离、阻断或强制审批。
8. **凭据不进上下文**：Key、Token、密码严禁写入提示词、工具输出、事件日志明文或记忆；由宿主安全层代为注入。
9. **错误转结构化反馈**：工具异常、权限拒绝与校验失败须转为可操作的脱敏反馈返回模型，严禁静默吞错或崩溃退出。
10. **默认单 Agent 串行写入**：确需多 Agent 并行改文件时必须使用独立 Worktree 与串行合入，严禁同目录并发覆写。
11. **为轻量小模型兜底**：适配层必须预留文本解析兜底、严格 Schema 校验、确定性 `basic` 压缩与死循环熔断。
12. **先验证再宣称完成**：宣称修好或完工必须附本轮新执行命令的真实输出、退出码与通过摘要，严禁凭旧结果或目测作结。

---

## 5. 顺序施工协议与硬性门禁

```text
Lite:                  02 核心 → 04 核心 → 07 核心（其余标 skipped，安全底线不裁剪）
Standard / Production: 01 → 02 → 03 → 04 → 05 → 06 → 07（过反向验证后冻结基线）→ 逐个叠加选中扩展 → 每次重跑 07 回归
```

- **进度账本**：所有 `New Build` / `Extend Existing` 须在**用户项目根目录**维护 `.agent-kernel-progress.md`（严禁写入本规范目录）；恢复会话第一步先读它并用 `python3 scripts/check_progress.py` 核验。完整模板与通用反借口表见 [00 手册](./references/00-matrix-glossary-and-debug.md)。
- **Hard Gate**：没有本轮新跑通的 Mock-Model 测试证据（真实命令、退出码 `0`、通过/失败计数，且安全与熔断断言完成反向违规验证）前，**严禁标记 `done` 或跳入下一模块**；连续失败 3 次即输出最小故障报告并标 `blocked`。

---

## 6. 确定性校验命令

交付规范修改或验收施工进度时，直接运行仓库内置校验脚本：

```bash
python3 scripts/validate_schemas.py   # 校验 assets/*.schema.json 语法与引用完整性
python3 scripts/check_links.py        # 校验 SKILL.md 与 references/ 单层链接及锚点有效
python3 scripts/check_progress.py     # 校验 .agent-kernel-progress.md 状态流转与门禁证据
python3 scripts/lint_skill.py         # 校验 SKILL.md 行数、token 预算、frontmatter 与命名规范
```

**收尾自检**：模式已判定且 `Audit` 未改代码？仅加载必需单模块？改动已更新项目进度账本并附本轮真实退出码？降级/未验证项已如实标注？
