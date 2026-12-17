-- Пропущені дні, про які ще не повідомляли. Сам день as-of ще триває, тому не рахується.
-- Старіші за $zero_days_lookback днів не показуємо: на поточні перевірки вони вже не впливають.
SELECT
    day,
    CAST(date_trunc('week', day) AS DATE)     AS week_start,
    CAST(date_trunc('week', day) AS DATE) + 6 AS week_end
FROM missing_days(CAST($as_of AS DATE) - 1)
WHERE day >= CAST($as_of AS DATE) - CAST($zero_days_lookback AS INTEGER)
  AND day NOT IN (SELECT missing_day FROM ingest_notices WHERE missing_day IS NOT NULL)
ORDER BY day;
