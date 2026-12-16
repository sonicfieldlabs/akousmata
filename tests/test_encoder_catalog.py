"""Small pinned fixtures exercise admission without executing an encoder."""

import json
from pathlib import Path
import sys

import pytest
from akousmata_app.acoustic import api, service
from akousmata_app.acoustic.runtime import digest, identity


def fixture(root, name, revision):
    root = root / name
    model = root / "model"
    model.mkdir(parents=True)
    weights = model / "pytorch_model.bin"
    review = model / "README.md"
    cfg = model / "config.json"
    worker = root / "worker.py"
    lock = root / "requirements.lock"
    python = Path(sys.executable).resolve()
    receipt = root / "receipt.json"
    for file in [weights, review, worker, lock, cfg]:
        file.write_text("{}")
    repo = "laion/larger_clap_general"
    components = [dict(id=repo, revision=revision, sha256=digest(weights))]
    receipt.write_text(
        json.dumps(
            dict(
                status="passed",
                worker_sha256=digest(worker),
                model_sha256=digest(weights),
                environment_sha256=digest(lock),
                dimensions=512,
                max_input_seconds=10,
                peak_memory_mib=128,
                components=components,
            )
        )
    )
    profile = dict(
        category="embedding",
        repo_or_package=repo,
        backend="transformers",
        runtime_backend="cpu",
        worker_env="test",
        license="Apache-2.0",
        license_url="https://example.org/license",
        license_conditions="Retain notices",
        commercial_ok=True,
        gated_hf=False,
        min_ram_gb=1,
        est_ram_gb=1,
        measured_host="fixture",
        sample_rate_hz=48000,
        channels=1,
        modalities=["audio", "text"],
    )
    manifest = dict(
        contract="earworm/model-deployment/v2",
        id=name,
        adapter="clap-local",
        owner="akousmata",
        capabilities=["embed_audio", "embed_text"],
        components=components,
        runtime_revision=digest(worker),
        license_review=digest(review),
        validation_receipt=digest(receipt),
        enabled=True,
        provisioned=True,
        max_input_seconds=10,
        max_output_seconds=0,
        measured_peak_memory_mib=128,
        profile=profile,
    )
    prep = identity(
        {
            "config.json": digest(cfg),
            "worker": digest(worker),
            "environment": digest(lock),
            "components": components,
        }
    )
    space = dict(
        model=repo,
        revision=revision,
        preprocessing_sha256=prep,
        dimensions=512,
        pooling="projected L2",
        metric="cosine",
    )
    artifacts = {
        str(f): digest(f) for f in [weights, review, worker, lock, cfg, python, receipt]
    }
    config = root / "deployment.json"
    config.write_text(
        json.dumps(
            dict(
                manifest=manifest,
                space=space,
                worker=str(worker),
                model=str(model),
                receipt=str(receipt),
                python=str(python),
                lock=str(lock),
                artifacts=artifacts,
            )
        )
    )
    return str(config)


def test_two_revisions_and_failed_alternates_do_not_change_default_or_jobs(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LISTENINGSTACK_RESOURCE_DIR", str(tmp_path / "leases"))
    a = fixture(tmp_path, "first", "a" * 40)
    b = fixture(tmp_path, "second", "b" * 40)
    coll = tmp_path / "collection.json"
    coll.write_text(
        json.dumps(
            dict(
                deployments=dict(
                    first=a, second=b, mismatch=a, missing=str(tmp_path / "none")
                )
            )
        )
    )
    monkeypatch.setenv("AKOUSMATA_CLAP_CONFIG", a)
    monkeypatch.setenv("AKOUSMATA_EMBEDDINGS_CONFIG", str(coll))
    monkeypatch.setattr(service, "Index", lambda *_: pytest.fail("opened index"))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    default = api.status(catalog_only=True)
    assert default["available"] and default["configured_models"] == ["first", "second"]
    first, second, bad, missing = default["encoder_deployments"]
    assert first["identity"]["space"] == default["space"]
    assert first["identity"]["family"] == second["identity"]["family"] == "clap-local"
    assert first["identity"]["space_id"] != second["identity"]["space_id"]
    assert second["controls"]["modalities"] == ["audio", "text"]
    assert second["usage"]["restrictions"] == "Retain notices"
    assert api.discovery("second")["selected"] == second
    assert all(not row["state"]["available"] for row in [bad, missing])
    assert not api.discovery("unknown")["available"] and str(
        tmp_path
    ) not in json.dumps(default)
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setattr(api, "instance", lambda root, runtime: runtime)
    assert api.service("second").space_id == second["identity"]["space_id"]
    (Path(b).parent / "worker.py").write_text("changed")
    assert not api.discovery("second")["available"]
    for name in ("second", "mismatch", "missing", "unknown"):
        with pytest.raises(ValueError):
            api.service(name)
    assert api.discovery()["space"] == default["space"] == api.service().space


def test_host_and_budget_are_rechecked_without_replacing_the_deployment(
    tmp_path, monkeypatch
):
    from akousmata_app.acoustic import capabilities

    config = Path(fixture(tmp_path, "candidate", "c" * 40))
    collection = tmp_path / "collection.json"
    collection.write_text(json.dumps(dict(deployments=dict(candidate=str(config)))))
    monkeypatch.setenv("AKOUSMATA_EMBEDDINGS_CONFIG", str(collection))
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "512")
    assert (
        api.discovery("candidate")["selected"]["state"]["reason_code"] == "over_budget"
    )
    monkeypatch.setenv("LISTENINGSTACK_MODEL_BUDGET_MIB", "4096")
    assert api.discovery("candidate")["available"]
    data = json.loads(config.read_text())
    data["manifest"]["profile"]["runtime_backend"] = "mlx"
    config.write_text(json.dumps(data))
    monkeypatch.setattr(capabilities.platform, "system", lambda: "Linux")
    assert (
        api.discovery("candidate")["selected"]["state"]["reason_code"]
        == "unsupported_platform"
    )
    with pytest.raises(ValueError):
        api.service("candidate")
