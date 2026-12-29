"""Auditum Record (auditum/1) export, import, inspection, and media resolution.

Bridges Akousmata's shared store to portable ``.auditum`` archives while
preserving all local governance boundaries:
- Enforces covenant metadata hygiene (never emits raw covenant prose).
- Enforces spectral-retention derivative grants before embedding or streaming audio.
- Enforces consent and explicit ``media_releases[]`` grants on non-full projections.
- Sanitizes sensitive curation overlays (e.g. patched GPS location) on redacted
  or absent projections so disclosures never leak into public layers.
- Verifies incoming ``.auditum`` archives fail-closed via ``auditum.verify`` and
  enforces monotonic forgetting non-resurrection across both SFL
  ``org.sonicfieldlabs.akousma/1`` and external third-party Tier 0 archives.
- Resolves zero-copy 64-byte-aligned STORED media slices obeying
  ``ephemeral_local``, ``withheld``, ``absent``, expiry, and causal revocation rules.
"""

from __future__ import annotations

import hashlib
import heapq
import math
import re
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import auditum
from auditum.container import MARKDOWN_NAME, load_container
from auditum.jcs import verify_canonical_jcs

from akousmata_app.exports import exportable

AUDITUM_IO_CONTRACT = "akousmata/auditum-io/v1"
MAX_AUDITUM_IMPORT_BYTES = 64 * 1024 * 1024
VALID_PROJECTIONS = ("full", "thin", "redacted", "absent")
VALID_COLLECTION_KINDS = ("corpus", "constellation", "session_weave", "listening_score")

_GENESIS_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_LAYER_PATH_RE = re.compile(r"^layers/sha256/([0-9a-f]{64})\.json$")
_ROOT_PATH_RE = re.compile(r"^(?:/[A-Za-z0-9._-]+)*/?$")

_SENSITIVE_EXT_KEY_TOKENS = (
    "private",
    "disclosure",
    "location",
    "transcript",
    "secret",
    "token",
    "password",
    "api_key",
    "apikey",
    "covenant_prose",
    "policy_prose",
    "prompt",
    "audio_uri",
    "biometric",
    "identity",
    "owner_listener_id",
    "human_akousma_id",
    "human_record",
    "extra_top_level",
    "raw_text",
    "full_text",
    "rules_text",
)
_SAFE_SFL_EXT_KEYS = frozenset({
    "profile",
    "akousma_id",
    "schema_version",
    "record_kind",
    "overlay_id",
    "overlay_kind",
    "target_akousma_id",
    "legacy_source_sha256",
})
_SAFE_DERIVATION_KEYS = (
    "operation",
    "reversibility",
    "new_subject",
    "source_genesis_ids",
    "conditioning_layer_ids",
    "policy_layer_ids",
    "input_media_refs",
    "output_media_refs",
    "preserves_timeline_of",
    "redacted_ranges_ms",
    "prompt_sha256",
    "transform",
    "model",
    "model_id",
)
_SAFE_FEATURE_REF_KEYS = (
    "sha256",
    "mime",
    "kind",
    "path",
    "dtype",
    "representation_class",
    "reconstructability",
    "reidentification_risk",
    "source_media_ref",
    "source_media_sha256",
    "source_kind",
    "window_ms",
    "embedding_space",
    "tensor",
    "spectral",
    "codec_space",
    "visual",
    "spatial",
)


def _normalize_root_path(root_path: str | None) -> str:
    if not root_path:
        return ""
    raw = str(root_path).strip()
    if not raw or raw == "/":
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    raw = raw.rstrip("/")
    if not _ROOT_PATH_RE.fullmatch(raw) or ".." in raw.split("/"):
        raise ValueError(f"Invalid root_path: {root_path!r}")
    return raw


def _topological_layers(layers: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Sort layers in DAG order (parents before children), ties by (created_at, layer_id)."""
    children: dict[str, list[str]] = {lid: [] for lid in layers}
    indegree: dict[str, int] = {lid: 0 for lid in layers}
    for lid, layer in layers.items():
        seen_parents: set[str] = set()
        for pid in layer.get("parent_ids") or []:
            if isinstance(pid, str) and pid in layers and pid != lid and pid not in seen_parents:
                seen_parents.add(pid)
                children[pid].append(lid)
                indegree[lid] += 1
    ready: list[tuple[str, str]] = [
        (str(layers[lid].get("created_at") or ""), lid)
        for lid, deg in indegree.items()
        if deg == 0
    ]
    heapq.heapify(ready)
    ordered: list[tuple[str, dict[str, Any]]] = []
    while ready:
        _, lid = heapq.heappop(ready)
        ordered.append((lid, layers[lid]))
        for cid in children[lid]:
            indegree[cid] -= 1
            if indegree[cid] == 0:
                heapq.heappush(ready, (str(layers[cid].get("created_at") or ""), cid))
    if len(ordered) < len(layers):
        for lid in sorted(set(layers) - {item[0] for item in ordered}, key=lambda k: (str(layers[k].get("created_at") or ""), k)):
            ordered.append((lid, layers[lid]))
    return ordered


def _is_sensitive_ext_key(key: str) -> bool:
    low = key.lower()
    if low in ("uri", "note", "notes", "prose", "body"):
        return True
    return any(tok in low for tok in _SENSITIVE_EXT_KEY_TOKENS)


def _sanitize_ext_value(value: Any, *, depth: int = 0) -> Any:
    from akousma.auditum_bridge import has_inline_audio_payload

    if depth > 4:
        return None
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        if has_inline_audio_payload(value):
            return None
        return value[:512]
    if isinstance(value, list):
        out_list = []
        for item in value[:64]:
            cleaned = _sanitize_ext_value(item, depth=depth + 1)
            if cleaned is not None:
                out_list.append(cleaned)
        return out_list
    if isinstance(value, dict):
        out_dict: dict[str, Any] = {}
        for k, v in list(value.items())[:64]:
            if not isinstance(k, str) or _is_sensitive_ext_key(k):
                continue
            cleaned = _sanitize_ext_value(v, depth=depth + 1)
            if cleaned is not None:
                out_dict[k] = cleaned
        return out_dict
    return None


def _sanitize_layer_ext(ext: Any) -> dict[str, Any] | None:
    if not isinstance(ext, dict) or not ext:
        return None
    out: dict[str, Any] = {}
    for ns, payload in sorted(ext.items()):
        if not isinstance(ns, str):
            continue
        if ns == "org.sonicfieldlabs.akousma/1" and isinstance(payload, dict):
            sfl_safe = {k: deepcopy(payload[k]) for k in _SAFE_SFL_EXT_KEYS if k in payload}
            cov = payload.get("covenant")
            if isinstance(cov, dict) and cov.get("content_included") is False:
                cov_safe = {
                    k: deepcopy(cov[k])
                    for k in ("id", "name", "version", "contract", "sha256", "rules_applied", "commitments", "content_included")
                    if k in cov
                }
                sfl_safe["covenant"] = cov_safe
            if sfl_safe:
                out[ns] = sfl_safe
            continue
        if _is_sensitive_ext_key(ns):
            continue
        cleaned = _sanitize_ext_value(payload, depth=1)
        if cleaned is not None and cleaned != {} and cleaned != []:
            out[ns] = cleaned
    return out or None


def _sanitize_policy_conformance(report: Any) -> dict[str, Any]:
    pol = getattr(report, "policy_conformance", None) or {}
    violations = [
        {k: v[k] for k in ("code", "policy_id", "rule", "layer_id") if k in v}
        for v in (pol.get("violations") or ())
        if isinstance(v, dict)
    ]
    return {
        "status": str(pol.get("status") or "none"),
        "policy_count": int(pol.get("policy_count") or 0),
        "violations": violations,
        "unverified_external_count": len(pol.get("unverified_external_policies") or ()),
    }


def _has_resolvable_audio(store, record: dict[str, Any]) -> bool:
    audio = record.get("audio")
    if not isinstance(audio, dict):
        return False
    uri = audio.get("uri")
    if not isinstance(uri, str) or not uri.startswith("akousmata://objects/"):
        return False
    path = store.resolve_uri(uri, content_hash=audio.get("content_hash"))
    return path is not None and path.is_file()


def _extract_layers(container: auditum.ContainerData) -> dict[str, dict[str, Any]]:
    layers: dict[str, dict[str, Any]] = {}
    for rel_path, raw in container.payloads.items():
        match = _LAYER_PATH_RE.match(rel_path)
        if match:
            _, obj = verify_canonical_jcs(raw, path=rel_path)
            layers[f"sha256:{match.group(1)}"] = obj
    return layers


def _check_spectral_grant(store, record, media_sha):
    """Require a matching live local grant, even if only the archive carries the profile."""
    from akousmata_app.derivatives import authorized_bundle

    rid = record.get("akousma_id")
    local = store.get(rid) if rid else None
    spectral = (record.get("extensions") or {}).get("oida.spectral")
    local_spectral = ((local or {}).get("extensions") or {}).get("oida.spectral")
    if ("oida.spectral" not in (record.get("extensions") or {})
            and "oida.spectral" not in ((local or {}).get("extensions") or {})
            and record.get("schema_version") != "1.8.0"):
        return
    if not local or local_spectral is None or (spectral is not None and spectral != local_spectral):
        raise ValueError("Spectral audio requires its matching local derivative grant")
    local_audio = local.get("audio") or {}
    if not media_sha or (local_audio.get("content_hash") or "").removeprefix("sha256:") != media_sha:
        raise ValueError("Spectral media does not match the local grant")
    authorized_bundle(store, rid)


_PLAYABLE_CONSENT_STATUS_VALUES = frozenset({"owned", "licensed", "public_domain", "unknown"})
_PLAYABLE_PERMISSION_VALUES = frozenset({
    "owned", "licensed", "public_domain", "unknown", "granted", "allowed", "allow", "explicit", "ok",
})
_PLAYABLE_PRIVACY_MODES = frozenset({"session", "saved", "shared", "public", "standard"})
_PLAYABLE_RAW_AUDIO_POLICIES = frozenset({"saved", "external_ref", "retained", "external", "keep"})


def _record_restricts_audio_playback(value: Any) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "consent_status":
                if not isinstance(item, str) or item.strip().lower() not in _PLAYABLE_CONSENT_STATUS_VALUES:
                    return True
            elif key in {"consent", "permission"}:
                if not isinstance(item, str) or item.strip().lower() not in _PLAYABLE_PERMISSION_VALUES:
                    return True
            elif key == "privacy_mode":
                if not isinstance(item, str) or item.strip().lower() not in _PLAYABLE_PRIVACY_MODES:
                    return True
            elif key == "raw_audio_policy":
                if not isinstance(item, str) or item.strip().lower() not in _PLAYABLE_RAW_AUDIO_POLICIES:
                    return True
            if _record_restricts_audio_playback(item):
                return True
    elif isinstance(value, list):
        return any(_record_restricts_audio_playback(v) for v in value)
    return False


def _playback_policy(store, summary, layers, entry, *, audience=None, now_utc=None):
    from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID
    from akousmata_app.records import effective_record

    digest = entry["sha256"]
    allowed, revoked = store.media_authorization(
        summary, layers, digest, audience=audience, evaluation_time=now_utc,
    )
    if not allowed:
        reason = "Media release revoked" if revoked else "No current host-approved media release for this audience"
        return False, reason, [], revoked
    genesis = layers.get(summary["genesis_id"], {})
    profile = (genesis.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID) or {}
    if summary["is_sfl_akousma"]:
        meta = profile.get("audio_meta") if isinstance(profile, dict) else None
        if not isinstance(meta, dict) or meta.get("media_ref_id") != entry.get("id"):
            return False, "Media is not designated by the Akousma profile", [], revoked
        declared = meta.get("content_hash")
        if declared is not None and (not isinstance(declared, str) or declared.removeprefix("sha256:") != digest):
            return False, "Designated media digest mismatch", [], revoked
    if isinstance(profile, dict) and _record_restricts_audio_playback(profile):
        return False, "Archive consent or privacy policy restricts audio playback", [], revoked
    linked: set[str] = set()
    if isinstance(summary.get("akousma_id"), str) and summary["akousma_id"]:
        linked.add(summary["akousma_id"])
    if isinstance(profile, dict) and isinstance(profile.get("akousma_id"), str) and profile["akousma_id"]:
        linked.add(profile["akousma_id"])
    for value in summary["logical_ids"]:
        if isinstance(value, str) and value.startswith("urn:sfl:akousma:"):
            rid = value.removeprefix("urn:sfl:akousma:")
            if rid:
                linked.add(rid)
    for rid in sorted(linked):
        if store.forgotten(rid) is not None:
            return False, "Linked memory has been forgotten", [], revoked
        local = store.get(rid)
        if local is not None:
            eff = effective_record(store, rid, base=local) or local
            if _record_restricts_audio_playback(local) or (
                eff is not local and _record_restricts_audio_playback(eff)
            ):
                return False, "Canonical consent or privacy policy restricts audio playback", [], revoked
    try:
        _check_spectral_grant(store, profile, digest)
        for rid in sorted(linked):
            _check_spectral_grant(store, {"akousma_id": rid}, digest)
    except (ValueError, KeyError) as exc:
        return False, str(exc), [], revoked
    return True, None, allowed, revoked


def export_auditum(
    store,
    akousma_id: str,
    *,
    projection: str = "full",
    include_audio: bool = True,
    output_path: Path | str | None = None,
    media_release_audience: str | None = None,
    media_release_authority: str | None = None,
    media_release_basis: str | None = None,
    strip_audiences: list[str] | None = None,
    external_resolvers: list[str] | None = None,
    approved_features: list[str] | None = None,
    authority: str | None = None,
    local_only: bool | None = None,
    policies: list[Any] | None = None,
    allow_unverified_external_policy: bool = False,
) -> dict[str, Any]:
    """Export a canonical stored akousma (+ Rule 7 overlays) as a verified ``.auditum`` archive."""
    from akousma.auditum_bridge import auditum_summary_for_index

    if projection not in VALID_PROJECTIONS:
        raise ValueError(f"projection must be one of {', '.join(VALID_PROJECTIONS)}")

    # Always consult the canonical immutable record for policy/consent/spectral checks.
    record = store.get(akousma_id)
    if record is None or store.forgotten(akousma_id):
        raise ValueError(f"Record {akousma_id!r} is missing or has a forgetting receipt")
    if record.get("record_kind") == "representation_record":
        raise ValueError("Representation artifacts require the versioned export and current material terms")

    allowed, reason = exportable(record)
    if not allowed:
        raise ValueError(f"Export refused by current policy: {reason}")
    audio = record.get("audio") or {}
    if projection == "thin" and not external_resolvers:
        raise ValueError("Thin export requires approved external resolvers")
    if (include_audio and projection != "absent") or projection == "thin":
        digest = audio.get("content_hash") or Path(audio.get("uri") or "").stem
        if digest and store.media_revoked(akousma_id, digest, audience=media_release_audience, for_export=True):
            raise ValueError("Media release revoked for this export destination")
        if digest and not store.canonical_media_allowed(akousma_id, digest, audience=media_release_audience):
            raise ValueError("No current host-approved media release for this audience")
    has_audio = include_audio and _has_resolvable_audio(store, record)

    # Enforce spectral retention before embedding audio bytes.
    if (has_audio or projection == "thin") and "oida.spectral" in (record.get("extensions") or {}):
        from akousmata_app.derivatives import authorized_bundle

        try:
            authorized_bundle(store, akousma_id)
        except ValueError as exc:
            raise ValueError(
                "Spectral-retained record requires a current derivative grant to export audio"
            ) from exc

    # Enforce consent and explicit media_release grants on non-full projections with audio.
    if projection == "redacted" and has_audio and not media_release_audience:
        raise ValueError("Redacted projection with embedded audio requires explicit "
                         "media_release_audience (or pass include_audio=False)")

    # Enforce covenant metadata hygiene: reject any non-exportable raw covenant prose keys.
    raw_covenant = record.get("covenant")
    if isinstance(raw_covenant, dict):
        prohibited_prose = set(raw_covenant) & {"prose", "body", "full_text", "rules_text", "raw_text"}
        if prohibited_prose:
            raise ValueError(
                f"Record covenant contains raw prose keys that cannot be exported: {sorted(prohibited_prose)}"
            )

    # Only a local owner snapshot may keep unprojected disclosures.
    local_snapshot = (
        (output_path is None if local_only is None else local_only)
        and projection == "full" and approved_features is None
    )
    export_kwargs: dict[str, Any] = {
        "target_projection": projection,
        "local_only": local_snapshot,
        "include_audio": include_audio,
        "media_release_audience": media_release_audience,
        "media_release_authority": media_release_authority,
        "media_release_basis": media_release_basis,
        "strip_audiences": strip_audiences,
        "external_resolvers": external_resolvers,
        # Feature approvals come only from the host, never from the archive or upload options.
        "approved_features": approved_features,
        "authority": authority,
    }
    if policies is not None:
        export_kwargs["policies"] = list(policies)
    if allow_unverified_external_policy:
        export_kwargs["export_context"] = {"allow_unverified_external_policy": True}

    try:
        result = store.export_record_as_auditum(akousma_id, output_path=output_path, **export_kwargs)
    except auditum.AuditumError as exc:
        raise ValueError(f"Auditum export refused: {exc}") from exc

    if isinstance(result, bytes):
        summary = auditum_summary_for_index(result)
        with tempfile.TemporaryDirectory(prefix="akousmata-auditum-exp-") as tmp_str:
            tmp_file = Path(tmp_str) / "exported.auditum"
            tmp_file.write_bytes(result)
            container = load_container(tmp_file)
            manifest = container.manifest
            if any(m["status"] == "embedded" for m in manifest["media"]):
                # This capability is created only on the authoring host, for
                # exactly the bytes generated under the current consent gate.
                if local_snapshot and not media_release_audience:
                    store.approve_auditum_media(summary["archive_sha256"], audience="owner_local", local_snapshot=True)
                elif media_release_audience:
                    receipts = [lid for lid, layer in _extract_layers(container).items()
                                if layer.get("subtype") == "media_release" and any(
                                    r.get("audience") == media_release_audience and not r.get("revoked")
                                    for r in layer.get("media_releases", []))]
                    store.approve_auditum_media(summary["archive_sha256"], audience=media_release_audience,
                                                receipt_ids=receipts)
        return {
            "contract": AUDITUM_IO_CONTRACT,
            "akousma_id": akousma_id,
            "genesis_id": summary["genesis_id"],
            "projection": summary["projection"],
            "sha256": summary["archive_sha256"],
            "bytes": len(result),
            "manifest": manifest,
            "summary": summary,
            "archive_bytes": result,
        }

    result_path = Path(result)
    summary = auditum_summary_for_index(result_path)
    manifest = load_container(result_path).manifest
    return {
        "contract": AUDITUM_IO_CONTRACT,
        "akousma_id": akousma_id,
        "genesis_id": summary["genesis_id"],
        "projection": summary["projection"],
        "sha256": summary["archive_sha256"],
        "bytes": result_path.stat().st_size if result_path.is_file() else None,
        "manifest": manifest,
        "summary": summary,
        "archive": str(result_path),
    }


def import_auditum(
    store,
    payload_bytes: bytes,
    *,
    verify_signatures: bool = False,
    import_akousma: bool = False,
    audience: str | None = None,
) -> dict[str, Any]:
    """Verify and ingest any ``.auditum`` archive (SFL profile OR external Tier 0).

    Verification and policy admission run inside the same store transaction.
    A verified withdrawal can be the first indexed snapshot. In that case
    the summary reports revocation_only and canonical media is left untouched.
    """

    if not isinstance(payload_bytes, (bytes, bytearray)) or not payload_bytes:
        raise ValueError("Auditum payload must be non-empty bytes")
    raw = bytes(payload_bytes)
    if len(raw) > MAX_AUDITUM_IMPORT_BYTES:
        raise ValueError(f"Auditum archive exceeds maximum size ({MAX_AUDITUM_IMPORT_BYTES} bytes)")

    def media_policy(record):
        digest = (record.get("audio", {}).get("content_hash") or "").removeprefix("sha256:")
        _check_spectral_grant(store, record, digest)

    try:
        stored = store.put_auditum(
            raw, verify_signatures=verify_signatures, import_akousma=import_akousma, media_policy=media_policy,
            audience=audience,
        )
    except ValueError as exc:
        if "forgotten akousma" in str(exc):
            raise ValueError(f"Current forgetting ledger refuses resurrection. {exc}") from exc
        raise
    return {
        "contract": AUDITUM_IO_CONTRACT,
        "imported": True,
        "genesis_id": stored["genesis_id"],
        "akousma_id": stored.get("akousma_id"),
        "is_sfl_akousma": bool(stored.get("is_sfl_akousma")),
        "projection": stored["projection"],
        "profiles": list(stored.get("profiles") or []),
        "layer_count": stored.get("layer_count", 0),
        "signatures_verified": stored.get("signatures_verified"),
        "archive_sha256": stored["archive_sha256"],
        "summary": stored,
    }


def resolve_auditum_media(
    store,
    genesis_id: str,
    media_id: str,
    *,
    audience: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Resolve an embedded STORED media slice inside a stored ``.auditum`` archive.

    Enforces ``ephemeral_local``, ``withheld``, ``absent``, ``external``,
    ``media_releases[]`` grants/expiry/revocation, forgetting tombstones, and
    local spectral-retention grants.
    """
    if not _GENESIS_ID_RE.match(genesis_id):
        raise ValueError(f"Invalid genesis_id: {genesis_id!r}")
    if not _MEDIA_ID_RE.match(media_id):
        raise ValueError(f"Invalid media_id: {media_id!r}")

    summary, archive_path, container, layers, _ = store.verified_auditum(genesis_id)
    manifest = container.manifest

    media_entry = next(
        (m for m in (manifest.get("media") or []) if isinstance(m, dict) and m.get("id") == media_id),
        None,
    )
    if media_entry is None:
        raise KeyError(f"media {media_id!r} not found in auditum {genesis_id}")

    status = media_entry.get("status")
    if status == "ephemeral_local":
        raise PermissionError("ephemeral_local media is never served or exported")
    if status in ("withheld", "absent"):
        absence_kind = media_entry.get("absence_kind") or "unavailable"
        raise PermissionError(f"media {media_id!r} is {status} ({absence_kind})")
    if status == "external":
        raise ValueError(f"media {media_id!r} is external and not embedded in this archive")
    if status != "embedded" or not isinstance(media_entry.get("sha256"), str):
        raise ValueError(f"media {media_id!r} is not playable embedded media")

    media_sha = media_entry["sha256"]
    allowed, denial_reason, active_audiences, revoked_audiences = _playback_policy(
        store, summary, layers, media_entry, audience=audience, now_utc=now_utc,
    )
    if not allowed:
        raise PermissionError(denial_reason or "Media playback refused by release policy")

    entry = container.zip_entries[media_entry["path"]]
    media_slice = auditum.MediaSlice(path=entry.name, data_start=entry.data_offset,
                                     data_end=entry.data_offset + entry.uncomp_size,
                                     bytes=entry.uncomp_size, aligned_64=entry.aligned_64)
    declared_bytes = media_entry.get("bytes")
    if isinstance(declared_bytes, int) and media_slice.bytes != declared_bytes:
        raise ValueError("Embedded media slice length disagrees with manifest")

    return {
        "genesis_id": genesis_id,
        "media_id": media_id,
        "archive_path": archive_path,
        "data_start": media_slice.data_start,
        "data_end": media_slice.data_end,
        "byte_length": media_slice.bytes,
        "aligned_64": media_slice.aligned_64,
        "mime": str(media_entry.get("mime") or "application/octet-stream"),
        "sha256": media_sha,
        "path": media_slice.path,
        "active_audiences": active_audiences,
        "revoked_audiences": revoked_audiences,
    }


def list_auditums(
    store,
    *,
    profile: str | None = None,
    projection: str | None = None,
    is_sfl_akousma: bool | None = None,
    akousma_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """List indexed ``.auditum`` archives (SFL-profiled and external Tier 0)."""
    if projection is not None and projection not in VALID_PROJECTIONS:
        raise ValueError(f"projection must be one of {', '.join(VALID_PROJECTIONS)}")
    items = store.list_auditums(
        profile=profile,
        projection=projection,
        is_sfl_akousma=is_sfl_akousma,
        akousma_id=akousma_id,
        limit=max(1, min(int(limit), 1000)),
        offset=max(0, int(offset)),
    )
    return {
        "contract": AUDITUM_IO_CONTRACT,
        "records": items,
        "total": len(items),
    }


def inspect_auditum(
    store,
    genesis_id: str,
    *,
    audience: str | None = None,
    root_path: str = "",
) -> dict[str, Any] | None:
    """Inspect a stored ``.auditum`` archive: manifest, profiles, layers, disclosures, media."""
    if not _GENESIS_ID_RE.match(genesis_id):
        raise ValueError(f"Invalid genesis_id: {genesis_id!r}")
    prefix = _normalize_root_path(root_path)
    try:
        summary, archive_path, container, layers, disclosures = store.verified_auditum(genesis_id)
    except KeyError:
        return None
    manifest = container.manifest
    verify_report = auditum.verify_container(
        container,
        registry=store._auditum_tombstone_registry(),
        approved_pruning=store._approved_cuts(),
    )
    policy_conformance = _sanitize_policy_conformance(verify_report)

    layer_views: list[dict[str, Any]] = []
    for lid, layer in _topological_layers(layers):
        view: dict[str, Any] = {
            "layer_id": lid,
            "kind": layer.get("kind"),
            "created_at": layer.get("created_at"),
            "parent_ids": list(layer.get("parent_ids") or []),
        }
        for opt_key in (
            "subtype",
            "subject",
            "title",
            "summary",
            "annotation_type",
            "status",
            "authority",
            "listening_mode",
            "orientation_sha256",
            "policy_id",
            "policy_sha256",
            "policy_profile_sha256",
            "content_included",
        ):
            if opt_key in layer:
                view[opt_key] = layer[opt_key]
        if isinstance(layer.get("policy_layer_ids"), list):
            view["policy_layer_ids"] = list(layer["policy_layer_ids"])
        if isinstance(layer.get("rules_applied"), list):
            view["rules_applied"] = list(layer["rules_applied"])
        if isinstance(layer.get("rule_outcomes"), list):
            view["rule_outcomes"] = deepcopy(layer["rule_outcomes"])
        if isinstance(layer.get("mode_frame"), dict):
            view["mode_frame"] = deepcopy(layer["mode_frame"])
        if isinstance(layer.get("listener"), dict):
            view["listener"] = deepcopy(layer["listener"])
        if isinstance(layer.get("actor"), dict):
            view["actor"] = deepcopy(layer["actor"])
        if isinstance(layer.get("tiers"), list):
            tier_views: list[dict[str, Any]] = []
            for tier in layer["tiers"]:
                if not isinstance(tier, dict):
                    continue
                t_out: dict[str, Any] = {"name": tier.get("name")}
                for tk in ("category", "submode", "auditory_scale", "feature_ref_sha256", "description"):
                    if tk in tier:
                        t_out[tk] = deepcopy(tier[tk])
                if isinstance(tier.get("events"), list):
                    t_out["events"] = deepcopy(tier["events"])
                tier_views.append(t_out)
            view["tiers"] = tier_views
        if isinstance(layer.get("feature_refs"), list):
            fref_views: list[dict[str, Any]] = []
            for fref in layer["feature_refs"]:
                if not isinstance(fref, dict):
                    continue
                f_out = {fk: deepcopy(fref[fk]) for fk in _SAFE_FEATURE_REF_KEYS if fk in fref}
                f_out["effective_reconstructability"] = auditum.effective_reconstructability(fref)
                fref_views.append(f_out)
            view["feature_refs"] = fref_views
        if layer.get("kind") == "derivation":
            deriv = {
                dk: deepcopy(layer[dk])
                for dk in _SAFE_DERIVATION_KEYS
                if dk in layer and not _is_sensitive_ext_key(dk)
            }
            if deriv:
                view["derivation"] = deriv
        safe_ext = _sanitize_layer_ext(layer.get("ext"))
        if safe_ext is not None:
            view["ext"] = safe_ext
        layer_views.append(view)

    disclosure_views = [
        {
            "disclosure_id": did,
            "audience": disc.get("audience"),
            "category": disc.get("category"),
            "created_at": disc.get("created_at"),
        }
        for did, disc in sorted(disclosures.items())
    ]

    media_views: list[dict[str, Any]] = []
    for entry in manifest.get("media") or []:
        if not isinstance(entry, dict):
            continue
        item = deepcopy(entry)
        mid = entry.get("id")
        playable = False
        denial_reason = None
        active_audiences: list[str] = []
        revoked_audiences: list[str] = []
        if entry.get("status") == "embedded" and isinstance(entry.get("sha256"), str):
            playable, denial_reason, active_audiences, revoked_audiences = _playback_policy(
                store, summary, layers, entry, audience=audience
            )
        elif entry.get("status") == "ephemeral_local":
            denial_reason = "ephemeral_local media is never served or exported"
        item["playable"] = playable
        if active_audiences:
            item["active_audiences"] = active_audiences
        if revoked_audiences:
            item["revoked_audiences"] = revoked_audiences
        if denial_reason is not None:
            item["playback_denial"] = denial_reason
        if playable and isinstance(mid, str):
            item["media_url"] = f"{prefix}/api/auditum/{genesis_id}/media/{mid}"
            if audience is not None:
                item["media_url"] += "?" + urlencode({"audience": audience})
        media_views.append(item)

    markdown = None
    if MARKDOWN_NAME in container.payloads:
        markdown = container.payloads[MARKDOWN_NAME].decode("utf-8", errors="replace")

    descendants = store.auditum_descendants(genesis_id) if hasattr(store, "auditum_descendants") else []
    _ = archive_path

    return {
        "contract": AUDITUM_IO_CONTRACT,
        "genesis_id": genesis_id,
        "archive_sha256": summary["archive_sha256"],
        "akousma_id": summary.get("akousma_id"),
        "is_sfl_akousma": bool(summary.get("is_sfl_akousma")),
        "projection": manifest.get("projection"),
        "profiles": list(manifest.get("profiles") or []),
        "required_profiles": list(manifest.get("required_profiles") or []),
        "logical_ids": list(manifest.get("logical_ids") or []),
        "policy_status": policy_conformance["status"],
        "policy_conformance": policy_conformance,
        "descendants": descendants,
        "manifest": manifest,
        "summary": summary,
        "layers": layer_views,
        "disclosures": {
            "count": len(disclosure_views),
            "items": disclosure_views,
        },
        "media": media_views,
        "markdown": markdown,
    }


def export_auditum_collection(
    store,
    *,
    title: str,
    collection_id: str | None = None,
    description: str | None = None,
    collection_kind: str = "constellation",
    akousma_ids: list[str] | None = None,
    genesis_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Export selected akousmata and/or indexed ``.auditum`` archives as ``auditum.collection/1``.

    Fails closed on unauthorized, private, or forgotten members (never leaking private
    fields, titles, or local URIs; emitting absence placeholders under
    ``missing_member_policy: "surface_absence"``).
    """
    from akousma.auditum_bridge import (
        AUDITUM_AKOUSMA_PROFILE_ID,
        _normalize_rfc3339,
        akousma_to_auditum,
        has_inline_audio_payload,
    )
    from akousmata_app.constellations import (
        _collection_member_eligible,
        _sanitize_collection_text,
    )
    from auditum.manifest import unsafe_text

    if collection_kind not in VALID_COLLECTION_KINDS:
        raise ValueError(f"collection_kind must be one of {', '.join(VALID_COLLECTION_KINDS)}")

    def _safe_urns(raw_id: str, urn_prefix: str) -> list[str] | None:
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
        urn = f"{urn_prefix}{raw_id}"
        if unsafe_text(raw_id) or unsafe_text(urn) or has_inline_audio_payload(urn):
            return None
        return [urn]

    members: list[dict[str, Any]] = []
    seen_genesis: set[str] = set()

    for raw_aid in list(dict.fromkeys(akousma_ids or [])):
        safe_lids = _safe_urns(raw_aid, "urn:sfl:akousma:")
        if store.forgotten(raw_aid) is not None:
            ph = hashlib.sha256(f"forgotten:{raw_aid}".encode("utf-8")).hexdigest()
            entry: dict[str, Any] = {
                "genesis_id": f"sha256:{ph}",
                "status": "forgotten",
                "absence_reason": "Memory has a forgetting receipt in the local store.",
                "role": "collection_member",
            }
            if safe_lids is not None:
                entry["logical_ids"] = safe_lids
            members.append(entry)
            continue

        record = store.get(raw_aid)
        if record is None:
            ph = hashlib.sha256(f"unavailable:{raw_aid}".encode("utf-8")).hexdigest()
            entry = {
                "genesis_id": f"sha256:{ph}",
                "status": "unavailable",
                "absence_reason": "Memory is not present in the local store.",
                "role": "collection_member",
            }
            if safe_lids is not None:
                entry["logical_ids"] = safe_lids
            members.append(entry)
            continue

        if not _collection_member_eligible(store, record):
            ph = hashlib.sha256(f"withheld:{raw_aid}".encode("utf-8")).hexdigest()
            members.append({
                "genesis_id": f"sha256:{ph}",
                "status": "withheld",
                "absence_reason": "Memory is withheld under current disclosure or covenant policy.",
                "role": "collection_member",
            })
            continue

        try:
            indexed = store.canonical_auditum_for(raw_aid)
        except (ValueError, OverflowError, auditum.AuditumError):
            indexed = None
        if indexed and indexed.get("genesis_id") and indexed.get("head_ids"):
            gid = indexed["genesis_id"]
            heads = list(indexed["head_ids"])
        else:
            try:
                with tempfile.TemporaryDirectory(prefix="akousmata-col-") as td:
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
                ph = hashlib.sha256(f"withheld:{raw_aid}".encode("utf-8")).hexdigest()
                members.append({
                    "genesis_id": f"sha256:{ph}",
                    "status": "withheld",
                    "absence_reason": "Memory is withheld under current export policy.",
                    "role": "collection_member",
                })
                continue
            gid = rep.manifest["genesis_id"]
            heads = list(rep.manifest["head_ids"])

        if gid in seen_genesis:
            continue
        seen_genesis.add(gid)
        m_entry: dict[str, Any] = {
            "genesis_id": gid,
            "status": "present",
            "head_ids": heads,
            "role": "collection_member",
        }
        if safe_lids is not None:
            m_entry["logical_ids"] = safe_lids
        members.append(m_entry)

    for raw_gid in list(dict.fromkeys(genesis_ids or [])):
        if not _GENESIS_ID_RE.match(raw_gid):
            raise ValueError(f"Invalid genesis_id: {raw_gid!r}")
        if raw_gid in seen_genesis:
            continue
        seen_genesis.add(raw_gid)
        if store.forgotten(raw_gid) is not None:
            members.append({
                "genesis_id": raw_gid,
                "status": "forgotten",
                "absence_reason": "Archive has a forgetting receipt in the local store.",
                "role": "collection_member",
            })
            continue
        try:
            summary, _, container, layers, _ = store.verified_auditum(raw_gid)
        except KeyError:
            members.append({
                "genesis_id": raw_gid,
                "status": "unavailable",
                "absence_reason": "Archive is not present in the local store.",
                "role": "collection_member",
            })
            continue
        except (ValueError, OSError):
            members.append({
                "genesis_id": raw_gid,
                "status": "withheld",
                "absence_reason": "Archive could not be verified under current policy.",
                "role": "collection_member",
            })
            continue

        # Fail-closed check for linked canonical records and SFL profile privacy/consent
        genesis_layer = layers.get(raw_gid, {})
        profile = (genesis_layer.get("ext") or {}).get(AUDITUM_AKOUSMA_PROFILE_ID)
        withheld = False
        if isinstance(profile, dict):
            if _record_restricts_audio_playback(profile):
                withheld = True
            for pkey in ("privacy", "visibility", "disclosure", "audience", "scope"):
                pval = profile.get(pkey)
                if isinstance(pval, str) and pval.strip().lower() in {"private", "owner_local", "restricted", "incognito"}:
                    withheld = True
        linked_aids = {
            lid.removeprefix("urn:sfl:akousma:")
            for lid in (summary.get("logical_ids") or [])
            if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:")
        }
        if isinstance(summary.get("akousma_id"), str) and summary["akousma_id"]:
            linked_aids.add(summary["akousma_id"])
        for aid in sorted(linked_aids):
            if store.forgotten(aid) is not None:
                members.append({
                    "genesis_id": raw_gid,
                    "status": "forgotten",
                    "absence_reason": "Linked memory has a forgetting receipt in the local store.",
                    "role": "collection_member",
                })
                withheld = True
                break
            local = store.get(aid)
            if local is not None and not _collection_member_eligible(store, local):
                members.append({
                    "genesis_id": raw_gid,
                    "status": "withheld",
                    "absence_reason": "Archive is withheld under current disclosure or covenant policy.",
                    "role": "collection_member",
                })
                withheld = True
                break
        if withheld:
            if members and members[-1]["genesis_id"] == raw_gid:
                continue
            members.append({
                "genesis_id": raw_gid,
                "status": "withheld",
                "absence_reason": "Archive is withheld under current disclosure or covenant policy.",
                "role": "collection_member",
            })
            continue

        manifest = container.manifest
        heads = list(manifest.get("head_ids") or [])
        m_entry = {
            "genesis_id": raw_gid,
            "status": "present",
            "head_ids": heads,
            "role": "collection_member",
        }
        safe_archive_lids = [
            lid for lid in (manifest.get("logical_ids") or [])
            if isinstance(lid, str) and not unsafe_text(lid) and not has_inline_audio_payload(lid)
        ]
        if safe_archive_lids:
            m_entry["logical_ids"] = safe_archive_lids
        members.append(m_entry)

    if not members:
        raise ValueError("Cannot export an empty auditum.collection/1")

    cid = collection_id or ("col_" + hashlib.sha256(",".join(m["genesis_id"] for m in members).encode("utf-8")).hexdigest()[:16])
    safe_title = _sanitize_collection_text(title, max_len=512, fallback="Auditum collection")
    doc: dict[str, Any] = {
        "schema": "auditum.collection/1",
        "collection_id": cid,
        "collection_kind": collection_kind,
        "missing_member_policy": "surface_absence",
        "title": safe_title,
        "created_at": _normalize_rfc3339(datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")),
        "members": members,
    }
    safe_desc = _sanitize_collection_text(description, max_len=4096, fallback=None)
    if safe_desc:
        doc["description"] = safe_desc
    return auditum.validate_collection(doc)


__all__ = [
    "AUDITUM_IO_CONTRACT",
    "MAX_AUDITUM_IMPORT_BYTES",
    "VALID_COLLECTION_KINDS",
    "VALID_PROJECTIONS",
    "export_auditum",
    "export_auditum_collection",
    "import_auditum",
    "inspect_auditum",
    "list_auditums",
    "resolve_auditum_media",
]
