-- Стан сирих таблиць поруч із журналом завантажень.
-- rows_in_table має дорівнювати rows_logged (сума доданих рядків за ingest_log).
WITH table_stats AS (
    SELECT 'orders' AS table_name, count(*) AS rows_in_table, min(created_at) AS min_created_at, max(created_at) AS max_created_at FROM orders
    UNION ALL
    SELECT 'order_items', count(*), min(created_at), max(created_at) FROM order_items
    UNION ALL
    SELECT 'order_item_refunds', count(*), min(created_at), max(created_at) FROM order_item_refunds
    UNION ALL
    SELECT 'products', count(*), min(created_at), max(created_at) FROM products
    UNION ALL
    SELECT 'website_sessions', count(*), min(created_at), max(created_at) FROM website_sessions
    UNION ALL
    SELECT 'website_pageviews', count(*), min(created_at), max(created_at) FROM website_pageviews
),
log_stats AS (
    SELECT table_name, count(*) AS files, sum(rows_inserted) AS rows_logged
    FROM ingest_log
    GROUP BY table_name
)
SELECT
    t.table_name,
    coalesce(l.files, 0)                 AS files,
    CAST(coalesce(l.rows_logged, 0) AS BIGINT) AS rows_logged,
    t.rows_in_table,
    t.min_created_at,
    t.max_created_at
FROM table_stats t
LEFT JOIN log_stats l USING (table_name)
ORDER BY t.table_name;
