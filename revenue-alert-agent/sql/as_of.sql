-- «Сьогодні» за замовчуванням: дата останнього замовлення в базі (NULL, якщо замовлень немає).
SELECT CAST(max(created_at) AS DATE) AS as_of
FROM orders;
