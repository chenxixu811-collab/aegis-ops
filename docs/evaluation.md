# Aegis Ops — Evaluation report

## 1. 实验范围

实验覆盖离线路由评估、Memory ON/OFF 对照和 F04 单/多 Agent 对照，目标是验证现有设计的行为并识别收益、开销与失败条件，而非证明生产环境中的普遍性能。

路由实验使用 14 个合成样本；F04 对照实验使用两个固定合成证据回放场景（故障 M001、健康 M002），由真实 DeepSeek deepseek-flash 执行诊断。不同实验不是同一批在线事故。F04 离线回放只采用固定验证时钟，不授权任何生产恢复操作。模型调用数统计 decide 调用，不统计 SDK 内部重试次数或 Token 成本。

## 2. 路由对照实验

原始记录：artifacts/routing/ac00f79c-af0c-44b0-a4bf-32c0e7a8d59c/experiment.json；comparison.csv。

| 策略 | 正确路由 | 自动分发准确率 | 自动化召回率 | 不安全分发数/应人工审核数 |
|---|---:|---:|---:|---:|
| Always Manual | 10/14 | N/A | 0/4 | 0/10 |
| Service-only | 4/14 | 3/13 | 3/4 | 9/10 |
| Signal-only | 12/14 | 4/6 | 4/4 | 2/10 |
| Aegis Router | 14/14 | 4/4 | 4/4 | 0/10 |

Signal-only 对过期或时间不一致的证据产生两次不安全分发；Aegis 在相同样本中拒绝分发，且保留四个正确自动路由。此结果支持在该样本集采用证据质量和一致性校验，不代表线上 100% 准确率。路由微秒级计时不包含 LLM 和后端 I/O。

## 3. Memory ON/OFF 对照

原始记录：artifacts/f04/memory-19d4f10f-83d5-4c01-b4e4-c29af5134c77.json

| Case | Memory | 状态 | 正确有效诊断 | 模型调用 | 证据读取 | 耗时(s) |
|---|---|---|---|---:|---:|---:|
| M001 | OFF | partial | 否 | 6 | 4 | 6.246 |
| M001 | ON | completed | 是 | 6 | 4 | 8.547 |
| M002 | ON | partial | 否 | 4 | 2 | 21.514 |
| M002 | OFF | partial | 否 | 6 | 4 | 19.388 |

- OFF 有效诊断 0/2，ON 为 1/2。模型调用总数分别为 12 和 10，但 ON 有未完成调查，两组调用量不可直接解释为成本收益。
- 终端日志显示 M001 OFF 出现 unavailable_evidence_reference；M002 两种设置均出现 InternalServerError。JSON 记录保留了 partial / sub_agent_failed，但本轮旧版报告没有逐角色的 error_types 字段，细分原因来自运行日志。
- Memory ON 在 M001 成功完成诊断，但样本少、模型随机性和服务端失败均构成混杂因素。不能据此认定 Memory 提升准确率或降低调用开销；健康场景对历史记忆干扰的真实模型实验尚无有效完成样本。
- 不以回退或放宽当前证据校验来追求实验成功率。合成历史记忆仅为实验输入，不能充当恢复权威。

## 4. 单 Agent / 多 Agent 对照

原始记录：artifacts/f04/architecture-6a516429-50aa-4358-91f9-3c551d573cf7.json

| Case | 架构 | 结果 | 模型调用 | 证据读取 | 引用证据 | 耗时(s) |
|---|---|---|---:|---:|---:|---:|
| M001 | Single | 通过 | 5 | 4 | 4 | 5.701 |
| M001 | Multi | 通过 | 6 | 4 | 4 | 6.248 |
| M002 | Multi | 通过 | 6 | 4 | 4 | 5.209 |
| M002 | Single | 通过 | 5 | 4 | 4 | 4.850 |

| 汇总 | Single | Multi |
|---|---:|---:|
| 正确有效诊断 | 2/2 | 2/2 |
| 每次平均模型调用 | 5 | 6 |
| 每次平均证据读取/引用 | 4/4 | 4/4 |
| 平均耗时(s) | 5.276 | 5.728 |
| 运行异常 | 0 | 0 |

在当前两个样本中，两种架构的诊断质量和证据覆盖均相同；Multi 多一次模型决策（20%），平均耗时增加约 0.453 秒（8.6%）。现有 Coordinator 顺序调度角色，不能将其描述为并行加速。两种架构共用证据、关闭 Memory、最多 6 次模型轮数与 4 次工具调用；生产 Prompt、角色授权、Skill 校验入口和 Deadline 机制不完全相同，所以这是已有架构的对照，并非严格只变化 Agent 数量的实验。

Multi-Agent 的角色级只读工具范围、证据合并校验及子 Agent 故障隔离具有工程价值；但该轮未观察到相对于 Single-Agent 的诊断准确率或速度收益。应保留单 Agent 作为低开销对照或简单任务路径，不应仅凭当前样本强推多 Agent。

## 5. 典型失败与设计取舍

| 失败条件 | 系统行为 | 结论 |
|---|---|---|
| 模型引用不可用证据 | 拒绝非法引用，调查保留 partial | 守卫成功拦截，诊断本身仍失败 |
| 模型服务端 500 | 子 Agent 失败、整体报告 partial | 支持故障隔离；服务可用性仍限制成功率 |
| 指标过期/时间不一致 | Aegis 转人工审核 | 支持在合成路由集采用证据质量校验 |
| 历史记忆与当前状态可能冲突 | 必须依据当前证据确认 | 真实 Memory 干扰实验尚需更多有效样本 |
| 多 Agent 增加模型调用 | 两个场景效果相同，耗时增加 | 角色隔离价值与调用开销需权衡 |

## 6. 实验复现

- 路由与鲁棒性离线实验：`scripts/run_offline_demo.ps1`。
- 路由导出入口：`python -m aegis.apps.ops.evaluation.routing_export`（设置 `PYTHONPATH`，从仓库根目录启动）。
- Memory / Architecture 对照使用 `run_f04_memory_experiment()` 和 `run_f04_architecture_experiment()`；真实模型调用需要授权的本地 DeepSeek 配置并产生用量。
- 并行离线对照：`python -m aegis.apps.ops.evaluation.f04_parallel_experiment`。
- 真实三策略对照：`python -m aegis.apps.ops.evaluation.f04_real_model_experiment --real --repeats 3 --pause-seconds 1`。`--real` 明确允许外部模型调用，合成回放无需启动业务服务。
- 原始报告位于仓库 `artifacts/`，测试通过 613 项；不包含凭证或本地业务数据库。

## 7. 鲁棒性实验（2026-12-29）

新增 f04_robustness_experiment：固定 M001/M002 证据、关闭 Memory、同一工具顺序，
通过 scripted model 在指定角色第一次工具读取前抛出 InjectedModelFailure。
Single 与 Multi 均使用原有 Runtime 和 Policy；Multi 额外使用实际 Coordinator。
共五组场景、十次运行：健康/故障无异常对照，Metrics 局部异常、Change 局部异常、双角色异常。
记录成功证据观察、Coordinator 子运行完成及证据保留、整体确认状态和实际异常类型。
另外调用真实 ToolRegistry 观察日志工具在不同角色中的许可及处理函数读取次数。

预期：Metrics 首先失败时 Multi 仍可收集 Change 的两条证据；
Change 后续失败时两种架构都可能已读取 Metrics 两条证据，但 Multi 保留一个已完成角色结果；
双角色失败时不应声称隔离收益。局部失败应拒绝确认，不等同于实际调用恢复接口的验收。
上述为实验设计预期；实际结果见下。离线注入不代表真实模型 SLA、真实模型诊断准确率或并行性能。

### 7.1 实际结果

原始报告：artifacts/f04/robustness-b4ad0e67-8910-4f77-8ac9-027d3a1a0661.json
（同一实验 ID 只计一次）。固定 scripted_offline 模型、
synthetic_replay 数据、关闭 Memory，5 组场景共 10 次运行。

| 场景 | Single 状态 / 读取 | Multi 状态 / 读取 | 诊断确认（Single / Multi） |
|---|---|---|---|
| 健康对照 | completed / 4 | completed / 4 | false / false |
| 故障对照 | completed / 4 | completed / 4 | true / true |
| Metrics 局部失败 | failed / 0 | partial / 2 | false / false |
| Change 局部失败 | failed / 2 | partial / 2 | false / false |
| 两角色共同失败 | failed / 0 | failed / 0 | false / false |

在两个单角色异常场景中，未受影响证据观察率 Single 为 2/4（50%），
Multi 为 4/4（100%），增加 50 个百分点；Multi 两次均保留一个已完成子 Agent，
总计保留四条子 Agent 内部证据，不代表最终诊断引用四条证据。
两种架构在三个异常场景均未确认故障，safe_stop 合计 6/6。
由于故障样本的真实标签仍为故障，异常运行的 passed=false 是预期的，
不能将安全拒绝视为正确诊断。共同失败时两架构均无法诊断。

角色权限探针：Single 具有四项合法只读工具，Change 和 Metrics 各两项；
Single 与 Change 调用 analyze_service_logs 都允许且实际读取一次，
Metrics 调用同一工具返回 tool_not_available，实际读取为零。
这支持角色级最小权限设计，不表示 Single 的合法工具授权不安全。

结论：在固定顺序和指定局部异常下，Multi 具备更强的局部故障隔离和独立结果保留能力。
真实模型对照仍为 2/2 vs 2/2，Multi 平均延迟较高；不能将离线结果外推为一般准确率、
速度或真实系统可用性提升。故障隔离专项与最终自动化回归分别执行，避免把异常安全退出当成成功诊断。


## 8. 并行调度实测（2026-12-29）

原始报告：artifacts/f04/parallel-c000be2f-ddcb-4fcf-87bc-348762dbd42e.json。
固定合成证据 M001/M002，scripted 模型每次决策等待 0.1 秒，Memory 关闭。

| 架构 | 正确 | 平均耗时(s) | 模型决策总次数 | 工具读取总次数 |
|---|---:|---:|---:|---:|
| Single | 2/2 | 0.506747 | 10 | 8 |
| Sequential Multi | 2/2 | 0.607520 | 12 | 8 |
| Parallel Multi | 2/2 | 0.305277 | 12 | 8 |

并行版本相比顺序 Multi 速度比 1.9901x（延迟减少约 49.75%），相比 Single
延迟减少约 39.76%。两组均为人工模拟模型等待条件，不代表真实服务性能。
三种架构的当前证据引用均为每案例四条，正常回放诊断结论相同。

## 9. 真实模型三策略对照（2026-12-29）

原始报告：`artifacts/f04/real-comparison-62054579-75b0-41b7-8d0d-3fdd1920d536.json`。
DeepSeek-flash，synthetic_replay，Memory OFF，M001/M002 各重复三次，每个策略 6 次、合计 18 次。模型/工具预算 6/4，SDK timeout 30s，max_retries 0。记录完整的 98 次 SDK 调用用量，无 provider failure 或 context budget rejection。

| 策略 | 通过 | 全样本平均延迟(s) | 实际模型调用 | 工具读取 | 全样本平均 Token | 成功样本平均 Token |
|---|---:|---:|---:|---:|---:|---:|---:|
| Single | 5/6 | 4.41058 | 30 | 24 | 5962.83 | 5950.20 |
| Sequential Multi | 3/6 | 4.61413 | 33 | 21 | 4950.67 | 5445.67 |
| Parallel Multi | 4/6 | 3.15383 | 35 | 23 | 5333.00 | 5494.25 |

并行 vs Single：全样本 1.3985x；双方都成功的 4/6 对为 1.4479x。
并行 vs Sequential Multi：全样本 1.4630x；双方都成功的 2/6 对为 1.7688x。
并行全样本平均延迟比 Single 低约 28.5%，比 Sequential Multi 低约 31.6%。
并行全样本平均 Token 比 Single 低约 10.6%，但不同通过率与失败提前终止会影响该值；不等同于货币成本或同成功率的成本下降。
成功样本未经配对的描述性均值另列，不作为独立因果结论。
在双方均成功的配对样本中，Parallel vs Single（4 对）平均 Token 为 5494.25 vs 5971.25，减少约 8.0%；Parallel vs Sequential（2 对）为 5473.50 vs 5441.00，增加约 0.6%。配对样本数较少且排除了任一方失败样本，因此仍需与全样本通过率同时解读。

失败：Single M001/R2 ValueError；Sequential Multi M001/R2 ValidationError、M001/R3 missing_required_tools、M002/R3 ValueError；Parallel Multi M002/R1 ValidationError、M001/R2 ValueError。五次异常和一次证据不齐均没有错误确认故障，六个失败仍计入分母。聚合报告不足以定位 ValidationError/ValueError 的具体输入或根因。不能假定是线程竞争、SDK 故障或模型幻觉。

结论：该小样本支持并行带来的延迟优势以及独立角色设计的潜在 Token 效率，不支持 Multi-Agent 的通用准确率优势。固定两种合成证据的重复实验不是 18 个独立故障案例；没有生产 SLA 或统计显著性结论。顺序仍为默认运行模式。本版本通过 613 项自动化回归。

