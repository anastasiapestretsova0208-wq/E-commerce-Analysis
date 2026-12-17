-- Останній доступний тиждень для кожної перевірки (GROSS і NET) та рішення, що надсилати.
-- Плюс старіші тижні, де раніше бракувало дня, а тепер він надійшов: їх оцінюємо заново.
-- Епізод = тижні поспіль зі статусом alert для тієї самої перевірки. episode_week: номер тижня в епізоді.
-- delivery:
--   NULL          алерту немає
--   already_sent  цей тип і тиждень уже є в alerts_sent
--   continuation  про епізод уже повідомляли, досить короткого «падіння триває»
--   full          перше повідомлення про епізод (навіть якщо агент почав працювати посеред нього)
WITH checks AS (
    SELECT *
    FROM weekly_checks($as_of, $baseline, $threshold_pct, $min_baseline_revenue, $refund_maturity_days)
),
grouped AS (
    -- Кожен тиждень без алерту починає нову групу, тож алерти поспіль мають спільний номер.
    SELECT *, count(*) FILTER (status <> 'alert') OVER (PARTITION BY metric ORDER BY week_start) AS grp
    FROM checks
),
episodes AS (
    SELECT
        *,
        min(week_start) FILTER (status = 'alert') OVER (PARTITION BY metric, grp) AS episode_start,
        count(*) FILTER (status = 'alert') OVER (PARTITION BY metric, grp ORDER BY week_start) AS episode_week
    FROM grouped
),
latest AS (
    SELECT * FROM episodes
    QUALIFY row_number() OVER (PARTITION BY metric ORDER BY week_start DESC) = 1
        OR (status <> 'missing_data' AND week_start IN (
            SELECT CAST(date_trunc('week', missing_day) AS DATE) FROM ingest_notices WHERE missing_day IS NOT NULL
        ))
)
SELECT
    l.metric,
    l.week_start,
    l.week_end,
    l.status,
    l.revenue_usd,
    l.baseline_usd,
    l.change_pct,
    CASE WHEN l.status = 'alert' THEN l.episode_start END AS episode_start,
    CASE WHEN l.status = 'alert' THEN l.episode_week END  AS episode_week,
    l.week_end + CAST($refund_maturity_days AS INTEGER)   AS refunds_until,
    CASE
        WHEN l.status <> 'alert' THEN NULL
        WHEN EXISTS (
            SELECT 1 FROM alerts_sent s WHERE s.alert_type = l.metric AND s.week_start = l.week_start
        ) THEN 'already_sent'
        WHEN EXISTS (
            SELECT 1 FROM alerts_sent s
            WHERE s.alert_type = l.metric AND s.week_start >= l.episode_start AND s.week_start < l.week_start
        ) THEN 'continuation'
        ELSE 'full'
    END AS delivery
FROM latest l
ORDER BY l.metric, l.week_start;
