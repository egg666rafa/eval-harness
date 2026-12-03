# V2 零 Token 发布门样板

仅在开发集启用。此入口不调用首轮或 RSI，不读取模型配置，不启动付费模型，也不发布 Git Refs。EvalHarness 不导入 Runtime 源码；文件交付校准通过宿主受信任的独立 Runtime CLI / JSON 协议。运行目录必须是新的，放在 `tmp/`；不续跑或改写旧收据。

## 1. 真实失败怎么入库

先保留出处和复现边界，再决定归属。`reconcile` 挂在 Bash 工具进入阶段的历史记录只证明当时未进入审批/执行；离线复现了工具入参超限这一路径，不证明原触发字段。它作为 **VDD 机制回归**，不是模型答错或新 EDD 题。在 Runtime 仓库可离线复验：

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m pytest -q `
  tests/test_pai_chat.py::test_oversized_bash_is_corrected_before_approval `
  tests/test_consolidation_lifecycle.py::test_turn_task_and_event_commit_rollback_together
```

有独立结果判据的任务才进入 EDD：先脱敏重建任务和断言，由受信任宿主审批后登记，不直接导入原始日志。`admission.run_development_admission` 接收全套划分的**元数据**清单（题目、变体、来源家族、split、文件位置及已审核 SHA-256）。同一题目（含不同变体）或来源家族不能跨 Dev/Test；同一文件身份/指纹也不能伪装成跨集独立材料。测试集仅记录必要元数据，普通开发环境不应获得实际材料访问权。此样板不是通用数据保密系统，不提供 Test 运行入口；不能证明来源已脱敏或自动证明变体独立。

## 2. 三重控制：同一评分器证明可解、能判错

`release_fixtures/markdown_controls.json` 是从已有合成 Markdown 排序交付试点派生的开发夹具，并非真实用户日志。使用 `admission.LedgerEntry` 登记 `case_id=markdown-rank`、`variant_id=default`、`source_family=synthetic-delivery-rank`、`split=development-only`，并传入经审核的文件哈希和路径。调用 `run_development_admission(ledger, 'markdown-rank', output, runtime_command)`，其中输出目录为新的 `.../admissions/markdown-rank/default`（先创建父目录），`runtime_command` 是受信宿主进程 argv，例如 `['D:/AgentHarnessRuntime/.venv/Scripts/python.exe', '-X', 'utf8', '-B', '-m', 'agentharness.file_delivery_cli']`。真实校准要求 Docker 正在运行且 `python:3.12-slim` 已在本地，不自动拉镜像；pytest 用协议替身。

| 控制 | 候选 | 预期 |
|---|---|---|
| Oracle | 正确交付补丁 | 独立隐藏评分 `PASS` |
| Null | 文本有合法变更，但仍按输入顺序输出（原始空解的行为） | 独立隐藏评分 `FAIL` |
| 已知错误解 | 分数降序正确，但没有处理同分标题顺序；公开样例能过 | 独立隐藏评分 `FAIL` |

三条必须经同一交付/隐藏评分边界，实际得到分数且确认清理。Null 不靠“没提交文件”来取零；异常、越界和公开检查失败不能冒充有效 0。产出 `admission.json` 和被引用的原始收据；发布计划固定 `admission.json` 的 SHA-256。

## 3. 逐题发布判定

`release_gate.run_release` 按 **VDD → 校准收据 → EDD 冒烟 → 逐题配对**调用受信任的宿主回调；较早阶段未过，就不调用较晚阶段。CLI 用相同门禁按序读取**已有**收据，不负责运行 pytest、候选或冒烟。CLI 命令示例：

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m eval_harness.v2.release_gate `
    --plan $plan --vdd $vdd --admissions-dir $admissions `
    --smoke $smoke --pairs $pairs --out-dir $newOutput
```

| JSON | 合同要点 |
|---|---|
| `evalharness-release-plan-v1` | `schema`、`split=development-only`、两版 `baseline_revision` / `candidate_revision`；非空 `vdd_checks`，`run_contract`，`admissions` (`case_id/variant_id/sha256`)，`schedule` (`case_id/variant_id/repeat_id/critical`)，`min_valid_pairs`。 |
| `evalharness-vdd-v1` | `candidate_revision`、`model_api_requests=0`、完整 `checks` ID→`PASS`/`FAIL`。 |
| `evalharness-smoke-v1` | `candidate_revision`、`split`、`model_api_requests=0`、`status`。 |
| `evalharness-paired-v1` | `split`、`baseline` / `candidate` 各自绑定 `revision`、同版 `run_contract`、`model_api_requests=0`、`cleanup_verified=true`、逐槽 `rows`。每槽含三个配对 ID、`status`、`score`。 |

`run_contract` 包含 `dataset_sha256`、`scoring_contract_sha256`、`image_sha256`、`budget_sha256`、`route_sha256`、`provider_profile`、`billing_mode`。计划与收据应由宿主受信入口产生；哈希用于防漂移，不验证制作者身份。`PASS/1`、`AGENT_FAIL/0` 是有效分；`PROVIDER_ERROR`、`ENV_OR_GRADER_ERROR`、`BUDGET_STOPPED` 必须是 `null`。任何一臂无效或缺失的配对不算胜负。报表同时列出两臂分数、关键标记、胜/负/双对/双错/无效和实际分母。

关键题 `1→0` 直接阻断；关键题无有效配对、覆盖不足或候选未评分更多，判证据不足。非关键退化未被更多胜场抵消时也阻断。无退化的平局可以满足发布门，但不是能力提升。输出 `release-gate.json`，CLI 退出码 `0` 表示门禁满足、`1` 表示已判定阻断或证据不足、`2` 表示输入不合规或无法核验。此版本不自动触发实模或访问盲测，不把合成配对结果当成真实版本收益。
