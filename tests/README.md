# Test Queries

Each file is a production-grade BigQuery SQL input designed to exercise a specific
combination of anti-patterns and chunker code paths. Run any file through the optimizer:

```bash
python3 tools/sql_chunker.py tests/<file>.sql
python3 tools/cross_chunk_analyzer.py
# ... optimize chunks ...
python3 tools/stitcher.py
python3 tools/verify_output.py optimized_query.sql
```

---

## Test Matrix

| File | Chunker Path | Statements | Nesting Depth | Anti-patterns |
|------|-------------|-----------|--------------|---------------|
| `test_cte_saas_analytics.sql` | CTE (`WITH`) | 1 | 3 | SELECT *, implicit join, no partition filter, window+GROUP BY, NOT IN, 2x correlated SELECT subquery, repeated expression |
| `test_noncte_marketplace.sql` | non-CTE (subquery) | 3 | 3 | 3x correlated SELECT subquery, NOT IN, missing filters, 3x CROSS JOIN, repeated table scan (orders 3x, order_items 3x) |
| `test_noncte_financial_risk.sql` | non-CTE (subquery) | 1 | 4 | SELECT *, NOT IN, window+GROUP BY, implicit join, correlated SELECT subquery, 3x repeated table scan (loan_history), missing filters throughout, CROSS JOIN |
| `test_mixed_cte_with_inline_subqueries.sql` | mixed (WITH + inline) | 1 | 3 | Inline FROM/JOIN subqueries inside CTEs, NOT IN inside CTE, SELECT *, correlated SELECT subquery in CTE, CROSS JOIN, window+GROUP BY, implicit join, repeated ad_spend scan (2x) |
| `test_noncte_user_journey.sql` | non-CTE (subquery) | 2 | 4 | sessions scanned 4x, window+GROUP BY, NOT IN (2x), CROSS JOIN, SELECT * passed 3 levels deep, 3x correlated SELECT subquery, implicit join, order_items scanned 3x, NOT IN for test accounts |

---

## Anti-Pattern Coverage

| Anti-pattern | Files that contain it |
|---|---|
| `SELECT *` | cte_saas, noncte_financial_risk, mixed_cte, noncte_user_journey |
| `NOT IN (SELECT ...)` | cte_saas, noncte_marketplace, noncte_financial_risk, mixed_cte, noncte_user_journey |
| Correlated scalar subquery in SELECT | cte_saas, noncte_marketplace, noncte_financial_risk, mixed_cte, noncte_user_journey |
| Window fn + GROUP BY in same query | cte_saas, noncte_financial_risk, mixed_cte, noncte_user_journey |
| CROSS JOIN (missing ON clause) | noncte_marketplace, noncte_financial_risk, mixed_cte, noncte_user_journey |
| Implicit comma join (FROM a, b) | cte_saas, noncte_financial_risk, mixed_cte, noncte_user_journey |
| Missing partition filter | all files |
| Repeated table scan (same table 2x+) | all files |
| 3+ level deep nesting | noncte_marketplace, noncte_financial_risk, noncte_user_journey |
| 4-level deep nesting | noncte_financial_risk, noncte_user_journey |
| Repeated expression (same CASE WHEN) | cte_saas |
| Inline FROM/JOIN subquery inside CTE | mixed_cte |

---

## Chunker Paths Tested

- **CTE path** (`dependency_map.json`): `test_cte_saas_analytics.sql`
- **non-CTE path** (`subquery_map.json`): `test_noncte_marketplace.sql`, `test_noncte_financial_risk.sql`, `test_noncte_user_journey.sql`
- **Mixed path** (CTE + inline subqueries): `test_mixed_cte_with_inline_subqueries.sql`
