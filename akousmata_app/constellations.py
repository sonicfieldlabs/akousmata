"""Constellations — saved selections of memories, playable in order.

A constellation is a curated set of akousma ids with a name and a note: a
soundwalk through memories. Stored beside the data
(``<store>/constellations.json``, untracked), resolved against the store at
read time so forgotten members surface as honest absence instead of
disappearing.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from akousmata_app.paths import store_root
from akousmata_app.records import card

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _path():
    return store_root() / "constellations.json"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _load() -> list[dict[str, Any]]:
    path = _path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save(items: list[dict[str, Any]]) -> None:
    _path().write_text(json.dumps(items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def list_constellations() -> list[dict[str, Any]]:
    return [
        {**item, "size": len(item.get("akousma_ids") or [])}
        for item in _load()
    ]


def get(constellation_id: str) -> dict[str, Any] | None:
    for item in _load():
        if item["id"] == constellation_id:
            return item
    return None


def create(name: str, note: str = "", akousma_ids: list[str] | None = None) -> dict[str, Any]:
    name = name.strip()
    if not name:
        raise ValueError("a constellation needs a name")
    slug = _SLUG_RE.sub("-", name.lower()).strip("-") or "constellation"
    item = {
        "id": f"con_{slug[:24]}_{uuid.uuid4().hex[:6]}",
        "name": name,
        "note": note.strip(),
        "akousma_ids": list(dict.fromkeys(akousma_ids or [])),
        "created_at": _now(),
        "updated_at": _now(),
    }
    items = _load()
    items.append(item)
    _save(items)
    return item


def update(constellation_id: str, *, name: str | None = None, note: str | None = None, akousma_ids: list[str] | None = None) -> dict[str, Any]:
    items = _load()
    for item in items:
        if item["id"] == constellation_id:
            if name is not None and name.strip():
                item["name"] = name.strip()
            if note is not None:
                item["note"] = note.strip()
            if akousma_ids is not None:
                item["akousma_ids"] = list(dict.fromkeys(akousma_ids))
            item["updated_at"] = _now()
            _save(items)
            return item
    raise KeyError(f"constellation not found: {constellation_id}")


def add_member(constellation_id: str, akousma_id: str) -> dict[str, Any]:
    items = _load()
    for item in items:
        if item["id"] == constellation_id:
            if akousma_id not in item["akousma_ids"]:
                item["akousma_ids"].append(akousma_id)
                item["updated_at"] = _now()
                _save(items)
            return item
    raise KeyError(f"constellation not found: {constellation_id}")


def remove_member(constellation_id: str, akousma_id: str) -> dict[str, Any]:
    items = _load()
    for item in items:
        if item["id"] == constellation_id:
            if akousma_id in item["akousma_ids"]:
                item["akousma_ids"].remove(akousma_id)
                item["updated_at"] = _now()
                _save(items)
            return item
    raise KeyError(f"constellation not found: {constellation_id}")


def delete(constellation_id: str) -> bool:
    items = _load()
    kept = [item for item in items if item["id"] != constellation_id]
    if len(kept) == len(items):
        return False
    _save(kept)
    return True


def resolve(store, constellation: dict[str, Any]) -> dict[str, Any]:
    """Members as cards, in walk order; forgotten members stay visible as
    absences (the constellation remembers what the store forgot)."""
    members: list[dict[str, Any]] = []
    playable = 0
    from akousmata_app.records import resolve_audio_path

    for akousma_id in constellation.get("akousma_ids") or []:
        record = store.get(akousma_id)
        if record is None:
            members.append({"akousma_id": akousma_id, "missing": True, "summary": "(forgotten memory)", "has_audio": False})
            continue
        entry = card(record)
        entry["missing"] = False
        entry["playable"] = resolve_audio_path(store, record) is not None
        playable += 1 if entry["playable"] else 0
        members.append(entry)
    return {**constellation, "members": members, "playable_count": playable}


def export_auditum_collection(store, constellation: dict[str, Any]) -> dict[str, Any]:
    """Export a constellation as a validated Tier 2 ``auditum.collection/1`` document.

    Preserves walk order and surfaces forgotten/removed members honestly via
    ``status: "forgotten"`` + ``absence_reason`` under ``missing_member_policy: "surface_absence"``.
    """
    import hashlib
    import tempfile
    from pathlib import Path
    import auditum
    from akousma.auditum_bridge import akousma_to_auditum

    members: list[dict[str, Any]] = []
    indexed_by_akm: dict[str, dict[str, Any]] = {}
    for entry in store.list_auditums(limit=1000):
        aid = entry.get("akousma_id")
        if isinstance(aid, str) and aid:
            indexed_by_akm[aid] = entry

    for akousma_id in constellation.get("akousma_ids") or []:
        logical_urn = f"urn:sfl:akousma:{akousma_id}"
        record = store.get(akousma_id)
        if record is None:
            placeholder_hex = hashlib.sha256(f"forgotten:{akousma_id}".encode("utf-8")).hexdigest()
            members.append({
                "genesis_id": f"sha256:{placeholder_hex}",
                "status": "forgotten",
                "absence_reason": "Memory forgotten or no longer present in the local store.",
                "logical_ids": [logical_urn],
                "role": "constellation_member",
            })
            continue

        indexed = indexed_by_akm.get(akousma_id)
        if indexed and indexed.get("genesis_id") and indexed.get("head_ids"):
            gid = indexed["genesis_id"]
            heads = list(indexed["head_ids"])
        else:
            # Derive deterministic genesis_id & head_ids via a lightweight metadata-only snapshot
            with tempfile.TemporaryDirectory(prefix="akousmata-con-") as td:
                snap = Path(td) / "member.auditum"
                akousma_to_auditum(
                    record,
                    store=store,
                    output_path=snap,
                    target_projection="absent",
                    include_audio=False,
                    include_markdown=False,
                )
                rep = auditum.verify(snap)
            rep.raise_if_invalid()
            gid = rep.manifest["genesis_id"]
            heads = list(rep.manifest["head_ids"])

        m_entry: dict[str, Any] = {
            "genesis_id": gid,
            "status": "present",
            "head_ids": heads,
            "logical_ids": [logical_urn],
            "role": "constellation_member",
        }
        dur = (record.get("audio") or {}).get("duration_seconds")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0:
            m_entry["duration_ms"] = round(float(dur) * 1000.0, 3)
        members.append(m_entry)

    if not members:
        raise ValueError("Cannot export an empty constellation as auditum.collection/1")

    doc: dict[str, Any] = {
        "schema": "auditum.collection/1",
        "collection_id": constellation["id"],
        "collection_kind": "constellation",
        "missing_member_policy": "surface_absence",
        "title": constellation["name"],
        "created_at": constellation.get("created_at") or _now(),
        "logical_ids": [f"urn:sfl:akousmata:constellation:{constellation['id']}"],
        "members": members,
    }
    if constellation.get("note"):
        doc["description"] = str(constellation["note"])[:4096]
    return auditum.validate_collection(doc)
