"""Catalog guards for explicit bootstrap. All identifiers and definitions are code constants."""
from sqlalchemy import text


def ensure_trigger(connection, definition):
    # Supply the canonical event order and spelling emitted by pg_get_triggerdef.
    # Compare the whole definition, including WHEN, transition tables, timing,
    # deferral and target function. Function bodies are still synchronized separately.
    expected = " ".join(definition.split())
    words = expected.split()
    name = words[words.index("TRIGGER") + 1]
    table = words[words.index("ON") + 1]
    existing = connection.execute(text("""
        SELECT pg_get_triggerdef(t.oid, true), t.tgenabled = 'O' AND NOT t.tgisinternal
               AND p.pronamespace = c.relnamespace
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE t.tgrelid = to_regclass(:table) AND t.tgname = :name
    """), {"table": table, "name": name}).one_or_none()
    if existing == (expected, True):
        return
    if existing:
        connection.execute(text(f"DROP TRIGGER {name} ON {table}"))
    connection.execute(text(definition))


def ensure_nullability(connection, table, column, *, nullable):
    required = connection.execute(text("""
        SELECT attnotnull FROM pg_attribute WHERE attrelid=to_regclass(:table)
          AND attname=:column AND attnum>0 AND NOT attisdropped
    """), dict(table=table, column=column)).scalar_one()
    if required == nullable:
        action = "DROP" if nullable else "SET"
        connection.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column} {action} NOT NULL"))


def ensure_status_check(connection, table, column, values, *, allow_null=False):
    """Match only the complete, validated PostgreSQL varchar IN expression."""
    name = f"ck_{table}_{column}"
    entries = [f"'{value}'" for value in values]
    members = ", ".join(f"{entry}::character varying" for entry in entries)
    expected = f"(({column})::text = ANY ((ARRAY[{members}])::text[]))"
    if allow_null:
        expected = f"(({column} IS NULL) OR {expected})"
    actual = connection.execute(text("""
        SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint
        WHERE conrelid=to_regclass(:table) AND conname=:name AND contype='c'
    """), dict(table=table, name=name)).one_or_none()
    if actual == (f"CHECK ({expected})", True):
        return
    condition = f"{column} IN ({', '.join(entries)})"
    if allow_null:
        condition = f"{column} IS NULL OR {condition}"
    drop = f"DROP CONSTRAINT {name}, " if actual else ""
    connection.execute(text(f"ALTER TABLE {table} {drop}ADD CONSTRAINT {name} CHECK ({condition})"))
