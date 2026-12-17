-- До днів із нових файлів додає останні $refresh_days днів (включно з as-of)
-- та дні, яких у вітрині ще немає (перша побудова).
INSERT INTO mart_dirty_days
SELECT day
FROM (SELECT DISTINCT CAST(created_at AS DATE) AS day FROM orders) d
WHERE day > CAST($as_of AS DATE) - CAST($refresh_days AS INTEGER)
   OR NOT EXISTS (SELECT 1 FROM mart_daily_revenue m WHERE m.day = d.day);
