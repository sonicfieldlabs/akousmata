"""Allow curation of retained 1.8 accounts without reauthoring their evidence.

Also maintains a transactional ``auditum_derivations`` index mapping
``derivation.source_genesis_ids`` back to indexed child ``.auditum`` archives so
encounter inspection surfaces derivative descendants cleanly while preserving
full rollback safety and forgetting cleanup.
"""
from __future__ import annotations

import json
import re
from typing import Any

from akousma import AkousmataStore
from akousma.auditum_bridge import _extract_layers_and_disclosures
from akousma.record_evolution import _same_json
from akousmata_app.derivatives import forget_with_derivatives, resolve_numeric

_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _extract_derivation_rows(child_genesis_id: str, layers: dict[str, dict[str, Any]]) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    for lid, layer in sorted(layers.items()):
        if not isinstance(layer, dict) or layer.get("kind") != "derivation":
            continue
        source_gids = layer.get("source_genesis_ids")
        if not isinstance(source_gids, list):
            continue
        operation = layer.get("operation") if isinstance(layer.get("operation"), str) else None
        actor = layer.get("actor")
        actor_id = actor.get("id") if isinstance(actor, dict) and isinstance(actor.get("id"), str) else None
        created_at = layer.get("created_at") if isinstance(layer.get("created_at"), str) else None
        seen_sources: set[str] = set()
        for sgid in source_gids:
            if not isinstance(sgid, str) or not _SHA256_REF_RE.fullmatch(sgid) or sgid in seen_sources:
                continue
            seen_sources.add(sgid)
            rows.append((child_genesis_id, sgid, lid, operation, actor_id, created_at))
    return rows


class SpectralStore(AkousmataStore):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_derivation_index()

    def _init_derivation_index(self) -> None:
        has_table = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auditum_derivations'"
        ).fetchone() is not None
        has_index = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='auditum_derivations_source_idx'"
        ).fetchone() is not None
        if has_table and has_index:
            return
        with self.write_transaction():
            existed = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='auditum_derivations'"
            ).fetchone() is not None
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS auditum_derivations (
                    child_genesis_id TEXT NOT NULL,
                    source_genesis_id TEXT NOT NULL,
                    layer_id TEXT NOT NULL,
                    operation TEXT,
                    actor_id TEXT,
                    created_at TEXT,
                    PRIMARY KEY (child_genesis_id, source_genesis_id, layer_id)
                )"""
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS auditum_derivations_source_idx "
                "ON auditum_derivations(source_genesis_id, child_genesis_id)"
            )
            if not existed:
                self._backfill_auditum_derivations()

    def _backfill_auditum_derivations(self, *, policies=None) -> None:
        rows = self.conn.execute("SELECT genesis_id FROM auditum_records").fetchall()
        for (gid,) in rows:
            try:
                _, _, _, layers, _ = self.verified_auditum(gid, policies=policies)
            except (KeyError, ValueError, OSError):
                continue
            drows = _extract_derivation_rows(gid, layers)
            if drows:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO auditum_derivations "
                    "(child_genesis_id, source_genesis_id, layer_id, operation, actor_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    drows,
                )

    def _replace_derivations(self, child_genesis_id: str, layers: dict[str, dict[str, Any]]) -> None:
        self.conn.execute("DELETE FROM auditum_derivations WHERE child_genesis_id=?", (child_genesis_id,))
        drows = _extract_derivation_rows(child_genesis_id, layers)
        if drows:
            self.conn.executemany(
                "INSERT OR REPLACE INTO auditum_derivations "
                "(child_genesis_id, source_genesis_id, layer_id, operation, actor_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                drows,
            )

    def _delete_derivations_for(self, genesis_ids: set[str]) -> None:
        if not genesis_ids:
            return
        vals = tuple(sorted(genesis_ids))
        placeholders = ",".join("?" for _ in vals)
        self.conn.execute(
            f"DELETE FROM auditum_derivations WHERE child_genesis_id IN ({placeholders}) "
            f"OR source_genesis_id IN ({placeholders})",
            vals + vals,
        )

    def put(self, record, **kwargs):
        if record.get("schema_version") == "1.8.0" and "supported_versions" not in kwargs:
            existing = self.get(record["akousma_id"])
            if existing is None or not _same_json(self._protected_account(existing), self._protected_account(record)):
                raise ValueError("New 1.8 evidence requires explicit host admission")
            retained = existing.get("extensions", {})
            bundle = retained.get("oida.spectral")
            kwargs.update(
                supported_versions=["1.8.0"],
                validate_native=lambda value: [] if _same_json(value, retained.get("akouo.agent-native")) else ["Changed native evidence"],
                resolve_object=lambda ref: resolve_numeric(self.root, ref)[1],
                resolve_representation=lambda ref: bundle if bundle and ref == bundle["sampled_representation"] else None,
            )
        return super().put(record, **kwargs)

    def put_auditum(self, path_or_bytes, *, policies=None, **kwargs):
        with self.write_transaction():
            summary = super().put_auditum(path_or_bytes, policies=policies, **kwargs)
            _, _, container, layers, _ = self.verified_auditum(summary["genesis_id"], policies=policies)
            if not layers:
                layers, _ = _extract_layers_and_disclosures(container)
            self._replace_derivations(summary["genesis_id"], layers)
            return summary

    def auditum_descendants(
        self,
        genesis_id: str,
        *,
        policies: list[Any] | None = None,
        allow_unverified_external_policy: bool = False,
    ) -> list[dict[str, Any]]:
        from akousmata_app.auditum_io import _inspection_metadata, archive_export_eligible

        if not isinstance(genesis_id, str) or not _SHA256_REF_RE.fullmatch(genesis_id):
            raise ValueError(f"Invalid genesis_id: {genesis_id!r}")
        visible = self._visible_archive.replace("auditum_records.", "r.")
        rows = self.conn.execute(
            f"""SELECT d.child_genesis_id, d.layer_id, d.operation, d.actor_id, d.created_at,
                       r.subject, r.projection, r.profiles_json, r.created_at AS archive_created_at, r.archive_sha256
                FROM auditum_derivations AS d
                JOIN auditum_records AS r ON r.genesis_id = d.child_genesis_id
                WHERE d.source_genesis_id = ? AND {visible}
                ORDER BY COALESCE(d.created_at, r.created_at, ''), d.child_genesis_id, d.layer_id""",
            (genesis_id,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        visible_status: dict[str, str | None] = {}
        for row in rows:
            child_gid = row["child_genesis_id"]
            if child_gid not in visible_status:
                allowed, _, ctx = archive_export_eligible(
                    self,
                    child_gid,
                    policies=policies,
                    allow_unverified_external_policy=allow_unverified_external_policy,
                )
                # Never disclose fields from an index row for a replaced snapshot.
                visible_status[child_gid] = (
                    ctx["summary"]["policy_status"]
                    if allowed and ctx and ctx["summary"]["archive_sha256"] == row["archive_sha256"]
                    else None
                )
            if visible_status[child_gid] is None:
                continue
            profiles = json.loads(row["profiles_json"]) if row["profiles_json"] else []
            out.append(_inspection_metadata({
                "genesis_id": child_gid,
                "layer_id": row["layer_id"],
                "operation": row["operation"],
                "actor_id": row["actor_id"],
                "created_at": row["created_at"] or row["archive_created_at"],
                "subject": row["subject"],
                "policy_status": visible_status[child_gid],
                "projection": row["projection"],
                "profiles": profiles if isinstance(profiles, list) else [],
            }))
        return out

    def forget_auditum(self, genesis_id: str, *args, **kwargs):
        with self.write_transaction():
            receipt = super().forget_auditum(genesis_id, *args, **kwargs)
            if receipt is not None:
                self._delete_derivations_for({genesis_id})
            return receipt

    def forget_with_receipt(self, akousma_id: str, *args, **kwargs):
        def _forget_and_clean(aid: str, *fargs, **fkwargs):
            clean_id = aid.removeprefix("urn:sfl:akousma:") if isinstance(aid, str) else aid
            linked_gids = {row[0] for row in self._linked_archives(clean_id)}
            if isinstance(clean_id, str) and _SHA256_REF_RE.fullmatch(clean_id):
                linked_gids.add(clean_id)
            receipt = super(SpectralStore, self).forget_with_receipt(aid, *fargs, **fkwargs)
            if receipt is not None:
                self._delete_derivations_for(linked_gids)
            return receipt

        return forget_with_derivatives(self, _forget_and_clean, akousma_id, *args, **kwargs)
