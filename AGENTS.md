# EvalHarness 协作边界

## 目录与职责

- 先读根目录 `README.md`；首轮运行契约见 `eval_harness/README.md`，V2 用法见 `eval_harness/v2/README.md`。
- `eval_harness/` 顶层是冻结首轮运行与评分面：`round1.py` 调度与准入，`reference_agent.py` 路由与计量，`grading.py` / `scb.py` 判分，`report.py` 生成首轮报告。`fixtures/` 是试点夹具。
- `harbor_bridge/` 是 Runtime 子进程适配和 RSI 门禁；`contracts/` 存放评测契约与护栏，`tests/` 存放独立零 Token 回归，`docs/` 存放说明。`tmp/`、`legacy/` 中已有的运行收据、旧分和归档只读；新增证据写入 `tmp/` 下的新目录。
- `eval_harness/v2/` 是独立、显式启用的离线子包，负责旁路结果清单、多路由对比和 Wiki 检索评测。不接入首轮或 RSI 运行器，不回写旧收据，不改旧分母或费率；不同路由和计费口径只并排、不混算。
- **跨仓红线**：本仓代码和测试不得导入 `AgentHarnessRuntime` 源码，不通过 `sys.path`、`PYTHONPATH` 或文件加载绕过。被测 Runtime 经独立子进程 CLI / JSONL 接入；ATIF 是留证格式，不是调用协议。检索评测接收调用方传入的本地检索函数，仓内测试使用合成夹具。

## 冻结与零 Token 验证

- 不改冻结分支、题集、评分器、镜像、预算、既有成绩或锁定脚本。锁定入口包括 `stage_eval_harness_low_round.py`、`run_eval_harness_admit_then_live.ps1`、`run_eval_harness_low_isolated.ps1` 和 `eval_harness/run_isolated.sh`。新增离线能力放在 `eval_harness/v2/`，不要修改旧入口来接入。
- 首轮准入、实跑和 RSI 准入核对 `eval_harness/*.py` **顶层**的「文件名 → SHA-256」映射。顶层文件新增、删除、重命名或改字节都算漂移；V2 子目录不在此范围内。不为通过检查而放宽哈希校验、更新冻结收据或重拍指纹。
- 变更前后核对顶层文件名集合及每个文件的 SHA-256；汇报作用域、文件数和比对结果。发现非预期漂移时停止验收，报告差异，不覆盖现有改动。
- 在仓库根目录执行标准零 Token 全量回归：

  ```powershell
  .\.venv\Scripts\python.exe -X utf8 -B -m pytest tests -q -p no:cacheprovider
  ```

- 本仓开发与验收绝不调用付费模型，不读或挂载模型凭据，不启动付费 live / RSI；使用合成数据、协议替身与本地收据。历史实模收据可只读核对，不续跑或重判。

## 默认工作流

- 有可独立执行且文件写集互不重叠的任务时，默认开启子 Agent 并行处理；先明确各自可改的文件，主代理负责集成与验收。单文件或强耦合改动由主代理直接完成。
- 修改代码后，主代理自动运行上面的全量回归并校验冻结指纹。汇报实际通过、失败或跳过情况，以及模型请求数和指纹比对结果；只改文档时做文档与冻结边界检查即可。
