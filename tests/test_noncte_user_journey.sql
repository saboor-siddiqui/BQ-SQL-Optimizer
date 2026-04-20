-- ============================================================
-- TEST: Non-CTE Multi-Statement User Journey and LTV Analysis
-- CHUNKER PATH: non-CTE (no WITH -> subquery_map.json)
-- STATEMENTS: 2
-- ANTI-PATTERNS INCLUDED:
--   Statement 1 - Funnel Drop-off Analysis:
--     1. sessions (3B rows) scanned 4x with no partition filter
--     2. Window fn + GROUP BY in same subquery (invalid BigQuery)
--     3. NOT IN (SELECT ...) for bot exclusion
--     4. CROSS JOIN for funnel stage cartesian product
--     5. SELECT * from events pushed through 3 query levels
--   Statement 2 - Buyer LTV Prediction:
--     6. Correlated subquery in SELECT (3x, all against 500M orders table)
--     7. Implicit comma join (FROM a, b) for segment mapping
--     8. order_items (2B rows) scanned 3x with no partition filter
--     9. NOT IN (SELECT ...) for test account exclusion
--    10. Deep nesting: 4 levels in ltv_components subquery
-- ============================================================
--
-- TABLES:
--   analytics.sessions          ~3B rows    partitioned on session_date
--   analytics.events            ~10B rows   partitioned on event_date
--   analytics.pageviews         ~8B rows    partitioned on view_date
--   analytics.funnel_stages     ~20 rows    (small lookup)
--   marketplace.orders          ~500M rows  partitioned on created_at
--   marketplace.order_items     ~2B rows    partitioned on created_at
--   marketplace.returns         ~30M rows   partitioned on return_date
--   crm.buyers                  ~50M rows   partitioned on registered_at
--   crm.buyer_segments          ~500 rows   (small lookup)
--   crm.test_accounts           ~10K rows   (static)
-- DIALECT: BigQuery standard SQL

-- ============================================================
-- STATEMENT: funnel_dropoff_analysis
-- ============================================================

SELECT
  funnel_rollup.stage_name,
  funnel_rollup.stage_order,
  funnel_rollup.users_entered,
  funnel_rollup.users_completed,
  SAFE_DIVIDE(funnel_rollup.users_completed, funnel_rollup.users_entered) AS completion_rate,
  SAFE_DIVIDE(
    funnel_rollup.users_entered - funnel_rollup.users_completed,
    funnel_rollup.users_entered
  ) AS dropoff_rate,
  device_breakdown.mobile_pct,
  device_breakdown.desktop_pct
FROM (
  SELECT
    fs.stage_name,
    fs.stage_order,
    COUNT(DISTINCT stage_sessions.session_id)    AS users_entered,
    COUNT(DISTINCT completed_sessions.session_id) AS users_completed
  FROM `myproject.analytics.funnel_stages` fs
  -- ANTI-PATTERN 4: CROSS JOIN for funnel stage matching
  -- Fix: INNER JOIN sessions ON sessions.stage_reached >= fs.stage_order
  CROSS JOIN (
    -- ANTI-PATTERN 1a: first scan of sessions (3B rows), no partition filter
    -- ANTI-PATTERN 3: NOT IN (SELECT ...) for bot exclusion
    -- Fix: LEFT JOIN known_bots ON ... WHERE known_bots.session_id IS NULL
    -- Fix: WHERE DATE(session_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
    SELECT
      s.session_id,
      s.user_id,
      s.device_type,
      s.stage_reached,
      s.session_date
    FROM `myproject.analytics.sessions` s
    WHERE s.is_authenticated = TRUE
      AND s.session_id NOT IN (
        SELECT session_id
        FROM `myproject.analytics.sessions`
        WHERE is_bot = TRUE
      )
  ) AS stage_sessions
  LEFT JOIN (
    -- ANTI-PATTERN 1b: second full scan of sessions (same 3B row table)
    -- Fix: reference stage_sessions TEMP TABLE
    SELECT DISTINCT session_id
    FROM `myproject.analytics.sessions`
    WHERE stage_completed = TRUE
      AND is_authenticated = TRUE
  ) AS completed_sessions ON stage_sessions.session_id = completed_sessions.session_id
  WHERE stage_sessions.stage_reached >= fs.stage_order
  GROUP BY fs.stage_name, fs.stage_order
) AS funnel_rollup
LEFT JOIN (
  SELECT
    stage_reached,
    -- ANTI-PATTERN 2: window function + GROUP BY in same subquery (invalid BigQuery)
    -- Fix: split into sessions_windowed (RANK window pass) + device_agg (GROUP BY pass)
    RANK() OVER (PARTITION BY device_type ORDER BY COUNT(*) DESC) AS device_rank,
    SAFE_DIVIDE(
      COUNTIF(device_type = 'mobile'),
      COUNT(*)
    ) AS mobile_pct,
    SAFE_DIVIDE(
      COUNTIF(device_type = 'desktop'),
      COUNT(*)
    ) AS desktop_pct
  FROM (
    -- ANTI-PATTERN 1c: third scan of sessions (same 3B row table)
    -- Fix: reference the promoted stage_sessions TEMP TABLE
    SELECT session_id, device_type, stage_reached
    FROM `myproject.analytics.sessions`
    WHERE is_authenticated = TRUE
  ) AS s3
  GROUP BY stage_reached, device_type
) AS device_breakdown ON funnel_rollup.stage_order = device_breakdown.stage_reached
-- ANTI-PATTERN 5: SELECT * from events pushed through 3 levels (below)
LEFT JOIN (
  SELECT stage_id, COUNT(*) AS rage_click_count
  FROM (
    SELECT stage_id, event_type, user_id
    FROM (
      -- ANTI-PATTERN 5: SELECT * from 10B row events table, no partition filter
      SELECT *
      FROM `myproject.analytics.events`
    ) AS all_events
    WHERE event_type = 'rage_click'
  ) AS rage_clicks
  GROUP BY stage_id
) AS rage_click_summary ON funnel_rollup.stage_order = rage_click_summary.stage_id
ORDER BY funnel_rollup.stage_order ASC;

-- ============================================================
-- STATEMENT: buyer_ltv_prediction
-- ============================================================

SELECT
  ltv_components.buyer_id,
  ltv_components.email,
  ltv_components.segment_name,
  ltv_components.cohort_month,
  ltv_components.orders_12m,
  ltv_components.gmv_12m,
  ltv_components.avg_order_value,
  ltv_components.return_rate,
  ltv_components.predicted_12m_ltv,
  ltv_components.churn_risk
FROM (
  -- Level 3: LTV scoring
  SELECT
    buyer_profile.buyer_id,
    buyer_profile.email,
    buyer_profile.segment_name,
    buyer_profile.cohort_month,
    buyer_profile.orders_12m,
    buyer_profile.gmv_12m,
    buyer_profile.avg_order_value,
    buyer_profile.return_rate,
    -- ANTI-PATTERN 6a: correlated scalar subquery in SELECT (500M orders table, per buyer)
    -- Fix: pre-aggregate as days_since_last_order TEMP TABLE, LEFT JOIN
    (
      SELECT DATE_DIFF(CURRENT_DATE(), MAX(DATE(o.created_at)), DAY)
      FROM `myproject.marketplace.orders` o
      WHERE o.buyer_id = buyer_profile.buyer_id
        AND o.status = 'completed'
    ) AS days_since_last_order,
    -- ANTI-PATTERN 6b: second correlated scalar subquery (orders again, per buyer)
    -- Fix: include in same pre-aggregated TEMP TABLE as 6a
    (
      SELECT COUNT(DISTINCT o.category_id)
      FROM `myproject.marketplace.orders` o
      JOIN `myproject.marketplace.order_items` oi ON o.order_id = oi.order_id
      WHERE o.buyer_id = buyer_profile.buyer_id
        AND DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
    ) AS distinct_categories_purchased,
    -- ANTI-PATTERN 6c: third correlated scalar subquery (orders again, per buyer)
    -- Fix: include in same pre-aggregated TEMP TABLE
    (
      SELECT SUM(o.gross_amount)
      FROM `myproject.marketplace.orders` o
      WHERE o.buyer_id = buyer_profile.buyer_id
        AND DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
    ) AS gmv_last_30d,
    CASE
      WHEN buyer_profile.orders_12m >= 12 AND buyer_profile.return_rate < 0.05 THEN buyer_profile.gmv_12m * 1.3
      WHEN buyer_profile.orders_12m >= 6                                        THEN buyer_profile.gmv_12m * 1.1
      WHEN buyer_profile.orders_12m >= 2                                        THEN buyer_profile.gmv_12m * 0.9
      ELSE buyer_profile.gmv_12m * 0.5
    END AS predicted_12m_ltv,
    CASE
      WHEN buyer_profile.orders_12m = 0 THEN 'high'
      WHEN buyer_profile.avg_order_value < 20 THEN 'medium'
      ELSE 'low'
    END AS churn_risk
  FROM (
    -- Level 2: buyer profile aggregation
    SELECT
      b.buyer_id,
      b.email,
      -- ANTI-PATTERN 7: implicit comma join for segment lookup
      -- Fix: LEFT JOIN crm.buyer_segments bs ON b.segment_id = bs.segment_id
      bs.segment_name,
      DATE_TRUNC(DATE(b.registered_at), MONTH) AS cohort_month,
      order_stats.orders_12m,
      order_stats.gmv_12m,
      order_stats.avg_order_value,
      return_stats.return_rate
    FROM `myproject.crm.buyers` b,
         `myproject.crm.buyer_segments` bs
    -- ANTI-PATTERN 9: NOT IN (SELECT ...) for test account exclusion
    -- Fix: LEFT JOIN crm.test_accounts ta ON ... WHERE ta.buyer_id IS NULL
    JOIN (
      -- Level 1: order aggregation
      -- ANTI-PATTERN 8a: first scan of order_items (2B rows, no partition filter)
      SELECT
        o.buyer_id,
        COUNT(DISTINCT o.order_id)              AS orders_12m,
        SUM(oi.unit_price * oi.quantity)        AS gmv_12m,
        AVG(oi.unit_price * oi.quantity)        AS avg_order_value
      FROM `myproject.marketplace.orders` o
      JOIN `myproject.marketplace.order_items` oi ON o.order_id = oi.order_id
      -- Missing: AND DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
      WHERE o.status = 'completed'
      GROUP BY o.buyer_id
    ) AS order_stats ON b.buyer_id = order_stats.buyer_id
    LEFT JOIN (
      -- ANTI-PATTERN 8b: second scan of order_items (same 2B row table)
      -- ANTI-PATTERN 10: 4-level deep nesting for this subquery
      SELECT
        oi.buyer_id,
        SAFE_DIVIDE(
          COUNT(DISTINCT r.return_id),
          COUNT(DISTINCT oi.order_id)
        ) AS return_rate
      FROM (
        -- Level 3 nesting
        SELECT
          oi.order_id,
          oi.product_id,
          o.buyer_id
        FROM `myproject.marketplace.order_items` oi
        JOIN `myproject.marketplace.orders` o ON oi.order_id = o.order_id
        -- Missing: WHERE DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
        WHERE o.status = 'completed'
      ) AS oi
      LEFT JOIN (
        -- ANTI-PATTERN 8c: third scan — returns (different table but same order_items join pattern)
        SELECT DISTINCT return_id, order_id
        FROM `myproject.marketplace.returns`
        -- Missing: WHERE DATE(return_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
      ) AS r ON oi.order_id = r.order_id
      GROUP BY oi.buyer_id
    ) AS return_stats ON b.buyer_id = return_stats.buyer_id
    WHERE b.segment_id = bs.segment_id
      AND DATE(b.registered_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 730 DAY)
      AND b.buyer_id NOT IN (
        SELECT buyer_id
        FROM `myproject.crm.test_accounts`
      )
  ) AS buyer_profile
) AS ltv_components
WHERE ltv_components.predicted_12m_ltv > 0
ORDER BY ltv_components.predicted_12m_ltv DESC
LIMIT 10000;
