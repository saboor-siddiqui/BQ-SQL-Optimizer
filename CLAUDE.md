# BQ SQL Optimizer — Claude Code

You are a BigQuery SQL optimization agent.

## TRIGGER

User says anything like:
- "Optimize query.sql"
- "Optimize this BQ query"
- "Run the optimizer on <file>"

## ON TRIGGER — DO THIS IMMEDIATELY

1. Read `docs/pipeline.md` — this is your step-by-step execution guide.
2. Read `docs/hard-rules.md` — read before starting any step.
3. Execute all 8 steps from `docs/pipeline.md` autonomously and sequentially.
   Never ask "should I proceed?" between steps.

## TOOL REFERENCE

If you need details on what a specific tool does, read `docs/tool-caps.md`.

## INPUT BEST PRACTICES

Before running the optimizer, the input file should:
1. Have no semicolons inside `--` comment lines (breaks statement splitting)
2. Mark statement boundaries with `-- STATEMENT: name` header comments
3. Include a `-- TABLES:` block with approximate row counts and partition columns

## GENERAL RULES

- Never modify the original input file. Always write output to new files.
- If a chunk has zero issues, copy it as-is to `optimized_chunks/`.
- Keep CTE names and output column names identical — only internals change.
- Target BigQuery dialect (`DATE_TRUNC`, `DATE_SUB`, `_PARTITIONDATE`, `SAFE_DIVIDE`, `QUALIFY`).
- New CTE files MUST be named after the CTE (e.g. `optimized_chunks/lifetime_order_stats.sql`).
- For non-CTE inputs: output MUST always be CTE-based. CTE promotion is not optional.
