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


_ALLOWED_PRIVACY_MODES = frozenset({"session", "saved", "shared", "public", "standard"})
_ALLOWED_RAW_AUDIO_POLICIES = frozenset({
    "saved", "external_ref", "temp", "not_stored", "retained", "external", "keep",
})
_ALLOWED_CONSENT_STATUS_VALUES = frozenset({"owned", "licensed", "public_domain"})
_ALLOWED_PERMISSION_VALUES = frozenset({
    "owned", "licensed", "public_domain", "granted", "allowed", "allow", "explicit", "ok",
})


def _restricted_field(key: str, item: Any) -> bool:
    if key in {"privacy", "visibility", "disclosure", "audience", "scope"}:
        return isinstance(item, str) and item.strip().lower() in {"private", "owner_local", "restricted", "incognito"}
    if key in {"private", "restricted", "private_overlay", "overlay_private"}:
        return item is True
    if key == "target_field":
        return item in ("overlay.private_body", "overlay.private_entries")
    if key == "covenant" and isinstance(item, dict):
        from akousma.retained_policy import blocks_untyped_prose

        return bool(
            set(item) & {"prose", "body", "full_text", "rules_text", "raw_text"}
            or blocks_untyped_prose(item)
            or "no-untyped-prose" in (item.get("rules_applied") or ())
        )
    if key == "privacy_mode":
        return not isinstance(item, str) or item.strip().lower() not in _ALLOWED_PRIVACY_MODES
    if key == "raw_audio_policy":
        return not isinstance(item, str) or item.strip().lower() not in _ALLOWED_RAW_AUDIO_POLICIES
    if key == "consent_status":
        return not isinstance(item, str) or item.strip().lower() not in _ALLOWED_CONSENT_STATUS_VALUES
    if key in {"consent", "permission"}:
        return not isinstance(item, str) or item.strip().lower() not in _ALLOWED_PERMISSION_VALUES
    return False


def _has_restricted_privacy_policy(value: Any) -> bool:
    if isinstance(value, dict):
        # An annotation can encode a field as a key/value pair before folding.
        if isinstance(value.get("key"), str) and "value" in value and _restricted_field(value["key"], value["value"]):
            return True
        for key, item in value.items():
            if _restricted_field(key, item) or _has_restricted_privacy_policy(item):
                return True
    elif isinstance(value, list):
        return any(_has_restricted_privacy_policy(v) for v in value)
    return False


def _collection_record_snapshot_eligible(record: dict[str, Any]) -> bool:
    from akousma.retained_policy import blocks_untyped_prose, retained_covenant
    from akousmata_app.exports import exportable

    if not exportable(record)[0]:
        return False
    if _has_restricted_privacy_policy(record):
        return False
    if blocks_untyped_prose(retained_covenant(record)):
        return False
    return True


def _collection_member_eligible(store, record: dict[str, Any]) -> bool:
    from akousmata_app.records import effective_record

    if not _collection_record_snapshot_eligible(record):
        return False
    eff = effective_record(store, record["akousma_id"], base=record) or record
    if eff is not record and not _collection_record_snapshot_eligible(eff):
        return False
    return True


def _sanitize_collection_text(
    text: Any,
    *,
    max_len: int,
    fallback: str | None = None,
) -> str | None:
    from auditum.manifest import unsafe_text
    from akousma.auditum_bridge import has_inline_audio_payload
    from akousmata_app.exports import _LOCAL_PATH_RE, _WINDOWS_PATH_RE

    if not isinstance(text, str):
        return fallback
    cleaned = " ".join(text.split())
    if not cleaned or has_inline_audio_payload(cleaned):
        return fallback
    if not unsafe_text(cleaned):
        return cleaned[:max_len]

    scrubbed = _LOCAL_PATH_RE.sub("[redacted]", cleaned)
    scrubbed = _WINDOWS_PATH_RE.sub("[redacted]", scrubbed)
    safe_tokens = [
        "[redacted]" if unsafe_text(tok) else tok
        for tok in scrubbed.split()
    ]
    candidate = " ".join(safe_tokens).strip()
    if (
        not candidate
        or all(tok == "[redacted]" for tok in candidate.split())
        or unsafe_text(candidate)
        or has_inline_audio_payload(candidate)
    ):
        return fallback
    return candidate[:max_len]


def export_auditum_collection(store, constellation: dict[str, Any]) -> dict[str, Any]:
    """Export a constellation as a validated Tier 2 ``auditum.collection/1`` document.

    Preserves walk order and surfaces forgotten, withheld, and unavailable members
    honestly under ``missing_member_policy: "surface_absence"``.
    """
    import hashlib
    import math
    import tempfile
    from pathlib import Path
    import auditum
    from auditum.manifest import unsafe_text
    from akousma.auditum_bridge import _normalize_rfc3339, akousma_to_auditum, has_inline_audio_payload

    def _safe_logical_ids(raw_id: str, prefix: str) -> list[str] | None:
        if not isinstance(raw_id, str) or not raw_id or raw_id != raw_id.strip():
            return None
        if (
            "/" in raw_id
            or "\\" in raw_id
            or ".." in raw_id
            or raw_id.startswith(".")
            or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_id)
        ):
            return None
        if unsafe_text(raw_id) or has_inline_audio_payload(raw_id):
            return None
        urn = f"{prefix}{raw_id}"
        if unsafe_text(urn) or has_inline_audio_payload(urn):
            return None
        return [urn]

    members: list[dict[str, Any]] = []

    for akousma_id in constellation.get("akousma_ids") or []:
        safe_member_lids = _safe_logical_ids(akousma_id, "urn:sfl:akousma:")
        if store.forgotten(akousma_id) is not None:
            placeholder_hex = hashlib.sha256(f"forgotten:{akousma_id}".encode("utf-8")).hexdigest()
            # Never emit original logical_ids on forgotten placeholders.
            members.append({
                "genesis_id": f"sha256:{placeholder_hex}",
                "status": "forgotten",
                "absence_reason": "Memory has a forgetting receipt in the local store.",
                "role": "constellation_member",
            })
            continue

        record = store.get(akousma_id)
        if record is None:
            placeholder_hex = hashlib.sha256(f"unavailable:{akousma_id}".encode("utf-8")).hexdigest()
            entry = {
                "genesis_id": f"sha256:{placeholder_hex}",
                "status": "unavailable",
                "absence_reason": "Memory is not present in the local store.",
                "role": "constellation_member",
            }
            if safe_member_lids is not None:
                entry["logical_ids"] = safe_member_lids
            members.append(entry)
            continue

        if not _collection_member_eligible(store, record):
            placeholder_hex = hashlib.sha256(f"withheld:{akousma_id}".encode("utf-8")).hexdigest()
            members.append({
                "genesis_id": f"sha256:{placeholder_hex}",
                "status": "withheld",
                "absence_reason": "Memory is withheld under current disclosure or covenant policy.",
                "role": "constellation_member",
            })
            continue

        try:
            indexed = store.canonical_auditum_for(akousma_id)
        except (ValueError, OverflowError, auditum.AuditumError):
            indexed = None
        if indexed and indexed.get("genesis_id") and indexed.get("head_ids"):
            from akousmata_app.auditum_io import archive_export_eligible

            gid = indexed["genesis_id"]
            ok, status_reason, ctx = archive_export_eligible(store, gid)
            if not ok or ctx is None:
                placeholder_hex = hashlib.sha256(f"{status_reason or 'withheld'}:{akousma_id}".encode("utf-8")).hexdigest()
                members.append({
                    "genesis_id": f"sha256:{placeholder_hex}",
                    "status": "forgotten" if status_reason == "forgotten" else "withheld",
                    "absence_reason": (
                        "Memory has a forgetting receipt in the local store."
                        if status_reason == "forgotten"
                        else "Memory is withheld under current disclosure or policy verification."
                    ),
                    "role": "constellation_member",
                })
                continue
            heads = list(ctx["manifest"]["head_ids"])
        else:
            # Derive deterministic genesis_id & head_ids via a lightweight metadata-only snapshot
            try:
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
            except (ValueError, auditum.AuditumError):
                placeholder_hex = hashlib.sha256(f"withheld:{akousma_id}".encode("utf-8")).hexdigest()
                members.append({
                    "genesis_id": f"sha256:{placeholder_hex}",
                    "status": "withheld",
                    "absence_reason": "Memory is withheld under current export policy.",
                    "role": "constellation_member",
                })
                continue
            gid = rep.manifest["genesis_id"]
            heads = list(rep.manifest["head_ids"])

        m_entry: dict[str, Any] = {
            "genesis_id": gid,
            "status": "present",
            "head_ids": heads,
            "role": "constellation_member",
        }
        if safe_member_lids is not None:
            m_entry["logical_ids"] = safe_member_lids
        dur = (record.get("audio") or {}).get("duration_seconds")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool):
            try:
                dur_f = float(dur)
                dur_ms = round(dur_f * 1000.0, 3)
            except (OverflowError, ValueError):
                dur_f = None
                dur_ms = None
            if (
                dur_f is not None
                and dur_ms is not None
                and math.isfinite(dur_f)
                and math.isfinite(dur_ms)
                and dur_ms >= 0
            ):
                m_entry["duration_ms"] = dur_ms
        members.append(m_entry)

    if not members:
        raise ValueError("Cannot export an empty constellation as auditum.collection/1")

    cid = str(constellation["id"])
    title_fallback = (
        f"Constellation {cid}"[:512]
        if _safe_logical_ids(cid, "urn:sfl:akousmata:constellation:") is not None
        else "Untitled constellation"
    )
    safe_title = _sanitize_collection_text(
        constellation.get("name"),
        max_len=512,
        fallback=title_fallback,
    )
    doc: dict[str, Any] = {
        "schema": "auditum.collection/1",
        "collection_id": cid,
        "collection_kind": "constellation",
        "missing_member_policy": "surface_absence",
        "title": safe_title,
        "created_at": _normalize_rfc3339(constellation.get("created_at") or _now()),
        "members": members,
    }
    safe_con_lids = _safe_logical_ids(cid, "urn:sfl:akousmata:constellation:")
    if safe_con_lids is not None:
        doc["logical_ids"] = safe_con_lids
    safe_desc = _sanitize_collection_text(constellation.get("note"), max_len=4096, fallback=None)
    if safe_desc:
        doc["description"] = safe_desc
    return auditum.validate_collection(doc)
