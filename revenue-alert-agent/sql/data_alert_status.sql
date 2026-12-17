-- Попередження про дані надсилається раз на тиждень (за as-of) для кожного типу: STALE, FAIL.
SELECT
    CAST(date_trunc('week', CAST($as_of AS DATE)) AS DATE) AS week_start,
    EXISTS (
        SELECT 1 FROM alerts_sent
        WHERE alert_type = $alert_type AND week_start = CAST(date_trunc('week', CAST($as_of AS DATE)) AS DATE)
    ) AS already_sent;
