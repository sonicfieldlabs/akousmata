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
import re
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import auditum
from auditum.container import MARKDOWN_NAME, load_container
from auditum.jcs import verify_canonical_jcs

from akousmata_app.exports import exportable

AUDITUM_IO_CONTRACT = "akousmata/auditum-io/v1"
MAX_AUDITUM_IMPORT_BYTES = 64 * 1024 * 1024
VALID_PROJECTIONS = ("full", "thin", "redacted", "absent")

_GENESIS_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_LAYER_PATH_RE = re.compile(r"^layers/sha256/([0-9a-f]{64})\.json$")
_DISCLOSURE_PATH_RE = re.compile(r"^disclosures/sha256/([0-9a-f]{64})\.json$")

_SENSITIVE_OVERLAY_KEYS = frozenset({
    "location_set",
    "location",
    "_private_answers",
    "private_answers",
    "private_note",
    "private_notes",
    "_private",
    "_private_notes",
})


def _parse_rfc3339(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _strip_sensitive_from_obj(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in _SENSITIVE_OVERLAY_KEYS:
                continue
            out[k] = _strip_sensitive_from_obj(v)
        return out
    if isinstance(value, list):
        return [_strip_sensitive_from_obj(item) for item in value]
    return deepcopy(value)


def _sanitize_overlays_for_projection(
    overlays: list[dict[str, Any]],
    projection: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Strip location/private curation fields from overlays on redacted/absent exports."""
    if projection not in ("redacted", "absent") or not overlays:
        return overlays, False
    cleaned_list: list[dict[str, Any]] = []
    changed = False
    for ov in overlays:
        orig_payload = ov.get("payload") or {}
        stripped_payload = _strip_sensitive_from_obj(orig_payload)
        if stripped_payload != orig_payload:
            changed = True
            curation = stripped_payload.get("akousmata_curation")
            if isinstance(curation, dict):
                meaningful = {k for k in curation if k not in ("edited_at", "location_cleared")}
                if not meaningful and set(stripped_payload) <= {"akousmata_curation"}:
                    continue
        copied = deepcopy(ov)
        copied["payload"] = stripped_payload
        cleaned_list.append(copied)
    return cleaned_list, changed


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


def _extract_disclosures(container: auditum.ContainerData) -> dict[str, dict[str, Any]]:
    disclosures: dict[str, dict[str, Any]] = {}
    for rel_path, raw in container.payloads.items():
        match = _DISCLOSURE_PATH_RE.match(rel_path)
        if match:
            _, obj = verify_canonical_jcs(raw, path=rel_path)
            disclosures[f"sha256:{match.group(1)}"] = obj
    return disclosures


def _ancestors(layers: dict[str, dict[str, Any]], start_id: str) -> set[str]:
    seen: set[str] = set()
    stack = list((layers.get(start_id) or {}).get("parent_ids") or [])
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        layer = layers.get(current)
        if layer is not None:
            stack.extend(layer.get("parent_ids") or [])
    return seen


def _evaluate_media_release_status(
    manifest: dict[str, Any],
    layers: dict[str, dict[str, Any]],
    media_sha256: str,
    *,
    audience: str | None = None,
    now_utc: datetime | None = None,
) -> tuple[bool, str | None, list[str], list[str]]:
    """Evaluate Auditum Core §6.5 media release, expiry, revocation, and forgetting rules.

    Returns ``(allowed, denial_reason, active_audiences, revoked_audiences)``.
    """
    now = now_utc or datetime.now(timezone.utc)
    genesis_id = manifest["genesis_id"]

    # 1. Forgetting tombstones unconditionally forbid serving pruned media.
    for layer in layers.values():
        if layer.get("kind") == "forgetting":
            if media_sha256 in (layer.get("pruned_media_sha256") or []):
                return False, "Media was pruned by a forgetting tombstone", [], []

    # 2. Collect governance media_release grants and revocations per audience.
    grants_by_aud: dict[str, list[tuple[str, datetime]]] = {}
    revocations_by_aud: dict[str, dict[str, datetime]] = {}
    saw_any_release = False
    saw_any_revocation = False

    for lid, layer in layers.items():
        if layer.get("kind") != "governance" or layer.get("subtype") != "media_release":
            continue
        created = _parse_rfc3339(layer.get("created_at"))
        if created is None or created > now:
            continue
        layer_auth = layer.get("authority")
        for rel in layer.get("media_releases") or []:
            if not isinstance(rel, dict):
                continue
            if rel.get("media_sha256") != media_sha256 or rel.get("genesis_id") != genesis_id:
                continue
            if rel.get("authorized_by") != layer_auth:
                continue
            aud = rel.get("audience")
            if not isinstance(aud, str) or not aud:
                continue
            saw_any_release = True
            if rel.get("revoked") is True:
                saw_any_revocation = True
                revocations_by_aud.setdefault(aud, {})[lid] = created
            else:
                expires_at = rel.get("expires_at")
                if expires_at is not None:
                    exp_dt = _parse_rfc3339(expires_at)
                    if exp_dt is None or exp_dt <= now:
                        continue
                grants_by_aud.setdefault(aud, []).append((lid, created))

    # An audience has an active grant iff a non-expired grant is strictly later
    # in both timestamp and causal ancestry than every revocation for that audience.
    active_audiences: set[str] = set()
    for aud, grants in grants_by_aud.items():
        revs = revocations_by_aud.get(aud) or {}
        for gid, gtime in grants:
            if all(gtime > rtime for rtime in revs.values()) and (
                not revs or set(revs.keys()) <= _ancestors(layers, gid)
            ):
                active_audiences.add(aud)
                break

    revoked_audiences = sorted(aud for aud in revocations_by_aud if aud not in active_audiences)
    sorted_active = sorted(active_audiences)

    if audience is not None:
        if audience in active_audiences:
            return True, None, sorted_active, revoked_audiences
        if audience in revocations_by_aud:
            return False, f"Media release grant for audience {audience!r} has been revoked", sorted_active, revoked_audiences
        return False, f"No active media release grant for audience {audience!r}", sorted_active, revoked_audiences

    projection = manifest.get("projection")
    if projection != "full":
        if not active_audiences:
            if saw_any_revocation:
                return False, "Media release grant has been revoked", sorted_active, revoked_audiences
            if saw_any_release:
                return False, "Media release grant has expired or is inactive", sorted_active, revoked_audiences
            return False, "Non-full projection has no active media_release grant", sorted_active, revoked_audiences
        return True, None, sorted_active, revoked_audiences

    # Full (owner-local) archive: embedded media is locally playable unless all
    # declared releases for it were explicitly revoked.
    if saw_any_revocation and not active_audiences:
        return False, "Media release grant has been revoked", sorted_active, revoked_audiences
    return True, None, sorted_active, revoked_audiences


def _check_spectral_grant(store, akousma_id: str | None) -> None:
    if not akousma_id:
        return
    record = store.get(akousma_id)
    if record is None:
        return
    if "oida.spectral" in (record.get("extensions") or {}):
        from akousmata_app.derivatives import authorized_bundle

        authorized_bundle(store, akousma_id)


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
    authority: str | None = None,
) -> dict[str, Any]:
    """Export a canonical stored akousma (+ Rule 7 overlays) as a verified ``.auditum`` archive."""
    from akousma.auditum_bridge import akousma_to_auditum, auditum_summary_for_index

    if projection not in VALID_PROJECTIONS:
        raise ValueError(f"projection must be one of {', '.join(VALID_PROJECTIONS)}")

    # Always consult the canonical immutable record for policy/consent/spectral checks.
    record = store.get(akousma_id)
    if record is None or store.forgotten(akousma_id):
        raise ValueError(f"Record {akousma_id!r} is missing or has a forgetting receipt")
    if record.get("record_kind") == "representation_record":
        raise ValueError("Representation artifacts require the versioned export and current material terms")

    has_audio = _has_resolvable_audio(store, record)

    # Enforce spectral retention before embedding audio bytes.
    if include_audio and has_audio and "oida.spectral" in (record.get("extensions") or {}):
        from akousmata_app.derivatives import authorized_bundle

        try:
            authorized_bundle(store, akousma_id)
        except ValueError as exc:
            raise ValueError(
                "Spectral-retained record requires a current derivative grant to export audio"
            ) from exc

    # Enforce consent and explicit media_release grants on non-full projections with audio.
    if projection != "full" and include_audio and has_audio:
        ok_consent, consent_reason = exportable(record)
        if not ok_consent:
            raise ValueError(f"Non-full audio export refused: {consent_reason}")
        if projection == "redacted" and not (media_release_audience or media_release_authority):
            raise ValueError(
                "Redacted projection with embedded audio requires explicit "
                "media_release_audience or media_release_authority (or pass include_audio=False)"
            )

    # Enforce covenant metadata hygiene: reject any non-exportable raw covenant prose keys.
    raw_covenant = record.get("covenant")
    if isinstance(raw_covenant, dict):
        prohibited_prose = set(raw_covenant) & {"prose", "body", "full_text", "rules_text", "raw_text"}
        if prohibited_prose:
            raise ValueError(
                f"Record covenant contains raw prose keys that cannot be exported: {sorted(prohibited_prose)}"
            )

    from akousmata_app.records import _topo_sort_overlays

    raw_overlays = (
        _topo_sort_overlays(store.list_overlays(akousma_id))
        if hasattr(store, "list_overlays")
        else []
    )
    sanitized_overlays, overlays_modified = _sanitize_overlays_for_projection(raw_overlays, projection)
    order_changed = bool(raw_overlays) and (
        [ov["overlay_id"] for ov in raw_overlays]
        != [ov["overlay_id"] for ov in store.list_overlays(akousma_id)]
    )

    export_kwargs: dict[str, Any] = {
        "target_projection": projection,
        "include_audio": include_audio,
        "media_release_audience": media_release_audience,
        "media_release_authority": media_release_authority,
        "media_release_basis": media_release_basis,
        "strip_audiences": strip_audiences,
        "authority": authority,
    }

    if overlays_modified or order_changed:
        result = akousma_to_auditum(
            record,
            store=store,
            output_path=output_path,
            overlays=sanitized_overlays,
            **export_kwargs,
        )
    else:
        result = store.export_record_as_auditum(
            akousma_id,
            output_path=output_path,
            apply_overlays=True,
            **export_kwargs,
        )

    if isinstance(result, bytes):
        summary = auditum_summary_for_index(result)
        with tempfile.TemporaryDirectory(prefix="akousmata-auditum-exp-") as tmp_str:
            tmp_file = Path(tmp_str) / "exported.auditum"
            tmp_file.write_bytes(result)
            manifest = load_container(tmp_file).manifest
        return {
            "contract": AUDITUM_IO_CONTRACT,
            "akousma_id": akousma_id,
            "genesis_id": summary["genesis_id"],
            "projection": summary["projection"],
            "sha256": hashlib.sha256(result).hexdigest(),
            "bytes": len(result),
            "manifest": manifest,
            "summary": summary,
            "archive_bytes": result,
        }

    result_path = Path(result)
    summary = auditum_summary_for_index(result_path)
    manifest = load_container(result_path).manifest
    file_bytes = result_path.read_bytes() if result_path.is_file() else b""
    return {
        "contract": AUDITUM_IO_CONTRACT,
        "akousma_id": akousma_id,
        "genesis_id": summary["genesis_id"],
        "projection": summary["projection"],
        "sha256": hashlib.sha256(file_bytes).hexdigest() if result_path.is_file() else None,
        "bytes": len(file_bytes) if result_path.is_file() else None,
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
) -> dict[str, Any]:
    """Verify and ingest any ``.auditum`` archive (SFL profile OR external Tier 0).

    Enforces ``auditum.verify`` fail-closed and monotonic forgetting non-resurrection
    against ``store.forgetting_receipts()`` before persisting.
    """
    from akousma.auditum_bridge import auditum_summary_for_index, auditum_to_akousma

    if not isinstance(payload_bytes, (bytes, bytearray)) or not payload_bytes:
        raise ValueError("Auditum payload must be non-empty bytes")
    raw = bytes(payload_bytes)
    if len(raw) > MAX_AUDITUM_IMPORT_BYTES:
        raise ValueError(f"Auditum archive exceeds maximum size ({MAX_AUDITUM_IMPORT_BYTES} bytes)")

    registry = store._auditum_tombstone_registry() if hasattr(store, "_auditum_tombstone_registry") else None

    with tempfile.TemporaryDirectory(prefix="akousmata-auditum-imp-") as tmp_str:
        tmp_file = Path(tmp_str) / "incoming.auditum"
        tmp_file.write_bytes(raw)
        report = auditum.verify(tmp_file, verify_signatures=verify_signatures, registry=registry)
        if not report.ok:
            first = report.errors[0]
            raise ValueError(f"Invalid Auditum archive [{first.code}]: {first.message}")

    summary_preview = auditum_summary_for_index(
        raw,
        verify_signatures=verify_signatures,
        registry=registry,
    )

    # Monotonic forgetting non-resurrection check against current forgetting ledger.
    forgotten_ids = {r["akousma_id"] for r in store.forgetting_receipts()}
    genesis_id = summary_preview["genesis_id"]
    if genesis_id in forgotten_ids:
        raise ValueError(f"Current forgetting ledger refuses resurrection of {genesis_id!r}")
    if summary_preview.get("akousma_id") and summary_preview["akousma_id"] in forgotten_ids:
        raise ValueError(
            f"Current forgetting ledger refuses resurrection of akousma {summary_preview['akousma_id']!r}"
        )
    for lid in summary_preview.get("logical_ids") or []:
        if isinstance(lid, str) and lid.startswith("urn:sfl:akousma:"):
            aid = lid.removeprefix("urn:sfl:akousma:")
            if aid in forgotten_ids:
                raise ValueError(
                    f"Current forgetting ledger refuses resurrection of logical_id {lid!r}"
                )

    # Prevent silent overwrite if import_akousma is requested on a conflicting canonical record.
    if import_akousma and summary_preview.get("is_sfl_akousma"):
        reconstructed = auditum_to_akousma(raw, verify_signatures=verify_signatures, registry=registry)
        existing = store.get(reconstructed["akousma_id"])
        if existing is not None and existing != reconstructed:
            # Allow idempotent re-import only when canonical identity matches.
            existing_no_uri = deepcopy(existing)
            rec_no_uri = deepcopy(reconstructed)
            if isinstance(existing_no_uri.get("audio"), dict):
                existing_no_uri["audio"].pop("uri", None)
            if isinstance(rec_no_uri.get("audio"), dict):
                rec_no_uri["audio"].pop("uri", None)
            if existing_no_uri != rec_no_uri:
                raise ValueError(
                    f"Canonical identity conflict for akousma {reconstructed['akousma_id']!r}"
                )

    stored = store.put_auditum(
        raw,
        verify_signatures=verify_signatures,
        import_akousma=import_akousma,
    )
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


def _resolve_stored_archive_path(store, summary: dict[str, Any]) -> Path:
    archive_rel = summary.get("archive_path")
    if not isinstance(archive_rel, str) or not archive_rel:
        raise KeyError("Stored .auditum archive path is missing")
    auditum_root = store.auditum_dir.resolve()
    full = (Path(store.root) / archive_rel).resolve()
    if not full.is_relative_to(auditum_root) or full.is_symlink() or not full.is_file():
        raise KeyError("Stored .auditum archive is missing or unsafe")
    expected_sha = summary.get("archive_sha256")
    if isinstance(expected_sha, str) and expected_sha:
        actual_sha = hashlib.sha256(full.read_bytes()).hexdigest()
        if actual_sha != expected_sha:
            raise ValueError("Stored .auditum archive failed SHA-256 integrity verification")
    return full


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

    summary = store.get_auditum(genesis_id)
    if summary is None:
        raise KeyError(f"auditum not found: {genesis_id}")

    archive_path = _resolve_stored_archive_path(store, summary)
    container = load_container(archive_path)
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
    layers = _extract_layers(container)

    allowed, denial_reason, active_audiences, revoked_audiences = _evaluate_media_release_status(
        manifest,
        layers,
        media_sha,
        audience=audience,
        now_utc=now_utc,
    )
    if not allowed:
        raise PermissionError(denial_reason or "Media playback refused by release policy")

    # Enforce local spectral derivative grant if linked to a spectral-retained akousma.
    try:
        _check_spectral_grant(store, summary.get("akousma_id"))
    except ValueError as exc:
        raise PermissionError(str(exc)) from exc

    media_slice = auditum.locate_media_slice(archive_path, media_sha)
    if media_slice is None:
        raise KeyError(f"Embedded media slice for {media_id!r} not found in archive")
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


def inspect_auditum(store, genesis_id: str) -> dict[str, Any] | None:
    """Inspect a stored ``.auditum`` archive: manifest, profiles, layers, disclosures, media."""
    if not _GENESIS_ID_RE.match(genesis_id):
        raise ValueError(f"Invalid genesis_id: {genesis_id!r}")
    summary = store.get_auditum(genesis_id)
    if summary is None:
        return None
    archive_path = _resolve_stored_archive_path(store, summary)
    container = load_container(archive_path)
    manifest = container.manifest
    layers = _extract_layers(container)
    disclosures = _extract_disclosures(container)

    layer_views: list[dict[str, Any]] = []
    for lid, layer in sorted(
        layers.items(),
        key=lambda kv: (str(kv[1].get("created_at") or ""), kv[0]),
    ):
        view: dict[str, Any] = {
            "layer_id": lid,
            "kind": layer.get("kind"),
            "created_at": layer.get("created_at"),
            "parent_ids": list(layer.get("parent_ids") or []),
        }
        for opt_key in ("subtype", "subject", "title", "summary", "annotation_type", "status", "authority"):
            if opt_key in layer:
                view[opt_key] = layer[opt_key]
        if isinstance(layer.get("listener"), dict):
            view["listener"] = deepcopy(layer["listener"])
        if isinstance(layer.get("actor"), dict):
            view["actor"] = deepcopy(layer["actor"])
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
            playable, denial_reason, active_audiences, revoked_audiences = _evaluate_media_release_status(
                manifest, layers, entry["sha256"]
            )
            if playable:
                try:
                    _check_spectral_grant(store, summary.get("akousma_id"))
                except ValueError as exc:
                    playable = False
                    denial_reason = str(exc)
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
            item["media_url"] = f"/api/auditum/{genesis_id}/media/{mid}"
        media_views.append(item)

    markdown = None
    if MARKDOWN_NAME in container.payloads:
        markdown = container.payloads[MARKDOWN_NAME].decode("utf-8", errors="replace")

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


__all__ = [
    "AUDITUM_IO_CONTRACT",
    "MAX_AUDITUM_IMPORT_BYTES",
    "VALID_PROJECTIONS",
    "export_auditum",
    "import_auditum",
    "inspect_auditum",
    "list_auditums",
    "resolve_auditum_media",
]
