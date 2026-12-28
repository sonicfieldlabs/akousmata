from copy import deepcopy
import io
import json
from pathlib import Path
import zipfile
import pytest
from akousma import AkousmataStore, new_akousma
from akousmata_app.bundles import export_bundle, import_bundle, inspect_bundle
from akousmata_app import publication

CONTRACTS = ["earworm/listening-memories/v1", "earworm/akousma/v1.6", "earworm/akousma/v1.7", "earworm/akousma/v1.8"]


@pytest.fixture(params=["1.6.0", "1.7.0", "1.8.0"])
def case(tmp_path, monkeypatch, request):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "source"))
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(tmp_path / "target") as target:
        record = new_akousma(audio={"asset_id": "synthetic-unavailable", "uri": "file:///unavailable/synthetic.wav"}, originating_app="synthetic-bundle-test", extensions={"future.private": {"opaque": [1, 2]}})
        record["provenance"]["consent_status"] = "owned"
        record["schema_version"] = request.param
        source.put(record, supported_versions=[request.param])
        yield source, target, record


def pack(source, record, **kw):
    result = export_bundle(source, [record["akousma_id"]], **kw)
    return Path(result["archive"]).read_bytes()


def test_private_roundtrip_unknowns_retry_and_forgetting(case):
    source, target, record = case
    data = pack(source, record)
    assert import_bundle(target, data, supported_contracts=CONTRACTS)["records"][0]["outcome"] == "retained"
    assert target.get(record["akousma_id"]) == record
    assert import_bundle(target, data, supported_contracts=CONTRACTS)["records"][0]["outcome"] == "reused"
    target.forget(record["akousma_id"])
    with pytest.raises(ValueError, match="forgetting"):
        import_bundle(target, data, supported_contracts=CONTRACTS)
    assert target.get(record["akousma_id"]) is None


def test_conflict_and_reader_negotiation(case):
    source, target, record = case
    data = pack(source, record)
    with pytest.raises(ValueError, match="support"):
        import_bundle(target, data, supported_contracts=CONTRACTS[:1])
    changed = deepcopy(record)
    changed["summary"] = "conflicting local identity"
    target.put(changed, supported_versions=[changed["schema_version"]])
    with pytest.raises(ValueError, match="conflict"):
        import_bundle(target, data, supported_contracts=CONTRACTS)


def test_public_projection_reuses_grants_and_cannot_be_canonical(case):
    source, target, record = case
    with pytest.raises(ValueError, match="grant"):
        pack(source, record, disclosure="public-projection")
    publication.grant(source, record["akousma_id"], ["summary"])
    data = pack(source, record, disclosure="public-projection")
    manifest, payloads = inspect_bundle(data)
    assert b"future.private" not in b"".join(payloads.values())
    with pytest.raises(ValueError, match="Projections"):
        import_bundle(target, data, supported_contracts=CONTRACTS)


def test_tamper_and_extra_members(case):
    source, target, record = case
    data = pack(source, record)
    manifest, payloads = inspect_bundle(data)
    for extra in [False, True]:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            for name, payload in payloads.items():
                archive.writestr(name, payload if extra else b"{}")
            if extra:
                archive.writestr("../escape", b"unlisted")
        with pytest.raises(ValueError):
            import_bundle(target, out.getvalue(), supported_contracts=CONTRACTS)


def test_new_reader_negotiation_and_preflight_rollback(case):
    source, target, old = case
    modern = deepcopy(old)
    modern["akousma_id"] += "_next"
    modern["schema_version"] = "1.7.0"
    source.put(modern)
    result = export_bundle(source, [old["akousma_id"], modern["akousma_id"]])
    data = Path(result["archive"]).read_bytes()
    with pytest.raises(ValueError, match="support"):
        import_bundle(target, data, supported_contracts=CONTRACTS[:2])
    assert target.get(old["akousma_id"]) is None
    import_bundle(target, data, supported_contracts=CONTRACTS)
    assert target.get(modern["akousma_id"]) == modern


def test_graph_import_uses_current_masa_validator(case, monkeypatch):
    import os
    from akousma.masa_runtime import masa_validator, lineage_directions
    source, target, _ = case
    module=os.environ.get("AKOUSMATA_TEST_MASA_VALIDATOR_MODULE")
    core=os.environ.get("AKOUSMATA_TEST_MASA_CORE_MODULE")
    if not module or not core:
        pytest.skip("select installed MASA modules")
    monkeypatch.setenv("AKOUSMATA_MASA_VALIDATOR_MODULE",module)
    monkeypatch.setenv("AKOUSMATA_MASA_CORE_MODULE",core)
    fixture=json.loads((Path(__file__).parent/"fixtures/bundle-graph.json").read_text())
    record=fixture["record"]
    record["provenance"]["consent_status"]="owned"
    source.put(record,validate_masa=masa_validator(module),lineage_directions=lineage_directions(core))
    data=pack(source,record)
    import_bundle(target,data,supported_contracts=CONTRACTS)
    assert target.get(record["akousma_id"])==record


def test_private_copy_preserves_unknown_consent_but_public_export_stays_gated(case):
    source, target, record = case
    record['provenance'].pop('consent_status')
    source.put(record, supported_versions=[record["schema_version"]])
    before = deepcopy(source.get(record['akousma_id']))
    data = pack(source, record)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['disclosure'] == 'private'
        assert json.loads(archive.read(manifest['entries'][0]['path'])) == before
        assert set(archive.namelist()) == {'manifest.json', manifest['entries'][0]['path']}
    assert source.get(record['akousma_id']) == before
    receipt = import_bundle(target, data, supported_contracts=CONTRACTS)
    assert receipt["grants_imported"] is False
    assert target.get(record["akousma_id"]) == before
    assert publication.public_record(target, record["akousma_id"]) is None
    with pytest.raises(ValueError, match='not exportable'):
        pack(source, record, disclosure='public-projection')


@pytest.mark.parametrize("validity", [
    {"status": "unknown", "reason": "No currency evidence"},
    {"status": "expires", "issued_at": "2020-01-01T00:00:00Z", "expires_at": "2021-01-01T00:00:00Z"},
    {"status": "expires", "issued_at": "2099-01-01T00:00:00Z", "expires_at": "2100-01-01T00:00:00Z"},
])
def test_private_restoration_preserves_historical_receiving_claims(tmp_path, monkeypatch, validity):
    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "source"))
    record = json.loads((Path(__file__).parent / "fixtures/access-observation.json").read_text())
    record["provenance"]["consent_status"] = "owned"
    record["extensions"]["earworm_listening_context"]["claims"][0]["validity"] = validity
    before = deepcopy(record)
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(tmp_path / "target") as target:
        source.put(record)
        data = pack(source, record)
        receipt = import_bundle(target, data, supported_contracts=CONTRACTS)
        assert receipt["admission"] == "private-restoration"
        assert receipt["grants_imported"] is False
        assert target.get(record["akousma_id"]) == before
        assert publication.public_record(target, record["akousma_id"]) is None
        with pytest.raises(ValueError):
            publication.grant(target, record["akousma_id"], ["summary"])
        with pytest.raises(ValueError, match="not exportable"):
            pack(target, record, disclosure="public-projection")
        target.forget(record["akousma_id"])
        with pytest.raises(ValueError, match="forgetting"):
            import_bundle(target, data, supported_contracts=CONTRACTS)


def test_private_restore_never_transfers_source_publication_grant(case):
    source, target, record = case
    publication.grant(source, record["akousma_id"], ["summary"])
    import_bundle(target, pack(source, record), supported_contracts=CONTRACTS)
    assert publication.public_record(target, record["akousma_id"]) is None
    assert publication.grant_status(target, record["akousma_id"])["state"] == "unpublished"


def test_private_bundle_exports_top_level_covenant_metadata_without_prose(tmp_path, monkeypatch):
    from akousma import covenant as build_covenant

    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path / "source"))
    cov_sha = "a" * 64
    with AkousmataStore(tmp_path / "source") as source, AkousmataStore(tmp_path / "target") as target:
        cov = build_covenant(
            "river-covenant/2",
            name="river covenant",
            version="2",
            contract="akouo/v0.9",
            sha256_hex=cov_sha,
            rules_applied=["do_not_reveal:transcript"],
            withheld=[{"rule": "do_not_reveal", "subject": "transcript", "count": 1,
                       "note": "private withholding detail"}],
            commitments=2,
            note="private free-form note",
        )
        # Ensure unexpected raw prose keys on an open covenant dict never leak into the manifest.
        cov_with_extra = {**cov, "text": "private covenant body prose", "because": "local rationale"}
        record = new_akousma(
            audio={"asset_id": "synthetic-covenant", "uri": "file:///unavailable/covenant.wav"},
            originating_app="oida",
            covenant=cov_with_extra,
        )
        record["provenance"]["consent_status"] = "owned"
        source.put(record)

        plain = new_akousma(
            audio={"asset_id": "synthetic-plain", "uri": "file:///unavailable/plain.wav"},
            originating_app="oida",
        )
        plain["provenance"]["consent_status"] = "owned"
        source.put(plain)

        result = export_bundle(source, [record["akousma_id"], plain["akousma_id"]], disclosure="private")
        data = Path(result["archive"]).read_bytes()
        manifest, _ = inspect_bundle(data)

        by_id = {entry["id"]: entry for entry in manifest["entries"]}
        exported_cov = by_id[record["akousma_id"]]["covenants"]
        assert len(exported_cov) == 1
        assert exported_cov[0] == {
            "id": "river-covenant/2",
            "name": "river covenant",
            "version": "2",
            "contract": "akouo/v0.9",
            "sha256": cov_sha,
            "rules_applied": ["do_not_reveal:transcript"],
            "withheld": [{"rule": "do_not_reveal", "subject": "transcript", "count": 1}],
            "commitments": 2,
        }
        assert "text" not in exported_cov[0]
        assert "because" not in exported_cov[0]
        assert "note" not in exported_cov[0]
        assert "private free-form note" not in json.dumps(manifest)
        assert "private withholding detail" not in json.dumps(manifest)
        assert by_id[plain["akousma_id"]]["covenants"] == []

        receipt = import_bundle(target, data, supported_contracts=CONTRACTS)
        assert [row["outcome"] for row in receipt["records"]] == ["retained", "retained"]
        restored = target.get(record["akousma_id"])
        assert restored == record
        assert restored["covenant"]["id"] == "river-covenant/2"
        assert restored["covenant"]["sha256"] == cov_sha
        assert restored["covenant"]["note"] == "private free-form note"

        # Public projection keeps entry covenants empty.
        publication.grant(source, record["akousma_id"], ["summary"])
        pub_result = export_bundle(source, [record["akousma_id"]], disclosure="public-projection")
        pub_manifest, _ = inspect_bundle(Path(pub_result["archive"]).read_bytes())
        assert pub_manifest["entries"][0]["covenants"] == []


def test_bundle_budgets_include_manifest_and_zip_overhead(tmp_path, monkeypatch):
    from akousmata_app import bundles

    monkeypatch.setenv("AKOUSMATA_PATH", str(tmp_path))
    record = new_akousma(
        audio={"asset_id": "bounded"},
        originating_app="oida",
        covenant={"id": "river/2", "rules_applied": ["ignore:speech"] * 128},
    )
    with AkousmataStore(tmp_path) as source:
        source.put(record)
        # Fixed-width bundle IDs and timestamps keep the expanded member sizes stable.
        data = pack(source, record)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            expanded = sum(entry.file_size for entry in archive.infolist())
            assert archive.getinfo("records/0000.json").file_size < expanded - 1
        assert len(data) < expanded
        monkeypatch.setattr(bundles, "MAX_BYTES", expanded)
        inspect_bundle(pack(source, record))
        before = set((tmp_path / "exports").iterdir())

        monkeypatch.setattr(bundles, "MAX_BYTES", expanded - 1)
        with pytest.raises(ValueError, match="Bundle exceeds"):
            pack(source, record)

        # Store members verbatim so ZIP headers alone push the archive over budget.
        original_zip = zipfile.ZipFile

        def stored_zip(file, mode, **kwargs):
            return original_zip(file, mode, compression=zipfile.ZIP_STORED)

        monkeypatch.setattr(zipfile, "ZipFile", stored_zip)
        monkeypatch.setattr(bundles, "MAX_BYTES", expanded)
        with pytest.raises(ValueError, match="Bundle exceeds"):
            pack(source, record)
        assert set((tmp_path / "exports").iterdir()) == before
