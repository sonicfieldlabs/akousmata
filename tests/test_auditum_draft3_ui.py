"""Regression tests for Akousmata 0.12.0 auditum 0.3.0 (v1.0-draft3) UI and API upgrades."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import wave
from pathlib import Path
from unittest.mock import patch

import akousma
import auditum
from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID, validate_auditum_akousma_profile
import pytest
from fastapi.testclient import TestClient

from akousmata_app.auditum_io import (
    archive_export_eligible,
    export_auditum,
    export_auditum_collection,
    import_auditum,
    inspect_auditum,
    resolve_auditum_media,
)
from akousmata_app.paths import open_store
from akousmata_app.spectral_store import SpectralStore

REPO_ROOT = Path(__file__).resolve().parents[1]

_SPACE = {
    "model": "laion/larger_clap_general",
    "revision": "ada0c23a36c4e8582805bb38fec3905903f18b41",
    "preprocessing_sha256": "45c177e763967b5846c3335cde454610919ebe36de26740800d7541502ca4058",
    "dimensions": 4,
    "pooling": "projected L2",
    "metric": "cosine",
}


def _make_wav_bytes(num_frames: int = 800, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes((i % 251) for i in range(num_frames * 2)))
    return buf.getvalue()


def test_inspect_root_path_aware_media_url_and_invalid_root_rejected(tmp_path: Path) -> None:
    wav = _make_wav_bytes()
    wav_sha = hashlib.sha256(wav).hexdigest()
    with patch.dict(os.environ, {"AKOUSMATA_PATH": str(tmp_path), "AKOUSMATA_WATCHER": "0"}):
        with open_store(tmp_path) as store:
            uri = store.put_audio(wav, ext="wav")
            rec = akousma.new_akousma(
                audio={
                    "asset_id": "rp_audio",
                    "uri": uri,
                    "content_hash": f"sha256:{wav_sha}",
                    "duration_seconds": 0.05,
                    "sample_rate": 16000,
                    "channels": 1,
                },
                originating_app="oida",
                summary="Root path playback check",
            )
            rec["provenance"]["consent_status"] = "owned"
            store.put(rec)
            exported = export_auditum(store, rec["akousma_id"], projection="full", include_audio=True)
            gid = exported["genesis_id"]
            store.put_auditum(exported["archive_bytes"])

            standalone = inspect_auditum(store, gid)
            assert standalone is not None
            assert standalone["media"][0]["playable"] is True
            assert standalone["media"][0]["media_url"] == f"/api/auditum/{gid}/media/m0"

            mounted = inspect_auditum(store, gid, root_path="/akousmata/")
            assert mounted is not None
            assert mounted["media"][0]["media_url"] == f"/akousmata/api/auditum/{gid}/media/m0"

            with pytest.raises(ValueError, match="Invalid root_path"):
                inspect_auditum(store, gid, root_path="/../escape")

        from akousmata_app.server import app

        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000), root_path="/akousmata")
        resp = client.get(f"/api/auditum/{gid}")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["media"][0]["media_url"] == f"/akousmata/api/auditum/{gid}/media/m0"


def test_inspect_topological_order_rich_metadata_and_sanitized_ext(tmp_path: Path) -> None:
    same_ts = "2026-08-01T12:00:00Z"
    bundle = tmp_path / "topo.auditum.d"
    _, _, gid = auditum.init_bundle(
        bundle,
        subject="Topological DAG test",
        created_at=same_ts,
        ext={
            "org.example.public/1": {
                "tag": "harbor",
                "private_note": "MUST_NOT_LEAK_PRIVATE",
                "location": {"lat": 6.2, "lon": -75.5},
                "transcript": "MUST_NOT_LEAK_TRANSCRIPT",
                "nested": {"ok": 42, "secret_token": "MUST_NOT_LEAK_TOKEN"},
            },
            "org.sonicfieldlabs.akousma/1": {
                "profile": "org.sonicfieldlabs.akousma/1",
                "akousma_id": "akm_test_ext_filter",
                "schema_version": "1.6.0",
                "provenance": {"source_type": "recorded", "origin": "file", "originating_app": "oida"},
                "lineage": {"parent_akousma_ids": []},
                "extra_top_level": {"should_hide": "MUST_NOT_LEAK_EXTRA"},
            },
        },
    )
    emb_ref, _, emb_raw = auditum.build_embedding_feature(
        [0.6, 0.8, 0.0, 0.0],
        _SPACE,
        reidentification_risk="low",
    )
    emb_ref["representation_class"] = "embedding"
    emb_ref["reconstructability"] = "non_invertible_summary"

    # Build a 3-layer chain all sharing the exact same created_at timestamp
    mid_id, _ = auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "oida:clap"},
            "time_basis": "unanchored",
            "mode_frame": {
                "family": "signal_material_machine",
                "mode_id": "signal-inspection",
                "role": "primary",
            },
            "tiers": [
                {
                    "name": "clap",
                    "category": "signal_measurement",
                    "submode": "embedding",
                    "feature_ref_sha256": emb_ref["sha256"],
                    "events": [{"label": "broadband rain", "basis": "measured"}],
                }
            ],
            "feature_refs": [emb_ref],
        },
        parent_ids=[gid],
        created_at=same_ts,
        features=[(emb_raw, "f32", "application/octet-stream")],
    )
    leaf_id, _ = auditum.append_layer(
        bundle,
        {
            "kind": "derivation",
            "operation": "text_to_audio_generation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [gid],
            "actor": {"type": "model", "id": "germ"},
        },
        parent_ids=[mid_id],
        created_at=same_ts,
    )
    packed = tmp_path / "topo.auditum"
    auditum.pack(bundle, packed)

    with SpectralStore(tmp_path / "store") as store:
        store.put_auditum(packed)
        inspected = inspect_auditum(store, gid)
        assert inspected is not None
        assert "Topological DAG test" in inspected["markdown"]

        layer_ids = [layer["layer_id"] for layer in inspected["layers"]]
        assert layer_ids == [gid, mid_id, leaf_id]
        # Verify parents always precede children
        pos = {lid: i for i, lid in enumerate(layer_ids)}
        for layer in inspected["layers"]:
            for pid in layer["parent_ids"]:
                if pid in pos:
                    assert pos[pid] < pos[layer["layer_id"]]

        obs_view = inspected["layers"][1]
        assert obs_view["mode_frame"] == {
            "family": "signal_material_machine",
            "mode_id": "signal-inspection",
            "role": "primary",
        }
        assert obs_view["tiers"][0]["category"] == "signal_measurement"
        assert obs_view["tiers"][0]["submode"] == "embedding"
        assert obs_view["tiers"][0]["events"] == [{"label": "broadband rain", "basis": "measured"}]
        assert obs_view["feature_refs"][0]["representation_class"] == "embedding"
        assert obs_view["feature_refs"][0]["reconstructability"] == "non_invertible_summary"
        assert obs_view["feature_refs"][0]["effective_reconstructability"] == "non_invertible_summary"

        deriv_view = inspected["layers"][2]
        assert deriv_view["derivation"]["operation"] == "text_to_audio_generation"
        assert deriv_view["derivation"]["source_genesis_ids"] == [gid]

        blob = json.dumps(inspected["layers"])
        assert "MUST_NOT_LEAK_" not in blob
        assert inspected["layers"][0]["ext"]["org.example.public/1"] == {"tag": "harbor", "nested": {"ok": 42}}
        assert inspected["layers"][0]["ext"]["org.sonicfieldlabs.akousma/1"]["akousma_id"] == "akm_test_ext_filter"
        assert inspected["policy_status"] == "none"


def test_derivation_index_descendants_rollback_and_forgetting_cleanup(tmp_path: Path) -> None:
    src_bundle = tmp_path / "src.auditum.d"
    _, _, src_gid = auditum.init_bundle(src_bundle, subject="Field capture source", created_at="2026-08-01T10:00:00Z")
    src_packed = tmp_path / "src.auditum"
    auditum.pack(src_bundle, src_packed)

    child_bundle = tmp_path / "child.auditum.d"
    _, _, child_gid = auditum.init_bundle(child_bundle, subject="GERM variation", created_at="2026-08-01T11:00:00Z")
    auditum.append_layer(
        child_bundle,
        {
            "kind": "derivation",
            "operation": "audio_variation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [src_gid],
            "actor": {"type": "model", "id": "germ"},
        },
        parent_ids=[child_gid],
        created_at="2026-08-01T11:00:00Z",
    )
    child_packed = tmp_path / "child.auditum"
    auditum.pack(child_bundle, child_packed)

    with patch.dict(os.environ, {"AKOUSMATA_PATH": str(tmp_path / "store"), "AKOUSMATA_WATCHER": "0"}):
        with open_store(tmp_path / "store") as store:
            store.put_auditum(src_packed)

            # Outer transaction rollback MUST revert auditum_derivations rows
            store.conn.execute("BEGIN IMMEDIATE")
            store.put_auditum(child_packed)
            assert len(store.auditum_descendants(src_gid)) == 1
            store.conn.rollback()
            assert store.auditum_descendants(src_gid) == []

            # Re-ingest durably
            store.put_auditum(child_packed)
            descs = store.auditum_descendants(src_gid)
            assert len(descs) == 1
            assert descs[0]["genesis_id"] == child_gid
            assert descs[0]["operation"] == "audio_variation"
            assert descs[0]["actor_id"] == "germ"

            # Route & inspect both surface descendants
            from akousmata_app.server import app

            client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
            r_desc = client.get(f"/api/auditum/{src_gid}/descendants")
            assert r_desc.status_code == 200
            assert r_desc.json()["total"] == 1
            assert r_desc.json()["descendants"][0]["genesis_id"] == child_gid

            r_insp = client.get(f"/api/auditum/{src_gid}")
            assert r_insp.status_code == 200
            assert r_insp.json()["descendants"][0]["genesis_id"] == child_gid

            # Outer transaction rollback on forget_auditum preserves derivation index
            store.conn.execute("BEGIN IMMEDIATE")
            store.forget_auditum(child_gid, actor="owner", reason="rollback test")
            assert store.auditum_descendants(src_gid) == []
            store.conn.rollback()
            assert len(store.auditum_descendants(src_gid)) == 1

            # Real forget_auditum cleans derivation rows
            assert store.forget_auditum(child_gid, actor="owner", reason="withdraw") is not None
            assert store.auditum_descendants(src_gid) == []
            assert store.conn.execute("SELECT COUNT(*) FROM auditum_derivations").fetchone()[0] == 0

            # Also verify forget_with_receipt cleans derivation rows for canonical SFL source
            sfl_rec = akousma.new_akousma(audio={"asset_id": "sfl_src"}, originating_app="oida", summary="SFL source")
            sfl_rec["provenance"]["consent_status"] = "owned"
            store.put(sfl_rec)
            sfl_exp = export_auditum(store, sfl_rec["akousma_id"], projection="full", include_audio=False)
            sfl_gid = sfl_exp["genesis_id"]
            store.put_auditum(sfl_exp["archive_bytes"])

            c2_bundle = tmp_path / "c2.auditum.d"
            _, _, c2_gid = auditum.init_bundle(c2_bundle, subject="Derived from SFL")
            auditum.append_layer(
                c2_bundle,
                {
                    "kind": "derivation",
                    "operation": "continuation",
                    "reversibility": "irreversible",
                    "new_subject": True,
                    "source_genesis_ids": [sfl_gid],
                    "actor": {"type": "model", "id": "germ"},
                },
                parent_ids=[c2_gid],
            )
            c2_packed = tmp_path / "c2.auditum"
            auditum.pack(c2_bundle, c2_packed)
            store.put_auditum(c2_packed)
            assert len(store.auditum_descendants(sfl_gid)) == 1

            store.conn.execute("BEGIN IMMEDIATE")
            store.forget_with_receipt(sfl_rec["akousma_id"], actor="owner", reason="rollback sfl")
            assert store.auditum_descendants(sfl_gid) == []
            store.conn.rollback()
            assert len(store.auditum_descendants(sfl_gid)) == 1

            store.forget_with_receipt(sfl_rec["akousma_id"], actor="owner", reason="real forget sfl")
            assert store.auditum_descendants(sfl_gid) == []
            assert store.conn.execute("SELECT COUNT(*) FROM auditum_derivations").fetchone()[0] == 0


def test_auditum_collection_endpoint_fail_closed(tmp_path: Path) -> None:
    with patch.dict(os.environ, {"AKOUSMATA_PATH": str(tmp_path / "store"), "AKOUSMATA_WATCHER": "0"}):
        with open_store(tmp_path / "store") as store:
            pub_rec = akousma.new_akousma(audio={"asset_id": "pub_1"}, originating_app="oida", summary="Public rain")
            pub_rec["provenance"]["consent_status"] = "owned"
            store.put(pub_rec)

            priv_rec = akousma.new_akousma(
                audio={"asset_id": "priv_1"},
                originating_app="akousmata",
                summary="SECRET_PRIVATE_TITLE",
                extensions={"akousmata.app": {"privacy": "private"}},
            )
            store.put(priv_rec)

            fgt_rec = akousma.new_akousma(audio={"asset_id": "fgt_1"}, originating_app="oida", summary="Will forget")
            fgt_rec["provenance"]["consent_status"] = "owned"
            store.put(fgt_rec)
            store.forget_with_receipt(fgt_rec["akousma_id"], actor="owner", reason="remove")

            ext_bundle = tmp_path / "ext.auditum.d"
            _, _, ext_gid = auditum.init_bundle(ext_bundle, subject="External encounter")
            ext_packed = tmp_path / "ext.auditum"
            auditum.pack(ext_bundle, ext_packed)
            store.put_auditum(ext_packed)

            col = export_auditum_collection(
                store,
                title="Mixed collection",
                akousma_ids=[pub_rec["akousma_id"], priv_rec["akousma_id"], fgt_rec["akousma_id"]],
                genesis_ids=[ext_gid],
            )
            auditum.validate_collection(col)
            by_status = [m["status"] for m in col["members"]]
            assert by_status == ["present", "withheld", "forgotten", "present"]
            serialized = json.dumps(col)
            assert "SECRET_PRIVATE_TITLE" not in serialized
            assert priv_rec["akousma_id"] not in serialized

        from akousmata_app.server import app

        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
        resp = client.post(
            "/api/auditum/collection",
            json={
                "title": "API collection",
                "collection_kind": "constellation",
                "akousma_ids": [pub_rec["akousma_id"], priv_rec["akousma_id"]],
                "genesis_ids": [ext_gid],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()["collection"]
        auditum.validate_collection(body)
        assert [m["status"] for m in body["members"]] == ["present", "withheld", "present"]


def test_static_auditum_ui_hygiene_and_syntax() -> None:
    html = (REPO_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js = (REPO_ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert 'data-tab="auditum"' in html
    assert 'id="aud-dropzone"' in html
    assert 'id="aud-export-col"' in html

    # Syntax-check app.js with Node
    subprocess.run(["node", "--check", str(REPO_ROOT / "static" / "app.js")], check=True)

    # Confirm ZERO innerHTML introduced inside the Auditum section or export helper
    auditum_section = js.split("/* ── auditum (.auditum v1.0-draft3 archives)", 1)[1].split("/* ── settings", 1)[0]
    assert "innerHTML" not in auditum_section
    assert "outerHTML" not in auditum_section
    assert "document.write" not in auditum_section
    assert "safeMediaUrl(" in auditum_section
    assert 'projSel.value = "redacted";' in js
    assert js.count("innerHTML") == 4


def test_derivation_backfill_commits_cleanly_and_persists_forget(tmp_path: Path) -> None:
    """Finding 1: backfill must not leave conn.in_transaction=True and swallow forget_auditum()."""
    store_dir = tmp_path / "store"
    src_bundle = tmp_path / "src.auditum.d"
    _, _, src_gid = auditum.init_bundle(src_bundle, subject="Backfill source")
    src_packed = tmp_path / "src.auditum"
    auditum.pack(src_bundle, src_packed)

    child_bundle = tmp_path / "child.auditum.d"
    _, _, child_gid = auditum.init_bundle(child_bundle, subject="Backfill child")
    auditum.append_layer(
        child_bundle,
        {
            "kind": "derivation",
            "operation": "audio_variation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [src_gid],
            "actor": {"type": "model", "id": "germ"},
        },
        parent_ids=[child_gid],
    )
    child_packed = tmp_path / "child.auditum"
    auditum.pack(child_bundle, child_packed)

    # Create pre-existing archive store without auditum_derivations table
    with akousma.AkousmataStore(store_dir) as raw_store:
        raw_store.put_auditum(src_packed)
        raw_store.put_auditum(child_packed)

    # Reopen via SpectralStore (triggers creation + backfill), ensure no dangling transaction
    with SpectralStore(store_dir) as store:
        assert not store.conn.in_transaction
        assert len(store.auditum_descendants(src_gid)) == 1
        receipt = store.forget_auditum(child_gid, actor="owner", reason="post-backfill forget")
        assert receipt is not None
        assert not store.conn.in_transaction
        assert store.auditum_descendants(src_gid) == []

    # Reopen a fresh SQLite handle and confirm BOTH backfill and forget persisted
    with SpectralStore(store_dir) as reopened:
        assert not reopened.conn.in_transaction
        assert reopened.get_auditum(child_gid) is None
        assert reopened.forgotten(child_gid) is not None
        assert reopened.auditum_descendants(src_gid) == []
        assert reopened.conn.execute("SELECT COUNT(*) FROM auditum_derivations").fetchone()[0] == 0


def test_collection_policy_consistency_and_no_forgotten_logical_ids(tmp_path: Path) -> None:
    """Finding 2: indexing must not flip withheld->present and forgotten placeholders omit logical_ids."""
    store_dir = tmp_path / "store"
    cov_sha = hashlib.sha256(b"col-covenant-source").hexdigest()
    with patch.dict(os.environ, {"AKOUSMATA_PATH": str(store_dir), "AKOUSMATA_WATCHER": "0"}):
        with open_store(store_dir) as store:
            cov_rec = akousma.new_akousma(
                audio={"asset_id": "cov_1"},
                originating_app="oida",
                summary="Governed record",
                covenant=akousma.covenant("col-cov/1", sha256_hex=cov_sha),
            )
            cov_rec["provenance"]["consent_status"] = "owned"
            store.put(cov_rec)

            fgt_rec = akousma.new_akousma(audio={"asset_id": "fgt_lid"}, originating_app="oida", summary="Secret forgotten")
            fgt_rec["provenance"]["consent_status"] = "owned"
            store.put(fgt_rec)
            fgt_id = fgt_rec["akousma_id"]
            store.forget_with_receipt(fgt_id, actor="owner", reason="erase")

            # Before indexing: unverified external policy_ref -> withheld; forgotten -> no logical_ids
            before = export_auditum_collection(
                store,
                title="Before index",
                akousma_ids=[cov_rec["akousma_id"], fgt_id],
            )
            assert [m["status"] for m in before["members"]] == ["withheld", "forgotten"]
            assert "logical_ids" not in before["members"][1]
            assert fgt_id not in json.dumps(before)

            # Index the governed archive locally (full local snapshot)
            exp = export_auditum(store, cov_rec["akousma_id"], projection="full", include_audio=False)
            cov_gid = exp["genesis_id"]
            store.put_auditum(exp["archive_bytes"])

            # After indexing: MUST remain withheld unless matching policy or explicit opt-in supplied
            after = export_auditum_collection(
                store,
                title="After index",
                akousma_ids=[cov_rec["akousma_id"], fgt_id],
                genesis_ids=[cov_gid],
            )
            assert [m["status"] for m in after["members"]] == ["withheld", "forgotten", "withheld"]
            assert "logical_ids" not in after["members"][1]
            assert fgt_id not in json.dumps(after)

            # With matching policy, export flips cleanly to present
            allow_policy = auditum.validate_policy({
                "schema": auditum.POLICY_SCHEMA,
                "policy_id": "col-cov/1",
                "source_document_sha256": cov_sha,
                "constraints": {},
            })
            with_pol = export_auditum_collection(
                store,
                title="With policy",
                akousma_ids=[cov_rec["akousma_id"]],
                policies=[allow_policy],
            )
            assert [m["status"] for m in with_pol["members"]] == ["present"]

            # Explicit opt-in also allows unverified external policy_ref
            opted_in = export_auditum_collection(
                store,
                title="Opted in",
                akousma_ids=[cov_rec["akousma_id"]],
                allow_unverified_external_policy=True,
            )
            assert [m["status"] for m in opted_in["members"]] == ["present"]


def test_descendants_hide_private_and_unverified_policy_children(tmp_path: Path) -> None:
    """Finding 3: private-linked and unverified-policy children must not leak in descendants/inspect."""
    store_dir = tmp_path / "store"
    src_bundle = tmp_path / "src.auditum.d"
    _, _, src_gid = auditum.init_bundle(src_bundle, subject="Public source")
    src_packed = tmp_path / "src.auditum"
    auditum.pack(src_bundle, src_packed)

    # Public child
    pub_bundle = tmp_path / "pub_child.auditum.d"
    _, _, pub_gid = auditum.init_bundle(pub_bundle, subject="Public derived child")
    auditum.append_layer(
        pub_bundle,
        {
            "kind": "derivation",
            "operation": "audio_variation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [src_gid],
            "actor": {"type": "model", "id": "germ-public"},
        },
        parent_ids=[pub_gid],
    )
    pub_packed = tmp_path / "pub_child.auditum"
    auditum.pack(pub_bundle, pub_packed)

    # Private-linked child (must NEVER leak subject or actor!)
    priv_bundle = tmp_path / "priv_child.auditum.d"
    _, _, priv_gid = auditum.init_bundle(
        priv_bundle,
        subject="SECRET_CHILD_SUBJECT",
        logical_ids=["urn:sfl:akousma:akm_priv_child"],
    )
    auditum.append_layer(
        priv_bundle,
        {
            "kind": "derivation",
            "operation": "audio_variation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [src_gid],
            "actor": {"type": "model", "id": "SECRET_CHILD_ACTOR"},
        },
        parent_ids=[priv_gid],
    )
    priv_packed = tmp_path / "priv_child.auditum"
    auditum.pack(priv_bundle, priv_packed)

    # Unverified policy_ref child
    pol_bundle = tmp_path / "pol_child.auditum.d"
    _, _, pol_gid = auditum.init_bundle(pol_bundle, subject="POLICY_GATED_CHILD")
    auditum.append_layer(
        pol_bundle,
        {
            "kind": "governance",
            "subtype": "policy_ref",
            "authority": "hidden-policy/1",
            "policy_id": "hidden-policy/1",
            "policy_sha256": hashlib.sha256(b"hidden-policy").hexdigest(),
            "content_included": False,
        },
        parent_ids=[pol_gid],
    )
    auditum.append_layer(
        pol_bundle,
        {
            "kind": "derivation",
            "operation": "continuation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [src_gid],
            "actor": {"type": "model", "id": "germ-policy"},
        },
        parent_ids=[pol_gid],
    )
    pol_packed = tmp_path / "pol_child.auditum"
    auditum.pack(pol_bundle, pol_packed)

    with patch.dict(os.environ, {"AKOUSMATA_PATH": str(store_dir), "AKOUSMATA_WATCHER": "0"}):
        with open_store(store_dir) as store:
            priv_rec = akousma.new_akousma(
                audio={"asset_id": "priv_child_a"},
                originating_app="akousmata",
                summary="Private linked child",
                extensions={"akousmata.app": {"privacy": "private"}},
            )
            priv_rec["akousma_id"] = "akm_priv_child"
            store.put(priv_rec)

            store.put_auditum(src_packed)
            store.put_auditum(pub_packed)
            store.put_auditum(priv_packed)
            store.put_auditum(pol_packed)

            descs = store.auditum_descendants(src_gid)
            assert [d["genesis_id"] for d in descs] == [pub_gid]
            serialized = json.dumps(inspect_auditum(store, src_gid))
            assert "SECRET_CHILD_SUBJECT" not in serialized
            assert "SECRET_CHILD_ACTOR" not in serialized
            assert "POLICY_GATED_CHILD" not in serialized

            policies = [auditum.validate_policy({
                "schema": auditum.POLICY_SCHEMA,
                "policy_id": "hidden-policy/1",
                "source_document_sha256": hashlib.sha256(b"hidden-policy").hexdigest(),
                "constraints": {},
            })]
            with patch.object(store, "verified_auditum", wraps=store.verified_auditum) as verify:
                # Auditum rejects supplied policies with no matching reference.
                children = store.auditum_descendants(src_gid, policies=policies)
                assert [d["genesis_id"] for d in children] == [pol_gid]
                assert children[0]["policy_status"] == "conformant"
                assert {call.args[0] for call in verify.call_args_list} == {pub_gid, priv_gid, pol_gid}
                assert all(call.kwargs["policies"] == policies for call in verify.call_args_list)
            assert [d["genesis_id"] for d in store.auditum_descendants(src_gid)] == [pub_gid]

        from akousmata_app.server import app

        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
        r = client.get(f"/api/auditum/{src_gid}/descendants")
        assert r.status_code == 200
        assert [d["genesis_id"] for d in r.json()["descendants"]] == [pub_gid]
        assert "SECRET_CHILD_" not in r.text
        assert "POLICY_GATED_CHILD" not in r.text


def test_inspect_filters_tier_events_feature_refs_and_derivation_params(tmp_path: Path) -> None:
    """Finding 4: strict allowlist + credential/unsafe/inline-audio/private filtering."""
    from akousmata_app.auditum_io import _sanitize_tier_events

    secret_key = "sk-" + "1234567890" + "abcdef123456"
    inline_wav = "data:audio/wav;base64,UklGRgAAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQ=="

    # Direct unit test of _sanitize_tier_events for malformed / withheld / extra fields
    sanitized_ev = _sanitize_tier_events([
        {"label": "clean rain", "basis": "measured", "value": 42.5, "value_status": "known", "extra_secret": "DROP_ME"},
        {"label": "masked value", "basis": "measured", "value": "MUST_SUPPRESS_NOT_KNOWN", "value_status": "withheld"},
        {"label": secret_key, "basis": "measured", "value": inline_wav, "value_status": "known"},
    ])
    assert sanitized_ev[0] == {"label": "clean rain", "basis": "measured", "value": 42.5, "value_status": "known"}
    assert "value" not in sanitized_ev[1]
    assert "label" not in sanitized_ev[2] and "value" not in sanitized_ev[2]

    emb_ref, _, emb_raw = auditum.build_embedding_feature(
        [0.4, 0.3, 0.2, 0.1],
        _SPACE,
        reidentification_risk="low",
    )
    emb_ref["representation_class"] = "embedding"
    emb_ref["reconstructability"] = "non_invertible_summary"

    bundle = tmp_path / "filt.auditum.d"
    _, _, gid = auditum.init_bundle(bundle, subject="Filter test")
    auditum.append_layer(
        bundle,
        {
            "kind": "observation",
            "listener": {"type": "model", "id": "oida"},
            "time_basis": "unanchored",
            "tiers": [
                {
                    "name": "safe_tier",
                    "category": "signal_measurement",
                    "events": [
                        {
                            "label": "clean rain",
                            "basis": "measured",
                            "value": 42.5,
                            "value_status": "known",
                        },
                        {
                            "label": secret_key,
                            "basis": "measured",
                            "value": inline_wav,
                            "value_status": "known",
                        },
                    ],
                }
            ],
            "feature_refs": [emb_ref],
        },
        parent_ids=[gid],
        features=[(emb_raw, "f32", "application/octet-stream")],
    )
    auditum.append_layer(
        bundle,
        {
            "kind": "derivation",
            "operation": "audio_variation",
            "reversibility": "irreversible",
            "new_subject": True,
            "source_genesis_ids": [gid],
            "parameters": {
                "steps": 24,
                "seed": 7,
                "api_key": secret_key,
                "prompt": "MUST_HIDE_PROMPT",
                "bad_audio": inline_wav,
                "note": "MUST_HIDE_NOTE",
            },
        },
        parent_ids=[gid],
    )
    packed = tmp_path / "filt.auditum"
    auditum.pack(bundle, packed)

    with SpectralStore(tmp_path / "store") as store:
        store.put_auditum(packed)
        inspected = inspect_auditum(store, gid)
        assert inspected is not None
        dump = json.dumps(inspected["layers"])
        assert secret_key not in dump
        assert "MUST_HIDE_PROMPT" not in dump
        assert "MUST_HIDE_NOTE" not in dump
        assert "data:audio/wav" not in dump

        obs_layer = next(layer for layer in inspected["layers"] if layer["kind"] == "observation")
        deriv_layer = next(layer for layer in inspected["layers"] if layer["kind"] == "derivation")
        events = obs_layer["tiers"][0]["events"]
        assert events[0]["label"] == "clean rain"
        assert events[0]["value"] == 42.5
        assert "label" not in events[1] and "value" not in events[1]
        assert deriv_layer["derivation"]["parameters"] == {"steps": 24, "seed": 7}


def test_export_and_inspect_forward_policies_report_conformant(tmp_path: Path) -> None:
    """Finding 5: export_auditum() and inspect_auditum() forward supplied policies into summaries."""
    store_dir = tmp_path / "store"
    cov_sha = hashlib.sha256(b"forward-policy-source").hexdigest()
    allow_policy = auditum.validate_policy({
        "schema": auditum.POLICY_SCHEMA,
        "policy_id": "forward-policy/1",
        "source_document_sha256": cov_sha,
        "constraints": {"listening_modes": {"allow": ["voice-speech"]}},
    })
    with patch.dict(os.environ, {"AKOUSMATA_PATH": str(store_dir), "AKOUSMATA_WATCHER": "0"}):
        with open_store(store_dir) as store:
            rec = akousma.new_akousma(
                audio={"asset_id": "fp_1"},
                originating_app="oida",
                summary="Policy forward check",
                listening={"oida.mode": {"summary": "mode", "payload": {"listening_mode": "voice-speech"}}},
                covenant=akousma.covenant("forward-policy/1", sha256_hex=cov_sha),
            )
            rec["provenance"]["consent_status"] = "owned"
            store.put(rec)
            exported = export_auditum(
                store,
                rec["akousma_id"],
                projection="absent",
                include_audio=False,
                policies=[allow_policy],
            )
            assert exported["summary"]["policy_status"] == "conformant"

            gid = exported["genesis_id"]
            indexed = store.put_auditum(exported["archive_bytes"])
            assert indexed["policy_status"] == "unverified_external_policy"
            ok, _, ctx = archive_export_eligible(store, gid, policies=[allow_policy])
            assert ok and ctx["summary"]["policy_status"] == "conformant"
            with patch.object(store, "auditum_descendants", wraps=store.auditum_descendants) as descendants:
                inspected = inspect_auditum(store, gid, policies=[allow_policy])
                assert descendants.call_args.kwargs["policies"] == [allow_policy]
            assert inspected is not None
            assert inspected["policy_status"] == "conformant"
            assert inspected["policy_conformance"]["policy_count"] == 1
            assert inspected["policy_conformance"]["violations"] == []
            assert inspected["summary"]["policy_status"] == "conformant"
            assert inspected["summary"]["policy_violations"] == []
            assert store.get_auditum(gid) == indexed
            with patch.object(store, "verified_auditum", wraps=store.verified_auditum) as verify:
                result = import_auditum(store, exported["archive_bytes"], policies=[allow_policy])
                verify.assert_called_once_with(gid, policies=[allow_policy])
                assert result["summary"]["policy_status"] == "conformant"
            unchecked = inspect_auditum(store, gid, policies=[])
            assert unchecked["summary"]["policy_status"] == unchecked["policy_status"] == "unverified_external_policy"

            denied = auditum.validate_policy({
                **allow_policy,
                "constraints": {"listening_modes": {"deny": ["voice-speech"]}},
            })
            assert archive_export_eligible(store, gid, policies=[denied]) == (False, "withheld", None)
            with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
                inspect_auditum(store, gid, policies=[denied])
            with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
                resolve_auditum_media(store, gid, "m0", policies=[denied])
            with pytest.raises(ValueError, match="AUDITUM_E_POLICY_VIOLATION"):
                export_auditum(store, rec["akousma_id"], projection="absent", include_audio=False, policies=[denied])


def test_nested_sfl_visibility_excludes_descendants_from_inspection_and_routes(tmp_path: Path) -> None:
    ns = AUDITUM_AKOUSMA_PROFILE_ID
    store_dir = tmp_path / "store"
    source = tmp_path / "source.auditum.d"
    _, _, gid = auditum.init_bundle(source, subject="Public original")
    restricted = [
        {"listening_account": {"visibility": "private"}},
        {"rights": {"consent_status": "restricted"}},
        {"record": {"visibility": "private"}},
        {"policy": {"visibility": "restricted"}},
        {"policy": {"covenant": {"rules_applied": ["do_not_reveal:listener"]}}},
        {"record": {"covenant": {"prose": "Withheld covenant"}}},
        {"overlays": [{"payload": {"private": True}}]},
        {"overlay": {"payload": {"audience": "owner_local"}}},
        {"overlay": {"private_overlay": True}},
        {"overlay": {"payload": {"key": "visibility", "value": "private"}}},
        {"overlay": {"payload": {"key": "consent_status", "value": "restricted"}}},
        {"overlay": {"payload": {"namespace": "private.note", "value": "withheld"}}},
    ]
    with patch.dict(os.environ, {"AKOUSMATA_PATH": str(store_dir), "AKOUSMATA_WATCHER": "0"}):
        with open_store(store_dir) as store:
            store.put_auditum(source)
            hidden_ids = []
            for i, payload in enumerate([*restricted, {"record": {"visibility": "public"}}]):
                public = i == len(restricted)
                marker = "visible" if public else "withheld-child"
                profile = {
                    "profile": ns,
                    "akousma_id": f"akm_derived_{i}",
                    "schema_version": "1.6.0",
                    "provenance": {
                        "source_type": "recorded", "origin": "file", "originating_app": "oida",
                        "consent_status": "owned",
                    },
                    "lineage": {"parent_akousma_ids": []},
                    "extensions": {"akousma": {ns: payload}},
                }
                overlay = payload.get("overlay")
                if overlay:
                    profile.pop("extensions")  # Restriction exists only on a later layer.
                assert validate_auditum_akousma_profile(profile) == []
                bundle = tmp_path / f"child-{i}.auditum.d"
                _, _, child = auditum.init_bundle(bundle, subject=f"{marker} subject {i}", ext={ns: profile})
                parent = child
                if overlay:
                    parent, _ = auditum.append_layer(bundle, {
                        "kind": "annotation",
                        "annotation_type": "curatorial",
                        "target_layer_ids": [child],
                        "actor": {"type": "human", "id": "curator"},
                        "ext": {ns: {"overlay_kind": "annotation", "overlay_id": str(i), **overlay}},
                    }, parent_ids=[child])
                auditum.append_layer(bundle, {
                    "kind": "derivation", "operation": "audio_variation",
                    "reversibility": "irreversible", "new_subject": True,
                    "source_genesis_ids": [gid], "actor": {"type": "model", "id": f"{marker}-actor-{i}"},
                }, parent_ids=[parent])
                assert store.put_auditum(bundle)["is_sfl_akousma"]
                if public:
                    visible_id = child
                else:
                    hidden_ids.append(child)
                    assert archive_export_eligible(store, child) == (False, "withheld", None)
                    assert inspect_auditum(store, child) is None

            detail = inspect_auditum(store, gid, allow_unverified_external_policy=True)
            assert [d["genesis_id"] for d in detail["descendants"]] == [visible_id]
            assert "withheld-child" not in json.dumps(detail)
            assert not any(child in json.dumps(detail) for child in hidden_ids)

        from akousmata_app.server import app

        client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
        for suffix in ("/descendants", ""):
            response = client.get(f"/api/auditum/{gid}{suffix}")
            assert response.status_code == 200
            assert [d["genesis_id"] for d in response.json()["descendants"]] == [visible_id]
            if suffix:
                assert response.json()["total"] == 1
            assert "withheld-child" not in response.text
            assert not any(child in response.text for child in hidden_ids)

        # A later local overlay can restrict the one remaining public child.
        with open_store(store_dir) as store:
            local = akousma.new_akousma(audio={"asset_id": "visible"}, originating_app="oida", summary="Visible")
            local["akousma_id"] = profile["akousma_id"]
            local["provenance"]["consent_status"] = "owned"
            store.put(local)
            assert len(store.auditum_descendants(gid)) == 1
            store.append_overlay(local["akousma_id"], kind="annotation", payload={
                "akousmata_curation": {"annotations_patch": {"listening_account": {"visibility": "private"}}},
            })
            assert store.auditum_descendants(gid) == []
            assert inspect_auditum(store, gid)["descendants"] == []
        assert client.get(f"/api/auditum/{gid}/descendants").json()["total"] == 0


def test_inspect_filters_untrusted_text_across_the_complete_response(tmp_path: Path) -> None:
    local = str(tmp_path / "withheld-take.wav")
    encoded = base64.b64encode(_make_wav_bytes(20)).decode()
    markers = [
        local, "data:audio/wav;base64," + encoded, encoded, "Bearer short-example",
        "sk-" + "example-only", "user:example@host.invalid", "password=example",
        "token=example", "secret=example", "api_key=example",
        "Authorization: Basic " + base64.b64encode(b"user:example").decode(),
        "Authorization: " + hashlib.sha256(b"example").hexdigest(),
        "https://example.org/withheld", "file:" + local,
    ]
    bundle = tmp_path / "filtered.auditum.d"
    _, _, gid = auditum.init_bundle(bundle, subject="Take " + local)
    auditum.append_layer(bundle, {
        "kind": "observation",
        "listener": {"type": "model", "id": "test"},
        "time_basis": "unanchored",
        "summary": "Preview " + markers[1] + " " + markers[3],
        "tiers": [{
            "name": "measurements",
            "category": "signal_measurement",
            "events": [
                {"label": value, "basis": "measured", "value_status": "known", "value": value}
                for value in markers
            ] + [{"label": "clean", "basis": "measured", "value": "rain"}],
        }],
    }, parent_ids=[gid])
    auditum.append_layer(bundle, {
        "kind": "derivation", "operation": "audio_variation", "reversibility": "irreversible",
        "new_subject": True, "source_genesis_ids": [gid],
        "parameters": {
            "steps": 12, "seed": {"nested": markers}, local: "also withheld",
            "custom": [{"unreviewed": "arbitrary parameter", "values": markers}],
            "guidance_scale": markers[3],
        },
    }, parent_ids=[gid])
    with SpectralStore(tmp_path / "store") as store:
        indexed = store.put_auditum(bundle)
        assert local in indexed["subject"]
        detail = inspect_auditum(store, gid)
        assert store.get_auditum(gid) == indexed
        serialized = json.dumps(detail)
        assert not any(value in serialized for value in markers)
        assert "withheld-take" not in serialized and "arbitrary parameter" not in serialized
        assert "archive_path" not in detail["summary"]
        assert detail["summary"]["genesis_id"] == gid
        assert detail["markdown"] == "[Preview redacted]"
        obs = next(layer for layer in detail["layers"] if layer["kind"] == "observation")
        events = obs["tiers"][0]["events"]
        assert all("value" not in e and "label" not in e for e in events[:-1])
        assert events[-1] == {"label": "clean", "basis": "measured", "value": "rain"}
        deriv = next(layer["derivation"] for layer in detail["layers"] if layer["kind"] == "derivation")
        assert deriv["parameters"] == {"steps": 12}


@pytest.mark.parametrize("kind", ["path", "credentials", "audio"])
def test_inspect_redacts_subject_and_markdown_independently(tmp_path: Path, kind: str) -> None:
    value = {
        "path": str(tmp_path / "unlisted.wav"),
        "credentials": "token=unlisted",
        "audio": "data:audio/wav;base64," + base64.b64encode(_make_wav_bytes(12)).decode(),
    }[kind]
    bundle = tmp_path / "prose.auditum.d"
    _, _, gid = auditum.init_bundle(bundle, subject=value)
    with SpectralStore(tmp_path / "store") as store:
        store.put_auditum(bundle)
        detail = inspect_auditum(store, gid)
        assert detail["summary"]["subject"] == "[redacted]"
        assert "subject" not in detail["layers"][0]
        assert detail["markdown"] == "[Preview redacted]"
        assert value not in json.dumps(detail)
