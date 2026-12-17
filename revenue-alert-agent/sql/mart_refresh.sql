-- Повністю перераховує у вітрині дні з mart_dirty_days. Виконується в одній транзакції.
DELETE FROM mart_daily_revenue WHERE day IN (SELECT day FROM mart_dirty_days);

INSERT INTO mart_daily_revenue
WITH item_refunds AS (
    SELECT order_item_id, sum(refund_amount_usd) AS usd
    FROM order_item_refunds
    GROUP BY 1
)
SELECT
    CAST(o.created_at AS DATE) AS day,
    i.product_id,
    coalesce(s.utm_source, '(none)')      AS utm_source,
    coalesce(s.utm_campaign, '(none)')    AS utm_campaign,
    coalesce(s.device_type, '(unknown)')  AS device_type,
    sum(i.price_usd)                      AS gross_usd,
    coalesce(sum(r.usd), 0)               AS refunds_usd
FROM orders o
JOIN order_items i ON i.order_id = o.order_id
LEFT JOIN website_sessions s ON s.website_session_id = o.website_session_id
LEFT JOIN item_refunds r ON r.order_item_id = i.order_item_id
WHERE CAST(o.created_at AS DATE) IN (SELECT day FROM mart_dirty_days)
GROUP BY ALL;

DELETE FROM mart_dirty_days;
