-- ============================================================
-- TEST: Non-CTE Multi-Statement Marketplace Operations
-- CHUNKER PATH: non-CTE (no WITH -> subquery_map.json)
-- STATEMENTS: 3
-- ANTI-PATTERNS INCLUDED:
--   Statement 1 - Seller Payout Reconciliation:
--     1. Three scalar correlated subqueries in SELECT list
--     2. Missing partition filter on orders (500M rows)
--     3. NOT IN (SELECT ...) for blacklist exclusion
--   Statement 2 - GMV Attribution by Channel:
--     4. CROSS JOIN repeated 3x on channels lookup table
--     5. orders scanned 3x (once per subquery block)
--     6. Missing partition filter on logistics (300M rows)
--   Statement 3 - Return and Refund Analytics:
--     7. order_items (2B rows) scanned 3x with no partition filter
--     8. Missing partition filter on refunds and disputes
--     9. 3-level deep nesting in product_rollup subquery
-- ============================================================
--
-- TABLES:
--   marketplace.sellers         ~2M rows    partitioned on created_at
--   marketplace.orders          ~500M rows  partitioned on created_at
--   marketplace.order_items     ~2B rows    partitioned on created_at
--   marketplace.payments        ~600M rows  partitioned on paid_at
--   marketplace.refunds         ~50M rows   partitioned on refund_date
--   marketplace.disputes        ~10M rows   partitioned on raised_at
--   marketplace.promotions      ~5M rows    partitioned on start_date
--   marketplace.channels        ~100 rows   (small lookup, no partition)
--   marketplace.logistics       ~300M rows  partitioned on shipped_at
--   compliance.blacklist        ~50K rows   (static, no partition)
--   catalog.products            ~10M rows   partitioned on listed_at
-- DIALECT: BigQuery standard SQL

-- ============================================================
-- STATEMENT: seller_payout_reconciliation
-- ============================================================

SELECT
  s.seller_id,
  s.seller_name,
  s.country,
  s.tier,
  -- ANTI-PATTERN 1a: correlated scalar subquery (600M row payments table, per seller row)
  -- Fix: pre-aggregate payments_30d as TEMP TABLE, LEFT JOIN here
  (
    SELECT SUM(p.net_amount)
    FROM `myproject.marketplace.payments` p
    WHERE p.seller_id = s.seller_id
      AND DATE(p.paid_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
      AND p.status = 'settled'
  ) AS settled_amount_30d,
  -- ANTI-PATTERN 1b: second correlated scalar subquery (500M row orders table, per seller row)
  -- Fix: pre-aggregate completed_orders_30d as TEMP TABLE, LEFT JOIN here
  (
    SELECT COUNT(DISTINCT o.order_id)
    FROM `myproject.marketplace.orders` o
    WHERE o.seller_id = s.seller_id
      AND DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
      AND o.status = 'completed'
  ) AS completed_orders_30d,
  -- ANTI-PATTERN 1c: third correlated scalar subquery (10M row disputes table, per seller row)
  -- Fix: pre-aggregate seller_dispute_rate as TEMP TABLE, LEFT JOIN here
  (
    SELECT SAFE_DIVIDE(
      COUNT(CASE WHEN d.outcome = 'lost' THEN 1 END),
      COUNT(*)
    )
    FROM `myproject.marketplace.disputes` d
    WHERE d.seller_id = s.seller_id
      AND DATE(d.raised_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
  ) AS dispute_loss_rate_90d,
  gmv_summary.gmv_365d,
  gmv_summary.avg_order_value,
  gmv_summary.order_count_365d
FROM `myproject.marketplace.sellers` s
JOIN (
  -- ANTI-PATTERN 2: no partition filter on 500M row orders table
  -- Fix: WHERE DATE(created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
  SELECT
    seller_id,
    SUM(gross_amount)     AS gmv_365d,
    AVG(gross_amount)     AS avg_order_value,
    COUNT(DISTINCT order_id) AS order_count_365d
  FROM `myproject.marketplace.orders`
  WHERE status NOT IN ('cancelled', 'test')
  GROUP BY seller_id
) AS gmv_summary ON s.seller_id = gmv_summary.seller_id
-- ANTI-PATTERN 3: NOT IN (SELECT ...) for blacklist check
-- Fix: LEFT JOIN compliance.blacklist ON ... WHERE blacklist.seller_id IS NULL
WHERE s.seller_id NOT IN (
  SELECT seller_id
  FROM `myproject.compliance.blacklist`
  WHERE is_active = TRUE
)
  AND s.status = 'active'
ORDER BY settled_amount_30d DESC
LIMIT 1000;

-- ============================================================
-- STATEMENT: gmv_attribution_by_channel
-- ============================================================

SELECT
  channel_rollup.channel_name,
  channel_rollup.channel_type,
  channel_rollup.total_gmv,
  channel_rollup.order_count,
  channel_rollup.unique_buyers,
  promo_impact.promo_gmv,
  promo_impact.promo_orders,
  SAFE_DIVIDE(promo_impact.promo_gmv, channel_rollup.total_gmv) AS promo_attach_rate,
  logistics_sla.on_time_rate,
  logistics_sla.avg_delivery_days
FROM (
  -- ANTI-PATTERN 4a: CROSS JOIN on channels (should be INNER JOIN ON o.channel_id = ch.channel_id)
  -- ANTI-PATTERN 5a: first scan of orders (500M rows, 90-day filter applied but table fully scanned)
  SELECT
    ch.channel_name,
    ch.channel_type,
    SUM(o.gross_amount)          AS total_gmv,
    COUNT(DISTINCT o.order_id)   AS order_count,
    COUNT(DISTINCT o.buyer_id)   AS unique_buyers
  FROM `myproject.marketplace.orders` o
  CROSS JOIN `myproject.marketplace.channels` ch
  WHERE o.channel_id = ch.channel_id
    AND DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
    AND o.status NOT IN ('cancelled', 'test')
  GROUP BY ch.channel_name, ch.channel_type
) AS channel_rollup
LEFT JOIN (
  -- ANTI-PATTERN 4b: CROSS JOIN repeated (second occurrence, same channels table)
  -- ANTI-PATTERN 5b: second full scan of orders (same 90-day window, no dedup)
  SELECT
    ch.channel_name,
    SUM(o.gross_amount)        AS promo_gmv,
    COUNT(DISTINCT o.order_id) AS promo_orders
  FROM `myproject.marketplace.orders` o
  CROSS JOIN `myproject.marketplace.channels` ch
  JOIN `myproject.marketplace.promotions` pr
    ON o.promotion_id = pr.promotion_id
  WHERE o.channel_id = ch.channel_id
    AND DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
    AND o.status NOT IN ('cancelled', 'test')
    AND pr.is_active = TRUE
  GROUP BY ch.channel_name
) AS promo_impact ON channel_rollup.channel_name = promo_impact.channel_name
LEFT JOIN (
  -- ANTI-PATTERN 4c: CROSS JOIN repeated (third occurrence, same channels table)
  -- ANTI-PATTERN 5c: third scan of orders (via logistics join)
  -- ANTI-PATTERN 6: no partition filter on logistics (300M rows)
  -- Fix: WHERE DATE(l.shipped_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
  SELECT
    ch.channel_name,
    SAFE_DIVIDE(
      COUNTIF(DATE_DIFF(DATE(l.delivered_at), DATE(l.promised_by), DAY) <= 0),
      COUNT(*)
    ) AS on_time_rate,
    AVG(DATE_DIFF(DATE(l.delivered_at), DATE(l.shipped_at), DAY)) AS avg_delivery_days
  FROM `myproject.marketplace.logistics` l
  CROSS JOIN `myproject.marketplace.channels` ch
  JOIN `myproject.marketplace.orders` o ON l.order_id = o.order_id
  WHERE l.channel_id = ch.channel_id
  GROUP BY ch.channel_name
) AS logistics_sla ON channel_rollup.channel_name = logistics_sla.channel_name
ORDER BY channel_rollup.total_gmv DESC;

-- ============================================================
-- STATEMENT: return_refund_analytics
-- ============================================================

SELECT
  product_rollup.product_id,
  product_rollup.product_name,
  product_rollup.category,
  product_rollup.units_sold,
  product_rollup.gross_revenue,
  refund_summary.refund_count,
  refund_summary.refund_value,
  SAFE_DIVIDE(refund_summary.refund_count, product_rollup.units_sold)       AS refund_rate,
  dispute_summary.dispute_count,
  dispute_summary.fraudulent_count,
  SAFE_DIVIDE(dispute_summary.fraudulent_count, dispute_summary.dispute_count) AS fraud_rate
FROM (
  -- ANTI-PATTERN 9: 3-level deep nesting
  -- ANTI-PATTERN 7a: first scan of order_items (2B rows, no partition filter)
  SELECT
    p.product_id,
    p.product_name,
    p.category,
    SUM(oi.quantity)                      AS units_sold,
    SUM(oi.unit_price * oi.quantity)      AS gross_revenue
  FROM (
    SELECT
      oi.product_id,
      oi.quantity,
      oi.unit_price,
      oi.order_id
    FROM `myproject.marketplace.order_items` oi
    JOIN `myproject.marketplace.orders` o
      ON oi.order_id = o.order_id
    -- Missing: AND DATE(o.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
    WHERE o.status = 'completed'
  ) AS oi_completed
  JOIN `myproject.catalog.products` p ON oi_completed.product_id = p.product_id
  GROUP BY p.product_id, p.product_name, p.category
) AS product_rollup
LEFT JOIN (
  -- ANTI-PATTERN 7b: second full scan of order_items (2B rows, same table)
  -- ANTI-PATTERN 8a: no partition filter on refunds (50M rows)
  SELECT
    oi.product_id,
    COUNT(DISTINCT r.refund_id) AS refund_count,
    SUM(r.refund_amount)        AS refund_value
  FROM `myproject.marketplace.refunds` r
  JOIN `myproject.marketplace.order_items` oi
    ON r.order_id = oi.order_id
  -- Missing: WHERE DATE(r.refund_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
  GROUP BY oi.product_id
) AS refund_summary ON product_rollup.product_id = refund_summary.product_id
LEFT JOIN (
  -- ANTI-PATTERN 7c: third full scan of order_items (2B rows, same table)
  -- ANTI-PATTERN 8b: no partition filter on disputes (10M rows)
  SELECT
    oi.product_id,
    COUNT(DISTINCT d.dispute_id)                                                AS dispute_count,
    COUNT(DISTINCT CASE WHEN d.outcome = 'fraudulent' THEN d.dispute_id END)    AS fraudulent_count
  FROM `myproject.marketplace.disputes` d
  JOIN `myproject.marketplace.order_items` oi
    ON d.order_id = oi.order_id
  -- Missing: WHERE DATE(d.raised_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
  GROUP BY oi.product_id
) AS dispute_summary ON product_rollup.product_id = dispute_summary.product_id
WHERE product_rollup.units_sold > 100
ORDER BY refund_rate DESC;
