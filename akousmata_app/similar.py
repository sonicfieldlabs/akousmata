"""Kin by resemblance over stored features and optional local embeddings.

No models: similarity is computed from what the memories already carry —
shared tags, overlapping description tokens, duration proximity, and (when
producers stored them) overlapping numeric features. A producer may also
store a local embedding vector; Akousmata compares it but never calls a remote
embedding service. Every score comes with its basis, so resemblance stays an
argument, not an oracle.
"""
from __future__ import annotations

import json
import math
import re
import threading
from typing import Any

from akousma.auditum_bridge import _PRIVATE_FIELD_NAMES, has_inline_audio_payload
from akousma.model_ecology import embedding as validated_embedding
from akousma.retained_policy import blocks_untyped_prose, retained_covenant

from akousmata_app.acoustic.catalog import allowed as acoustic_allowed
from akousmata_app.exports import exportable
from akousmata_app.records import card, effective_record, summary_line

_PRIVATE_SCOPE_VALUES = frozenset({"private", "owner_local", "restricted", "incognito"})
_RAW_COVENANT_PROSE_KEYS = frozenset({"prose", "body", "full_text", "rules_text", "raw_text"})

_TOKEN_RE = re.compile(r"[a-zà-öø-ÿ]{3,}")
_STOP = {
    "the", "and", "with", "from", "that", "this", "for", "over", "under", "into",
    "una", "los", "las", "del", "con", "por", "para", "que", "sound", "audio",
}


def _tokens(record: dict[str, Any]) -> set[str]:
    parts = [summary_line(record)]
    for entry in (record.get("listening") or {}).values():
        if isinstance(entry, dict):
            payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
            for key in ("caption", "summary", "notes", "main_reading", "brief"):
                value = payload.get(key) if isinstance(payload, dict) else None
                if isinstance(value, str):
                    parts.append(value)
            if isinstance(entry.get("summary"), str):
                parts.append(entry["summary"])
    text = " ".join(parts).lower()
    return {t for t in _TOKEN_RE.findall(text) if t not in _STOP}


def _features(record: dict[str, Any]) -> dict[str, float]:
    found: dict[str, float] = {}
    for entry in (record.get("listening") or {}).values():
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
        features = payload.get("features") if isinstance(payload, dict) else None
        if isinstance(features, dict):
            for key, value in features.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    found[str(key)] = float(value)
    return found


def _embedding(record: dict[str, Any]) -> tuple[str, list[float]] | None:
    """Find an already-computed local embedding without generating one."""
    candidates: list[Any] = []
    app_extension = (record.get("extensions") or {}).get("akousmata.app") or {}
    if isinstance(app_extension, dict):
        candidates.extend([app_extension.get("embedding"), app_extension.get("embedding_vector")])
    for entry in (record.get("listening") or {}).values():
        if not isinstance(entry, dict):
            continue
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
        if isinstance(payload, dict):
            candidates.extend([payload.get("embedding"), payload.get("embedding_vector")])
    for candidate in candidates:
        parsed = validated_embedding(candidate)
        if parsed is not None:
            return parsed
    return None


def _embedding_cosine(left, right) -> float | None:
    if left[0] != right[0]:
        return None
    a, b = left[1], right[1]
    # Normalize before multiplying to avoid overflow on finite large vectors.
    an, bn = math.hypot(*a), math.hypot(*b)
    if not math.isfinite(an) or not math.isfinite(bn) or an <= 1e-12 or bn <= 1e-12:
        return None
    return max(-1.0, min(1.0, sum((x / an) * (y / bn) for x, y in zip(a, b))))


_CORPUS_LOCK = threading.RLock()
_CORPUS_CACHE: dict[str, Any] = {"key": None, "items": []}


def _corpus(store) -> list[dict[str, Any]]:
    with _CORPUS_LOCK:
        return _cached_corpus(store)


def _cached_corpus(store) -> list[dict[str, Any]]:
    """Parsed records with precomputed tokens/features/embeddings, cached per
    process. Connection identity prevents cross-store reuse; total_changes and
    data_version invalidate local and external writes, including in-place updates."""
    row = store.conn.execute("SELECT COUNT(*) AS n, MAX(rowid) AS r FROM akousmata").fetchone()
    key = (store.conn, store.conn.total_changes,
           store.conn.execute("PRAGMA data_version").fetchone()[0], row["n"], row["r"])
    if _CORPUS_CACHE["key"] != key:
        items = []
        for db_row in store.conn.execute("SELECT record FROM akousmata").fetchall():
            record = json.loads(db_row["record"])
            items.append({
                "record": record,
                "tokens": _tokens(record),
                "features": _features(record),
                "embedding": _embedding(record),
            })
        _CORPUS_CACHE["key"] = key
        _CORPUS_CACHE["items"] = items
    return _CORPUS_CACHE["items"]


def similar(store, akousma_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    origin = store.get(akousma_id)
    if origin is None:
        raise KeyError(f"akousma not found: {akousma_id}")
    origin_tags = set(origin.get("tags") or [])
    origin_tokens = _tokens(origin)
    origin_features = _features(origin)
    origin_embedding = _embedding(origin)
    origin_duration = (origin.get("audio") or {}).get("duration_seconds")
    origin_hash = (origin.get("audio") or {}).get("content_hash")

    scored: list[dict[str, Any]] = []
    for item in _corpus(store):
        record = item["record"]
        if record["akousma_id"] == akousma_id:
            continue
        score = 0.0
        basis: list[str] = []

        if origin_hash and (record.get("audio") or {}).get("content_hash") == origin_hash:
            score += 1.0
            basis.append("identical audio content")

        tags = set(record.get("tags") or [])
        shared_tags = origin_tags & tags
        if shared_tags:
            score += 0.45 * len(shared_tags) / max(1, len(origin_tags | tags))
            basis.append("shared tags: " + ", ".join(sorted(shared_tags)[:4]))

        tokens = item["tokens"]
        shared_tokens = origin_tokens & tokens
        if shared_tokens and origin_tokens and tokens:
            cosine = len(shared_tokens) / math.sqrt(len(origin_tokens) * len(tokens))
            if cosine > 0.08:
                score += 0.4 * cosine
                basis.append("description overlap: " + ", ".join(sorted(shared_tokens)[:5]))

        duration = (record.get("audio") or {}).get("duration_seconds")
        if isinstance(origin_duration, (int, float)) and isinstance(duration, (int, float)) and max(origin_duration, duration) > 0:
            proximity = 1.0 - min(1.0, abs(origin_duration - duration) / max(origin_duration, duration))
            if proximity > 0.8:
                score += 0.08 * proximity
                basis.append("similar duration")

        features = item["features"]
        shared_keys = [k for k in origin_features if k in features]
        if len(shared_keys) >= 3:
            distances = []
            for key in shared_keys:
                a, b = origin_features[key], features[key]
                denominator = max(abs(a), abs(b), 1e-6)
                distances.append(min(1.0, abs(a - b) / denominator))
            closeness = 1.0 - sum(distances) / len(distances)
            if closeness > 0.5:
                score += 0.35 * closeness
                basis.append(f"feature closeness over {len(shared_keys)} shared measurements")

        embedding = item["embedding"]
        if origin_embedding is not None and embedding is not None:
            cosine = _embedding_cosine(origin_embedding, embedding)
            if cosine is not None and cosine > 0.2:
                score += 0.6 * max(0.0, cosine)
                basis.append(f"local embedding cosine {cosine:.3f} ({len(embedding[1])} dimensions)")

        if score > 0.05 and basis:
            scored.append({"card": card(record), "score": round(min(score, 1.0), 3), "basis": basis})

    scored.sort(key=lambda item: -item["score"])
    return scored[: max(1, min(limit, 50))]


def _is_private_scope(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    for key in ("privacy", "visibility", "disclosure", "audience", "scope"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip().lower() in _PRIVATE_SCOPE_VALUES:
            return True
    return obj.get("private") is True or obj.get("restricted") is True


def _is_private_namespace(ns: str, entry: Any) -> bool:
    if not isinstance(ns, str):
        return False
    if ns in _PRIVATE_FIELD_NAMES or ns.startswith(("_private", "private.")):
        return True
    if not isinstance(entry, dict):
        return False
    if _is_private_scope(entry):
        return True
    payload = entry.get("payload")
    return isinstance(payload, dict) and _is_private_scope(payload)


def _record_snapshot_eligible(record: dict[str, Any]) -> bool:
    if not exportable(record)[0]:
        return False
    if not acoustic_allowed(record):
        return False
    app_ext = (record.get("extensions") or {}).get("akousmata.app")
    human = app_ext.get("human_record") if isinstance(app_ext, dict) else None
    if any(_is_private_scope(obj) for obj in (record, app_ext, human)):
        return False
    raw_cov = record.get("covenant")
    if isinstance(raw_cov, dict) and (set(raw_cov) & _RAW_COVENANT_PROSE_KEYS):
        return False
    if blocks_untyped_prose(retained_covenant(record)):
        return False
    return True


def _canonical_record_eligible(store, record: dict[str, Any]) -> bool:
    rid = record.get("akousma_id")
    if not isinstance(rid, str) or not rid or store.forgotten(rid) is not None:
        return False
    if not _record_snapshot_eligible(record):
        return False
    eff = effective_record(store, rid, base=record) or record
    if eff is not record and not _record_snapshot_eligible(eff):
        return False
    return True


def _overlay_restricts_or_excludes(overlay: dict[str, Any]) -> bool:
    if not isinstance(overlay, dict):
        return True
    if _is_private_scope(overlay):
        return True
    payload = overlay.get("payload")
    if not isinstance(payload, dict):
        return False
    if _is_private_scope(payload):
        return True
    if payload.get("key") == "acoustic_excluded" and payload.get("value"):
        return True
    curation = payload.get("curation") if isinstance(payload.get("curation"), dict) else {}
    ann_patch = curation.get("annotations_patch") if isinstance(curation.get("annotations_patch"), dict) else {}
    if ann_patch.get("acoustic_excluded"):
        return True
    if not acoustic_allowed({"annotations": ann_patch, "extensions": {}, "payload": payload}):
        return True
    return False


def _archive_entry_eligible(store, entry: dict[str, Any], raw_bytes: bytes | None = None) -> bool:
    """Require eligibility across ALL THREE simultaneously:
    1. The verified archive snapshot itself (layers, governance/policy_ref, profile, disclosures),
    2. Effective overlays (including archive-only exclusion/restriction overlays), AND
    3. Any linked canonical record + store overlays.
    """
    import auditum
    from akousma import fold_overlays
    from akousma.auditum_bridge import (
        AUDITUM_AKOUSMA_PROFILE_ID,
        _decode_akousma,
        _extract_layers_and_disclosures,
        _extract_overlays_from_layers,
    )

    gid = entry.get("genesis_id")
    if not isinstance(gid, str) or not gid or store.forgotten(gid) is not None:
        return False
    logical_urn_ids = [
        lid.removeprefix("urn:sfl:akousma:")
        for lid in (entry.get("logical_ids") or [])
        if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:")
    ]
    if any(store.forgotten(uid) is not None for uid in logical_urn_ids if uid):
        return False

    # 1. Always inspect the verified archive snapshot itself (never bypass when a canonical record exists).
    try:
        container = auditum.load_container(raw_bytes) if raw_bytes is not None else store.verified_auditum(gid)[2]
        report = auditum.verify_container(
            container,
            verify_signatures=False,
            registry=store._auditum_tombstone_registry(),
            approved_pruning=store._approved_cuts(),
        )
        if not report.ok:
            return False
        layers, disclosures = _extract_layers_and_disclosures(container)
    except Exception:
        return False

    for layer in layers.values():
        if not isinstance(layer, dict):
            return False
        lkind = layer.get("kind")
        if lkind == "governance":
            subtype = layer.get("subtype")
            if subtype == "refusal":
                return False
            if subtype == "policy_ref":
                rules = layer.get("rules_applied") or []
                withheld = layer.get("withheld") or []
                if (
                    withheld
                    or "no-untyped-prose" in rules
                    or blocks_untyped_prose({"rules_applied": rules, "withheld": withheld})
                ):
                    return False
        elif lkind == "encounter":
            if _is_private_scope(layer):
                return False
        elif lkind == "annotation":
            tags = layer.get("tags") or []
            if isinstance(tags, list) and "acoustic_excluded" in tags:
                return False

    genesis = layers.get(gid)
    profile = (
        (genesis.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID)
        if isinstance(genesis, dict)
        else None
    )
    archive_overlays: list[dict[str, Any]] = []
    if entry.get("is_sfl_akousma") or isinstance(profile, dict):
        if not isinstance(profile, dict) or not _record_snapshot_eligible(profile):
            return False
        try:
            decoded_base = _decode_akousma(container, verify_legacy_digest=False, apply_overlays=False)
        except Exception:
            return False
        if not _record_snapshot_eligible(decoded_base):
            return False
        # 2. Check archive-embedded overlays (including archive-only exclusion/restriction overlays).
        try:
            archive_overlays = _extract_overlays_from_layers(layers, disclosures)
        except Exception:
            return False
        if archive_overlays:
            if any(_overlay_restricts_or_excludes(ov) for ov in archive_overlays):
                return False
            archive_eff = fold_overlays(decoded_base, archive_overlays)
            if not _record_snapshot_eligible(archive_eff):
                return False

    # 3. Check ALL linked canonical records (+ store overlays + archive overlays combined).
    linked_ids: set[str] = {uid for uid in logical_urn_ids if uid}
    if isinstance(entry.get("akousma_id"), str) and entry["akousma_id"]:
        linked_ids.add(entry["akousma_id"])
    if isinstance(profile, dict) and isinstance(profile.get("akousma_id"), str) and profile["akousma_id"]:
        linked_ids.add(profile["akousma_id"])

    for rid in sorted(linked_ids):
        if store.forgotten(rid) is not None:
            return False
        linked = store.get(rid)
        if linked is not None:
            if not _canonical_record_eligible(store, linked):
                return False
            if archive_overlays:
                store_eff = effective_record(store, rid, base=linked) or linked
                combined_eff = fold_overlays(store_eff, archive_overlays)
                if not _record_snapshot_eligible(combined_eff):
                    return False
    return True


def _safe_public_label(value: Any, *, fallback: str = "Untitled encounter", max_len: int = 256) -> str:
    from auditum.manifest import unsafe_text

    if isinstance(value, str):
        text = " ".join(value.split())
        if text and not unsafe_text(text) and not has_inline_audio_payload(text):
            return text[:max_len]
    if isinstance(fallback, str):
        fb = " ".join(fallback.split())
        if fb and not unsafe_text(fb) and not has_inline_audio_payload(fb):
            return fb[:max_len]
    return "Untitled encounter"


def _safe_canonical_label(store, record: dict[str, Any]) -> str:
    from auditum.manifest import unsafe_text

    aid = str(record.get("akousma_id") or "")
    eff = effective_record(store, aid, base=record) or record
    for candidate in (eff.get("summary"), eff.get("subject")):
        if isinstance(candidate, str) and candidate.strip():
            text = " ".join(candidate.split())
            if text and not unsafe_text(text) and not has_inline_audio_payload(text):
                return text[:256]
    if (
        aid
        and aid == aid.strip()
        and "/" not in aid
        and "\\" not in aid
        and ".." not in aid
        and not aid.startswith(".")
        and not any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in aid)
        and not unsafe_text(aid)
        and not has_inline_audio_payload(aid)
    ):
        return _safe_public_label(f"Akousma {aid}", fallback="Untitled encounter")
    return "Untitled encounter"


def _canonical_auditum_embeddings(record: dict[str, Any]) -> list[Any]:
    """Normalize EVERY eligible canonical embedding via Auditum RFC 8785 JCS and float32 decoding."""
    import auditum
    from auditum.embeddings import ExtractedEmbedding

    candidates: list[Any] = []
    app_ext = (record.get("extensions") or {}).get("akousmata.app")
    if isinstance(app_ext, dict) and not _is_private_scope(app_ext):
        candidates.extend([app_ext.get("embedding"), app_ext.get("embedding_vector")])
        if isinstance(app_ext.get("embeddings"), list):
            candidates.extend(app_ext["embeddings"])

    listening = record.get("listening")
    if isinstance(listening, dict):
        for ns in sorted(listening.keys()):
            entry = listening.get(ns)
            if not isinstance(entry, dict) or _is_private_namespace(ns, entry):
                continue
            payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
            if not isinstance(payload, dict) or _is_private_scope(payload):
                continue
            candidates.extend([payload.get("embedding"), payload.get("embedding_vector")])
            if isinstance(payload.get("embeddings"), list):
                candidates.extend(payload["embeddings"])

    extracted: list[ExtractedEmbedding] = []
    seen: set[tuple[str, tuple[float, ...]]] = set()
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        space = cand.get("space")
        vec = cand.get("vector")
        if not isinstance(space, dict) or not isinstance(vec, list):
            continue
        try:
            ref, rel_path, raw = auditum.build_embedding_feature(vec, space)
            clean_space = ref["embedding_space"]
            space_id = auditum.embedding_space_id(clean_space)
            decoded = tuple(auditum.decode_embedding_f32(raw, clean_space["dimensions"]))
        except Exception:
            continue
        dedupe_key = (space_id, decoded)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        extracted.append(
            ExtractedEmbedding(
                layer_id="",
                feature_ref=ref,
                space=clean_space,
                space_id=space_id,
                vector=decoded,
                path=rel_path,
            )
        )
    return extracted


def similar_auditum(store, genesis_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Model-free acoustic kinship for an indexed .auditum archive over standardized float32 embeddings.

    Compares same-space `features/sha256/*.f32` embeddings across all indexed
    `.auditum` archives (including third-party Core archives) and any eligible
    canonical akousma records sharing the exact same JCS embedding space digest.
    Enforces current export/acoustic eligibility and emits only disclosure-safe labels.
    """
    import auditum

    if not re.fullmatch(r"sha256:[0-9a-f]{64}", genesis_id):
        raise ValueError(f"Invalid genesis_id: {genesis_id}")
    origin_summary = store.get_auditum(genesis_id)
    if origin_summary is None:
        raise KeyError(f"auditum archive not found: {genesis_id}")
    origin_bytes = store.read_auditum_bytes(genesis_id)
    if not origin_bytes:
        raise KeyError(f"auditum archive bytes unavailable: {genesis_id}")
    if not _archive_entry_eligible(store, origin_summary, raw_bytes=origin_bytes):
        raise ValueError(f"Origin archive is not eligible for acoustic similarity: {genesis_id}")

    origin_embs = auditum.extract_embeddings(origin_bytes)
    if not origin_embs:
        return []

    scored: list[dict[str, Any]] = []
    seen_ids: set[str] = {genesis_id}

    # 1. Paginate through ALL indexed .auditum archives (no hardcoded cap)
    offset = 0
    batch_size = 200
    while True:
        batch = store.list_auditums(limit=batch_size, offset=offset)
        if not batch:
            break
        for entry in batch:
            cand_gid = entry.get("genesis_id")
            if not cand_gid or cand_gid in seen_ids:
                continue
            try:
                cand_bytes = store.read_auditum_bytes(cand_gid)
                if not cand_bytes or not _archive_entry_eligible(store, entry, raw_bytes=cand_bytes):
                    continue
                cand_embs = auditum.extract_embeddings(cand_bytes)
            except Exception:
                continue
            best: tuple[float, Any] | None = None
            for oe in origin_embs:
                for ce in cand_embs:
                    cos = auditum.compare_embeddings(oe, ce)
                    if cos is not None and (best is None or cos > best[0]):
                        best = (cos, ce)
            if best is not None and best[0] > 0.2:
                cos, matched = best
                seen_ids.add(cand_gid)
                model_label = _safe_public_label(
                    matched.space.get("model"),
                    fallback="embedding-space",
                    max_len=128,
                )
                scored.append({
                    "kind": "auditum",
                    "genesis_id": cand_gid,
                    "akousma_id": entry.get("akousma_id") if entry.get("is_sfl_akousma") else None,
                    "subject": _safe_public_label(
                        entry.get("subject"),
                        fallback=f"Auditum {cand_gid.removeprefix('sha256:')[:12]}",
                    ),
                    "score": round(max(0.0, min(1.0, cos)), 4),
                    "basis": [
                        f"auditum float32 embedding cosine {cos:.3f} ({model_label}, {matched.space['dimensions']}d)"
                    ],
                })
        if len(batch) < batch_size:
            break
        offset += len(batch)

    # 2. Compare against ALL eligible canonical akousma records (all embeddings, JCS space IDs)
    origin_akousma_id = (
        origin_summary.get("akousma_id") if origin_summary.get("is_sfl_akousma") else None
    )
    for item in _corpus(store):
        rec = item["record"]
        aid = rec["akousma_id"]
        if origin_akousma_id and aid == origin_akousma_id:
            continue
        if not _canonical_record_eligible(store, rec):
            continue
        cand_embs = _canonical_auditum_embeddings(rec)
        if not cand_embs:
            continue
        best_canon: tuple[float, Any] | None = None
        for oe in origin_embs:
            for ce in cand_embs:
                cos = auditum.compare_embeddings(oe, ce)
                if cos is not None and (best_canon is None or cos > best_canon[0]):
                    best_canon = (cos, ce)
        if best_canon is not None and best_canon[0] > 0.2:
            cos, matched = best_canon
            model_label = _safe_public_label(
                matched.space.get("model"),
                fallback="embedding-space",
                max_len=128,
            )
            scored.append({
                "kind": "akousma",
                "genesis_id": None,
                "akousma_id": aid,
                "subject": _safe_canonical_label(store, rec),
                "score": round(max(0.0, min(1.0, cos)), 4),
                "basis": [
                    f"canonical embedding cosine {cos:.3f} ({model_label}, {matched.space['dimensions']}d)"
                ],
            })

    scored.sort(
        key=lambda item: (
            -item["score"],
            item["kind"],
            item["genesis_id"] or "",
            item["akousma_id"] or "",
        )
    )
    return scored[: max(1, min(limit, 50))]
