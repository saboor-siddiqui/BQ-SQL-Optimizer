-- ============================================================
-- TEST: CTE-based SaaS Subscription Analytics
-- CHUNKER PATH: CTE (starts with WITH -> dependency_map.json)
-- ANTI-PATTERNS INCLUDED:
--   1. SELECT * from 2B-row partitioned table, no partition filter
--   2. Implicit comma join (FROM a, b syntax)
--   3. No partition filter on invoices (50M rows)
--   4. Window fn + GROUP BY in same CTE (invalid in BigQuery)
--   5. NOT IN (SELECT ...) for churn exclusion
--   6. Two correlated scalar subqueries in SELECT list
--   7. Repeated MRR CASE expression recomputed in two separate CTEs
--   8. SELECT * passed downstream through all_events CTE
-- ============================================================
--
-- TABLES:
--   saas.accounts           ~5M rows    partitioned on created_at
--   saas.subscriptions      ~8M rows    partitioned on started_at
--   saas.invoices           ~50M rows   partitioned on issued_at
--   saas.events             ~2B rows    partitioned on event_date
--   saas.plan_catalog       ~200 rows   (small dimension, no partition)
--   saas.support_tickets    ~10M rows   partitioned on created_at
--   saas.churned_accounts   ~500K rows  partitioned on churn_date
-- DIALECT: BigQuery standard SQL

WITH

-- ANTI-PATTERN 1 + 8: SELECT * from 2B row table, no partition filter
-- Fix: explicit columns + WHERE event_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
all_events AS (
  SELECT *
  FROM `myproject.saas.events`
),

-- ANTI-PATTERN 2: implicit comma join (FROM a, b)
-- Fix: explicit INNER JOIN ... ON a.plan_id = p.plan_id
account_plan AS (
  SELECT
    a.account_id,
    a.company_name,
    a.industry,
    a.created_at,
    a.plan_id,
    a.status,
    p.plan_name,
    p.monthly_price,
    p.tier
  FROM `myproject.saas.accounts` a,
       `myproject.saas.plan_catalog` p
  WHERE a.plan_id = p.plan_id
    AND a.status = 'active'
),

-- ANTI-PATTERN 3: no partition filter on 50M row table
-- Fix: WHERE DATE(issued_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
all_invoices AS (
  SELECT
    account_id,
    invoice_id,
    amount,
    issued_at,
    status
  FROM `myproject.saas.invoices`
  WHERE status IN ('paid', 'overdue')
),

-- Correct MRR base - used as reference for repeated expression below
mrr_base AS (
  SELECT
    account_id,
    SUM(
      CASE
        WHEN billing_cycle = 'monthly' THEN amount
        WHEN billing_cycle = 'annual'  THEN amount / 12.0
        ELSE 0
      END
    ) AS mrr
  FROM `myproject.saas.subscriptions`
  WHERE active = TRUE
    AND DATE(started_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
  GROUP BY account_id
),

-- ANTI-PATTERN 4: window function + GROUP BY in same CTE
-- BigQuery does not allow mixing window functions with GROUP BY in one query level
-- Fix: split into cohort_windowed (window pass) + cohort_metrics (GROUP BY pass)
cohort_metrics AS (
  SELECT
    sub.account_id,
    DATE_TRUNC(DATE(sub.started_at), MONTH) AS cohort_month,
    -- Window function and GROUP BY cannot coexist in BigQuery
    MIN(DATE(sub.started_at)) OVER (
      PARTITION BY DATE_TRUNC(DATE(sub.started_at), MONTH)
    ) AS cohort_start_date,
    COUNT(DISTINCT sub.account_id) AS accounts_in_cohort,
    SUM(mb.mrr)                     AS cohort_mrr
  FROM `myproject.saas.subscriptions` sub
  JOIN mrr_base mb ON sub.account_id = mb.account_id
  WHERE sub.active = TRUE
  GROUP BY sub.account_id, cohort_month
),

-- ANTI-PATTERN 5: NOT IN (SELECT ...) anti-join
-- Fix: LEFT JOIN churned_accounts ON ... WHERE churned_accounts.account_id IS NULL
active_non_churned AS (
  SELECT
    ap.account_id,
    ap.company_name,
    ap.plan_name,
    ap.monthly_price,
    ap.tier,
    mb.mrr
  FROM account_plan ap
  JOIN mrr_base mb ON ap.account_id = mb.account_id
  WHERE ap.account_id NOT IN (
    SELECT account_id
    FROM `myproject.saas.churned_accounts`
    WHERE DATE(churn_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
  )
),

-- ANTI-PATTERN 6: two correlated scalar subqueries in SELECT list
-- Both execute once per row against 50M and 10M row tables
-- Fix: pre-aggregate latest_invoice_per_account + days_since_ticket as separate CTEs,
--      then LEFT JOIN here
accounts_enriched AS (
  SELECT
    anc.account_id,
    anc.company_name,
    anc.plan_name,
    anc.mrr,
    -- Correlated subquery 1: latest invoice amount per account
    (
      SELECT amount
      FROM `myproject.saas.invoices` inv
      WHERE inv.account_id = anc.account_id
        AND inv.status = 'paid'
      ORDER BY inv.issued_at DESC
      LIMIT 1
    ) AS latest_paid_invoice_amount,
    -- Correlated subquery 2: days since last support ticket
    (
      SELECT DATE_DIFF(CURRENT_DATE(), MAX(DATE(created_at)), DAY)
      FROM `myproject.saas.support_tickets` st
      WHERE st.account_id = anc.account_id
    ) AS days_since_last_ticket,
    cm.cohort_month,
    cm.cohort_mrr
  FROM active_non_churned anc
  LEFT JOIN cohort_metrics cm ON anc.account_id = cm.account_id
),

-- ANTI-PATTERN 7: repeated MRR CASE expression
-- The exact same CASE WHEN billing_cycle logic from mrr_base is recomputed here
-- Fix: reference mrr_base directly, drop this CTE or JOIN to mrr_base
churn_risk_scores AS (
  SELECT
    sub.account_id,
    CASE
      WHEN SUM(
             CASE
               WHEN sub.billing_cycle = 'monthly' THEN sub.amount
               WHEN sub.billing_cycle = 'annual'  THEN sub.amount / 12.0
               ELSE 0
             END
           ) < 500  THEN 'low_value'
      WHEN SUM(
             CASE
               WHEN sub.billing_cycle = 'monthly' THEN sub.amount
               WHEN sub.billing_cycle = 'annual'  THEN sub.amount / 12.0
               ELSE 0
             END
           ) < 2000 THEN 'mid_value'
      ELSE 'high_value'
    END AS value_tier,
    COUNT(DISTINCT ae.event_type) AS distinct_features_used
  FROM `myproject.saas.subscriptions` sub
  -- Joins the SELECT * CTE (anti-pattern 8 compounded here)
  JOIN all_events ae ON sub.account_id = ae.account_id
  WHERE sub.active = TRUE
  GROUP BY sub.account_id
),

final_account_health AS (
  SELECT
    ae.account_id,
    ae.company_name,
    ae.plan_name,
    ae.mrr,
    ae.latest_paid_invoice_amount,
    ae.days_since_last_ticket,
    ae.cohort_month,
    ae.cohort_mrr,
    crs.value_tier,
    crs.distinct_features_used,
    SAFE_DIVIDE(ae.latest_paid_invoice_amount, ae.mrr) AS invoice_to_mrr_ratio
  FROM accounts_enriched ae
  LEFT JOIN churn_risk_scores crs ON ae.account_id = crs.account_id
)

SELECT
  account_id,
  company_name,
  plan_name,
  mrr,
  latest_paid_invoice_amount,
  days_since_last_ticket,
  cohort_month,
  cohort_mrr,
  value_tier,
  distinct_features_used,
  invoice_to_mrr_ratio
FROM final_account_health
WHERE mrr > 0
ORDER BY mrr DESC;
