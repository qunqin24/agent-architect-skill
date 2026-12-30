# 智能体架构师（Agent Architect）

一套**语言无关、模型无关（兼容旗舰推理模型与轻量小模型）、覆盖全形态 AI Agent 产品**的生产级底座构建 Skill 蓝图。

无论你使用哪种编程语言，无论驱动开发的模型是顶级旗舰还是轻量小模型，只要让它按本 Skill 逐模块施工，就能稳稳搭出一套零业务耦合的 Agent 内核，并在其上按需叠加任意业务与高阶扩展能力。

## 快速安装

推荐使用 `npx skills` 一键安装（安装后得到的 Skill 标识名为 `agent-architect`，对应 `SKILL.md` frontmatter 中的 `name: agent-architect`）：

```bash
# 安装到当前项目
npx skills add qunqin24/agent-architect-skill

# 全局安装（所有项目通用）
npx skills add qunqin24/agent-architect-skill -g
```

其他使用方式：
- **手动安装**：将本仓库克隆或复制到对应工具的 `skills/agent-architect/` 目录，在对话中要求按 `SKILL.md` 从零构建、扩展、审计或排查你的 Agent 项目。
- **离线阅读 / 全文检索**：仓库提供单文件合并版 `bundle/agent-architect-single-file.md`。
  > **警告**：`bundle/agent-architect-single-file.md` 体积约 **196k tokens**，**严禁**整份加载进在线 Agent 的上下文窗口！它仅用于离线通读或本地全文检索；实际施工请始终从 `SKILL.md` 起步，每次只加载当前 1 个模块。

## 三档工程等级（按规模裁剪，安全底线不缩水）

- **`Lite`（原型 / 个人工具）**：最小主循环（`02` 核心）+ 原子工具与强制安全权限（`04` 核心）+ 基础 Mock 测试（`07` 核心），内存/单文件状态即可；**不强制**重型持久化、双时间轴记忆、多 Agent、MCP、快照或生产评测，但权限 `deny > ask > allow`、输出截断拒绝执行整批工具、凭据不进上下文依然 100% 保留。
- **`Standard`（正式产品）**：完整 `01–07` 内核 + 按需从 `08–14`（含 `09a`/`09b`）中挑选确实用到的 1–2 个扩展。
- **`Production`（长期运行 / 商业产品）**：完整 `01–07` 内核 + 按产品形态矩阵叠加全部对应的 `08–14` 生产级扩展。

> 新增进阶能力（如来源标注与摘要核验、可逆上下文折叠、世界状态分段注入、空闲缓存保活、安全守卫 Hook 默认拒绝、隔离审批审查器、任务意图授权、共享留言板、子代理形态细分、用量归集与持久化任务图等）按等级在 **`Standard` / `Production`** 按需启用，**不进入 `Lite`**，避免给原型与个人脚本增加负担。

## 为什么做这套 Skill？

- **渐进披露，不撑爆上下文**：主入口 `SKILL.md` 负责模式路由（新建 / 扩展 / 审计 / 排错）、三档工程等级（`Lite` / `Standard` / `Production`）与模块导航；查表型资料下沉至 `references/00-matrix-glossary-and-debug.md`，施工时每次只读取当前 1 个模块。
- **每个模块统一 8 段式工程规格**：核心问题 → 为什么这么设计（第一性原理与踩坑权衡）→ 最优实现方案（数据结构/状态机/伪代码）→ 正反例对比 → 分步施工 → 硬性验收门禁 → 反借口表 → 上层扩展接口。
- **专为弱模型防跑偏设计**：内置 `.agent-kernel-progress.md` 施工账本、零 API 依赖的 Mock-Model 自动验收门禁，以及提前堵死常见偷懒路径的反借口表（Anti-Rationalization Table）。
- **覆盖主流 Agent 产品形态**：编程智能体、通用个人助手、浏览器/桌面操作智能体、深度研究智能体、多渠道机器人、企业工作流/客服 Agent、7×24 自治后台 Agent。

## 确定性校验脚本

仓库在 `scripts/` 下提供 4 个确定性校验脚本，可在修改规范或验收进度账本时直接运行：

```bash
python3 scripts/validate_schemas.py   # 校验 assets/*.schema.json 语法与引用完整性
python3 scripts/check_links.py        # 校验 SKILL.md 与 references/ 单层链接及锚点有效
python3 scripts/check_progress.py     # 校验 .agent-kernel-progress.md 状态流转与门禁证据
python3 scripts/lint_skill.py         # 校验 SKILL.md 行数、token 预算、frontmatter 与命名规范
```

## 目录结构

```text
.
├── SKILL.md                                           # 总控入口与渐进披露路由（精简主入口）
├── bundle/
│   └── agent-architect-single-file.md                 # 单文件合并版（约 196k tokens，仅限离线阅读/全文检索）
├── references/                                        # 16 份深度参考模块
│   ├── 00-matrix-glossary-and-debug.md                # 查表：术语速记、Debug 症状表、默认假设卡、8×15 产品矩阵、账本模板与反借口表
│   ├── 01-data-model-and-storage.md                   # 内核：Session→Message→Part、6 态 ToolPart、Append-Only 日志、来源标注与扩展字段
│   ├── 02-agent-loop-and-control-flow.md              # 内核：主循环、流式打断、死循环熔断、带版本 Steering
│   ├── 03-context-and-compaction.md                   # 内核：KV-Cache 前缀冻结、大结果落盘、结构化压缩、来源核验、可逆折叠与世界状态分段
│   ├── 04-tools-permissions-and-security.md           # 内核：原子工具、deny>ask>allow、指纹审批、沙箱安全、隔离审批审查器与任务意图授权
│   ├── 05-model-adapter-and-weak-models.md            # 内核：多模型协议适配、Reasoning 续接、空闲缓存保活/增量续接、弱模型兼容
│   ├── 06-memory-skills-and-knowledge.md              # 内核：双时间轴记忆、子代理专属记忆作用域、Skills 1% 预算渐进加载、混合检索
│   ├── 07-acceptance-test-suite.md                    # 内核：零 API 确定性 Mock-Model 验收（T01–T27）与反向失效测试
│   ├── 08-multi-agent-orchestration.md                # 扩展：Subagent（fresh/fork/续接）、留言板、Worktree、独立审查、用量归集
│   ├── 09a-mcp-and-code-mode.md                       # 扩展：MCP 懒加载、Code Mode 受限隔离解释器、权限穿透、三重硬预算与不重放
│   ├── 09b-plugins-and-hooks.md                       # 扩展：插件 SDK、信任门禁、定义漂移检测、守卫 Hook 默认拒绝（fail-closed）
│   ├── 10-checkpoints-undo-and-branching.md           # 扩展：对话+工作区双轨原子快照、Undo/Revert、会话分叉
│   ├── 11-browser-computer-use-and-multimodal.md      # 扩展：无障碍树 Refs/CDP、桌面 GUI、多模态预算与安全渲染
│   ├── 12-background-tasks-routines-and-triggers.md   # 扩展：后台异步任务、持久化任务图、Cron 例程、Webhook 触发、静默时段
│   ├── 13-channels-hitl-and-ux-streaming.md           # 扩展：多渠道网关、seq 断线续传、审批草稿提交分离、语音打断
│   └── 14-evals-observability-and-production-ops.md   # 扩展：轨迹脱敏、子代理成本归因、二元 Judge 校准、回归门禁与受控自改进
├── assets/                                            # 8 份机器可读资产（共 1,405 行）
│   ├── session-message-part.schema.json               # JSON Schema (Draft 2020-12)
│   ├── event-log.schema.json
│   ├── run-config.schema.json
│   ├── tool-def.schema.json
│   ├── permission-rule.schema.json
│   ├── compaction-prompt.md                           # 生产级压缩提示词模板
│   ├── memory-consolidation-prompt.md                 # 离线记忆归并提示词模板
│   └── reviewer-prompt.md                             # 独立审查与校准 Judge 提示词模板
├── scripts/                                           # 4 个确定性校验脚本
│   ├── validate_schemas.py                            # 校验 JSON Schema 语法与引用
│   ├── check_links.py                                 # 校验 Markdown 单层链接与锚点
│   ├── check_progress.py                              # 校验施工进度账本与门禁证据
│   └── lint_skill.py                                  # 校验 SKILL.md 结构、体积与规范
└── evals/                                             # 2 份评测用例与触发基线文件
```

## License

MIT
