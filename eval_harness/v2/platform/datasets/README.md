# V2 platform dataset layers

These directories describe separate evaluation uses, not a single task pool.
Nothing here is auto-discovered by the frozen round-one/RSI entry points. Do not
recursively load this tree to assemble a run.

| Layer | Role | Contents in this checkout |
| --- | --- | --- |
| [core_guard](core_guard/README.md) | Fixed regression checks for accepted capabilities | Enrollment policy |
| [dev_expansion](dev_expansion/README.md) | Development and failure diagnosis | Two public-source-adapted fixtures |
| [test_holdout](test_holdout/README.md) | Independent comparison of frozen candidates | Unbound pointer only |
| [live_smoke](live_smoke/README.md) | Final, separately authorized live confirmation | Dormant policy only |

Public Dev samples, their variants, and any guard promoted from them are not
independent holdout evidence. None of these layers alters a frozen denominator
or confers permission to call a model.
