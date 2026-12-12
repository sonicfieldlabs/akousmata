import json
import os
from functools import lru_cache
from pathlib import Path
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
def instance(root, config):
    from .runtime import MockRuntime, Runtime

    if config == "mock" or (config and config.startswith("mock:")):
        return Service(root, runtime=MockRuntime(config))
    return Service(root, runtime=Runtime(config))


def service(model_id=None):
    if model_id == "mock" or (model_id and model_id.startswith("mock:")):
        return instance(str(store_root()), model_id)
    config = os.getenv("AKOUSMATA_EMBEDDINGS_CONFIG")
    if model_id and config:
        path = json.loads(Path(config).read_text())["deployments"].get(model_id)
        if path:
            owner = instance(str(store_root()), path)
            if not owner.runtime.error and owner.runtime.entry["manifest"]["id"] == model_id:
                return owner
            raise ValueError("Deployment could not be verified")
    if model_id and model_id != "clap-local":
        raise ValueError("Selected encoder is unavailable")
    return instance(str(store_root()), os.getenv("AKOUSMATA_CLAP_CONFIG"))


def call(operation, *args, **kwargs):
    try:
        model_id = kwargs.pop("model_id", None)
        return getattr(service(model_id) if model_id else service(), operation)(*args, **kwargs)
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, TimeoutError) as exc:
        raise HTTPException(503, "Local acoustic service unavailable") from exc


@router.get("/status")
def status(model_id: str | None = None):
    summary = call("status", model_id=model_id)
    config = os.getenv("AKOUSMATA_EMBEDDINGS_CONFIG")
    deployments = []
    if config:
        from .runtime import ENCODERS

        try:
            entries = json.loads(Path(config).read_text())["deployments"]
            for name in ENCODERS:
                if name in entries:
                    deployments.append(name)
        except (OSError, KeyError, TypeError, ValueError):
            pass
    return dict(summary, configured_models=deployments)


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
