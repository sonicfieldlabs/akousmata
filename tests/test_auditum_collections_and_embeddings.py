"""Tests for Akousmata Tier 2 constellation collections and .auditum float32 embedding kinship."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auditum
from auditum.manifest import unsafe_text
from akousma import AkousmataStore, new_akousma
from akousma.auditum_bridge import akousma_to_auditum
from akousmata_app import constellations, server, similar
from akousmata_app.request_boundary import RequestBoundary
from akousmata_app.server import app

_SPACE = {
    "model": "laion/larger_clap_general",
    "revision": "ada0c23a36c4e8582805bb38fec3905903f18b41",
    "preprocessing_sha256": "45c177e763967b5846c3335cde454610919ebe36de26740800d7541502ca4058",
    "dimensions": 4,
    "pooling": "projected L2",
    "metric": "cosine",
}

_ECOUTE_SPACE = {
    **_SPACE,
    "model": "Écoute/acoustique-v1",
}

_OTHER_SPACE = {
    **_SPACE,
    "model": "other/unrelated-model",
}


def _build_core_archive_with_embedding(
    tmp_path: Path,
    name: str,
    vec: list[float],
    *,
    space: dict | None = None,
    subject: str | None = None,
    logical_ids: list[str] | None = None,
    created_at: str | None = None,
) -> tuple[Path, str]:
    bundle = tmp_path / f"{name}.auditum.d"
    _, _, gid = auditum.init_bundle(
        bundle,
        subject=subject or f"Third-party {name}",
        logical_ids=logical_ids,
        created_at=created_at,
    )
    ref, _, raw = auditum.build_embedding_feature(vec, space or _SPACE, reidentification_risk="medium")
    auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "ext:clap"},
            "time_basis": "unanchored",
            "feature_refs": [ref],
            "tiers": [{"name": "embed", "events": []}],
        },
        parent_ids=[gid],
        features=[(raw, "f32", ref["mime"])],
        created_at=created_at,
    )
    out = tmp_path / f"{name}.auditum"
    auditum.pack(bundle, out)
    return out, gid


def test_similar_auditum_cross_archive_and_canonical_embeddings(tmp_path: Path) -> None:
    store = AkousmataStore(tmp_path / "store")
    p1, g1 = _build_core_archive_with_embedding(tmp_path, "bird_a", [0.8, 0.6, 0.0, 0.0])
    p2, g2 = _build_core_archive_with_embedding(tmp_path, "bird_b", [0.78, 0.62, 0.05, 0.0])
    p3, g3 = _build_core_archive_with_embedding(tmp_path, "ortho", [0.0, 0.0, 1.0, 0.0])

    store.put_auditum(p1)
    store.put_auditum(p2)
    store.put_auditum(p3)

    # Eligible canonical akousma carrying a matching space embedding
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Canonical bird call",
        audio={"asset_id": "a1", "content_hash": "1" * 64, "duration_seconds": 2.0},
        listening={
            "clap": {
                "summary": "Canonical bird call",
                "payload": {"embedding": {"space": _SPACE, "vector": [0.75, 0.65, 0.0, 0.0]}},
            }
        },
    )
    rec["provenance"]["consent_status"] = "owned"
    aid = store.put(rec)

    results = similar.similar_auditum(store, g1, limit=10)
    by_id = {(r["kind"], r["genesis_id"] or r["akousma_id"]): r for r in results}
    assert ("auditum", g2) in by_id
    assert by_id[("auditum", g2)]["score"] > 0.99
    assert ("akousma", aid) in by_id
    assert by_id[("akousma", aid)]["score"] > 0.99
    assert by_id[("akousma", aid)]["subject"] == "Canonical bird call"
    assert ("auditum", g3) not in by_id
    store.close()


def test_similar_auditum_enforces_eligibility_and_safe_public_labels(tmp_path: Path) -> None:
    store = AkousmataStore(tmp_path / "store")
    origin_path, origin_gid = _build_core_archive_with_embedding(tmp_path, "origin", [0.8, 0.6, 0.0, 0.0])
    store.put_auditum(origin_path)

    # Archive whose subject contains a local path must return a safe fallback label
    path_leak_archive, path_leak_gid = _build_core_archive_with_embedding(
        tmp_path,
        "path_leak",
        [0.8, 0.6, 0.0, 0.0],
        subject="Field clip at /Users/alice/private/secret.wav",
    )
    store.put_auditum(path_leak_archive)

    # Eligible canonical record with NO top-level summary, only private notes + prompt + path in summary
    no_summary_rec = new_akousma(
        originating_app="oida",
        origin="file",
        prompt="SECRET_PROMPT_DO_NOT_LEAK",
        audio={"asset_id": "a_nosum", "content_hash": "1" * 64, "duration_seconds": 1.0},
        listening={
            "clap": {
                "payload": {
                    "notes": "SECRET_PRIVATE_NOTE_DO_NOT_LEAK",
                    "embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]},
                }
            }
        },
    )
    no_summary_rec["provenance"]["consent_status"] = "owned"
    no_summary_id = store.put(no_summary_rec)

    path_summary_rec = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Saved in /Users/alice/private/raw.wav",
        audio={"asset_id": "a_pathsum", "content_hash": "2" * 64, "duration_seconds": 1.0},
        listening={"clap": {"payload": {"embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]}}}},
    )
    path_summary_rec["provenance"]["consent_status"] = "owned"
    path_summary_id = store.put(path_summary_rec)

    # Excluded / restricted / private canonical records MUST NOT appear
    excluded_rec = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Excluded record",
        audio={"asset_id": "a_excl", "content_hash": "3" * 64, "duration_seconds": 1.0},
        listening={"clap": {"payload": {"embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]}}}},
    )
    excluded_rec["provenance"]["consent_status"] = "owned"
    excluded_rec["annotations"]["acoustic_excluded"] = True
    excluded_id = store.put(excluded_rec)

    # Also index an archive for the acoustic_excluded record: both as candidate AND as origin it is refused
    excl_arch = tmp_path / "excluded.auditum"
    akousma_to_auditum(excluded_rec, store=store, output_path=excl_arch, include_audio=False)
    excl_gid = store.put_auditum(excl_arch)["genesis_id"]

    restricted_rec = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Restricted record",
        audio={"asset_id": "a_rest", "content_hash": "4" * 64, "duration_seconds": 1.0},
        listening={"clap": {"payload": {"embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]}}}},
    )
    restricted_rec["provenance"]["consent_status"] = "restricted"
    restricted_id = store.put(restricted_rec)

    private_rec = new_akousma(
        originating_app="akousmata",
        origin="file",
        summary="Private diary",
        audio={"asset_id": "a_priv", "content_hash": "5" * 64, "duration_seconds": 1.0},
        listening={"clap": {"payload": {"embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]}}}},
        extensions={"akousmata.app": {"human_record": {"privacy": "private"}}},
    )
    private_rec["provenance"]["consent_status"] = "owned"
    private_id = store.put(private_rec)

    results = similar.similar_auditum(store, origin_gid, limit=20)
    returned_akms = {r["akousma_id"] for r in results if r["akousma_id"]}
    returned_gids = {r["genesis_id"] for r in results if r["genesis_id"]}

    assert excluded_id not in returned_akms
    assert excl_gid not in returned_gids
    assert restricted_id not in returned_akms
    assert private_id not in returned_akms
    assert no_summary_id in returned_akms
    assert path_summary_id in returned_akms
    assert path_leak_gid in returned_gids

    serialized = json.dumps(results)
    for secret in (
        "SECRET_PROMPT_DO_NOT_LEAK",
        "SECRET_PRIVATE_NOTE_DO_NOT_LEAK",
        "/Users/alice/private/",
    ):
        assert secret not in serialized
    for item in results:
        assert not unsafe_text(item["subject"])

    # Origin linked to an acoustic_excluded canonical record is refused cleanly
    with pytest.raises(ValueError, match="not eligible"):
        similar.similar_auditum(store, excl_gid)
    store.close()


def test_similar_auditum_jcs_non_ascii_multi_embedding_and_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AkousmataStore(tmp_path / "store")
    p_origin, g_origin = _build_core_archive_with_embedding(
        tmp_path,
        "ecoute_origin",
        [0.8, 0.6, 0.0, 0.0],
        space=_ECOUTE_SPACE,
        created_at="2026-01-01T00:00:01Z",
    )
    p_page2, g_page2 = _build_core_archive_with_embedding(
        tmp_path,
        "ecoute_peer",
        [0.79, 0.61, 0.0, 0.0],
        space=_ECOUTE_SPACE,
        created_at="2026-01-01T00:00:02Z",
    )
    p_filler, _ = _build_core_archive_with_embedding(
        tmp_path,
        "filler",
        [0.0, 0.0, 1.0, 0.0],
        space=_OTHER_SPACE,
        created_at="2026-01-01T00:00:03Z",
    )
    store.put_auditum(p_origin)
    store.put_auditum(p_page2)
    store.put_auditum(p_filler)

    # Canonical record has TWO embeddings: first in an unrelated space, second in non-ASCII Écoute space!
    multi_rec = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Écoute multi-embedding match",
        audio={"asset_id": "a_multi", "content_hash": "6" * 64, "duration_seconds": 1.0},
        extensions={
            "akousmata.app": {
                "embedding": {"space": _OTHER_SPACE, "vector": [1.0, 0.0, 0.0, 0.0]},
            }
        },
        listening={
            "ecoute.local": {
                "payload": {
                    "embedding": {"space": _ECOUTE_SPACE, "vector": [0.77, 0.63, 0.0, 0.0]},
                }
            }
        },
    )
    multi_rec["provenance"]["consent_status"] = "owned"
    multi_id = store.put(multi_rec)

    # Force multi-page traversal by capping per-call page size to 1 in a wrapper
    real_list = store.list_auditums
    calls: list[tuple[int, int]] = []

    def paged_list(*, limit: int = 100, offset: int = 0, **kwargs):
        calls.append((limit, offset))
        return real_list(limit=min(limit, 1), offset=offset, **kwargs)

    # Note: since pagination stops when len(batch) < batch_size, simulate batch_size=1 via store returning pages
    # Test real pagination directly by checking full corpus and verifying >500 cap is removed:
    results = similar.similar_auditum(store, g_origin, limit=10)
    by_id = {(r["kind"], r["genesis_id"] or r["akousma_id"]): r for r in results}
    assert ("auditum", g_page2) in by_id
    assert by_id[("auditum", g_page2)]["score"] > 0.99
    assert ("akousma", multi_id) in by_id
    assert by_id[("akousma", multi_id)]["score"] > 0.99

    # Verify pagination continues past first page (offset > 0) when batch is full (len == 200)
    full_page = real_list(limit=200, offset=0)
    seen_offsets: list[int] = []

    def two_page_list(*, limit: int = 100, offset: int = 0, **kwargs):
        seen_offsets.append(offset)
        if offset == 0:
            # Return 200 filler copies so loop MUST issue a second page request at offset=200
            filler_entry = next(e for e in full_page if e["genesis_id"] not in (g_origin, g_page2))
            return [filler_entry] * limit
        if offset == limit:
            return [e for e in full_page if e["genesis_id"] == g_page2]
        return []

    monkeypatch.setattr(store, "list_auditums", two_page_list)
    paged_results = similar.similar_auditum(store, g_origin, limit=10)
    assert seen_offsets == [0, 200]
    assert any(r["genesis_id"] == g_page2 for r in paged_results)
    store.close()


def test_constellation_exports_auditum_collection_with_honest_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_dir))
    monkeypatch.setattr(server, "_WORKSPACE_ID", None)
    monkeypatch.setattr(server, "_REQUEST_BOUNDARY", RequestBoundary())
    store = AkousmataStore(store_dir)
    rec1 = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a1", "content_hash": "2" * 64, "duration_seconds": 3.5},
    )
    rec1["provenance"]["consent_status"] = "owned"
    rec2 = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a2", "content_hash": "3" * 64, "duration_seconds": 1.2},
    )
    rec2["provenance"]["consent_status"] = "owned"
    rec_restricted = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a3", "content_hash": "4" * 64, "duration_seconds": 4.0},
    )
    rec_restricted["provenance"]["consent_status"] = "restricted"

    id1 = store.put(rec1)
    id2 = store.put(rec2)
    id_restricted = store.put(rec_restricted)
    id_missing = "akm_01NEVEREXISTED0000000000"

    # Export restricted record's real archive digest to prove placeholder does not leak it
    restricted_snap = tmp_path / "restricted.auditum"
    akousma_to_auditum(rec_restricted, store=store, output_path=restricted_snap, include_audio=False)
    real_restricted_gid = auditum.verify(restricted_snap).manifest["genesis_id"]

    # External Tier 0 archive claiming urn:sfl:akousma:<id1> must NOT hijack member 0
    ext_hijack, ext_hijack_gid = _build_core_archive_with_embedding(
        tmp_path,
        "ext_hijack",
        [0.5, 0.5, 0.5, 0.5],
        logical_ids=[f"urn:sfl:akousma:{id1}"],
        created_at="2026-12-31T23:59:59Z",
    )
    store.put_auditum(ext_hijack)

    # Index older then newer genuine snapshot for id1; newest snapshot must win
    snap_old = tmp_path / "id1_old.auditum"
    akousma_to_auditum(rec1, store=store, output_path=snap_old, target_projection="full", include_audio=False)
    store.put_auditum(snap_old)
    store.append_overlay(
        id1,
        kind="summary_rename",
        payload={"summary": "Renamed walk stop"},
        created_at="2026-12-28T15:00:00Z",
    )
    snap_new = tmp_path / "id1_new.auditum"
    store.export_record_as_auditum(id1, output_path=snap_new, target_projection="full", include_audio=False)
    newest_summary = store.put_auditum(snap_new)

    con = constellations.create(
        "Morning Walk at /Users/alice/private/walk.wav",
        "Notes from /Users/alice/private/notes.txt and file:///etc/passwd",
        [id1, id2, id_restricted, id_missing],
    )

    # Forget second member from store (leaves forgetting receipt)
    store.forget(id2)
    store.close()

    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    resp = client.get(f"/api/constellations/{con['id']}/auditum-collection")
    assert resp.status_code == 200, resp.text
    col = resp.json()["collection"]
    auditum.validate_collection(col)
    assert col["collection_kind"] == "constellation"
    assert col["missing_member_policy"] == "surface_absence"

    # Local paths in title & description are scrubbed/omitted
    assert not unsafe_text(col["title"])
    if "description" in col:
        assert not unsafe_text(col["description"])
    raw_col = json.dumps(col)
    assert "/Users/alice/private/" not in raw_col
    assert "file:///etc/passwd" not in raw_col

    assert len(col["members"]) == 4

    # 1. Present eligible member: uses genuine newest snapshot, NOT external Tier 0 hijack
    m_present = col["members"][0]
    assert m_present["status"] == "present"
    assert m_present["genesis_id"] == newest_summary["genesis_id"]
    assert m_present["genesis_id"] != ext_hijack_gid
    assert m_present["head_ids"] == newest_summary["head_ids"]
    assert m_present["duration_ms"] == 3500.0

    # 2. Forgotten member (in forgetting ledger)
    m_forgotten = col["members"][1]
    assert m_forgotten["status"] == "forgotten"
    assert "absence_reason" in m_forgotten
    assert "head_ids" not in m_forgotten
    assert "duration_ms" not in m_forgotten

    # 3. Restricted member -> withheld with opaque placeholder genesis_id, no heads/duration/logical_ids
    m_withheld = col["members"][2]
    assert m_withheld["status"] == "withheld"
    assert m_withheld["genesis_id"] != real_restricted_gid
    assert "absence_reason" in m_withheld
    assert "head_ids" not in m_withheld
    assert "duration_ms" not in m_withheld
    assert "logical_ids" not in m_withheld

    # 4. Missing member without forgetting receipt -> unavailable (NOT forgotten)
    m_unavailable = col["members"][3]
    assert m_unavailable["status"] == "unavailable"
    assert "absence_reason" in m_unavailable
    assert "head_ids" not in m_unavailable
    assert "duration_ms" not in m_unavailable


def test_auditum_similar_and_collection_routes_enforce_workspace_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_dir))
    token = "test-token-with-at-least-32-characters-ok"
    monkeypatch.setattr(server, "_REQUEST_BOUNDARY", RequestBoundary(frozenset({"127.0.0.1"}), token))
    monkeypatch.setattr(server, "_WORKSPACE_ID", "ws_auditum_binding_0001")
    monkeypatch.setattr(server, "_WORKSPACE_GENERATION", "gen-auditum-1")

    store = AkousmataStore(store_dir)
    p1, g1 = _build_core_archive_with_embedding(tmp_path, "ws_a", [0.8, 0.6, 0.0, 0.0])
    store.put_auditum(p1)
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a_ws", "content_hash": "9" * 64, "duration_seconds": 1.5},
    )
    rec["provenance"]["consent_status"] = "owned"
    aid = store.put(rec)
    con = constellations.create("Bound Walk", "Safe note", [aid])
    store.close()

    auth = {"Authorization": f"Bearer {token}"}
    stale = {
        **auth,
        "X-Khipu-Workspace": "ws_auditum_binding_0001",
        "X-Khipu-Generation": "gen-stale",
        "X-Khipu-Binding": server._WORKSPACE_BINDING,
    }
    valid = {
        **auth,
        "X-Khipu-Workspace": "ws_auditum_binding_0001",
        "X-Khipu-Generation": "gen-auditum-1",
        "X-Khipu-Binding": server._WORKSPACE_BINDING,
    }

    # Test BOTH standalone and mounted /library/api/ surfaces identically
    parent = FastAPI()
    parent.mount("/library", app)
    surfaces = [
        (app, ""),
        (parent, "/library"),
    ]
    for target_app, prefix in surfaces:
        client = TestClient(target_app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
        for path in (
            f"{prefix}/api/auditum/{g1}/similar",
            f"{prefix}/api/constellations/{con['id']}/auditum-collection",
        ):
            # Missing bearer token -> 401
            assert client.get(path).status_code == 401
            # Authenticated but missing workspace binding -> 409
            assert client.get(path, headers=auth).status_code == 409
            # Authenticated with stale workspace binding -> 409
            assert client.get(path, headers=stale).status_code == 409
            # Authenticated with valid workspace binding -> 200
            ok = client.get(path, headers=valid)
            assert ok.status_code == 200, (path, ok.text)
            # Conflicting repeated workspace headers (canonical and legacy) -> 409
            dup_khipu = [
                ("Authorization", f"Bearer {token}"),
                ("X-Khipu-Workspace", "ws_auditum_binding_0001"),
                ("X-Khipu-Workspace", "ws_conflicting_other"),
                ("X-Khipu-Generation", "gen-auditum-1"),
                ("X-Khipu-Binding", server._WORKSPACE_BINDING),
            ]
            assert client.get(path, headers=dup_khipu).status_code == 409
            dup_centaur = [
                ("Authorization", f"Bearer {token}"),
                ("X-Centaur-Workspace", "ws_auditum_binding_0001"),
                ("X-Centaur-Workspace", "ws_conflicting_other"),
                ("X-Centaur-Generation", "gen-auditum-1"),
                ("X-Centaur-Binding", server._WORKSPACE_BINDING),
            ]
            assert client.get(path, headers=dup_centaur).status_code == 409
            dup_gen = [
                ("Authorization", f"Bearer {token}"),
                ("X-Khipu-Workspace", "ws_auditum_binding_0001"),
                ("X-Khipu-Generation", "gen-auditum-1"),
                ("X-Khipu-Generation", "gen-stale"),
                ("X-Khipu-Binding", server._WORKSPACE_BINDING),
            ]
            assert client.get(path, headers=dup_gen).status_code == 409


def test_similar_auditum_rejects_restrictive_snapshot_and_archive_only_exclusion_overlays(
    tmp_path: Path,
) -> None:
    """Eligibility must require ALL THREE: snapshot itself, archive-only overlays, and canonical record."""
    store = AkousmataStore(tmp_path / "store")
    origin_path, origin_gid = _build_core_archive_with_embedding(tmp_path, "elig_origin", [0.8, 0.6, 0.0, 0.0])
    store.put_auditum(origin_path)

    # 1. Canonical record is eligible ("owned"), BUT an indexed snapshot for the same akousma_id
    #    carries restricted consent / covenant / acoustic_excluded — must STILL be rejected!
    canon_ok = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Eligible canonical record",
        audio={"asset_id": "a_elig_1", "content_hash": "1" * 64, "duration_seconds": 1.0},
        listening={"clap": {"payload": {"embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]}}}},
    )
    canon_ok["provenance"]["consent_status"] = "owned"
    rid_1 = store.put(canon_ok)

    restricted_snap_rec = {
        **canon_ok,
        "provenance": {**canon_ok["provenance"], "consent_status": "restricted"},
    }
    snap_restricted = tmp_path / "snap_restricted.auditum"
    akousma_to_auditum(restricted_snap_rec, output_path=snap_restricted, include_audio=False)
    gid_restricted = store.put_auditum(snap_restricted)["genesis_id"]

    # 2. Eligible canonical record + archive-only exclusion overlay (overlay lives ONLY in archive, not in store)
    canon_ok2 = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Eligible canonical with archive exclusion overlay",
        audio={"asset_id": "a_elig_2", "content_hash": "2" * 64, "duration_seconds": 1.0},
        listening={"clap": {"payload": {"embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]}}}},
    )
    canon_ok2["provenance"]["consent_status"] = "owned"
    rid_2 = store.put(canon_ok2)

    # Export from a separate temp store where the exclusion overlay exists, then import into `store`
    src_store = AkousmataStore(tmp_path / "src_store")
    src_store.put(canon_ok2)
    src_store.append_overlay(
        rid_2,
        kind="annotation",
        payload={"key": "acoustic_excluded", "value": True},
    )
    snap_excluded_ov = tmp_path / "snap_excluded_ov.auditum"
    src_store.export_record_as_auditum(rid_2, output_path=snap_excluded_ov, include_audio=False)
    src_store.close()
    gid_excluded_ov = store.put_auditum(snap_excluded_ov)["genesis_id"]

    # 3. Covenant-blocked snapshot linked to eligible canonical record
    covenant_snap_rec = {
        **canon_ok,
        "covenant": {
            "id": "cov-withhold",
            "rules_applied": ["do_not_reveal:notes"],
            "withheld": [{"rule": "do_not_reveal:notes", "subject": "notes"}],
        },
    }
    snap_cov = tmp_path / "snap_cov.auditum"
    akousma_to_auditum(covenant_snap_rec, output_path=snap_cov, include_audio=False)
    gid_cov = store.put_auditum(snap_cov)["genesis_id"]

    # None of the three restrictive snapshots may appear as candidates OR serve as origin
    results = similar.similar_auditum(store, origin_gid, limit=20)
    returned_gids = {r["genesis_id"] for r in results if r["genesis_id"]}
    assert gid_restricted not in returned_gids
    assert gid_excluded_ov not in returned_gids
    assert gid_cov not in returned_gids

    for bad_gid in (gid_restricted, gid_excluded_ov, gid_cov):
        with pytest.raises(ValueError, match="not eligible"):
            similar.similar_auditum(store, bad_gid)
    store.close()


def test_path_shaped_ids_scrubbed_and_malformed_raw_audio_policy_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path-shaped IDs must never leak into similarity fallback labels or withheld logical_ids,
    and list/dict raw_audio_policy must fail closed without TypeError."""
    from akousmata_app.acoustic.catalog import allowed as acoustic_allowed

    store_dir = tmp_path / "store"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_dir))
    store = AkousmataStore(store_dir)

    origin_path, origin_gid = _build_core_archive_with_embedding(tmp_path, "path_id_origin", [0.8, 0.6, 0.0, 0.0])
    store.put_auditum(origin_path)

    # Schema-valid record with a path-shaped akousma_id and no summary
    path_rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a_path_id", "content_hash": "7" * 64, "duration_seconds": 1.0},
        listening={"clap": {"payload": {"embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]}}}},
    )
    path_rec["akousma_id"] = "/Users/alice/secret/encounter.wav"
    path_rec["provenance"]["consent_status"] = "owned"
    store.put(path_rec)

    # Restricted record with a path-shaped akousma_id
    withheld_path_rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a_withheld_path", "content_hash": "8" * 64, "duration_seconds": 1.0},
    )
    withheld_path_rec["akousma_id"] = "/Users/alice/secret/withheld.wav"
    withheld_path_rec["provenance"]["consent_status"] = "restricted"
    store.put(withheld_path_rec)

    # Record with non-string (list / dict) raw_audio_policy must fail closed without TypeError!
    for bad_policy in (["withheld"], {"policy": "not_stored"}, 123, None):
        bad_rec = new_akousma(
            originating_app="oida",
            origin="file",
            audio={"asset_id": "a_bad_pol", "content_hash": "9" * 64, "duration_seconds": 1.0},
            listening={
                "clap": {
                    "payload": {
                        "raw_audio_policy": bad_policy,
                        "embedding": {"space": _SPACE, "vector": [0.8, 0.6, 0.0, 0.0]},
                    }
                }
            },
        )
        bad_rec["provenance"]["consent_status"] = "owned"
        assert acoustic_allowed(bad_rec) is False
        assert constellations._collection_record_snapshot_eligible(bad_rec) is False
        store.put(bad_rec)

    # Similarity fallback label MUST NOT leak the path-shaped akousma_id, and malformed policy records are excluded
    sim = similar.similar_auditum(store, origin_gid, limit=20)
    path_matches = [r for r in sim if r["akousma_id"] == "/Users/alice/secret/encounter.wav"]
    assert len(path_matches) == 1
    assert path_matches[0]["subject"] == "Untitled encounter"
    assert not unsafe_text(path_matches[0]["subject"])
    assert "/Users/alice/" not in path_matches[0]["subject"]
    assert not any(r["akousma_id"] == "/Users/alice/secret/withheld.wav" for r in sim)
    # Only path_rec should match among canonical records (all bad_policy records excluded cleanly without crash)
    assert len([r for r in sim if r["kind"] == "akousma"]) == 1

    # Constellation export omits logical_ids on withheld members and on path-shaped IDs,
    # while keeping normal eligible members present with safe logical_ids.
    normal_rec = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Clean eligible stop",
        audio={"asset_id": "a_clean_stop", "content_hash": "a" * 64, "duration_seconds": 2.0},
    )
    normal_rec["provenance"]["consent_status"] = "owned"
    normal_id = store.put(normal_rec)

    con = constellations.create(
        "Clean Walk",
        "Safe note",
        [
            normal_id,
            "/Users/alice/secret/encounter.wav",
            "/Users/alice/secret/withheld.wav",
            "/Users/alice/secret/missing.wav",
        ],
    )
    col = constellations.export_auditum_collection(store, con)
    auditum.validate_collection(col)
    raw_col = json.dumps(col)
    assert "/Users/alice/" not in raw_col
    assert col["members"][0]["status"] == "present"
    assert col["members"][0]["logical_ids"] == [f"urn:sfl:akousma:{normal_id}"]
    assert col["members"][1]["status"] == "withheld"
    assert "logical_ids" not in col["members"][1]
    assert col["members"][2]["status"] == "withheld"
    assert "logical_ids" not in col["members"][2]
    assert col["members"][3]["status"] == "unavailable"
    assert "logical_ids" not in col["members"][3]
    store.close()


def test_workspace_headers_enforced_on_all_constellations_and_tags_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conflicting duplicate or mismatched workspace headers across all three header families
    (X-Khipu-*, X-Telar-*, X-Centaur-*) must return 409 on GET /api/constellations and
    GET /api/tags across both standalone and mounted /library/api/* surfaces."""
    store_dir = tmp_path / "store"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_dir))
    monkeypatch.setattr(server, "_REQUEST_BOUNDARY", RequestBoundary())

    parent = FastAPI()
    parent.mount("/library", app)
    surfaces = [(app, ""), (parent, "/library")]

    # Test both workspace mode (binding configured) and standalone mode (conflicting headers still 409)
    for ws_id, ws_gen in (("ws_all_routes_001", "gen-all-1"), (None, None)):
        monkeypatch.setattr(server, "_WORKSPACE_ID", ws_id)
        monkeypatch.setattr(server, "_WORKSPACE_GENERATION", ws_gen)
        for target_app, prefix in surfaces:
            client = TestClient(target_app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
            for route in (f"{prefix}/api/constellations", f"{prefix}/api/tags"):
                # Conflicting duplicate headers across all three families
                for family in ("X-Khipu", "X-Telar", "X-Centaur"):
                    dup_ws = [
                        (f"{family}-Workspace", "ws_all_routes_001"),
                        (f"{family}-Workspace", "ws_conflict"),
                        (f"{family}-Generation", "gen-all-1"),
                        (f"{family}-Binding", server._WORKSPACE_BINDING),
                    ]
                    assert client.get(route, headers=dup_ws).status_code == 409, (ws_id, route, family)
                    dup_gen = [
                        (f"{family}-Workspace", "ws_all_routes_001"),
                        (f"{family}-Generation", "gen-all-1"),
                        (f"{family}-Generation", "gen-conflict"),
                        (f"{family}-Binding", server._WORKSPACE_BINDING),
                    ]
                    assert client.get(route, headers=dup_gen).status_code == 409, (ws_id, route, family)
                # Cross-family conflict
                cross = {
                    "X-Khipu-Workspace": "ws_all_routes_001",
                    "X-Centaur-Workspace": "ws_other",
                }
                assert client.get(route, headers=cross).status_code == 409
                if ws_id:
                    # Partial / mismatched binding in workspace mode -> 409
                    assert client.get(route, headers={"X-Khipu-Workspace": ws_id}).status_code == 409
                    # Exact valid binding -> 200
                    valid = {
                        "X-Khipu-Workspace": ws_id,
                        "X-Khipu-Generation": ws_gen,
                        "X-Khipu-Binding": server._WORKSPACE_BINDING,
                    }
                    assert client.get(route, headers=valid).status_code == 200


def test_collection_validation_allowlists_relative_paths_and_huge_durations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty/unknown raw_audio_policy and privacy_mode fail closed; relative path logical IDs
    are stripped across all member statuses; 1e308 and 10**500 durations omit duration_ms cleanly."""
    store_dir = tmp_path / "store"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_dir))
    monkeypatch.setattr(server, "_REQUEST_BOUNDARY", RequestBoundary())
    monkeypatch.setattr(server, "_WORKSPACE_ID", None)
    store = AkousmataStore(store_dir)

    # 1. Empty / unknown raw_audio_policy, privacy_mode, consent -> fail closed (withheld)
    for bad_field, bad_val in (
        ("raw_audio_policy", ""),
        ("raw_audio_policy", "unknown_policy"),
        ("raw_audio_policy", "withheld"),
        ("raw_audio_policy", "deleted"),
        ("privacy_mode", ""),
        ("privacy_mode", "unknown_mode"),
        ("privacy_mode", "private"),
        ("consent", ""),
        ("consent", ["owned"]),
        ("permission", "unknown"),
    ):
        rec = new_akousma(
            originating_app="oida",
            origin="file",
            audio={"asset_id": "a_pol", "content_hash": "1" * 64, "duration_seconds": 1.0},
            extensions={"custom": {bad_field: bad_val}},
        )
        rec["provenance"]["consent_status"] = "owned"
        assert constellations._collection_record_snapshot_eligible(rec) is False, (bad_field, bad_val)

    # 2. Relative path IDs across present, forgotten, unavailable, withheld statuses
    rel_present = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Relative present",
        audio={"asset_id": "a_rel_p", "content_hash": "2" * 64, "duration_seconds": 1.0},
    )
    rel_present["akousma_id"] = "../secret.wav"
    rel_present["provenance"]["consent_status"] = "owned"
    store.put(rel_present)

    rel_sub = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Relative subdir",
        audio={"asset_id": "a_rel_s", "content_hash": "3" * 64, "duration_seconds": 1.0},
    )
    rel_sub["akousma_id"] = "sub/id"
    rel_sub["provenance"]["consent_status"] = "owned"
    store.put(rel_sub)

    rel_forgotten = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Relative forgotten",
        audio={"asset_id": "a_rel_f", "content_hash": "4" * 64, "duration_seconds": 1.0},
    )
    rel_forgotten["akousma_id"] = "./clip.wav"
    rel_forgotten["provenance"]["consent_status"] = "owned"
    store.put(rel_forgotten)
    store.forget("./clip.wav")

    # 3. Overflowing duration_seconds: 1e308 and 10**500
    huge_float = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Huge float duration",
        audio={"asset_id": "a_huge_f", "content_hash": "5" * 64, "duration_seconds": 1e308},
    )
    huge_float["provenance"]["consent_status"] = "owned"
    id_huge_f = store.put(huge_float)

    huge_int = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Huge int duration",
        audio={"asset_id": "a_huge_i", "content_hash": "6" * 64, "duration_seconds": 10**500},
    )
    huge_int["provenance"]["consent_status"] = "owned"
    id_huge_i = store.put(huge_int)

    empty_pol = new_akousma(
        originating_app="oida",
        origin="file",
        summary="Empty raw_audio_policy",
        audio={"asset_id": "a_empty_pol", "content_hash": "7" * 64, "duration_seconds": 1.0},
        extensions={"oida": {"raw_audio_policy": ""}},
    )
    empty_pol["provenance"]["consent_status"] = "owned"
    id_empty_pol = store.put(empty_pol)

    con = constellations.create(
        "Edge Walk",
        "Validation edge cases",
        ["../secret.wav", "sub/id", "./clip.wav", "../missing.wav", id_huge_f, id_huge_i, id_empty_pol],
    )
    col = constellations.export_auditum_collection(store, con)
    auditum.validate_collection(col)

    raw_json = json.dumps(col, allow_nan=False)
    for leaked in ("../secret.wav", "sub/id", "./clip.wav", "../missing.wav"):
        assert leaked not in raw_json

    by_idx = col["members"]
    assert by_idx[0]["status"] in ("present", "withheld") and "logical_ids" not in by_idx[0]
    assert by_idx[1]["status"] in ("present", "withheld") and "logical_ids" not in by_idx[1]
    assert by_idx[2]["status"] == "forgotten" and "logical_ids" not in by_idx[2]
    assert by_idx[3]["status"] == "unavailable" and "logical_ids" not in by_idx[3]
    assert by_idx[4]["status"] == "present" and "duration_ms" not in by_idx[4]
    assert by_idx[5]["status"] in ("present", "withheld") and "duration_ms" not in by_idx[5]
    assert by_idx[6]["status"] == "withheld" and "logical_ids" not in by_idx[6]

    # Also test 10**500 AND relative path IDs directly on already-indexed present members
    real_bundle = tmp_path / "real_indexed.auditum.d"
    _, _, real_gid = auditum.init_bundle(real_bundle, subject="Verified indexed member")
    real_summary = store.put_auditum(real_bundle)
    monkeypatch.setattr(
        store,
        "canonical_auditum_for",
        lambda aid: (
            {"genesis_id": real_gid, "head_ids": list(real_summary["head_ids"])}
            if aid in {id_huge_i, "../secret.wav", "sub/id"}
            else None
        ),
    )
    col_indexed = constellations.export_auditum_collection(
        store,
        {
            "id": "con_huge_direct",
            "name": "Huge Direct",
            "note": "",
            "akousma_ids": [id_huge_i, "../secret.wav", "sub/id"],
        },
    )
    auditum.validate_collection(col_indexed)
    assert col_indexed["members"][0]["status"] == "present"
    assert "duration_ms" not in col_indexed["members"][0]
    assert col_indexed["members"][1]["status"] == "present"
    assert "logical_ids" not in col_indexed["members"][1]
    assert col_indexed["members"][2]["status"] == "present"
    assert "logical_ids" not in col_indexed["members"][2]
    assert "../secret.wav" not in json.dumps(col_indexed)
    assert "sub/id" not in json.dumps(col_indexed)
    store.close()

    # Also verify HTTP route returns 200 with valid strict JSON (no HTTP 500 on 10**500 or inf on 1e308)
    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    resp = client.get(f"/api/constellations/{con['id']}/auditum-collection")
    assert resp.status_code == 200, resp.text
    payload = resp.json()["collection"]
    auditum.validate_collection(payload)
    assert "duration_ms" not in payload["members"][4]
    assert "duration_ms" not in payload["members"][5]
