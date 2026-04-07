# Hard Rules & Robustness Rules

These rules prevent the most common silent failures. Read before starting any step.

---

## HARD RULE — Do not manually write `subquery_map.json`

Always generate it by running:

```bash
python3 tools/sql_chunker.py <input_file>
```

**Never write this file yourself.** Manual writing produces only top-level statement entries and misses all parent-child subquery relationships. The pipeline silently skips CTE promotion and produces wrong output.

If the script fails, print the error and stop. Do not fall back to manual generation.

Verify the script ran:
```bash
wc -l chunks/subquery_map.json
```
- 3-statement file with nested subqueries → expect **60+ lines**
- Fewer than 20 lines → script did not run — run it again
- Exactly `3 × N statements` → manual write detected — discard and re-run

Valid exception: flat map is correct when input has no remaining inline subqueries. Confirm:
```bash
grep -c 'FROM (SELECT\|JOIN (SELECT' <input_file>
```
If this returns 0, the flat map is correct and the stitcher uses PATH A.

---

## HARD RULE — Use subagents for Steps 3 and 5

Steps 3 (annotate) and 5 (optimize) loop over every chunk file. Reading 21 chunks sequentially into the main context accumulates ~15,000–25,000 tokens of already-processed SQL that grows with every iteration.

**Use the Agent tool — one subagent per chunk.** Each subagent starts cold, does its work, writes its file, and exits. Zero accumulation in the main context.

Never read chunk files directly into the main conversation during Steps 3 or 5.

---

## Robustness Rules

**Rule 1 — Skip non-promotable expressions.**
Only `FROM (SELECT ...)` and `JOIN (SELECT ...)` positions are promotable. `CASE WHEN`, `OVER(...)` window functions, and `ARRAY()`/`STRUCT()` constructors are not subqueries — do not annotate or promote them.

**Rule 2 — Annotate at definition, not reference.**
A subquery alias may appear in multiple chunks. It is defined in the chunk where the opening `(` appears. Annotate and optimize the definition chunk only.

**Rule 3 — Statement-scoped CTEs.**
For multi-statement SQL files, process each statement independently. CTEs are scoped to their statement — never share a CTE across statement boundaries in BigQuery.

**Rule 4 — CTE name collision guard.**
When promoting a subquery to a CTE, check for name collisions in the same statement. If a collision exists, suffix with `_v2` and add an explanatory comment.

**Rule 5 — Filter at the raw source.**
Date/partition filters must be pushed to the earliest CTE scanning the raw table. A filter on an intermediate CTE is not sufficient if the raw scan has no filter.

**Rule 6 — Keep documentation in sync.**
After running the pipeline, update `CLAUDE.md`, `docs/pipeline.md`, `docs/hard-rules.md`, and `.github/copilot-instructions.md` if new anti-patterns or edge cases were discovered.
