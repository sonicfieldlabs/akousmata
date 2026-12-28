"""Live, local owner inventory. Model requests cannot supply arbitrary file paths."""

import hashlib
import json
import os
import re
import stat
import threading
from collections import OrderedDict, defaultdict, deque
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import urlopen

from akousmata_app.paths import open_store, store_root
from akousmata_app.records import card, resolve_audio_path, summary_line

from .runtime import digest


def content_hash(record):
    value = (
        str((record.get("audio") or {}).get("content_hash") or "").removeprefix("sha256:").lower()
    )
    return value if re.fullmatch("[a-f0-9]{64}", value) else None


def allowed(record):
    if not isinstance(record, dict):
        return False
    annotations = record.get("annotations")
    if isinstance(annotations, dict) and annotations.get("acoustic_excluded"):
        return False
    extensions = record.get("extensions")
    if isinstance(extensions, dict):
        ac_ext = extensions.get("akousmata.acoustic")
        if isinstance(ac_ext, dict) and ac_ext.get("excluded"):
            return False

    def restricted(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "privacy_mode" and (not isinstance(item, str) or item == "incognito"):
                    return True
                if key == "raw_audio_policy" and (
                    not isinstance(item, str) or item in {"not_stored", "withheld", "deleted"}
                ):
                    return True
                if (
                    key in {"consent", "consent_status", "permission"}
                    and isinstance(item, str)
                    and item in {"denied", "revoked", "withheld"}
                ):
                    return True
                if restricted(item):
                    return True
        elif isinstance(value, list):
            return any(restricted(v) for v in value)
        return False

    return not restricted(record)


class Inventory(dict):
    # Only a fully traversed authority may mark assets for maintenance.
    complete = False
    revision = None


class Catalog:
    def __init__(self):
        self.hashes = OrderedDict()
        self.lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.library = None

    def hash(self, path, info=None):
        def stamp(s):
            return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)

        key = stamp(info or path.stat())
        with self.lock:
            if key in self.hashes:
                self.hashes.move_to_end(key)
                return self.hashes[key]
        value = digest(path)
        if key != stamp(path.stat()):
            raise ValueError("Audio changed while reading its digest")
        with self.lock:
            self.hashes[key] = value
            if len(self.hashes) > 100000:
                self.hashes.popitem(last=False)
        return value

    def library_rows(self):
        base = os.getenv("AKOUSMATA_ACOUSTIC_GERM_URL")
        if not base:
            # A local-only inventory cannot authorize removing a remote binding.
            legacy = self.germ("/workspace/library")
            if not legacy:
                return [], None
            if legacy.get("has_more") or legacy.get("total_count", 0) > len(legacy["items"]):
                raise ValueError("Incomplete legacy GERM library")
            return legacy["items"], None
        with self.refresh_lock:
            cached = self.library
            path = "/workspace/library/acoustic"
            query = "?known_revision=" + cached[1] if cached and cached[0] == base else ""
            page = self.germ(path + query)
            if page.get("unchanged"):
                if not query or page["revision"] != cached[1]:
                    raise ValueError("Unexpected inventory revision")
                return cached[2], cached[1]
            revision = page["revision"]
            if not re.fullmatch("[a-f0-9]{64}", revision):
                raise ValueError("Invalid catalog revision")
            total = page["total_count"]
            if not 0 <= total <= 50000:
                raise ValueError("Library exceeds the 50000 sound inventory bound")
            rows = []
            while True:
                if (
                    page["revision"] != revision
                    or page["offset"] != len(rows)
                    or page["total_count"] != total
                    or len(page["items"]) > 1024
                ):
                    raise ValueError("Library changed during inventory")
                rows.extend(page["items"])
                if not page["has_more"]:
                    break
                if not page["items"] or len(rows) >= total:
                    raise ValueError("Incomplete library page")
                page = self.germ(f"{path}?offset={len(rows)}&revision={revision}")
            if len(rows) != total or len({r["key"] for r in rows}) != total:
                raise ValueError("Incomplete or duplicate library identities")
            self.library = (base, revision, rows)
            return rows, revision

    def germ(self, path):
        base = os.getenv("AKOUSMATA_ACOUSTIC_GERM_URL")
        if not base:
            return None
        parts = urlsplit(base)
        if (
            parts.scheme != "http"
            or parts.hostname not in {"127.0.0.1", "localhost", "::1"}
            or parts.username
            or parts.password
            or parts.path not in {"", "/"}
        ):
            raise ValueError("Acoustic library owner must be a configured loopback origin")
        try:
            with urlopen(base.rstrip("/") + path, timeout=20) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
        except HTTPError as exc:
            if exc.code == 404 and path.startswith("/library/audio/"):
                return None
            if exc.code == 409:
                raise ValueError("Library changed. Retry the operation.") from exc
            raise
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Library exceeds inventory bound")
        return json.loads(raw)

    def inventory(self):
        roots = [
            store_root().resolve(),
            *[
                Path(p).expanduser().resolve()
                for p in os.getenv("AKOUSMATA_ACOUSTIC_AUDIO_ROOTS", "").split(os.pathsep)
                if p
            ],
        ]
        parents = {}

        def checked(path):
            if not path:
                return None
            candidate = Path(path)
            try:
                parent = parents.get(candidate.parent)
                if parent is None:
                    parent = parents[candidate.parent] = candidate.parent.resolve(strict=True)
                path = parent / candidate.name
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    path = path.resolve(strict=True)
                    info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_size > 512 * 1024 * 1024
                    or not any(path.is_relative_to(root) for root in roots)
                ):
                    return None
                return path, info
            except (OSError, RuntimeError):
                return None

        store = open_store()
        try:
            rows = store.conn.execute("SELECT record FROM akousmata LIMIT 50001")
            version = hashlib.sha256()
            records = {}
            for (raw,) in rows:
                version.update(raw.encode() if isinstance(raw, str) else raw)
                record = json.loads(raw)
                records[record["akousma_id"]] = record
            if len(records) > 50000:
                raise ValueError("Archive exceeds the 50000 record inventory bound")
            eligible = {k: v for k, v in records.items() if allowed(v)}
            records_by_hash = {}
            for rid, record in eligible.items():
                sha = content_hash(record)
                if sha:
                    records_by_hash.setdefault(sha, []).append(rid)
            blocked_hashes = set()
            for rid, record in records.items():
                if rid in eligible:
                    continue
                sha = content_hash(record)
                if sha:
                    blocked_hashes.add(sha)
                path = checked(resolve_audio_path(store, record))
                if path:
                    blocked_hashes.add(self.hash(*path))
            items = Inventory()
            for rid, record in eligible.items():
                path = checked(resolve_audio_path(store, record))
                if not path:
                    continue
                path, info = path
                sha = self.hash(path, info)
                if sha in blocked_hashes:
                    continue
                items["record:" + rid] = dict(
                    id="record:" + rid,
                    kind="memory",
                    record_id=rid,
                    library_key=None,
                    card=card(record),
                    title=summary_line(record) or rid,
                    tags=record.get("tags") or [],
                    path=str(path),
                    sha256=sha,
                    generated=(record.get("provenance") or {}).get("source_type") == "generated",
                    parents=(record.get("lineage") or {}).get("parents") or [],
                )
            library, revision = self.library_rows()
            items.revision = revision
            items.complete = bool(revision)
            if library:
                generated_ids = {i["sound_id"] for i in library if i["kind"] == "generated"}
                children = defaultdict(list)
                for row in library:
                    for parent in row.get("parents", []):
                        if isinstance(parent, str):
                            children[parent].append(row["sound_id"])
                pending = deque(generated_ids)
                while pending:
                    for child in children[pending.popleft()]:
                        if child not in generated_ids:
                            generated_ids.add(child)
                            pending.append(child)
                for row in library:
                    key = row["key"]
                    if not re.fullmatch("[a-f0-9]{64}", key):
                        raise ValueError("Invalid library key")
                    refs = row.get("memory_ids") or []
                    refs = list(
                        set(
                            refs
                            + [
                                x["record_id"]
                                for x in row.get("memory_influences", [])
                                if x.get("record_id")
                            ]
                        )
                    )
                    if any(rid not in eligible for rid in refs) or not allowed(row):
                        continue
                    location = row if revision else self.germ("/library/audio/" + key + "/resolve")
                    if not location:
                        continue
                    path = checked(location["path"])
                    if not path:
                        items.complete = False
                        continue
                    path, info = path
                    sha = self.hash(path, info)
                    if sha in blocked_hashes:
                        continue
                    item = dict(
                        id="library:" + key,
                        kind="library",
                        library_key=key,
                        record_id=None,
                        title=row["title"],
                        tags=row.get("tags") or [],
                        path=str(path),
                        sha256=sha,
                        generated=row["sound_id"] in generated_ids,
                        parents=row.get("parents") or [],
                        memory_ids=refs,
                        sound_id=row["sound_id"],
                    )
                    items[item["id"]] = item
                    # A memory influence is not the source recording. Link only exact content.
                    for rid in records_by_hash.get(sha, []):
                        items["record:" + rid] = {
                            **item,
                            "id": "record:" + rid,
                            "kind": "memory",
                            "record_id": rid,
                            "title": summary_line(eligible[rid]) or rid,
                            "card": card(eligible[rid]),
                        }
            version.update((revision or "local").encode())
            for key, asset in items.items():
                version.update(key.encode())
                version.update(asset["sha256"].encode())
            items.revision = version.hexdigest()
            return items
        finally:
            store.close()
