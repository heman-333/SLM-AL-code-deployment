"""Entry point: python -m metascan

Exit codes: 0 = success, 1 = failed, 2 = partial (some schemas/tables failed),
3 = failed and retrying cannot help (e.g. login refused).
Kubernetes uses the exit code to decide whether to retry the Job (podFailurePolicy in cronjob.yaml).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone

import pymysql

from .catalog import CatalogStore
from .config import Settings
from .db import connect
from .extractor import MySQLExtractor
from .slm import SLMClient

EXIT_NO_RETRY = 3
# MySQL errors where retrying is pointless: 1045 access denied (wrong user/password or host not
# allowed), 1044 access denied to database, 1049 unknown database, 1130 host not allowed to connect
LOGIN_ERRORS = {1044, 1045, 1049, 1130}


class JsonFormatter(logging.Formatter):
    """One JSON object per line - easy to ship to Loki / ELK / CloudWatch."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": self.formatTime(record), "level": record.levelname,
               "logger": record.name, "msg": record.getMessage()}
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


class BufferHandler(logging.Handler):
    """Keeps every log line of this run in memory so it can be saved to the catalog
    (table scan_log) at the end. Then the pod can be deleted without losing its logs."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: list[tuple] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + logging.Formatter().formatException(record.exc_info)
        logged_at = datetime.fromtimestamp(record.created, tz=timezone.utc).replace(tzinfo=None)
        self.records.append((logged_at, record.levelname, record.name[:100], message))


def run(settings: Settings, log_buffer: BufferHandler | None = None) -> int:
    log = logging.getLogger("metascan")
    stats = {"schemas": 0, "tables": 0, "changed": 0, "enriched": 0}
    errors: list[str] = []

    slm = SLMClient(settings.slm)
    slm.ensure_ready()

    # The catalog must be reachable to record anything; everything after start_run is recorded,
    # including a source DB that cannot be reached.
    catalog_conn = connect(settings.catalog)
    source_conn = None
    store = CatalogStore(catalog_conn, settings.source_name)
    store.migrate()
    run_id = store.start_run(settings.slm.model if slm.available else None)
    log.info("scan run %s started for source '%s' (pod %s)", run_id, settings.source_name,
             os.getenv("HOSTNAME", "local"))

    try:
        source_conn = connect(settings.source, autocommit=True)
        extractor = MySQLExtractor(source_conn, settings)
        schemas = extractor.list_schemas()
        log.info("schemas to scan: %s", schemas)

        for schema in schemas:
            try:
                tables = extractor.extract_schema(schema)
            except Exception as exc:
                log.exception("failed to read schema %s", schema)
                errors.append(f"{schema}: {exc}")
                continue
            stats["schemas"] += 1

            for t in tables:
                started = time.monotonic()
                try:
                    existing = store.get_existing(t.schema, t.name)
                    needs_ai = (
                        settings.force_enrich
                        or existing is None
                        or existing["structure_hash"] != t.structure_hash
                        or existing["ai_model"] is None
                        or (existing["ai_model"] == "rules" and slm.available)
                    )
                    enrichment = None
                    if needs_ai:
                        if settings.sample_values:
                            extractor.attach_samples(t)
                        enrichment = slm.enrich(t)
                        stats["enriched"] += 1
                    if store.save_table(run_id, t, enrichment, existing):
                        stats["changed"] += 1
                    stats["tables"] += 1
                    log.info("%s.%s saved (enriched=%s, %.1fs)", t.schema, t.name,
                             needs_ai, time.monotonic() - started)
                except Exception as exc:
                    log.exception("failed to process %s.%s", t.schema, t.name)
                    errors.append(f"{t.schema}.{t.name}: {exc}")

        if not errors:
            dropped = store.mark_dropped(run_id)
            if dropped:
                log.info("%s tables marked as dropped", dropped)
            status = "SUCCESS"
        else:
            status = "PARTIAL"  # don't mark drops when we might have missed tables
        store.finish_run(run_id, status, stats, "\n".join(errors) or None)
        log.info("scan run %s finished: %s %s", run_id, status, stats)
        return 0 if status == "SUCCESS" else 2

    except pymysql.err.OperationalError as exc:
        catalog_conn.rollback()
        if exc.args and exc.args[0] in LOGIN_ERRORS:
            hint = (f"login refused by source {settings.source.host}:{settings.source.port} "
                    f"for user '{settings.source.user}'. Check the password, and that this user may "
                    f"connect from this machine (e.g. CREATE USER 'user'@'%'). Not retrying.")
            log.error("%s Server said: %s", hint, exc)
            store.finish_run(run_id, "FAILED", stats, f"{exc} | {hint}")
            return EXIT_NO_RETRY
        log.exception("scan run failed")
        store.finish_run(run_id, "FAILED", stats, str(exc))
        return 1
    except Exception as exc:
        log.exception("scan run failed")
        catalog_conn.rollback()
        store.finish_run(run_id, "FAILED", stats, str(exc))
        return 1
    finally:
        if log_buffer is not None:
            try:
                catalog_conn.rollback()
                store.save_logs(run_id, log_buffer.records)
            except Exception:
                log.exception("could not save logs of run %s to the catalog", run_id)
        if source_conn is not None:
            source_conn.close()
        catalog_conn.close()


def main() -> None:
    settings = Settings.from_env()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    log_buffer = BufferHandler()
    logging.basicConfig(level=settings.log_level, handlers=[handler, log_buffer])
    sys.exit(run(settings, log_buffer))


if __name__ == "__main__":
    main()
