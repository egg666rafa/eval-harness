# EvalHarness

Independent Harbor 0.25.0 evaluation. The active package lives at `eval_harness/`, the configured external-command boundary at `harbor_bridge/`, public test contracts at `contracts/`, and the independent regression suite at `tests/`. The evaluator must not add the sibling Runtime checkout to its Python import path. Runtime commands run out of process with an explicitly selected workspace and executable.

Install `eval_harness/requirements.win.lock.txt` into a dedicated Python 3.12 virtual environment. Run from this repository:

```powershell
& .\.venv\Scripts\python.exe -X utf8 -B -m pytest tests -q
& .\.venv\Scripts\python.exe -X utf8 -m eval_harness --help
```

See `eval_harness/README.md` for the frozen development-only EvalHarness contract. `legacy/` is a local archival relocation of earlier scripts and mixed Runtime/eval tests. It is excluded from execution and the new Git baseline; those scripts still describe the former monorepo. Old result directories are not rewritten or mounted during a new run. Never use an old full-pool entrypoint for a development-only evaluation.
## Controlled Runtime RSI (development-only)

`eval_harness.rsi_runner` owns the Git, AST, and zero-token checks. The cross-repository driver is `harbor_bridge.rsi_live`. It invokes Runtime's `agentharness.benchmark_worker` in a subprocess; the evaluator interpreter never imports that package. The worker speaks JSONL over stdio and has no API transport. Its terminal requests can reach only the current Harbor task. The nested daemon does not mount Runtime source, the model credential, the wallet, or a historical/full-pool checkout.

The initial Runtime `main` freeze remains unchanged. The explicitly pinned `rsi/benchmark-base` is its one-file child adding the external worker and the benchmark-only policy string. Both experimental arms use that worker. The proposer can replace only `BENCHMARK_POLICY` as literal text. Staged inputs and verifier stay the same. The only paid cases are `large-scale-text-editing` and the already-admitted `regex-log` guard. The earlier reference solver scores are not a Runtime control arm.

The driver first requires a matching admission (`12` Nulls, `3` Oracles, zero residue), then requires a no-credential fixture covering both subprocess arms, terminal round-trip and official verification. A real attempt also runs the fixed 41 offline guards before proposal dispatch and again after patch admission. The shared durable wallet reserves before each official request at peak prices, across proposal and both arms, and never returns a hold on incomplete usage. Both arms are sequential, no retries, with `task-tiered-v1`, `deepseek-flash` low thinking/SSE and the US$0.50 night limit. Two fresh, valid grades per arm, a target gain, no guard score regression, no per-case cost increase, and zero owned residue are required for promotion. A non-numeric outcome is never compared as zero. Only a real promotion appends the target to `contracts/rsi-dynamic-guards.json`.

Run `python -X utf8 -m harbor_bridge.rsi_live --help` from the independent evaluator environment for the explicitly pinned arguments. Default execution is a zero-token fixture. A real attempt requires explicit `--allow-paid`, the matching fixture receipt, and the private credential **path**, not a credential value. Keep fixtures, budgets, diagnostics and receipts under the ignored `tmp/` tree.
