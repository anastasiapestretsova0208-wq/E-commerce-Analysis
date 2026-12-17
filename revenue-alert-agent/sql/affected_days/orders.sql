-- Дні замовлень, які зачіпає файл orders (incoming = рядки файла).
-- Виконується після додавання рядків.
INSERT INTO mart_dirty_days
SELECT DISTINCT CAST(created_at AS DATE)
FROM orders
WHERE order_id IN (SELECT CAST(order_id AS BIGINT) FROM incoming);
