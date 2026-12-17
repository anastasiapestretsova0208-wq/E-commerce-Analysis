-- Останній день історії: далі демо не має що показувати.
SELECT CAST(max(CAST(created_at AS TIMESTAMP)) AS DATE)
FROM read_csv($source, all_varchar = true, header = true)
