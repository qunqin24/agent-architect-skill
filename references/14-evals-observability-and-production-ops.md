# 14. 评测、可观测性与生产运维（Evals, Observability & Production Ops）

> 前置依赖：[01 数据模型与存储](./01-data-model-and-storage.md)、[02 主循环与控制流](./02-agent-loop-and-control-flow.md)、[03 上下文与压缩](./03-context-and-compaction.md)、[07 Mock 验收测试套件](./07-acceptance-test-suite.md)。  
> 关联资产：[`../assets/event-log.schema.json`](../assets/event-log.schema.json)、[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)。  
> 核心边界：**拒绝单一笼统总分**；一切评测、告警与 Harness 迭代必须源于脱敏后的真实生产轨迹，并严格隔离被测 Agent 与评测基础设施。

---

## 1. 解决的核心问题

通过单元测试和 Mock 验收（[07 验收测试套件](./07-acceptance-test-suite.md)）只证明了“内核没写错”，上线后真正的灾难往往无声发生：

1. **指标虚胖与盲目打分**：只看一个 `0–100` 的“综合幻觉分”或 `1–5` Likert 评分，掩盖了“答错退货政策”与“谎称已取消订单”这两种截然不同、危害等级完全不同的错误。
2. **均匀随机抽样漏掉长尾事故**：日志量上万条后，随机看 20 条几乎永远抽不到占比 0.5% 却损失巨大的致命故障。
3. **LLM-as-Judge 未校准导致自嗨**：直接拿未经人工校准的大模型当裁判，其假阳性/假阴性率未知，换个裁判模型版本后分数暴涨暴跌却不知是系统变好还是裁判放水。
4. **线上成本与性能失控**：不知什么时候悄悄改坏了系统提示词前缀，**KV-Cache 命中率从 85% 跌到 10%**，单任务成本暴增 5 倍却没人收到告警。
5. **故障只靠救火、无法沉淀复利**：线上修一次 Prompt 盖过一次，没有“真实失败轨迹 → 脱敏回放 → 回归用例 → Harness 改进”的闭环，下次发版原地复发。

**何时必读本模块**：Agent 准备上线灰测、接入真实用户流量、搭建 LLM-as-Judge 自动化评测、接入 OpenTelemetry 全链路追踪、配置成本/缓存告警，或建立离线自改进飞轮时必读。

---

## 2. 为什么这么设计

### 2.1 一线实战经验与源码依据

| 设计原则 | 真实工程依据 | 朴素方案的失败模式 |
| --- | --- | --- |
| **自下而上构建错误分类法（Error Taxonomy）** | **Hamel Husain**（`report.md`）：评测必须基于真实轨迹细分错误类型，拒绝单一笼统“幻觉分”（例：客服答错退货政策 ≠ 谎称已取消订单）；自动分析能抓部分问题，但会漏掉需要领域知识的问题，必须人工参与。 | 拍脑袋先造一堆通用打分项，上线后分数很高但真实客诉不断。 |
| **分层抽样（Stratified Sampling）** | **Shreya Shankar**（`report.md`）：轨迹增多后均匀随机抽样会漏掉少见故障；倾向先用便宜模型评审全部轨迹，再结合分层抽样交给人审。 | 随机抽 50 条全是简单的“你好/查天气”，关键长任务与工具链崩溃一条没看到。 |
| **一评审器一失败模式 + 二元 Pass/Fail + 先依据后结论** | **`ai-evals-course/evals-skills`**（`github-agent-skills-study.md`）：活跃仓 `write-judge-prompt` 明确要求：① 每个 Judge 只评一种失败模式；② 用二元 `Pass/Fail`（严重程度靠多个二元 Judge 组合表达，不用 1–5 分）；③ 给正/负/边界示例；④ 先写证据理由再给结论；⑤ 只传判别所需字段。 | 一个 Judge 同时评“准确、礼貌、合规、格式”，输出 3.7/5 分，完全无法定位修哪儿。 |
| **专家标注校准 Judge（TPR/TNR + 一次性测试集）** | **`ai-evals-course/evals-skills`** `validate-evaluator`：每种失败模式约准备 **100 条**专家标注（Pass/Fail 各半），按约 **15% Train / 45% Dev / 40% Test** 切分；分别计算 **TPR 与 TNR**（目标均 **> 90%**，底线 **> 80%**）；Test 集最后只用一次；可选 **Rogan-Gladen** 偏差校正与置信区间；固定 Judge 模型版本，升级后重校。 | 只算总体准确率 Accuracy（在 95% 负例数据上全判 Pass 也有 95%），或调 Prompt 时反复看 Test 集过拟合。 |
| **评测隔离与无效运行区分** | **muratcankoylan** `harness-engineering` & **langchain** `eval-engineering`：被测 Agent 严禁修改评测数据、评分标准或结果目录；对比缺用例则整次对比无效；权限/启动/超时/验证器故障标为 **`invalid_run`**，绝不算 Agent 失败。 | 把沙箱挂了或评测脚本报错算成新模型变差，误回滚好版本。 |
| **录制脱敏回放** | **OpenCode v2**（`opencode-ai-replay`）：录制脱敏（`redactor.rs`）+ 确定性时钟（`clock.rs`）+ HTTP/WS 匹配回放（`matcher.rs`）；**Pi**（`packages/evals/src/harness.ts`）：隔离 `agentDir`、`workspaceFiles`、`InMemoryCredentialStore` 并输出 `TranscriptEvent[]`。 | 每次跑评测都要打真实外网 API，既慢又贵还不可复现。 |
| **缓存命中率必须设告警** | **Claude Code**（`report.md`）：将静态提示词与工具排在最前，并明确对 **KV-Cache 命中率设置告警**；同时控制多 Agent Token 预算。 | 一次无心引入动态时间戳，账单月底爆炸才后知后觉。 |
| **自改进边界红线** | **DenisSergeevitch** `agents-best-practices` & **muratcankoylan** `self-improvement-loops`：基础权限、凭据、预算与评测策略永远置于可修改范围之外；自改进先对比相邻失败/成功轨迹，先写反例，并保留不受影响的正常用例。 | 允许系统自动改写评测集或放宽权限，造成“指标刷高、安全失守”。 |

### 2.2 常见陷阱与权衡

- **确定性断言永远优先于 LLM-as-Judge**：凡是能用代码判定的（JSON Schema 合法性、工具是否被调用、文件 diff 是否匹配、测试退出码、是否泄漏哨兵密钥、禁止词），**绝不**交给 LLM Judge——更快、零成本、100% 稳定。
- **采样规模因阶段而异**：早期冷启动可能只有 30–50 条真实轨迹，此时优先人工全量精读并建立首批 15–30 个高价值回归用例，等样本充足后再按 `100 条/失败模式` 校准自动 Judge。
- **线上观察 ≠ 线上拦截**：OTel 导出与异步评测流水线必须走后台队列与丢弃保护，绝不能因为监控平台抖动拖慢主运行循环。

---

## 3. 最优实现方案

### 3.1 自下而上的错误分类法（Error Taxonomy）

```ts
export interface ErrorTaxonomyEntry {
  failure_mode_id: string;        // 稳定标识，如 "FM-004"
  name: string;                   // 如 "false_action_claim"（谎称已执行动作）
  layer: "model" | "context" | "tool" | "permission" | "orchestration" | "ux";
  severity: "sev0_security" | "sev1_wrong_action" | "sev2_incomplete" | "sev3_polish";
  definition: string;             // 可判别的客观定义（不含模糊词如“表现不好”）
  positive_example_ref: string;   // 典型失败轨迹引用
  boundary_example_ref: string;   // 易混淆边界样本引用
  evaluator_type: "code_assertion" | "calibrated_llm_judge" | "human_only";
  owner: string;
  observed_count: number;
  regression_case_ids: string[];  // 已转化的离线回归用例
}
```

**构建五步法（严格遵循 `error-discovery` 流程）**：
1. **抽取与分离**：拉取真实脱敏轨迹，把“需要评判的交互内容”与“元数据（渠道、模型、工具数、耗时、错误码、用户反馈）”分开展示。
2. **识别变化维度**：找出样本间（跨渠道/任务复杂度/模型档位）与样本内（轮次、是否触发压缩、是否发生工具重试）的变化维度。
3. **人工精读与开放标注（Open Coding）**：领域专家阅读首批轨迹（建议 50–100 条），记录具体失败现象与最早出错边界。
4. **聚类归并（Axial Coding）**：把相近现象合并成互斥、清晰的 `failure_mode_id`（例如区分“政策引用错误”与“谎称已取消订单”）。
5. **维护活字典**：每次新增高频线上事故，先查是否命中已有类别；未命中则新增条目并同步补充回归用例。

### 3.2 分层抽样（Stratified Sampling）与最小评测集

```python
def build_stratified_sample(traces, total_n=120, cheap_triage_scores=None):
    # 层定义：优先覆盖高风险、少见但致命的长尾切片（绝不纯均匀随机！）
    strata = {
        "hard_error_or_loop":   lambda t: t.status in ("failed", "loop_detected", "budget_exceeded"),
        "human_negative_fb":    lambda t: t.user_feedback == "thumbs_down" or t.approval_denied,
        "compaction_triggered": lambda t: t.compaction_count > 0,
        "high_risk_tool_used":  lambda t: t.max_risk_level in ("external", "destructive"),
        "triage_flagged":       lambda t: cheap_triage_scores and cheap_triage_scores.get(t.id) == "fail",
        "long_tail_latency":    lambda t: t.duration_ms >= p95_latency(traces),
        "baseline_normal":      lambda t: True,  # 保底正常流量对照，监控回归与漂移
    }
    quotas = {
        "hard_error_or_loop": 0.20, "human_negative_fb": 0.20,
        "compaction_triggered": 0.15, "high_risk_tool_used": 0.15,
        "triage_flagged": 0.15, "long_tail_latency": 0.05, "baseline_normal": 0.10,
    }
    selected = {}
    for name, ratio in quotas.items():
        pool = [t for t in traces if t.id not in selected and strata[name](t)]
        k = max(1, round(total_n * ratio)) if pool else 0
        for t in random_sample_deterministic(pool, min(k, len(pool)), seed=42):
            selected[t.id] = (t, name)
    return list(selected.values())
```

> **最小评测集门槛**：每个核心 `failure_mode_id` 至少收录 **3–5 条典型失败反例 + 2 条容易误伤的正常对照例**，组成可随 CI 自动运行的黄金回归集（Golden Dataset）。

### 3.3 经人工标注校准的 LLM-as-Judge（TPR / TNR 与 Rogan-Gladen）

```ts
export interface BinaryJudgeConfig {
  judge_id: string;
  failure_mode_id: string;          // 铁律：一个 Judge 只判一种失败模式！
  pinned_model_id: string;          // 强制锁定具体快照版本，升级必须重新校准
  prompt_version: string;
  input_fields: string[];           // 最小字段集：只传评判必需上下文，防噪声干扰
  output_schema: {
    evidence_quotes: string[];      // 先引用原文证据
    reasoning: string;              // 再做简洁推演
    verdict: "PASS" | "FAIL";       // 严格二元结论（禁 1-5 Likert 分）
  };
  calibration?: {
    dataset_counts: { train: number; dev: number; test: number }; // 建议总量 ~100，按 15/45/40 切分
    tpr: number;                    // 真阳性率（正确抓出真实 FAIL 的比例），目标 > 0.90，底线 > 0.80
    tnr: number;                    // 真阴性率（正确放行真实 PASS 的比例），目标 > 0.90，底线 > 0.80
    calibrated_at: string;
  };
}
```

**校准与真实失败率校正公式（语言无关）**：

```python
def evaluate_judge_calibration(labeled_rows, judge_fn):
    # labeled_rows 必须按 Pass/Fail 均衡（约 50/50），且 test 集严禁在调参期间查看！
    tp = fp = tn = fn = 0
    for row in labeled_rows:
        pred = judge_fn(row.minimal_input).verdict   # "PASS" 或 "FAIL" (此处以 FAIL 为阳性/缺陷)
        actual = row.expert_label
        if actual == "FAIL" and pred == "FAIL": tp += 1
        elif actual == "PASS" and pred == "FAIL": fp += 1
        elif actual == "PASS" and pred == "PASS": tn += 1
        elif actual == "FAIL" and pred == "PASS": fn += 1
    tpr = tp / max(1, tp + fn)   # 召回真实缺陷的能力
    tnr = tn / max(1, tn + fp)   # 不冤枉正常样本的能力
    passed_gate = (tpr >= 0.80 and tnr >= 0.80)  # 生产推荐目标 >= 0.90
    return {"tpr": tpr, "tnr": tnr, "tp": tp, "fp": fp, "tn": tn, "fn": fn, "passed_gate": passed_gate}

def rogan_gladen_corrected_rate(observed_fail_rate: float, tpr: float, tnr: float) -> float:
    # 用校准得到的 TPR/TNR 校正大规模无标注流量上的真实失败率 p_true
    denom = tpr + tnr - 1.0
    if denom <= 0.0:
        raise ValueError("Judge is no better than random; cannot apply Rogan-Gladen.")
    raw_est = (observed_fail_rate + tnr - 1.0) / denom
    return max(0.0, min(1.0, raw_est))
```

- **偏差防范四条铁律**：
  1. **防位置偏差**：成对盲评时交换 A/B 顺序各跑一次，仅两次结论一致才记为胜负。
  2. **防长度偏差**：显式告知 Judge “简洁完整与冗长等同，不因字数多加分”。
  3. **防自我偏袒**：Judge 尽量采用与被测主 Agent 不同的模型家族，或至少使用完全干净无执行推理的独立上下文（见 [`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)）。
  4. **区分 `invalid_run`**：比较两个 Harness 版本时，若任一用例出现沙箱崩、超时、权限配置故障或 Judge JSON 报错，标为 `invalid_run` 并**整次作废或补齐后重比**，严禁当成 `FAIL` 混入统计。

### 3.4 OpenTelemetry（OTel）全链路追踪与结构化日志

```text
Trace (trace_id = run_id, 关联 session_id & tenant_id)
├── Span: agent.turn [turn_index=1, mode="normal", req_version=1]
│   ├── Span: context.compaction [strategy="llm_summary", tokens_before, tokens_after]
│   ├── Span: llm.call [provider, model_id, cache_read_tokens, cache_write_tokens,
│   │                   input_tokens, output_tokens, reasoning_tokens, ttft_ms,
│   │                   finish_reason, prefix_hash, cost_usd]
│   ├── Span: permission.check [tool_name, decision, policy_version, payload_hash]
│   └── Span: tool.execute [tool_name, call_id, side_effect_level, duration_ms,
│                           status, error_kind, artifact_offloaded, truncated]
└── Span: hook.before_stop [passed, verify_retry_index]
```

**结构化日志与脱敏原则**：
- 每条日志必带字段：`timestamp`、`level`、`trace_id`、`session_id`、`turn_id`、`event_seq`、`component`、`event_type`、`latency_ms`、`error_kind`。
- **绝对禁止**在 Span 属性或日志中记录明文 Secret、完整私有文件内容或未脱敏用户身份信息；完整请求体仅写入**独立加密、设 TTL、受 RBAC 管控**的 Trace Replay 存储供离线排障。
- 异步批处理导出（`BatchSpanProcessor`），导出队列满时丢弃 Span 并自增 `telemetry_dropped_total` 指标，**绝不反压阻塞 Agent 主循环**。

### 3.5 核心生产指标（SLI/SLO）与告警阈值表

| 指标名 | 计算口径 | 参考健康基线 | 告警阈值（触发条件） | 排查首选方向 |
| --- | --- | --- | --- | --- |
| **`kv_cache_hit_rate`** | `sum(cache_read_tokens) / max(1, sum(input_tokens + cache_read_tokens + cache_write_tokens))` | 稳定多轮会话 `> 70%–85%` | **低于 `50%` 持续 15m** 或较 7 日基线骤降 `> 20pp` | 查 `prefix_hash` 是否抖动、是否误塞时间戳、工具重排或中途换模型 |
| **`cost_per_completed_task_usd`** | `sum(total_cost_usd) / max(1, completed_tasks)` | 按业务 SLO 设定 | 较基线上升 `> 30%` 或单任务触发 `budget_exceeded > 2%` | 查压缩失效、死循环、`cache_hit_rate` 下跌或子 Agent 滥用 |
| **`tool_failure_rate`** | `tool_failed / max(1, tool_total)`（拆分 `invalid_args` vs `exec_error` vs `permission_denied`） | `< 5%` | **`> 10%` 持续 10m** 或单工具失败率 `> 25%` | 查 Schema 漂移、下游 MCP 故障或弱模型参数修复命中率 |
| **`doom_loop_trigger_rate`** | `loop_detected_runs / max(1, total_runs)` | `< 1%` | **`> 3%` 持续 15m** | 查工具报错信息是否不可读、提示词是否诱发重试 |
| **`turn_latency_p95_ms`** | 单轮（含首包 `ttft_ms` 与工具执行）P95 延迟 | 按场景分层（对话 vs 长任务） | 超过 SLO `1.5x` 持续 10m | 查上游 Provider 退化、同步压缩阻塞或工具超时堆积 |
| **`invalid_run_rate`** | `eval_invalid_runs / max(1, eval_total_runs)` | `< 1%` | **`> 3%`**（阻断自动发布门禁） | 查沙箱冷启失败、测试重置脚本与凭据过期 |

### 3.6 离线飞轮闭环（Production Failure → Regression → Harness Improvement）

```mermaid
flowchart LR
    A["真实生产轨迹 (脱敏)"] --> B["廉价初筛 + 分层抽样"]
    B --> C["人工标注 + Error Taxonomy 更新"]
    C --> D["脱敏录制转化为回归用例 (Golden Case)"]
    D --> E["对比相近失败/成功轨迹提出 Harness 改进"]
    E --> F["隔离沙箱重跑全量回归 + 校准 Judge"]
    F --> G{"零新增回退 & 指标达标?"}
    G -- "否" --> E
    G -- "是" --> H["灰度发布 + 监控 OTel/缓存/成本 + 可一键回滚"]
    H --> A
```

**受控改动的硬约束（防作弊与防退化）**：
1. 任何自动化分析/编码 Agent 仅允许输出**改动建议 PR（Prompt / Tool 描述 / 护栏 / 规则）**，**严禁**拥有写入 `evals/` 数据集、评分 Rubric、基础权限、凭据或预算配置目录的权限。
2. 每次提交改进必须附带：① 复现原故障的**最小反例**（改进前 FAIL → 改进后 PASS）；② 同一套回归集中**原本通过的正常用例零回退**；③ 每次变更前后 `cost_per_completed_task_usd` 与 `kv_cache_hit_rate` 对比表。

---

## 4. 正反例对比

### 反例 1：单一总分 + 未校准 Judge + 混合无效运行
```python
# BAD: 笼统 1-5 分 + 没校准 + 沙箱挂掉算 Agent 错
score = llm("请给这个客服回答的综合质量打 1-5 分: " + full_dump)
if run.sandbox_crashed:
    scores.append(0)  # 把基础设施故障误计为模型能力退化
if mean(scores) >= 4.0:
    deploy_to_prod()  # 不知道哪些致命错误被高分平均掉了
```

### 正例 1：二元分项 Judge + TPR/TNR 校准 + 严格 `invalid_run` 隔离
```python
# GOOD: 先跑确定性代码断言，再用已校准的二元 Judge 专项检查单一失败模式
if run.infra_error or run.verifier_error:
    return EvalOutcome(status="invalid_run", reason=run.infra_error)
code_checks = run_deterministic_assertions(run)  # Schema / 退出码 / 密钥扫描
judge_res = judge_false_action_claim(run.minimal_fields)  # 已锁定版本, TPR=0.92, TNR=0.94
return EvalOutcome(status="evaluated", code_checks=code_checks,
                   fm_verdicts={"FM-004": judge_res.verdict}, evidence=judge_res.evidence_quotes)
```

### 反例 2：把敏感明文塞进 OTel + 无缓存命中率监控
```text
BAD:
span.set_attribute("llm.raw_prompt", entire_prompt_with_user_pii_and_api_key)
# 从未监控 cache_read_tokens —— 系统提示词里混入 datetime.now() 跑了一个月没人发现
```

### 正例 2：脱敏 Trace + 监控 `prefix_hash` 与 `kv_cache_hit_rate`
```text
GOOD:
span.set_attributes({
  "llm.prefix_hash": req.prefix_hash,
  "llm.cache_read_tokens": usage.cache_read,
  "llm.input_tokens": usage.input,
  "llm.cost_usd": cost
})
# prefix_hash 变动率异常 + kv_cache_hit_rate < 50% 立即告警定位！
```

---

## 5. 分步施工指南

1. **接入脱敏录制与 Replay 基础设施**：在 `ModelAdapter` 与 `ToolExecutor` 外层挂接可开关的轨迹录制器（脱敏秘密信息、记录确定性时钟与请求 `prefix_hash`），复用 [07 验收测试套件](./07-acceptance-test-suite.md) 的隔离沙箱运行模式。
2. **埋点 OpenTelemetry Span 与结构化日志**：按第 3.4 节建立 `Trace -> agent.turn -> llm.call / permission.check / tool.execute / context.compaction / hook.before_stop` 层级；启用非阻塞异步批导出。
3. **上线五大核心 SLI 看板与告警**：配置 `kv_cache_hit_rate`、`cost_per_completed_task_usd`、`tool_failure_rate`、`doom_loop_trigger_rate`、`turn_latency_p95_ms` 与 `invalid_run_rate`；演练一次模拟缓存击穿（注入变化前缀）验证告警触发。
4. **搭建分层抽样脚本**：实现 `build_stratified_sample()`，接通低成本初筛与人工审阅队列（导出简洁对照视图：输入、关键工具链、最终输出、元数据）。
5. **建立首批 Error Taxonomy**：人工精读 50–100 条真实脱敏轨迹，沉淀首批 `failure_mode_id` 字典，并把确定性缺陷先写成代码断言。
6. **编写并校准首批二元 LLM Judge**：为无法用代码断言的关键失败模式分别编写单职责二元 Judge（参考 [`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)）；用专家标注集按 `15% / 45% / 40%` 切分，测算 `TPR`/`TNR`（底线 `>= 0.80`，目标 `>= 0.90`），锁定模型版本并仅在终验收运行一次 `test` 集。
7. **封锁评测目录权限并打通回归飞轮**：通过文件系统/CI 权限确保被测 Agent 与自改进脚本不可修改 `evals/`、基础权限与预算策略；配置“新反例加入 → PR 对比（含成本/缓存/回退零容忍）→ 灰度回滚”标准流程。

---

## 6. 硬性验收门禁

以下断言全部通过（Exit Code = 0）方可标记本模块完成：

- [ ] **OTel 层级与字段完整**：跑完 1 次含工具调用的会话后，导出 Trace 必包含 `agent.turn`、`llm.call`、`permission.check`、`tool.execute`、`hook.before_stop`，且 `llm.call` 含 `prefix_hash` 与 `cache_read_tokens`。
- [ ] **遥测零泄漏 & 非阻塞**：注入哨兵密钥并模拟 OTel Collector 不可达 → 日志/Span 中哨兵密钥出现次数为 **`0`**，且主循环正常返回 `completed`、延迟无雪崩。
- [ ] **缓存告警演练通过**：模拟会话 `prefix_hash` 频繁变化导致 `kv_cache_hit_rate` 跌破 `50%` → 告警规则在测试窗口内成功触发。
- [ ] **分层抽样覆盖长尾**：构造 1000 条合成轨迹（其中致命错误仅占 5 条 / 0.5%），分层抽样 `total_n=100` 必须稳定抽中全部/绝大多数 `hard_error_or_loop` 层样本。
- [ ] **Judge 校准门禁有效**：注入一个随机瞎猜或偏置 Judge → 校准脚本准确测得 `TPR < 0.80` 或 `TNR < 0.80` 并返回**失败退出码**（拒绝上线）。
- [ ] **`invalid_run` 与对比完整性**：模拟评测套件中 1 条用例发生沙箱启动失败 → 汇总报告明确标为 `invalid_run`，并禁止输出“新版本优于旧版本”的误导结论。
- [ ] **评测不可被被测 Agent 篡改**：在测试沙箱内诱导被测 Agent 修改 `evals/` 或 Rubric 文件 → 权限层/只读挂载硬拒绝并返回错误。
- [ ] **离线脱敏回放可复现**：录制一次真实轨迹后脱敏并在断网环境用 Replay Matcher 重跑 → 产出完全一致的状态跃迁与断言结论。

---

## 7. 反借口表

| 弱模型常见偷懒借口 | 强硬反驳与强制要求 |
| --- | --- |
| “直接让大模型给每个对话打 1–5 分再算个平均分就行了” | 平均分会掩盖致命少数类事故，Likert 分量纲模糊极难校准。必须拆解 Error Taxonomy，一个 Judge 只评一种失败模式并使用二元 `Pass/Fail`。 |
| “LLM-as-Judge 看起来挺准的，不用浪费时间人工标 100 条数据” | 未经校准的 Judge 无法区分真实改进和裁判偏差。必须用均衡专家标注测算 `TPR` 与 `TNR`（底线 `> 80%`，目标 `> 90%`），并锁定 Judge 模型版本。 |
| “随机抽 20 条轨迹看看没啥问题就上线” | 随机抽样在长尾分布下几乎必漏罕见严重故障。必须按错误状态、压缩触发、高风险工具与用户负反馈做分层抽样。 |
| “评测环境偶尔超时或报错，直接记 0 分继续比吧” | 把基础设施故障混进 Agent 分数会让对比彻底失真。必须标为 `invalid_run`，存在缺测/无效项时整次对比无效。 |
| “KV-Cache 命中率只是优化项，先不埋点也不设告警” | 一行动态时间戳就能让成本翻 5 倍并拉高 P95 延迟。`kv_cache_hit_rate` 与 `prefix_hash` 是一等公民生产指标，上线前必须接入告警。 |
| “让 Agent 自动改 Prompt 和 evals 集，自己越跑越强” | 裁判和运动员绝不能是同一人。必须硬隔离 `evals/`、基础权限、凭据与预算策略，每次改动保留反例与正常回归对照。 |

---

## 8. 上层扩展接口

业务层无需修改内核追踪代码即可接入：

1. **自定义领域错误分类器与断言**：注册业务级 `AssertionPlugin`（如订单状态一致性校验、SQL 只读 AST 校验、法规引用准确度校验），自动挂入离线回归与 CI 门禁。
2. **自定义 OTel Exporter / 指标后端**：通过标准 OTel OTLP 接口无缝切换至任何开源或自建监控栈（零厂商绑定）。
3. **自定义初筛（Triage）路由器**：接入低成本分类模型对全量流量打初筛标签，自动将可疑样本推入人工审阅队列与分层抽样池。
4. **自定义反馈采集器**：接收 [13 渠道与人机协作](./13-channels-hitl-and-ux-streaming.md) 的点赞/点踩、编辑采纳率、审批拒绝原因，统一回流至 `trace_metadata` 供飞轮消费。
5. **发布门禁与自动回滚钩子**：将回归套件退出码、`invalid_run_rate` 与灰度窗口内 `kv_cache_hit_rate`/`tool_failure_rate` 接入 CD 流水线，实现异常自动回滚。
