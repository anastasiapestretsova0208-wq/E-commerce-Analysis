-- Перевірки якості сирих даних. Параметри: $as_of, $freshness_hours, $zero_days_lookback.
-- Один рядок на перевірку: check_name, status, value (кількість проблем), details, overall_status.
-- details потрапляє в Slack, тому англійською.
--   FAIL   дані суперечливі, метрикам вірити не можна
--   STALE  немає нових замовлень довше за $freshness_hours
--   WARN   варто глянути, метрики рахуються
--   OK     решта
-- overall_status = найгірший зі статусів: FAIL > STALE > WARN > OK. FAIL і STALE зупиняють метрики.
WITH pk_duplicates AS (
    SELECT 'orders' AS src, count(*) - count(DISTINCT order_id) AS n FROM orders
    UNION ALL SELECT 'order_items', count(*) - count(DISTINCT order_item_id) FROM order_items
    UNION ALL SELECT 'order_item_refunds', count(*) - count(DISTINCT order_item_refund_id) FROM order_item_refunds
    UNION ALL SELECT 'products', count(*) - count(DISTINCT product_id) FROM products
    UNION ALL SELECT 'website_sessions', count(*) - count(DISTINCT website_session_id) FROM website_sessions
    UNION ALL SELECT 'website_pageviews', count(*) - count(DISTINCT website_pageview_id) FROM website_pageviews
),
null_keys AS (
    SELECT 'orders' AS src, count(*) AS n FROM orders
    WHERE order_id IS NULL OR website_session_id IS NULL OR user_id IS NULL OR primary_product_id IS NULL
    UNION ALL SELECT 'order_items', count(*) FROM order_items
    WHERE order_item_id IS NULL OR order_id IS NULL OR product_id IS NULL
    UNION ALL SELECT 'order_item_refunds', count(*) FROM order_item_refunds
    WHERE order_item_refund_id IS NULL OR order_item_id IS NULL OR order_id IS NULL
    UNION ALL SELECT 'products', count(*) FROM products WHERE product_id IS NULL
    UNION ALL SELECT 'website_sessions', count(*) FROM website_sessions
    WHERE website_session_id IS NULL OR user_id IS NULL
    UNION ALL SELECT 'website_pageviews', count(*) FROM website_pageviews
    WHERE website_pageview_id IS NULL OR website_session_id IS NULL
),
negative_amounts AS (
    SELECT 'orders' AS src, count(*) AS n FROM orders WHERE price_usd < 0 OR cogs_usd < 0
    UNION ALL SELECT 'order_items', count(*) FROM order_items WHERE price_usd < 0 OR cogs_usd < 0
    UNION ALL SELECT 'order_item_refunds', count(*) FROM order_item_refunds WHERE refund_amount_usd < 0
),
items_without_order AS (
    SELECT i.order_id FROM order_items i ANTI JOIN orders o ON o.order_id = i.order_id
),
orphan_refunds AS (
    SELECT r.order_item_id FROM order_item_refunds r ANTI JOIN order_items i ON i.order_item_id = r.order_item_id
),
order_days AS (
    SELECT CAST(created_at AS DATE) AS day, sum(price_usd) AS usd FROM orders GROUP BY 1
),
item_days AS (
    SELECT CAST(created_at AS DATE) AS day, sum(price_usd) AS usd FROM order_items GROUP BY 1
),
day_mismatches AS (
    SELECT day, coalesce(o.usd, 0) AS orders_usd, coalesce(i.usd, 0) AS items_usd
    FROM order_days o
    FULL JOIN item_days i USING (day)
    WHERE coalesce(o.usd, 0) <> coalesce(i.usd, 0)
),
zero_days AS (
    -- Лише $zero_days_lookback днів до as-of і лише між першим та останнім замовленням.
    -- Старі прогалини не показуємо, щоб не ховати нові. Хвіст без замовлень ловить freshness.
    SELECT d.day
    FROM (
        SELECT CAST(unnest(generate_series(min(day), max(day), INTERVAL 1 DAY)) AS DATE) AS day FROM order_days
    ) d
    ANTI JOIN order_days o ON o.day = d.day
    WHERE d.day < CAST($as_of AS DATE)
      AND d.day >= CAST($as_of AS DATE) - CAST($zero_days_lookback AS INTEGER)
),
last_seen AS (
    SELECT
        (SELECT max(created_at) FROM orders) AS last_order_at,
        (SELECT max(created_at) FROM website_sessions) AS last_session_at
),
freshness AS (
    -- Системна дата не використовується. «Зараз» = початок дня as-of або остання сесія на сайті, що пізніше.
    -- Сесії потрібні, бо типовий as-of сам дорівнює даті останнього замовлення і ніколи б не застарів.
    -- Якщо є замовлення, пізніші за день as-of (звіт за минулу дату), дані свіжі.
    SELECT
        last_order_at,
        CASE
            WHEN last_order_at >= CAST($as_of AS DATE) + 1 THEN 0
            ELSE greatest(0, date_diff('minute', last_order_at,
                greatest(CAST(CAST($as_of AS DATE) AS TIMESTAMP), coalesce(last_session_at, last_order_at))) / 60.0)
        END AS hours
    FROM last_seen
),
results AS (
    SELECT 1 AS pos, 'pk_unique' AS check_name, CASE WHEN sum(n) > 0 THEN 'FAIL' ELSE 'OK' END AS status,
        sum(n) AS value, string_agg(src || ': ' || n, ', ' ORDER BY src) FILTER (n > 0) AS details
    FROM pk_duplicates
    UNION ALL
    SELECT 2, 'null_keys', CASE WHEN sum(n) > 0 THEN 'FAIL' ELSE 'OK' END,
        sum(n), string_agg(src || ': ' || n, ', ' ORDER BY src) FILTER (n > 0)
    FROM null_keys
    UNION ALL
    SELECT 3, 'negative_amounts', CASE WHEN sum(n) > 0 THEN 'FAIL' ELSE 'OK' END,
        sum(n), string_agg(src || ': ' || n, ', ' ORDER BY src) FILTER (n > 0)
    FROM negative_amounts
    UNION ALL
    SELECT 4, 'items_without_order', CASE WHEN count(*) > 0 THEN 'FAIL' ELSE 'OK' END,
        count(*), 'order_id: ' || array_to_string(min(order_id, 5), ', ')
    FROM items_without_order
    UNION ALL
    SELECT 5, 'daily_totals_match', CASE WHEN count(*) > 0 THEN 'FAIL' ELSE 'OK' END,
        count(*), 'latest days: ' || array_to_string(max_by(
            strftime(day, '%b %-d, %Y') || format(' (orders ${:,.2f}, items ${:,.2f})',
                CAST(orders_usd AS DOUBLE), CAST(items_usd AS DOUBLE)), day, 5), '; ')
    FROM day_mismatches
    UNION ALL
    SELECT 6, 'freshness',
        CASE WHEN last_order_at IS NULL OR hours > $freshness_hours THEN 'STALE' ELSE 'OK' END,
        CAST(floor(hours) AS BIGINT),
        'last order: ' || coalesce(strftime(last_order_at, '%b %-d, %Y %H:%M'), 'none')
    FROM freshness
    UNION ALL
    SELECT 7, 'zero_order_days', CASE WHEN count(*) > 0 THEN 'WARN' ELSE 'OK' END,
        count(*), 'latest days: ' || array_to_string(max_by(strftime(day, '%b %-d, %Y'), day, 5), '; ')
    FROM zero_days
    UNION ALL
    -- Повернення може прийти раніше за свою позицію замовлення. Це лічильник, а не помилка.
    SELECT 8, 'orphan_refunds', 'OK',
        count(*), 'order_item_id: ' || array_to_string(min(order_item_id, 5), ', ')
    FROM orphan_refunds
)
SELECT
    check_name,
    status,
    CAST(value AS BIGINT) AS value,
    details,
    CASE
        WHEN bool_or(status = 'FAIL') OVER () THEN 'FAIL'
        WHEN bool_or(status = 'STALE') OVER () THEN 'STALE'
        WHEN bool_or(status = 'WARN') OVER () THEN 'WARN'
        ELSE 'OK'
    END AS overall_status
FROM results
ORDER BY pos;
