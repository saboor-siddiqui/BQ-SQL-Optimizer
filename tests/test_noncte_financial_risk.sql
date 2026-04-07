-- ============================================================
-- TEST: Non-CTE Financial Credit Risk Assessment (Single Statement)
-- CHUNKER PATH: non-CTE (no WITH -> subquery_map.json)
-- STATEMENTS: 1
-- NESTING DEPTH: 4 levels
-- ANTI-PATTERNS INCLUDED:
--   1. SELECT * from applicants (10M rows, no partition filter)
--   2. NOT IN (SELECT ...) for banned borrower exclusion
--   3. Window fn + GROUP BY in the same subquery (invalid BigQuery)
--   4. Implicit comma join (FROM a, b) for risk category mapping
--   5. Correlated scalar subquery in SELECT (credit bureau lookup per applicant)
--   6. loan_history table (800M rows) scanned 3x across sibling subqueries
--   7. Missing partition filters throughout (loan_applications, transactions, repayments)
--   8. CROSS JOIN for product eligibility matrix
--   9. 4-level deep nesting overall (applicants -> profiles -> risk_factors -> final_score)
--  10. SELECT * passed downstream through base_applicants
-- ============================================================
--
-- TABLES:
--   lending.loan_applications   ~10M rows    partitioned on submitted_at
--   lending.loan_history        ~800M rows   partitioned on loan_date
--   lending.repayments          ~400M rows   partitioned on payment_date
--   lending.transactions        ~1B rows     partitioned on txn_date
--   lending.credit_bureau       ~50M rows    partitioned on report_date
--   lending.risk_categories     ~50 rows     (small lookup, no partition)
--   lending.product_catalog     ~200 rows    (loan products, no partition)
--   compliance.banned_borrowers ~100K rows   (static)
-- DIALECT: BigQuery standard SQL

SELECT
  final_score.applicant_id,
  final_score.full_name,
  final_score.credit_score_band,
  final_score.total_exposure,
  final_score.default_probability,
  final_score.recommended_limit,
  final_score.eligible_products,
  final_score.monthly_obligation_ratio,
  final_score.delinquency_flag
FROM (
  -- Level 3: assemble risk-scored applicant profile
  SELECT
    risk_factors.applicant_id,
    risk_factors.full_name,
    risk_factors.credit_score_band,
    risk_factors.total_exposure,
    risk_factors.monthly_income,
    risk_factors.dpd_90_count,
    risk_factors.delinquency_flag,
    SAFE_DIVIDE(risk_factors.total_monthly_obligation, risk_factors.monthly_income)
      AS monthly_obligation_ratio,
    CASE
      WHEN risk_factors.dpd_90_count >= 3                                    THEN 0.75
      WHEN risk_factors.credit_score_band = 'subprime'                       THEN 0.45
      WHEN risk_factors.credit_score_band = 'near_prime'
        AND risk_factors.dpd_90_count >= 1                                   THEN 0.30
      WHEN risk_factors.credit_score_band = 'near_prime'                     THEN 0.15
      ELSE 0.05
    END AS default_probability,
    -- ANTI-PATTERN 8: CROSS JOIN for product eligibility (loan products x applicant)
    -- Fix: INNER JOIN product_catalog ON eligibility_min_score <= risk_factors.credit_score_band
    STRING_AGG(DISTINCT pc.product_name ORDER BY pc.product_name)
      AS eligible_products,
    SUM(pc.max_limit * 0.5) AS recommended_limit
  FROM (
    -- Level 2: compute risk factors, ANTI-PATTERN 3 (window + GROUP BY mix)
    SELECT
      borrower_profile.applicant_id,
      borrower_profile.full_name,
      borrower_profile.monthly_income,
      borrower_profile.credit_score_band,
      borrower_profile.total_exposure,
      -- ANTI-PATTERN 3: window function and GROUP BY in the same query level
      -- BigQuery disallows this; must split into windowed pass + aggregate pass
      SUM(borrower_profile.outstanding_balance)    AS total_monthly_obligation,
      MAX(borrower_profile.days_past_due)           AS max_dpd,
      COUNT(CASE WHEN borrower_profile.days_past_due >= 90 THEN 1 END)
        AS dpd_90_count,
      -- Window function cannot coexist with GROUP BY
      RANK() OVER (
        PARTITION BY borrower_profile.credit_score_band
        ORDER BY borrower_profile.total_exposure DESC
      ) AS exposure_rank_within_band,
      CASE WHEN MAX(borrower_profile.days_past_due) >= 90 THEN TRUE ELSE FALSE END
        AS delinquency_flag
    FROM (
      -- Level 1: build borrower profile with anti-patterns
      SELECT
        -- ANTI-PATTERN 1 + 10: SELECT * from base_applicants (set up below)
        -- SELECT * propagates all columns without declaring what is needed
        base.*,
        lh.outstanding_balance,
        lh.days_past_due,
        lh.loan_type,
        lh.origination_date,
        -- ANTI-PATTERN 5: correlated scalar subquery in SELECT (per applicant lookup)
        -- Hits credit_bureau (50M rows) once per applicant row
        -- Fix: pre-aggregate latest_bureau_score as TEMP TABLE, LEFT JOIN here
        (
          SELECT cb.composite_score
          FROM `myproject.lending.credit_bureau` cb
          WHERE cb.applicant_id = base.applicant_id
            AND DATE(cb.report_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 180 DAY)
          ORDER BY cb.report_date DESC
          LIMIT 1
        ) AS latest_bureau_score
      FROM (
        -- ANTI-PATTERN 1: SELECT * from loan_applications, no partition filter
        -- Fix: explicit columns + WHERE DATE(submitted_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
        SELECT *
        FROM `myproject.lending.loan_applications`
        WHERE application_status IN ('approved', 'under_review')
          -- ANTI-PATTERN 2: NOT IN (SELECT ...) for banned borrower exclusion
          -- Fix: LEFT JOIN compliance.banned_borrowers ON ... WHERE banned.applicant_id IS NULL
          AND applicant_id NOT IN (
            SELECT applicant_id
            FROM `myproject.compliance.banned_borrowers`
            WHERE ban_type IN ('fraud', 'default')
          )
      ) AS base
      -- ANTI-PATTERN 6a: first scan of loan_history (800M rows, no partition filter)
      -- Fix: WHERE DATE(loan_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
      JOIN `myproject.lending.loan_history` lh
        ON base.applicant_id = lh.applicant_id
      -- ANTI-PATTERN 7a: no partition filter on loan_history
    ) AS borrower_profile
    -- ANTI-PATTERN 4: implicit comma join for risk_categories
    -- Fix: INNER JOIN lending.risk_categories rc ON borrower_profile.credit_score_band = rc.band_code
    ,`myproject.lending.risk_categories` rc
    WHERE borrower_profile.credit_score_band = rc.band_code
    GROUP BY
      borrower_profile.applicant_id,
      borrower_profile.full_name,
      borrower_profile.monthly_income,
      borrower_profile.credit_score_band,
      borrower_profile.total_exposure
  ) AS risk_factors
  CROSS JOIN `myproject.lending.product_catalog` pc
  WHERE CASE
    WHEN risk_factors.credit_score_band = 'prime'      THEN pc.min_score_required <= 700
    WHEN risk_factors.credit_score_band = 'near_prime' THEN pc.min_score_required <= 620
    ELSE pc.min_score_required <= 550
  END
  GROUP BY
    risk_factors.applicant_id,
    risk_factors.full_name,
    risk_factors.credit_score_band,
    risk_factors.total_exposure,
    risk_factors.monthly_income,
    risk_factors.total_monthly_obligation,
    risk_factors.dpd_90_count,
    risk_factors.delinquency_flag
) AS final_score
-- Inline subquery for repayment behaviour (ANTI-PATTERN 7b + 6b: repeated table, no partition filter)
LEFT JOIN (
  SELECT
    applicant_id,
    COUNT(DISTINCT loan_id)                                              AS active_loans,
    SUM(CASE WHEN payment_status = 'missed' THEN 1 ELSE 0 END)          AS missed_payments_12m,
    SAFE_DIVIDE(
      SUM(CASE WHEN payment_status = 'missed' THEN 1 ELSE 0 END),
      COUNT(*)
    ) AS miss_rate
  FROM `myproject.lending.repayments`
  -- ANTI-PATTERN 7b: no partition filter on repayments (400M rows)
  -- Fix: WHERE DATE(payment_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 365 DAY)
  WHERE loan_id IN (
    -- ANTI-PATTERN 6b: second scan of loan_history for active loan IDs
    SELECT loan_id
    FROM `myproject.lending.loan_history`
    WHERE loan_status = 'active'
  )
  GROUP BY applicant_id
) AS repayment_profile ON final_score.applicant_id = repayment_profile.applicant_id
-- Second correlated table (ANTI-PATTERN 6c: third scan of loan_history)
LEFT JOIN (
  SELECT
    applicant_id,
    COUNT(DISTINCT loan_id) AS total_historical_loans,
    AVG(loan_amount)        AS avg_historical_loan_size,
    MAX(loan_date)          AS most_recent_loan_date
  FROM `myproject.lending.loan_history`
  -- ANTI-PATTERN 7c: no partition filter (third scan of 800M row table)
  -- Fix: WHERE DATE(loan_date) >= DATE_SUB(CURRENT_DATE(), INTERVAL 730 DAY)
  WHERE loan_status IN ('closed', 'paid_off')
  GROUP BY applicant_id
) AS loan_history_summary ON final_score.applicant_id = loan_history_summary.applicant_id
WHERE final_score.default_probability < 0.5
  AND final_score.monthly_obligation_ratio < 0.6
ORDER BY final_score.default_probability ASC, final_score.recommended_limit DESC
LIMIT 5000;
