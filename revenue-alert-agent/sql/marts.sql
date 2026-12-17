-- Вітрини та визначення метрик. Виконується при кожному підключенні.
-- Вітрини похідні від сирих таблиць: їх рядки можна видаляти й перераховувати, сирі таблиці ні.

-- Виручка за днем ЗАМОВЛЕННЯ, продуктом і каналом.
-- gross_usd: сума позицій; refunds_usd: повернення цих самих позицій, коли б вони не прийшли.
CREATE TABLE IF NOT EXISTS mart_daily_revenue (
    day          DATE NOT NULL,
    product_id   BIGINT NOT NULL,
    utm_source   VARCHAR NOT NULL,
    utm_campaign VARCHAR NOT NULL,
    device_type  VARCHAR NOT NULL,
    gross_usd    DECIMAL(14, 2) NOT NULL,
    refunds_usd  DECIMAL(14, 2) NOT NULL
);

-- Дні замовлень, які зачепили нові файли і які ще треба перерахувати.
-- Заповнюється в одній транзакції із завантаженням файла, тому збій між кроками нічого не губить.
CREATE TABLE IF NOT EXISTS mart_dirty_days (day DATE NOT NULL);

-- Тижні з понеділка. GROSS: до повернень, NET: мінус повернення.
CREATE OR REPLACE VIEW mart_weekly_revenue AS
SELECT 'GROSS' AS metric, CAST(date_trunc('week', day) AS DATE) AS week_start,
    product_id, utm_source, utm_campaign, device_type, sum(gross_usd) AS usd
FROM mart_daily_revenue
GROUP BY ALL
UNION ALL
SELECT 'NET', CAST(date_trunc('week', day) AS DATE),
    product_id, utm_source, utm_campaign, device_type, sum(gross_usd - refunds_usd)
FROM mart_daily_revenue
GROUP BY ALL;

-- Скільки попередніх повних тижнів усереднює кожен baseline.
CREATE OR REPLACE MACRO baseline_weeks(p_baseline) AS
    CASE p_baseline WHEN 'rolling_avg_4' THEN 4 WHEN 'prev_period' THEN 1 END;

-- Пропущені дні від початку даних до p_until включно: жодного рядка ні в orders, ні в website_sessions.
-- День, де сесії є, а замовлень 0, пропущеним не вважається: це може бути справжня подія.
CREATE OR REPLACE MACRO missing_days(p_until) AS TABLE
WITH present AS (
    SELECT CAST(created_at AS DATE) AS day FROM orders
    UNION
    SELECT CAST(created_at AS DATE) FROM website_sessions
),
first_present AS (
    SELECT min(day) AS first_day FROM present
),
calendar AS (
    SELECT CAST(unnest(generate_series(first_day, CAST(p_until AS DATE), INTERVAL 1 DAY)) AS DATE) AS day
    FROM first_present
)
SELECT c.day
FROM calendar c
ANTI JOIN present p ON p.day = c.day;

-- Перевірка КОЖНОГО повного тижня станом на p_as_of. І щоденний запуск, і бектест беруть результат звідси.
-- GROSS перевіряється одразу після кінця тижня, NET лише через p_maturity_days днів після нього.
-- status:
--   incomplete_data    замовлення (для NET ще й повернення) в базі не доходять до кінця тижня
--   missing_data       у тижні є пропущений день; такий тиждень не входить і в baseline інших тижнів
--   not_enough_history замало попередніх повних тижнів
--   baseline_too_small baseline менший за p_min_baseline
--   alert              виручка нижча за baseline щонайменше на p_threshold_pct відсотків
--   ok                 решта
CREATE OR REPLACE MACRO weekly_checks(p_as_of, p_baseline, p_threshold_pct, p_min_baseline, p_maturity_days) AS TABLE
WITH bounds AS (
    SELECT
        CAST(min(created_at) AS DATE) AS first_day,
        max(created_at) AS last_order_at,
        (SELECT max(created_at) FROM order_item_refunds) AS last_refund_at
    FROM orders
),
weeks AS (
    SELECT CAST(unnest(generate_series(
        CAST(date_trunc('week', first_day) AS DATE), CAST(p_as_of AS DATE) - 7, INTERVAL 7 DAY
    )) AS DATE) AS week_start
    FROM bounds
),
metric_weeks AS (
    SELECT m.metric, w.week_start
    FROM weeks w
    CROSS JOIN (VALUES ('GROSS', 0), ('NET', p_maturity_days)) AS m(metric, wait_days)
    CROSS JOIN bounds b
    WHERE w.week_start >= b.first_day
      AND w.week_start + 7 + CAST(m.wait_days AS INTEGER) <= CAST(p_as_of AS DATE)
),
totals AS (
    SELECT metric, week_start, sum(usd) AS usd FROM mart_weekly_revenue GROUP BY ALL
),
gaps AS (
    SELECT DISTINCT CAST(date_trunc('week', day) AS DATE) AS week_start FROM missing_days(CAST(p_as_of AS DATE) - 1)
),
revenue AS (
    SELECT mw.metric, mw.week_start, coalesce(t.usd, 0) AS usd, g.week_start IS NULL AS is_complete
    FROM metric_weeks mw
    LEFT JOIN totals t ON t.metric = mw.metric AND t.week_start = mw.week_start
    LEFT JOIN gaps g ON g.week_start = mw.week_start
),
numbered AS (
    -- complete_before: скільки тижнів без пропусків було раніше. Baseline бере останні з них.
    SELECT *, count(*) FILTER (is_complete) OVER (
        PARTITION BY metric ORDER BY week_start ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
    ) AS complete_before
    FROM revenue
),
compared AS (
    SELECT r.metric, r.week_start, r.usd, r.is_complete,
        count(b.week_start) AS history_weeks, avg(b.usd) AS baseline_usd
    FROM numbered r
    LEFT JOIN numbered b
        ON b.metric = r.metric
        AND b.is_complete
        AND b.complete_before < r.complete_before
        AND b.complete_before >= r.complete_before - baseline_weeks(p_baseline)
    GROUP BY ALL
)
SELECT
    c.metric,
    c.week_start,
    c.week_start + 6 AS week_end,
    CASE
        WHEN b.last_order_at < c.week_start + 7
            OR (c.metric = 'NET' AND (b.last_refund_at IS NULL OR b.last_refund_at < c.week_start + 7))
            THEN 'incomplete_data'
        WHEN NOT c.is_complete THEN 'missing_data'
        WHEN c.history_weeks < baseline_weeks(p_baseline) THEN 'not_enough_history'
        WHEN c.baseline_usd < p_min_baseline THEN 'baseline_too_small'
        WHEN c.usd <= CAST(c.baseline_usd * (1 - p_threshold_pct / 100.0) AS DECIMAL(14, 2)) THEN 'alert'
        ELSE 'ok'
    END AS status,
    c.usd AS revenue_usd,
    CAST(c.baseline_usd AS DECIMAL(14, 2)) AS baseline_usd,
    round(100.0 * (c.usd / nullif(c.baseline_usd, 0) - 1), 1) AS change_pct
FROM compared c
CROSS JOIN bounds b;
