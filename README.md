# EvalHarness

Independent Harbor 0.25.0 evaluation. The active package lives at `eval_harness/`, the configured external-command boundary at `harbor_bridge/`, public test contracts at `contracts/`, and the independent regression suite at `tests/`. The evaluator must not add the sibling Runtime checkout to its Python import path. Runtime commands run out of process with an explicitly selected workspace and executable.

Install `eval_harness/requirements.win.lock.txt` into a dedicated Python 3.12 virtual environment. Run from this repository:

```powershell
& .\.venv\Scripts\python.exe -X utf8 -B -m pytest tests -q
& .\.venv\Scripts\python.exe -X utf8 -m eval_harness --help
```

See `eval_harness/README.md` for the frozen development-only EvalHarness contract. `legacy/` is a local archival relocation of earlier scripts and mixed Runtime/eval tests. It is excluded from execution and the new Git baseline; those scripts still describe the former monorepo. Old result directories are not rewritten or mounted during a new run. Never use an old full-pool entrypoint for a development-only evaluation.
