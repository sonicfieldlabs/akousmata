"""Regression tests for Akousmata 0.12.0 auditum 0.3.0 (v1.0-draft3) UI and API upgrades."""

from __future__ import annotations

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
import pytest
from fastapi.testclient import TestClient

from akousmata_app.auditum_io import (
    export_auditum,
    export_auditum_collection,
    inspect_auditum,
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
