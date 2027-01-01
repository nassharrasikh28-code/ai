"""Offline-first SQLite memory manager for A.R.S.Y.

Uses relative paths via pathlib.Path for 100% portability across changing
Windows SSD drive letters, ensures clean connection closure on every operation,
and provides FTS5 full-text search plus hybrid sync metadata columns.
"""

from __future__ import annotations

import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = ROOT_DIR / "memory" / "jarvis.db"


def utc_now_iso() -> str:
    """Return current UTC timestamp in sortable ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class MemoryManager:
    """Manages SQLite persistence for sessions, messages, memories (FTS5), and tool logs."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        device_id: str | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        self.device_id = (device_id or os.getenv("DEVICE_ID") or "local_ssd").strip()
        self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open a SQLite connection, run inside a transaction, and always close cleanly."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA journal_mode = WAL;")
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        """Initialize tables, indexes, FTS5 virtual table, and sync triggers."""
        schema_sql = """
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            active_project TEXT NOT NULL DEFAULT 'A.R.S.Y. Phase 1',
            device_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            local_only INTEGER NOT NULL DEFAULT 0,
            sync_status TEXT NOT NULL DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            model_used TEXT,
            brain_role TEXT,
            device_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            local_only INTEGER NOT NULL DEFAULT 0,
            sync_status TEXT NOT NULL DEFAULT 'pending',
            FOREIGN KEY (session_id) REFERENCES sessions(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL UNIQUE,
            value TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'general',
            importance INTEGER NOT NULL DEFAULT 3,
            source_session_id TEXT,
            device_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            local_only INTEGER NOT NULL DEFAULT 0,
            sync_status TEXT NOT NULL DEFAULT 'pending'
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
            key,
            value,
            category,
            content='memories',
            content_rowid='id',
            tokenize='unicode61'
        );

        CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
            INSERT INTO memories_fts(rowid, key, value, category)
            VALUES (new.id, new.key, new.value, new.category);
        END;

        CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, key, value, category)
            VALUES ('delete', old.id, old.key, old.value, old.category);
        END;

        CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, key, value, category)
            VALUES ('delete', old.id, old.key, old.value, old.category);
            INSERT INTO memories_fts(rowid, key, value, category)
            VALUES (new.id, new.key, new.value, new.category);
        END;

        CREATE TABLE IF NOT EXISTS tool_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            tool_name TEXT NOT NULL,
            input_summary TEXT NOT NULL,
            output_summary TEXT NOT NULL,
            status TEXT NOT NULL,
            duration_ms INTEGER NOT NULL DEFAULT 0,
            device_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            local_only INTEGER NOT NULL DEFAULT 1,
            sync_status TEXT NOT NULL DEFAULT 'local_only'
        );

        CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
        CREATE INDEX IF NOT EXISTS idx_memories_sync ON memories(sync_status, local_only);
        CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category);
        CREATE INDEX IF NOT EXISTS idx_tool_logs_session ON tool_logs(session_id, created_at);
        """
        with self._connect() as conn:
            conn.executescript(schema_sql)

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------
    def create_session(
        self,
        title: str = "Sesi CLI A.R.S.Y.",
        active_project: str = "A.R.S.Y. Phase 1",
        local_only: bool = False,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Create and persist a new conversation session."""
        sid = session_id or f"sess_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        local_flag = 1 if local_only else 0
        sync_status = "local_only" if local_flag else "pending"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    id, title, active_project, device_id,
                    created_at, updated_at, version, local_only, sync_status
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (sid, title, active_project, self.device_id, now, now, local_flag, sync_status),
            )
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        return dict(row)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_session_project(self, session_id: str, active_project: str) -> bool:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE sessions
                SET active_project = ?,
                    updated_at = ?,
                    version = version + 1,
                    sync_status = CASE WHEN local_only = 1 THEN 'local_only' ELSE 'pending' END
                WHERE id = ?
                """,
                (active_project, now, session_id),
            )
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Messages
    # ------------------------------------------------------------------
    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        model_used: str | None = None,
        brain_role: str | None = None,
        local_only: bool = False,
    ) -> int:
        """Append a message to a session and touch the session updated_at timestamp."""
        now = utc_now_iso()
        local_flag = 1 if local_only else 0
        sync_status = "local_only" if local_flag else "pending"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (
                    session_id, role, content, model_used, brain_role,
                    device_id, created_at, updated_at, version, local_only, sync_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    session_id,
                    role,
                    content,
                    model_used,
                    brain_role,
                    self.device_id,
                    now,
                    now,
                    local_flag,
                    sync_status,
                ),
            )
            conn.execute(
                """
                UPDATE sessions
                SET updated_at = ?,
                    version = version + 1,
                    sync_status = CASE WHEN local_only = 1 THEN 'local_only' ELSE 'pending' END
                WHERE id = ?
                """,
                (now, session_id),
            )
            return int(cur.lastrowid)

    def get_session_messages(self, session_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """Return the latest N messages for a session in chronological order."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM messages
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) sub
                ORDER BY id ASC
                """,
                (session_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Memories (Upsert + Version Increment + FTS5 Search)
    # ------------------------------------------------------------------
    def upsert_memory(
        self,
        key: str,
        value: str,
        category: str = "general",
        importance: int = 3,
        source_session_id: str | None = None,
        local_only: bool = False,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a memory or update it by key, incrementing version when the value changes."""
        clean_key = key.strip().lower()
        clean_value = value.strip()
        if not clean_key:
            raise ValueError("Memory key tidak boleh kosong.")
        if not clean_value:
            raise ValueError("Memory value tidak boleh kosong.")

        clamped_importance = max(1, min(5, int(importance)))
        local_flag = 1 if local_only else 0
        sync_status = "local_only" if local_flag else "pending"
        dev_id = (device_id or self.device_id).strip()
        now = utc_now_iso()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM memories WHERE key = ?",
                (clean_key,),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO memories (
                        key, value, category, importance, source_session_id,
                        device_id, created_at, updated_at, version, local_only, sync_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        clean_key,
                        clean_value,
                        category.strip() or "general",
                        clamped_importance,
                        source_session_id,
                        dev_id,
                        now,
                        now,
                        local_flag,
                        sync_status,
                    ),
                )
                row = conn.execute("SELECT * FROM memories WHERE key = ?", (clean_key,)).fetchone()
                result = dict(row)
                result["action"] = "inserted"
                result["changed"] = True
                return result

            value_changed = existing["value"] != clean_value
            meta_changed = (
                existing["category"] != (category.strip() or "general")
                or int(existing["importance"]) != clamped_importance
                or int(existing["local_only"]) != local_flag
            )

            if not value_changed and not meta_changed:
                result = dict(existing)
                result["action"] = "unchanged"
                result["changed"] = False
                return result

            new_version = int(existing["version"]) + (1 if value_changed else 0)
            if meta_changed and not value_changed:
                new_version = int(existing["version"]) + 1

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
                    local_only = ?,
                    sync_status = ?
                WHERE key = ?
                """,
                (
                    clean_value,
                    category.strip() or "general",
                    clamped_importance,
                    source_session_id,
                    dev_id,
                    now,
                    new_version,
                    local_flag,
                    sync_status,
                    clean_key,
                ),
            )
            row = conn.execute("SELECT * FROM memories WHERE key = ?", (clean_key,)).fetchone()
            result = dict(row)
            result["action"] = "updated"
            result["changed"] = True
            return result

    def get_memory(self, key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE key = ?",
                (key.strip().lower(),),
            ).fetchone()
        return dict(row) if row else None

    def list_memories(
        self,
        limit: int = 50,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if category:
                rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE category = ?
                    ORDER BY importance DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (category.strip(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM memories
                    ORDER BY importance DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def delete_memory(self, key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM memories WHERE key = ?",
                (key.strip().lower(),),
            )
        return cur.rowcount > 0

    @staticmethod
    def _build_fts_query(raw_query: str) -> str:
        """Convert arbitrary user text into a safe FTS5 OR query."""
        tokens = re.findall(r"[0-9A-Za-z_]{2,}", raw_query.lower())
        if not tokens:
            return ""
        # Deduplicate while preserving order; limit to 8 tokens for focused matching
        unique_tokens = list(dict.fromkeys(tokens))[:8]
        return " OR ".join(f'"{tok}"*' for tok in unique_tokens)

    def search_memories(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Search memories using FTS5 BM25 ranking with a safe LIKE fallback."""
        fts_query = self._build_fts_query(query)
        rows: list[sqlite3.Row] = []
        with self._connect() as conn:
            if fts_query:
                try:
                    rows = conn.execute(
                        """
                        SELECT m.*, bm25(memories_fts) AS rank_score
                        FROM memories_fts
                        JOIN memories m ON m.id = memories_fts.rowid
                        WHERE memories_fts MATCH ?
                        ORDER BY rank_score ASC, m.importance DESC, m.updated_at DESC
                        LIMIT ?
                        """,
                        (fts_query, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []

            if not rows and query.strip():
                like_pattern = f"%{query.strip()}%"
                rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE key LIKE ? OR value LIKE ? OR category LIKE ?
                    ORDER BY importance DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (like_pattern, like_pattern, like_pattern, limit),
                ).fetchall()

        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Tool Logs
    # ------------------------------------------------------------------
    def log_tool_call(
        self,
        tool_name: str,
        input_summary: str,
        output_summary: str,
        status: str = "ok",
        duration_ms: int = 0,
        session_id: str | None = None,
        local_only: bool = True,
    ) -> int:
        now = utc_now_iso()
        local_flag = 1 if local_only else 0
        sync_status = "local_only" if local_flag else "pending"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tool_logs (
                    session_id, tool_name, input_summary, output_summary,
                    status, duration_ms, device_id, created_at, updated_at,
                    version, local_only, sync_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    session_id,
                    tool_name,
                    input_summary[:500],
                    output_summary[:1000],
                    status,
                    int(duration_ms),
                    self.device_id,
                    now,
                    now,
                    local_flag,
                    sync_status,
                ),
            )
            return int(cur.lastrowid)

    def list_tool_logs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tool_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------
    def get_stats(self) -> dict[str, Any]:
        """Return lightweight counts and DB size without keeping any lock open."""
        with self._connect() as conn:
            sessions_count = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            messages_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            memories_count = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            pending_sync_memories = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE local_only = 0 AND sync_status = 'pending'"
            ).fetchone()[0]
            local_only_memories = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE local_only = 1"
            ).fetchone()[0]
            tool_logs_count = conn.execute("SELECT COUNT(*) FROM tool_logs").fetchone()[0]

        size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "db_path": str(self.db_path),
            "db_size_kb": round(size_bytes / 1024, 2),
            "sessions": int(sessions_count),
            "messages": int(messages_count),
            "memories": int(memories_count),
            "pending_sync_memories": int(pending_sync_memories),
            "local_only_memories": int(local_only_memories),
            "tool_logs": int(tool_logs_count),
        }
