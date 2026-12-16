"""Explicit backfill jobs and private, provenance-bearing sound/text retrieval."""

import os
import threading
import time
from pathlib import Path
from uuid import uuid4

from .catalog import Catalog
from .index import Index, identity
from .runtime import Runtime, digest


class Service:
    def __init__(self, root, runtime=None, catalog=None):
        self.index = Index(root)
        self.runtime = runtime or Runtime()
        self.catalog = catalog or Catalog()
        self.job_lock = threading.Lock()
        self.events = {}
        for job in self.index.jobs():
            if job.get("owner_pid"):
                try:
                    os.kill(job["owner_pid"], 0)
                    continue
                except ProcessLookupError:
                    pass
            if job["status"] in {"queued", "running", "cancelling"}:
                job.update(
                    status="interrupted",
                    reason="Owner restarted; restart explicitly to resume cached work",
                )
                self.index.save_job(job)

    def status(self):
        return dict(
            **self.runtime.status(),
            jobs=self.index.jobs(),
            stored_index=self.index.stats(getattr(self.runtime, "space_id", "")),
            segment_seconds=10,
            max_asset_seconds=120,
            max_assets_per_job=32,
            indexing="explicit only",
            default_generated=False,
        )

    def resolve(self, asset_id=None, akousma_id=None, audio_path=None):
        if sum(x is not None for x in (asset_id, akousma_id, audio_path)) > 1:
            raise ValueError("Choose one sound identifier")
        if akousma_id:
            return "record:" + akousma_id
        if audio_path:
            for aid, asset in self.catalog.inventory().items():
                if Path(asset["path"]).resolve() == Path(audio_path).resolve():
                    return aid
            raise ValueError("Audio must first be admitted to the library")
        return asset_id

    def start(
        self,
        asset_ids,
        offset=0,
        limit=16,
        *,
        asset_id=None,
        akousma_id=None,
        audio_path=None,
        start_seconds=None,
        end_seconds=None,
        permission_check=None,
    ):
        item = self.resolve(asset_id, akousma_id, audio_path)
        if item and asset_ids:
            raise ValueError("Choose one sound or a list of sounds")
        if item:
            asset_ids = [item]
        if start_seconds is not None or end_seconds is not None:
            if (
                len(asset_ids) != 1
                or start_seconds is None
                or end_seconds is None
                or not 0 <= start_seconds < end_seconds <= start_seconds + 120
            ):
                raise ValueError("Choose one sound and a positive interval of up to 120 seconds")
        if self.runtime.error:
            raise ValueError(self.runtime.error)
        if (
            not 1 <= limit <= 32
            or not 0 <= offset <= 100000
            or len(asset_ids) > 32
            or len(asset_ids) != len(set(asset_ids))
        ):
            raise ValueError("Invalid bounded backfill selection")
        if not self.job_lock.acquire(blocking=False):
            raise RuntimeError("An acoustic backfill is already active")
        job = dict(
            id=uuid4().hex,
            owner_pid=os.getpid(),
            space=self.runtime.space_id,
            interval=[start_seconds, end_seconds],
            status="queued",
            completed=0,
            reused_segments=0,
            new_segments=0,
            errors=[],
            offset=offset,
            limit=limit,
            started_at=time.time(),
            time_limit_seconds=900,
            max_asset_seconds=120,
        )
        event = threading.Event()
        self.events[job["id"]] = event

        def release():
            self.events.pop(job["id"], None)
            self.job_lock.release()

        try:
            self.index.save_job(job)
        except BaseException:
            release()
            raise

        def work():
            next_check = 0

            def cancel():
                nonlocal next_check
                if time.monotonic() >= next_check:
                    if self.index.cancelled(job["id"]):
                        event.set()
                    next_check = time.monotonic() + 0.1
                if event.is_set():
                    raise InterruptedError("Cancelled by operator")
                if permission_check:
                    permission_check()
                if time.time() - job["started_at"] > 900:
                    raise TimeoutError("Backfill time window reached")

            try:
                cancel()
                inventory = self.catalog.inventory()
                cancel()
                ids = asset_ids or sorted(inventory)[offset : offset + limit]
                if any(i not in inventory for i in ids):
                    raise ValueError("One or more sources are unavailable or restricted")
                job.update(
                    status="running",
                    total=len(ids),
                    inventory_count=len(inventory),
                    next_offset=offset + len(ids),
                )
                # Stage at most eight assets. Refresh authority once per bounded commit
                # batch and verify the chosen bytes again before binding any aliases.
                for start in range(0, len(ids), 8):
                    staged = []
                    for aid in ids[start : start + 8]:
                        cancel()
                        asset = inventory[aid]
                        job["current_asset"] = aid
                        self.index.save_job(job)
                        try:
                            work_item = dict(job, _staged=staged)
                            self.index_asset(asset, cancel, work_item)
                            for name in ("new_segments", "reused_segments"):
                                job[name] = work_item[name]
                        except InterruptedError:
                            raise
                        except Exception as exc:
                            job["errors"].append(dict(asset_id=aid, reason=type(exc).__name__))
                    cancel()
                    generation = self.index.generation()
                    current = self.catalog.inventory()
                    cancel()
                    aliases = {}
                    for related in current.values():
                        aliases.setdefault(related["sha256"], []).append(related["id"])
                    if (
                        not asset_ids
                        and not offset
                        and not start
                        and getattr(current, "complete", False)
                        and current.revision == getattr(inventory, "revision", None)
                    ):
                        # A disappeared source may be on a temporarily offline mount.
                        # Automatic maintenance can only replace confirmed, changed content.
                        self.index.prune(
                            current,
                            space=self.runtime.space_id,
                            generation=generation,
                            keep_absent=True,
                        )
                    for asset, segments in staged:
                        try:
                            self._commit(asset, segments, current, aliases, cancel, job)
                            job["completed"] += 1
                        except InterruptedError:
                            raise
                        except Exception as exc:
                            job["errors"].append(
                                dict(asset_id=asset["id"], reason=type(exc).__name__)
                            )
                    self.index.save_job(job)
                cancel()
                job["status"] = "partial" if job["errors"] else "complete"
            except InterruptedError as exc:
                job.update(status="cancelled", reason=str(exc))
            except Exception as exc:
                job.update(status="failed", reason=type(exc).__name__)
            finally:
                try:
                    job.pop("current_asset", None)
                    job["finished_at"] = time.time()
                    self.index.save_job(job)
                except Exception:
                    # A failed final persistence must never strand the model lock.
                    import logging

                    logging.getLogger(__name__).exception(
                        "Acoustic terminal receipt could not be saved"
                    )
                finally:
                    release()

        try:
            threading.Thread(target=work, daemon=True, name="acoustic-backfill").start()
        except BaseException:
            try:
                job.update(status="failed", reason="Could not start worker")
                self.index.save_job(job)
            finally:
                release()
            raise
        return dict(job)

    def cancel(self, job_id, *, any_model=False):
        requested = self.index.cancel(job_id, None if any_model else self.runtime.space_id)
        event = self.events.get(job_id)
        if requested and event:
            event.set()
        return dict(id=job_id, cancellation_requested=requested)

    def _commit(self, asset, segments, inventory, aliases, cancel, job):
        cancel()
        current = inventory.get(asset["id"])
        source = asset["sha256"]
        if (
            not current
            or current["sha256"] != source
            or current["path"] != asset["path"]
            or digest(current["path"]) != source
        ):
            raise ValueError("Source removed, restricted or changed before commit")
        cancel()
        self.index.save_asset(
            asset["id"],
            self.runtime.space_id,
            source,
            segments,
            append=True,
            aliases=aliases.get(source, ()),
            job_id=job.get("id"),
        )

    def index_asset(self, asset, cancel, job):
        import soundfile as sf

        path = asset["path"]
        info = sf.info(path)
        a, b = job.get("interval", (None, None))
        start = 0 if a is None else round(a * info.samplerate)
        stop = info.frames if b is None else round(b * info.samplerate)
        if not 0 <= start < stop <= info.frames or stop - start > 120 * info.samplerate:
            raise ValueError(
                "Select audio up to 120 seconds; longer assets are not silently truncated"
            )
        source = digest(path)
        if source != asset["sha256"]:
            raise ValueError("Source changed before indexing")
        segments = []
        missing = []
        positions = []
        while start < stop:
            end = min(stop, start + info.samplerate * 10)
            a, b = start / info.samplerate, end / info.samplerate
            cached = self.index.cached(self.runtime.space_id, source, a, b)
            segments.append(cached)
            if cached:
                job["reused_segments"] += 1
            else:
                missing.append(dict(path=path, start_seconds=a, seconds=b - a))
                positions.append(len(segments) - 1)
            start = end
        if missing:
            outputs = self.runtime.encode(missing, cancel)
            for position, output in zip(positions, outputs, strict=True):
                segments[position] = output
            job["new_segments"] += len(outputs)
        cancel()
        if "_staged" in job:
            job["_staged"].append((asset, segments))
            return
        inventory = self.catalog.inventory()
        aliases = {source: [i["id"] for i in inventory.values() if i["sha256"] == source]}
        self._commit(asset, segments, inventory, aliases, cancel, job)

    def cluster(self, **kwargs):
        if self.runtime.error:
            raise ValueError(self.runtime.error)
        return dict(
            space=self.runtime.space,
            **self.index.cluster(self.runtime.space_id, self.catalog.inventory(), **kwargs),
        )

    def query(
        self,
        *,
        text="",
        asset_id=None,
        scope="all",
        limit=10,
        include_generated=False,
        akousma_id=None,
        audio_path=None,
        tags=(),
        start_seconds=None,
        end_seconds=None,
    ):
        asset_id = self.resolve(asset_id, akousma_id, audio_path)
        if start_seconds is not None or end_seconds is not None:
            if (
                not asset_id
                or start_seconds is None
                or end_seconds is None
                or not 0 <= start_seconds < end_seconds
            ):
                raise ValueError("Choose a sound with a positive indexed interval")
        if self.runtime.error:
            raise ValueError(self.runtime.error)
        if bool(text.strip()) == bool(asset_id):
            raise ValueError("Choose one text or sound query")
        exclude = None
        if asset_id:
            inventory = self.catalog.inventory()
            asset = inventory.get(asset_id)
            if asset is None:
                raise ValueError("Query source is unavailable or restricted")
            vectors = self.index.segments(asset_id, self.runtime.space_id, asset["sha256"])
            if start_seconds is not None:
                vectors = [
                    v
                    for v in vectors
                    if v["receipt"]["start_seconds"] >= start_seconds - 1e-6
                    and v["receipt"]["end_seconds"] <= end_seconds + 1e-6
                ]
            if not vectors:
                raise ValueError("Index this sound before using it as a query")
            queries = [v["embedding"] for v in vectors]
            exclude = asset["sha256"]
        else:
            key = identity([self.runtime.space_id, text])
            encoded = self.index.query_cache(key)
            if encoded is None or "embedding" not in encoded:
                encoded = self.runtime.encode([dict(text=text)])[0]
                self.index.query_cache(key, encoded)
            queries = [encoded["embedding"]]
        # Eligibility is refreshed after inference, including owner deletions/restrictions.
        inventory = self.catalog.inventory()
        if asset_id and (asset_id not in inventory or inventory[asset_id]["sha256"] != exclude):
            raise ValueError("Query source removed, restricted or changed")
        results = self.index.search_many(
            queries,
            inventory,
            scope=scope,
            limit=limit,
            exclude_source=exclude,
            include_generated=include_generated,
            tags=tags,
        )
        return dict(
            results=results,
            space=self.runtime.space,
            inventory_revision=getattr(inventory, "revision", None),
            mode="sound" if asset_id else "text",
            query_segments=len(queries),
            query_receipt={"asset_id": asset_id, "source_sha256": exclude}
            if asset_id
            else encoded["receipt"],
            limitations=[
                "Cosine is not a probability or proof of source identity.",
                "Generated descendants are not independent evidence about their ancestors.",
                "Only explicitly indexed, currently eligible segments are searched.",
            ],
        )
