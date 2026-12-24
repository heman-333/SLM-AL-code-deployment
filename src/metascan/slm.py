"""Enrich table metadata with a Small Language Model served by Ollama.

Why Ollama + a small model (default qwen2.5:1.5b, ~1 GB):
  * runs on CPU, no GPU needed
  * the model lives in its own pod/container, so the scanner image stays tiny
  * JSON-constrained output (format=json) makes responses easy to parse

If the SLM is disabled or unreachable, a rule-based fallback still produces
PII classification, so a scan never fails just because the model is down.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

import requests

from .config import SLMConfig
from .extractor import TableMeta

log = logging.getLogger(__name__)

SENSITIVITY_LEVELS = ("NONE", "INTERNAL", "PII", "SENSITIVE")

# Rule-based fallback (and safety net: rules can only RAISE the SLM's sensitivity, never lower it).
PII_RULES: list[tuple[re.Pattern, str, str]] = [
    (re.compile(r"(^|_)(e_?mail)(_|$)", re.I), "EMAIL", "PII"),
    (re.compile(r"(phone|mobile|msisdn|fax)", re.I), "PHONE", "PII"),
    (re.compile(r"(first|last|middle|full|given|sur)_?name", re.I), "PERSON_NAME", "PII"),
    (re.compile(r"(address|street|zip|postal|postcode)", re.I), "ADDRESS", "PII"),
    (re.compile(r"(dob|birth_?date|date_of_birth)", re.I), "DATE_OF_BIRTH", "PII"),
    (re.compile(r"(^|_)ip(_?addr(ess)?)?(_|$)", re.I), "IP_ADDRESS", "PII"),
    (re.compile(r"(ssn|social_security|national_id|passport|aadhaar|pan_?(no|number))", re.I), "GOVERNMENT_ID", "SENSITIVE"),
    (re.compile(r"(card_?(no|number)|credit_?card|cvv|iban|account_?(no|number)|routing)", re.I), "FINANCIAL", "SENSITIVE"),
    (re.compile(r"(password|passwd|pwd|secret|api_?key|token|salt)", re.I), "CREDENTIAL", "SENSITIVE"),
    (re.compile(r"(salary|income|diagnosis|medical|health|religion|ethnic)", re.I), "SPECIAL_CATEGORY", "SENSITIVE"),
]


@dataclass
class ColumnEnrichment:
    description: str = ""
    sensitivity: str = "NONE"
    pii_type: str | None = None


@dataclass
class TableEnrichment:
    description: str = ""
    domain: str = ""
    columns: dict[str, ColumnEnrichment] = field(default_factory=dict)
    model: str = "rules"


def rule_classify(column_name: str) -> tuple[str, str | None]:
    for pattern, pii_type, level in PII_RULES:
        if pattern.search(column_name):
            return level, pii_type
    return "NONE", None


def _rank(level: str) -> int:
    return SENSITIVITY_LEVELS.index(level) if level in SENSITIVITY_LEVELS else 0


def build_prompt(table: TableMeta) -> str:
    lines = []
    for c in table.columns:
        bits = [c.column_type]
        if c.key == "PRI":
            bits.append("primary key")
        if c.comment:
            bits.append(f'comment="{c.comment}"')
        if c.samples:
            bits.append(f"examples={c.samples}")
        lines.append(f"- {c.name}: {', '.join(bits)}")
    fks = [f"- {f.column_name} -> {f.ref_table}.{f.ref_column}" for f in table.foreign_keys]

    return f"""You are a data catalog assistant. Describe this MySQL table for business users.

Table: {table.schema}.{table.name} ({table.table_type})
Table comment: {table.comment or "(none)"}
Columns:
{chr(10).join(lines)}
Foreign keys:
{chr(10).join(fks) or "(none)"}

Return ONLY JSON in exactly this shape:
{{
  "table_description": "one or two sentences on what the table stores",
  "domain": "a short business domain, e.g. Sales, HR, Finance, Inventory, Auth",
  "columns": [
    {{"name": "<column name>", "description": "short meaning of the column",
      "sensitivity": "NONE|INTERNAL|PII|SENSITIVE", "pii_type": "EMAIL|PHONE|PERSON_NAME|ADDRESS|GOVERNMENT_ID|FINANCIAL|CREDENTIAL|null"}}
  ]
}}
Use PII for data identifying a person, SENSITIVE for credentials, financial, government IDs or health data."""


def parse_response(raw: str, table: TableMeta) -> TableEnrichment:
    """Parse model JSON defensively: small models sometimes add text or miss fields."""
    match = re.search(r"\{.*\}", raw, re.S)
    data = json.loads(match.group(0) if match else raw)

    known = {c.name.lower(): c.name for c in table.columns}
    result = TableEnrichment(
        description=str(data.get("table_description") or "").strip()[:2000],
        domain=str(data.get("domain") or "").strip()[:100],
    )
    for item in data.get("columns") or []:
        if not isinstance(item, dict):
            continue
        name = known.get(str(item.get("name", "")).lower())
        if not name:
            continue  # model hallucinated a column - ignore it
        level = str(item.get("sensitivity") or "NONE").upper()
        pii_type = item.get("pii_type")
        result.columns[name] = ColumnEnrichment(
            description=str(item.get("description") or "").strip()[:1000],
            sensitivity=level if level in SENSITIVITY_LEVELS else "NONE",
            pii_type=str(pii_type).upper()[:50] if pii_type and str(pii_type).lower() != "null" else None,
        )
    return result


def apply_rules(table: TableMeta, enrichment: TableEnrichment) -> TableEnrichment:
    """Make sure every column has an entry and rules can escalate sensitivity."""
    for c in table.columns:
        ce = enrichment.columns.setdefault(c.name, ColumnEnrichment())
        level, pii_type = rule_classify(c.name)
        if _rank(level) > _rank(ce.sensitivity):
            ce.sensitivity, ce.pii_type = level, pii_type
    return enrichment


class SLMClient:
    def __init__(self, cfg: SLMConfig):
        self.cfg = cfg
        self.available = False

    def ensure_ready(self) -> bool:
        if not self.cfg.enabled:
            log.info("SLM disabled; using rule-based classification only")
            return False
        try:
            tags = requests.get(f"{self.cfg.url}/api/tags", timeout=10).json()
            models = {m["name"] for m in tags.get("models", [])}
            if self.cfg.model not in models:
                if not self.cfg.auto_pull:
                    log.warning("Model %s not present on %s", self.cfg.model, self.cfg.url)
                    return False
                log.info("Pulling model %s (first run only, may take a few minutes)...", self.cfg.model)
                r = requests.post(
                    f"{self.cfg.url}/api/pull",
                    json={"model": self.cfg.model, "stream": False},
                    timeout=1800,
                )
                r.raise_for_status()
            self.available = True
        except Exception as exc:
            log.warning("SLM at %s unavailable (%s); falling back to rules", self.cfg.url, exc)
            self.available = False
        return self.available

    def enrich(self, table: TableMeta) -> TableEnrichment:
        enrichment = TableEnrichment()
        if self.available:
            try:
                r = requests.post(
                    f"{self.cfg.url}/api/generate",
                    json={
                        "model": self.cfg.model,
                        "prompt": build_prompt(table),
                        "format": "json",
                        "stream": False,
                        "options": {"temperature": 0, "num_ctx": 8192},
                    },
                    timeout=self.cfg.timeout,
                )
                r.raise_for_status()
                enrichment = parse_response(r.json()["response"], table)
                enrichment.model = self.cfg.model
            except Exception as exc:
                log.warning("SLM enrichment failed for %s.%s: %s", table.schema, table.name, exc)
        return apply_rules(table, enrichment)
