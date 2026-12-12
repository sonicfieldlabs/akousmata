"""Scale, cancellation and disclosure regressions for the acoustic owner."""

import sqlite3
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from akousma.model_ecology import embedding
from akousmata_app.acoustic import catalog
from akousmata_app.acoustic.runtime import MockRuntime
from akousmata_app.acoustic.service import Service
from test_acoustic import asset, harness, segment


def test_warm_eligible_inventory_past_five_thousand(tmp_path, monkeypatch):
    monkeypatch.setenv("AKOUSMATA_ACOUSTIC_GERM_URL", "http://localhost:5192")
    monkeypatch.setattr(catalog, "store_root", lambda: tmp_path)
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE akousmata(record TEXT)")
    monkeypatch.setattr(catalog, "open_store", lambda: SimpleNamespace(conn=db, close=lambda: None))
    owner = catalog.Catalog()
    rows = []
    for i in range(5002):
        path = tmp_path / f"{i}.wav"
        path.write_bytes(str(i).encode())
        rows.append(
            dict(key=f"{i:064x}", sound_id=str(i), title="clip", path=str(path), kind="recording")
        )
    revision = ["a" * 64]
    calls = []

    def page(path):
        calls.append(path)
        args = parse_qs(urlsplit(path).query)
        if args.get("known_revision") == revision:
            return dict(unchanged=True, revision=revision[0])
        start = int(args.get("offset", [0])[0])
        return dict(
            items=rows[start : start + 512],
            offset=start,
            total_count=len(rows),
            has_more=start + 512 < len(rows),
            revision=revision[0],
        )

    owner.germ = page
    hashes = []
    digest = catalog.digest

    def count(path):
        hashes.append(path)
        return digest(path)

    monkeypatch.setattr(catalog, "digest", count)
    try:
        first = owner.inventory()
        assert len(first) == 5002 and first.complete and len(hashes) == 5002
        calls.clear()
        hashes.clear()
        assert owner.inventory().revision == first.revision and not hashes and len(calls) == 1
        (tmp_path / "5001.wav").write_bytes(b"one change")
        assert owner.inventory().revision != first.revision and len(hashes) == 1
        rows[-1]["memory_ids"] = ["withdrawn"]
        revision[0] = "b" * 64
        assert "library:" + rows[-1]["key"] not in owner.inventory()
        owner.germ = lambda path: dict(
            items=[], total_count=10, revision="c" * 64, has_more=False, offset=0
        )
        with pytest.raises(ValueError, match="Incomplete"):
            owner.inventory()
    finally:
        db.close()


def test_other_model_can_route_cancel_by_job_and_failed_writes_release_lock(tmp_path, monkeypatch):
    svc, _, _, _ = harness(tmp_path)
    different = Service(tmp_path, runtime=MockRuntime(), catalog=svc.catalog)
    entered = threading.Event()

    def waiting(asset, cancel, job):
        entered.set()
        while True:
            cancel()
            time.sleep(0.01)

    monkeypatch.setattr(svc, "index_asset", waiting)
    job = svc.start(["one"])
    assert entered.wait(3)
    assert not different.cancel(job["id"])["cancellation_requested"]
    assert different.cancel(job["id"], any_model=True)["cancellation_requested"]
    assert svc.job_lock.acquire(timeout=3)
    svc.job_lock.release()
    assert svc.index.jobs()[0]["status"] == "cancelled"

    def fail(value):
        raise OSError("disk full")

    monkeypatch.setattr(svc.index, "save_job", fail)
    with pytest.raises(OSError):
        svc.start(["one"])
    assert not svc.job_lock.locked() and not svc.events


def test_filter_and_cluster_bound_before_allocation_and_stale_prune(tmp_path, monkeypatch):
    svc, _, _, _ = harness(tmp_path)
    space = embedding(segment("c" * 64)["embedding"])[0]
    index = svc.index
    generation = index.generation()
    index.save_asset("one", space, "c" * 64, [segment("c" * 64)])
    stale = catalog.Inventory()
    stale.complete = True
    stale.revision = "stale"
    assert not index.prune(stale, space=space, generation=generation)
    assert index.stats(space)["assets"] == 1

    def stream(*args):
        import numpy as np

        for i in range(5001):
            sha = f"{i:064x}"
            yield [(asset(str(i), sha), segment(sha), np.array([1.0, 0.0, 0.0]))]
        pytest.fail("cluster read beyond the limit")

    monkeypatch.setattr(index, "batches", stream)
    with pytest.raises(ValueError, match="5000"):
        index.cluster(space, {})


def test_backfill_batches_admission_and_commits_aliases(tmp_path):
    svc, a, rows, _ = harness(tmp_path)
    for i in range(7):
        rows[str(i)] = dict(a, id=str(i))
    checks = []

    def read():
        checks.append(True)
        return rows

    svc.catalog.inventory = read
    svc.start(list(rows))
    assert svc.job_lock.acquire(timeout=4)
    svc.job_lock.release()
    assert len(checks) == 2
    assert svc.index.jobs()[0]["completed"] == 8
    assert svc.index.stats(svc.runtime.space_id) == dict(assets=8, segments=1)
