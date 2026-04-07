# Tool Capabilities Reference

---

## sql_chunker.py

Splits SQL into semantic chunks using **sqlglot AST traversal** — not regex or text analysis.

```bash
python3 tools/sql_chunker.py <input_file>   # run pipeline
python3 tools/sql_chunker.py --test          # run 9 self-tests
```

Handles three SQL structures (auto-detected):
- `'cte'`     — SQL starts with `WITH`; one chunk per CTE + `__MAIN_QUERY__`
- `'non_cte'` — No `WITH`; chunks by subquery nesting depth
- `'mixed'`   — `WITH` + inline subqueries in CTE bodies; both paths run

Edge cases handled by AST (NOT promoted — these are not subqueries):
- `CASE WHEN IN (SELECT ...)` — not at `exp.From`/`exp.Join` position
- `OVER (PARTITION BY ...)` — `exp.Window` node
- `ARRAY()` / `STRUCT()` constructors — `exp.Array` / `exp.Struct` nodes
- Dollar-quoted strings `$$...$$` — skipped by statement splitter

Self-test suite covers 9 cases: simple FROM subquery, 2-level nesting, same alias in different statements, CASE WHEN IN not promoted, OVER() not promoted, ARRAY() not promoted, no trailing semicolon, LEFT JOIN subquery, nested JOIN regression (duplicate entry bug).

---

## cross_chunk_analyzer.py

```bash
python3 tools/cross_chunk_analyzer.py
```

Reads all `annotations/chunk_XX.json` + `chunks/chunk_*.sql`. Writes `cross_chunk_report.json`.

4 analysis passes:
- **Pass 1** — Table scan frequency: tables referenced across 2+ chunks (candidate for shared CTE)
- **Pass 2** — Unfiltered large-table scans: `orders`, `order_items`, `shipments`, `events`, `impressions`, `transactions`, `listings`, `sessions` without a date filter
- **Pass 3** — Nesting depth: entries with `nesting_level >= 4` from `subquery_map.json`, ranked descending
- **Pass 4** — Interval inconsistencies: mismatched `INTERVAL N DAY` values across chunks (e.g. 365 DAY vs 730 DAY for a lifetime window)

Also MD5-fingerprints each chunk SQL to catch near-identical subqueries that annotation scanning may miss.

---

## stitcher.py

```bash
python3 tools/stitcher.py
```

Reassembles `optimized_chunks/` into `optimized_query.sql`. Assembly mode auto-detected:

| Condition | Mode | Behavior |
|---|---|---|
| `subquery_map.json` — all `nesting_level: 1`, `parent_chunk: null` | PATH A — multi-statement | Emit each chunk as-is, semicolon-separated |
| `subquery_map.json` — mixed nesting | PATH B — CTE assembly | CTEs in dependency order + final SELECT |
| `dependency_map.json` only | CTE mode | Topological sort + `__MAIN_QUERY__` last |

Before writing output:
- **Cycle detection** — iterative DFS; broken cycles resolved alphabetically, WARNING comment added
- **BQ syntax validation** — checks: no nested `WITH`, no quoted `INTERVAL`, no `SELECT *`, no duplicate CTE names per statement

---

## verify_output.py

```bash
python3 tools/verify_output.py optimized_query.sql
python3 tools/verify_output.py                       # defaults to optimized_query.sql
```

Exits 0 if all pass, 1 on any failure.

| # | Check | Fails on |
|---|---|---|
| 1 | WITH clause on every statement | Any statement not starting with `WITH` |
| 2 | No SELECT * | Any `SELECT *` outside comments |
| 3 | No NOT IN (SELECT ...) | Correlated anti-join patterns |
| 4 | No implicit comma-joins | `FROM a, b` patterns |
| 5 | No semicolons in comments | `-- comment; text` |
| 6 | Partition/date filters present | No `_PARTITIONDATE`, `DATE_SUB`, `INTERVAL N DAY` found |
| 7 | No duplicate CTE names | Same name declared twice in one statement |
| 8 | No inline FROM/JOIN subqueries | `FROM (` or `JOIN (` in output |
