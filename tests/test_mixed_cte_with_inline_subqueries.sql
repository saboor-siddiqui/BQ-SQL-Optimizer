-- ============================================================
-- TEST: Mixed Structure — CTE WITH Inline Subqueries Inside CTE Bodies
-- CHUNKER PATH: mixed (starts WITH -> CTEs detected, plus inline subqueries inside CTEs)
-- STATEMENTS: 1
-- ANTI-PATTERNS INCLUDED:
--   1. Inline FROM (SELECT ...) subquery inside a CTE body (deep nesting inside CTE)
--   2. Inline JOIN (SELECT ...) subquery inside a CTE body
--   3. NOT IN (SELECT ...) inside a CTE body
--   4. SELECT * in a CTE that feeds downstream
--   5. Correlated subquery in SELECT inside a CTE
--   6. CROSS JOIN inside a CTE body
--   7. Missing partition filter on impressions (5B rows) inside a CTE
--   8. Window fn + GROUP BY in same CTE (invalid BigQuery)
--   9. Repeated ad_spend subquery appearing in two separate CTE bodies
--  10. Implicit comma join inside a CTE body
-- ============================================================
--
-- TABLES:
--   ads.campaigns               ~1M rows     partitioned on start_date
--   ads.ad_groups               ~10M rows    partitioned on created_at
--   ads.impressions             ~5B rows     partitioned on impression_date
--   ads.clicks                  ~500M rows   partitioned on click_date
--   ads.conversions             ~50M rows    partitioned on converted_at
--   ads.ad_spend                ~200M rows   partitioned on spend_date
--   ads.audience_segments       ~5M rows     partitioned on updated_at
--   ads.targeting_rules         ~100K rows   (lookup)
--   crm.customers               ~20M rows    partitioned on created_at
--   crm.customer_segments       ~100 rows    (small lookup)
--   billing.invoices            ~10M rows    partitioned on issued_at
-- DIALECT: BigQuery standard SQL

WITH

-- ANTI-PATTERN 4: SELECT * from impressions (5B rows) with no partition filter
-- Fix: explicit columns + WHERE DATE(impression_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
raw_impressions AS (
  SELECT *
  FROM `myproject.ads.impressions`
),

-- ANTI-PATTERN 1: inline FROM (SELECT ...) subquery inside a CTE body
-- Both the clicks summary and the spend summary are inline rather than promoted
campaign_performance AS (
  SELECT
    c.campaign_id,
    c.campaign_name,
    c.objective,
    c.start_date,
    imp_summary.total_impressions,
    imp_summary.unique_users_reached,
    click_summary.total_clicks,
    click_summary.unique_clickers,
    SAFE_DIVIDE(click_summary.total_clicks, imp_summary.total_impressions) AS ctr
  FROM `myproject.ads.campaigns` c
  -- ANTI-PATTERN 1a: inline FROM subquery (should be promoted to TEMP TABLE)
  JOIN (
    SELECT
      campaign_id,
      COUNT(*)                    AS total_impressions,
      COUNT(DISTINCT user_id)     AS unique_users_reached
    FROM raw_impressions
    GROUP BY campaign_id
  ) AS imp_summary ON c.campaign_id = imp_summary.campaign_id
  -- ANTI-PATTERN 2: inline JOIN subquery (should be promoted to TEMP TABLE)
  LEFT JOIN (
    SELECT
      campaign_id,
      COUNT(*)                AS total_clicks,
      COUNT(DISTINCT user_id) AS unique_clickers
    FROM `myproject.ads.clicks`
    -- Missing: WHERE DATE(click_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
    GROUP BY campaign_id
  ) AS click_summary ON c.campaign_id = click_summary.campaign_id
  WHERE DATE(c.start_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
),

-- ANTI-PATTERN 9a: first occurrence of ad_spend aggregation (repeated below)
-- ANTI-PATTERN 7: no partition filter on ad_spend (200M rows)
campaign_cost AS (
  SELECT
    campaign_id,
    SUM(spend_amount)   AS total_spend,
    SUM(impressions)    AS bought_impressions,
    AVG(cpm)            AS avg_cpm
  FROM `myproject.ads.ad_spend`
  -- Missing: WHERE DATE(spend_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
  GROUP BY campaign_id
),

-- ANTI-PATTERN 8: window function + GROUP BY in same CTE (invalid in BigQuery)
-- Fix: split into audience_windowed (window pass) + audience_rollup (GROUP BY pass)
audience_metrics AS (
  SELECT
    seg.segment_id,
    seg.segment_name,
    COUNT(DISTINCT aud.user_id)     AS users_in_segment,
    AVG(aud.engagement_score)       AS avg_engagement,
    -- Window function cannot coexist with GROUP BY in BigQuery
    RANK() OVER (
      ORDER BY AVG(aud.engagement_score) DESC
    ) AS engagement_rank,
    SUM(aud.ltv_estimate)           AS segment_ltv
  FROM `myproject.ads.audience_segments` aud
  -- ANTI-PATTERN 10: implicit comma join
  -- Fix: INNER JOIN crm.customer_segments cs ON aud.segment_id = cs.segment_id
  ,`myproject.crm.customer_segments` cs
  JOIN `myproject.ads.targeting_rules` seg ON aud.segment_id = seg.segment_id
  WHERE aud.segment_id = cs.segment_id
    AND DATE(aud.updated_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
  GROUP BY seg.segment_id, seg.segment_name
),

-- ANTI-PATTERN 3: NOT IN (SELECT ...) inside a CTE body
-- Fix: LEFT JOIN billing.invoices ON ... WHERE invoices.campaign_id IS NULL
campaigns_without_invoice AS (
  SELECT
    cp.campaign_id,
    cp.campaign_name,
    cp.total_spend,
    cp.avg_cpm
  FROM campaign_cost cp
  WHERE cp.campaign_id NOT IN (
    SELECT DISTINCT campaign_id
    FROM `myproject.billing.invoices`
    WHERE DATE(issued_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 60 DAY)
      AND status = 'sent'
  )
),

-- ANTI-PATTERN 5: correlated scalar subquery inside a CTE SELECT list
-- Executes once per row against the 20M customer table
-- Fix: pre-aggregate customer_ltv as TEMP TABLE, LEFT JOIN into conversion_summary
conversion_summary AS (
  SELECT
    conv.campaign_id,
    COUNT(DISTINCT conv.conversion_id)      AS total_conversions,
    SUM(conv.conversion_value)              AS total_conversion_value,
    -- Correlated subquery: per conversion lookup into crm.customers (20M rows)
    AVG(
      (
        SELECT cust.lifetime_value
        FROM `myproject.crm.customers` cust
        WHERE cust.user_id = conv.user_id
        LIMIT 1
      )
    ) AS avg_customer_ltv
  FROM `myproject.ads.conversions` conv
  WHERE DATE(conv.converted_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
  GROUP BY conv.campaign_id
),

-- ANTI-PATTERN 6: CROSS JOIN for ad group x segment eligibility
-- Fix: INNER JOIN ON ag.segment_id = am.segment_id
ad_group_segment_fit AS (
  SELECT
    ag.ad_group_id,
    ag.campaign_id,
    ag.ad_group_name,
    am.segment_name,
    am.avg_engagement,
    am.segment_ltv
  FROM `myproject.ads.ad_groups` ag
  CROSS JOIN audience_metrics am
  WHERE ag.target_segment_id = am.segment_id
    AND DATE(ag.created_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
),

-- ANTI-PATTERN 9b: second occurrence of ad_spend aggregation (same logic as campaign_cost)
-- This duplicates the 200M row scan with an identical GROUP BY campaign_id
-- Fix: reference campaign_cost here instead of re-scanning ad_spend
ad_group_spend_breakdown AS (
  SELECT
    ag.campaign_id,
    ag.ad_group_id,
    ag.ad_group_name,
    SUM(sp.spend_amount) AS ad_group_spend
  FROM `myproject.ads.ad_groups` ag
  JOIN (
    -- Identical scan to campaign_cost above: ad_spend, no partition filter
    SELECT
      ad_group_id,
      campaign_id,
      SUM(spend_amount) AS spend_amount
    FROM `myproject.ads.ad_spend`
    -- Missing: WHERE DATE(spend_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)
    GROUP BY ad_group_id, campaign_id
  ) AS sp ON ag.ad_group_id = sp.ad_group_id
  GROUP BY ag.campaign_id, ag.ad_group_id, ag.ad_group_name
)

SELECT
  cp.campaign_id,
  cp.campaign_name,
  cp.objective,
  cp.ctr,
  cc.total_spend,
  cc.avg_cpm,
  conv.total_conversions,
  conv.total_conversion_value,
  conv.avg_customer_ltv,
  SAFE_DIVIDE(conv.total_conversion_value, cc.total_spend) AS roas,
  SAFE_DIVIDE(cc.total_spend, conv.total_conversions)       AS cost_per_conversion,
  am_top.segment_name                                       AS top_segment,
  am_top.avg_engagement                                     AS top_segment_engagement,
  cwi.campaign_id IS NOT NULL                               AS missing_invoice,
  agsb.ad_group_spend
FROM campaign_performance cp
LEFT JOIN campaign_cost cc         ON cp.campaign_id = cc.campaign_id
LEFT JOIN conversion_summary conv  ON cp.campaign_id = conv.campaign_id
LEFT JOIN (
  SELECT campaign_id, segment_name, avg_engagement
  FROM ad_group_segment_fit
  QUALIFY ROW_NUMBER() OVER (PARTITION BY campaign_id ORDER BY avg_engagement DESC) = 1
) AS am_top ON cp.campaign_id = am_top.campaign_id
LEFT JOIN campaigns_without_invoice cwi ON cp.campaign_id = cwi.campaign_id
LEFT JOIN (
  SELECT campaign_id, SUM(ad_group_spend) AS ad_group_spend
  FROM ad_group_spend_breakdown
  GROUP BY campaign_id
) AS agsb ON cp.campaign_id = agsb.campaign_id
WHERE cc.total_spend > 0
ORDER BY roas DESC;
