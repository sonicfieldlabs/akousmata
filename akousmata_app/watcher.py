"""Durable scheduled auto-ingest and wiki lint for Akousmata."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from akousmata_app.paths import store_root

_EPOCH = "1970-01-01T00:00:00Z"
_DEAD_LETTER_LIMIT = 100
_STATE: dict[str, Any] = {
    "enabled": False,
    "started_at": None,
    "last_ingest_at": None,
    "ingested_count": 0,
    "last_lint_at": None,
    "last_lint_issues": None,
    "last_error": None,
    "derivative_grants_pending_review": 0,
    "cursor": {"created_at": _EPOCH, "akousma_id": "", "sequence": 0},
    "dead_letter": [],
}
_STOP = threading.Event()
_THREAD: threading.Thread | None = None
_LOCK = threading.RLock()
_RUN_LOCK = threading.Lock()


def status() -> dict[str, Any]:
    with _LOCK:
        return json.loads(json.dumps(_STATE))


def _state_path() -> Path:
    return store_root() / "watcher-state.json"


def _lock_path() -> Path:
    return store_root() / ".watcher.lock"


@contextmanager
def _process_lock(*, blocking: bool = True):
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        yield True
        return
    with path.open("a+b") as handle:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _load_state() -> tuple[str, str, list[dict[str, Any]], int]:
    path = _state_path()
    if not path.exists():
        return _EPOCH, "", [], 0
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        cursor = value.get("cursor") if isinstance(value, dict) else {}
        if not isinstance(cursor, dict):
            cursor = {}
        created_at = str(cursor.get("created_at") or _EPOCH)
        akousma_id = str(cursor.get("akousma_id") or "")
        raw_dl = value.get("dead_letter") if isinstance(value, dict) else []
        dead_letter = [item for item in raw_dl if isinstance(item, dict)][-_DEAD_LETTER_LIMIT:] if isinstance(raw_dl, list) else []
        sequence = cursor.get("sequence", 0)
        return created_at, akousma_id, dead_letter, sequence if type(sequence) is int and sequence >= 0 else 0
    except (OSError, json.JSONDecodeError):
        return _EPOCH, "", [], 0


def _load_cursor() -> tuple[str, str]:
    created_at, akousma_id, _, _ = _load_state()
    return created_at, akousma_id


def _save_cursor(created_at: str, akousma_id: str, dead_letter: list[dict[str, Any]] | None = None, *, sequence: int = 0) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    dl = list(dead_letter[-_DEAD_LETTER_LIMIT:]) if dead_letter is not None else _load_state()[2]
    payload = {
        "version": "0.3",
        "updated_at": _now(),
        "cursor": {"created_at": created_at, "akousma_id": akousma_id, "sequence": sequence},
        "dead_letter": dl,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".watcher-state-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    with _LOCK:
        _STATE["cursor"] = dict(payload["cursor"])
        _STATE["dead_letter"] = list(dl)


def _lint_issue_count(report: dict[str, Any]) -> int:
    count = 0
    for value in report.values():
        if isinstance(value, list):
            count += len(value)
        elif isinstance(value, dict):
            count += _lint_issue_count(value)
    return count


def run_once(*, lint: bool = False, batch_size: int = 100, blocking: bool = True) -> dict[str, Any]:
    """Reconcile every record after the durable cursor, then optionally lint."""
    from akousmata_app import wiki
    from akousmata_app.paths import open_store

    if not _RUN_LOCK.acquire(blocking=blocking):
        with _LOCK:
            return {"ingested": 0, "skipped": True, "cursor": dict(_STATE["cursor"]), "lint": None}
    try:
        with _process_lock(blocking=blocking) as acquired:
            if not acquired:
                with _LOCK:
                    return {"ingested": 0, "skipped": True, "cursor": dict(_STATE["cursor"]), "lint": None}
            cursor_at, cursor_id, dead_letter, sequence = _load_state()
            ingested = 0
            failed = 0
            diary_days: set[str] = set()
            store = open_store()
            try:
                from akousmata_app.derivatives import recover_derivatives
                recovery = recover_derivatives(store)
                from akousmata_app.research import proposals
                pending_research = proposals.reconcile(store, limit=min(100, max(1, batch_size)))
                with _LOCK:
                    _STATE["derivative_grants_pending_review"] = recovery["reauthorization_required"]
                    _STATE["research_pending"] = pending_research
                    _STATE["last_research_reconcile_at"] = _now()
                if batch_size <= 0:
                    raise ValueError("Watcher batch_size must be positive")
                horizon = store.change_sequence()
                while sequence < horizon:
                    fresh = store.changes_since(sequence, limit=batch_size)
                    if not fresh:
                        break
                    for change in fresh:
                        if change["sequence"] > horizon:
                            break
                        sequence = change["sequence"]
                        if change["event"] not in ("record", "overlay"):
                            continue
                        record_id = change["akousma_id"]
                        record = store.get(record_id)
                        if record is None:
                            continue
                        created_at = str(record.get("created_at") or cursor_at)
                        try:
                            wiki.ingest(store, record_id)
                            ingested += 1
                            payload = ((record.get("listening") or {}).get("human.note") or {})
                            kind = (payload.get("payload") or {}).get("kind") if isinstance(payload.get("payload"), dict) else None
                            if kind == "diary":
                                diary_days.add(created_at[:10])
                        except Exception as exc:  # noqa: BLE001 — dead-letter poison record instead of wedging cursor
                            failed += 1
                            dead_letter.append({
                                "akousma_id": record_id,
                                "created_at": created_at,
                                "error": str(exc)[:300],
                                "at": _now(),
                            })
                            dead_letter = dead_letter[-_DEAD_LETTER_LIMIT:]
                        if (created_at, record_id) > (cursor_at, cursor_id):
                            cursor_at, cursor_id = created_at, record_id
                    _save_cursor(cursor_at, cursor_id, dead_letter, sequence=sequence)
                    if len(fresh) < batch_size:
                        break
                for day in sorted(day for day in diary_days if day):
                    wiki.diary_digest(store, day)
                lint_report = wiki.lint(store) if lint else None
            finally:
                store.close()

            now = _now()
            with _LOCK:
                _STATE["ingested_count"] += ingested
                if ingested:
                    _STATE["last_ingest_at"] = now
                if lint_report is not None:
                    _STATE["last_lint_at"] = now
                    _STATE["last_lint_issues"] = _lint_issue_count(lint_report)
                _STATE["dead_letter"] = list(dead_letter)
                _STATE["last_error"] = None
            return {
                "ingested": ingested,
                "failed": failed,
                "cursor": {"created_at": cursor_at, "akousma_id": cursor_id, "sequence": sequence},
                "lint": lint_report,
            }
    finally:
        _RUN_LOCK.release()


def _run(ingest_seconds: float, lint_minutes: float) -> None:
    next_lint = time.monotonic()
    # Reconcile immediately on startup once a store exists; never create an empty
    # store directory before the host has opened one.
    while not _STOP.is_set():
        try:
            if (store_root() / "index.sqlite").exists():
                lint_due = time.monotonic() >= next_lint
                result = run_once(lint=lint_due, blocking=False)
                if lint_due and not result.get("skipped"):
                    next_lint = time.monotonic() + lint_minutes * 60
        except Exception as exc:  # noqa: BLE001 — maintenance must stay alive
            with _LOCK:
                _STATE["last_error"] = str(exc)
        if _STOP.wait(max(0.1, ingest_seconds)):
            break


def start(*, ingest_seconds: float = 60.0, lint_minutes: float = 30.0) -> None:
    global _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return
        cursor_at, cursor_id, dead_letter, sequence = _load_state()
        _STOP.clear()
        _STATE.update(
            {
                "enabled": True,
                "started_at": _now(),
                "last_error": None,
                "cursor": {"created_at": cursor_at, "akousma_id": cursor_id, "sequence": sequence},
                "dead_letter": list(dead_letter),
                "ingest_seconds": ingest_seconds,
                "lint_minutes": lint_minutes,
            }
        )
        _THREAD = threading.Thread(
            target=_run,
            args=(max(0.1, ingest_seconds), max(0.01, lint_minutes)),
            name="akousmata-watcher",
            daemon=True,
        )
        _THREAD.start()


def restart(*, ingest_seconds: float = 60.0, lint_minutes: float = 30.0) -> None:
    stop()
    start(ingest_seconds=ingest_seconds, lint_minutes=lint_minutes)


def stop() -> None:
    global _THREAD
    _STOP.set()
    with _LOCK:
        thread = _THREAD
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=5.0)
    with _LOCK:
        _STATE["enabled"] = False
        if _THREAD is thread and (thread is None or not thread.is_alive()):
            _THREAD = None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
