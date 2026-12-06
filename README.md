# EvalHarness — 独立的 Agent 评测与版本准入

**新版总分更高，却把关键题做错了，能发布吗？不能。**
EvalHarness 把旧版和候选版按同题、同变体、同重复槽配对。确定性检查、题目准入和冒烟先通过，才读取配对结果；关键题从对变错就拦截，无效试次不记作答错。评测与被测 Runtime 分离，不导入对方源码。

AgentHarnessRuntime 是候选文件和运行证据的来源之一。EvalHarness 维护评测用例、评分口径和发布门。[**前往 AgentHarnessRuntime →**](https://github.com/egg666rafa/agentharness)

## 复验：总分上涨仍被拦截

在仓库根目录运行。只需要 Python 3.12 和 pytest，不需要 Docker、被测 Runtime 或模型密钥。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -X utf8 -B -m pip install pytest==9.1.1
.\.venv\Scripts\python.exe -X utf8 -B -m pytest -q tests/test_eval_harness_v2_release_gate.py
```

预期：**18 项通过**。其中[关键回归反例](tests/test_eval_harness_v2_release_gate.py#L180)构造了两场胜利和一场关键题退化，门禁仍返回 `BLOCKED_REGRESSION`。这是合成收据下的门禁复验，不是实模能力测量。

[**独立复验快照（39 项测试） →**](https://github.com/egg666rafa/eval-harness/tree/portfolio-snapshot)：单独的源码与合成夹具，可直接下载，不依赖主分支历史或本机的其他仓库。

## 架构

```mermaid
flowchart LR
    U["AgentHarnessRuntime：交付产物、运行摘要与轨迹"] -.->|"跨仓证据交接"| A["受信执行方：核验旧版与候选证据"]
    A -->|"回归、冒烟、逐题收据"| G["EvalHarness：发布门"]
    A -.->|"脱敏并转换格式"| T["标准开发失败轨迹"]
    C["正确解 / 空解 / 已知错误解"] --> H["同一评分边界"] -->|"准入收据"| G
    G --> D["放行 / 拦截 / 证据不足"]
    D --> F["逐题结果与原因，供开发者复盘"]
    T --> R["离线回放与分诊"] --> P["待人工审核的开发变体"]
```

受信执行方核验 Runtime 的原生摘要和轨迹，再按契约整理发布门收据，或脱敏转换为开发集回放轨迹。文件交付校准另有直接入口，EvalHarness 通过独立子进程向 Runtime 发送开发夹具并读取验收回执。[Runtime 文件交付 CLI](https://github.com/egg666rafa/agentharness/blob/codex/github-portfolio/src/agentharness/file_delivery_cli.py) · [校准与发布门契约](eval_harness/v2/RELEASE_GATE.md)

## 两个工程决策

| 决策 | 可检查的实现 |
| --- | --- |
| **先验证题目能判对也能判错** | 同一评分边界要求正确解通过、空解行为与已知错误解有效失败。环境异常或未清理不能充当负例。[准入实现](eval_harness/v2/admission.py) · [测试](tests/test_eval_harness_v2_admission.py) |
| **再判断候选能否通过发布门** | 计划绑定版本、题集、评分、环境和路由口径。先检查确定性回归，再验证准入收据、冒烟与配对；关键槽缺失或有效覆盖不足时不放行。[门禁实现](eval_harness/v2/release_gate.py#L163) · [收据契约与 CLI](eval_harness/v2/RELEASE_GATE.md) |

发布门 CLI 消费受信执行方已生成的收据，不代为运行模型或验证收据签发者身份。摘要固定的是内容；不能证明自填收据真实，也不能把开发集门禁通过当作盲测胜利或自动部署。

[离线失败回放](tests/test_eval_harness_platform_workflow.py)是第二条可复验路径：脱敏开发轨迹经结构化分诊生成确定性变体，重跑去重，变体止于待准入。软裁判只有在硬断言通过后才运行，当前用注入替身验证。盲测集只有未绑定指针。

更多：[冻结 Harbor 运行手册](eval_harness/README.md) · [V2 工具手册](eval_harness/v2/README.md) · [轨迹与裁判契约](eval_harness/v2/platform/README.md) · [Solo 离线开发试点](eval_harness/v2/SOLO_DEV.md)。
