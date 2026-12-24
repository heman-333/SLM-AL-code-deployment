from metascan.catalog import SCHEMA_FILE, split_sql
from metascan.extractor import ColumnMeta, TableMeta
from metascan.slm import TableEnrichment, apply_rules, build_prompt, parse_response, rule_classify


def make_table() -> TableMeta:
    t = TableMeta(schema="shop", name="customers", table_type="BASE TABLE", engine="InnoDB",
                  row_estimate=10, data_bytes=16384, comment="", created_at=None, updated_at=None)
    for i, (name, typ) in enumerate([("id", "int"), ("email", "varchar(255)"),
                                     ("password_hash", "char(60)"), ("city", "varchar(80)")], 1):
        t.columns.append(ColumnMeta(name=name, ordinal=i, data_type=typ.split("(")[0], column_type=typ,
                                    is_nullable=False, default=None, key="PRI" if name == "id" else "",
                                    extra="", comment=""))
    return t


def test_rule_classify():
    assert rule_classify("customer_email") == ("PII", "EMAIL")
    assert rule_classify("password_hash")[0] == "SENSITIVE"
    assert rule_classify("phone_number")[1] == "PHONE"
    assert rule_classify("order_total") == ("NONE", None)


def test_parse_response_ignores_hallucinated_columns_and_extra_text():
    raw = """Sure! {"table_description": "Customers of the shop.", "domain": "Sales",
      "columns": [{"name": "EMAIL", "description": "Contact email", "sensitivity": "pii", "pii_type": "email"},
                  {"name": "not_a_column", "description": "x", "sensitivity": "NONE"},
                  {"name": "city", "description": "City", "sensitivity": "bogus", "pii_type": "null"}]}"""
    e = parse_response(raw, make_table())
    assert e.description == "Customers of the shop."
    assert e.domain == "Sales"
    assert set(e.columns) == {"email", "city"}
    assert e.columns["email"].sensitivity == "PII"
    assert e.columns["email"].pii_type == "EMAIL"
    assert e.columns["city"].sensitivity == "NONE"
    assert e.columns["city"].pii_type is None


def test_rules_escalate_but_never_lower():
    t = make_table()
    e = parse_response('{"columns": [{"name": "password_hash", "sensitivity": "NONE"},'
                       ' {"name": "city", "sensitivity": "PII", "pii_type": "ADDRESS"}]}', t)
    e = apply_rules(t, e)
    assert e.columns["password_hash"].sensitivity == "SENSITIVE"  # raised by rules
    assert e.columns["city"].sensitivity == "PII"                 # kept from model
    assert set(e.columns) == {c.name for c in t.columns}          # every column present


def test_rules_only_fallback():
    e = apply_rules(make_table(), TableEnrichment())
    assert e.model == "rules"
    assert e.columns["email"].sensitivity == "PII"


def test_structure_hash_changes_only_on_structure():
    a, b = make_table(), make_table()
    b.row_estimate = 999_999  # data change -> same hash
    assert a.structure_hash == b.structure_hash
    b.columns[1].column_type = "varchar(320)"  # structure change -> new hash
    assert a.structure_hash != b.structure_hash


def test_prompt_mentions_every_column():
    prompt = build_prompt(make_table())
    for name in ("id", "email", "password_hash", "city"):
        assert f"- {name}:" in prompt


def test_buffer_handler_captures_messages_and_tracebacks():
    import logging

    from metascan.__main__ import BufferHandler

    buf = BufferHandler()
    log = logging.getLogger("test.buffer")
    log.addHandler(buf)
    log.setLevel(logging.INFO)
    log.info("hello %s", "world")
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("failed")
    log.removeHandler(buf)

    assert [r[1] for r in buf.records] == ["INFO", "ERROR"]
    assert buf.records[0][3] == "hello world"
    assert "ValueError: boom" in buf.records[1][3]


def test_schema_sql_splits_into_create_statements():
    stmts = split_sql(SCHEMA_FILE.read_text())
    assert len(stmts) == 6
    assert all(s.startswith("CREATE TABLE IF NOT EXISTS") for s in stmts)
