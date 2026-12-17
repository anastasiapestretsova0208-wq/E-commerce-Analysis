-- Рядки історичного CSV за дні since..until включно. Усе читається як текст, щоб значення не змінилися.
-- У кожній таблиці created_at це дата створення, а в order_item_refunds дата повернення.
SELECT *
FROM read_csv($source, all_varchar = true, header = true)
WHERE CAST(CAST(created_at AS TIMESTAMP) AS DATE) BETWEEN $since AND $until
