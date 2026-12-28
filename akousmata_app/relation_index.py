"""Add canonical metadata to Earworm's existing relation_edges index."""

import base64
import hashlib
import json

# Preserve the established (from_id, rel_type, to_id) primary key/API. Multiple
# distinct criterion-bearing relations on that tuple remain separate payloads.
_PAYLOAD = """COALESCE((SELECT json_group_array(json(j.value))
 FROM akousmata a, json_each(a.record, '$.lineage.relations') j
 WHERE a.akousma_id=relation_edges.from_id
 AND json_extract(j.value,'$.type')=relation_edges.rel_type
 AND json_extract(j.value,'$.target_akousma_id')=relation_edges.to_id), '[]')"""


_EXPECTED_TRIGGERS = frozenset({
    "akousmata_relation_metadata_insert",
    "akousmata_relation_metadata_record",
    "relation_revision_akousmata_INSERT",
    "relation_revision_akousmata_UPDATE",
    "relation_revision_akousmata_DELETE",
    "relation_revision_relation_edges_INSERT",
    "relation_revision_relation_edges_UPDATE",
    "relation_revision_relation_edges_DELETE",
})


def _schema_ready(conn) -> bool:
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(relation_edges)").fetchall()}
    if "metadata_json" not in columns:
        return False
    state_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relation_index_state'"
    ).fetchone()
    if state_table is None:
        return False
    triggers = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
    }
    if not _EXPECTED_TRIGGERS.issubset(triggers):
        return False
    row = conn.execute("SELECT 1 FROM relation_index_state WHERE id=1").fetchone()
    return row is not None


def ensure(store):
    if getattr(store, "_relation_index_ensured", False):
        return
    conn = store.conn
    if _schema_ready(conn):
        store._relation_index_ensured = True
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _schema_ready(conn):
            conn.rollback()
            store._relation_index_ensured = True
            return
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(relation_edges)")}
        if "metadata_json" not in columns:
            conn.execute(
                "ALTER TABLE relation_edges ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '[]'"
            )
            conn.execute("UPDATE relation_edges SET metadata_json=" + _PAYLOAD)
        conn.execute(
            """CREATE TRIGGER IF NOT EXISTS akousmata_relation_metadata_insert
            AFTER INSERT ON relation_edges BEGIN
            UPDATE relation_edges SET metadata_json="""
            + _PAYLOAD
            + """
            WHERE from_id=NEW.from_id AND rel_type=NEW.rel_type AND to_id=NEW.to_id; END"""
        )
        conn.execute(
            """CREATE TRIGGER IF NOT EXISTS akousmata_relation_metadata_record
            AFTER UPDATE OF record ON akousmata BEGIN
            UPDATE relation_edges SET metadata_json="""
            + _PAYLOAD
            + """
            WHERE from_id=NEW.akousma_id; END"""
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS relation_index_state (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)"
        )
        conn.execute("INSERT OR IGNORE INTO relation_index_state VALUES(1,0)")
        for table in ("akousmata", "relation_edges"):
            for action in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(
                    f"CREATE TRIGGER IF NOT EXISTS relation_revision_{table}_{action} AFTER {action} ON {table} BEGIN UPDATE relation_index_state SET revision=revision+1 WHERE id=1; END"
                )
        conn.commit()
        store._relation_index_ensured = True
    except Exception:
        conn.rollback()
        raise


def page(store, identifier, *, limit=50, cursor=None, rel_type=None):
    if not 1 <= limit <= 200:
        raise ValueError("limit must be 1-200")
    ensure(store)
    revision = store.conn.execute(
        "SELECT revision FROM relation_index_state WHERE id=1"
    ).fetchone()[0]
    sequence = store.change_sequence()
    digest_key = [identifier, rel_type, revision, sequence]
    fingerprint = hashlib.sha256(json.dumps(digest_key).encode()).hexdigest()
    offset = 0
    if cursor:
        try:
            if len(cursor) > 512:
                raise ValueError()
            decoded = json.loads(base64.urlsafe_b64decode(cursor))
            offset = decoded["offset"]
            if type(offset) is not int or offset < 0:
                raise ValueError()
            if decoded["view"] != fingerprint:
                raise RuntimeError("Relation view changed; restart pagination")
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("Invalid relation cursor") from exc
    # Keep the canonical index for untouched sources. Recompute complete
    # relation sets for edited sources before direction filtering or paging.
    edges = []
    for row in store.conn.execute("""
        SELECT e.from_id, e.to_id, j.key AS ordinal, j.value AS payload,
               EXISTS(SELECT 1 FROM akousmata WHERE akousma_id=e.to_id) AS present
        FROM relation_edges e, json_each(e.metadata_json) j
        WHERE (e.from_id=? OR e.to_id=?) AND (? IS NULL OR e.rel_type=?)
        AND NOT EXISTS (SELECT 1 FROM record_overlays o WHERE o.target_akousma_id=e.from_id)
        """, (identifier, identifier, rel_type, rel_type)):
        edges.append(dict(source_ref=row["from_id"], target_ref=row["to_id"],
                          relation=json.loads(row["payload"]), ordinal=row["ordinal"],
                          target_missing=not bool(row["present"]),
                          direction="outgoing" if row["from_id"] == identifier else "incoming"))
    for (source,) in store.conn.execute("SELECT DISTINCT target_akousma_id FROM record_overlays"):
        record = store.effective_record(source) or {}
        ordinals = {}
        for rel in record.get("lineage", {}).get("relations", []):
            target, kind = rel.get("target_akousma_id"), rel.get("type")
            if not target or not kind or identifier not in (source, target) or (rel_type and kind != rel_type):
                continue
            key = (kind, target)
            ordinal = ordinals.get(key, 0)
            ordinals[key] = ordinal + 1
            edges.append(dict(source_ref=source, target_ref=target, relation=rel, ordinal=ordinal,
                              target_missing=store.get(target) is None,
                              direction="outgoing" if source == identifier else "incoming"))
    edges.sort(key=lambda e: (e["source_ref"], e["relation"]["type"], e["target_ref"], e["ordinal"]))
    total = len(edges)
    edges = edges[offset:offset + limit]
    if (
        sequence != store.change_sequence() or revision
        != store.conn.execute(
            "SELECT revision FROM relation_index_state WHERE id=1"
        ).fetchone()[0]
    ):
        raise RuntimeError("Relation view changed; restart pagination")
    end = offset + limit
    next_cursor = (
        base64.urlsafe_b64encode(
            json.dumps(dict(view=fingerprint, offset=end)).encode()
        ).decode()
        if end < total
        else None
    )
    return dict(
        contract="akousmata/relation-index/v1",
        edges=edges,
        next_cursor=next_cursor,
        total=total,
    )
