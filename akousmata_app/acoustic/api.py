import os
from functools import lru_cache
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from akousmata_app.paths import store_root

from .service import Service


def same_origin(request: Request):
    if request.headers.get("origin") not in {None, str(request.base_url).rstrip("/")}:
        raise HTTPException(403, "Acoustic operations require the local owner origin")


router = APIRouter(prefix="/api/acoustic", dependencies=[Depends(same_origin)])


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    model_id: str | None = Field(default=None, max_length=120)


class Source(Selection):
    akousma_id: str | None = Field(default=None, min_length=1, max_length=150)
    audio_path: str | None = Field(default=None, min_length=1, max_length=2048)
    start_seconds: float | None = Field(default=None, ge=0)
    end_seconds: float | None = Field(default=None, gt=0)
    asset_id: str | None = Field(
        default=None, max_length=150, pattern=r"^(record:|library:)[A-Za-z0-9_:.-]+$"
    )


class Query(Source):
    tags: list[str] = Field(default_factory=list, max_length=32)
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(default="", max_length=500)
    scope: Literal["all", "memory", "library"] = "all"
    limit: int = Field(default=10, ge=1, le=30)
    include_generated: bool = False


class Cluster(Selection):
    tags: list[str] = Field(default_factory=list, max_length=32)
    scope: Literal["all", "memory", "library"] = "all"
    include_generated: bool = False
    dimensions: Literal[2, 3] = 2
    method: Literal["pca", "umap"] = "pca"
    seed: int = Field(default=42, ge=0, le=4294967295)


class Backfill(Source):
    model_config = ConfigDict(extra="forbid", strict=True)
    asset_ids: list[str] = Field(default_factory=list, max_length=32)
    offset: int = Field(default=0, ge=0, le=100000)
    limit: int = Field(default=16, ge=1, le=32)


@lru_cache(maxsize=12)
def instance(root, runtime):
    return Service(root, runtime=runtime)


def service(model_id=None):
    from .capabilities import alternate, collection, encoder, host_refusal, mock_encoder

    if model_id == "mock" or (model_id and model_id.startswith("mock:")):
        runtime = mock_encoder(model_id)
    elif model_id:
        entries = collection()
        if model_id in entries:
            runtime = alternate(model_id, entries[model_id])
            if not runtime or host_refusal(
                runtime.entry["manifest"].get("profile", {})
            ):
                raise ValueError("Deployment could not be verified on this host")
        elif model_id == "clap-local":
            runtime = encoder(os.getenv("AKOUSMATA_CLAP_CONFIG"))
        else:
            raise ValueError("Selected encoder is unavailable")
    else:
        runtime = encoder(os.getenv("AKOUSMATA_CLAP_CONFIG"))
    return instance(str(store_root()), runtime)


def call(operation, *args, **kwargs):
    try:
        model_id = kwargs.pop("model_id", None)
        return getattr(service(model_id) if model_id else service(), operation)(
            *args, **kwargs
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, TimeoutError) as exc:
        raise HTTPException(503, "Local acoustic service unavailable") from exc


def discovery(model_id=None):
    """Never instantiate Service. An explicit unknown ID cannot select the default."""
    from .capabilities import catalog

    view = catalog()
    options = view["encoder_deployments"]
    if model_id:
        selected = next(
            (row for row in options if row["identity"]["deployment"] == model_id), None
        )
    else:
        selected = next(
            (
                row
                for row in view["default_encoder_options"]
                if row["state"]["configured"]
            ),
            None,
        )
    simulated = model_id == "mock" or (not model_id and view["simulated"])
    return dict(
        available=simulated or bool(selected and selected["state"]["available"]),
        reason=None
        if simulated
        else selected["state"]["reason"]
        if selected
        else "No verified deployment selected.",
        simulated=simulated,
        space=selected["identity"]["space"] if selected else None,
        selected=selected,
        encoder_deployments=options,
        configured_models=[
            row["identity"]["deployment"] for row in options if row["state"]["admitted"]
        ],
    )


@router.get("/status")
def status(model_id: str | None = None, catalog_only: bool = False):
    if catalog_only:
        return discovery(model_id)
    summary = call("status", model_id=model_id)
    from .capabilities import collection

    return dict(summary, configured_models=list(collection()))


@router.post("/query")
def query(body: Query):
    return call("query", **body.model_dump())


@router.post("/backfill")
def backfill(body: Backfill):
    return call("start", **body.model_dump())


@router.post("/jobs/{job_id}/cancel")
def cancel(job_id: str, model_id: str | None = None):
    return call("cancel", job_id, model_id=model_id, any_model=model_id is None)


@router.post("/cluster")
def cluster(body: Cluster):
    return call("cluster", **body.model_dump())
