"""Auditum Record (auditum/1) export/import, Tier 0 interop, Range playback, and Rule 7 overlay tests."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
import wave
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import akousma
import auditum
from fastapi.testclient import TestClient

from akousmata_app.auditum_io import (
    AUDITUM_IO_CONTRACT,
    export_auditum,
    import_auditum,
    inspect_auditum,
    list_auditums,
    resolve_auditum_media,
)
from akousmata_app.paths import open_store

VECTORS_DIR = Path(__file__).resolve().parents[2] / "auditum-record" / "conformance" / "vectors"


# One silent 48 kHz Opus frame in a streaming WebM container.
_WEBM = base64.b64decode(
    "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQRChYECGFOAZwH/////////FUmpZpUq17GDD0"
    "JATYCETGF2ZldBhExhdmYWVK5r7a4BAAAAAAAAZNeBAXPFiAAAAAAAAAABnIEAIrWcg3VuZIiBAIaG"
    "QV9PUFVTVqqDYy6gVruEBMS0AIOBAiPjg4QBMS0A4ZGfgQG1iEDncAAAAAAAYmSBEGOik09wdXNIZW"
    "FkAQE4AYC7AAAAAAAfQ7Z1oeeBAKOHgQAAgPj//qCToYeBABUA+P/+m4EIdaKEALmmCw=="
)


def _make_wav_bytes(num_frames: int = 1600, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        frames = bytes((i % 251) for i in range(num_frames * 2))
        wav.writeframes(frames)
    return buf.getvalue()


class AuditumIOTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(
            os.environ,
            {"AKOUSMATA_PATH": self.tmp.name, "AKOUSMATA_WATCHER": "0"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)

        self.wav_bytes = _make_wav_bytes()
        store = akousma.AkousmataStore(self.tmp.name)
        audio_uri = store.put_audio(self.wav_bytes, ext="wav")
        audio_sha = hashlib.sha256(self.wav_bytes).hexdigest()

        parent = akousma.new_akousma(
            audio={
                "asset_id": "cap_auditum_1",
                "uri": audio_uri,
                "content_hash": f"sha256:{audio_sha}",
                "duration_seconds": 0.1,
                "sample_rate": 16000,
                "channels": 1,
            },
            originating_app="oida",
            origin="live-input",
            source_type="recorded",
            summary="harbor rain at dawn",
            tags=["harbor", "rain"],
            location={"lat": 6.2442, "lon": -75.5812, "label": "river bend", "source": "gps"},
            listening={
                "oida.signal": {
                    "created_at": "2026-07-10T00:00:00Z",
                    "payload": {
                        "caption": "steady rain on corrugated metal",
                        "_private_answers": {"secret_note": "private-owner-only-phrase"},
                    },
                }
            },
            covenant=akousma.covenant(
                "harbor-covenant/1",
                name="harbor covenant",
                contract="akouo/v0.7",
                withheld=[{"rule": "do_not_reveal", "subject": "transcript", "count": 1}],
                commitments=1,
            ),
        )
        parent["provenance"]["consent_status"] = "owned"
        store.put(parent)

        child = akousma.new_akousma(
            audio={"asset_id": "gen_auditum_1"},
            originating_app="germ",
            origin="generated",
            source_type="generated",
            parent_akousma_ids=[parent["akousma_id"]],
            summary="metallic echo study",
            tags=["harbor"],
        )
        store.put(child)
        store.close()

        self.parent_id = parent["akousma_id"]
        self.child_id = child["akousma_id"]

        from akousmata_app.server import app

        self.client = TestClient(
            app,
            base_url="http://127.0.0.1",
            client=("127.0.0.1", 50000),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sfl_full_export_import_and_range_playback(self) -> None:
        exp_resp = self.client.post(
            "/api/auditum/export",
            json={"akousma_id": self.parent_id, "projection": "full", "include_audio": True},
        )
        self.assertEqual(exp_resp.status_code, 200, exp_resp.text)
        payload = exp_resp.json()
        self.assertEqual(payload["contract"], AUDITUM_IO_CONTRACT)
        self.assertEqual(payload["akousma_id"], self.parent_id)
        self.assertEqual(payload["projection"], "full")
        archive_bytes = base64.b64decode(payload["archive_base64"])
        self.assertEqual(hashlib.sha256(archive_bytes).hexdigest(), payload["sha256"])

        # Verify produced .auditum directly with auditum reference verifier.
        out_file = Path(self.tmp.name) / "full.auditum"
        out_file.write_bytes(archive_bytes)
        report = auditum.verify(out_file, verify_signatures=False)
        self.assertTrue(report.ok, report.errors)

        # Import via HTTP JSON base64 route.
        imp_resp = self.client.post(
            "/api/auditum/import",
            json={"archive_base64": payload["archive_base64"], "verify_signatures": False},
        )
        self.assertEqual(imp_resp.status_code, 200, imp_resp.text)
        imp_data = imp_resp.json()
        genesis_id = imp_data["genesis_id"]
        self.assertEqual(genesis_id, payload["genesis_id"])
        self.assertTrue(imp_data["is_sfl_akousma"])
        self.assertEqual(imp_data["akousma_id"], self.parent_id)

        # List & inspect via HTTP.
        listed = self.client.get("/api/auditum", params={"akousma_id": self.parent_id}).json()
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["records"][0]["genesis_id"], genesis_id)

        detail = self.client.get(f"/api/auditum/{genesis_id}").json()
        self.assertEqual(detail["genesis_id"], genesis_id)
        self.assertIn("org.sonicfieldlabs.akousma/1", detail["profiles"])
        self.assertGreaterEqual(len(detail["layers"]), 2)
        self.assertGreaterEqual(detail["disclosures"]["count"], 1)
        self.assertEqual(detail["media"][0]["id"], "m0")
        self.assertTrue(detail["media"][0]["playable"])
        self.assertEqual(detail["media"][0]["media_url"], f"/api/auditum/{genesis_id}/media/m0")

        # Full 200 playback returns exact embedded WAV bytes.
        full_media = self.client.get(f"/api/auditum/{genesis_id}/media/m0")
        self.assertEqual(full_media.status_code, 200)
        self.assertEqual(full_media.content, self.wav_bytes)
        self.assertEqual(full_media.headers.get("accept-ranges"), "bytes")
        self.assertEqual(full_media.headers.get("x-auditum-media-aligned-64"), "true")

        # Partial Range: bytes=0-63 -> 206 Partial Content.
        partial = self.client.get(
            f"/api/auditum/{genesis_id}/media/m0",
            headers={"Range": "bytes=0-63"},
        )
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial.content, self.wav_bytes[:64])
        self.assertEqual(
            partial.headers.get("content-range"),
            f"bytes 0-63/{len(self.wav_bytes)}",
        )

        # Suffix Range: bytes=-32 -> last 32 bytes.
        suffix = self.client.get(
            f"/api/auditum/{genesis_id}/media/m0",
            headers={"Range": "bytes=-32"},
        )
        self.assertEqual(suffix.status_code, 206)
        self.assertEqual(suffix.content, self.wav_bytes[-32:])

        # Open-ended Range: bytes=44- -> PCM payload.
        tail = self.client.get(
            f"/api/auditum/{genesis_id}/media/m0",
            headers={"Range": "bytes=44-"},
        )
        self.assertEqual(tail.status_code, 206)
        self.assertEqual(tail.content, self.wav_bytes[44:])

        # Out-of-bounds Range -> 416.
        bad_range = self.client.get(
            f"/api/auditum/{genesis_id}/media/m0",
            headers={"Range": f"bytes={len(self.wav_bytes) + 10}-"},
        )
        self.assertEqual(bad_range.status_code, 416)
        self.assertEqual(
            bad_range.headers.get("content-range"),
            f"bytes */{len(self.wav_bytes)}",
        )

    def test_redacted_export_strips_gps_private_answers_and_overlay_location(self) -> None:
        # Patch GPS location via Rule 7 overlay first to verify redacted export never leaks it.
        patched = self.client.patch(
            f"/api/records/{self.parent_id}",
            json={
                "summary": "harbor rain (curated title)",
                "location": {"lat": 43.3623, "lon": -8.4115, "label": "secret-cove"},
            },
        )
        self.assertEqual(patched.status_code, 200, patched.text)

        # Redacted export with include_audio=True WITHOUT media_release must fail closed.
        refused = self.client.post(
            "/api/auditum/export",
            json={
                "akousma_id": self.parent_id,
                "projection": "redacted",
                "include_audio": True,
            },
        )
        self.assertEqual(refused.status_code, 400)
        self.assertIn("media_release", refused.json()["detail"])

        # Under auditum 0.3.0, non-local export of a covenant policy_ref without a matching
        # auditum.policy/1 document fails closed unless explicitly opted in.
        unverified_refused = self.client.post(
            "/api/auditum/export",
            json={
                "akousma_id": self.parent_id,
                "projection": "redacted",
                "include_audio": False,
            },
        )
        self.assertEqual(unverified_refused.status_code, 400)
        self.assertIn("AUDITUM_E_POLICY_VIOLATION", unverified_refused.json()["detail"])

        # Redacted export with include_audio=False succeeds when caller opts in for legacy policy_ref
        # and strips all sensitive disclosures + overlay GPS.
        redacted_resp = self.client.post(
            "/api/auditum/export",
            json={
                "akousma_id": self.parent_id,
                "projection": "redacted",
                "include_audio": False,
                "allow_unverified_external_policy": True,
            },
        )
        self.assertEqual(redacted_resp.status_code, 200, redacted_resp.text)
        raw_bytes = base64.b64decode(redacted_resp.json()["archive_base64"])
        redacted_path = Path(self.tmp.name) / "redacted.auditum"
        redacted_path.write_bytes(raw_bytes)
        report = auditum.verify(redacted_path, verify_signatures=False)
        self.assertTrue(report.ok, report.errors)

        # Inspect every payload entry inside the container: no GPS or _private_answers may leak.
        container = auditum.load_container(redacted_path)
        self.assertEqual(container.manifest["projection"], "redacted")
        all_text = container.manifest_raw.decode("utf-8", errors="replace") + "\n".join(
            blob.decode("utf-8", errors="replace") for blob in container.payloads.values()
        )
        for forbidden in ("6.2442", "-75.5812", "43.3623", "-8.4115", "secret-cove", "private-owner-only-phrase"):
            self.assertNotIn(forbidden, all_text)
        # Non-sensitive curated title survived in annotation layer.
        self.assertIn("harbor rain (curated title)", all_text)

        # Redacted export WITH explicit media_release succeeds on owned record and plays back cleanly.
        released_resp = self.client.post(
            "/api/auditum/export",
            json={
                "akousma_id": self.parent_id,
                "projection": "redacted",
                "include_audio": True,
                "media_release_audience": "public",
                "media_release_authority": "harbor-covenant/1",
                "media_release_basis": "owner-explicit-release",
                "allow_unverified_external_policy": True,
            },
        )
        self.assertEqual(released_resp.status_code, 200, released_resp.text)
        released_raw = base64.b64decode(released_resp.json()["archive_base64"])
        imp = self.client.post(
            "/api/auditum/import",
            content=released_raw,
            headers={"Content-Type": "application/vnd.auditum+zip"},
        )
        self.assertEqual(imp.status_code, 200, imp.text)
        gid = imp.json()["genesis_id"]
        self.assertEqual(self.client.get(f"/api/auditum/{gid}/media/m0").status_code, 403)
        play = self.client.get(f"/api/auditum/{gid}/media/m0?audience=public", headers={"Range": "bytes=0-15"})
        self.assertEqual(play.status_code, 206)
        self.assertEqual(play.content, self.wav_bytes[:16])

    def test_scoped_revocation_stops_canonical_and_archive_playback_and_export(self):
        from akousmata_app.records import set_consent

        root = Path(self.tmp.name)
        bundle = root / "grant"
        digest = hashlib.sha256(self.wav_bytes).hexdigest()
        opts = dict(media_release_audience="research", media_release_authority="steward")
        with akousma.AkousmataStore(root / "author") as source:
            record = akousma.new_akousma(
                audio={"asset_id": "capture", "uri": source.put_audio(self.wav_bytes),
                       "content_hash": "sha256:" + digest}, originating_app="oida")
            record["created_at"] = "2020-01-01T00:00:00Z"
            record["provenance"]["consent_status"] = "owned"
            rid = source.put(record)
            source.export_record_as_auditum(rid, bundle, **opts)
        grant = auditum.pack(bundle, root / "grant.auditum").read_bytes()
        with open_store() as store:
            summary = import_auditum(store, grant)["summary"]
            gid = summary["genesis_id"]
            store.approve_auditum_media(summary["archive_sha256"], audience="research",
                                        receipt_ids=summary["head_ids"])
        url = f"/api/auditum/{gid}/media/m0"
        download = f"/api/audio/{rid}"
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertFalse(self.client.get(f"/api/auditum/{gid}").json()["media"][0]["playable"])
        item = self.client.get(f"/api/auditum/{gid}?audience=research").json()["media"][0]
        self.assertTrue(item["playable"])
        self.assertEqual(self.client.get(item["media_url"]).content, self.wav_bytes)
        headers = {"Content-Type": "application/vnd.auditum+zip"}
        admit = "/api/auditum/import?import_akousma=true"
        self.assertEqual(self.client.post(admit, headers=headers, content=grant).status_code, 403)
        response = self.client.post(admit + "&audience=research", headers=headers, content=grant)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.get(download).status_code, 404)
        with open_store() as store:
            store.approve_auditum_media(summary["archive_sha256"], audience="owner_local", local_snapshot=True)
            # Consent edits must not make a verified withdrawal inadmissible.
            before = set_consent(store, rid, "owned", "updated rights")
        self.assertEqual(self.client.get(download).content, self.wav_bytes)
        auditum.append_layer(bundle, {
            "kind": "governance", "subtype": "media_release", "authority": "steward",
            "media_releases": [{"genesis_id": gid, "media_sha256": digest, "audience": "research",
                                "authorized_by": "steward", "basis": "withdrawn", "revoked": True}],
        }, created_at="2020-01-02T00:00:00Z")
        withdrawal = auditum.pack(bundle, root / "revoked.auditum").read_bytes()
        response = self.client.post(admit + "&audience=research", headers=headers, content=withdrawal)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["summary"]["canonical_admission"], "revocation_only")
        self.assertEqual(self.client.get(download, headers={"Range": "bytes=0-7"}).status_code, 404)
        self.assertEqual(self.client.get(url + "?audience=research").status_code, 403)
        self.assertEqual(self.client.post(admit, headers=headers, content=grant).status_code, 400)
        with open_store() as store:
            self.assertEqual(store.get(rid), before)
            with self.assertRaisesRegex(ValueError, "revoked"):
                export_auditum(store, rid, projection="redacted", local_only=False, **opts)
            with self.assertRaisesRegex(ValueError, "revoked"):
                export_auditum(store, rid)
            self.assertTrue(export_auditum(store, rid, projection="absent", include_audio=False))
        response = self.client.post("/api/auditum/export", json={"akousma_id": rid, **opts})
        self.assertEqual(response.status_code, 400)
        self.assertIn("revoked", response.text)

    def test_first_import_is_withdrawal_of_an_authored_unindexed_grant(self):
        root = Path(self.tmp.name)
        grant_file = root / "grant.auditum"
        opts = dict(media_release_audience="research", media_release_authority="steward")
        with open_store() as host:
            before = host.get(self.parent_id)
            grant = export_auditum(host, self.parent_id, **opts)
            gid = grant["genesis_id"]
            self.assertIsNone(host.get_auditum(gid))
            self.assertIsNotNone(host.conn.execute(
                "SELECT 1 FROM auditum_approvals WHERE archive_sha256=? AND audience='research'",
                (grant["sha256"],),
            ).fetchone())
        grant_file.write_bytes(grant["archive_bytes"])
        bundle = auditum.unpack(grant_file, root / "unpacked")
        digest = grant["manifest"]["media"][0]["sha256"]
        auditum.append_layer(bundle, {
            "kind": "governance", "subtype": "media_release", "authority": "steward",
            "media_releases": [{"genesis_id": gid, "media_sha256": digest, "audience": "research",
                                "authorized_by": "steward", "basis": "withdrawn", "revoked": True}],
        }, created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        withdrawal = auditum.pack(bundle, root / "withdrawal.auditum").read_bytes()
        headers = {"Content-Type": "application/vnd.auditum+zip"}
        response = self.client.post("/api/auditum/import?import_akousma=true", headers=headers, content=withdrawal)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["summary"]["canonical_admission"], "revocation_only")
        replay = self.client.post("/api/auditum/import", headers=headers, content=grant["archive_bytes"])
        self.assertEqual(replay.status_code, 400, replay.text)
        self.assertIn("Stale", replay.text)
        self.assertEqual(self.client.get(f"/api/auditum/{gid}/media/m0?audience=research").status_code, 403)
        self.assertEqual(self.client.get(f"/api/audio/{self.parent_id}").status_code, 404)
        with open_store() as host:
            self.assertEqual(host.get(self.parent_id), before)
            self.assertTrue(host.media_revoked(self.parent_id, digest, audience="research"))
            with self.assertRaisesRegex(ValueError, "revoked"):
                export_auditum(host, self.parent_id, **opts)

    def test_upgraded_store_enforces_scoped_audio_and_restores_quarantined_edits(self):
        from akousmata_app import records

        root = Path(self.tmp.name)
        digest = hashlib.sha256(self.wav_bytes).hexdigest()
        with open_store(root / "author") as source, open_store() as host:
            item = akousma.new_akousma(
                audio={"asset_id": "legacy", "uri": source.put_audio(self.wav_bytes), "content_hash": digest},
                originating_app="oida")
            item["provenance"]["consent_status"] = "owned"
            rid = source.put(item)
            grant = export_auditum(source, rid, media_release_audience="research", media_release_authority="owner")
            gid = grant["genesis_id"]
            host.approve_auditum_media(grant["sha256"], audience="research", receipt_ids=grant["summary"]["head_ids"])
            import_auditum(host, grant["archive_bytes"], import_akousma=True, audience="research")

            located = akousma.new_akousma(audio={"asset_id": "inert", "uri": "file:///legacy.wav"},
                                           originating_app="oida")
            located["provenance"]["consent_status"] = "owned"
            other = source.put(located)
            records.update_record(source, other, {"summary": "legacy edit"})
            overlays = source.list_overlays(other)
            raw = export_auditum(source, other, include_audio=False)["archive_bytes"]
            import_auditum(host, raw, import_akousma=True)
            self.assertNotIn("uri", host.get(other)["audio"])
            sequence = host.change_sequence()
            # Recreate the layout before materialization and overlay proofs were indexed.
            for table in ("auditum_materialized", "overlay_target_history", "auditum_identities"):
                host.conn.execute("DROP TABLE " + table)
            host.conn.commit()

        self.assertEqual(self.client.get(f"/api/audio/{rid}", headers={"Range": "bytes=0-15"}).status_code, 404)
        self.assertEqual(self.client.get(f"/api/auditum/{gid}/media/m0").status_code, 403)
        self.assertEqual(self.client.get(f"/api/auditum/{gid}/media/m0?audience=research").content, self.wav_bytes)
        # An independent local capture sharing the WAV keeps its own identity.
        self.assertEqual(self.client.get(f"/api/audio/{self.parent_id}").content, self.wav_bytes)
        response = self.client.post("/api/auditum/export", json={
            "akousma_id": rid, "projection": "redacted", "include_audio": True, "media_release_audience": "public",
        })
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("host-approved", response.text)
        with open_store() as upgraded, open_store(root / "recipient") as recipient:
            self.assertEqual(upgraded.change_sequence(), sequence)
            transport = export_auditum(upgraded, other, include_audio=False)["archive_bytes"]
            import_auditum(recipient, transport, import_akousma=True)
            self.assertEqual(recipient.list_overlays(other), overlays)
            self.assertNotIn("uri", recipient.get(other)["audio"])
            self.assertEqual(records.effective_record(recipient, other)["summary"], "legacy edit")

    def test_open_fields_need_individual_host_feature_approvals(self):
        digest = hashlib.sha256(self.wav_bytes).hexdigest()
        path = Path(self.tmp.name) / "vectors.auditum"
        with open_store() as store:
            record = akousma.new_akousma(
                audio={"asset_id": "vectors", "uri": store.put_audio(self.wav_bytes), "content_hash": digest},
                originating_app="oida")
            record["provenance"]["consent_status"] = "owned"
            record["similarityVector"] = [0.859371, 0.197321]
            record["capture"] = {"direction": "live", "seconds": 1, "nested": {"bands": [0.771931, 0.741952]}}
            rid = store.put(record)
            approved = hashlib.sha256(b"[0.859371,0.197321]").hexdigest()
            path.write_bytes(export_auditum(store, rid, projection="redacted", include_audio=False,
                                            approved_features=[approved])["archive_bytes"])
            payloads = auditum.load_container(path).payloads
            self.assertEqual(payloads[f"features/sha256/{approved}.json"], b"[0.859371,0.197321]")
            self.assertNotIn(b"0.771931", b"".join(payloads.values()))
        for projection in ("redacted", "absent", "thin"):
            body = {"akousma_id": rid, "projection": projection, "include_audio": False}
            if projection == "thin":
                body["external_resolvers"] = ["cas:sha256:" + digest]
            response = self.client.post("/api/auditum/export", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            path.write_bytes(base64.b64decode(response.json()["archive_base64"]))
            content = b"".join(auditum.load_container(path).payloads.values())
            self.assertNotIn(b"0.859371", content)
            self.assertNotIn(b"0.771931", content)

    def test_no_inline_audio_on_metadata_exports_before_or_after_withdrawal(self):
        wav = _make_wav_bytes(384)
        self.assertEqual(len(wav), 812)
        self._check_metadata_export(wav, "wav", {"wav_base64": base64.b64encode(wav).decode()})

    def test_webm_and_unlabelled_attachments_excluded_before_and_after_withdrawal(self):
        self._check_metadata_export(_WEBM, "webm", {
            "webm_base64": base64.b64encode(_WEBM).decode(),
            "m4a_base64": base64.b64encode(b"\x00\x00\x00\x18ftypM4A " + bytes(12)).decode(),
            "aiff_base64": base64.b64encode(b"FORM\x00\x00\x00\x10AIFFCOMM" + bytes(8)).decode(),
            "caf_base64": base64.b64encode(b"caff\x00\x01\x00\x00desc" + bytes(12)).decode(),
            "ogg_base64": base64.b64encode(b"OggS\x00\x02" + bytes(20)).decode(),
            "attachment": base64.urlsafe_b64encode(_WEBM).decode().rstrip("="),
        })

    def _check_metadata_export(self, media, ext, copies):
        root = Path(self.tmp.name)
        encoded = base64.b64encode(media).decode()
        digest = hashlib.sha256(media).hexdigest()
        destination = "recipient"
        with open_store() as host:
            record = akousma.new_akousma(
                audio={"asset_id": "capture", "content_hash": digest, "uri": host.put_audio(media, ext=ext)},
                originating_app="oida")
            record["created_at"] = "2020-01-01T00:00:00Z"
            record["provenance"]["consent_status"] = "owned"
            record["extensions"]["capture"] = {**copies, "audio_base64": encoded}
            record["audio_base64"] = encoded
            rid = host.put(record)
            host.append_overlay(rid, kind="annotation", payload={"clip": f"data:audio/{ext};base64,{encoded}"})
            grant = export_auditum(host, rid, media_release_audience=destination, media_release_authority="owner")
        grant_path = root / "audio-grant.auditum"
        grant_path.write_bytes(grant["archive_bytes"])
        bundle = auditum.unpack(grant_path, root / "grant")
        for revoked in (False, True):
            if revoked:
                auditum.append_layer(bundle, {
                    "kind": "governance", "subtype": "media_release", "authority": "owner",
                    "media_releases": [{"genesis_id": grant["genesis_id"], "media_sha256": digest,
                                        "audience": destination, "authorized_by": "owner",
                                        "basis": "withdrawn", "revoked": True}],
                }, created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
                with open_store() as host:
                    host.put_auditum(bundle)
                    self.assertTrue(host.media_revoked(rid, digest, audience=destination))
            for projection in ("full", "redacted", "absent"):
                response = self.client.post("/api/auditum/export", json={
                    "akousma_id": rid, "include_audio": False, "projection": projection,
                    "media_release_audience": destination,
                })
                self.assertEqual(response.status_code, 200, response.text)
                path = root / "metadata.auditum"
                path.write_bytes(base64.b64decode(response.json()["archive_base64"]))
                container = auditum.load_container(path)
                self.assertFalse(any(m["status"] == "embedded" for m in container.manifest["media"]))
                contents = b"".join(container.payloads.values())
                self.assertNotIn(media, contents)
                for name, value in copies.items():
                    self.assertNotIn(value.encode(), contents, (name, projection, revoked))

    def test_redacted_handoff_retains_overlay_after_private_locator_quarantine(self):
        from akousmata_app import records

        root = Path(self.tmp.name)
        with open_store(root / "source") as source, open_store() as host:
            item = akousma.new_akousma(audio={"asset_id": "inert", "uri": "file:///owner-only.wav"},
                                       originating_app="oida")
            item["provenance"]["consent_status"] = "owned"
            rid = source.put(item)
            records.update_record(source, rid, {"summary": "curated title"})
            overlays = source.list_overlays(rid)
            raw = export_auditum(source, rid, include_audio=False)["archive_bytes"]
            import_auditum(host, raw, import_akousma=True)
            self.assertNotIn("uri", host.get(rid)["audio"])
            direct = host.export_record_as_auditum(rid, target_projection="redacted", include_audio=False)
        response = self.client.post("/api/auditum/export", json={
            "akousma_id": rid, "projection": "redacted", "include_audio": False,
        })
        self.assertEqual(response.status_code, 200, response.text)
        for i, data in enumerate((direct, base64.b64decode(response.json()["archive_base64"]))):
            path = root / "handoff.auditum"
            path.write_bytes(data)
            container = auditum.load_container(path)
            self.assertFalse(any(k.startswith("disclosures/") for k in container.payloads))
            self.assertNotIn(b"owner-only.wav", b"".join(container.payloads.values()))
            with open_store(root / f"receiver-{i}") as receiver:
                import_auditum(receiver, data, import_akousma=True)
                self.assertEqual(receiver.list_overlays(rid), overlays)
                self.assertEqual(records.effective_record(receiver, rid)["summary"], "curated title")
                self.assertNotIn("uri", receiver.get(rid)["audio"])

    def test_thin_requires_explicit_resolver_and_omits_feature_arrays(self):
        digest = hashlib.sha256(self.wav_bytes).hexdigest()
        resolvers = ["cas:sha256:" + digest]
        with open_store() as store:
            rec = store.get(self.parent_id)
            rec.setdefault("extensions", {})["oida.analysis"] = {"features": [0.198732, 0.857396]}
            store.put(rec)
            with self.assertRaisesRegex(ValueError, "resolvers"):
                export_auditum(store, self.parent_id, projection="thin")
            thin = export_auditum(
                store,
                self.parent_id,
                projection="thin",
                external_resolvers=resolvers,
                allow_unverified_external_policy=True,
            )
            self.assertEqual(thin["manifest"]["media"][0]["resolvers"], resolvers)
            path = Path(self.tmp.name) / "thin.auditum"
            path.write_bytes(thin["archive_bytes"])
            data = auditum.load_container(path)
            self.assertFalse(any(p.startswith(("media/", "features/")) for p in data.payloads))
            self.assertNotIn(b"0.198732", b"".join(data.payloads.values()))
        body = {"akousma_id": self.parent_id, "projection": "thin"}
        self.assertEqual(self.client.post("/api/auditum/export", json=body).status_code, 400)
        response = self.client.post(
            "/api/auditum/export",
            json={**body, "external_resolvers": resolvers, "allow_unverified_external_policy": True},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["manifest"]["media"][0]["status"], "external")

    def test_sfl_profile_media_designation_applies_to_detail_and_playback(self):
        from akousma.auditum_bridge import AUDITUM_AKOUSMA_PROFILE_ID as profile_id

        root = Path(self.tmp.name)
        directory = root / "two"
        digest = hashlib.sha256(self.wav_bytes).hexdigest()
        record = akousma.new_akousma(audio={"asset_id": "designated", "content_hash": "sha256:" + digest},
                                     originating_app="oida")
        profile = dict(record, profile=profile_id, audio_meta={**record["audio"], "media_ref_id": "first"})
        profile.pop("audio")
        auditum.init_bundle(directory, subject="Two objects", profiles=["auditum.core/1", profile_id],
                            media_files=[("first", self.wav_bytes, "wav", "audio/wav"),
                                         ("second", _make_wav_bytes(800), "wav", "audio/wav")],
                            ext={profile_id: profile})
        raw = auditum.pack(directory, root / "two.auditum").read_bytes()
        with open_store() as store:
            store.approve_auditum_media(hashlib.sha256(raw).hexdigest(), audience="owner_local", local_snapshot=True)
            gid = import_auditum(store, raw, import_akousma=True)["genesis_id"]
            with self.assertRaisesRegex(PermissionError, "designated"):
                resolve_auditum_media(store, gid, "second")
        items = {item["id"]: item for item in self.client.get(f"/api/auditum/{gid}").json()["media"]}
        self.assertTrue(items["first"]["playable"])
        self.assertEqual(self.client.get(items["first"]["media_url"]).content, self.wav_bytes)
        self.assertFalse(items["second"]["playable"])
        self.assertNotIn("media_url", items["second"])
        self.assertEqual(self.client.get(f"/api/auditum/{gid}/media/second").status_code, 403)

    def test_spectral_retention_blocks_audio_export_without_grant(self) -> None:
        store = open_store()
        try:
            audio_uri = store.put_audio(self.wav_bytes, ext="wav")
            spec = akousma.new_akousma(
                audio={"asset_id": "spec_1", "uri": audio_uri},
                originating_app="oida",
                origin="live-input",
                summary="spectral-only retained record",
                extensions={"oida.spectral": {"bundle_id": "spec_bundle_1"}},
            )
            spec["provenance"]["consent_status"] = "owned"
            store.put(spec)
            spec_id = spec["akousma_id"]
        finally:
            store.close()

        # Exporting with include_audio=True must fail closed without a current derivative grant.
        resp = self.client.post(
            "/api/auditum/export",
            json={"akousma_id": spec_id, "projection": "full", "include_audio": True},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Spectral-retained", resp.json()["detail"])

        # Metadata-only export (include_audio=False) still succeeds cleanly.
        meta_resp = self.client.post(
            "/api/auditum/export",
            json={"akousma_id": spec_id, "projection": "full", "include_audio": False},
        )
        self.assertEqual(meta_resp.status_code, 200, meta_resp.text)

    @unittest.skipUnless(VECTORS_DIR.is_dir(), "auditum-record conformance vectors not present")
    def test_external_tier0_conformance_vectors_and_negative_rejections(self) -> None:
        positive_names = [
            "pos-01-minimal-tier0-bare.auditum",
            "pos-02-bioacoustics-audiomoth-birdnet-redacted.auditum",
            "pos-04-decision-only-refusal.auditum",
            "pos-06-plural-disagreement-fork.auditum",
            "pos-07-pruned-ancestor-forgetting.auditum",
            "pos-08-ed25519-signed-chain.auditum",
        ]
        imported_ids: dict[str, str] = {}
        for name in positive_names:
            raw = (VECTORS_DIR / name).read_bytes()
            resp = self.client.post(
                "/api/auditum/import",
                content=raw,
                headers={"Content-Type": "application/vnd.auditum+zip"},
            )
            self.assertEqual(resp.status_code, 200, f"{name}: {resp.text}")
            data = resp.json()
            self.assertFalse(data["is_sfl_akousma"], name)
            self.assertIsNone(data["akousma_id"], name)
            imported_ids[name] = data["genesis_id"]

        listed = self.client.get("/api/auditum", params={"is_sfl_akousma": "false"}).json()
        self.assertEqual(listed["total"], len(positive_names))

        # Inspect pos-02 AudioMoth + BirdNET external Tier 0 archive (zero SFL fields).
        birdnet_gid = imported_ids["pos-02-bioacoustics-audiomoth-birdnet-redacted.auditum"]
        birdnet_detail = self.client.get(f"/api/auditum/{birdnet_gid}").json()
        self.assertFalse(birdnet_detail["is_sfl_akousma"])
        self.assertEqual(birdnet_detail["projection"], "redacted")
        self.assertNotIn("org.sonicfieldlabs.akousma/1", birdnet_detail["profiles"])

        # If pos-02 has embedded released audio, verify HTTP Range playback works directly.
        embedded = [m for m in birdnet_detail["media"] if m.get("status") == "embedded"]
        if embedded:
            mid = embedded[0]["id"]
            if embedded[0]["playable"]:
                r = self.client.get(
                    f"/api/auditum/{birdnet_gid}/media/{mid}",
                    headers={"Range": "bytes=0-15"},
                )
                self.assertEqual(r.status_code, 206, r.text)
                self.assertEqual(len(r.content), 16)

        # Inspect pos-04 refusal vector (no audio playable).
        refusal_gid = imported_ids["pos-04-decision-only-refusal.auditum"]
        refusal_detail = self.client.get(f"/api/auditum/{refusal_gid}").json()
        for m in refusal_detail["media"]:
            self.assertFalse(m["playable"])
            play_resp = self.client.get(f"/api/auditum/{refusal_gid}/media/{m['id']}")
            self.assertIn(play_resp.status_code, (403, 404))

        # Verify negative conformance vectors fail closed on import.
        for neg_name in (
            "neg-01-compressed-mimetype.auditum",
            "neg-04-tampered-ancestor-hash.auditum",
            "neg-09-packed-ephemeral-local.auditum",
            "neg-10-unreleased-nonlocal-audio.auditum",
        ):
            neg_raw = (VECTORS_DIR / neg_name).read_bytes()
            neg_resp = self.client.post(
                "/api/auditum/import",
                content=neg_raw,
                headers={"Content-Type": "application/vnd.auditum+zip"},
            )
            self.assertEqual(neg_resp.status_code, 400, f"{neg_name} should be rejected")

        # Verify concurrent revocation (pos-14): 'research' was concurrently revoked -> 403,
        # while 'public' remains actively released -> 206!
        rev_path = VECTORS_DIR / "pos-14-concurrent-revocation.auditum"
        if rev_path.is_file():
            rev_imp = self.client.post(
                "/api/auditum/import",
                content=rev_path.read_bytes(),
                headers={"Content-Type": "application/vnd.auditum+zip"},
            )
            self.assertEqual(rev_imp.status_code, 200, rev_imp.text)
            rev_gid = rev_imp.json()["genesis_id"]
            self.assertEqual(self.client.get(f"/api/auditum/{rev_gid}/media/m0?audience=public").status_code, 403)
            with open_store() as host:
                summary, _, _, layers, _ = host.verified_auditum(rev_gid)
                receipts = [lid for lid, item in layers.items() if item.get("subtype") == "media_release"]
                for audience in ("public", "research"):
                    host.approve_auditum_media(summary["archive_sha256"], audience=audience, receipt_ids=receipts)
            rev_detail = self.client.get(f"/api/auditum/{rev_gid}?audience=public").json()
            m0 = next(m for m in rev_detail["media"] if m.get("id") == "m0")
            self.assertIn("research", m0.get("revoked_audiences", []))
            self.assertIn("public", m0.get("active_audiences", []))
            self.assertEqual(
                self.client.get(f"/api/auditum/{rev_gid}/media/m0", params={"audience": "research"}).status_code,
                403,
            )
            ok_pub = self.client.get(
                f"/api/auditum/{rev_gid}/media/m0",
                params={"audience": "public"},
                headers={"Range": "bytes=0-15"},
            )
            self.assertEqual(ok_pub.status_code, 206, ok_pub.text)
            self.assertEqual(len(ok_pub.content), 16)

        # Verify expiring release (pos-13): once evaluated past expires_at -> PermissionError!
        exp_path = VECTORS_DIR / "pos-13-expiring-release.auditum"
        if exp_path.is_file():
            exp_imp = self.client.post(
                "/api/auditum/import",
                content=exp_path.read_bytes(),
                headers={"Content-Type": "application/vnd.auditum+zip"},
            )
            self.assertEqual(exp_imp.status_code, 400, exp_imp.text)
            self.assertIn("Stale", exp_imp.text)
            with tempfile.TemporaryDirectory() as directory, akousma.AkousmataStore(directory) as store:
                exp_gid = import_auditum(store, exp_path.read_bytes())["genesis_id"]
                summary, _, _, layers, _ = store.verified_auditum(exp_gid)
                receipts = [lid for lid, item in layers.items() if item.get("subtype") == "media_release"]
                store.approve_auditum_media(summary["archive_sha256"], audience="research", receipt_ids=receipts)
                resolve_auditum_media(store, exp_gid, "m0", audience="research", now_utc=datetime(2026, 12, 27, 9, 30, tzinfo=timezone.utc))
                with self.assertRaises(PermissionError):
                    resolve_auditum_media(
                        store,
                        exp_gid,
                        "m0",
                        audience="research", now_utc=datetime(2026, 12, 27, 10, tzinfo=timezone.utc),
                    )

    def test_ephemeral_local_media_is_refused(self) -> None:
        # Build a valid unpacked/packed archive whose media status is ephemeral_local (metadata-only).
        with tempfile.TemporaryDirectory() as work_tmp:
            bundle = Path(work_tmp) / "ephem.auditum.d"
            auditum.init_bundle(
                bundle,
                subject="ephemeral sample",
                created_at="2026-07-10T00:00:00Z",
                media_entries=[{
                    "id": "m0",
                    "status": "ephemeral_local",
                    "absence_kind": "not_retained",
                    "attributed_to": "local-capture",
                }],
                media_absence={"absence_kind": "not_retained", "attributed_to": "local-capture"},
                overwrite=True,
            )
            packed = Path(work_tmp) / "ephem.auditum"
            auditum.pack(bundle, packed, overwrite=True, verify_signatures=False)
            raw = packed.read_bytes()

        with open_store() as store:
            imp = import_auditum(store, raw)
            gid = imp["genesis_id"]
            with self.assertRaises(PermissionError):
                resolve_auditum_media(store, gid, "m0")
            info = inspect_auditum(store, gid)
            self.assertIsNotNone(info)
            self.assertFalse(info["media"][0]["playable"])

        http_play = self.client.get(f"/api/auditum/{gid}/media/m0")
        self.assertEqual(http_play.status_code, 403)

    def test_monotonic_forgetting_refuses_resurrection(self) -> None:
        # 1. Export SFL akousma, forget it, then attempt to re-import its .auditum -> MUST refuse.
        with open_store() as store:
            exported = export_auditum(store, self.parent_id, projection="full", include_audio=False)
            archive_bytes = exported["archive_bytes"]
            store.forget_with_receipt(self.parent_id, actor="owner", reason="withdrawn")

        refused = self.client.post(
            "/api/auditum/import",
            content=archive_bytes,
            headers={"Content-Type": "application/vnd.auditum+zip"},
        )
        self.assertEqual(refused.status_code, 400)
        self.assertIn("forgetting", refused.json()["detail"].lower())

        # 2. Import an external Tier 0 archive, forget by genesis_id, then re-import -> MUST refuse.
        if VECTORS_DIR.is_dir():
            bare = (VECTORS_DIR / "pos-01-minimal-tier0-bare.auditum").read_bytes()
            first = self.client.post(
                "/api/auditum/import",
                content=bare,
                headers={"Content-Type": "application/vnd.auditum+zip"},
            )
            self.assertEqual(first.status_code, 200, first.text)
            gid = first.json()["genesis_id"]
            with open_store() as store:
                receipt = store.forget_auditum(gid, actor="owner", reason="tier0 forgotten")
                self.assertIsNotNone(receipt)
            resurrect = self.client.post(
                "/api/auditum/import",
                content=bare,
                headers={"Content-Type": "application/vnd.auditum+zip"},
            )
            self.assertEqual(resurrect.status_code, 400)
            self.assertIn("forgetting", resurrect.json()["detail"].lower())

    def test_rule7_overlay_immutability_on_curation_and_relations(self) -> None:
        with open_store() as store:
            canonical_before = store.get(self.parent_id)
            sha_before = store.record_sha256(self.parent_id)
            self.assertIsNotNone(canonical_before)
            self.assertIsNotNone(sha_before)

        # Curate via PATCH /api/records/{id} and /curation.
        r1 = self.client.patch(
            f"/api/records/{self.parent_id}",
            json={"summary": "harbor rain, revised label", "tags": ["harbor", "dawn"], "annotations": {"curator": "v1"}},
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertIn("overlay_id", r1.json())
        self.assertEqual(r1.json()["record"]["summary"], "harbor rain, revised label")
        self.assertEqual(r1.json()["record"]["tags"], ["harbor", "dawn"])
        self.assertEqual(r1.json()["record"]["annotations"]["curator"], "v1")
        self.assertIn("edited_at", r1.json()["record"]["extensions"]["akousmata.app"])

        # Add relation via POST /api/records/{id}/relations.
        r2 = self.client.post(
            f"/api/records/{self.parent_id}/relations",
            json={"type": "series_with", "target_akousma_id": self.child_id, "note": "same morning"},
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertIn("overlay_id", r2.json())

        # Verify GET /api/records/{id} reflects effective state + exposes overlays + canonical digest.
        detail = self.client.get(f"/api/records/{self.parent_id}").json()
        self.assertEqual(detail["record"]["summary"], "harbor rain, revised label")
        self.assertEqual(detail["card"]["summary"], "harbor rain, revised label")
        self.assertEqual(detail["overlay_count"], 2)
        self.assertEqual(len(detail["overlays"]), 2)
        self.assertEqual(detail["canonical_record_sha256"], sha_before)
        self.assertIn("series_with", {link["type"] for link in detail["related"]})

        # Verify GET /api/records list reflects overlay summary in card.
        cards_by_id = {c["akousma_id"]: c for c in self.client.get("/api/records").json()["records"]}
        self.assertEqual(cards_by_id[self.parent_id]["summary"], "harbor rain, revised label")

        # Delete relation via DELETE /api/records/{id}/relations (also append-only overlay!).
        r3 = self.client.delete(
            f"/api/records/{self.parent_id}/relations",
            params={"type": "series_with", "target_akousma_id": self.child_id},
        )
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertIn("overlay_id", r3.json())
        detail_after_del = self.client.get(f"/api/records/{self.parent_id}").json()
        self.assertNotIn("series_with", {link["type"] for link in detail_after_del["related"]})
        self.assertEqual(detail_after_del["overlay_count"], 3)

        # RULE 7 PROOF: canonical store.get(id) and SHA-256 are BYTE-FOR-BYTE UNCHANGED!
        with open_store() as store:
            canonical_after = store.get(self.parent_id)
            sha_after = store.record_sha256(self.parent_id)
            self.assertEqual(sha_after, sha_before)
            self.assertEqual(canonical_after, canonical_before)
            self.assertEqual(canonical_after["summary"], "harbor rain at dawn")
            self.assertEqual(canonical_after["tags"], ["harbor", "rain"])

            # Verify derivatives._policy_digest stays pinned to canonical record.
            from akousmata_app.derivatives import _policy_digest

            self.assertEqual(
                _policy_digest(canonical_after, {"frames": 1}),
                _policy_digest(canonical_before, {"frames": 1}),
            )

            # Verify exporting the curated record preserves overlays as annotation layers.
            exp = export_auditum(store, self.parent_id, projection="full", include_audio=False)
            out_path = Path(self.tmp.name) / "with-overlays.auditum"
            out_path.write_bytes(exp["archive_bytes"])
            rep = auditum.verify(out_path, verify_signatures=False)
            self.assertTrue(rep.ok, rep.errors)
            self.assertGreaterEqual(rep.layer_count, 4)

    def test_cross_store_import_akousma_and_request_boundaries(self) -> None:
        # Export full SFL record with audio from primary store, then import with import_akousma=True
        # into a brand-new target store and verify lossless akousma + audio recovery.
        with open_store() as src:
            exp = export_auditum(src, self.parent_id, projection="full", include_audio=True)
            archive_bytes = exp["archive_bytes"]

        with tempfile.TemporaryDirectory() as dst_tmp:
            with akousma.AkousmataStore(dst_tmp) as dst:
                with self.assertRaises(PermissionError):
                    import_auditum(dst, archive_bytes, import_akousma=True)
                self.assertIsNone(dst.get(self.parent_id))
                self.assertEqual(dst.list_auditums(), [])
                dst.approve_auditum_media(exp["sha256"], audience="owner_local", local_snapshot=True)
                imp = import_auditum(dst, archive_bytes, import_akousma=True)
                self.assertTrue(imp["imported"])
                self.assertEqual(imp["akousma_id"], self.parent_id)
                recovered = dst.get(self.parent_id)
                self.assertIsNotNone(recovered)
                self.assertEqual(recovered["summary"], "harbor rain at dawn")
                self.assertEqual(recovered["location"]["lat"], 6.2442)
                resolved = resolve_auditum_media(dst, imp["genesis_id"], "m0")
                self.assertEqual(resolved["byte_length"], len(self.wav_bytes))
                self.assertTrue(resolved["aligned_64"])

        # RequestBoundary rejects foreign Origin on mutating /api/auditum endpoints.
        for path in ("/api/auditum/export", "/api/auditum/import"):
            resp = self.client.post(path, json={}, headers={"Origin": "https://foreign.invalid"})
            self.assertEqual(resp.status_code, 403, path)

        # Oversized import returns 413 cleanly.
        with patch("akousmata_app.auditum_io.MAX_AUDITUM_IMPORT_BYTES", 64):
            too_big = self.client.post(
                "/api/auditum/import",
                content=b"x" * 128,
                headers={"Content-Type": "application/vnd.auditum+zip"},
            )
            self.assertEqual(too_big.status_code, 413)

    def test_strict_options_ranges_and_forget_after_import(self):
        with open_store() as store:
            exported = export_auditum(store, self.parent_id)
            raw = exported["archive_bytes"]
            gid = import_auditum(store, raw)["genesis_id"]
        route = f"/api/auditum/{gid}"
        media = route + "/media/m0"
        for endpoint in ("/api/auditum", route, media):
            self.assertEqual(self.client.get(endpoint, headers={"Host": "foreign.invalid"}).status_code, 400)
        for spec in ("+1-3", "1_0-", "-0", "1- 2", "1-2,4-5", "0-+2", "--2"):
            response = self.client.get(media, headers={"Range": "bytes=" + spec})
            self.assertEqual(response.status_code, 416)
            self.assertEqual(response.headers["Content-Range"], f"bytes */{len(self.wav_bytes)}")
        for key in ("verify_signatures", "import_akousma"):
            for value in ("false", 1, None):
                response = self.client.post("/api/auditum/import", json={
                    "archive_base64": base64.b64encode(raw).decode(), key: value})
                self.assertEqual(response.status_code, 400)
            response = self.client.post(f"/api/auditum/import?{key}=true", json={
                "archive_base64": base64.b64encode(raw).decode(), key: False})
            self.assertEqual(response.status_code, 400)
        for value in ("false", 0, None):
            self.assertEqual(self.client.post("/api/auditum/export", json={
                "akousma_id": self.parent_id, "include_audio": value}).status_code, 422)
        with open_store() as store:
            store.forget(self.parent_id)
        self.assertEqual(self.client.get("/api/auditum").json()["records"], [])
        for endpoint in (route, media):
            self.assertEqual(self.client.get(endpoint).status_code, 404)
        self.assertEqual(self.client.post("/api/auditum/import", content=raw,
                                          headers={"Content-Type": "application/octet-stream"}).status_code, 400)

    def test_manual_account_isolation_and_explicit_absence(self):
        from akousma.auditum_bridge import auditum_to_akousma
        from akousmata_app.records import create_manual_memory

        with open_store() as store:
            record = create_manual_memory(
                store, summary="sensitive-title", notes="sensitive-notes", place="sensitive-place", heard=False,
                human_profile={"listener_id": "sensitive-listener", "privacy": "private"},
            )
            rid = record["akousma_id"]
            with self.assertRaisesRegex(ValueError, "consent"):
                export_auditum(store, rid, projection="redacted", include_audio=False)
            record["provenance"]["consent_status"] = "owned"
            store.put(record)
            full = export_auditum(store, rid, include_audio=False)["archive_bytes"]
            self.assertEqual(auditum_to_akousma(full, verify_legacy_digest=True), record)
            redacted = export_auditum(store, rid, projection="redacted", include_audio=False,
                                       strip_audiences=["another"])["archive_bytes"]
            path = Path(self.tmp.name) / "manual.auditum"
            path.write_bytes(redacted)
            c = auditum.load_container(path)
            content = b"".join(c.payloads.values())
            self.assertNotIn(b"sensitive-", content)
            self.assertIn(b'"confirmed":false', content)
            self.assertNotIn(b'"basis":"observed"', content)
            self.assertNotIn(b"owner_listener_id", content)

    def test_manual_edits_stay_local_across_consent_and_locator_transitions(self):
        from akousmata_app import records

        root = Path(self.tmp.name)
        with open_store() as source, open_store(root / "second") as second, open_store(root / "third") as third:
            account = records.create_manual_memory(
                source, summary="private-base", notes="private-notes", heard=False,
                human_profile={"listener_id": "private-listener", "privacy": "private"},
            )
            rid = account["akousma_id"]
            records.update_record_with_overlay(source, rid, {
                "summary": "private-edited", "annotations": {"notes": "private-new-notes",
                "place": "private-place", "listener": "private-identity"},
            }, actor="private-actor")
            self.assertEqual(source.get(rid), account)
            records.set_consent(source, rid, "owned", "reviewed")
            for projection in ("redacted", "absent"):
                path = root / (projection + ".auditum")
                path.write_bytes(export_auditum(source, rid, projection=projection, include_audio=False)["archive_bytes"])
                self.assertNotIn(b"private-", b"".join(auditum.load_container(path).payloads.values()))
            item = akousma.new_akousma(audio={"asset_id": "inert", "uri": "file:///capture.wav"},
                                       originating_app="oida")
            other = source.put(item)
            records.update_record(source, other, {"summary": "updated"})
            records.set_consent(source, other, "owned")
            for sender, target in ((source, second), (second, third)):
                for identifier in (rid, other):
                    raw = export_auditum(sender, identifier, include_audio=False)["archive_bytes"]
                    import_auditum(target, raw, import_akousma=True)
                    self.assertEqual(target.list_overlays(identifier), source.list_overlays(identifier))
                self.assertNotIn("uri", target.get(other)["audio"])
                self.assertEqual(records.effective_record(target, other)["summary"], "updated")
                self.assertEqual(records.effective_record(target, rid)["summary"], "private-edited")
                self.assertEqual(records.effective_record(target, rid)["annotations"]["notes"], "private-new-notes")

    def test_open_store_forgets_archive_only_alias_or_genesis(self):
        root = Path(self.tmp.name)
        with open_store() as store:
            for key in ("genesis", "alias"):
                directory = root / key
                alias = "archive-only-" + key
                auditum.init_bundle(directory, subject="External account " + key,
                                    logical_ids=["urn:sfl:akousma:one-" + key, "urn:sfl:akousma:" + alias])
                raw = auditum.pack(directory, root / (key + ".auditum")).read_bytes()
                summary = import_auditum(store, raw)["summary"]
                gid = summary["genesis_id"]
                identity = gid if key == "genesis" else alias
                path = store.root / summary["archive_path"]
                self.assertIsNone(store.get(identity))
                store.conn.execute("BEGIN")
                self.assertTrue(store.forget(identity))
                self.assertTrue(store.conn.in_transaction)
                self.assertTrue(path.is_file())
                store.conn.rollback()
                self.assertEqual(store.read_auditum_bytes(gid), raw)
                self.assertTrue(store.forget(identity))
                self.assertFalse(path.exists())
                self.assertFalse(store.forget(identity))
                self.assertEqual(len(store.forgetting_receipts(identity)), 1)
                self.assertIsNone(inspect_auditum(store, gid))
                with self.assertRaises(ValueError):
                    import_auditum(store, raw)

    def test_watcher_and_effective_cursor_include_backdated_import_and_edit(self):
        from akousma.auditum_bridge import akousma_to_auditum
        from akousmata_app import records, watcher

        watcher._save_cursor("2025-01-01T00:00:00Z", "old")
        start = watcher.run_once(batch_size=1)["cursor"]["sequence"]
        with open_store() as store:
            record = akousma.new_akousma(audio={"asset_id": "historical"}, originating_app="oida")
            record["created_at"] = "2020-01-01T00:00:00Z"
            rid = record["akousma_id"]
            import_auditum(store, akousma_to_auditum(record), import_akousma=True)
            after_import = store.change_sequence()
            records.update_record(store, rid, {"summary": "new historical title"})
            self.assertEqual([c["event"] for c in store.changes_since(start)], ["record", "archive", "overlay"])
            for cursor in (start, after_import):
                [(end, effective)] = store.changed_since(cursor, with_sequence=True, limit=1)
                self.assertEqual(effective["summary"], "new historical title")
                self.assertEqual(end, store.change_sequence())
                self.assertEqual(store.changed_since(end), [])
        self.assertEqual(watcher.run_once(batch_size=1)["cursor"]["sequence"], end)
        self.assertEqual(watcher.run_once(batch_size=1)["ingested"], 0)
        self.assertIn("new historical title", (Path(self.tmp.name) / "wiki/records" / (rid + ".md")).read_text())

    def test_archive_spectral_policy_missing_record_and_legacy_grant(self):
        import time
        from akousma.auditum_bridge import akousma_to_auditum
        from akousmata_app import derivatives

        with open_store() as store:
            record = store.get(self.parent_id)
            record["akousma_id"] = akousma.new_id("akm")
            record["extensions"]["oida.spectral"] = {"bundle_id": "spectral-fixture"}
            raw = akousma_to_auditum(record, store=store)
            gid = import_auditum(store, raw)["genesis_id"]
            store.approve_auditum_media(hashlib.sha256(raw).hexdigest(), audience="owner_local", local_snapshot=True)
            self.assertFalse(inspect_auditum(store, gid)["media"][0]["playable"])
            with self.assertRaises(PermissionError):
                resolve_auditum_media(store, gid, "m0")
            store.put(record)
            derivatives._tables(store)
            issued = derivatives._policy_digest(record, record["extensions"]["oida.spectral"])
            store.conn.execute("INSERT INTO akousmata_derivative_grants VALUES (?,?,?,?)",
                               (record["akousma_id"], issued, time.time()+3600, "reauthorization_required"))
            store.conn.commit()
            with self.assertRaisesRegex(PermissionError, "reauthorization"):
                resolve_auditum_media(store, gid, "m0")
            self.assertFalse(inspect_auditum(store, gid)["media"][0]["playable"])

    def test_effective_search_wiki_relations_and_sequence(self):
        from akousmata_app import records, relation_index, watcher, wiki
        from akousma.auditum_bridge import akousma_to_auditum

        watcher.run_once(batch_size=1)
        with open_store() as store:
            before = store.get(self.parent_id)
            records.update_record(store, self.parent_id, {"tags": ["new-tag"], "summary": "curated title"})
            records.add_relation(store, self.parent_id, "series_with", self.child_id, "first relation")
            records.add_relation(store, self.parent_id, "compares_with", self.child_id, "second relation")
            historical = akousma.new_akousma(audio={"asset_id": "old"}, originating_app="oida",
                                             tags=["new-tag"], summary="older recording")
            historical["created_at"] = "2001-01-01T00:00:00Z"
            import_auditum(store, akousma_to_auditum(historical), import_akousma=True)
            self.assertEqual(records.list_records(store, text="curated title", limit=1)[0]["akousma_id"], self.parent_id)
            self.assertEqual(records.list_records(store, tag="new-tag", offset=1, limit=1)[0]["akousma_id"],
                             historical["akousma_id"])
            self.assertEqual(records.list_records(store, tag="rain"), [])
            self.assertEqual(records.list_records(store, text="harbor rain at dawn"), [])
            self.assertIn("curated title", wiki.tag_page(store, "new-tag"))
            self.assertNotIn(self.parent_id, wiki.tag_page(store, "rain"))
            first = relation_index.page(store, self.child_id, limit=1)
            self.assertEqual(first["total"], 2)
            self.assertEqual(first["edges"][0]["direction"], "incoming")
            self.assertEqual(relation_index.page(store, self.parent_id)["total"], 2)
            records.remove_relation(store, self.parent_id, "series_with", self.child_id)
            with self.assertRaises(RuntimeError):
                relation_index.page(store, self.child_id, limit=1, cursor=first["next_cursor"])
            self.assertEqual(relation_index.page(store, self.child_id, rel_type="series_with")["total"], 0)
            self.assertEqual(relation_index.page(store, self.parent_id)["total"], 1)
            self.assertEqual(store.get(self.parent_id), before)
            sequence = store.change_sequence()
        result = watcher.run_once(batch_size=1)
        self.assertEqual(result["cursor"]["sequence"], sequence)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(watcher.run_once(batch_size=1)["ingested"], 0)
        root = Path(self.tmp.name) / "wiki"
        self.assertIn("curated title", (root / "records" / (self.parent_id + ".md")).read_text())
        self.assertIn("older recording", (root / "index.md").read_text())
        self.assertNotIn(self.parent_id, (root / "tags/rain.md").read_text())

    def test_set_consent_restricted_blocks_archive_detail_and_media_playback(self):
        from akousmata_app.records import set_consent

        with open_store() as store:
            exp = export_auditum(store, self.parent_id, projection="full", include_audio=True)
            imp = import_auditum(store, exp["archive_bytes"])
            gid = imp["genesis_id"]
            store.approve_auditum_media(
                imp["archive_sha256"], audience="owner_local", local_snapshot=True
            )

        # Before restriction: detail marks playable=True and media endpoint serves full WAV bytes
        before_detail = self.client.get(f"/api/auditum/{gid}")
        self.assertEqual(before_detail.status_code, 200)
        self.assertTrue(before_detail.json()["media"][0]["playable"])
        self.assertIn("media_url", before_detail.json()["media"][0])
        before_media = self.client.get(f"/api/auditum/{gid}/media/m0")
        self.assertEqual(before_media.status_code, 200)
        self.assertEqual(before_media.content, self.wav_bytes)

        # Restrict canonical consent -> both detail and media playback must refuse immediately
        with open_store() as store:
            set_consent(store, self.parent_id, "restricted", "withdrawn by steward")

        after_detail = self.client.get(f"/api/auditum/{gid}")
        self.assertEqual(after_detail.status_code, 200)
        media_item = after_detail.json()["media"][0]
        self.assertFalse(media_item["playable"])
        self.assertNotIn("media_url", media_item)
        self.assertIn("restricts audio playback", media_item.get("playback_denial", ""))

        after_media = self.client.get(f"/api/auditum/{gid}/media/m0")
        self.assertEqual(after_media.status_code, 403)
        self.assertNotIn(self.wav_bytes[:16], after_media.content)


if __name__ == "__main__":
    unittest.main()
