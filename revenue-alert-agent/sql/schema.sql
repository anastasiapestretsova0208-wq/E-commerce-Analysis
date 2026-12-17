-- Сирі таблиці. Виконується при кожному запуску, тому лише IF NOT EXISTS.
-- НІКОЛИ не додавати сюди видалення чи очищення таблиць.
-- Первинний ключ кожної таблиці використовується для злиття рядків при завантаженні.

CREATE TABLE IF NOT EXISTS products (
    product_id   BIGINT PRIMARY KEY,
    created_at   TIMESTAMP NOT NULL,
    product_name VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS website_sessions (
    website_session_id BIGINT PRIMARY KEY,
    created_at         TIMESTAMP NOT NULL,
    user_id            BIGINT,
    is_repeat_session  BOOLEAN,
    utm_source         VARCHAR,
    utm_campaign       VARCHAR,
    utm_content        VARCHAR,
    device_type        VARCHAR,
    http_referer       VARCHAR
);

CREATE TABLE IF NOT EXISTS website_pageviews (
    website_pageview_id BIGINT PRIMARY KEY,
    created_at          TIMESTAMP NOT NULL,
    website_session_id  BIGINT NOT NULL,
    pageview_url        VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id           BIGINT PRIMARY KEY,
    created_at         TIMESTAMP NOT NULL,
    website_session_id BIGINT,
    user_id            BIGINT,
    primary_product_id BIGINT,
    items_purchased    INTEGER NOT NULL,
    price_usd          DECIMAL(12, 2) NOT NULL,
    cogs_usd           DECIMAL(12, 2) NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    order_item_id   BIGINT PRIMARY KEY,
    created_at      TIMESTAMP NOT NULL,
    order_id        BIGINT NOT NULL,
    product_id      BIGINT NOT NULL,
    is_primary_item BOOLEAN,
    price_usd       DECIMAL(12, 2) NOT NULL,
    cogs_usd        DECIMAL(12, 2) NOT NULL
);

CREATE TABLE IF NOT EXISTS order_item_refunds (
    order_item_refund_id BIGINT PRIMARY KEY,
    created_at           TIMESTAMP NOT NULL,
    order_item_id        BIGINT NOT NULL,
    order_id             BIGINT NOT NULL,
    refund_amount_usd    DECIMAL(12, 2) NOT NULL
);

-- Журнал завантажених файлів: вміст із відомим хешем вдруге не завантажується.
CREATE TABLE IF NOT EXISTS ingest_log (
    file_sha256   VARCHAR PRIMARY KEY,
    file_name     VARCHAR NOT NULL,
    table_name    VARCHAR NOT NULL,
    rows_in_file  BIGINT NOT NULL,
    rows_inserted BIGINT NOT NULL,
    ingested_at   TIMESTAMPTZ NOT NULL DEFAULT current_timestamp
);

-- Рядки файлів, чий ключ уже є в базі, але значення інші. У базі лишається старе значення.
-- Один запис на кожну змінену колонку; file_row: номер рядка даних у файлі, з 1.
CREATE TABLE IF NOT EXISTS ingest_conflicts (
    file_sha256 VARCHAR NOT NULL,
    file_name   VARCHAR NOT NULL,
    table_name  VARCHAR NOT NULL,
    file_row    BIGINT NOT NULL,
    row_key     BIGINT NOT NULL,
    column_name VARCHAR NOT NULL,
    old_value   VARCHAR,
    new_value   VARCHAR,
    detected_at TIMESTAMPTZ NOT NULL DEFAULT current_timestamp
);

-- Черга службових повідомлень про завантаження. sent_at порожній, доки повідомлення не доставлено в Slack.
-- Окремо від alerts_sent: там лише алерти.
CREATE TABLE IF NOT EXISTS ingest_notices (
    message    VARCHAR NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    sent_at    TIMESTAMPTZ
);
-- Заповнено лише для «Missing data»: про кожну дату повідомляємо один раз, а її тиждень перевіряємо знову,
-- коли дані надійдуть (sql/revenue_checks.sql).
ALTER TABLE ingest_notices ADD COLUMN IF NOT EXISTS missing_day DATE;

-- Журнал надісланих повідомлень: той самий тип і тиждень удруге не надсилається.
-- alert_type: GROSS | NET | STALE | FAIL; kind: full | continuation | data.
CREATE TABLE IF NOT EXISTS alerts_sent (
    alert_type VARCHAR NOT NULL,
    week_start DATE NOT NULL,
    kind       VARCHAR NOT NULL,
    message    VARCHAR NOT NULL,
    sent_at    TIMESTAMPTZ NOT NULL DEFAULT current_timestamp,
    PRIMARY KEY (alert_type, week_start)
);
