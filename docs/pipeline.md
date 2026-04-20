# BQ SQL Optimizer — Full Pipeline

> This is the detailed reference for CLAUDE.md. Hard rules from `docs/hard-rules.md` are consolidated here.

Run all 8 steps autonomously in order. No confirmation prompts between steps.

---

## STEP 1 — Install dependencies (once per session)

```bash
pip install sqlglot --quiet
```

---

## STEP 2 — Chunk the SQL

```bash
python3 tools/sql_chunker.py <input_file>
```

The chunker auto-detects the SQL structure and branches:

| Structure | Condition | Map file written |
|---|---|---|
| `cte` | Starts with `WITH`, no inline subqueries in CTE bodies | `chunks/dependency_map.json` |
| `non_cte` | No `WITH` clause | `chunks/subquery_map.json` |
| `mixed` | Has `WITH` AND inline `FROM`/`JOIN` subqueries inside CTEs | `chunks/subquery_map.json` |

**Chunking rules for non-CTE SQL:**
- Outermost SELECT → `outer_select` chunk (highest chunk number)
- Each FROM subquery → `from_subq_N`
- Each JOIN subquery → `join_subq_N`
- Each WHERE subquery → `where_subq_N`
- Deepest nesting level → lowest chunk number
- Target chunk size: 100–150 lines

**`subquery_map.json` format:**
```json
[
  { "chunk_id": "outer_select",    "nesting_level": 1, "parent_chunk": null,            "join_type": null },
  { "chunk_id": "subq_item_agg",   "nesting_level": 3, "parent_chunk": "subq_seller_rev", "join_type": "JOIN subquery" },
  { "chunk_id": "subq_buyer_stats","nesting_level": 2, "parent_chunk": "outer_select",  "join_type": "LEFT JOIN subquery" }
]
```

**HARD RULE — never write `subquery_map.json` manually.** The script uses sqlglot AST which is the only accurate way to resolve parent-child relationships. Verify it ran:

```bash
wc -l chunks/subquery_map.json
```

- 3-statement file with nested subqueries → expect **60+ lines**
- Fewer than 20 lines → script did not run — **run it again**
- Exactly `3 × N statements` lines → manual write — **discard and re-run**

---

## STEP 3 — Annotate each chunk (subagent loop)

**Use the Agent tool — spawn one subagent per chunk. Do NOT read chunks sequentially into the main context.**

For EACH file in `chunks/chunk_*.sql`, invoke the Agent tool with this prompt:

```
Read chunks/chunk_XX.sql. Analyze it for BigQuery anti-patterns.
Write findings to annotations/chunk_XX.json.

Anti-patterns to check:
- missing_partition_filter: no _PARTITIONDATE / DATE_SUB filter at raw table scan
- full_scan: large table with no filter pushdown
- select_star: SELECT * or unused columns
- redundant_subquery: logic that should be a shared CTE
- inefficient_join: large table on wrong side of hash join
- late_aggregation: GROUP BY / COUNT could be pushed earlier
- duplicate_cte: identical logic under different names
- correlated_subquery: subquery referencing outer query
- deep_nesting: subquery 3+ levels deep (strong CTE candidate)
- repeated_subquery: identical subquery appearing in multiple chunks
- no_alias: subquery or derived table has no alias
- implicit_join: comma-separated tables in FROM (FROM a, b)
- subquery_in_select: scalar subquery in SELECT column list

Output format — write to annotations/chunk_XX.json:
{
  "chunk_id": "chunk_XX",
  "cte_name": "<name or null>",
  "issues": [
    {
      "type": "<type from list above>",
      "line_hint": "<approximate expression>",
      "description": "<one sentence>",
      "fix": "<concrete fix>"
    }
  ],
  "estimated_severity": "high | medium | low",
  "bytes_scan_risk": "high | medium | low"
}
```

Each subagent reads one file, writes one JSON, and exits. Its context is discarded.

---

## STEP 4 — Cross-chunk analysis

```bash
python3 tools/cross_chunk_analyzer.py
```

Writes `cross_chunk_report.json`. Runs 4 passes:
- Pass 1: Table scan frequency (tables referenced in 2+ chunks)
- Pass 2: Unfiltered large-table scans (`orders`, `order_items`, `shipments`, `events`, `impressions`, `transactions`, `listings`, `sessions`)
- Pass 3: Nesting depth (flags `nesting_level >= 4`)
- Pass 4: Interval inconsistencies (mismatched `INTERVAL N DAY` values across chunks)

---

## STEP 5 — Optimize each chunk (subagent loop)

**Use the Agent tool — spawn one subagent per chunk. Do NOT accumulate chunk SQL in the main context.**

**CTE promotion is the PRIMARY goal for non-CTE inputs.** For EACH `chunks/chunk_XX.sql`, invoke the Agent tool with this prompt:

```
Read chunks/chunk_XX.sql, annotations/chunk_XX.json, and cross_chunk_report.json.
Rewrite the chunk applying all fixes. Write result to optimized_chunks/chunk_XX.sql.

Mandatory rewrites (in priority order):
1. Every repeated_subquery → single named CTE (deduplicate across all chunks)
2. Every deep_nesting subquery (3+ levels) → named CTE
3. Every correlated_subquery → CTE + JOIN (never leave correlated subqueries in output)
4. Every implicit_join → explicit INNER JOIN / LEFT JOIN / CROSS JOIN
5. Every subquery_in_select → LEFT JOIN to pre-aggregated CTE
6. Push partition/date filters to earliest raw table scan
7. Replace SELECT * with explicit column list

Rules:
- Do NOT change CTE names or output column names (downstream chunks depend on them)
- Do NOT share CTEs across statement boundaries (BigQuery scopes CTEs per statement)
- If a new CTE is promoted, write it to optimized_chunks/<cte_name>.sql (NOT chunk_XX.sql)
  with this header:
  -- ============================================================
  -- Name: <cte_name> | Type: cte
  -- ============================================================
- If the cross-chunk report marks this as a duplicate CTE, consolidate to first occurrence
```

Each subagent reads three files, writes one or more SQL files, and exits.

---

## STEP 6 — Stitch optimized chunks

```bash
python3 tools/stitcher.py
```

Auto-detects assembly mode from the map file:

| Condition | Mode | Output |
|---|---|---|
| `subquery_map.json` — all entries `nesting_level: 1`, `parent_chunk: null` | PATH A — multi-statement | N semicolon-separated `WITH...SELECT` statements |
| `subquery_map.json` — mixed nesting levels | PATH B — CTE assembly | Single `WITH` block + final SELECT |
| `dependency_map.json` only | CTE mode | CTEs in topological order + `__MAIN_QUERY__` |

Stitcher also runs before writing: cycle detection (DFS), and BQ syntax validation (no nested WITH, no quoted INTERVAL, no SELECT *, no duplicate CTE names).

---

## STEP 7 — Final pass

```bash
python3 tools/verify_output.py optimized_query.sql
```

8 checks — must all PASS:
1. WITH clause on every statement
2. No SELECT *
3. No NOT IN (SELECT ...) patterns
4. No implicit comma-joins
5. No semicolons in comment lines
6. Partition/date filters present
7. No duplicate CTE names within a statement
8. No inline FROM/JOIN subqueries

If any check fails: fix in `optimized_query.sql`, re-run until exit code 0.

After script passes, do a final holistic read:
- Confirm no syntax errors
- Confirm all new CTEs are referenced downstream
- Confirm multi-statement files are separated by `;` with no stray semicolons in comments

---

## STEP 8 — Summary report

Print:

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
After running the pipeline, update `CLAUDE.md` and `docs/pipeline.md` if new anti-patterns or edge cases were discovered.
