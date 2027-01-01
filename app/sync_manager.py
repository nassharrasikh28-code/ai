"""Offline-first <-> online hybrid synchronization skeleton for A.R.S.Y.

Safety guarantees:
- Strictly respects `local_only = 0` when exporting changes (never leaks private local facts).
- Disabled by default unless `ONLINE_SYNC_ENABLED=true`.
- Deterministic conflict resolution using Last-Write-Wins (UTC ISO-8601 `updated_at`)
  combined with monotonic `version` counters.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from app.memory_manager import MemoryManager, ROOT_DIR, utc_now_iso

SCHEMA_VERSION = 1


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class SyncManager:
    """Prepares export payloads and merges remote changes safely into local SQLite."""

    def __init__(
        self,
        memory_manager: MemoryManager,
        online_sync_enabled: bool | None = None,
        backup_dir: Path | str | None = None,
    ) -> None:
        self.memory = memory_manager
        self.online_sync_enabled = (
            _env_flag("ONLINE_SYNC_ENABLED", default=False)
            if online_sync_enabled is None
            else bool(online_sync_enabled)
        )
        self.backup_dir = (
            Path(backup_dir) if backup_dir is not None else ROOT_DIR / "memory" / "backups"
        )

    def get_sync_status(self) -> dict[str, Any]:
        """Return current sync configuration and count of pending exportable records."""
        with self.memory._connect() as conn:
            pending_memories = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE local_only = 0 AND sync_status = 'pending'"
            ).fetchone()[0]
            pending_sessions = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE local_only = 0 AND sync_status = 'pending'"
            ).fetchone()[0]
            pending_messages = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE local_only = 0 AND sync_status = 'pending'"
            ).fetchone()[0]
            local_only_memories = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE local_only = 1"
            ).fetchone()[0]

        return {
            "online_sync_enabled": self.online_sync_enabled,
            "device_id": self.memory.device_id,
            "pending_memories": int(pending_memories),
            "pending_sessions": int(pending_sessions),
            "pending_messages": int(pending_messages),
            "protected_local_only_memories": int(local_only_memories),
        }

    def export_pending_changes(
        self,
        limit: int = 200,
        include_messages: bool = False,
        save_snapshot: bool = False,
    ) -> dict[str, Any]:
        """Export only records with `local_only = 0` and `sync_status = 'pending'`.

        Never includes rows marked `local_only = 1`.
        """
        with self.memory._connect() as conn:
            mem_rows = conn.execute(
                """
                SELECT key, value, category, importance, source_session_id,
                       device_id, created_at, updated_at, version, local_only, sync_status
                FROM memories
                WHERE local_only = 0 AND sync_status = 'pending'
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

            sess_rows = conn.execute(
                """
                SELECT id, title, active_project, device_id,
                       created_at, updated_at, version, local_only, sync_status
                FROM sessions
                WHERE local_only = 0 AND sync_status = 'pending'
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

            msg_rows = []
            if include_messages:
                msg_rows = conn.execute(
                    """
                    SELECT id, session_id, role, content, model_used, brain_role,
                           device_id, created_at, updated_at, version, local_only, sync_status
                    FROM messages
                    WHERE local_only = 0 AND sync_status = 'pending'
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "device_id": self.memory.device_id,
            "exported_at": utc_now_iso(),
            "online_sync_enabled": self.online_sync_enabled,
            "records": {
                "memories": [dict(r) for r in mem_rows],
                "sessions": [dict(r) for r in sess_rows],
                "messages": [dict(r) for r in msg_rows],
            },
        }

        if save_snapshot:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            ts = utc_now_iso().replace(":", "").replace(".", "_")
            snapshot_path = self.backup_dir / f"sync_export_{ts}.json"
            snapshot_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            payload["snapshot_path"] = str(snapshot_path)

        return payload

    def mark_memories_synced(self, keys: list[str]) -> int:
        """Mark successfully pushed non-local_only memories as `synced`."""
        clean_keys = [k.strip().lower() for k in keys if k and k.strip()]
        if not clean_keys:
            return 0
        placeholders = ",".join("?" for _ in clean_keys)
        with self.memory._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE memories
                SET sync_status = 'synced'
                WHERE local_only = 0 AND key IN ({placeholders})
                """,
                clean_keys,
            )
        return int(cur.rowcount)

    def import_remote_changes(
        self,
        remote_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge remote memory changes using Last-Write-Wins + monotonic versioning.

        Conflict resolution rules:
        1. Never overwrite a local record with `local_only = 1` (`skipped_local_only`).
        2. Never import a remote record flagged `local_only = 1` (`skipped_local_only`).
        3. If key does not exist locally -> insert remote record with `sync_status = 'synced'`.
        4. If key exists locally:
           - Compare `updated_at` (ISO-8601 UTC) for Last-Write-Wins:
             * `remote.updated_at > local.updated_at` -> remote wins; stored version is
               `max(local.version + 1, remote.version)` if values differ else `max(local.version, remote.version)`.
             * `remote.updated_at < local.updated_at` -> local wins (`kept_local`); local row
               remains `pending` so newer local change can propagate later.
             * `remote.updated_at == local.updated_at`:
               - Higher `version` wins.
               - If version is equal and value differs, deterministic tie-break by `device_id`
                 (lexicographically greater wins) and increment version by 1.
        """
        records = remote_payload.get("records", {}) if isinstance(remote_payload, dict) else {}
        remote_memories = records.get("memories", []) if isinstance(records, dict) else []

        summary: dict[str, Any] = {
            "inserted": 0,
            "updated": 0,
            "kept_local": 0,
            "unchanged": 0,
            "skipped_local_only": 0,
            "invalid": 0,
            "conflicts": [],
        }

        with self.memory._connect() as conn:
            for item in remote_memories:
                if not isinstance(item, dict):
                    summary["invalid"] += 1
                    continue

                key = str(item.get("key", "")).strip().lower()
                value = str(item.get("value", "")).strip()
                if not key or not value:
                    summary["invalid"] += 1
                    continue

                if int(item.get("local_only", 0)) == 1:
                    summary["skipped_local_only"] += 1
                    continue

                remote_category = str(item.get("category", "general")).strip() or "general"
                remote_importance = max(1, min(5, int(item.get("importance", 3))))
                remote_device = str(item.get("device_id", "remote_unknown")).strip() or "remote_unknown"
                remote_created = str(item.get("created_at") or utc_now_iso())
                remote_updated = str(item.get("updated_at") or remote_created)
                remote_version = max(1, int(item.get("version", 1)))
                remote_source_session = item.get("source_session_id")

                local = conn.execute(
                    "SELECT * FROM memories WHERE key = ?",
                    (key,),
                ).fetchone()

                if local is None:
                    conn.execute(
                        """
                        INSERT INTO memories (
                            key, value, category, importance, source_session_id,
                            device_id, created_at, updated_at, version, local_only, sync_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'synced')
                        """,
                        (
                            key,
                            value,
                            remote_category,
                            remote_importance,
                            remote_source_session,
                            remote_device,
                            remote_created,
                            remote_updated,
                            remote_version,
                        ),
                    )
                    summary["inserted"] += 1
                    continue

                if int(local["local_only"]) == 1:
                    summary["skipped_local_only"] += 1
                    continue

                local_updated = str(local["updated_at"])
                local_version = int(local["version"])
                local_value = str(local["value"])
                local_device = str(local["device_id"])

                # Same payload already converged
                if local_value == value and local["category"] == remote_category:
                    resolved_version = max(local_version, remote_version)
                    resolved_updated = max(local_updated, remote_updated)
                    conn.execute(
                        """
                        UPDATE memories
                        SET version = ?, updated_at = ?, sync_status = 'synced'
                        WHERE key = ?
                        """,
                        (resolved_version, resolved_updated, key),
                    )
                    summary["unchanged"] += 1
                    continue

                # Determine winner: Last-Write-Wins (updated_at) + version tie-breaker
                remote_wins = False
                if remote_updated > local_updated:
                    remote_wins = True
                    resolution_reason = "lww_remote_newer_timestamp"
                elif remote_updated < local_updated:
                    remote_wins = False
                    resolution_reason = "lww_local_newer_timestamp"
                elif remote_version > local_version:
                    remote_wins = True
                    resolution_reason = "equal_timestamp_remote_higher_version"
                elif remote_version < local_version:
                    remote_wins = False
                    resolution_reason = "equal_timestamp_local_higher_version"
                else:
                    remote_wins = remote_device > local_device
                    resolution_reason = "tie_break_device_id"

                if remote_wins:
                    next_version = max(remote_version, local_version + 1)
                    conn.execute(
                        """
                        UPDATE memories
                        SET value = ?,
                            category = ?,
                            importance = ?,
                            source_session_id = COALESCE(?, source_session_id),
                            device_id = ?,
                            updated_at = ?,
                            version = ?,
                            sync_status = 'synced'
                        WHERE key = ?
                        """,
                        (
                            value,
                            remote_category,
                            remote_importance,
                            remote_source_session,
                            remote_device,
                            remote_updated,
                            next_version,
                            key,
                        ),
                    )
                    summary["updated"] += 1
                    summary["conflicts"].append(
                        {
                            "key": key,
                            "winner": "remote",
                            "reason": resolution_reason,
                            "new_version": next_version,
                        }
                    )
                else:
                    # Keep local data, ensure monotonic version stays >= remote_version
                    next_version = max(local_version, remote_version + 1)
                    conn.execute(
                        """
                        UPDATE memories
                        SET version = ?, sync_status = 'pending'
                        WHERE key = ?
                        """,
                        (next_version, key),
                    )
                    summary["kept_local"] += 1
                    summary["conflicts"].append(
                        {
                            "key": key,
                            "winner": "local",
                            "reason": resolution_reason,
                            "new_version": next_version,
                        }
                    )

        return summary
