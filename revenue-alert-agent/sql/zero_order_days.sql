-- Дні тижня $week_start без жодного замовлення, але з сесіями на сайті: примітка в повідомленні про падіння.
SELECT CAST(s.created_at AS DATE) AS day, count(*) AS sessions
FROM website_sessions s
WHERE s.created_at >= CAST($week_start AS DATE)
  AND s.created_at < CAST($week_start AS DATE) + 7
  AND CAST(s.created_at AS DATE) NOT IN (SELECT CAST(created_at AS DATE) FROM orders)
GROUP BY ALL
ORDER BY day;
