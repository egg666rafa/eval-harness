# SQLite migration — AgentHarness local development addendum v1

This is part of the **local clarified task only**. It does not change the original upstream task, scorer, or any recorded result.

**AC-01 — `transform_data` target columns must already exist.** To populate a new column, declare an explicit `add_column` before its `transform_data` operation in the same migration. If a transformation targets a column that does not exist at that step, exit with code `1` and leave the pre-migration table schema and data unchanged. This local clause supersedes the column-creation wording in checkpoint 2.

**AC-02 — `transform_data` success events use an exact JSON Lines schema.** For an invocation containing one successful `transform_data` operation, stdout contains exactly two JSON objects, in this order:

1. `{"event":"operation_applied","type":"transform_data","table":<table name>,"version":<migration version>}`
2. `{"event":"migration_complete","version":<migration version>,"operations_count":1}`

Do not add `column`, `columns`, or any other keys to these objects. Object key order and insignificant serialization whitespace do not matter. Diagnostics go to stderr.
