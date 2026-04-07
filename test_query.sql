SELECT
    final.customer_id,
    final.customer_name,
    final.customer_segment,
    final.region,
    final.total_orders,
    final.total_revenue,
    final.avg_order_value,
    final.first_order_date,
    final.last_order_date,
    final.days_since_last_order,
    final.lifetime_days,
    final.order_frequency,
    final.top_category,
    final.top_category_revenue,
    final.refund_count,
    final.refund_amount,
    final.net_revenue,
    final.support_tickets,
    final.avg_ticket_resolution_hours,
    final.nps_score,
    final.churn_risk_score,
    final.predicted_ltv,
    final.acquisition_channel,
    final.acquisition_campaign,
    final.acquisition_cost,
    final.roi

FROM (

    SELECT
        base.*,
        ROUND(base.total_revenue - COALESCE(refunds.refund_amount, 0), 2)         AS net_revenue,
        COALESCE(support.support_tickets, 0)                                        AS support_tickets,
        COALESCE(support.avg_ticket_resolution_hours, 0)                            AS avg_ticket_resolution_hours,
        COALESCE(nps.nps_score, -999)                                               AS nps_score,
        ROUND(
            (COALESCE(refunds.refund_amount, 0) / NULLIF(base.total_revenue, 0)) * 0.4
            + (COALESCE(support.support_tickets, 0) / 10.0) * 0.3
            + (CASE WHEN DATE_DIFF(CURRENT_DATE(), base.last_order_date, DAY) > 180 THEN 1 ELSE 0 END) * 0.3
        , 4)                                                                         AS churn_risk_score,
        COALESCE(ltv.predicted_ltv, 0)                                              AS predicted_ltv,
        COALESCE(acq.acquisition_channel, 'unknown')                                AS acquisition_channel,
        COALESCE(acq.acquisition_campaign, 'unknown')                               AS acquisition_campaign,
        COALESCE(acq.acquisition_cost, 0)                                           AS acquisition_cost,
        ROUND(
            (base.total_revenue - COALESCE(acq.acquisition_cost, 0))
            / NULLIF(acq.acquisition_cost, 0)
        , 4)                                                                         AS roi

    FROM (

        SELECT
            c.customer_id,
            c.customer_name,
            c.customer_segment,
            c.region,
            COUNT(DISTINCT o.order_id)                                              AS total_orders,
            ROUND(SUM(o.order_value), 2)                                            AS total_revenue,
            ROUND(AVG(o.order_value), 2)                                            AS avg_order_value,
            MIN(o.order_date)                                                        AS first_order_date,
            MAX(o.order_date)                                                        AS last_order_date,
            DATE_DIFF(CURRENT_DATE(), MAX(o.order_date), DAY)                       AS days_since_last_order,
            DATE_DIFF(MAX(o.order_date), MIN(o.order_date), DAY)                    AS lifetime_days,
            ROUND(
                COUNT(DISTINCT o.order_id)
                / NULLIF(DATE_DIFF(MAX(o.order_date), MIN(o.order_date), DAY), 0)
            , 4)                                                                     AS order_frequency,
            top_cat.category_name                                                   AS top_category,
            top_cat.category_revenue                                                AS top_category_revenue

        FROM `project.dataset.customers` c
        LEFT JOIN `project.dataset.orders` o
            ON c.customer_id = o.customer_id
        LEFT JOIN (
            SELECT
                oi.customer_id,
                oi.category_name,
                SUM(oi.item_revenue) AS category_revenue,
                ROW_NUMBER() OVER (
                    PARTITION BY oi.customer_id
                    ORDER BY SUM(oi.item_revenue) DESC
                ) AS rn
            FROM (
                SELECT
                    o2.customer_id,
                    p.category_name,
                    SUM(oi2.quantity * oi2.unit_price) AS item_revenue
                FROM `project.dataset.order_items` oi2
                JOIN `project.dataset.orders` o2
                    ON oi2.order_id = o2.order_id
                JOIN `project.dataset.products` p
                    ON oi2.product_id = p.product_id
                GROUP BY
                    o2.customer_id,
                    p.category_name
            ) oi
            GROUP BY
                oi.customer_id,
                oi.category_name
        ) top_cat
            ON c.customer_id = top_cat.customer_id
            AND top_cat.rn = 1

        GROUP BY
            c.customer_id,
            c.customer_name,
            c.customer_segment,
            c.region,
            top_cat.category_name,
            top_cat.category_revenue

    ) base

    LEFT JOIN (

        SELECT
            r.customer_id,
            COUNT(r.refund_id)          AS refund_count,
            SUM(r.refund_amount)        AS refund_amount
        FROM `project.dataset.refunds` r
        WHERE r.status = 'APPROVED'
        GROUP BY r.customer_id

    ) refunds
        ON base.customer_id = refunds.customer_id

    LEFT JOIN (

        SELECT
            t.customer_id,
            COUNT(t.ticket_id)                                          AS support_tickets,
            AVG(
                TIMESTAMP_DIFF(t.resolved_at, t.created_at, HOUR)
            )                                                           AS avg_ticket_resolution_hours
        FROM `project.dataset.support_tickets` t
        WHERE t.status = 'RESOLVED'
        GROUP BY t.customer_id

    ) support
        ON base.customer_id = support.customer_id

    LEFT JOIN (

        SELECT
            n.customer_id,
            AVG(n.score) AS nps_score
        FROM `project.dataset.nps_responses` n
        GROUP BY n.customer_id

    ) nps
        ON base.customer_id = nps.customer_id

    LEFT JOIN (

        SELECT
            lm.customer_id,
            ROUND(
                lm.avg_order_value * lm.order_frequency * lm.predicted_active_months
            , 2) AS predicted_ltv
        FROM (
            SELECT
                o3.customer_id,
                AVG(o3.order_value)                                                 AS avg_order_value,
                COUNT(DISTINCT o3.order_id)
                    / NULLIF(DATE_DIFF(MAX(o3.order_date), MIN(o3.order_date), DAY), 0) AS order_frequency,
                CASE
                    WHEN DATE_DIFF(CURRENT_DATE(), MAX(o3.order_date), DAY) < 30  THEN 24
                    WHEN DATE_DIFF(CURRENT_DATE(), MAX(o3.order_date), DAY) < 90  THEN 12
                    WHEN DATE_DIFF(CURRENT_DATE(), MAX(o3.order_date), DAY) < 180 THEN 6
                    ELSE 3
                END AS predicted_active_months
            FROM `project.dataset.orders` o3
            GROUP BY o3.customer_id
        ) lm

    ) ltv
        ON base.customer_id = ltv.customer_id

    LEFT JOIN (

        SELECT
            a.customer_id,
            a.channel         AS acquisition_channel,
            a.campaign_name   AS acquisition_campaign,
            a.cost            AS acquisition_cost
        FROM (
            SELECT
                *,
                ROW_NUMBER() OVER (
                    PARTITION BY customer_id
                    ORDER BY event_timestamp ASC
                ) AS rn
            FROM `project.dataset.acquisition_events`
        ) a
        WHERE a.rn = 1

    ) acq
        ON base.customer_id = acq.customer_id

) final

WHERE
    final.total_orders > 0
    AND final.total_revenue > 0

ORDER BY
    final.net_revenue DESC,
    final.churn_risk_score DESC