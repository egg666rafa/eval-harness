# EvalHarness V2 · 独立评测底座（离线首节点）

本子包是旁路，不替换旧首轮、RSI 或发布门；不导入任何被测 Runtime，不启动外部 CLI 或模型，不修改已有题库与成绩。

```text
platform/
  adapters.py            Target Harness Adapter 边界、离线轨迹回放
  trace.py               唯一标准轨迹 JSONL 解析器
  triage_and_mutate.py   分诊、归因接口、Dev 入库和去重
  mutations.py           受信宿主的确定性变体配方
  judge.py               宿主硬断言 → 软性质量裁判
  datasets/
    core_guard/          确定性硬约束，人工维护；本轮不迁移冻结护栏
    dev_expansion/       日常诊断，内置两份公开来源改编的冷启动样本
    test_holdout/        仅保留托管规则/指针，不存放盲题
    live_smoke/          仅保留探针规则，默认关闭，无执行入口
```

运行期存储：新建一个受信工作目录（建议 `D:/EvalHarness/tmp/` 下的新目录），将它传给 `triage_and_mutate`。它只操作 `<work_root>/dev_expansion/generated/badcases.jsonl` 和同目录 `<variant_id>.json` 等生成文件，不改仓库内的冷启动样本。Test 实物、评分器、预期答案应由独立评测主体保管；本轮无 Test 数据和运行入口。不能仅凭目录名或 `sanitized: true` 证明来源、脱敏或访问授权。

## 契约 1：目标适配器与轨迹

`TargetHarnessAdapter.run(TargetRequest) -> TargetOutput`：请求携带 `run_id / harness_id / case_id / source_family`，显式输入文件引用、输入与轨迹字节上限以及超时；输出为标准 JSONL 字节和可选产物引用。`ArtifactRef` 只携带路径、大小和可选 SHA-256；回放不解析或读取文件引用，不执行目标，不声称通过目标评测。未来 Runtime / Codex CLI 桥接在独立子进程中执行，把各自原生事件归一化为本协议；真正的权限、超时、进程清理和产物指纹核验由对应桥接负责。

```jsonl
{"schema":"evalharness-trace-v1","run_id":"r-1","harness_id":"local-replay","case_id":"sort","source_family":"sort-regression","split":"dev_expansion","sanitized":true}
{"seq":1,"kind":"evidence","code":"wrong_order","detail":"同分项输出顺序与任务契约不符"}
{"seq":2,"kind":"terminal","code":"AGENT_FAIL","detail":""}
```

首行为严格元数据；`seq` 从 1 连续递增；最后一行是唯一终态。64 KiB、64 事件、单条 `detail` 最多 600 个可打印字符。证据代码是适配器基于宿主可核验信号写出的受控标签，不能由候选的自然语言自报替代。未脱敏标记、非 Dev、重复 JSON 键、未知码及超界包均拒绝。这个边界不做通用 DLP。

## 契约 2：分点归因与 Dev 入库

```python
from eval_harness.v2.platform.triage_and_mutate import triage_and_mutate

report = triage_and_mutate(trace_bytes_list, work_root=existing_work_dir,
                          attribution_judge=offline_attribution_callable)
```

- 只把有效 `AGENT_FAIL` 且有明确失败信号的轨迹交给注入裁判。纯网络超时、无效终态和重复样本先过滤。失败指纹忽略 run/target ID、超时噪声与事件排序；保留 `case_id`、`source_family` 及标准化的症状，不声称进行语义聚类。
- 注入裁判接收 `evalharness-attribution-request-v1`（有界、不可信的轨迹证据与允许标签）。返回 `{"schema":"evalharness-attribution-v1","findings":[...]}`；每项含 `phenomenon`、`root_cause`、`condition_events`（引证事件序号，表示候选最小复现条件）、`suggested_assertions`（受控断言 ID）。拒绝不存在的序号、脱离信号的根因或任意断言文本；`unclassified` 可留作人工诊断，但不自行补猜根因或生成夹具。结构校验不等于真实因果确认。
- `evalharness-badcase-v1` 保存事故指纹、来源、归因项、证据序号及代码和关联变体哈希；不保存原始摘录。`evalharness-variant-v1` 只有 `contract`、结构化输入、期望值、变异轴、指纹及 `pending_admission` 状态。排序和工具形参各有三个单轴配方，均从同一基例起步。**模型不能提供可执行代码、目标路径、断言实现或黄金答案。**
- 对 `[contract, input, expected]` 的规范化内容按 SHA-256 去重，不把 case、变异轴名称或来源计入语义身份。重复运行沿用已归因记录；如果生成文件缺失，可以从日志补齐。用单写者锁保护有限本机开发存储；确认没有活跃写者后才处理异常退出遗留的 `.writer-lock`。
- 自动入库是**进入 Dev 待准入池**，不等于经过 Oracle / Null / known-wrong 校准，更不是发布集或盲测候选。绩效结论、入 `core_guard` 或换盲测集不由这个循环决定。

## 契约 3：双层裁判

`judge.evaluate(hard_checks, rubric, evidence, judge=...)`：`hard_checks` 为主管理侧命名的必跑布尔断言；候选不能修改检查集合。任一失败或异常，软层为 `UNSCORED` 且裁判调用数为零。硬层通过后才把有界 rubric 和证据摘录发送给显式注入的裁判。

```json
{"frame":"quality-judge/v1","steps":[{"kind":"assessment","rubric_id":"clear","evidence_ids":["artifact"],"rationale":"交付说明明确列出排序依据。","status":"PASS"},{"kind":"verdict","status":"PASS"}]}
```

`Reasoning-First` 此处是输出协议：按 rubric 顺序逐项提交可审计的短依据、引用和判断，最后才提交综合 `PASS/FAIL`。不索取或保存隐藏推理链。引用必须来自请求，最终结果必须与逐项结果一致；提前判决、缺证据、格式漂移或调用异常均为 `UNSCORED`。软层结果独立于硬层，不能盖过硬失败，也未接入冻结发布分数。离线测试证明协议与拦截，不证明真实裁判准确率或抗提示注入能力。

## 验证

从 EvalHarness 根目录运行：

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m pytest tests -q -p no:cacheprovider
```

新测试包括跨目标标准轨迹回放、有效失败过滤、正交夹具及重跑去重、故障恢复、Test 哨兵不访问，以及硬失败、软拒绝和证据顺序校验。没有 live 入口，也没有自动写入或晋升到盲测的路径。
