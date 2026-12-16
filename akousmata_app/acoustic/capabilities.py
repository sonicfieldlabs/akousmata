"""Describe default and explicitly configured encoders without opening the index."""

from functools import lru_cache
import json
import os
from pathlib import Path
import platform
import re

from akousma.capabilities import capability, reservation
from akousma.resource_admission import admission_status
from .runtime import ENCODERS, MockRuntime, Runtime


def collection():
    path = os.getenv("AKOUSMATA_EMBEDDINGS_CONFIG")
    if not path:
        return {}
    try:
        entries = json.loads(Path(path).read_text())["deployments"]
        if not isinstance(entries, dict):
            raise ValueError
        return {
            name: filename
            for name, filename in entries.items()
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,119}", name)
            and name != "mock"
        }
    except (ValueError, OSError, KeyError, TypeError):
        return {}


def signature(config):
    """Invalidate a cached admission on deployment changes, including replaced artifacts."""
    if not config or config == "mock" or config.startswith("mock:"):
        return ()
    try:

        def stamp(path):
            info = Path(path).stat()
            return (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        entry = json.loads(Path(config).read_text())
        return (
            stamp(config),
            stamp(entry["model"]),
            stamp(entry["python"]),
            *(stamp(d) for d in entry.get("companions", {}).values()),
            *(stamp(f) for f in entry["artifacts"]),
        )
    except (AttributeError, KeyError, ValueError, TypeError, OSError):
        return ("unavailable",)


@lru_cache(maxsize=12)
def mock_encoder(identifier):
    if identifier != "mock" and identifier not in {f"mock:{name}" for name in ENCODERS}:
        raise ValueError("Unknown mock encoder")
    return MockRuntime(identifier)


@lru_cache(maxsize=12)
def _encoder(config, version):
    return Runtime(config)


def encoder(config):
    if config == "mock" or (config and config.startswith("mock:")):
        return mock_encoder(config)
    return _encoder(config, signature(config))


def alternate(identifier, path):
    if not isinstance(path, str) or not Path(path).is_absolute():
        return None
    try:
        runtime = encoder(path)
        if not runtime.error and runtime.entry["manifest"]["id"] == identifier:
            return runtime
    except (ValueError, AttributeError, KeyError, TypeError, OSError, IndexError):
        pass
    return None


def host_refusal(profile):
    backend = profile.get("runtime_backend")
    if (
        (backend in ("mlx", "mps") and platform.system() != "Darwin")
        or (backend == "mlx" and platform.machine() != "arm64")
        or (backend == "cuda" and platform.system() == "Darwin")
    ):
        return ("unsupported_platform", "Incompatible runtime backend on this host.")
    return None


def describe(snapshot, adapter, identifier, runtime, configured):
    manifest = runtime.entry["manifest"] if runtime else {}
    profile = manifest.get("profile", {})
    model, dims, _, text = ENCODERS.get(adapter, (None, None, None, False))
    space = dict(runtime.space) if runtime else None
    operations = manifest.get(
        "capabilities",
        ["embed_audio", "embed_text"] if text else ["embed_audio"] if adapter else [],
    )
    mib = (
        max(manifest["measured_peak_memory_mib"], 1024 * profile.get("est_ram_gb", 0))
        if runtime
        else None
    )
    resources = reservation(snapshot, "akousmata", identifier, mib, heavy=True)
    resources.update(
        backend=profile.get("runtime_backend"),
        platforms=[],
        weight_gb=None,
        estimated_ram_gb=profile.get("est_ram_gb"),
        measured_peak_mib=manifest.get("measured_peak_memory_mib"),
        peak_method="validation_receipt" if runtime else None,
    )
    refusal = (
        host_refusal(profile)
        if runtime
        else (
            ("unverified", "Encoder selection failed admission.")
            if configured
            else ("not_provisioned", "No default deployment for this encoder.")
        )
    )
    return capability(
        identity=dict(
            task="embed_audio",
            provider="akousmata",
            family=adapter,
            variant=adapter,
            model=model,
            deployment=identifier,
            revision=space["revision"] if space else None,
            space_id=runtime.space_id if runtime else None,
            space=space,
        ),
        installed=True if runtime else None,
        configured=configured,
        admitted=bool(runtime),
        loaded=False,
        resources=resources,
        refusal=refusal,
        usage=dict(
            execution="local",
            license=profile.get("license"),
            restrictions=profile.get("license_conditions"),
            commercial_ok=profile.get("commercial_ok"),
            gated=profile.get("gated_hf"),
            confirmation_required=False,
        ),
        controls=dict(
            operations=operations,
            modalities=[op.removeprefix("embed_") for op in operations],
            max_input_seconds=manifest.get("max_input_seconds"),
            max_text_characters=500 if "embed_text" in operations else None,
            max_items=12,
            fixed=dict(dimensions=dims),
            adjustable=[],
            seed_mode="unused",
            cancellation="cooperative",
        ),
        evidence=dict(
            qualification="validation_receipt" if runtime else "unverified",
            verified=bool(runtime),
            receipt=manifest.get("validation_receipt"),
            exercised=manifest.get("capabilities", []),
            limitations=["Compare only matching embedding spaces."],
        ),
    )


def catalog():
    config = os.getenv("AKOUSMATA_CLAP_CONFIG")
    runtime = encoder(config)
    mock = isinstance(runtime, MockRuntime)
    manifests = [] if mock or runtime.error else runtime.registry.catalog()
    snapshot = admission_status()
    for manifest in manifests:
        if "profile" in manifest:
            manifest["profile"]["worker_env"] = "isolated"
    rows = []
    for adapter in ENCODERS:
        selected = (
            adapter == getattr(runtime, "adapter", "clap-local")
            and bool(config)
            and not mock
        )
        chosen = runtime if selected and not runtime.error else None
        identifier = chosen.entry["manifest"]["id"] if chosen else None
        rows.append(describe(snapshot, adapter, identifier, chosen, selected))
    options = []
    for name, path in collection().items():
        choice = alternate(name, path)
        options.append(
            describe(snapshot, choice.adapter if choice else None, name, choice, True)
        )
    return dict(
        contract="listening-stack/capability-catalog/v1",
        owner="akousmata",
        deployments=manifests,
        legacy_models=[],
        default_encoder_options=rows,
        encoder_deployments=options,
        admission=snapshot,
        simulated=mock,
        embedding_policy="Same pinned model revision, preprocessing, pooling, dimensions and metric required; legacy vectors retained but excluded from cosine",
    )
