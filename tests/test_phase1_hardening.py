"""Regression tests for Akousmata read-lock elimination, audio containment, watcher, SSE, bundles, and acoustic WAL."""
from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import akousma
import pytest
from fastapi.testclient import TestClient

from akousmata_app import bundles, records, relation_index, server, watcher, wiki
from akousmata_app.acoustic.index import Index as AcousticIndex
from akousmata_app.paths import open_store


def _make_record(asset_id: str = "a1", *, uri: str | None = None, content_hash: str | None = None, created_at: str | None = None, location: dict | None = None) -> dict:
    audio = {"asset_id": asset_id}
    if uri is not None:
        audio["uri"] = uri
    if content_hash is not None:
        audio["content_hash"] = content_hash
    rec = akousma.new_akousma(audio=audio, originating_app="akousmata-test", location=location)
    if created_at is not None:
        rec["created_at"] = created_at
    return rec


def test_open_store_and_relation_page_take_no_write_lock_once_initialized(tmp_path):
    store = open_store(tmp_path)
    rec = _make_record("r1")
    store.put(rec)
    store.close()

    # Hold an exclusive SQLite write lock from another connection.
    locker = sqlite3.connect(tmp_path / "index.sqlite", isolation_level=None)
    locker.execute("BEGIN IMMEDIATE")
    try:
        reader = open_store(tmp_path)
        try:
            assert reader.get(rec["akousma_id"]) is not None
            page = relation_index.page(reader, rec["akousma_id"])
            assert page["contract"] == "akousmata/relation-index/v1"
            assert records.list_records(reader, limit=10)
        finally:
            reader.close()
    finally:
        locker.execute("ROLLBACK")
        locker.close()


def test_http_audio_endpoint_restricts_to_store_objects_and_skips_rehash(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path))
    outside = tmp_path / "secret.wav"
    outside.write_bytes(b"RIFFoutside-secret")

    store = open_store(tmp_path)
    try:
        ext_rec = _make_record("ext", uri=outside.as_uri())
        store.put(ext_rec)
        raw_audio = b"RIFFin-store-bytes"
        uri = store.put_audio(raw_audio, ext="wav")
        digest = hashlib.sha256(raw_audio).hexdigest()
        in_rec = _make_record("in", uri=uri, content_hash=f"sha256:{digest}")
        store.put(in_rec)
    finally:
        store.close()

    client = TestClient(server.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    # Arbitrary file:// outside store/objects must be refused on HTTP /api/audio/{id}
    resp_ext = client.get(f"/api/audio/{ext_rec['akousma_id']}")
    assert resp_ext.status_code == 404

    # In-store canonical audio is served without re-hashing on every slice
    with patch.object(akousma, "sha256", side_effect=AssertionError("HTTP audio read must not re-hash")):
        resp_in = client.get(f"/api/audio/{in_rec['akousma_id']}")
    assert resp_in.status_code == 200
    assert resp_in.content == raw_audio


def test_watcher_dead_letters_poison_record_and_advances_cursor(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path))
    store = open_store(tmp_path)
    try:
        rec1 = _make_record("p1", created_at="2026-12-01T10:00:01Z")
        rec2 = _make_record("p2", created_at="2026-12-01T10:00:02Z")
        store.put(rec1)
        store.put(rec2)
    finally:
        store.close()

    real_ingest = wiki.ingest

    def flaky_ingest(s, rid):
        if rid == rec1["akousma_id"]:
            raise RuntimeError("corrupt poison record")
        return real_ingest(s, rid)

    with patch.object(wiki, "ingest", side_effect=flaky_ingest):
        first = watcher.run_once(lint=False)
    assert first["ingested"] == 1
    assert first["failed"] == 1
    assert first["cursor"]["akousma_id"] == rec2["akousma_id"]
    st = watcher.status()
    assert any(item["akousma_id"] == rec1["akousma_id"] for item in st["dead_letter"])

    # Second pass does not wedge or retry the already-advanced cursor
    second = watcher.run_once(lint=False)
    assert second["ingested"] == 0
    assert second["failed"] == 0


def test_watcher_nonblocking_skips_when_process_lock_held(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path))
    lock_file = tmp_path / ".watcher.lock"
    with lock_file.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            res = watcher.run_once(blocking=False)
            assert res.get("skipped") is True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def test_sse_poll_helper_advances_same_second_keyset_cursor(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path))
    store = open_store(tmp_path)
    try:
        ts = "2026-12-01T12:34:56Z"
        r1 = _make_record("s1", created_at=ts)
        r2 = _make_record("s2", created_at=ts)
        store.put(r1)
        store.put(r2)
    finally:
        store.close()

    batch1 = server._poll_changed_records("2026-12-01T12:34:55Z", "", limit=1)
    assert len(batch1) == 1
    c_at, c_id = batch1[0]["created_at"], batch1[0]["akousma_id"]
    batch2 = server._poll_changed_records(c_at, c_id, limit=1)
    assert len(batch2) == 1
    assert {batch1[0]["akousma_id"], batch2[0]["akousma_id"]} == {r1["akousma_id"], r2["akousma_id"]}


def test_bundle_import_atomic_rollback_and_19_handling(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "src"))
    with akousma.AkousmataStore(tmp_path / "src") as src, akousma.AkousmataStore(tmp_path / "dst") as dst:
        r1 = _make_record("b1")
        r2 = _make_record("b2")
        src.put(r1)
        src.put(r2)
        exported = bundles.export_bundle(src, [r1["akousma_id"], r2["akousma_id"]])
        archive_bytes = Path(exported["archive"]).read_bytes()

        real_put = dst.put
        calls = 0

        def fail_second(record, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("simulated mid-bundle failure")
            return real_put(record, **kwargs)

        with patch.object(dst, "put", side_effect=fail_second):
            with pytest.raises(RuntimeError, match="simulated mid-bundle failure"):
                bundles.import_bundle(
                    dst,
                    archive_bytes,
                    supported_contracts=["earworm/listening-memories/v1", "earworm/akousma/v1.6"],
                )
        # First record must have been rolled back atomically
        assert dst.get(r1["akousma_id"]) is None
        assert dst.get(r2["akousma_id"]) is None


@pytest.mark.parametrize("scenario, expected", [
    ("full", 200), ("no-raw", 200), ("bare", 502), ("summary", 502),
    ("unknown-contract", 502), ("missing-id", 502), ("no-policy", 423),
    ("withheld", 423), ("denied", 423), ("incognito", 423), ("wrong-source", 409),
    ("forgotten", 409), ("revoked", 409), ("http-withheld", 423),
    ("missing-authorization", 423), ("disabled", 423),
])
def test_listen_again_preserves_location_and_audio_route(tmp_path, monkeypatch, scenario, expected):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path))
    store = open_store(tmp_path)
    try:
        raw = b"RIFFlisten-again-audio"
        uri = store.put_audio(raw, ext="wav")
        digest = hashlib.sha256(raw).hexdigest()
        loc = akousma.location(6.2442, -75.5812, label="Medellín", source="manual")
        rec = _make_record("la1", uri=uri, content_hash=f"sha256:{digest}", location=loc)
        store.put(rec)
    finally:
        store.close()

    gateway = {
        "contract": "oida/gateway/v0.6",
        "retention_allowed": True,
        "perception_path": "oida_owned",
        "audio_route": {"kind": "music", "confidence": "high", "primary_ear": "musical-aesthetic-listening"},
        "listening_event": {
            "id": "evt_loc",
            "source": {"type": "file"},
            "listening_context": {},
            "listening_provenance": {},
            "listening_plan": {"resolved_preset": "music"},
            "privacy_mode": "session",
            "raw_audio_policy": "external_ref",
            "segment": {"data_ref": {"sha256": digest}},
            "aggregate": {"title": "Guitar", "short_summary": "Acoustic guitar.", "detailed_summary": "Strummed chords."},
            "routes": [{"route_id": "music-listener"}],
        },
        "command_output": {"claim_summary": {}, "outputs": []},
    }

    event = gateway["listening_event"]
    if scenario == "bare":
        gateway["listening_event"] = {"id": event["id"], "representation": "retained_reference"}
    elif scenario == "summary":
        gateway["response_mode"] = "summary"
    elif scenario == "unknown-contract":
        gateway["contract"] = "oida/gateway/v9.9"
    elif scenario == "missing-id":
        event.pop("id")
    elif scenario == "withheld":
        event["covenant"] = {"withheld": [{"rule": "do_not_retain", "subject": "memory"}]}
    elif scenario == "denied":
        gateway["outcome"] = "refused"
    elif scenario == "incognito":
        event["privacy_mode"] = "incognito"
    elif scenario == "no-policy":
        event.pop("raw_audio_policy")
    elif scenario == "missing-authorization":
        gateway.pop("retention_allowed")
    elif scenario == "disabled":
        gateway["retention_allowed"] = False
    elif scenario == "no-raw":
        event["raw_audio_policy"] = "not_stored"
    elif scenario == "wrong-source":
        event["segment"]["data_ref"]["sha256"] = "0" * 64

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, *_a):
            if scenario == "http-withheld":
                from urllib.error import HTTPError
                raise HTTPError("http://test.invalid", 423, "withheld", {}, None)
            if scenario in ("forgotten", "revoked"):
                with open_store(tmp_path) as during:
                    if scenario == "forgotten":
                        during.forget(rec["akousma_id"])
                    else:
                        records.set_consent(during, rec["akousma_id"], "restricted")
            return json.dumps(gateway).encode("utf-8")

    client = TestClient(server.app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))
    with patch("akousmata_app.server._owner_open", return_value=FakeResp()) as owner:
        resp = client.post(f"/api/records/{rec['akousma_id']}/listen-again", json={"preset": "music"})
    request = json.loads(owner.call_args.args[0].data)
    assert request["response_mode"] == "full" and request["remember"] is False
    assert request["expected_source_sha256"] == digest
    assert resp.status_code == expected, resp.text
    with open_store(tmp_path) as restarted:
        revisions = [r for r in restarted.query(limit=50) if r["akousma_id"] != rec["akousma_id"]]
        assert len(revisions) == int(expected == 200)
    if expected != 200:
        return
    body = resp.json()
    assert ("uri" in body["record"]["audio"]) == (scenario == "full")
    assert body["listening"]["payload"]["route_preset"] == "music"
    assert body["record"]["location"]["lat"] == pytest.approx(6.2442)
    assert body["record"]["location"]["lon"] == pytest.approx(-75.5812)
    assert body["listening"]["payload"]["audio_route"]["primary_ear"] == "musical-aesthetic-listening"


def test_acoustic_index_enables_wal_and_search_many_single_scan(tmp_path):
    from akousma.model_ecology import embedding as parse_embedding

    idx = AcousticIndex(tmp_path)
    with idx.connect() as db:
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    space_spec = dict(
        model="test",
        revision="a" * 40,
        preprocessing_sha256="b" * 64,
        dimensions=2,
        pooling="projected",
        metric="cosine",
    )
    vec_a = {"space": space_spec, "vector": [1.0, 0.0]}
    vec_b = {"space": space_spec, "vector": [0.0, 1.0]}
    space = parse_embedding(vec_a)[0]
    src_a = "a" * 64
    src_b = "b" * 64
    idx.save_asset("asset-a", space, src_a, [{"embedding": vec_a, "deployment_id": "d1", "receipt": {"source_sha256": src_a, "start_seconds": 0.0, "end_seconds": 10.0}}])
    idx.save_asset("asset-b", space, src_b, [{"embedding": vec_b, "deployment_id": "d1", "receipt": {"source_sha256": src_b, "start_seconds": 0.0, "end_seconds": 10.0}}])
    eligible = {
        "asset-a": {"id": "asset-a", "kind": "record", "sha256": src_a, "path": "/tmp/a"},
        "asset-b": {"id": "asset-b", "kind": "record", "sha256": src_b, "path": "/tmp/b"},
    }
    res = idx.search_many([vec_a, vec_b], eligible, limit=5)
    assert len(res) == 2
    assert {r["id"] for r in res} == {"asset-a", "asset-b"}
