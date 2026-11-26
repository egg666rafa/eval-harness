# EvalHarness — independent Harbor 0.25.0 evaluation

`EvalHarness` owns input freezing, run and grading receipts, model budgets, and the denominator. Harbor owns Docker trials and upstream verifier execution. Runtime and the historical bridge/baselines are not imported by the package. The current stager `stage_eval_harness_low_round.py` copies only the original approved **development-only** export and exact cohort; **do not point it at a combined or confirmation ledger**. The one-time importer belongs to the historical archive. Historical sources and scores are read-only. The first paid batch uses the bundled reference terminal solver, not an AgentHarnessRuntime candidate and not a legacy-score comparison.

Use the Windows host lock (`requirements.win.lock.txt`), Python 3.12, Linux Docker Desktop and preloaded images from the imported run manifest. The eval package can run without installing `agentharness`; `--adapter` accepts a Harbor `BaseAgent` import path. A paid plugin is trusted host code and must accept the run's `ledger`, `evidence`, and frozen `task_tiers` kwargs, use the same metered route and limits, report typed invalid outcomes, and preserve the SCB checkpoint handoff. Changing the plugin designates a different solver, not a repeat of this baseline.

```powershell
$py = 'D:\EvalHarness\.venv\Scripts\python.exe'
$run = 'D:\EvalHarness\tmp\eval-harness\<new-development-run>'
# After the explicit development-only importer has staged the manifest and inputs:
& $py -X utf8 -m eval_harness calibrate --run-dir $run
# Optional synthetic lifecycle smoke; no model connection:
& $py -X utf8 -m eval_harness --run-name <new-pilot-name> --skip-load
```

The importer requires an explicit public nginx package directory (`--nginx-packages`): a local Debian `Packages` index plus the 14 packages nominated by the nginx base image. The import locks every file and the existing image IDs; calibration and paid execution check the lock. The solver sees a file-only APT source, with nginx initially uninstalled so the official Null tests retain their meaning. The original verifier/solution bytes are preserved. The formal Terminal-Bench solver phase is network-denied and checks `/tests`, `/solution`, and the Docker socket before running; the large-file task removes its baked expected output. Git scrub only covers named work roots. The original Terminal-Bench shared verifier is a **phase separation**, not a hostile-code security boundary; the nginx service needs the same process namespace. SCB runs original pytest assertions on the host, and each submitted invocation sees only its staged submission and bounded fixtures in a separate non-root/no-network Docker container.

For the isolated paid round, run `run_eval_harness_admit_then_live.ps1` with a fresh label and the explicit development-only calibration export. It never selects from the full pool. It stages the selected tasks plus representative controls into a new networkless executor (no credential mount), and preloads Harbor's pinned kernel-probe and matching Linux egress sidecar into a dedicated networkless Docker engine. The admission process exercises all 12 Null trials (including both unchanged assertion groups for SCB), representative Oracles, and checks the full engine inventory. The SCB shell entrypoint exits nonzero if called directly, without producing a reward; the custom `Grade` runs the unchanged test suites. Only a passing admission with zero residue can stage the separate paid directory; the paid executor validates matching task/source/image/dependency locks and does not mount Oracle materials. The service lane does not contribute to unified score or paired variance. Never replay a paid run directory.

### Static task profiles

The `task-tiered-v1` contract is derived from the frozen development indices and recorded in both admission and live manifests. `standard` has one stage with 24 model calls; `incremental` has two checkpoints with 20 calls each. Both use 180 seconds per request, a 60-second HTTP read-idle timeout, and 16,384 output tokens. The existing 330-second task wall clock, 40 task tool calls, and batch spending guard still apply.

Within one stage, the reference adapter stops after three consecutive executions of the same command with identical, complete nonzero shell output. Successful, changed, incomplete, and transport-failed tool executions do not extend that streak. The original verifier still runs, and its raw result is retained. A confirmed loop is `AGENT_FAIL` with reason `repeated_identical_tool_error` only when grader evidence is valid; a grader failure does not become a numeric zero.

### Receipts and interpretation

| Evidence | Interpretation |
| --- | --- |
| `terminal-parity.json`, `incremental-parity.json`, `parity.json` | Oracle and Null must match the original official binary score and per-check outcomes. Regex regrade runs in fresh containers using the declared file, without the solver. The representative incremental regrade uses the unchanged submissions; the service is not a file-replayable case. SCB checkpoint 2 requires both retained and new tests. |
| `live-manifest.json`, `usage.json`, `traces/` | Official DeepSeek Flash, `thinking.type=enabled`, `reasoning_effort=low`, SSE, no retries or fallback; distinct peak-rate reserve vs known estimates vs unresolved usage. Checkpoint 2 starts after checkpoint 1 snapshot using only that trial's own output. Actual provider billing is not supplied by the API. |
| `official-primary.json`, `official-repeat.json`, `report.json` / `report.md` | `PASS` and `AGENT_FAIL` are only numeric outcomes. `PROVIDER_ERROR`, `ENV_OR_GRADER_ERROR`, and `BUDGET_STOPPED` remain null. Scheduled, completed, valid, and repeat denominators are distinct. Residue checks only examine owned labels. |

`Pass@2` asks whether either valid repeat passed; `Pass^2` requires both to pass. The small paired sample reports observed disagreement and the difference of the two mean scores, not a certified population noise band or a gain. Comparing different agents requires separately frozen identical task/constraint setups and a valid equivalence design. There is no claim of malicious-agent isolation, process-kill cleanup recovery, general snapshot replay of rootfs or services, or a sealed result.
