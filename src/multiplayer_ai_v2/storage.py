import asyncio
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    """Short SQLite transactions run off the Discord/HTTP event loop."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._connection: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()

    async def _run[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        async with self._lock:
            worker = asyncio.create_task(asyncio.to_thread(self._transaction, operation))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise

    def _transaction[T](self, operation: Callable[[sqlite3.Connection], T]) -> T:
        if self._connection is None:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA journal_mode = WAL")
        with self._connection:
            return operation(self._connection)

    async def initialize(self) -> None:
        def migrate(conn: sqlite3.Connection) -> None:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > 2:
                raise RuntimeError("Database was created by a newer AI Hub version")
            # Explicit transaction includes DDL and the version marker.
            conn.execute("BEGIN IMMEDIATE")
            if version < 2:
                for statement in (
                    """CREATE TABLE chat_conversations (
                        id TEXT PRIMARY KEY, assistant_id TEXT NOT NULL, user_id INTEGER NOT NULL,
                        guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                        signature TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                        created_at TEXT NOT NULL)""",
                    """CREATE UNIQUE INDEX chat_active_conversation ON chat_conversations
                        (assistant_id, user_id, guild_id, channel_id) WHERE active=1""",
                    """CREATE TABLE chat_turns (
                        id TEXT PRIMARY KEY,
                        conversation_id TEXT NOT NULL REFERENCES chat_conversations(id),
                        provider TEXT NOT NULL, model TEXT, user_json TEXT NOT NULL,
                        response_text TEXT NOT NULL DEFAULT '',
                        output_json TEXT NOT NULL DEFAULT '[]',
                        state TEXT NOT NULL, error TEXT, diagnostic_json TEXT,
                        input_tokens INTEGER NOT NULL DEFAULT 0,
                        output_tokens INTEGER NOT NULL DEFAULT 0,
                        reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                        total_tokens INTEGER NOT NULL DEFAULT 0,
                        request_id TEXT, created_at TEXT NOT NULL, finished_at TEXT)""",
                    "CREATE INDEX chat_turn_history ON chat_turns (conversation_id, created_at)",
                    """CREATE TABLE chat_message_links (
                        message_id INTEGER PRIMARY KEY,
                        conversation_id TEXT NOT NULL REFERENCES chat_conversations(id))""",
                    "PRAGMA user_version = 2",
                ):
                    conn.execute(statement)
                if version == 1:
                    # Preserve legacy tables/history. Native CLI sessions are never resumed
                    # through a different backend or silently imported as new conversations.
                    conn.execute(
                        "UPDATE tasks SET state='failed', error=?, finished_at=? "
                        "WHERE state IN ('pending','running','awaiting_approval')",
                        ("Retired CLI backend; history is archived", timestamp()),
                    )
            conn.execute(
                "UPDATE chat_turns SET state='failed', error=?, finished_at=? "
                "WHERE state='streaming'",
                ("Reply interrupted by an application restart", timestamp()),
            )

        await self._run(migrate)

    async def execute(self, sql: str, values: tuple = ()) -> None:
        await self._run(lambda c: c.execute(sql, values) and None)

    async def one(self, sql: str, values: tuple = ()) -> dict[str, Any] | None:
        def query(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute(sql, values).fetchone()
            return dict(row) if row is not None else None

        return await self._run(query)

    async def all(self, sql: str, values: tuple = ()) -> list[dict[str, Any]]:
        return await self._run(lambda c: [dict(r) for r in c.execute(sql, values).fetchall()])

    async def close(self) -> None:
        async with self._lock:
            if self._connection is not None:
                await asyncio.to_thread(self._connection.close)
                self._connection = None
