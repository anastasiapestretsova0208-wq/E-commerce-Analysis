-- Сесія визначає канал замовлення, тому зачіпає день цього замовлення (incoming = рядки файла).
-- Виконується після додавання рядків.
INSERT INTO mart_dirty_days
SELECT DISTINCT CAST(created_at AS DATE)
FROM orders
WHERE website_session_id IN (SELECT CAST(website_session_id AS BIGINT) FROM incoming);
