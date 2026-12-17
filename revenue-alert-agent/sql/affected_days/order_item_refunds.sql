-- Повернення змінює день ЗАМОВЛЕННЯ, а не день повернення (incoming = рядки файла).
-- Виконується після додавання рядків.
INSERT INTO mart_dirty_days
SELECT DISTINCT CAST(o.created_at AS DATE)
FROM order_item_refunds r
JOIN order_items i ON i.order_item_id = r.order_item_id
JOIN orders o ON o.order_id = i.order_id
WHERE r.order_item_refund_id IN (SELECT CAST(order_item_refund_id AS BIGINT) FROM incoming);
