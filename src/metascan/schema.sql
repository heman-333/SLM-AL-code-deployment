-- Catalog (metadata) database schema. Applied automatically and idempotently on every run.
-- `--` comment lines and blank lines are stripped; statements are separated by `;`.

CREATE TABLE IF NOT EXISTS scan_run (
    id              BIGINT AUTO_INCREMENT PRIMARY KEY,
    source_name     VARCHAR(128) NOT NULL,
    started_at      DATETIME(3)  NOT NULL,
    finished_at     DATETIME(3)  NULL,
    status          ENUM('RUNNING','SUCCESS','PARTIAL','FAILED') NOT NULL DEFAULT 'RUNNING',
    schemas_scanned INT NOT NULL DEFAULT 0,
    tables_scanned  INT NOT NULL DEFAULT 0,
    tables_changed  INT NOT NULL DEFAULT 0,
    tables_enriched INT NOT NULL DEFAULT 0,
    slm_model       VARCHAR(128) NULL,
    error_message   TEXT NULL,
    INDEX ix_run_source (source_name, started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Full log output of each scan run, so scan pods can be deleted right after they finish.
CREATE TABLE IF NOT EXISTS scan_log (
    id         BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id     BIGINT       NOT NULL,
    logged_at  DATETIME(3)  NOT NULL,
    level      VARCHAR(10)  NOT NULL,
    logger     VARCHAR(100) NOT NULL,
    message    MEDIUMTEXT   NOT NULL,
    INDEX ix_log_run (run_id, id),
    CONSTRAINT fk_log_run FOREIGN KEY (run_id) REFERENCES scan_run (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS catalog_table (
    id                BIGINT AUTO_INCREMENT PRIMARY KEY,
    source_name       VARCHAR(128) NOT NULL,
    schema_name       VARCHAR(64)  NOT NULL,
    table_name        VARCHAR(64)  NOT NULL,
    table_type        VARCHAR(32)  NOT NULL,
    engine            VARCHAR(32)  NULL,
    row_estimate      BIGINT       NULL,
    data_bytes        BIGINT       NULL,
    table_comment     TEXT         NULL,
    source_created_at DATETIME     NULL,
    source_updated_at DATETIME     NULL,
    structure_hash    CHAR(64)     NOT NULL,
    ai_description    TEXT         NULL,
    ai_domain         VARCHAR(100) NULL,
    ai_model          VARCHAR(128) NULL,
    ai_enriched_at    DATETIME(3)  NULL,
    first_seen_at     DATETIME(3)  NOT NULL,
    last_seen_at      DATETIME(3)  NOT NULL,
    last_changed_at   DATETIME(3)  NOT NULL,
    last_seen_run_id  BIGINT       NOT NULL,
    is_deleted        TINYINT(1)   NOT NULL DEFAULT 0,
    UNIQUE KEY uq_table (source_name, schema_name, table_name),
    INDEX ix_table_domain (ai_domain)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS catalog_column (
    id               BIGINT AUTO_INCREMENT PRIMARY KEY,
    table_id         BIGINT       NOT NULL,
    column_name      VARCHAR(64)  NOT NULL,
    ordinal_position INT          NOT NULL,
    data_type        VARCHAR(64)  NOT NULL,
    column_type      TEXT         NOT NULL,
    is_nullable      TINYINT(1)   NOT NULL,
    column_default   TEXT         NULL,
    column_key       VARCHAR(8)   NULL,
    extra            VARCHAR(255) NULL,
    column_comment   TEXT         NULL,
    ai_description   TEXT         NULL,
    sensitivity      ENUM('NONE','INTERNAL','PII','SENSITIVE') NOT NULL DEFAULT 'NONE',
    pii_type         VARCHAR(50)  NULL,
    UNIQUE KEY uq_column (table_id, column_name),
    INDEX ix_column_sensitivity (sensitivity),
    CONSTRAINT fk_column_table FOREIGN KEY (table_id) REFERENCES catalog_table (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS catalog_foreign_key (
    id               BIGINT AUTO_INCREMENT PRIMARY KEY,
    table_id         BIGINT      NOT NULL,
    constraint_name  VARCHAR(64) NOT NULL,
    column_name      VARCHAR(64) NOT NULL,
    ref_schema       VARCHAR(64) NOT NULL,
    ref_table        VARCHAR(64) NOT NULL,
    ref_column       VARCHAR(64) NOT NULL,
    INDEX ix_fk_table (table_id),
    CONSTRAINT fk_fk_table FOREIGN KEY (table_id) REFERENCES catalog_table (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS catalog_change_log (
    id           BIGINT AUTO_INCREMENT PRIMARY KEY,
    run_id       BIGINT       NOT NULL,
    source_name  VARCHAR(128) NOT NULL,
    schema_name  VARCHAR(64)  NOT NULL,
    table_name   VARCHAR(64)  NOT NULL,
    change_type  ENUM('ADDED','CHANGED','DROPPED') NOT NULL,
    changed_at   DATETIME(3)  NOT NULL,
    INDEX ix_change_run (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
