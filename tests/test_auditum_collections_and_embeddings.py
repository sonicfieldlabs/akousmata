"""Tests for Akousmata Tier 2 constellation collections and .auditum float32 embedding kinship."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import auditum
from akousma import AkousmataStore, new_akousma
from akousmata_app import constellations, similar
from akousmata_app.server import app

_SPACE = {
    "model": "laion/larger_clap_general",
    "revision": "ada0c23a36c4e8582805bb38fec3905903f18b41",
    "preprocessing_sha256": "45c177e763967b5846c3335cde454610919ebe36de26740800d7541502ca4058",
    "dimensions": 4,
    "pooling": "projected L2",
    "metric": "cosine",
}


def _build_core_archive_with_embedding(tmp_path: Path, name: str, vec: list[float]) -> tuple[Path, str]:
    bundle = tmp_path / f"{name}.auditum.d"
    _, _, gid = auditum.init_bundle(bundle, subject=f"Third-party {name}")
    ref, _, raw = auditum.build_embedding_feature(vec, _SPACE, reidentification_risk="medium")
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

    # Also store a canonical akousma carrying a matching space embedding
    rec = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a1", "content_hash": "1" * 64, "duration_seconds": 2.0},
        listening={
            "clap": {
                "summary": "Canonical bird call",
                "payload": {"embedding": {"space": _SPACE, "vector": [0.75, 0.65, 0.0, 0.0]}},
            }
        },
    )
    aid = store.put(rec)

    results = similar.similar_auditum(store, g1, limit=10)
    by_id = {(r["kind"], r["genesis_id"] or r["akousma_id"]): r for r in results}
    assert ("auditum", g2) in by_id
    assert by_id[("auditum", g2)]["score"] > 0.99
    assert ("akousma", aid) in by_id
    assert by_id[("akousma", aid)]["score"] > 0.99
    assert ("auditum", g3) not in by_id


def test_constellation_exports_auditum_collection_with_honest_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_dir = tmp_path / "store"
    monkeypatch.setenv("AKOUSMATA_PATH", str(store_dir))
    monkeypatch.setenv("AKOUSMATA_ACCESS_TOKEN", "test-token-with-at-least-32-characters-ok")
    store = AkousmataStore(store_dir)
    rec1 = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a1", "content_hash": "2" * 64, "duration_seconds": 3.5},
    )
    rec2 = new_akousma(
        originating_app="oida",
        origin="file",
        audio={"asset_id": "a2", "content_hash": "3" * 64, "duration_seconds": 1.2},
    )
    id1 = store.put(rec1)
    id2 = store.put(rec2)
    con = constellations.create("Morning Walk", "Two memories, one later forgotten", [id1, id2])

    # Forget second member from store
    store.forget(id2)
    store.close()

    client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    resp = client.get(
        f"/api/constellations/{con['id']}/auditum-collection",
        headers={"Authorization": "Bearer test-token-with-at-least-32-characters-ok"},
    )
    assert resp.status_code == 200, resp.text
    col = resp.json()["collection"]
    auditum.validate_collection(col)
    assert col["collection_kind"] == "constellation"
    assert col["missing_member_policy"] == "surface_absence"
    assert len(col["members"]) == 2
    assert col["members"][0]["status"] == "present"
    assert col["members"][0]["duration_ms"] == 3500.0
    assert col["members"][1]["status"] == "forgotten"
    assert "absence_reason" in col["members"][1]
