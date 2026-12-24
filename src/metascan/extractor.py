"""Read metadata from the SOURCE MySQL server.

Only information_schema is queried (plus an optional, opt-in tiny sample of
distinct values per column). No table data is copied anywhere.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field

from .config import Settings

log = logging.getLogger(__name__)


@dataclass
class ColumnMeta:
    name: str
    ordinal: int
    data_type: str
    column_type: str
    is_nullable: bool
    default: str | None
    key: str
    extra: str
    comment: str
    samples: list[str] = field(default_factory=list)


@dataclass
class ForeignKeyMeta:
    constraint_name: str
    column_name: str
    ref_schema: str
    ref_table: str
    ref_column: str


@dataclass
class TableMeta:
    schema: str
    name: str
    table_type: str
    engine: str | None
    row_estimate: int | None
    data_bytes: int | None
    comment: str
    created_at: object | None
    updated_at: object | None
    columns: list[ColumnMeta] = field(default_factory=list)
    foreign_keys: list[ForeignKeyMeta] = field(default_factory=list)

    @property
    def structure_hash(self) -> str:
        """Hash of the table *structure*. If unchanged, we skip the (slow) SLM call."""
        payload = {
            "type": self.table_type,
            "comment": self.comment,
            "columns": [
                [c.name, c.column_type, c.is_nullable, c.key, c.comment] for c in self.columns
            ],
            "fks": [[f.column_name, f.ref_schema, f.ref_table, f.ref_column] for f in self.foreign_keys],
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class MySQLExtractor:
    def __init__(self, conn, settings: Settings):
        self.conn = conn
        self.settings = settings

    def list_schemas(self) -> list[str]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA ORDER BY SCHEMA_NAME")
            names = [r["SCHEMA_NAME"] for r in cur.fetchall()]
        s = self.settings
        if s.include_schemas:
            names = [n for n in names if n in s.include_schemas]
        return [n for n in names if n not in s.exclude_schemas]

    def extract_schema(self, schema: str) -> list[TableMeta]:
        tables = self._tables(schema)
        by_name = {t.name: t for t in tables}

        for col_row in self._columns(schema):
            t = by_name.get(col_row["TABLE_NAME"])
            if t:
                t.columns.append(
                    ColumnMeta(
                        name=col_row["COLUMN_NAME"],
                        ordinal=col_row["ORDINAL_POSITION"],
                        data_type=col_row["DATA_TYPE"],
                        column_type=col_row["COLUMN_TYPE"],
                        is_nullable=col_row["IS_NULLABLE"] == "YES",
                        default=col_row["COLUMN_DEFAULT"],
                        key=col_row["COLUMN_KEY"] or "",
                        extra=col_row["EXTRA"] or "",
                        comment=col_row["COLUMN_COMMENT"] or "",
                    )
                )

        for fk in self._foreign_keys(schema):
            t = by_name.get(fk["TABLE_NAME"])
            if t:
                t.foreign_keys.append(
                    ForeignKeyMeta(
                        constraint_name=fk["CONSTRAINT_NAME"],
                        column_name=fk["COLUMN_NAME"],
                        ref_schema=fk["REFERENCED_TABLE_SCHEMA"],
                        ref_table=fk["REFERENCED_TABLE_NAME"],
                        ref_column=fk["REFERENCED_COLUMN_NAME"],
                    )
                )
        return tables

    def attach_samples(self, table: TableMeta) -> None:
        """Opt-in (SAMPLE_VALUES=true): a few distinct values per column help the SLM
        classify PII far better than column names alone. Values are only sent to the
        self-hosted SLM and are NOT stored in the catalog."""
        if table.table_type != "BASE TABLE":
            return
        limit = self.settings.sample_limit
        for col in table.columns:
            if col.data_type in {"blob", "longblob", "mediumblob", "tinyblob", "binary",
                                 "varbinary", "geometry", "json", "longtext"}:
                continue
            sql = (
                f"SELECT DISTINCT `{col.name}` AS v FROM `{table.schema}`.`{table.name}` "
                f"WHERE `{col.name}` IS NOT NULL LIMIT {limit}"
            )
            try:
                with self.conn.cursor() as cur:
                    cur.execute(sql)
                    col.samples = [str(r["v"])[:60] for r in cur.fetchall()]
            except Exception as exc:  # no SELECT privilege etc. - not fatal
                log.debug("sample failed for %s.%s.%s: %s", table.schema, table.name, col.name, exc)

    # --- information_schema queries -------------------------------------------------

    def _tables(self, schema: str) -> list[TableMeta]:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT TABLE_NAME, TABLE_TYPE, ENGINE, TABLE_ROWS, DATA_LENGTH,
                       TABLE_COMMENT, CREATE_TIME, UPDATE_TIME
                FROM information_schema.TABLES
                WHERE TABLE_SCHEMA = %s
                ORDER BY TABLE_NAME
                """,
                (schema,),
            )
            return [
                TableMeta(
                    schema=schema,
                    name=r["TABLE_NAME"],
                    table_type=r["TABLE_TYPE"],
                    engine=r["ENGINE"],
                    row_estimate=r["TABLE_ROWS"],
                    data_bytes=r["DATA_LENGTH"],
                    comment=r["TABLE_COMMENT"] or "",
                    created_at=r["CREATE_TIME"],
                    updated_at=r["UPDATE_TIME"],
                )
                for r in cur.fetchall()
            ]

    def _columns(self, schema: str) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION, DATA_TYPE, COLUMN_TYPE,
                       IS_NULLABLE, COLUMN_DEFAULT, COLUMN_KEY, EXTRA, COLUMN_COMMENT
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = %s
                ORDER BY TABLE_NAME, ORDINAL_POSITION
                """,
                (schema,),
            )
            return cur.fetchall()

    def _foreign_keys(self, schema: str) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                SELECT TABLE_NAME, CONSTRAINT_NAME, COLUMN_NAME,
                       REFERENCED_TABLE_SCHEMA, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
                FROM information_schema.KEY_COLUMN_USAGE
                WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL
                ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION
                """,
                (schema,),
            )
            return cur.fetchall()
