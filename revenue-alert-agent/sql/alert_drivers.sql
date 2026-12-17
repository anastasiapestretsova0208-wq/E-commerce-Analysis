-- Топ-$top_n продуктів і каналів з найбільшим падінням у $ за тиждень $week_start.
-- Порівняння з тим самим baseline, що й у самій перевірці. Тиждень без продажів рахується як 0.
WITH first_week AS (
    SELECT CAST(date_trunc('week', min(created_at)) AS DATE) AS week_start FROM orders
),
baseline AS (
    -- Ті самі тижні, що й у weekly_checks: останні без пропущених днів.
    SELECT week_start
    FROM (
        SELECT CAST(unnest(generate_series(week_start, CAST($week_start AS DATE) - 7, INTERVAL 7 DAY)) AS DATE) AS week_start
        FROM first_week
    )
    WHERE week_start NOT IN (
        SELECT CAST(date_trunc('week', day) AS DATE) FROM missing_days(CAST($week_start AS DATE) - 1)
    )
    QUALIFY row_number() OVER (ORDER BY week_start DESC) <= baseline_weeks($baseline)
),
weekly AS (
    SELECT *
    FROM mart_weekly_revenue
    WHERE metric = $metric
      AND (week_start = CAST($week_start AS DATE) OR week_start IN (SELECT week_start FROM baseline))
),
labeled AS (
    SELECT 'product' AS dimension, coalesce(p.product_name, 'product_id ' || w.product_id) AS label, w.week_start, w.usd
    FROM weekly w
    LEFT JOIN products p ON p.product_id = w.product_id
    UNION ALL
    SELECT 'channel', utm_source || ' / ' || utm_campaign || ' / ' || device_type, week_start, usd
    FROM weekly
),
compared AS (
    SELECT
        dimension,
        label,
        coalesce(sum(usd) FILTER (week_start = CAST($week_start AS DATE)), 0) AS revenue_usd,
        coalesce(sum(usd) FILTER (week_start < CAST($week_start AS DATE)), 0) / baseline_weeks($baseline) AS baseline_usd
    FROM labeled
    GROUP BY ALL
)
SELECT
    dimension,
    label,
    CAST(revenue_usd AS DECIMAL(14, 2))                AS revenue_usd,
    CAST(baseline_usd AS DECIMAL(14, 2))               AS baseline_usd,
    CAST(revenue_usd - baseline_usd AS DECIMAL(14, 2)) AS change_usd
FROM compared
WHERE revenue_usd < baseline_usd
QUALIFY row_number() OVER (PARTITION BY dimension ORDER BY revenue_usd - baseline_usd, label) <= $top_n
ORDER BY dimension DESC, change_usd, label;
