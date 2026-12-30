# 智能体架构师（Agent Architect）

一套**语言无关、模型无关（兼容强模型与弱模型）、覆盖全形态 AI Agent 产品**的生产级底座构建 Skill 蓝图。

无论你使用 TypeScript、Python、Go、Rust 还是 Java，无论驱动开发的模型是顶级旗舰还是轻量弱模型，只要让它按本 Skill 逐模块施工，就能稳稳搭出一套零业务耦合的 Agent 内核，并在其上按需叠加任意业务与高阶扩展能力。

## 快速安装

推荐使用 `npx skills` 一键安装（自动识别本仓库中的 `智能体架构师` Skill）：

```bash
# 安装到当前项目
npx skills add qunqin24/agent-architect-skill

# 全局安装（所有项目通用）
npx skills add qunqin24/agent-architect-skill -g
```

其他使用方式：
- **手动安装**：将本仓库克隆或复制到对应工具的 `skills/agent-architect/` 目录，在对话中要求按 `SKILL.md` 从零构建、扩展、审计或排查你的 Agent 项目。
- **仅支持单提示词的环境**：直接读取或粘贴 `SKILL-SINGLE-FILE.md`。

## 为什么做这套 Skill？

- **渐进披露，不撑爆上下文**：主入口 `SKILL.md` 仅 234 行，负责模式路由（新建 / 扩展 / 审计 / 排错）与能力矩阵导航；施工时每次只读取当前 1 个模块。
- **每个模块统一 8 段式工程规格**：核心问题 → 为什么这么设计（第一性原理与踩坑权衡）→ 最优实现方案（数据结构/状态机/伪代码）→ 正反例对比 → 分步施工 → 硬性验收门禁 → 反借口表 → 上层扩展接口。
- **专为弱模型防跑偏设计**：内置 `.agent-kernel-progress.md` 施工账本、零 API 依赖的 Mock-Model 自动验收门禁，以及提前堵死常见偷懒路径的反借口表（Anti-Rationalization Table）。
- **覆盖市面上所有主流 Agent 产品形态**：Coding Agent、通用个人助手、浏览器/桌面 Computer-Use Agent、Deep Research Agent、多渠道机器人、企业工作流/客服 Agent、7×24 自治后台 Agent。

## 目录结构

```text
.
├── SKILL.md                                           # 总控入口与渐进披露路由（234 行）
├── SKILL-SINGLE-FILE.md                               # 单文件合并兜底版（用于不支持多文件读取的环境）
├── references/                                        # 14 份深度工程模块（共 6,864 行）
│   ├── 01-data-model-and-storage.md                   # 内核：Session→Message→Part、6 态 ToolPart、Append-Only 日志
│   ├── 02-agent-loop-and-control-flow.md              # 内核：主循环、流式打断、死循环熔断、带版本 Steering
│   ├── 03-context-and-compaction.md                   # 内核：KV-Cache 前缀冻结、大结果落盘、结构化压缩与确定性兜底
│   ├── 04-tools-permissions-and-security.md           # 内核：原子工具、deny>ask>allow 权限格、载荷哈希审批、沙箱安全
│   ├── 05-model-adapter-and-weak-models.md            # 内核：多模型协议适配、Reasoning 续接、弱模型兼容脚手架
│   ├── 06-memory-skills-and-knowledge.md              # 内核：双时间轴记忆、Skills 1% 预算渐进加载、混合检索
│   ├── 07-acceptance-test-suite.md                    # 内核：零 API 确定性 Mock-Model 验收与反向失效测试
│   ├── 08-multi-agent-orchestration.md                # 扩展：Subagent 隔离、Worktree 并行写入、独立审查、Handoff
│   ├── 09-mcp-plugins-and-hooks.md                    # 扩展：MCP 懒加载、受限代码编排（Code Mode）、Schema 漂移检测、插件 SDK、Hooks/EventBus
│   ├── 10-checkpoints-undo-and-branching.md           # 扩展：对话+工作区双轨原子快照、Undo/Revert、会话分叉
│   ├── 11-browser-computer-use-and-multimodal.md      # 扩展：无障碍树 Refs/CDP、桌面 GUI、多模态预算与安全渲染
│   ├── 12-background-tasks-routines-and-triggers.md   # 扩展：后台异步任务、Cron 例程、Webhook 触发、静默时段
│   ├── 13-channels-hitl-and-ux-streaming.md           # 扩展：多渠道网关、seq 断线续传、审批草稿提交分离、语音打断
│   └── 14-evals-observability-and-production-ops.md   # 扩展：轨迹脱敏、二元 Judge 校准、回归门禁与受控自改进
└── assets/                                            # 8 份机器可读资产（共 1,309 行）
    ├── session-message-part.schema.json               # JSON Schema (Draft 2020-12)
    ├── event-log.schema.json
    ├── run-config.schema.json
    ├── tool-def.schema.json
    ├── permission-rule.schema.json
    ├── compaction-prompt.md                           # 生产级压缩提示词模板
    ├── memory-consolidation-prompt.md                 # 离线记忆归并提示词模板
    └── reviewer-prompt.md                             # 独立审查与校准 Judge 提示词模板
```

## License

MIT
