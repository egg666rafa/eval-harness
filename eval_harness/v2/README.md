# EvalHarness V2：离线结果对比与 Wiki 检索评测

本子包不进入首轮/RSI 的冻结源文件清单，不执行 runner，不读取模型凭据。各写出入口均要求一个**尚不存在**的输出目录；原始收据只读。以下命令从仓库根目录运行。

## 注册结果并对比

新实验在自己的运行目录产出本地 `summary.json`：

```json
{"score":{"scheduled":3,"valid":2,"passed":1},"cost_usd":null}
```

`valid` 不包含无效试次；为 0 时通过率和差值都是 `null`。`cost_usd` 是本次运行的记录值或估算值，未知时填 `null`，不是账单。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -X utf8 -B -m eval_harness.v2.result_manifest `
  --run-id relay-001 --provider-profile relay-gpt --billing-mode estimated_or_relay `
  --model solver:relay:gpt --dataset-id dev-suite-v1 --scoring-contract unified-v1 `
  --result-receipt .\tmp\relay-001\summary.json --out-dir .\tmp\relay-001-sidecar
& $py -X utf8 -B -m eval_harness.v2.compare `
  .\tmp\official-sidecar .\tmp\relay-001-sidecar --out-dir .\tmp\comparison-001
```

- `dataset_id`、`scoring_contract` 要标识**确切**的题集版本（推荐内容指纹）与判分/分母规则，而不是泛称“开发集”。只有这两个字段和 `provider_profile`、`billing_mode` 都相同，才相对组内第一个输入计算通过率百分点差值。不会累计跨组分数、分母或费用。
- 双模型用 `--provider-profile dual-planner-executor` 并分别传入 `--model planner:提供方:模型` 和 `--model executor:提供方:模型`。本版归 `estimated_or_relay`；不会因为其中一臂是官方就升级整轮。
- `strict_reported` 当前只验证单模型 `official-deepseek`。另传同一运行目录下的 `--route-receipt`（含官方 `route.base_url` 和 `route.model`）与 `--usage-receipt`（请求数组，含 `model_reported` 和 `usage.prompt_tokens` / `usage.completion_tokens`）。报告显示有回传的请求数和总请求数；存在未知请求时不展示总费用。
- V2 旁路清单记录本地文件绝对路径及 SHA-256；对比前重新验证指纹。移动收据后需重新注册。历史 `report.json` 或 `rsi-receipt.json` 可直接作为对比输入，`billing_mode` 缺失时标为 `unknown`，不用于差值。要将冻结首轮显式注册为已验证口径，指定 `--result-format round1-report` 并提供原始的运行与用量收据，原文件不会被改写。

## 离线检索

黄金集为 UTF-8 JSONL，每行给一种非空、无重复的相关目标：

```jsonl
{"query":"发布回滚","expected_files":["ops/deploy.md","ops/rollback.md"]}
{"query":"回滚前检查","expected_headings":[{"file_path":"ops/deploy.md","heading_path":"deploy > 回滚 > 前置检查"}]}
```

用本地检索器的绑定方法调用；例如，在已经初始化 `WikiIndex` 的本地 Python 进程中：

```python
from eval_harness.v2.recall import write_recall_report

report = write_recall_report(golden_path, index.search, new_output_dir)
```

`search(query, limit=5)` 须返回按排名排序的序列。每个 Chunk 是六字段映射或对象：`chunk_id`、`file_path`、`heading_path`、`line_range`（从 1 开始的闭区间）、`score`、`snippet`。文件路径按相对路径、区分大小写匹配，统一斜杠；标题比较完整面包屑和文件路径。重复目标不能重复得分，也不重排检索结果。Recall 为逐查询覆盖比例的宏平均，MRR 限于原始前五名。空结果计零，调用异常或契约错误会中止出报表。`recall.json` 含黄金集指纹、逐条目标命中排名和耗时；`recall.md` 为汇总，不存检索片段。

## 开发集试点：文件交付门禁

`file_delivery` 是独立零 Token 入口，不调用首轮、RSI 或固定 Worker，也不注册正式分数。它只读取明确指定、SHA-256 已核对的 `file-delivery-dev/v1` 文件；下例使用本仓新建的合成开发夹具。不要传入全池、封存目录或旧证据。哈希用于固定已审核的内容，不能把来源未知的数据自动变成开发集。

```powershell
$py = '.\.venv\Scripts\python.exe'
$runtime = ConvertTo-Json -InputObject @($env:EVAL_HARNESS_RUNTIME_PYTHON,'-X','utf8','-B','-m','agentharness.file_delivery_cli') -Compress
$out = 'tmp/file-delivery-dev-' + [guid]::NewGuid().ToString('N')
& $py -X utf8 -B -m eval_harness.v2.file_delivery `
  --bundle eval_harness/v2/fixtures/file_delivery_markdown_rank.json `
  --bundle-sha256 fef4110fd052dc5cb01be1c4872eac1741dc520c9214d9d36eb6cc911b33398e `
  --out-dir $out --runtime-command $runtime
```

先将 `EVAL_HARNESS_RUNTIME_PYTHON` 设为受信 Runtime 环境的 Python 可执行文件。配置的 Runtime 命令是受信任的宿主适配入口，不是 Agent 工具。它走独立 JSON 进程协议，不共享 Python 导入路径，也不读取模型配置。容器只收到候选 Python JSON CLI 和当前用例输入；预期答案与收据留在宿主。真实验证要求本地已安装并启动 Docker，且预先有 `python:3.12-slim` 镜像；不自动拉取、不回退到宿主执行候选代码。

- `patch`：先冻结变更清单，调用 `apply_patch` 按真实写集拦截，再对照交付 Diff；`audit`：只对显式提交的候选快照做交付 Diff。
- 收据分别保留 `PASS`、`FAIL`、`VIOLATION`、`ERROR`；后处理不会把这些状态算进 `compare` 或旧分母。EvalHarness 核验请求指纹、基线、清单指纹、Diff 和候选指纹的对应关系。隐藏用例只记录 ID 和通过状态，不记录输入、预期值或原始输出。
- 合成夹具涵盖合规、写前越界、候选篡改公开测试、仅过公开样例四种场景；清理证明缺失另用替身注入并必须拒绝 `PASS`。本试点不支持删除、多文件交付、活服务题或任意 Bash 写前审计。

另见 [Solo 离线开发试点](SOLO_DEV.md)：合成题校准、外部交付核验与评测端桥接。它不属于发布门快照。
