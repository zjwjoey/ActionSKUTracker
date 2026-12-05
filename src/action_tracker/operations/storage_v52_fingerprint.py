"""Stream versioned fingerprints for the entire persistent SQLite schema."""
from hashlib import sha256

from .storage_v5_changes import canonical, encode, quote, schema_hash
from .storage_v5_epoch import RecoveryError, head

CONTRACT = "STORAGE_V5_FINGERPRINT_V2"


def table_inventory(db):
    for _schema, name, kind, _count, without_rowid, strict in sorted(
            db.execute("PRAGMA main.table_list"), key=lambda item: item[1]):
        qualified = quote(name)
        columns = [{"name": row[1], "declared_type": row[2], "not_null": bool(row[3]),
                    "default_sql": row[4], "primary_key_order": row[5], "hidden": row[6]}
                   for row in db.execute(f"PRAGMA main.table_xinfo({qualified})")]
        primary = [column["name"] for column in sorted(columns, key=lambda c: c["primary_key_order"])
                   if column["primary_key_order"]]
        category = "PERSISTENT_BUSINESS"
        exclusion = None
        if kind == "view" or name == "sqlite_schema":
            category = "SCHEMA"
            exclusion = "DEFINITION_BOUND_BY_SCHEMA_HASH"
        elif name.startswith("sqlite_stat") and name in {"sqlite_stat1", "sqlite_stat2", "sqlite_stat3", "sqlite_stat4"}:
            category = "SQLITE_OPTIMIZER_STATISTICS"
            exclusion = "SQLITE_REGENERABLE_STATISTICS"
        elif kind != "table" or (name.startswith("sqlite_") and name != "sqlite_sequence"):
            raise RecoveryError(f"V52_FINGERPRINT_UNSUPPORTED_PERSISTENT_OBJECT:{name}")
        elif name in {"sqlite_sequence", "schema_metadata", "schema_migrations", "storage_v5_recovery_head"}:
            category = "RECOVERY_CONTROL"
        yield {"table_name": name, "table_category": category, "primary_key": primary,
               "included": exclusion is None, "exclusion_reason": exclusion, "columns": columns,
               "without_rowid": bool(without_rowid), "strict": bool(strict)}


def _key(db, table):
    name = table["table_name"]
    columns = table["columns"]
    primary = table["primary_key"]
    if primary:
        condition = " OR ".join(f"{quote(column)} IS NULL" for column in primary)
        if not db.execute(f"SELECT 1 FROM main.{quote(name)} WHERE {condition} LIMIT 1").fetchone():
            return primary, "PRIMARY_KEY"
    if not table["without_rowid"]:
        shadowed = {column["name"].casefold() for column in columns}
        rowid = next((value for value in ("rowid", "_rowid_", "oid") if value not in shadowed), None)
        if rowid is not None:
            return [rowid], "CAPTURED_ROWID"
    raise RecoveryError(f"V52_FINGERPRINT_STABLE_IDENTITY_MISSING:{name}")


def persistent_table_fingerprints(db):
    """Fingerprint persistent tables in an adopted or legacy SQLite read transaction."""
    tables = {}
    for table in table_inventory(db):
        name = table["table_name"]
        tables[name] = {**table, "identity": None, "row_count": None, "content_sha256": None}
        if not table["included"]:
            continue
        keys, identity = _key(db, table)
        names = [column["name"] for column in table["columns"] if column["hidden"] in (0, 2, 3)]
        if identity == "CAPTURED_ROWID":
            names = keys + names
        select = ", ".join(map(quote, names))
        order = ", ".join(f"{quote(key)} COLLATE BINARY" for key in keys)
        digest = sha256()
        count = 0
        for row in db.execute(f"SELECT {select} FROM main.{quote(name)} ORDER BY {order}"):
            digest.update(canonical(encode(row)))
            digest.update(b"\n")
            count += 1
        tables[name].update(identity={"kind": identity, "columns": keys}, row_count=count,
                            content_sha256=digest.hexdigest())
    return tables


def fingerprints_v2(db):
    """Run against a pinned SQLite read transaction or a locked writer."""
    actual = head(db)
    schema = schema_hash(db)
    if schema != actual["schema_hash"]:
        raise RecoveryError("V52_FINGERPRINT_SCHEMA_DOES_NOT_MATCH_HEAD")
    return {"fingerprint_contract_version": CONTRACT, "database_id": actual["database_id"],
            "schema_hash": schema, "commit_id": actual["business_commit"], "epoch_id": actual["epoch_id"],
            "sequence": actual["sequence"], "tables": persistent_table_fingerprints(db)}
