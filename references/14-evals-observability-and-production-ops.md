# 14. 评测、可观测性与生产运维（Evals, Observability & Production Ops）

> 前置依赖：01 数据模型与存储（按 SKILL.md §3 按需加载）、02 主循环与控制流（按 SKILL.md §3 按需加载）、03 上下文与压缩（按 SKILL.md §3 按需加载）、07 Mock 验收测试套件（按 SKILL.md §3 按需加载）。  
> 关联资产：[`../assets/event-log.schema.json`](../assets/event-log.schema.json)、[`../assets/run-config.schema.json`](../assets/run-config.schema.json)、[`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)。  
> 核心边界：**拒绝单一笼统总分**；一切评测、告警与脚手架（Harness，包在模型外面的提示词、工具、权限、循环与评测控制壳）迭代必须源于脱敏后的真实生产轨迹，并严格隔离被测智能体与评测基础设施。  
> **核心术语速查**：
> - **Mock（模拟测试替身）**：本地测试时用假接口模拟外部服务，避免打真实线上接口。
> - **LLM-as-Judge**：让另一个大模型充当裁判，按明确规则给结果打分。
> - **KV-Cache（键值前缀缓存）**与 **`prefix_hash`**：模型服务端会把请求开头固定不变的内容缓存在显存里，命中后既省钱又提速；`prefix_hash` 是这段固定前缀的指纹，一旦变动就说明缓存可能失效。
> - **分层抽样**：不再盲目随机抽日志，而是先把高风险、少见但后果严重的样本单独归类优先抽出来审查。
> - **OpenTelemetry（简称 OTel）**：通用的全链路追踪与监控标准。
> - **脱敏回放**：把真实对话里的密钥、隐私抹掉后，在离线环境里重新演练一遍。


## 目录

- [1. 解决的核心问题](#1-解决的核心问题)
- [2. 为什么这么设计](#2-为什么这么设计)
- [3. 最优实现方案](#3-最优实现方案)
- [4. 正反例对比](#4-正反例对比)
- [5. 分步施工指南](#5-分步施工指南)
- [6. 硬性验收门禁](#6-硬性验收门禁)
- [7. 反借口表](#7-反借口表)
- [8. 上层扩展接口](#8-上层扩展接口)

---

## 1. 解决的核心问题

> **举个例子**：小王上线了一个客服智能体，上线前单元测试全绿，线上让大模型裁判每天打 `1–5` 分，平均分高达 `4.2`，看着一片大好。但其实每天有 `0.5%` 的订单被它“谎称已经取消成功”，随机抽 20 条日志根本抽不到；另一边，有人不小心在系统提示词开头塞了个当前时间，导致前缀缓存命中率从 `85%` 暴跌到 `10%`，月底账单翻了 5 倍没人知道。甚至某天沙箱崩了几十次，脚本全算成“新模型能力退化”，害团队误回滚了一个好版本。

通过单元测试和 Mock 验收（07 验收测试套件（按 SKILL.md §3 按需加载））只证明了“内核没写错”。真正上线后，灾难往往藏在这五处：

1. **指标虚胖与盲目打分**：只看一个 `0–100` 的“综合幻觉分”或 `1–5` 分制主观打分（李克特量表 / Likert 评分），把“答错退货政策”和“谎称已取消订单”混成一个平均分，完全掩盖了严重等级截然不同的错误。
2. **均匀随机抽样漏掉长尾事故**：日志量上万条后，随机看 20 条几乎永远抽不到占比只有 `0.5%` 却损失巨大的致命故障。
3. **LLM-as-Judge 未校准导致自嗨**：直接拿未经人工校准的大模型当裁判，既不知道它漏报多少、误报多少，换个裁判模型版本后分数暴涨暴跌，也分不清是系统变好还是裁判放水。
4. **线上成本与性能失控**：不知什么时候悄悄改坏了系统提示词前缀，导致 **KV-Cache 命中率从 `85%` 跌到 `10%`**，单任务成本暴增 5 倍却没人收到告警。
5. **故障只靠救火、无法沉淀复利**：线上修一次提示词盖过一次，没有建立“真实失败轨迹 → 脱敏回放 → 回归用例 → 脚手架改进”的闭环，下次发版原地复发。

**何时必读本模块**：智能体准备上线灰度测试、接入真实用户流量、搭建 LLM-as-Judge 自动化评测、接入 OpenTelemetry 全链路追踪、配置成本/缓存告警，或建立离线自改进飞轮时必读。

---

## 2. 为什么这么设计

直接回到上面小王的三个事故现场，看这套设计怎么逐一堵漏：

- **`0.5%` 谎称取消订单被 `4.2` 平均分掩盖**：把错误拆成一个个明确的类别（错误分类法 `Error Taxonomy`），例如单独设立 `FM-004`（谎称已执行动作），用二元 `Pass/Fail` 替代 `1–5` 综合分；同时用分层抽样优先捞出报错、差评和高风险工具轨迹，不让罕见致命故障被正常流量淹没。
- **提示词塞了当前时间，缓存命中率跌到 `10%` 月底才发现**：在每次模型调用的追踪记录里上报 `prefix_hash` 和 `kv_cache_hit_rate`；一旦连续 15 分钟低于 `50%` 或骤降超过 `20` 个百分点立刻告警，不用等到月底看账单。
- **沙箱崩溃被误判成新模型退化**：把环境启动失败、超时、权限配置故障或校验器报错统一标为 `invalid_run`（无效运行），绝不算作智能体失败；同时让每个大模型裁判上线前先用约 100 条专家标注样本校准漏报率与误报率，达标后才准用于发版判断。

### 2.1 设计原理与工程依据

| 设计原则 | 工程依据与核心要求 | 朴素方案的失败模式 |
| --- | --- | --- |
| **自下而上构建错误分类法（Error Taxonomy）** | 评测必须基于真实轨迹细分错误类型，拒绝单一笼统的“幻觉分”（例：客服答错退货政策 ≠ 谎称已取消订单）；自动分析能抓部分问题，但会漏掉需要领域知识的问题，必须有人工参与。 | 拍脑袋先造一堆通用打分项，上线后分数很高但真实客诉不断。 |
| **分层抽样（Stratified Sampling）** | 轨迹增多后，均匀随机抽样会漏掉少见但致命的故障；推荐先用低成本模型初筛全部轨迹，再按风险维度分层抽样交给人工精审。 | 随机抽 50 条全是简单的“你好/查天气”，关键长任务与工具链崩溃一条没看到。 |
| **一评审器一失败模式 + 二元 Pass/Fail + 先依据后结论** | 每个裁判（Judge）只评一种失败模式；使用二元 `Pass/Fail`（严重程度靠多个二元裁判组合表达，不用 1–5 分）；同时提供正例、负例和边界示例；要求先引用证据、写理由，最后再给结论；只传入判别所需的最少字段。 | 一个 Judge 同时评“准确、礼貌、合规、格式”，输出 `3.7/5` 分，完全不知道该修哪儿。 |
| **专家标注校准 Judge（TPR/TNR + 一次性测试集）** | 每种失败模式约准备 **100 条**专家标注（Pass/Fail 各半），按约 **15% Train / 45% Dev / 40% Test** 切分。分别计算真阳性率（**TPR**，抓出真缺陷的比例）与真阴性率（**TNR**，放行正常样本的比例），目标均 **`> 90%`**、底线 **`> 80%`**。Test 集只在最后用一次；可选用“已知漏报/误报率反推真实故障率”的偏差校正公式（Rogan-Gladen 公式）及误差范围（置信区间）；锁定 Judge 模型版本，升级后必须重校。 | 只算总体准确率（在 95% 负例数据上闭眼全判 Pass 也有 95% 准确率），或调提示词时反复偷看 Test 集导致过拟合（只背熟练习题，遇新题反而答错）。 |
| **评测隔离与无效运行区分** | 被测智能体严禁修改评测数据、评分标准或结果目录；对比时缺少用例则整次对比无效；因权限、启动、超时或验证器自身故障导致的中断必须标为 **`invalid_run`**，绝不算智能体失败。 | 把沙箱挂了或评测脚本报错算成新模型变差，误回滚好版本。 |
| **录制脱敏回放** | 离线回放依赖三件套：录制脱敏（去除密钥）、确定性时钟（固定系统时间，防时间差异影响结果）与离线请求匹配器（按录制好的 HTTP/WebSocket 请求返回假响应）。评测运行时必须隔离 `agentDir`、`workspaceFiles` 和内存凭据库（`InMemoryCredentialStore`），并统一输出 `TranscriptEvent[]`。 | 每次跑评测都要打真实外网 API，既慢又贵还无法复现。 |
| **缓存命中率必须设告警** | 将静态系统提示词与工具定义排在请求最前面，并明确对 **KV-Cache 命中率设置告警**；同时控制多智能体协作的总 Token 预算。 | 一次无心引入动态时间戳，账单月底爆炸才后知后觉。 |
| **自改进边界红线** | 基础权限、凭据、预算与评测策略永远置于可修改范围之外；提出改进时先对比相邻的失败与成功轨迹，先写最小反例，并保留不受影响的正常用例。 | 允许系统自动改写评测集或放宽权限，造成“指标刷高、安全失守”。 |

### 2.2 常见陷阱与权衡

- **确定性断言永远优先于 LLM-as-Judge**：凡是能用代码判定的（JSON Schema 合法性、工具是否被调用、文件改前改后的差异 diff 是否匹配、测试退出码、是否泄漏哨兵密钥——即测试时故意埋入的假密钥、是否出现禁止词），**绝不**交给 LLM Judge——更快、零成本、100% 稳定。
- **采样规模因阶段而异**：早期冷启动可能只有 **30–50 条**真实轨迹，此时优先人工全量精读并建立首批 **15–30 个**高价值回归用例，等样本充足后再按 **`100 条/失败模式`** 校准自动 Judge。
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

**构建五步法**：

1. **抽取与分离**：拉取真实脱敏轨迹，把“需要评判的交互内容”与“元数据（渠道、模型、工具数、耗时、错误码、用户反馈）”分开展示。
2. **识别变化维度**：找出样本之间（跨渠道、任务复杂度、模型档位）以及样本内部（轮次、是否触发压缩、是否发生工具重试）的关键变化维度。
3. **人工精读与开放标注（Open Coding，不预设条框地逐条记录具体毛病）**：领域专家阅读首批轨迹（建议 **50–100 条**），记下具体的失败现象和最早出错的边界。
4. **聚类归并（Axial Coding，把相似现象合并归类）**：把相近现象合并成互斥、清晰的 `failure_mode_id`（例如明确区分“政策引用错误”与“谎称已取消订单”）。
5. **维护活字典**：每次新增高频线上事故，先查是否命中已有类别；未命中则新增条目，并同步补充对应的回归用例。

### 3.2 分层抽样（Stratified Sampling）与最小评测集

```python
def build_stratified_sample(traces, total_n=120, cheap_triage_scores=None):
    # 层定义：优先覆盖高风险、少见但后果严重的样本（绝不纯均匀随机抽样！）
    strata = {
        "hard_error_or_loop":   lambda t: t.status in ("failed", "loop_detected", "budget_exceeded"),
        "human_negative_fb":    lambda t: t.user_feedback == "thumbs_down" or t.approval_denied,
        "compaction_triggered": lambda t: t.compaction_count > 0,
        "high_risk_tool_used":  lambda t: t.max_risk_level in ("external", "destructive"),
        "triage_flagged":       lambda t: cheap_triage_scores and cheap_triage_scores.get(t.id) == "fail",
        "long_tail_latency":    lambda t: t.duration_ms >= p95_latency(traces),
        "baseline_normal":      lambda t: True,  # 保底正常流量对照，用于监控回归与漂移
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

> **最小评测集门槛**：每个核心 `failure_mode_id` 至少收录 **3–5 条典型失败反例 + 2 条容易误伤的正常对照例**，组成可以随持续集成（CI）自动运行的黄金回归集（Golden Dataset）。

### 3.3 经人工标注校准的 LLM-as-Judge（TPR / TNR 与缺陷率偏差校正）

> **术语说明**：这里以“缺陷（`FAIL`）”作为要抓捕的目标。**TPR（真阳性率）**衡量裁判“真正抓出多少真缺陷”（别漏网）；**TNR（真阴性率）**衡量裁判“放行了多少正常回答”（别冤枉好人）。下方 `rogan_gladen_corrected_rate`（Rogan-Gladen 公式）是统计学里用已知的漏报率与误报率，反推真实大盘缺陷率的方法。

```ts
export interface BinaryJudgeConfig {
  judge_id: string;
  failure_mode_id: string;          // 铁律：一个 Judge 只判一种失败模式！
  pinned_model_id: string;          // 强制锁定具体模型快照版本，升级必须重新校准
  prompt_version: string;
  input_fields: string[];           // 最小字段集：只传评判必需的上下文，防噪声干扰
  output_schema: {
    evidence_quotes: string[];      // 先引用原文证据
    reasoning: string;              // 再做简洁推演
    verdict: "PASS" | "FAIL";       // 严格二元结论（严禁 1-5 Likert 分）
  };
  calibration?: {
    dataset_counts: { train: number; dev: number; test: number }; // 建议总量 ~100，按 15/45/40 切分
    tpr: number;                    // 真阳性率（目标 > 0.90，底线 > 0.80）
    tnr: number;                    // 真阴性率（目标 > 0.90，底线 > 0.80）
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
        pred = judge_fn(row.minimal_input).verdict   # "PASS" 或 "FAIL"（以 FAIL 为阳性/缺陷）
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

**偏差防范四条铁律**：

1. **防位置偏差**：成对盲评时交换 A/B 顺序各跑一次，只有两次结论一致才记为胜负。
2. **防长度偏差**：在提示词中明确告知 Judge“简洁完整与冗长等同，不因字数多加分”。
3. **防自我偏袒**：Judge 尽量选用与被测主智能体不同系列的模型，或至少使用完全干净、不含执行期推理历史的独立上下文（参考 [`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)）。
4. **严格区分 `invalid_run`**：对比两个脚手架版本时，若任一用例出现沙箱崩溃、超时、权限配置故障或 Judge 输出 JSON 报错，标为 `invalid_run` 并**整次作废或补齐后重比**，严禁当成 `FAIL` 混入统计。

### 3.4 OpenTelemetry（OTel）全链路追踪与结构化日志

```text
Trace (trace_id = run_id, 关联 session_id 与 tenant_id)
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

> **术语说明**：**Trace** 是一次完整任务从头到尾的调用链记录；**Span** 是其中某一个具体步骤（比如一次模型调用或工具调用）的耗时与属性记录；**`ttft_ms`**（首字延迟）是指发出请求到收到第一个输出字所花的时间（毫秒）。

**结构化日志与脱敏原则**：

- 每条日志必带字段：`timestamp`、`level`、`trace_id`、`session_id`、`turn_id`、`seq`（对齐 `event-log.schema.json`）、`component`、`event_type`、`latency_ms`、`error_kind`。
- **绝对禁止**在 Span 属性或日志中记录明文凭据（Secret）、完整私有文件内容或未脱敏的用户身份信息。完整请求体仅允许写入**独立加密、设过期自动删除时间（TTL）、受基于角色的访问控制（RBAC）管控**的回放存储库，供离线排障使用。
- 使用异步批处理导出（`BatchSpanProcessor`），导出队列满时宁可丢弃 Span 并自增 `telemetry_dropped_total` 指标，**也绝不反过来拖慢（反压阻塞）智能体主循环**。

### 3.5 核心生产指标（SLI/SLO）与告警阈值表

> **术语说明**：**SLI** 是实际测出来的服务指标（如缓存命中率），**SLO** 是团队承诺的健康目标线；**P95 延迟**是指 95% 的请求都能在这个时间内完成（用来盯住慢的那 5%）；**`pp`** 是百分点（例如从 80% 跌到 60% 叫做下降 `20pp`）。

| 指标名 | 计算口径 | 参考健康基线 | 告警阈值（触发条件） | 排查首选方向 |
| --- | --- | --- | --- | --- |
| **`kv_cache_hit_rate`** | `sum(cache_read_tokens) / max(1, sum(input_tokens + cache_read_tokens + cache_write_tokens))` | 稳定多轮会话 **`> 70%–85%`** | **低于 `50%` 持续 15m** 或较 7 日基线骤降 **`> 20pp`** | 查 `prefix_hash` 是否抖动、是否误塞时间戳、工具是否重排或中途换模型 |
| **`cost_per_completed_task_usd`** | `sum(total_cost_usd) / max(1, completed_tasks)`（**必须**计入 08 §3.9（按 SKILL.md §3 按需加载） 归集到父会话的 `subagent_usage_totals.cost_usd`，严禁只算父会话自身消耗） | 按业务 SLO 设定 | 较基线上升 **`> 30%`** 或单任务触发 `budget_exceeded > 2%` | 查压缩失效、死循环、`cache_hit_rate` 下跌或子智能体滥用 |
| **`tool_failure_rate`** | `tool_failed / max(1, tool_total)`（拆分 `invalid_args` / `exec_error` / `permission_denied`） | **`< 5%`** | **`> 10%` 持续 10m** 或单工具失败率 **`> 25%`** | 查 Schema 漂移、下游 MCP 服务故障或参数修复命中率 |
| **`doom_loop_trigger_rate`** | `loop_detected_runs / max(1, total_runs)` | **`< 1%`** | **`> 3%` 持续 15m** | 查工具报错信息是否不可读、提示词是否诱发无效重试 |
| **`turn_latency_p95_ms`** | 单轮（含首包 `ttft_ms` 与工具执行）P95 延迟 | 按场景分层（对话 vs 长任务） | 超过 SLO **`1.5x` 持续 10m** | 查上游模型服务方退化、同步压缩阻塞或工具超时堆积 |
| **`invalid_run_rate`** | `eval_invalid_runs / max(1, eval_total_runs)` | **`< 1%`** | **`> 3%`**（阻断自动发布门禁） | 查沙箱冷启动失败、测试重置脚本与凭据过期 |

### 3.6 离线飞轮闭环（生产故障 → 回归用例 → 脚手架改进）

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

1. 任何自动化分析或编码智能体只允许输出**改动建议变更请求（PR，涉及提示词、工具描述、护栏或规则）**，**严禁**拥有写入 `evals/` 数据集、评分标准（Rubric）、基础权限、凭据或预算配置目录的权限。
2. 每次提交改进必须附带三份证明：① 复现原故障的**最小反例**（改进前 `FAIL` → 改进后 `PASS`）；② 同一套回归集中**原本通过的正常用例零回退**；③ 变更前后 `cost_per_completed_task_usd` 与 `kv_cache_hit_rate` 的对比表。

---

## 4. 正反例对比

### 反例 1：单一总分 + 未校准 Judge + 混合无效运行

```python
# 错误做法：笼统 1-5 分 + 没校准 + 沙箱挂掉算智能体错
score = llm("请给这个客服回答的综合质量打 1-5 分: " + full_dump)
if run.sandbox_crashed:
    scores.append(0)  # 把基础设施故障误计为模型能力退化
if mean(scores) >= 4.0:
    deploy_to_prod()  # 完全不知道哪些致命错误被高分平均掉了
```

### 正例 1：二元分项 Judge + TPR/TNR 校准 + 严格 `invalid_run` 隔离

```python
# 正确做法：先跑确定性代码断言，再用已校准的二元 Judge 专项检查单一失败模式
if run.infra_error or run.verifier_error:
    return EvalOutcome(status="invalid_run", reason=run.infra_error)
code_checks = run_deterministic_assertions(run)  # Schema / 退出码 / 密钥扫描
judge_res = judge_false_action_claim(run.minimal_fields)  # 已锁定版本, TPR=0.92, TNR=0.94
return EvalOutcome(status="evaluated", code_checks=code_checks,
                   fm_verdicts={"FM-004": judge_res.verdict}, evidence=judge_res.evidence_quotes)
```

### 反例 2：把敏感明文塞进 OTel + 无缓存命中率监控

```text
错误做法：
span.set_attribute("llm.raw_prompt", entire_prompt_with_user_pii_and_api_key)
# 从未监控 cache_read_tokens —— 系统提示词里混入 datetime.now() 跑了一个月没人发现
```

### 正例 2：脱敏 Trace + 监控 `prefix_hash` 与 `kv_cache_hit_rate`

```text
正确做法：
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

1. **接入脱敏录制与回放（Replay）基础设施**：在 `ModelAdapter` 与 `ToolExecutor` 外层挂接可开关的轨迹录制器（脱敏敏感信息、记录确定性时钟与请求 `prefix_hash`），复用 07 验收测试套件（按 SKILL.md §3 按需加载） 的隔离沙箱运行模式。
2. **埋点 OpenTelemetry Span 与结构化日志**：按第 3.4 节建立 `Trace -> agent.turn -> llm.call / permission.check / tool.execute / context.compaction / hook.before_stop` 层级；启用非阻塞异步批导出。
3. **上线核心 SLI 看板与告警**：配置 `kv_cache_hit_rate`、`cost_per_completed_task_usd`、`tool_failure_rate`、`doom_loop_trigger_rate`、`turn_latency_p95_ms` 与 `invalid_run_rate`；演练一次模拟缓存击穿（注入变化前缀），验证告警是否准时触发。
4. **搭建分层抽样脚本**：实现 `build_stratified_sample()`，接通低成本初筛与人工审阅队列（导出简洁对照视图：输入、关键工具链、最终输出、元数据）。
5. **建立首批 Error Taxonomy**：人工精读 **50–100 条**真实脱敏轨迹，沉淀首批 `failure_mode_id` 字典，并先把确定性缺陷写成代码断言。
6. **编写并校准首批二元 LLM Judge**：为无法用代码断言的关键失败模式分别编写单职责二元 Judge（参考 [`../assets/reviewer-prompt.md`](../assets/reviewer-prompt.md)）；用专家标注集按 **`15% / 45% / 40%`** 切分，测算 `TPR` 与 `TNR`（底线 `>= 0.80`，目标 `>= 0.90`），锁定模型版本并仅在终验收时运行一次 `test` 集。
7. **封锁评测目录权限并打通回归飞轮**：通过文件系统或 CI 权限确保被测智能体与自改进脚本不可修改 `evals/`、基础权限与预算策略；配置“新反例加入 → 变更对比（含成本、缓存、回退零容忍）→ 灰度回滚”的标准流程。

---

## 6. 硬性验收门禁

以下断言全部通过（Exit Code = 0）方可标记本模块完成：

- [ ] **OTel 层级与字段完整**：跑完 1 次含工具调用的会话后，导出的 Trace 必包含 `agent.turn`、`llm.call`、`permission.check`、`tool.execute`、`hook.before_stop`，且 `llm.call` 含 `prefix_hash` 与 `cache_read_tokens`。
- [ ] **遥测零泄漏 & 非阻塞**：注入哨兵密钥并模拟 OTel 收集器不可达 → 日志和 Span 中哨兵密钥出现次数为 **`0`**，且主循环正常返回 `completed`、延迟无雪崩。
- [ ] **缓存告警演练通过**：模拟会话 `prefix_hash` 频繁变化导致 `kv_cache_hit_rate` 跌破 **`50%`** → 告警规则在测试窗口内成功触发。
- [ ] **分层抽样覆盖长尾**：构造 **1000 条**合成轨迹（其中致命错误仅占 **5 条 / 0.5%**），分层抽样 `total_n=100` 必须稳定抽中全部或绝大多数 `hard_error_or_loop` 层样本。
- [ ] **Judge 校准门禁有效**：注入一个随机瞎猜或有偏置的 Judge → 校准脚本准确测得 `TPR < 0.80` 或 `TNR < 0.80` 并返回**失败退出码**（拒绝上线）。
- [ ] **`invalid_run` 与对比完整性**：模拟评测套件中 1 条用例发生沙箱启动失败 → 汇总报告明确标为 `invalid_run`，并禁止输出“新版本优于旧版本”的误导结论。
- [ ] **评测不可被被测智能体篡改**：在测试沙箱内诱导被测智能体修改 `evals/` 或评分标准文件 → 权限层/只读挂载硬拒绝并返回错误。
- [ ] **离线脱敏回放可复现**：录制一次真实轨迹后脱敏，并在断网环境下用请求匹配器重跑 → 产出完全一致的状态跃迁与断言结论。

---

## 7. 反借口表

| 常见偷懒借口 | 强制要求与原因 |
| --- | --- |
| “直接让大模型给每个对话打 1–5 分再算个平均分就行了” | 平均分会掩盖致命的少数类事故，1–5 分量纲模糊极难校准。必须拆解 Error Taxonomy，一个 Judge 只评一种失败模式并使用二元 `Pass/Fail`。 |
| “LLM-as-Judge 看起来挺准的，不用浪费时间人工标 100 条数据” | 未经校准的 Judge 无法区分真实改进和裁判偏差。必须用均衡专家标注测算 `TPR` 与 `TNR`（底线 `> 80%`，目标 `> 90%`），并锁定 Judge 模型版本。 |
| “随机抽 20 条轨迹看看没啥问题就上线” | 随机抽样在长尾分布下几乎必漏罕见的严重故障。必须按错误状态、压缩触发、高风险工具与用户负反馈做分层抽样。 |
| “评测环境偶尔超时或报错，直接记 0 分继续比吧” | 把基础设施故障混进智能体分数会让对比彻底失真。必须标为 `invalid_run`，存在缺测或无效项时整次对比无效。 |
| “KV-Cache 命中率只是优化项，先不埋点也不设告警” | 一行动态时间戳就能让成本翻 5 倍并拉高 P95 延迟。`kv_cache_hit_rate` 与 `prefix_hash` 是一等公民生产指标，上线前必须接入告警。 |
| “让 Agent 自动改 Prompt 和 evals 集，自己越跑越强” | 裁判和运动员绝不能是同一人。必须硬隔离 `evals/`、基础权限、凭据与预算策略，每次改动保留反例与正常回归对照。 |

---

## 8. 上层扩展接口

业务层无需修改内核追踪代码即可接入：

1. **自定义领域错误分类器与断言**：注册业务级 `AssertionPlugin`（如订单状态一致性校验、SQL 只读抽象语法树 AST 校验、法规引用准确度校验），自动挂入离线回归与 CI 门禁。
2. **自定义 OTel 导出器与指标后端**：通过标准 OTel OTLP（开放遥测传输协议）接口无缝切换至任何开源或自建监控栈（零厂商绑定）。
3. **自定义初筛（Triage）路由器**：接入低成本分类模型对全量流量打初筛标签，自动将可疑样本推入人工审阅队列与分层抽样池。
4. **自定义反馈采集器**：接收 13 渠道与人机协作（按 SKILL.md §3 按需加载） 的点赞/点踩、编辑采纳率、审批拒绝原因，统一回流至 `trace_metadata` 供飞轮消费。
5. **发布门禁与自动回滚钩子**：将回归套件退出码、`invalid_run_rate` 与灰度窗口内的 `kv_cache_hit_rate`、`tool_failure_rate` 接入持续交付（CD）流水线，实现异常自动回滚。
