"""Write scanned metadata into the CATALOG MySQL database (your own DB)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from .extractor import TableMeta
from .slm import TableEnrichment

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def split_sql(text: str) -> list[str]:
    text = "\n".join(line for line in text.splitlines() if not re.match(r"^\s*--", line))
    return [s.strip() for s in text.split(";") if s.strip()]


class CatalogStore:
    def __init__(self, conn, source_name: str):
        self.conn = conn
        self.source = source_name

    # --- setup & run bookkeeping ------------------------------------------------------

    def migrate(self) -> None:
        with self.conn.cursor() as cur:
            for stmt in split_sql(SCHEMA_FILE.read_text()):
                cur.execute(stmt)
        self.conn.commit()

    def start_run(self, slm_model: str | None) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO scan_run (source_name, started_at, slm_model) VALUES (%s, %s, %s)",
                (self.source, _now(), slm_model),
            )
            run_id = cur.lastrowid
        self.conn.commit()
        return run_id

    def finish_run(self, run_id: int, status: str, stats: dict, error: str | None = None) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """UPDATE scan_run SET finished_at=%s, status=%s, schemas_scanned=%s,
                       tables_scanned=%s, tables_changed=%s, tables_enriched=%s, error_message=%s
                   WHERE id=%s""",
                (_now(), status, stats["schemas"], stats["tables"], stats["changed"],
                 stats["enriched"], (error or "")[:60000] or None, run_id),
            )
        self.conn.commit()

    def save_logs(self, run_id: int, records: list[tuple]) -> None:
        """records: (logged_at, level, logger, message) tuples captured during the run."""
        if not records:
            return
        with self.conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO scan_log (run_id, logged_at, level, logger, message) VALUES (%s,%s,%s,%s,%s)",
                [(run_id, *r) for r in records],
            )
        self.conn.commit()

    # --- per table ----------------------------------------------------------------------

    def get_existing(self, schema: str, table: str) -> dict | None:
        with self.conn.cursor() as cur:
            cur.execute(
                """SELECT id, structure_hash, ai_model, is_deleted FROM catalog_table
                   WHERE source_name=%s AND schema_name=%s AND table_name=%s""",
                (self.source, schema, table),
            )
            return cur.fetchone()

    def save_table(
        self, run_id: int, t: TableMeta, enrichment: TableEnrichment | None, existing: dict | None
    ) -> bool:
        """Upsert one table with its columns and FKs in a single transaction.

        enrichment=None means "structure unchanged, keep previous AI fields".
        Returns True if the table was added or its structure changed.
        """
        now = _now()
        new_hash = t.structure_hash
        changed = existing is None or existing["structure_hash"] != new_hash or existing["is_deleted"]
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO catalog_table
                      (source_name, schema_name, table_name, table_type, engine, row_estimate, data_bytes,
                       table_comment, source_created_at, source_updated_at, structure_hash,
                       first_seen_at, last_seen_at, last_changed_at, last_seen_run_id, is_deleted)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)
                    ON DUPLICATE KEY UPDATE
                      id = LAST_INSERT_ID(id),
                      last_changed_at = IF(structure_hash <> VALUES(structure_hash) OR is_deleted = 1,
                                           VALUES(last_changed_at), last_changed_at),
                      table_type = VALUES(table_type), engine = VALUES(engine),
                      row_estimate = VALUES(row_estimate), data_bytes = VALUES(data_bytes),
                      table_comment = VALUES(table_comment),
                      source_created_at = VALUES(source_created_at),
                      source_updated_at = VALUES(source_updated_at),
                      structure_hash = VALUES(structure_hash),
                      last_seen_at = VALUES(last_seen_at),
                      last_seen_run_id = VALUES(last_seen_run_id),
                      is_deleted = 0
                    """,
                    (self.source, t.schema, t.name, t.table_type, t.engine, t.row_estimate, t.data_bytes,
                     t.comment, t.created_at, t.updated_at, new_hash, now, now, now, run_id),
                )
                table_id = cur.lastrowid

                if enrichment is not None:
                    cur.execute(
                        """UPDATE catalog_table SET ai_description=%s, ai_domain=%s, ai_model=%s,
                               ai_enriched_at=%s WHERE id=%s""",
                        (enrichment.description or None, enrichment.domain or None,
                         enrichment.model, now, table_id),
                    )

                self._save_columns(cur, table_id, t, enrichment)
                self._save_foreign_keys(cur, table_id, t)

                if changed:
                    cur.execute(
                        """INSERT INTO catalog_change_log
                             (run_id, source_name, schema_name, table_name, change_type, changed_at)
                           VALUES (%s,%s,%s,%s,%s,%s)""",
                        (run_id, self.source, t.schema, t.name,
                         "ADDED" if existing is None or existing["is_deleted"] else "CHANGED", now),
                    )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return changed

    def _save_columns(self, cur, table_id: int, t: TableMeta, enrichment: TableEnrichment | None) -> None:
        for c in t.columns:
            base = (table_id, c.name, c.ordinal, c.data_type, c.column_type, int(c.is_nullable),
                    c.default, c.key or None, c.extra or None, c.comment or None)
            if enrichment is not None:
                ce = enrichment.columns.get(c.name)
                cur.execute(
                    """INSERT INTO catalog_column
                         (table_id, column_name, ordinal_position, data_type, column_type, is_nullable,
                          column_default, column_key, extra, column_comment,
                          ai_description, sensitivity, pii_type)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON DUPLICATE KEY UPDATE
                         ordinal_position=VALUES(ordinal_position), data_type=VALUES(data_type),
                         column_type=VALUES(column_type), is_nullable=VALUES(is_nullable),
                         column_default=VALUES(column_default), column_key=VALUES(column_key),
                         extra=VALUES(extra), column_comment=VALUES(column_comment),
                         ai_description=VALUES(ai_description), sensitivity=VALUES(sensitivity),
                         pii_type=VALUES(pii_type)""",
                    base + ((ce.description or None) if ce else None,
                            ce.sensitivity if ce else "NONE",
                            ce.pii_type if ce else None),
                )
            else:
                cur.execute(
                    """INSERT INTO catalog_column
                         (table_id, column_name, ordinal_position, data_type, column_type, is_nullable,
                          column_default, column_key, extra, column_comment)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON DUPLICATE KEY UPDATE
                         ordinal_position=VALUES(ordinal_position), data_type=VALUES(data_type),
                         column_type=VALUES(column_type), is_nullable=VALUES(is_nullable),
                         column_default=VALUES(column_default), column_key=VALUES(column_key),
                         extra=VALUES(extra), column_comment=VALUES(column_comment)""",
                    base,
                )
        # remove columns that were dropped at the source
        names = [c.name for c in t.columns]
        if names:
            placeholders = ",".join(["%s"] * len(names))
            cur.execute(
                f"DELETE FROM catalog_column WHERE table_id=%s AND column_name NOT IN ({placeholders})",
                (table_id, *names),
            )

    def _save_foreign_keys(self, cur, table_id: int, t: TableMeta) -> None:
        cur.execute("DELETE FROM catalog_foreign_key WHERE table_id=%s", (table_id,))
        if t.foreign_keys:
            cur.executemany(
                """INSERT INTO catalog_foreign_key
                     (table_id, constraint_name, column_name, ref_schema, ref_table, ref_column)
                   VALUES (%s,%s,%s,%s,%s,%s)""",
                [(table_id, f.constraint_name, f.column_name, f.ref_schema, f.ref_table, f.ref_column)
                 for f in t.foreign_keys],
            )

    def mark_dropped(self, run_id: int) -> int:
        """Soft-delete tables of this source that were not seen in this (successful) run."""
        now = _now()
        with self.conn.cursor() as cur:
            cur.execute(
                """INSERT INTO catalog_change_log
                     (run_id, source_name, schema_name, table_name, change_type, changed_at)
                   SELECT %s, source_name, schema_name, table_name, 'DROPPED', %s FROM catalog_table
                   WHERE source_name=%s AND last_seen_run_id<>%s AND is_deleted=0""",
                (run_id, now, self.source, run_id),
            )
            cur.execute(
                """UPDATE catalog_table SET is_deleted=1, last_changed_at=%s
                   WHERE source_name=%s AND last_seen_run_id<>%s AND is_deleted=0""",
                (now, self.source, run_id),
            )
            dropped = cur.rowcount
        self.conn.commit()
        return dropped
