"""Content/segment/encoder-addressed side index with live eligibility filtering."""

import hashlib
import heapq
import json
import sqlite3
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

import numpy as np
from akousma.model_ecology import embedding


def identity(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Index:
    def __init__(self, root):
        self._vectors = OrderedDict()
        self._cache_lock = Lock()
        self._generation = None
        self._cache_bytes = 0
        self.path = Path(root) / "acoustic.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS vectors(key TEXT PRIMARY KEY, space TEXT NOT NULL, source TEXT NOT NULL, start REAL NOT NULL, end REAL NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS vector_space ON vectors(space);
            CREATE TABLE IF NOT EXISTS bindings(asset TEXT NOT NULL, vector TEXT NOT NULL, PRIMARY KEY(asset,vector));
            CREATE INDEX IF NOT EXISTS vector_bindings ON bindings(vector);
            CREATE TABLE IF NOT EXISTS revision (id INTEGER PRIMARY KEY, generation INTEGER);
            INSERT OR IGNORE INTO revision VALUES(1,0);
            CREATE TRIGGER IF NOT EXISTS vectors_added AFTER INSERT ON vectors BEGIN UPDATE revision SET generation=generation+1; END;
            CREATE TRIGGER IF NOT EXISTS vectors_changed AFTER UPDATE ON vectors BEGIN UPDATE revision SET generation=generation+1; END;
            CREATE TRIGGER IF NOT EXISTS vectors_removed AFTER DELETE ON vectors BEGIN UPDATE revision SET generation=generation+1; END;
            CREATE TABLE IF NOT EXISTS cancellations(id TEXT PRIMARY KEY);
            CREATE TRIGGER IF NOT EXISTS bindings_added AFTER INSERT ON bindings BEGIN UPDATE revision SET generation=generation+1; END;
            CREATE TRIGGER IF NOT EXISTS bindings_removed AFTER DELETE ON bindings BEGIN UPDATE revision SET generation=generation+1; END;
            CREATE TABLE IF NOT EXISTS queries(key TEXT PRIMARY KEY,payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,payload TEXT NOT NULL);
            """)
        self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        try:
            with db:
                yield db
        finally:
            db.close()

    def cached(self, space, source, start, end):
        key = identity([space, source, start, end])
        with self.connect() as db:
            row = db.execute("SELECT payload FROM vectors WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_asset(self, asset, space, source, segments, *, append=False, aliases=(), job_id=None):
        # Commit a complete asset atomically; never overwrite another encoder's bindings.
        validated = []
        for segment in segments:
            parsed = embedding(segment["embedding"])
            if parsed is None or parsed[0] != space:
                raise ValueError("Embedding space mismatch")
            r = segment["receipt"]
            if r["source_sha256"] != source or not 0 <= r["start_seconds"] < r["end_seconds"]:
                raise ValueError("Invalid segment provenance")
            key = identity([space, source, r["start_seconds"], r["end_seconds"]])
            validated.append((key, segment))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                job_id
                and db.execute("SELECT 1 FROM cancellations WHERE id=?", (job_id,)).fetchone()
            ):
                raise InterruptedError("Cancelled by operator")
            if not append:
                db.execute(
                    "DELETE FROM bindings WHERE asset=? AND vector IN (SELECT key FROM vectors WHERE space=?)",
                    (asset, space),
                )
            for key, segment in validated:
                r = segment["receipt"]
                db.execute(
                    "INSERT OR IGNORE INTO vectors VALUES(?,?,?,?,?,?)",
                    (
                        key,
                        space,
                        source,
                        r["start_seconds"],
                        r["end_seconds"],
                        json.dumps(segment, allow_nan=False),
                    ),
                )
                db.executemany(
                    "INSERT OR IGNORE INTO bindings VALUES(?,?)",
                    ((aid, key) for aid in {asset, *aliases}),
                )

    def generation(self):
        with self.connect() as db:
            return db.execute("SELECT generation FROM revision").fetchone()[0]

    def prune(self, eligible, *, space, generation, keep_absent=False):
        """Maintenance only. Refuse incomplete snapshots and concurrent commits."""
        if not getattr(eligible, "complete", False) or not eligible.revision:
            return False
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if generation != db.execute("SELECT generation FROM revision").fetchone()[0]:
                return False
            db.execute("CREATE TEMP TABLE live(asset TEXT PRIMARY KEY,source TEXT)")
            db.executemany(
                "INSERT INTO live VALUES(?,?)", ((k, v["sha256"]) for k, v in eligible.items())
            )
            db.execute(
                """DELETE FROM bindings WHERE EXISTS (
                SELECT 1 FROM vectors v WHERE v.key=bindings.vector AND v.space=?
                AND (?=0 OR EXISTS(SELECT 1 FROM live l WHERE l.asset=bindings.asset))
                AND NOT EXISTS(SELECT 1 FROM live l WHERE l.asset=bindings.asset AND l.source=v.source))""",
                (space, keep_absent),
            )
            db.execute(
                "DELETE FROM vectors WHERE space=? AND NOT EXISTS (SELECT 1 FROM bindings WHERE vector=vectors.key)",
                (space,),
            )
            return True

    def segments(self, asset, space, source):
        with self.connect() as db:
            return [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT v.payload FROM vectors v JOIN bindings b ON b.vector=v.key WHERE b.asset=? AND v.space=? AND v.source=? ORDER BY v.start LIMIT 257",
                    (asset, space, source),
                )
            ]

    def query_cache(self, key, value=None):
        with self.connect() as db:
            if value is not None:
                db.execute("INSERT OR REPLACE INTO queries VALUES(?,?)", (key, json.dumps(value)))
                db.execute(
                    "DELETE FROM queries WHERE rowid NOT IN (SELECT rowid FROM queries ORDER BY rowid DESC LIMIT 128)"
                )
                return value
            row = db.execute("SELECT payload FROM queries WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def search(
        self,
        query,
        eligible,
        *,
        scope="all",
        limit=10,
        exclude_source=None,
        include_generated=False,
    ):
        return self.search_many(
            [query],
            eligible,
            scope=scope,
            limit=limit,
            exclude_source=exclude_source,
            include_generated=include_generated,
        )

    def search_many(
        self,
        queries,
        eligible,
        *,
        scope="all",
        limit=10,
        exclude_source=None,
        include_generated=False,
        tags=(),
    ):
        if not 1 <= limit <= 100 or len(queries) > 256:
            raise ValueError("Select up to 256 query segments and 100 results")
        parsed_queries = []
        for query in queries:
            parsed = embedding(query)
            if parsed is None:
                raise ValueError("Invalid query embedding")
            parsed_queries.append(parsed)
        if not parsed_queries:
            return []
        space = parsed_queries[0][0]
        if any(p[0] != space for p in parsed_queries):
            raise ValueError("Embedding space mismatch across query segments")
        vectors = np.asarray([q[1] for q in parsed_queries], dtype=np.float64)
        norms = np.linalg.norm(vectors, axis=1)
        if not np.all(norms > 0):
            raise ValueError("Zero query vector")
        query = (vectors / norms[:, None]).T
        groups = {}
        for batch in self.batches(space, eligible, scope, include_generated, tags, exclude_source):
            scores = (np.stack([entry[2] for entry in batch]) @ query).max(axis=1)
            for (asset, payload, _), score in zip(batch, scores, strict=True):
                source = asset["sha256"]
                if source in groups and groups[source]["score"] >= score:
                    continue
                entry = {k: v for k, v in asset.items() if k not in {"path", "sha256"}}
                entry.update(
                    score=float(score),
                    basis="Uncalibrated cosine resemblance",
                    segment=payload["receipt"],
                    space=payload["embedding"]["space"],
                    deployment_id=payload["deployment_id"],
                    source_sha256=source,
                )
                groups[source] = entry
            # Deduplicate by content before each reduction. A later, better segment
            # from a discarded source can still enter the global top k.
            top = heapq.nsmallest(limit, groups.values(), key=lambda x: (-x["score"], x["id"]))
            groups = {item["source_sha256"]: item for item in top}
        return [dict(item, score=round(item["score"], 6)) for item in groups.values()]

    def _load(self, db, revision, space, keys):
        with self._cache_lock:
            if self._generation != revision:
                self._generation = revision
                self._vectors.clear()
                self._cache_bytes = 0
            found = {}
            for key in keys:
                if key in self._vectors:
                    found[key] = self._vectors[key][:2]
                    self._vectors.move_to_end(key)
            missing = list(keys - found.keys())
            if missing:
                for key, raw in db.execute(
                    "SELECT key,payload FROM vectors WHERE key IN (SELECT value FROM json_each(?))",
                    (json.dumps(missing),),
                ):
                    payload = json.loads(raw)
                    parsed = embedding(payload["embedding"])
                    if not parsed or parsed[0] != space:
                        continue
                    v = np.asarray(parsed[1], dtype=np.float64)
                    norm = np.linalg.norm(v)
                    if not (norm > 0 and np.isfinite(norm)):
                        continue
                    del payload["embedding"]["vector"]
                    found[key] = (payload, v / norm)
                    size = v.nbytes + len(raw)
                    self._vectors[key] = (*found[key], size)
                    self._cache_bytes += size
                    while self._cache_bytes > 64 * 1024 * 1024 or len(self._vectors) > 16384:
                        self._cache_bytes -= self._vectors.popitem(last=False)[1][2]
            return found

    def batches(self, space, eligible, scope, include_generated, tags, exclude=None):
        # Binding and eligibility checks are live, vectors use a bounded revision cache.
        wanted = set(tags)
        with self.connect() as db:
            db.execute("BEGIN")
            revision = db.execute("SELECT generation FROM revision").fetchone()[0]
            rows = db.execute(
                """SELECT b.asset,b.vector,v.source FROM bindings b JOIN vectors v ON b.vector=v.key
                WHERE v.space=? ORDER BY b.asset,b.vector""",
                (space,),
            )
            while page := rows.fetchmany(256):
                selected = []
                for aid, key, source in page:
                    asset = eligible.get(aid)
                    if not asset or asset["sha256"] != source or source == exclude:
                        continue
                    if scope != "all" and asset["kind"] != scope:
                        continue
                    if asset.get("generated") and not include_generated:
                        continue
                    if wanted.issubset(asset.get("tags", [])):
                        selected.append((asset, key))
                if not selected:
                    continue
                found = self._load(db, revision, space, {key for _, key in selected})
                batch = [
                    (a, *found[k])
                    for a, k in selected
                    if k in found and found[k][0]["receipt"]["source_sha256"] == a["sha256"]
                ]
                if batch:
                    yield batch

    def cluster(
        self,
        space,
        eligible,
        *,
        dimensions=2,
        scope="all",
        include_generated=False,
        tags=(),
        method="pca",
        seed=42,
    ):
        rows = []
        vectors = []
        unique = set()
        size = 0
        for batch in self.batches(space, eligible, scope, include_generated, tags):
            for asset, payload, vector in batch:
                r = payload["receipt"]
                key = (r["source_sha256"], r["start_seconds"], r["end_seconds"])
                if key in unique:
                    continue
                size += vector.nbytes
                if len(rows) >= 5000 or size > 64 * 1024 * 1024:
                    raise ValueError(
                        "Select fewer segments with metadata filters (5000 segments, 64 MiB)"
                    )
                unique.add(key)
                rows.append((asset, payload))
                vectors.append(vector)
        indices = range(len(rows))
        if not rows:
            return dict(method=method, dimensions=dimensions, points=[])
        matrix = np.stack(vectors)
        params = {}
        if method == "pca":
            centered = matrix - matrix.mean(axis=0)
            _, _, vt = np.linalg.svd(centered, full_matrices=False)
            axes = vt[:dimensions]
            axes *= np.sign(axes[np.arange(len(axes)), np.abs(axes).argmax(axis=1)])[:, None]
            coords = np.pad(centered @ axes.T, ((0, 0), (0, dimensions - len(axes))))
        else:
            try:
                from umap import UMAP
            except ImportError as exc:
                raise ValueError("Optional UMAP profile is unavailable") from exc
            if len(indices) < dimensions + 2:
                raise ValueError("Too few distinct segments for UMAP")
            params = dict(
                n_neighbors=min(15, len(indices) - 1),
                min_dist=0.1,
                random_state=seed,
                metric="cosine",
            )
            coords = UMAP(n_components=dimensions, **params).fit_transform(matrix)
        return dict(
            method=method,
            parameters=params,
            dimensions=dimensions,
            points=[
                dict(
                    asset_id=rows[i][0]["id"],
                    segment=rows[i][1]["receipt"],
                    coordinates=point.tolist(),
                )
                for i, point in zip(indices, coords, strict=True)
            ],
        )

    def cancel(self, job_id, space=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM jobs WHERE id=?", (job_id,)).fetchone()
            job = json.loads(row[0]) if row else {}
            if (space and job.get("space") != space) or job.get("status") not in {
                "queued",
                "running",
                "cancelling",
            }:
                return False
            db.execute("INSERT OR IGNORE INTO cancellations VALUES(?)", (job_id,))
            db.execute(
                "UPDATE jobs SET payload=json_set(payload,'$.status','cancelling') WHERE id=?",
                (job_id,),
            )
            return True

    def cancelled(self, job_id):
        with self.connect() as db:
            return (
                db.execute("SELECT 1 FROM cancellations WHERE id=?", (job_id,)).fetchone()
                is not None
            )

    def save_job(self, value):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM cancellations WHERE id=?", (value["id"],)).fetchone():
                active = value["status"] in {"running", "queued", "cancelling"}
                value = dict(value, status="cancelling" if active else "cancelled")
                if not active:
                    db.execute("DELETE FROM cancellations WHERE id=?", (value["id"],))
            db.execute("INSERT OR REPLACE INTO jobs VALUES(?,?)", (value["id"], json.dumps(value)))

    def jobs(self):
        with self.connect() as db:
            return [
                json.loads(r[0])
                for r in db.execute("SELECT payload FROM jobs ORDER BY rowid DESC LIMIT 20")
            ]

    def stats(self, space):
        with self.connect() as db:
            assets = db.execute(
                "SELECT COUNT(DISTINCT b.asset) FROM bindings b JOIN vectors v ON b.vector=v.key WHERE v.space=?",
                (space,),
            ).fetchone()[0]
            vectors = db.execute("SELECT COUNT(*) FROM vectors WHERE space=?", (space,)).fetchone()[
                0
            ]
        return dict(assets=assets, segments=vectors)
