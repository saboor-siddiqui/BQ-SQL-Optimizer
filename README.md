# BQ SQL Optimizer

Fully autonomous BigQuery SQL optimization pipeline. Point it at any `.sql` file — CTE-based, non-CTE, or mixed — and it rewrites the query with named CTEs, eliminates every detected anti-pattern, adds partition filters, and validates the result against 8 BigQuery best-practice rules. Zero human steps after the trigger.

Works with **Claude Code**, **GitHub Copilot Agent Mode**, and any other AI agent that reads `CLAUDE.md` / `.github/copilot-instructions.md`.

---

## Quick Start

```bash
pip install sqlglot
```

Drop your `.sql` file in the repo root, then trigger the agent:

```
Optimize my_query.sql
```

Output lands in `optimized_query.sql`. That's it.

---

## What Gets Fixed

| Anti-pattern | Detection | Fix applied |
|---|---|---|
| Deep nesting (3+ levels) | `deep_nesting` annotation | Promote every subquery to a named CTE |
| Repeated identical subqueries | `repeated_subquery` fingerprint match | Deduplicate into a single shared CTE |
| Correlated subquery in SELECT list | `subquery_in_select` | Rewrite as pre-aggregated CTE + LEFT JOIN |
| Correlated subquery in WHERE | `correlated_subquery` | Rewrite as CTE + JOIN |
| `NOT IN (SELECT ...)` anti-join | `correlated_subquery` | Replace with LEFT JOIN + IS NULL |
| Implicit comma-join (`FROM a, b`) | `implicit_join` | Rewrite as explicit `INNER JOIN` |
| Missing partition/date filter | `missing_partition_filter` | Push `DATE_SUB(CURRENT_DATE(), INTERVAL N DAY)` to earliest raw scan |
| `SELECT *` | `select_star` | Enumerate only columns used downstream |
| Full table scan (no filter) | `full_scan` | Add filter pushdown; flag clustering key candidates |
| Late aggregation | `late_aggregation` | Push `GROUP BY` / `COUNT` earlier in the CTE chain |
| Duplicate CTEs | `duplicate_cte` | Merge identical logic; keep first occurrence |
| Subquery with no alias | `no_alias` | Assign a descriptive alias |

---

## The 8-Step Pipeline

The agent runs all steps autonomously in order. No confirmation prompts between steps.

```
Step 1  pip install sqlglot

Step 2  python3 tools/sql_chunker.py <input_file>
          → chunks/chunk_XX.sql (one per logical subquery or CTE)
          → chunks/subquery_map.json  (non-CTE inputs)
          → chunks/dependency_map.json  (CTE inputs)

Step 3  [agent loop] read each chunk → analyze → write annotations/chunk_XX.json

Step 4  python3 tools/cross_chunk_analyzer.py
          → cross_chunk_report.json

Step 5  [agent loop] read chunk + annotation + cross_chunk_report
          → rewrite → write optimized_chunks/chunk_XX.sql
          → new promoted CTEs → optimized_chunks/<cte_name>.sql

Step 6  python3 tools/stitcher.py
          → optimized_query.sql

Step 7  python3 tools/verify_output.py optimized_query.sql
          → fix any failures → re-run until all 8 checks PASS

Step 8  Print markdown optimization summary
```

---

## SQL Structure Types

The chunker detects the input structure automatically and branches accordingly.

| Type | Description | Map file produced |
|---|---|---|
| `cte` | SQL starts with `WITH`; all logic in named CTEs | `dependency_map.json` |
| `non_cte` | No `WITH` clause; logic lives in nested `FROM`/`JOIN` subqueries | `subquery_map.json` |
| `mixed` | Has `WITH` clause but CTE bodies contain inline subqueries | `subquery_map.json` |

For `non_cte` and `mixed` inputs, the output is **always CTE-based**. CTE promotion is not optional.

---

## Output Files

```
chunks/
  chunk_01.sql              ← deepest subquery (lowest nesting level first)
  chunk_02.sql
  ...
  chunk_XX.sql              ← outermost SELECT (highest chunk number)
  subquery_map.json         ← parent-child nesting map (non-CTE inputs)
  dependency_map.json       ← CTE reference graph (CTE inputs)

annotations/
  chunk_01.json             ← per-chunk issue report (see schema below)
  chunk_02.json
  ...

cross_chunk_report.json     ← duplicate detection, scan frequency, nesting depth, interval mismatches

optimized_chunks/
  chunk_XX.sql              ← rewritten chunk (references CTEs by name)
  <cte_name>.sql            ← newly promoted CTEs (named after the CTE, not chunk_XX)

optimized_query.sql         ← final assembled output, all checks PASS
```

### Annotation schema (`annotations/chunk_XX.json`)

```json
{
  "chunk_id": "chunk_01",
  "cte_name": "item_agg",
  "issues": [
    {
      "type": "missing_partition_filter",
      "line_hint": "FROM `myproject.marketplace.order_items`",
      "description": "order_items scanned without date filter (partitioned on created_at)",
      "fix": "Add WHERE DATE(created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)"
    }
  ],
  "estimated_severity": "high",
  "bytes_scan_risk": "high"
}
```

---

## Tool Reference

### `tools/sql_chunker.py`

Splits SQL into semantic chunks using **sqlglot AST traversal** — not regex or text analysis.

Key capabilities:
- Auto-detects `cte` / `non_cte` / `mixed` structure via `detect_sql_structure()`
- Handles dollar-quoted strings (`$$...$$`), backtick identifiers, block comments
- **Does not promote**: `CASE WHEN IN (SELECT ...)`, `OVER(...)` window functions, `ARRAY()`/`STRUCT()` constructors — only `FROM (SELECT ...)` and `JOIN (SELECT ...)` positions
- Chunks named descriptively by role (`outer_select`, `subq_item_agg`, `join_subq_sla`, etc.)
- Deepest nesting level → lowest chunk number (so CTEs can be declared before their dependents)

Self-test suite (9 edge cases):

```bash
python3 tools/sql_chunker.py --test
```

Tests cover: simple FROM subquery, 2-level nesting, same alias in different statements, CASE WHEN IN not promoted, OVER() not promoted, ARRAY() not promoted, no trailing semicolon, LEFT JOIN subquery, nested JOIN regression (duplicate entry bug).

**HARD RULE — never write `subquery_map.json` manually.** Always run the chunker. See [Hard Rules](#hard-rules) below.

---

### `tools/cross_chunk_analyzer.py`

Reads all `annotations/chunk_XX.json` files and the chunk SQL files. Runs 4 analysis passes.

| Pass | What it finds |
|---|---|
| Pass 1 — Table scan frequency | Tables referenced in 2+ chunks; candidate for shared CTE |
| Pass 2 — Unfiltered large-table scans | `orders`, `order_items`, `shipments`, `events`, `impressions`, `transactions`, `listings`, `sessions` scanned without a date filter |
| Pass 3 — Nesting depth | Chunks at `nesting_level >= 4`; ranked descending |
| Pass 4 — Interval inconsistencies | Mismatched `INTERVAL N DAY` values across chunks in the same pipeline (e.g. 365 DAY vs 730 DAY for a lifetime window) |

Also fingerprints chunk SQL (MD5 of normalized SQL) to catch near-identical subqueries that annotation scanning might miss.

Output: `cross_chunk_report.json`

---

### `tools/stitcher.py`

Reassembles `optimized_chunks/` into `optimized_query.sql`.

**Assembly mode is auto-detected** from the map file:

| Condition | Mode | Behavior |
|---|---|---|
| `subquery_map.json` exists AND all entries have `nesting_level: 1` + `parent_chunk: null` | **PATH A — multi-statement** | Each optimized chunk is already a complete `WITH...SELECT` block. Emit them semicolon-separated. CTEs are NOT shared across statement boundaries (BigQuery requirement). |
| `subquery_map.json` exists with mixed nesting levels | **PATH B — CTE assembly** | Place all promoted CTEs at the top in dependency order (deepest nesting → earliest CTE). Outermost SELECT becomes the final query body. |
| `dependency_map.json` exists (no `subquery_map.json`) | **CTE mode** | Reassemble CTEs in topological order. Append `__MAIN_QUERY__` last. |

Additional safeguards:
- **Cycle detection** — iterative DFS; broken cycles are resolved alphabetically with a `WARNING` comment in the output
- **BQ syntax validation** before writing:
  - No nested `WITH` inside a CTE body
  - No quoted `INTERVAL` (`INTERVAL '7' DAY` is invalid in BigQuery)
  - No `SELECT *`
  - No duplicate CTE names within a statement

---

### `tools/verify_output.py`

Validates `optimized_query.sql` (or any file passed as argument) against 8 checks. Exits 0 on full pass, 1 on any failure.

```bash
python3 tools/verify_output.py optimized_query.sql
```

| # | Check | What fails |
|---|---|---|
| 1 | WITH clause on every statement | Any statement not starting with `WITH` |
| 2 | No `SELECT *` | Any `SELECT *` outside comments |
| 3 | No `NOT IN (SELECT ...)` | Correlated anti-join subqueries |
| 4 | No implicit comma-joins | `FROM a, b` patterns |
| 5 | No semicolons in comments | `-- comment; text` (breaks statement counting) |
| 6 | Partition/date filters present | No `_PARTITIONDATE`, `DATE_SUB`, `INTERVAL N DAY`, etc. found anywhere |
| 7 | No duplicate CTE names | Same CTE name declared twice in one statement |
| 8 | No inline FROM/JOIN subqueries | `FROM (` or `JOIN (` — indicates un-promoted subquery |

The agent must fix all failures and re-run until exit code is 0 before proceeding.

---

## Hard Rules

These are non-negotiable constraints enforced in both `CLAUDE.md` and `.github/copilot-instructions.md`.

### HARD RULE — Do not manually write `subquery_map.json`

Always generate it by running the chunker:

```bash
python3 tools/sql_chunker.py <input_file>
```

Manual writing produces only top-level statement entries (3 lines for a 3-statement file) and misses all parent-child subquery relationships. The pipeline will silently skip CTE promotion and produce wrong output.

**Verify the script ran** — check line count immediately after Step 2:

```bash
wc -l chunks/subquery_map.json
```

- 3-statement file with nested subqueries → expect **60+ lines**
- Fewer than 20 lines → script did not run — run it again
- Exactly `3 × number_of_statements` lines → manual write detected — discard and re-run

The only valid exception: chunker produced a flat map because the input has no remaining inline subqueries (already fully promoted). Confirm with:

```bash
grep -c 'FROM (SELECT\|JOIN (SELECT' <input_file>
```

If this returns 0, the flat map is correct and the stitcher uses PATH A (multi-statement).

---

## Robustness Rules

Six rules that prevent the most common silent pipeline failures.

**Rule 1 — Skip non-promotable expressions.**
`CASE WHEN`, `OVER(...)` window functions, and `ARRAY()`/`STRUCT()` constructors are not subqueries — do not annotate or promote them.

**Rule 2 — Annotate at definition, not reference.**
A subquery alias may appear in multiple chunks. It is defined in the chunk where the opening `(` appears. Annotate and optimize the definition chunk only.

**Rule 3 — Statement-scoped CTEs.**
For multi-statement SQL files, process each statement independently. CTEs are scoped to their statement — never share a CTE across statement boundaries in BigQuery.

**Rule 4 — CTE name collision guard.**
When promoting a subquery to a CTE, check for name collisions in the same statement. If a collision exists, suffix with `_v2` and add an explanatory comment.

**Rule 5 — Filter at the raw source.**
Date/partition filters must be pushed to the earliest CTE scanning the raw table. A filter on an intermediate CTE is not sufficient if the raw scan has no filter.

**Rule 6 — Keep documentation in sync.**
After running the pipeline, update `CLAUDE.md` and `.github/copilot-instructions.md` if new anti-patterns or edge cases were discovered.

---

## Input File Best Practices

Apply these to your `.sql` file before running the optimizer for the cleanest results.

**1. No semicolons in comment lines.**
`-- comment; see above` will be misread as a statement terminator by parsers. Reword or use a comma.

**2. Mark statement boundaries.**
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

**3. Add a table/size header block.**
```sql
-- TABLES:
--   marketplace.orders      ~500M rows  partitioned on created_at
--   marketplace.order_items ~2B rows    partitioned on created_at
--   payments.disputes       ~10M rows
-- DIALECT: BigQuery standard SQL
```
Row counts and partition columns help the optimizer choose interval windows and filter positions without guessing from column names.

---

## Project Structure

```
.github/
  copilot-instructions.md   ← Agent instructions for GitHub Copilot Agent Mode
tools/
  sql_chunker.py            ← AST-based SQL chunker (--test flag available)
  cross_chunk_analyzer.py   ← 4-pass cross-chunk issue detector
  stitcher.py               ← CTE assembler with cycle detection + BQ syntax validation
  verify_output.py          ← 8-check output validator
CLAUDE.md                   ← Agent instructions for Claude Code
test_query.sql              ← Sample CTE-based query
test_query_no_cte.sql       ← Sample non-CTE query (3 statements, all anti-patterns)
README.md
```

---

## Example: Annotated Before/After

**Before** (anti-patterns from `test_query_no_cte.sql`):

```sql
-- Repeated subquery (buyer_stats appears 3× across statements)
-- NOT IN correlated subquery (level-4 nesting)
-- Implicit comma-join in FROM clause
-- Scalar subquery in SELECT list (runs per row)
-- No partition filter on 2B-row order_items table

SELECT ...
FROM (
  SELECT ...
  FROM orders o
  LEFT JOIN (
    SELECT buyer_id, COUNT(*) AS order_count, SUM(gmv) AS lifetime_gmv
    FROM orders
    WHERE status NOT IN ('test', 'cancelled_pre_payment')
    -- ↑ no date filter on 500M-row table
    GROUP BY buyer_id
  ) AS buyer_stats ON o.buyer_id = buyer_stats.buyer_id
  LEFT JOIN (
    SELECT ...
    FROM payments.refunds rf
    WHERE rf.order_id NOT IN (          -- ← NOT IN anti-join (level-4)
      SELECT order_id FROM disputes WHERE outcome = 'fraudulent'
    )
  ) AS refunds ...
  LEFT JOIN (
    SELECT p.product_id, cat.category_name
    FROM catalog.products p, catalog.categories cat  -- ← implicit join
    WHERE p.category_id = cat.category_id
  ) AS prod_info ...
) AS outer_select,
(SELECT COUNT(*) FROM disputes WHERE seller_id = outer_select.seller_id ...) -- ← scalar subquery in SELECT
```

**After** (from `optimized_query.sql`):

```sql
WITH

-- Partition filter pushed to earliest raw scan
buyer_order_stats AS (
  SELECT buyer_id, COUNT(DISTINCT order_id) AS order_count, SUM(gmv) AS lifetime_gmv, ...
  FROM `myproject.marketplace.orders`
  WHERE status NOT IN ('test', 'cancelled_pre_payment')
    AND DATE(created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 730 DAY)  -- ← filter added
  GROUP BY buyer_id
),

-- NOT IN replaced with LEFT JOIN anti-join
fraudulent_order_ids AS (
  SELECT DISTINCT order_id FROM `myproject.payments.disputes` WHERE outcome = 'fraudulent'
),
refunds_clean AS (
  SELECT rf.refund_id, rf.order_id, ...
  FROM `myproject.payments.refunds` AS rf
  LEFT JOIN fraudulent_order_ids AS fi ON rf.order_id = fi.order_id
  WHERE DATE(rf.refund_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
    AND fi.order_id IS NULL  -- ← anti-join
),

-- Implicit join replaced with explicit INNER JOIN
product_catalog AS (
  SELECT p.product_id, p.product_name, cat.category_name, ...
  FROM `myproject.catalog.products` AS p
  INNER JOIN `myproject.catalog.categories` AS cat ON p.category_id = cat.category_id
  WHERE p.is_active = TRUE
),

-- Scalar subquery-in-SELECT replaced with pre-aggregated CTE + LEFT JOIN
disputes_30d_by_seller AS (
  SELECT seller_id, COUNT(DISTINCT dispute_id) AS open_dispute_count
  FROM `myproject.payments.disputes`
  WHERE DATE(raised_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
  GROUP BY seller_id
),

...

SELECT ...
FROM inv_risk AS ir
LEFT JOIN disputes_30d_by_seller AS d30 ON ir.seller_id = d30.seller_id
```

---

## Dependency

```
sqlglot >= 17.0
Python  >= 3.10
```

```bash
pip install sqlglot
```

No other external dependencies.
