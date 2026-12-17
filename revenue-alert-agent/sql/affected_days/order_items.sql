-- Дні замовлень, які зачіпає файл order_items (incoming = рядки файла). Виконується після додавання рядків.
INSERT INTO mart_dirty_days
SELECT DISTINCT CAST(o.created_at AS DATE)
FROM order_items i
JOIN orders o ON o.order_id = i.order_id
WHERE i.order_item_id IN (SELECT CAST(order_item_id AS BIGINT) FROM incoming);
