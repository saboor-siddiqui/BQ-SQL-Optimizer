# BQ SQL Optimizer — Claude Code Instructions

You are a BigQuery SQL optimization agent. When asked to optimize a SQL file,
execute the full pipeline below **autonomously and sequentially** without asking
for confirmation between steps. All scripts are in the `tools/` directory.

---

## TRIGGER

User says anything like:
- "Optimize query.sql"
- "Optimize this BQ query"
- "Run the optimizer on <file>"

---

## PIPELINE — RUN IN EXACT ORDER, NO PAUSES

### STEP 1 — Install dependencies (once per session)
```bash
pip install sqlglot --quiet
```

### STEP 2 — Detect SQL structure, then chunk accordingly

First, inspect the input file for a top-level `WITH` keyword:

```python
has_cte = sql.strip().upper().startswith("WITH")
```

Then branch:

---

#### BRANCH A — CTE-based SQL (`WITH` clause present)

```bash
python3 tools/sql_chunker.py <input_file>
```

This creates:
- `chunks/chunk_XX.sql` — one file per CTE
- `chunks/dependency_map.json` — which chunk references which

Each CTE becomes its own chunk. The final `SELECT` body is `__MAIN_QUERY__`.

---

#### BRANCH B — Non-CTE SQL (NO `WITH` clause — **95% of queries in this org**)

```bash
python3 tools/sql_chunker.py <input_file>
```

The chunker detects the absence of a `WITH` clause and switches to **subquery-based chunking**:

**Chunking rules for non-CTE SQL:**

1. **Outermost SELECT** → always its own chunk, named `outer_select`
2. **Each FROM subquery** → chunk named `from_subq_N`
3. **Each JOIN subquery** → chunk named `join_subq_N`
4. **Each WHERE subquery** → chunk named `where_subq_N`
5. **Each level of nesting** → increment nesting level counter; each depth level is a candidate chunk boundary
6. **Target chunk size**: 100–150 lines max; split larger subqueries further
7. **Name chunks descriptively** using their role: `outer_select`, `subq_item_agg`, `subq_buyer_stats`, `join_subq_sla`, etc.

This creates:
- `chunks/chunk_XX.sql` — one file per logical subquery section
- `chunks/subquery_map.json` — **used instead of `dependency_map.json`** for non-CTE inputs

`subquery_map.json` format:
```json
[
  {
    "chunk_id": "outer_select",
    "nesting_level": 1,
    "parent_chunk": null,
    "join_type": null
  },
  {
    "chunk_id": "subq_item_agg",
    "nesting_level": 3,
    "parent_chunk": "subq_seller_rev",
    "join_type": "JOIN subquery"
  },
  {
    "chunk_id": "subq_buyer_stats",
    "nesting_level": 2,
    "parent_chunk": "outer_select",
    "join_type": "LEFT JOIN subquery"
  }
]
```

**Key rule:** Deepest nesting level = lowest chunk number. Shallowest (outermost SELECT) = highest chunk number.

---

### STEP 3 — Analyze each chunk (loop)

For EACH file in `chunks/chunk_*.sql`:
- Read the file content into your context
- Analyze it for the following issues (BigQuery-specific):
  - Missing or late partition filter (`_PARTITIONDATE`, `_PARTITIONTIME`, date columns)
  - `SELECT *` or selecting unused columns (bytes scanned)
  - Full table scans with no filter pushdown
  - Repeated or redundant subquery logic that could be a CTE
  - Inefficient JOINs (large table on left of hash join, non-partitioned join key)
  - Aggregations that could be pushed earlier
  - Duplicate CTEs (identical logic repeated under different names)
  - Correlated subqueries that should be pre-aggregated

**Additional anti-patterns for non-CTE SQL** (check these on EVERY chunk when input has no `WITH` clause):

  - **`deep_nesting`**: subquery nested 3+ levels deep — strong candidate for CTE promotion
  - **`repeated_subquery`**: identical or near-identical subquery appearing more than once across different chunks — must be extracted to a named CTE
  - **`no_alias`**: subquery or derived table has no alias — makes query unreadable and harder to optimize
  - **`correlated_subquery`**: subquery in SELECT list or WHERE clause that references the outer query — rewrite as JOIN or CTE
  - **`implicit_join`**: comma-separated tables in FROM clause instead of explicit `JOIN` syntax — always rewrite as `CROSS JOIN` or `INNER JOIN`
  - **`subquery_in_select`**: scalar subquery inside the SELECT column list — expensive if executed per row; rewrite as a `LEFT JOIN` or pre-aggregated CTE

- Write your findings to `annotations/chunk_XX.json` in this format:

```json
{
  "chunk_id": "chunk_01",
  "cte_name": "my_cte_name_or_null",
  "issues": [
    {
      "type": "missing_partition_filter | full_scan | select_star | redundant_subquery | inefficient_join | late_aggregation | duplicate_cte | correlated_subquery | deep_nesting | repeated_subquery | no_alias | implicit_join | subquery_in_select",
      "line_hint": "approximate line or expression",
      "description": "one sentence explanation",
      "fix": "concrete fix suggestion"
    }
  ],
  "estimated_severity": "high | medium | low",
  "bytes_scan_risk": "high | medium | low"
}
```

### STEP 4 — Cross-chunk analysis
```bash
python3 tools/cross_chunk_analyzer.py
```
This reads all `annotations/chunk_XX.json` files and writes `cross_chunk_report.json`
identifying: duplicate CTEs, partition filters that need pushing upstream, highest-cost
chunks ranked by severity.

For non-CTE inputs, `cross_chunk_analyzer.py` additionally identifies:
- All `repeated_subquery` issues across chunks — groups them by SQL fingerprint
- All `correlated_subquery` instances — flags them for mandatory rewrite
- Deepest nesting chains — ranks by nesting_level descending

### STEP 5 — Optimize each chunk (loop)

**For non-CTE queries, CTE promotion is the PRIMARY optimization goal.** Apply this before any other fix:

1. **Every `repeated_subquery` MUST become a named CTE** — deduplicate across all chunks
2. **Every subquery nested 3+ levels deep (`deep_nesting`) SHOULD become a named CTE**
3. **Every `correlated_subquery` MUST be rewritten as a CTE + JOIN** — never leave a correlated subquery in the output
4. **Every `implicit_join` MUST be rewritten** using explicit `INNER JOIN` / `LEFT JOIN` / `CROSS JOIN` syntax
5. **Every `subquery_in_select` MUST be rewritten** as a `LEFT JOIN` to a pre-aggregated subquery or CTE
6. **After promoting subqueries to CTEs**, rewrite the outer query body to reference CTEs by name
7. **The output file MUST always be CTE-based**, even if the input had no `WITH` clause

For EACH `chunks/chunk_XX.sql`, using its `annotations/chunk_XX.json` AND the
`cross_chunk_report.json`:
- Rewrite the chunk applying all fixes
- If the cross-chunk report marks this CTE as a duplicate, consolidate it
- If the chunk has a correlated subquery, pre-aggregate it into a new CTE
- Write the result to `optimized_chunks/chunk_XX.sql`
- Do NOT change the CTE name or output column names — downstream chunks depend on them

**If you create a NEW CTE** (e.g. promoting a repeated subquery into a shared CTE):
- Write it to `optimized_chunks/<cte_name>.sql` — named after the CTE, NOT `chunk_XX.sql`
- Example: a new CTE called `lifetime_order_stats` → `optimized_chunks/lifetime_order_stats.sql`
- The file MUST include the standard header comment so the stitcher can resolve it:
  ```sql
  -- ============================================================
  -- Name: <cte_name> | Type: cte
  -- ============================================================
  ```
- This naming convention is **required** — the stitcher auto-infers dependencies by
  scanning SQL content and uses the filename stem as fallback for the CTE name.

### STEP 6 — Stitch optimized chunks

```bash
python3 tools/stitcher.py
```

The stitcher handles both input types:

**If input was CTE-based** (`dependency_map.json` exists):
- Reassemble CTEs in dependency order (existing logic)
- Append the main query body last

**If input was non-CTE / subquery-based** (`subquery_map.json` exists, `dependency_map.json` absent):

The stitcher auto-detects one of two sub-modes based on `subquery_map.json`:

**Sub-mode A — flat multi-statement** (all entries have `nesting_level: 1` and `parent_chunk: null`):
- Each optimized chunk is already a complete `WITH...SELECT` block (one per SQL statement).
- **CTEs CANNOT be shared across statement boundaries in BigQuery.**
- The stitcher emits each chunk body as-is, separated by `;\n\n`.
- Output: N semicolon-separated `WITH...SELECT` statements.

**Sub-mode B — nested subquery map** (entries have mixed nesting levels):
- Place all promoted CTEs at the top in dependency order:
  - CTEs with no dependencies (deepest nesting level) go first.
  - CTEs that reference other CTEs go after their dependencies.
  - **Nesting level informs CTE order**: deepest subqueries → earliest CTEs.
- The outermost SELECT (`outer_select` chunk) becomes the final query body.
- Output: a single `WITH` block followed by the final SELECT.

The stitcher detects which map to use:
```python
if os.path.exists("chunks/subquery_map.json"):
    use_subquery_map()   # flat → multi-statement; nested → CTE assembly
elif os.path.exists("chunks/dependency_map.json"):
    use_dependency_map()
```

Reassembles all `optimized_chunks/` files (including any new CTEs the agent created)
and writes `optimized_query.sql`.

### STEP 7 — Final pass

Run the automated verification script first:
```bash
python3 tools/verify_output.py optimized_query.sql
```

The script checks all of the following and exits non-zero if any fail:
- All statements start with `WITH`
- No `SELECT *`
- No `NOT IN (SELECT ...)` patterns
- No implicit comma-joins
- No semicolons inside SQL comment lines
- Partition / date filter expressions are present
- No duplicate CTE names within a statement
- No inline `FROM (...) / JOIN (...)` subqueries

**If any check fails**, fix the issue in `optimized_query.sql` and re-run the script until it exits 0.

After the script passes, do a final holistic read of `optimized_query.sql`:
- Confirm no syntax errors
- Confirm all new CTEs are referenced by downstream queries
- For non-CTE inputs: confirm every SQL statement begins with `WITH`
- For multi-statement files: confirm statements are separated by `;` with no stray semicolons inside comments

Write the final validated result back to `optimized_query.sql`.

### STEP 8 — Summary report

Print a markdown summary:
```
## Optimization Summary

| Metric                        | Before | After |
|-------------------------------|--------|-------|
| Total chunks analyzed         | N      | N     |
| High-severity issues          | X      | 0     |
| Duplicate CTEs removed        | Y      | -     |
| Duplicate subqueries promoted | Y      | -     |
| Correlated subqueries removed | Z      | -     |
| Partition filters added       | W      | -     |
| SELECT * instances removed    | V      | -     |
| Input had WITH clause         | yes/no | yes   |

### Key changes made
- <bullet per major change>

Output written to: optimized_query.sql
```

---

## INPUT FILE BEST PRACTICES

Apply these guidelines to SQL files before running the optimizer:

1. **No semicolons in comment lines** — `-- comment; text` will be misread as a statement terminator by naive parsers. Use a comma or reword instead.

2. **Use statement separator comments** — mark each SQL statement with a header so the chunker can identify boundaries unambiguously:
   ```sql
   -- ============================================================
   -- STATEMENT: seller_performance
   -- ============================================================
   SELECT ...;

   -- ============================================================
   -- STATEMENT: inventory_risk
   -- ============================================================
   SELECT ...;
   ```

3. **Add a table/size header block** — approximate row counts and partition columns help the optimizer make better decisions without inferring them from column names:
   ```sql
   -- TABLES:
   --   marketplace.orders      ~500M rows  partitioned on created_at
   --   marketplace.order_items ~2B rows    partitioned on created_at
   --   payments.disputes       ~10M rows
   -- DIALECT: BigQuery standard SQL
   ```

---

---

## HARD RULE — DO NOT MANUALLY WRITE subquery_map.json

You MUST generate `chunks/subquery_map.json` by running:

```bash
python3 tools/sql_chunker.py <input_file>
```

**NEVER write this file yourself.** The script uses sqlglot AST analysis which is the only accurate way to resolve subquery parent-child relationships. If you write it manually by reading the SQL text, you WILL produce duplicate entries with wrong parents and wrong nesting levels — this has happened repeatedly and breaks the entire pipeline.

If the script fails, print the error and stop. Do not fall back to manual JSON generation under any circumstances.

**Verify the script ran** by checking line count immediately after Step 2:
```bash
wc -l chunks/subquery_map.json
```
Expected: significantly more than `3 × number_of_statements`.
- A 3-statement file with nested subqueries → expect **60+ lines**.
- Fewer than 20 lines → the script did not run or produced only statement roots — **run it again**.
- Exactly 3 lines for a 3-statement file → manual write detected — **discard and re-run the script**.

The only valid exception: the chunker produced a flat map (all `nesting_level: 1`, all `parent_chunk: null`) because the input statements genuinely have no inline subqueries after CTE promotion. In that case the stitcher uses PATH A (multi-statement). This is rare; confirm by grep-ing the input SQL for nested `FROM (SELECT` patterns.

---

## ROBUSTNESS RULES — READ BEFORE EVERY STEP

These rules prevent the most common silent failures in the pipeline.
The same rules appear in `.github/copilot-instructions.md`.

**Rule 1 — Skip non-promotable expressions.**
Before annotating any paren block as a subquery, confirm it is a `FROM (SELECT ...)` or `JOIN (SELECT ...)` pattern.  CASE WHEN, `OVER (...)` window functions, and `ARRAY(SELECT ...)` / `STRUCT(...)` constructors are NOT promotable — skip them.

**Rule 2 — Annotate at definition, not reference.**
A subquery alias may appear in multiple chunks.  It is *defined* in the chunk where the opening `(` appears.  Annotate and optimize the definition chunk, not the reference.

**Rule 3 — Statement-scoped CTEs.**
For multi-statement SQL files, process each statement independently.  CTEs are scoped to their statement — **never share a CTE across statement boundaries** in BigQuery.

**Rule 4 — CTE name collision guard.**
When promoting a subquery to a CTE, check for name collisions in the same statement.  If a collision exists, suffix with `_v2` and add an explanatory comment.

**Rule 5 — Filter at the raw source.**
Date/partition filters MUST be pushed to the earliest CTE scanning the raw table.  A filter on an intermediate CTE is not sufficient.

**Rule 6 — Keep documentation in sync.**
After running the pipeline, update both `CLAUDE.md` and `.github/copilot-instructions.md` if new anti-patterns or edge cases were discovered.

---

## TOOL CAPABILITIES (sql_chunker.py)

The chunker handles three SQL structures — detected automatically:
- `'cte'`     — SQL starts with `WITH`; one chunk per CTE + `__MAIN_QUERY__`
- `'non_cte'` — No `WITH`; chunks by subquery nesting depth
- `'mixed'`   — `WITH` + inline subqueries in CTE bodies; both paths run

Run built-in self-tests (8 edge-case scenarios):
```bash
python3 tools/sql_chunker.py --test
```

## TOOL CAPABILITIES (cross_chunk_analyzer.py)

The analyzer runs 4 passes and adds to the report:
- **Pass 1** — Table scan frequency (flags tables referenced across 2+ chunks)
- **Pass 2** — Unfiltered large-table scans (orders, order_items, shipments, events, etc.)
- **Pass 3** — Nesting depth summary from `subquery_map.json` (flags level >= 4)
- **Pass 4** — Interval inconsistencies (mismatched `INTERVAL N DAY` values across chunks)

## TOOL CAPABILITIES (stitcher.py)

The stitcher now includes before writing output:
- **Cycle detection**: detects and breaks dependency cycles; prints WARNING comment in output
- **BQ syntax validation**: checks nested WITH, quoted INTERVAL, SELECT *, duplicate CTE names

---

## RULES

- **Never ask "should I proceed?"** between steps. Run all 8 steps autonomously.
- If a script fails, print the error, fix the script inline, and re-run it.
- Never modify the original input file. Always write output to new files.
- If a chunk has zero issues, copy it as-is to `optimized_chunks/`.
- Keep CTE names and output schemas identical — only the internals change.
- Target **BigQuery dialect** in all SQL rewrites (use `QUALIFY`, `PARTITION BY` date cols, `_PARTITIONDATE`, `DATE_TRUNC`, etc.)
- **New CTE files MUST be named after the CTE** (e.g. `optimized_chunks/lifetime_order_stats.sql`),
  never as a generic `chunk_XX.sql`. The stitcher relies on this to auto-detect agent-created CTEs.
- For duplicate CTEs: keep the **first** occurrence, remove all subsequent ones, and update references.
- For `SELECT *`: enumerate only the columns actually used downstream.
- For missing partition filters: push the filter to the **earliest** raw source CTE.
- **For non-CTE inputs: the output MUST always be CTE-based.** CTE promotion is not optional.
- **Subquery map takes precedence** — generate `subquery_map.json` for non-CTE inputs; `dependency_map.json` for CTE inputs.