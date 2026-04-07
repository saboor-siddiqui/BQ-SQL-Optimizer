-- =============================================================================
-- Real-World Marketplace & Logistics Analytics Query — NO CTEs
-- Purpose: Seller performance, fulfillment SLA, buyer LTV,
--          inventory risk, fraud scoring, and geo-level revenue attribution.
-- Dataset : myproject  (multi-dataset BQ)
-- Tables  : marketplace.orders, marketplace.order_items, marketplace.sellers,
--           marketplace.buyers, marketplace.listings,
--           logistics.shipments, logistics.carriers, logistics.sla_targets,
--           payments.transactions, payments.disputes, payments.refunds,
--           fraud.signals, fraud.blacklist,
--           catalog.products, catalog.categories,
--           geo.regions, geo.postal_zones,
--           support.tickets, support.escalations
-- Anti-patterns deliberately included:
--   - Deep nesting (4+ levels)
--   - Repeated identical subqueries (buyer order stats appear 3x)
--   - Correlated subqueries in SELECT list
--   - Implicit join (comma-separated tables in FROM)
--   - Subqueries in SELECT without aliases
--   - No partition filter at source tables
--   - SELECT * on large intermediate result
--   - Redundant inline aggregation duplicating outer logic
-- =============================================================================

SELECT
  report_date,
  seller_id,
  seller_name,
  seller_country,
  seller_tier,
  category_name,
  geo_zone,

  -- Revenue KPIs
  total_gmv,
  net_revenue,
  total_refunds,
  gross_margin,
  avg_order_value,
  total_units_sold,

  -- Fulfillment KPIs
  orders_on_time,
  orders_late,
  avg_ship_delay_hours,
  sla_breach_rate,

  -- Fraud & Dispute signals
  dispute_count,
  dispute_rate,
  fraud_signal_count,
  fraud_risk_band,

  -- Buyer quality
  unique_buyers,
  repeat_buyers,
  avg_buyer_ltv,
  avg_buyer_churn_risk,

  -- Support health
  ticket_count,
  escalation_rate,
  avg_csat

FROM (

  -- ── LEVEL 1: outer_select — final join of all domain aggregates ──────────────
  SELECT
    CURRENT_DATE()                                    AS report_date,
    s.seller_id,
    s.seller_name,
    s.country                                         AS seller_country,
    s.tier                                            AS seller_tier,
    cat.category_name,
    gz.zone_name                                      AS geo_zone,

    -- Revenue
    seller_rev.total_gmv,
    seller_rev.net_revenue,
    seller_rev.total_refunds,
    seller_rev.gross_margin,
    seller_rev.avg_order_value,
    seller_rev.total_units_sold,

    -- Fulfillment
    fulfill.orders_on_time,
    fulfill.orders_late,
    fulfill.avg_ship_delay_hours,
    SAFE_DIVIDE(fulfill.orders_late,
                NULLIF(fulfill.orders_on_time + fulfill.orders_late, 0)) AS sla_breach_rate,

    -- Fraud & Disputes
    fd.dispute_count,
    SAFE_DIVIDE(fd.dispute_count,
                NULLIF(seller_rev.total_orders, 0))   AS dispute_rate,
    fd.fraud_signal_count,
    CASE
      WHEN fd.fraud_signal_count >= 10 THEN 'high'
      WHEN fd.fraud_signal_count >= 3  THEN 'medium'
      ELSE 'low'
    END                                               AS fraud_risk_band,

    -- Buyer quality (Anti-pattern: same buyer LTV subquery repeated inline)
    bq.unique_buyers,
    bq.repeat_buyers,
    bq.avg_buyer_ltv,
    bq.avg_buyer_churn_risk,

    -- Support
    sup.ticket_count,
    SAFE_DIVIDE(sup.escalation_count,
                NULLIF(sup.ticket_count, 0))           AS escalation_rate,
    sup.avg_csat

  FROM `myproject.marketplace.sellers` AS s

  -- ── JOIN 1: category lookup (Anti-pattern: implicit join mixed with explicit) ─
  JOIN `myproject.catalog.categories` AS cat
    ON s.primary_category_id = cat.category_id

  -- ── JOIN 2: geo zone ─────────────────────────────────────────────────────────
  LEFT JOIN `myproject.geo.postal_zones` AS gz
    ON s.postal_code = gz.postal_code

  -- ── JOIN 3: seller revenue aggregate (level-2 subquery) ──────────────────────
  LEFT JOIN (
    -- subq_seller_rev: aggregated from orders + items
    SELECT
      oi_agg.seller_id,
      COUNT(DISTINCT o.order_id)                      AS total_orders,
      SUM(o.gmv)                                      AS total_gmv,
      SUM(o.net_revenue)                              AS net_revenue,
      SUM(o.refund_amount)                            AS total_refunds,
      SUM(oi_agg.gross_margin)                        AS gross_margin,
      AVG(o.gmv)                                      AS avg_order_value,
      SUM(oi_agg.units_sold)                          AS total_units_sold
    FROM `myproject.marketplace.orders` AS o
    -- Anti-pattern: no partition filter on orders (partitioned on created_date)
    JOIN (
      -- subq_item_agg: item-level rollup (level-3 subquery)
      SELECT
        oi.order_id,
        oi.seller_id,
        SUM(oi.quantity)                              AS units_sold,
        SUM(oi.unit_price * oi.quantity)              AS item_revenue,
        SUM((oi.unit_price - oi.cost_price) * oi.quantity) AS gross_margin
      FROM `myproject.marketplace.order_items` AS oi
      -- Anti-pattern: no filter pushed down
      GROUP BY oi.order_id, oi.seller_id
    ) AS oi_agg ON o.order_id = oi_agg.order_id
    WHERE o.status NOT IN ('test', 'cancelled_pre_payment')
    GROUP BY oi_agg.seller_id
  ) AS seller_rev ON s.seller_id = seller_rev.seller_id

  -- ── JOIN 4: fulfillment SLA aggregate (level-2 subquery) ─────────────────────
  LEFT JOIN (
    -- subq_fulfill: join shipments + SLA targets
    SELECT
      sh.seller_id,
      COUNT(CASE WHEN sh.actual_ship_hours <= sla.target_hours THEN 1 END) AS orders_on_time,
      COUNT(CASE WHEN sh.actual_ship_hours >  sla.target_hours THEN 1 END) AS orders_late,
      AVG(GREATEST(0, sh.actual_ship_hours - sla.target_hours))            AS avg_ship_delay_hours
    FROM `myproject.logistics.shipments` AS sh
    JOIN (
      -- subq_sla: carrier SLA targets (level-3 subquery, same as in join_subq_6 — REPEATED)
      SELECT
        carrier_id,
        weight_class,
        destination_zone,
        AVG(target_hours) AS target_hours
      FROM `myproject.logistics.sla_targets`
      GROUP BY carrier_id, weight_class, destination_zone
    ) AS sla ON sh.carrier_id = sla.carrier_id
             AND sh.weight_class = sla.weight_class
             AND sh.destination_zone = sla.destination_zone
    WHERE DATE(sh.shipped_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
    GROUP BY sh.seller_id
  ) AS fulfill ON s.seller_id = fulfill.seller_id

  -- ── JOIN 5: fraud & disputes aggregate (level-2 subquery) ────────────────────
  LEFT JOIN (
    -- subq_fraud_disputes: join disputes + fraud signals
    SELECT
      d.seller_id,
      COUNT(DISTINCT d.dispute_id)                    AS dispute_count,
      COUNT(DISTINCT fs.signal_id)                    AS fraud_signal_count,
      SUM(d.disputed_amount)                          AS total_disputed_amount
    FROM `myproject.payments.disputes` AS d
    LEFT JOIN (
      -- subq_fraud_signals (level-3 subquery, correlated anti-pattern follows below)
      SELECT
        seller_id,
        signal_id,
        signal_type,
        risk_score,
        flagged_at
      FROM `myproject.fraud.signals`
      WHERE DATE(flagged_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 180 DAY)
        -- Anti-pattern: NOT IN blacklist subquery (level-4, correlated)
        AND seller_id NOT IN (
          SELECT seller_id
          FROM `myproject.fraud.blacklist`
          WHERE resolved = TRUE
        )
    ) AS fs ON d.seller_id = fs.seller_id
    WHERE DATE(d.raised_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
    GROUP BY d.seller_id
  ) AS fd ON s.seller_id = fd.seller_id

  -- ── JOIN 6: buyer quality aggregate (level-2 subquery) ───────────────────────
  LEFT JOIN (
    -- subq_buyer_quality: per-seller buyer LTV + churn risk
    -- Anti-pattern: buyer order stats subquery REPEATED here (also appears in JOIN 7 and JOIN 8 inline)
    SELECT
      o.seller_id,
      COUNT(DISTINCT o.buyer_id)                      AS unique_buyers,
      COUNT(DISTINCT CASE WHEN buyer_stats.order_count > 1
                          THEN o.buyer_id END)         AS repeat_buyers,
      AVG(buyer_stats.lifetime_gmv)                   AS avg_buyer_ltv,
      AVG(
        -- Anti-pattern: correlated scalar subquery per buyer in SELECT list
        CASE
          WHEN buyer_stats.days_since_last_order > 120 THEN 80
          WHEN buyer_stats.days_since_last_order >  60 THEN 50
          WHEN buyer_stats.days_since_last_order >  30 THEN 25
          ELSE 10
        END
        + CASE WHEN buyer_stats.order_count = 1 THEN 20 ELSE 0 END
      )                                               AS avg_buyer_churn_risk
    FROM `myproject.marketplace.orders` AS o
    -- Anti-pattern: repeated buyer order stats subquery (identical to subq in JOIN 7)
    LEFT JOIN (
      SELECT
        buyer_id,
        COUNT(DISTINCT order_id)                      AS order_count,
        SUM(gmv)                                      AS lifetime_gmv,
        AVG(gmv)                                      AS avg_order_value,
        MIN(DATE(created_at))                         AS first_order_date,
        MAX(DATE(created_at))                         AS last_order_date,
        DATE_DIFF(CURRENT_DATE(),
                  MAX(DATE(created_at)), DAY)         AS days_since_last_order
      FROM `myproject.marketplace.orders`
      WHERE status NOT IN ('test', 'cancelled_pre_payment')
      -- Anti-pattern: no partition filter
      GROUP BY buyer_id
    ) AS buyer_stats ON o.buyer_id = buyer_stats.buyer_id
    WHERE DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
      AND o.status NOT IN ('test', 'cancelled_pre_payment')
    GROUP BY o.seller_id
  ) AS bq ON s.seller_id = bq.seller_id

  -- ── JOIN 7: support metrics aggregate (level-2 subquery) ─────────────────────
  LEFT JOIN (
    -- subq_support: tickets + escalations per seller
    SELECT
      tk.seller_id,
      COUNT(DISTINCT tk.ticket_id)                    AS ticket_count,
      COUNT(DISTINCT esc.escalation_id)               AS escalation_count,
      AVG(tk.csat_score)                              AS avg_csat,
      MAX(DATE(tk.created_at))                        AS last_ticket_date
    FROM `myproject.support.tickets` AS tk
    LEFT JOIN `myproject.support.escalations` AS esc
      ON tk.ticket_id = esc.ticket_id
    WHERE DATE(tk.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
    GROUP BY tk.seller_id
  ) AS sup ON s.seller_id = sup.seller_id

  -- Anti-pattern: filter on seller status without partition pushdown
  WHERE s.is_active = TRUE
    AND s.account_status != 'suspended'

) AS outer_select

-- ── LEVEL-0 final filter & ordering ──────────────────────────────────────────
WHERE total_gmv IS NOT NULL
  AND total_gmv > 0

ORDER BY
  total_gmv DESC,
  sla_breach_rate DESC
;


-- =============================================================================
-- SECOND STATEMENT: Inventory Risk & Reorder Forecast
-- Anti-patterns: 4-level deep nesting, repeated catalog subquery, implicit join
-- =============================================================================

SELECT
  product_id,
  sku,
  product_name,
  category_name,
  seller_id,
  warehouse_id,
  stock_status,
  available_units,
  reorder_urgency,
  avg_daily_velocity,
  days_of_stock_remaining,
  avg_refund_rate,
  -- Anti-pattern: scalar correlated subquery in SELECT (runs per row)
  (
    SELECT COUNT(*)
    FROM `myproject.payments.disputes` AS d2
    WHERE d2.seller_id = inv_risk.seller_id
      AND DATE(d2.raised_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
  )                                                   AS open_disputes_30d,
  -- Anti-pattern: another correlated subquery
  (
    SELECT AVG(csat_score)
    FROM `myproject.support.tickets` AS t2
    WHERE t2.seller_id = inv_risk.seller_id
      AND DATE(t2.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
  )                                                   AS recent_csat

FROM (

  -- LEVEL 1: inventory risk with velocity calculation
  SELECT
    inv.product_id,
    inv.sku,
    inv.warehouse_id,
    inv.seller_id,
    prod_info.product_name,
    prod_info.category_name,
    prod_info.base_price_usd,

    -- Stock status
    CASE
      WHEN inv.quantity_on_hand = 0                        THEN 'out_of_stock'
      WHEN inv.quantity_on_hand <= inv.reorder_point       THEN 'critical'
      WHEN inv.quantity_on_hand <= inv.reorder_point * 1.5 THEN 'low'
      ELSE 'healthy'
    END                                                    AS stock_status,
    inv.quantity_on_hand - inv.quantity_reserved           AS available_units,
    inv.reorder_point,

    -- Anti-pattern: repeated inline aggregation of sales velocity
    -- (same subquery structure appears in the refund rate subquery below)
    COALESCE(vel.avg_daily_units, 0)                       AS avg_daily_velocity,
    CASE
      WHEN COALESCE(vel.avg_daily_units, 0) = 0 THEN 9999
      ELSE SAFE_DIVIDE(
        inv.quantity_on_hand - inv.quantity_reserved,
        vel.avg_daily_units
      )
    END                                                    AS days_of_stock_remaining,

    CASE
      WHEN SAFE_DIVIDE(inv.quantity_on_hand - inv.quantity_reserved,
                       NULLIF(vel.avg_daily_units, 0)) <= 7  THEN 'urgent'
      WHEN SAFE_DIVIDE(inv.quantity_on_hand - inv.quantity_reserved,
                       NULLIF(vel.avg_daily_units, 0)) <= 14 THEN 'watch'
      ELSE 'ok'
    END                                                    AS reorder_urgency,

    COALESCE(ref_rate.avg_refund_rate, 0)                  AS avg_refund_rate

  FROM `myproject.marketplace.listings` AS inv

  -- ── JOIN A: product metadata (level-2 subquery, repeated from JOIN 1 outer_select catalog)
  LEFT JOIN (
    -- subq_prod_info: joins catalog + categories (level-2, REPEATED — same logic as outer_select cat join)
    SELECT
      p.product_id,
      p.sku,
      p.product_name,
      p.base_price_usd,
      p.weight_grams,
      cat.category_name,
      cat.category_id
    FROM `myproject.catalog.products` AS p
    -- Anti-pattern: implicit join with comma instead of explicit JOIN
    , `myproject.catalog.categories` AS cat
    WHERE p.category_id = cat.category_id
      AND p.is_active = TRUE
  ) AS prod_info ON inv.product_id = prod_info.product_id

  -- ── JOIN B: sales velocity (level-2 subquery)
  LEFT JOIN (
    -- subq_velocity: 30-day sales rate per product+warehouse
    SELECT
      oi.product_id,
      sh.origin_warehouse_id                              AS warehouse_id,
      COUNT(DISTINCT o.order_id) / 30.0                  AS avg_daily_units
    FROM `myproject.marketplace.orders` AS o
    JOIN `myproject.marketplace.order_items` AS oi ON o.order_id = oi.order_id
    JOIN (
      -- subq_shipped_orders (level-3 subquery): only completed shipments
      SELECT DISTINCT order_id, origin_warehouse_id
      FROM `myproject.logistics.shipments`
      WHERE DATE(shipped_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
        AND delivery_status = 'delivered'
    ) AS sh ON o.order_id = sh.order_id
    WHERE DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
      AND o.status = 'completed'
    GROUP BY oi.product_id, sh.origin_warehouse_id
  ) AS vel ON inv.product_id = vel.product_id
           AND inv.warehouse_id = vel.warehouse_id

  -- ── JOIN C: refund rate per product (level-2 subquery)
  LEFT JOIN (
    -- subq_refund_rate: refunds joined through orders + items (level-2)
    SELECT
      oi.product_id,
      SAFE_DIVIDE(
        COUNT(DISTINCT rf.refund_id),
        NULLIF(COUNT(DISTINCT oi.order_id), 0)
      )                                                   AS avg_refund_rate
    FROM `myproject.marketplace.order_items` AS oi
    LEFT JOIN (
      -- subq_refunds_clean (level-3): validated refunds only
      SELECT
        rf.refund_id,
        rf.order_id,
        rf.refund_amount,
        rf.reason
      FROM `myproject.payments.refunds` AS rf
      WHERE DATE(rf.refund_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
        -- Anti-pattern: NOT IN correlated subquery on blacklisted orders (level-4)
        AND rf.order_id NOT IN (
          SELECT order_id
          FROM `myproject.payments.disputes`
          WHERE outcome = 'fraudulent'
        )
    ) AS rf ON oi.order_id = rf.order_id
    GROUP BY oi.product_id
  ) AS ref_rate ON inv.product_id = ref_rate.product_id

  WHERE inv.is_active = TRUE

) AS inv_risk

ORDER BY
  reorder_urgency DESC,
  days_of_stock_remaining ASC,
  avg_daily_velocity DESC
;


-- =============================================================================
-- THIRD STATEMENT: Buyer Cohort Retention & LTV Ladder
-- Anti-patterns: 3+ levels deep, repeated buyer stats subquery (3rd occurrence),
--                subquery_in_select, no_alias on derived table
-- =============================================================================

SELECT
  cohort_month,
  acquisition_channel,
  buyer_tier,
  cohort_size,
  retained_30d,
  retained_60d,
  retained_90d,
  SAFE_DIVIDE(retained_30d, NULLIF(cohort_size, 0)) AS retention_rate_30d,
  SAFE_DIVIDE(retained_60d, NULLIF(cohort_size, 0)) AS retention_rate_60d,
  SAFE_DIVIDE(retained_90d, NULLIF(cohort_size, 0)) AS retention_rate_90d,
  avg_ltv_at_30d,
  avg_ltv_at_60d,
  avg_ltv_at_90d,
  avg_ltv_lifetime,
  -- Anti-pattern: subquery_in_select (runs per row)
  (
    SELECT COUNT(DISTINCT dispute_id)
    FROM `myproject.payments.disputes`
    WHERE buyer_id IN (
      SELECT buyer_id FROM `myproject.marketplace.buyers`
      WHERE DATE_TRUNC(DATE(first_order_date), MONTH) = cohort_rollup.cohort_month
    )
    AND DATE(raised_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
  )                                                   AS cohort_open_disputes

FROM (

  -- LEVEL 1: cohort rollup
  SELECT
    DATE_TRUNC(b.first_order_date, MONTH)             AS cohort_month,
    b.acquisition_channel,
    CASE
      WHEN lifetime_stats.lifetime_gmv >= 1000 THEN 'high_value'
      WHEN lifetime_stats.lifetime_gmv >= 250  THEN 'mid_value'
      ELSE 'low_value'
    END                                               AS buyer_tier,
    COUNT(DISTINCT b.buyer_id)                        AS cohort_size,

    -- Retention counts
    COUNT(DISTINCT CASE WHEN lifetime_stats.days_to_second_order <= 30
                        THEN b.buyer_id END)           AS retained_30d,
    COUNT(DISTINCT CASE WHEN lifetime_stats.days_to_second_order <= 60
                        THEN b.buyer_id END)           AS retained_60d,
    COUNT(DISTINCT CASE WHEN lifetime_stats.days_to_second_order <= 90
                        THEN b.buyer_id END)           AS retained_90d,

    -- LTV at cohort windows
    AVG(CASE WHEN lifetime_stats.days_to_second_order <= 30
             THEN lifetime_stats.gmv_first_30d END)   AS avg_ltv_at_30d,
    AVG(CASE WHEN lifetime_stats.days_to_second_order <= 60
             THEN lifetime_stats.gmv_first_60d END)   AS avg_ltv_at_60d,
    AVG(CASE WHEN lifetime_stats.days_to_second_order <= 90
             THEN lifetime_stats.gmv_first_90d END)   AS avg_ltv_at_90d,
    AVG(lifetime_stats.lifetime_gmv)                  AS avg_ltv_lifetime

  FROM `myproject.marketplace.buyers` AS b

  -- ── Anti-pattern: repeated buyer order stats subquery (3rd occurrence across statements)
  LEFT JOIN (
    -- subq_lifetime_stats (level-2): buyer order history
    SELECT
      o.buyer_id,
      COUNT(DISTINCT o.order_id)                      AS order_count,
      SUM(o.gmv)                                      AS lifetime_gmv,
      MIN(DATE(o.created_at))                         AS first_order_date,
      MAX(DATE(o.created_at))                         AS last_order_date,
      DATE_DIFF(CURRENT_DATE(),
                MAX(DATE(o.created_at)), DAY)         AS days_since_last_order,

      -- LTV windows
      SUM(CASE WHEN DATE_DIFF(DATE(o.created_at),
                              MIN(DATE(o.created_at)) OVER (PARTITION BY o.buyer_id),
                              DAY) <= 30
               THEN o.gmv ELSE 0 END)                 AS gmv_first_30d,
      SUM(CASE WHEN DATE_DIFF(DATE(o.created_at),
                              MIN(DATE(o.created_at)) OVER (PARTITION BY o.buyer_id),
                              DAY) <= 60
               THEN o.gmv ELSE 0 END)                 AS gmv_first_60d,
      SUM(CASE WHEN DATE_DIFF(DATE(o.created_at),
                              MIN(DATE(o.created_at)) OVER (PARTITION BY o.buyer_id),
                              DAY) <= 90
               THEN o.gmv ELSE 0 END)                 AS gmv_first_90d,

      -- Days to second order (retention signal)
      CASE WHEN COUNT(DISTINCT o.order_id) > 1
           THEN DATE_DIFF(
             (SELECT MIN(DATE(o2.created_at))
              FROM `myproject.marketplace.orders` AS o2
              WHERE o2.buyer_id = o.buyer_id
                AND DATE(o2.created_at) > MIN(DATE(o.created_at)) OVER (PARTITION BY o.buyer_id)
              ),
             MIN(DATE(o.created_at)) OVER (PARTITION BY o.buyer_id),
             DAY
           )
           ELSE NULL
      END                                             AS days_to_second_order

    FROM `myproject.marketplace.orders` AS o
    WHERE o.status NOT IN ('test', 'cancelled_pre_payment')
    -- Anti-pattern: no partition filter
    GROUP BY o.buyer_id
  ) AS lifetime_stats ON b.buyer_id = lifetime_stats.buyer_id

  WHERE b.is_active = TRUE
    AND b.first_order_date IS NOT NULL

  GROUP BY
    DATE_TRUNC(b.first_order_date, MONTH),
    b.acquisition_channel,
    buyer_tier

) AS cohort_rollup

ORDER BY
  cohort_month DESC,
  avg_ltv_lifetime DESC
;
