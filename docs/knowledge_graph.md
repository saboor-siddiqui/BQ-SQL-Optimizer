# BQ SQL Optimizer — Knowledge Graph

> Auto-maintained by Claude Code. Updated as the codebase evolves.
> Last updated: 2026-04-12

---

## 1. Project Purpose

Fully autonomous BigQuery SQL optimization pipeline. Given any `.sql` file, the agent rewrites it using `CREATE TEMP TABLE` statements, eliminates anti-patterns, adds partition filters, and validates against 11 best-practice rules.

**Trigger:** "Optimize `<file>.sql`" or "Run the optimizer on `<file>`"
**Output:** `optimized_query.sql`

---

## 2. Repository Map

```
bq-sql-optimizer/
├── tools/
│   ├── sql_chunker.py          ← Step 2: AST-based SQL splitter (sqlglot)
│   ├── cross_chunk_analyzer.py ← Step 4: 4-pass cross-chunk issue detector
│   ├── stitcher.py             ← Step 6: TEMP TABLE assembler
│   └── verify_output.py        ← Step 7: 11-check output validator
├── chunks/                     ← Written by chunker (tool-owned, never edit manually)
│   ├── chunk_01.sql ... chunk_XX.sql
│   ├── subquery_map.json       ← non_cte / mixed inputs
│   └── dependency_map.json     ← cte inputs
├── annotations/                ← Written by agent (Step 3 subagent loop)
│   └── chunk_XX.json
├── optimized_chunks/           ← Agent writes here freely (Step 5 primary work area)
│   ├── chunk_XX.sql
│   └── <cte_name>.sql          ← promoted CTEs; named after CTE, not chunk number
├── optimized_query.sql         ← Written by stitcher.py only (never edit directly)
├── cross_chunk_report.json     ← Written by cross_chunk_analyzer.py
├── optimization_plan.txt       ← Written by cross_chunk_analyzer.py
├── test_query.sql              ← Sample CTE-based query
├── test_query_no_cte.sql       ← Sample non-CTE query (3 stmts, all anti-patterns)
├── tests/                      ← Additional test SQL files
│   ├── test_cte_saas_analytics.sql
│   ├── test_noncte_marketplace.sql
│   ├── test_noncte_financial_risk.sql
│   ├── test_mixed_cte_with_inline_subqueries.sql
│   └── test_noncte_user_journey.sql
├── CLAUDE.md                   ← Agent instructions (⚠ partially stale — see §6)
├── docs/
│   ├── pipeline.md             ← Detailed pipeline reference (⚠ partially stale — see §6)
│   ├── tool-caps.md            ← Tool capabilities reference (⚠ partially stale — see §6)
│   └── knowledge_graph.md      ← This file
└── .github/copilot-instructions.md  ← Copilot agent instructions
```

---

## 3. Pipeline (8 Steps, Run in Order)

| Step | Command / Action | Output |
|------|-----------------|--------|
| 1 | `pip install sqlglot --break-system-packages --quiet` | — |
| 2 | `python tools/sql_chunker.py <input.sql>` | `chunks/` dir + map file |
| 3 | Subagent loop: annotate each `chunks/chunk_XX.sql` | `annotations/chunk_XX.json` |
| 4 | `python tools/cross_chunk_analyzer.py` | `cross_chunk_report.json` + `optimization_plan.txt` |
| 5 | Subagent loop: optimize each chunk | `optimized_chunks/` |
| 6 | `python tools/stitcher.py` | `optimized_query.sql` |
| 7 | `python tools/verify_output.py optimized_query.sql` | exit 0 = pass |
| 8 | Print summary table | — |

---

## 4. SQL Structure Types (auto-detected by chunker)

| Type | Condition | Map file written |
|------|-----------|-----------------|
| `cte` | Starts with `WITH`, no inline subqueries in CTE bodies | `dependency_map.json` |
| `non_cte` | No `WITH` clause | `subquery_map.json` |
| `mixed` | Has `WITH` AND inline `FROM`/`JOIN` subqueries inside CTEs | `subquery_map.json` |

For `non_cte` and `mixed`: output is always `CREATE TEMP TABLE`-based. CTE promotion is mandatory.

---

## 5. Tool Internals

### sql_chunker.py
- Uses **sqlglot AST** (not regex) for accurate subquery boundary detection
- Chunks ordered: deepest nesting = lowest chunk number
- NOT promoted: `CASE WHEN IN (SELECT ...)`, `OVER(...)`, `ARRAY()`, `STRUCT()`
- Statement splitter handles: line/block comments, dollar-quoted strings `$$...$$`, backtick identifiers, no-trailing-semicolon
- `--test` flag runs 9 self-tests

**Hard rule — verify after Step 2:**
```bash
wc -l chunks/subquery_map.json
# 3-stmt file with nesting → expect 60+ lines
# <20 lines → script didn't run → re-run
# Exactly 3×N lines → manual write detected → discard and re-run
```

### cross_chunk_analyzer.py
- **Pass 1:** Table scan frequency — tables in 2+ chunks (shared TEMP TABLE candidate)
- **Pass 2:** Unfiltered large-table scans — `orders`, `order_items`, `shipments`, `events`, `impressions`, `transactions`, `listings`, `sessions`
- **Pass 3:** Deep nesting — `nesting_level >= 4` from `subquery_map.json`
- **Pass 4:** Interval inconsistencies — mismatched `INTERVAL N DAY` across chunks
- Also: MD5 fingerprinting to catch near-identical subqueries

### stitcher.py
**Output format: `CREATE TEMP TABLE` (NOT `WITH` / CTE)**
```sql
CREATE TEMP TABLE <name> AS (
  <inner SELECT body>
);
...
SELECT <final columns> FROM <last_temp_table>;
```

Assembly modes:
- **Flat multi-statement:** all entries `nesting_level=1`, `parent_chunk=null` → concatenate chunks
- **TEMP TABLE assembly:** dep_map or mixed nesting → dependency-order, main body last

Pre-write validation: cycle detection (DFS), no nested `WITH`, no quoted `INTERVAL`, no `SELECT *`, no duplicate names.

### verify_output.py
**11 checks** (exits 0=pass, 1=fail). Flags: `--fix` (auto-reruns stitcher for check 1), `--json`

| # | Check |
|---|-------|
| 1 | No `WITH` keyword in output |
| 2 | No `SELECT *` |
| 3 | No `NOT IN (SELECT ...)` |
| 4 | No implicit comma-joins (`FROM a, b`) |
| 5 | No semicolons in `--` comment lines |
| 6 | Partition/date filter present (`_PARTITIONDATE`, `DATE_SUB`, `INTERVAL N DAY`, etc.) |
| 7 | No duplicate `TEMP TABLE` names |
| 8 | No inline `FROM`/`JOIN` subqueries |
| 9 | All statements are `CREATE TEMP TABLE` or plain `SELECT` |
| 10 | No forward references between TEMP TABLEs |
| 11 | Final statement is a plain `SELECT` (not `CREATE`) |

---

## 6. ⚠ Known Documentation Drift

**The tools were refactored** (commit `e7d4027`, branch `optimizer-fix`) from CTE/`WITH` output format to `CREATE TEMP TABLE` format. The following files were **not updated** and contain stale information:

| File | Stale info |
|------|-----------|
| `CLAUDE.md` | Step 8 describes 8 checks for WITH format; Check 1 described backwards |
| `docs/pipeline.md` | Step 7 describes 8 checks for WITH/CTE format |
| `docs/tool-caps.md` | Describes 8 checks for WITH format |

**Rule: trust the tool implementations over the docs.**

---

## 7. Hard Rules

1. **Never write `subquery_map.json` manually** — always run the chunker
2. **Never write `optimized_query.sql` directly** — owned by `stitcher.py`
3. **Never write JSON map files manually** — owned by `sql_chunker.py`
4. **`optimized_chunks/` is the agent's workspace** — write SQL freely here
5. **verify_output.py must exit 0** before declaring done
6. **Fix scripts, not outputs** — if a tool fails, fix the tool

---

## 8. Anti-Pattern Fix Priority

1. Correlated subqueries → CTE + JOIN
2. `NOT IN (SELECT ...)` → `LEFT JOIN ... IS NULL`
3. `CROSS JOIN` → explicit join + filter
4. Missing partition/date filters → push `DATE_SUB` to earliest raw scan
5. Window + GROUP BY mixed
6. `SELECT *` → enumerate only columns used downstream
7. Repeated expressions → shared CTE
8. Implicit joins (`FROM a, b`) → explicit `INNER JOIN`

---

## 9. Annotation Schema

```json
{
  "chunk_id": "chunk_01",
  "cte_name": "item_agg",
  "issues": [
    {
      "type": "missing_partition_filter",
      "line_hint": "FROM `myproject.marketplace.orders`",
      "description": "orders scanned without date filter",
      "fix": "Add WHERE DATE(created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)"
    }
  ],
  "estimated_severity": "high | medium | low",
  "bytes_scan_risk": "high | medium | low"
}
```

**Issue types:** `missing_partition_filter`, `full_scan`, `select_star`, `redundant_subquery`,
`inefficient_join`, `late_aggregation`, `duplicate_cte`, `correlated_subquery`, `deep_nesting`,
`repeated_subquery`, `no_alias`, `implicit_join`, `subquery_in_select`

---

## 10. BigQuery Dialect Targets

- Use: `DATE_TRUNC`, `DATE_SUB`, `_PARTITIONDATE`, `SAFE_DIVIDE`, `QUALIFY`
- Avoid: nested `WITH`, quoted `INTERVAL` (`INTERVAL '7' DAY` is invalid in BQ), `SELECT *`

---

## 11. Robustness Rules

1. **Annotate at definition** — where opening `(` appears, not where alias is referenced
2. **Statement-scoped CTEs** — never share CTEs across statement boundaries (BQ scopes per statement)
3. **CTE name collision guard** — suffix `_v2` + comment if name collision when promoting
4. **Filter at raw source** — partition filters on earliest CTE scanning raw table
5. **Non-promotable expressions** — skip `CASE WHEN`, `OVER()`, `ARRAY()`, `STRUCT()`
