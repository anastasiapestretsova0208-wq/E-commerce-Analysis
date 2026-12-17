-- Усі перевірені тижні історії: GROSS поруч із NET того самого тижня.
-- outcome:
--   confirmed      GROSS-алерт підтвердився у NET
--   not_confirmed  GROSS-алерт є, NET у нормі
--   pending        GROSS-алерт є, повернення ще не дозріли
--   net_only       алерт лише у NET
WITH checks AS (
    SELECT *
    FROM weekly_checks($as_of, $baseline, $threshold_pct, $min_baseline_revenue, $refund_maturity_days)
)
SELECT
    g.week_start,
    g.status       AS gross_status,
    g.revenue_usd  AS gross_usd,
    g.baseline_usd AS gross_baseline_usd,
    g.change_pct   AS gross_change_pct,
    n.status       AS net_status,
    n.revenue_usd  AS net_usd,
    n.change_pct   AS net_change_pct,
    CASE
        WHEN g.status = 'alert' AND n.status = 'alert' THEN 'confirmed'
        WHEN g.status = 'alert' AND n.status IS NULL THEN 'pending'
        WHEN g.status = 'alert' THEN 'not_confirmed'
        WHEN n.status = 'alert' THEN 'net_only'
    END AS outcome
FROM (SELECT * FROM checks WHERE metric = 'GROSS') g
LEFT JOIN (SELECT * FROM checks WHERE metric = 'NET') n USING (week_start)
ORDER BY g.week_start;
