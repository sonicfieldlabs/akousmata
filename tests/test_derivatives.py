# Fixture copies from sonicfieldlabs/earworm at c35bf9f6ad021d4aae7944840389ed6b64c6c844.
# Their MPL-2.0 license is retained in fixtures/earworm/LICENSE.
import hashlib
import io
import json
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from akousma import AkousmataStore, new_akousma

from akousmata_app import derivatives, watcher
from akousmata_app.derivatives import inspect_numeric, retain_numeric, resolve_numeric
from akousmata_app.records import resolve_audio_path
from akousmata_app.spectral_store import SpectralStore


def encoded(values):
    stream = io.BytesIO()
    np.save(stream, values, allow_pickle=False)
    return stream.getvalue()


def test_roundtrip_and_shared_content_identity(tmp_path):
    data = encoded(np.ones((8, 3), dtype=np.complex64))
    first = retain_numeric(tmp_path, data)
    assert retain_numeric(tmp_path, data) == first
    actual, metadata = resolve_numeric(tmp_path, first['object_ref'])
    assert actual == data
    assert metadata['expanded_bytes'] == 192
    assert list((tmp_path / 'objects').iterdir()) == [tmp_path / 'objects' / (first['sha256'] + '.npy')]


def test_truncation_trailing_bytes_nonfinite_and_paths(tmp_path):
    data = encoded(np.ones(8, dtype=np.float32))
    for bad in (data[:-1], data + b'extra', encoded(np.array([np.nan]))):
        with pytest.raises(ValueError):
            inspect_numeric(bad)
    for ref in ('file:///tmp/object.npy', 'akousmata://objects/../private.npy'):
        with pytest.raises(ValueError):
            resolve_numeric(tmp_path, ref)


def test_corrupt_and_symlinked_objects_are_refused(tmp_path):
    data = encoded(np.ones(8, dtype=np.float32))
    metadata = retain_numeric(tmp_path, data)
    path = tmp_path / 'objects' / (metadata['sha256'] + '.npy')
    path.write_bytes(encoded(np.zeros(8, dtype=np.float32)))
    with pytest.raises(ValueError):
        resolve_numeric(tmp_path, metadata['object_ref'])
    with pytest.raises(ValueError):
        retain_numeric(tmp_path, data)
    path.unlink()
    target = tmp_path / 'outside.npy'
    target.write_bytes(data)
    path.symlink_to(target)
    with pytest.raises(ValueError):
        resolve_numeric(tmp_path, metadata['object_ref'])


def test_hostile_header_rejected_before_array_load(monkeypatch):
    stream = io.BytesIO()
    np.lib.format.write_array_header_1_0(stream, dict(descr='<f8', fortran_order=False, shape=(2**40,)))
    monkeypatch.setattr(np, 'load', lambda *a, **k: pytest.fail('must not allocate from hostile header'))
    with pytest.raises(ValueError):
        inspect_numeric(stream.getvalue())


def test_record_grant_required_and_expiry_is_checked(tmp_path):
    from akousmata_app.derivatives import grant_derivatives, read_derivative
    root = Path(__file__).parent / 'fixtures/earworm'
    record = json.loads((root / 'evolution/research.json').read_text())
    bundle = json.loads((root / 'spectral/bundle.json').read_text())
    record['schema_version'] = '1.8.0'
    bundle['record_ref'] = record['akousma_id']
    payload = encoded(np.ones((2, 2), dtype=np.complex64))
    metadata = retain_numeric(tmp_path, payload)
    bundle['views'][0].update({k: v for k, v in metadata.items() if k != 'content_type'})
    record['extensions']['oida.spectral'] = bundle
    with AkousmataStore(tmp_path) as store:
        store.put(record, supported_versions=['1.8.0'],
                  resolve_object=lambda ref: metadata, resolve_representation=lambda ref: bundle)
        with pytest.raises(ValueError):
            read_derivative(store, record['akousma_id'], 'view:1')
        with pytest.raises(ValueError):
            grant_derivatives(store, record['akousma_id'], memory='record',
                              derivatives_permitted=True, expires_at=time.time() + 60)
        grant_derivatives(store, record['akousma_id'], memory='record_audio',
                          derivatives_permitted=True, expires_at=time.time() + 60)
        assert read_derivative(store, record['akousma_id'], 'view:1') == payload
        from copy import deepcopy
        from akousmata_app.derivatives import reconcile_derivatives
        other = deepcopy(record)
        other['akousma_id'] = 'record-shared-spectral'
        other_bundle = other['extensions']['oida.spectral']
        other_bundle['record_ref'] = other['akousma_id']
        store.put(other, supported_versions=['1.8.0'], resolve_object=lambda ref: metadata,
                  resolve_representation=lambda ref: other_bundle)
        grant_derivatives(store, other['akousma_id'], memory='record_audio',
                          derivatives_permitted=True, expires_at=time.time() + 60)
        store.forget_with_receipt(record['akousma_id'])
        assert reconcile_derivatives(store)['removed_objects'] == 0
        assert read_derivative(store, other['akousma_id'], 'view:1') == payload
        store.conn.execute('UPDATE akousmata_derivative_grants SET expires_at=0')
        store.conn.commit()
        with pytest.raises(ValueError):
            read_derivative(store, other['akousma_id'], 'view:1')
        assert reconcile_derivatives(store)['removed_objects'] == 1
        assert not list((tmp_path / 'objects').glob('*.npy'))


def test_publication_rollback_and_crash_recovery(tmp_path):
    from akousmata_app.derivatives import publish_bundle, recover_derivatives, read_derivative
    root = Path(__file__).parent / 'fixtures/earworm'
    record = json.loads((root / 'evolution/research.json').read_text())
    bundle = json.loads((root / 'spectral/bundle.json').read_text())
    record['schema_version'] = '1.8.0'
    bundle['record_ref'] = record['akousma_id']
    record['extensions']['oida.spectral'] = bundle
    payload = encoded(np.ones((2, 2), dtype=np.complex64))
    with AkousmataStore(tmp_path) as store:
        options = dict(memory='record_audio', derivatives_permitted=True,
                       expires_at=time.time()+60, resolve_representation=lambda ref: bundle)
        with pytest.raises(InterruptedError):
            publish_bundle(store, record, {'view:1': payload}, cancelled=lambda: True, **options)
        assert store.get(record['akousma_id']) is None
        assert not list((tmp_path / 'objects').glob('*.npy'))
        checks = iter([False, True])
        with pytest.raises(InterruptedError):
            publish_bundle(store, record, {'view:1': payload}, cancelled=lambda: next(checks), **options)
        assert store.get(record['akousma_id']) is None
        assert not list((tmp_path / 'objects').glob('*.npy'))
        # A crash before SQLite commit leaves only an owned staging journal.
        orphan = retain_numeric(tmp_path, payload)
        (tmp_path / '.spectral-transactions' / 'uncommitted.json').write_text(json.dumps({'created':[orphan['sha256']+'.npy']}))
        recover_derivatives(store)
        assert not list((tmp_path / 'objects').glob('*.npy'))
        published = publish_bundle(store, record, {'view:1': payload}, **options)
        assert read_derivative(store, record['akousma_id'], 'view:1') == payload
        name = published['extensions']['oida.spectral']['views'][0]['sha256'] + '.npy'
        (tmp_path / '.spectral-transactions' / 'crash.json').write_text(json.dumps({'created':[name]}))
        recover_derivatives(store)
        assert read_derivative(store, record['akousma_id'], 'view:1') == payload


def test_open_store_recovers_only_what_an_interrupted_publication_left(tmp_path, monkeypatch):
    from akousmata_app.paths import open_store, spectral_recovery_pending

    calls = []
    monkeypatch.setattr(derivatives, 'recover_derivatives', lambda store: calls.append(store.root))
    # The journal folder outlives every publication; by itself it asks for nothing.
    (tmp_path / '.spectral-transactions').mkdir()
    (tmp_path / 'objects' / 'ab').mkdir(parents=True)
    assert not spectral_recovery_pending(tmp_path)
    open_store(tmp_path).close()
    assert calls == []
    # A journal asks for recovery.
    (tmp_path / '.spectral-transactions' / 'crash.json').write_text('{"created": []}')
    assert spectral_recovery_pending(tmp_path)
    open_store(tmp_path).close()
    assert len(calls) == 1
    # So does a staged object, at the top level or under a source shard.
    (tmp_path / '.spectral-transactions' / 'crash.json').unlink()
    (tmp_path / 'objects' / 'ab' / '.spectral-x1').write_bytes(b'staged')
    assert spectral_recovery_pending(tmp_path)
    open_store(tmp_path).close()
    assert len(calls) == 2


def test_top_level_covenant_change_invalidates_derivative_grant(tmp_path):
    from akousma import covenant as build_covenant
    from akousmata_app.derivatives import grant_derivatives, read_derivative

    root = Path(__file__).parent / 'fixtures/earworm'
    record = json.loads((root / 'evolution/research.json').read_text())
    bundle = json.loads((root / 'spectral/bundle.json').read_text())
    record['schema_version'] = '1.8.0'
    bundle['record_ref'] = record['akousma_id']
    payload = encoded(np.ones((2, 2), dtype=np.complex64))
    metadata = retain_numeric(tmp_path, payload)
    bundle['views'][0].update({k: v for k, v in metadata.items() if k != 'content_type'})
    record['extensions']['oida.spectral'] = bundle
    record['covenant'] = build_covenant('river-covenant/1', sha256_hex='b' * 64)

    with AkousmataStore(tmp_path) as store:
        store.put(record, supported_versions=['1.8.0'],
                  resolve_object=lambda ref: metadata, resolve_representation=lambda ref: bundle)
        grant_derivatives(store, record['akousma_id'], memory='record_audio',
                          derivatives_permitted=True, expires_at=time.time() + 60)
        assert read_derivative(store, record['akousma_id'], 'view:1') == payload
        # Tightening the top-level covenant must invalidate the existing derivative grant.
        record['covenant'] = build_covenant(
            'river-covenant/2',
            sha256_hex='c' * 64,
            withheld=[{'rule': 'do_not_reveal', 'subject': 'spectral-detail', 'count': 1}],
        )
        store.put(record, supported_versions=['1.8.0'],
                  resolve_object=lambda ref: metadata, resolve_representation=lambda ref: bundle)
        with pytest.raises(ValueError, match='stale'):
            read_derivative(store, record['akousma_id'], 'view:1')
        assert derivatives.reconcile_derivatives(store)['removed_objects'] == 1


def _retained_pair(store, *, legacy=True, with_covenant=True):
    """Seed a temporary store with both grant-owned object types."""
    source = io.BytesIO()
    sf.write(source, np.zeros(48000), 48000, format="WAV")
    uri = store.put_audio(source.getvalue())
    source_hash = hashlib.sha256(source.getvalue()).hexdigest()
    record = new_akousma(
        audio={"asset_id": source_hash, "uri": uri, "content_hash": source_hash},
        originating_app="oida",
        covenant={"id": "river/1"} if with_covenant else None,
    )
    rid = record["akousma_id"]
    record["schema_version"] = "1.8.0"
    record["provenance"]["consent_status"] = "owned"
    bundle = json.loads((Path(__file__).parent / "fixtures/earworm/spectral/bundle.json").read_text())
    bundle.update(record_ref=rid, subject_ref=source_hash)
    meta = retain_numeric(store.root, encoded(np.ones((2, 2), dtype=np.complex64)))
    bundle["views"][0].update({k: v for k, v in meta.items() if k != "content_type"})
    policy = {"memory": "record_audio", "covenant": None}
    record["extensions"] = {"oida.spectral": bundle, "oida.native-policy": policy}
    store.put(record, supported_versions=["1.8.0"], resolve_object=lambda ref: meta,
              resolve_representation=lambda ref: bundle)
    if legacy:
        # Reproduce the old schema and its digest independently of the current writer.
        old = dict(bundle=bundle, consent="owned", covenant=None, native_policy=policy)
        digest = hashlib.sha256(json.dumps(old, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        store.conn.execute("""CREATE TABLE akousmata_derivative_grants (
            record_id TEXT PRIMARY KEY, bundle_digest TEXT NOT NULL,
            expires_at REAL NOT NULL, state TEXT NOT NULL)""")
        store.conn.execute("""CREATE TABLE akousmata_derivative_objects (
            record_id TEXT NOT NULL, object_ref TEXT NOT NULL, PRIMARY KEY(record_id, object_ref))""")
        store.conn.execute("INSERT INTO akousmata_derivative_grants VALUES (?, ?, ?, 'granted')",
                           (rid, digest, time.time() + 300))
        store.conn.executemany("INSERT INTO akousmata_derivative_objects VALUES (?, ?)",
                               [(rid, uri), (rid, meta["object_ref"])])
        store.conn.commit()
    else:
        derivatives.grant_derivatives(store, rid, memory="record_audio", derivatives_permitted=True,
                                      expires_at=time.time() + 300)
    return record, store.resolve_uri(uri), store.objects_dir / (meta["sha256"] + ".npy")


def test_open_store_forget_preserves_outer_rollback_and_defers_all_unlinks(tmp_path):
    from akousmata_app.paths import open_store

    with open_store(tmp_path) as store:
        record, wav, npy = _retained_pair(store, legacy=False)
        rid = record["akousma_id"]
        packed = store.export_record_as_auditum(rid)
        summary = store.put_auditum(packed)
        gid = summary["genesis_id"]
        archive = store.root / summary["archive_path"]
        files = {path: path.read_bytes() for path in (archive, wav, npy)}
        before = store.change_sequence()

        for finish in ("rollback", "savepoint", "commit"):
            store.conn.execute("BEGIN")
            store.conn.execute("SAVEPOINT outer_scope")
            assert store.forget(rid, delete_audio=True)
            assert store.conn.in_transaction
            assert store.get(rid) is None and store.get_auditum(gid) is None
            assert {path: path.read_bytes() for path in files} == files
            if finish == "commit":
                store.conn.commit()
                assert all(not path.exists() for path in files)
                assert len(store.forgetting_receipts(rid)) == 1
                break
            if finish == "savepoint":
                store.conn.execute("ROLLBACK TO outer_scope")
                store.conn.commit()
            else:
                store.conn.rollback()
            assert store.change_sequence() == before
            assert store.get(rid) == record
            assert store.read_auditum_bytes(gid) == packed
            assert not store.forgetting_receipts(rid)
            assert derivatives.read_derivative(store, rid, "view:1") == files[npy]
            assert {path: path.read_bytes() for path in files} == files


def test_legacy_grant_survives_watcher_without_conferring_access(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path))
    monkeypatch.setattr(watcher, "_STATE", watcher.status())
    with AkousmataStore(tmp_path) as store:
        record, wav, npy = _retained_pair(store)
        rid = record["akousma_id"]
        original = (wav.read_bytes(), npy.read_bytes())
        old = store.conn.execute("SELECT * FROM akousmata_derivative_grants").fetchone()
        with pytest.raises(ValueError, match="reauthorization"):
            derivatives.read_derivative(store, rid, "view:1")
        assert resolve_audio_path(store, record) is None
    for _ in range(2):
        watcher.run_once()
        assert watcher.status()["derivative_grants_pending_review"] == 1
        assert (wav.read_bytes(), npy.read_bytes()) == original
    with AkousmataStore(tmp_path) as store:
        grant = store.conn.execute("SELECT * FROM akousmata_derivative_grants").fetchone()
        assert grant["state"] == "reauthorization_required"
        assert grant["bundle_digest"] == old["bundle_digest"]
        assert grant["expires_at"] == old["expires_at"]
        with pytest.raises(ValueError, match="reauthorization"):
            derivatives.list_derivatives(store, rid)
        assert resolve_audio_path(store, record) is None
        derivatives.grant_derivatives(store, rid, memory="record_audio", derivatives_permitted=True,
                                      expires_at=grant["expires_at"])
        assert derivatives.read_derivative(store, rid, "view:1") == original[1]
        assert resolve_audio_path(store, record) == wav
    watcher.run_once()
    assert watcher.status()["derivative_grants_pending_review"] == 0
    assert (wav.read_bytes(), npy.read_bytes()) == original


def test_legacy_denial_cannot_be_undone_by_removing_covenant_before_watcher(tmp_path):
    with SpectralStore(tmp_path) as store:
        record, wav, npy = _retained_pair(store)
        assert resolve_audio_path(store, record) is None
        assert not store.conn.in_transaction
    with SpectralStore(tmp_path) as store:
        del record["covenant"]
        store.put(record)
        assert resolve_audio_path(store, record) is None
        with pytest.raises(ValueError, match="stale"):
            derivatives.read_derivative(store, record["akousma_id"], "view:1")
        derivatives.recover_derivatives(store)
        assert not wav.exists() and not npy.exists()


def test_legacy_review_respects_outer_transaction(tmp_path):
    with AkousmataStore(tmp_path) as store:
        record, _, _ = _retained_pair(store)
        store.conn.execute("BEGIN")
        assert resolve_audio_path(store, record) is None
        assert store.conn.in_transaction
        store.conn.rollback()
        assert store.conn.execute("SELECT state FROM akousmata_derivative_grants").fetchone()[0] == "granted"


def test_matching_legacy_read_binds_before_first_watcher(tmp_path):
    with SpectralStore(tmp_path) as store:
        record, wav, npy = _retained_pair(store, with_covenant=False)
        rid = record["akousma_id"]
        assert derivatives.read_derivative(store, rid, "view:1") == npy.read_bytes()
        assert not store.conn.in_transaction

    # Reopen before changing the policy, without ever running recovery.
    with SpectralStore(tmp_path) as store:
        record["covenant"] = {"id": "new/1"}
        store.put(record)
        assert derivatives.reconcile_derivatives(store)["reauthorization_required"] == 0
        assert not wav.exists() and not npy.exists()


def test_matching_legacy_read_respects_outer_transaction(tmp_path):
    with AkousmataStore(tmp_path) as store:
        record, wav, _ = _retained_pair(store, with_covenant=False)
        derivatives._tables(store)
        store.conn.execute("BEGIN")
        assert resolve_audio_path(store, record) == wav
        assert store.conn.in_transaction
        query = "SELECT grant_digest, policy_digest FROM akousmata_derivative_bindings"
        grant_digest, policy_digest = store.conn.execute(query).fetchone()
        assert grant_digest == policy_digest
        store.conn.rollback()
        assert store.conn.execute(query).fetchone() is None


@pytest.mark.parametrize("change", ["revoked", "expired", "forgotten", "consent", "covenant", "removed"])
def test_legacy_retention_ends_on_actual_policy_change(tmp_path, change):
    with SpectralStore(tmp_path) as store:
        record, wav, npy = _retained_pair(store)
        rid = record["akousma_id"]
        assert derivatives.recover_derivatives(store)["reauthorization_required"] == 1
        if change == "revoked":
            derivatives.revoke_derivatives(store, rid)
        elif change == "expired":
            store.conn.execute("UPDATE akousmata_derivative_grants SET expires_at=0")
            store.conn.commit()
        elif change == "forgotten":
            store.forget_with_receipt(rid)
        else:
            if change == "consent":
                record["provenance"]["consent_status"] = "restricted"
            elif change == "covenant":
                record["covenant"]["id"] = "river/2"
            else:
                del record["covenant"]
            store.put(record)
        assert derivatives.reconcile_derivatives(store)["reauthorization_required"] == 0
        assert not wav.exists() and not npy.exists()
        with pytest.raises(ValueError):
            derivatives.read_derivative(store, rid, "view:1")


@pytest.mark.parametrize("change", ["consent", "expired", "revoked", "unknown_digest"])
def test_upgrade_only_preserves_a_matching_unexpired_legacy_policy(tmp_path, change):
    with SpectralStore(tmp_path) as store:
        record, wav, npy = _retained_pair(store)
        if change == "consent":
            # Still an allowed label, but no longer the one for which the grant was issued.
            record["provenance"]["consent_status"] = "licensed"
            store.put(record)
        elif change == "expired":
            store.conn.execute("UPDATE akousmata_derivative_grants SET expires_at=0")
        elif change == "revoked":
            store.conn.execute("UPDATE akousmata_derivative_grants SET state='revoked'")
        else:
            store.conn.execute("UPDATE akousmata_derivative_grants SET bundle_digest=?", ("0" * 64,))
        store.conn.commit()
        assert derivatives.recover_derivatives(store)["reauthorization_required"] == 0
        assert not wav.exists() and not npy.exists()


@pytest.mark.parametrize("legacy", [True, False])
def test_adding_covenant_after_known_absence_revokes_retention(tmp_path, legacy):
    with SpectralStore(tmp_path) as store:
        record, wav, npy = _retained_pair(store, legacy=legacy, with_covenant=False)
        if legacy:
            assert derivatives.recover_derivatives(store)["reauthorization_required"] == 0
        assert derivatives.read_derivative(store, record["akousma_id"], "view:1") == npy.read_bytes()
        record["covenant"] = {"id": "new/1"}
        store.put(record)
        assert derivatives.reconcile_derivatives(store)["reauthorization_required"] == 0
        assert not wav.exists() and not npy.exists()
