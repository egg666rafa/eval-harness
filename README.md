# EvalHarness · L4 独立隔离评测与受控演化门禁

基于 **Harbor 0.25.0**。EvalHarness 冻结题目、镜像、评分器和预算，执行隔离试次，保留可复核的分数与清理收据。它不承担 Agent 的规划和工具循环；RSI 只在证据满足门禁后发布候选，不修改 Runtime `main`。

## CLI 与 ATIF-v1.8 边界

被测 Agent 经 [CLI 适配器](harbor_bridge/runtime_cli.py)接入：按指定工作区启动子进程，标准输入/输出走 JSONL；评测端提供计量后的模型请求和当前沙盒的命令端口。评测进程不导入 `D:\AgentHarnessRuntime` 源码，也不将整个仓库或凭据挂给任务沙盒。**CLI 是调用边界，ATIF-v1.8 是轨迹留证格式，不是 RPC 协议或评分格式。** Runtime 原生导出 ATIF-v1.8；当前跨仓 RSI 和首轮参考 Agent 另存 JSONL 事件与独立评分收据，并非每份 JSONL 都是 ATIF。

## 四层数据用途与隔离

| 层 | 边界 |
| --- | --- |
| **开发集** | 允许分析失败与提出策略。本仓当前正式入口只接收冻结的 `development-only` 导出，不遍历总池。 |
| **回归护栏** | 固定已通过的代表题，阻止候选在原有能力上退化；开发题晋升后可追加到护栏，但不能把它当作新的独立样本。 |
| **独立验证／选法集** | 只比较已冻结候选，访问有界；题目与失败轨迹不喂给提案。不是当前开发入口的输入。 |
| **封存确认集** | 与前三层分开保管；只在独立授权的最终确认中使用，不用于提案、诊断或调参。当前入口不加载。 |

当前开发流程使用冻结副本与新运行目录，任务阶段断网；准入单独挂载 Oracle 控制材料，正式运行不挂载参考解。历史 `legacy/` 和旧分数不作为现役控制面，不覆盖、不续跑旧批次。

## 双模判分与结果契约

- **准入校准**：零 Token Null 应为 0、代表 Oracle 应为 1；核对官方检查结果和清理收据。**正式判分**：Terminal-Bench 用原 verifier；SlopCodeBench 以提交快照运行原断言，第二关同时保留旧断言并运行新增断言。可离线复验的提交按证据重判；活服务题单列，不把文件重判等同于服务重跑。两种模式均以程序断言出分，不使用 LLM 裁判。
- `PASS`（有效 1）、`AGENT_FAIL`（有效 0）、`PROVIDER_ERROR`（接口或协议异常）、`ENV_OR_GRADER_ERROR`（环境或评分不可用）、`BUDGET_STOPPED`（触发预算）。后三类为 `null`，不参与有效得分，也不能在 RSI 中充当 0 分。

## 已验证的 RSI 门禁

[受控驱动](harbor_bridge/rsi_live.py)在临时 Git Worktree 中只接受白名单策略字符串：最多 2 个文件、增删合计 80 行，经语法、导入和 41 项固定离线护栏后才能验收候选。正式提案与两臂共用请求前扣留的 US$0.50 钱包。只有目标有效分提升、护栏不降分、逐题费用不增加且无残留才快进 `rsi/candidate`；这是候选晋升，不是封存通过或部署。

- **59 项零 Token 回归**：越界和语法错误均在付费前拦截；合规补丁的晋升已用模拟评分验证。[本机回归日志](tmp/split-offline/pytest-rsi-frozen.log)
- **2026-11-26 真实 `REJECTED`**：`large-scale-text-editing` 两臂均在 24 次调用后停机、无有效分；`regex-log` 两臂均得 1。69 次请求均结算，冻结费率下共 US$0.150839460。临时 Worktree／容器／网络／卷残留均为 0，未创建候选或追加护栏。[本机正式收据](tmp/rsi/2026-11-26/trial-2279aa11a081/rsi-receipt.json)

## 零 Token 入口

在本仓库用 Python 3.12 和 [Windows 依赖锁](eval_harness/requirements.win.lock.txt)创建独立环境：

```powershell
& .\.venv\Scripts\python.exe -X utf8 -B -m pytest tests -q
& .\.venv\Scripts\python.exe -X utf8 -m eval_harness --help
& .\.venv\Scripts\python.exe -X utf8 -m harbor_bridge.rsi_live --help
```

运行参数与准入规则见 [评测运行手册](eval_harness/README.md)。当前真实 RSI 驱动仅支持固定的一对 `standard` 题；增量题的正式评分已运行过，但跨仓 RSI 尚未接入其双关交付。实模不默认开启。
