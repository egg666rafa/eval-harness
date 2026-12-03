# EvalHarness · 独立评测与离线演化门禁

EvalHarness 独立于被测 Agent：冻结题目、镜像、评分器和预算，保留可复核的评分与清理收据，不接管 Agent 的规划或工具循环。**V2 是显式启用的离线旁路**：从失败轨迹生成待校准的开发样本，先跑确定性门禁，再按需评估软性质量。它不接管基于 **Harbor 0.25.0** 的冻结首轮或 RSI，不改旧收据、分母与费率。

## V2 的四层数据

| 层 | 用途 | 当前边界 |
| --- | --- | --- |
| `core_guard` | 固定回归面板，保护已验收能力 | 人工审核与登记；当前只有规则，旧冻结护栏未迁入。 |
| `dev_expansion` | 失败诊断、复现与变体生成 | 两份从公开来源改编的冷启动夹具；生成样本写入独立的 Dev 待准入池。 |
| `test_holdout` | 独立比较预先冻结的候选 | 本仓只留未绑定的托管指针，无盲题、评分器、答案或运行入口；题级材料与失败轨迹不回流给开发、提案或调参。 |
| `live_smoke` | 离线门禁之后、另行授权的最终实跑确认 | 仅有休眠规则，无用例、凭据或执行入口；不用于调参或选候选。 |

四层不是一个可递归加载的题池。Dev 样本及其变体即使日后晋升为护栏，仍保留来源谱系，不算独立盲测证据。详见[数据分层与托管规则](eval_harness/v2/platform/datasets/README.md)。

## 先过零 Token 硬门，再给引用证据的短理由

- **确定性硬门**由受信宿主提供必跑的程序断言。任一失败或异常，软层标记 `UNSCORED`，调用裁判次数为 **0**。硬门通过才可将有界的 rubric 与证据交给显式注入的离线裁判；软层不能覆盖硬失败，也不计入冻结分数。
- **Reasoning-First（理由先于结论）**是输出协议：按 rubric 顺序逐项给可核验的短理由、输入中的证据 ID 和判断，最后给一致的综合 `PASS` / `FAIL`。不是索取隐藏推理链。提前下结论、缺少或伪造引用、格式不合规、裁判调用异常都记为 `UNSCORED`。
- **开发集发布门**按 VDD 机制回归 → 已校准的准入收据 → EDD 开发集冒烟 → 同契约逐题配对检查依次执行，前置失败即停止。关键题 `1→0` 阻断，关键配对缺失或有效覆盖不足不是胜利；通过门禁也不等于能力提升、盲测通过或部署。见 [V2 零 Token 发布门](eval_harness/v2/RELEASE_GATE.md)。

## 从失败回放到 Dev 准入

1. **回放并筛选。** `TargetHarnessAdapter` 对齐 `evalharness-trace-v1` JSONL：首行是运行元数据，中间为宿主可核验的受控证据信号，末行是唯一终态。只接收符合契约且标记为已脱敏的 Dev 轨迹（标记本身不证明来源或脱敏）；先过滤无效终态、纯网络超时和重复失败，再把有明确信号的 `AGENT_FAIL` 交给注入的归因裁判。
2. **归因并生成变体。** 归因项引用原事件序号，只能建议受控断言 ID。宿主校验结构和引用后，用确定性单轴配方生成结构化变体，按内容指纹去重，写成 `pending_admission`；不入库原始轨迹摘录，不让裁判产出可执行代码或黄金答案。归因是待复核解释，不是已证明的因果。
3. **独立校准后才能入评。** Dev 准入只读取显式登记、经审核并校验 SHA-256 的 `development-only` 材料：同一交付与评分边界必须让 Oracle 过、Null 和已知错误解不过，并确认清理。跨集只核对必要登记元数据，不读取 holdout 内容；题目（含变体）、来源家族和同一材料不得跨 Dev/Test。队列内的变体不会自动成为发布题、护栏或盲题；完成准入校准的样本才可用于后续开发集评测。

[平台契约](eval_harness/v2/platform/README.md)当前**只回放目标轨迹**，质量与归因裁判都通过调用方注入离线函数或测试替身；不启动 Runtime / Codex 等外部 CLI，不调用模型，也不读取产物引用指向的文件。[V2 用法手册](eval_harness/v2/README.md)中的独立文件交付试点可以通过受信宿主 CLI 校准本地开发夹具；它不是平台回放，也不是 live 模型入口。同一 V2 手册还说明离线结果对比与 Wiki 检索：不同路由或计费口径只并排、不混算。

## 冻结基线与兼容边界

- [首轮运行手册](eval_harness/README.md)是冻结 Harbor 评测的入口。首轮只从指定的 `development-only` 导出取题，准入用零 Token Null／Oracle 校准；正式评分用 Terminal-Bench 原 verifier 或 SlopCodeBench 原断言（第二关保留旧断言并追加新断言），不使用 LLM 裁判。文件重判不等于服务重跑；历史材料只读，不续跑旧批次。
- 分数仍为 `PASS=1`、`AGENT_FAIL=0`；`PROVIDER_ERROR`、`ENV_OR_GRADER_ERROR`、`BUDGET_STOPPED` 均为 `null`，不进入有效分母，也不能冒充 RSI 的 0 分。
- 已有 [Runtime CLI 适配器](harbor_bridge/runtime_cli.py)走独立子进程与 JSONL，不导入被测 Runtime。**CLI 是调用边界，ATIF-v1.8 是轨迹留证格式**，不是 RPC 或评分格式；旧首轮／RSI 的 JSONL 事件与评分收据、V2 回放的 `evalharness-trace-v1` 也不等同于 ATIF。
- 冻结 [RSI 驱动](harbor_bridge/rsi_live.py)只比较固定 `standard` 题对：白名单补丁先过离线护栏，再核对目标有效分、护栏、逐题费用和清理。满足条件也只晋升候选，不修改 Runtime `main`，不等于封存确认或部署。V2 不接入此驱动。

## 本地零 Token 验证

从仓库根目录运行（Python 3.12，[Windows 依赖锁](eval_harness/requirements.win.lock.txt)）：

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m pytest tests -q -p no:cacheprovider
```

回归使用本地夹具、回放和协议替身，不需要模型或凭据；通过只证明被测契约和门禁行为，不证明 live 裁判准确率或候选在盲测上的收益。
