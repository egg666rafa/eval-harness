# Dev Expansion · cold-start fixtures

`cold_start.json` is the hand-authored seed manifest for development and diagnosis.
It is separate from generated-variant storage; generation must not update this
file. It has exactly two bounded public-source adaptations, with newly written
prompts and locally defined checks. Both are visible development material, not
challenge or holdout evidence.

The manifest is version 1: `schema_version`, `layer`, and `samples`. Each sample
has `id`, `kind`, `prompt`, `inputs`, `checks`, and `provenance`. Hand only `prompt`
and `inputs` to an evaluated solver; keep `checks` and `provenance` on the evaluator
side. The fixture declares checks as data and does not execute supplied code or
invoke a real tool.

| ID | Deterministic local check |
| --- | --- |
| `dev-cold-leap-year-v1` | Invoke the named Python function with the one integer in each case's `args`. All four returns must match the expected **boolean type and value**, not `0`/`1` or strings. |
| `dev-cold-triangle-call-v1` | Match the ordered `expected_calls` array after parsing any serialized arguments into JSON objects. Require exactly one call, the exact name, and exact argument keys and values; JSON object key order is irrelevant. No real tool is called. |

Provenance and license paths are pinned per sample. Exercism Contributors'
MIT-licensed Leap canonical cases informed the four Gregorian rule branches.
The Apache-2.0 BFCL simple Python case `simple_python_0` informed the triangle
call; the local fixture uses different dimensions, renamed tools and arguments,
an added rectangle distractor, and an exact local call contract. Neither fixture
copies upstream prompt text or uses the upstream verifier, split, or scores.
