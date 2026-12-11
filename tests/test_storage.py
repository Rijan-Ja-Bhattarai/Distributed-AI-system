import sqlite3

from multiplayer_ai_v2.storage import Database


async def test_legacy_migration_preserves_history_and_retires_unfinished_tasks(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE tasks (id TEXT, state TEXT, error TEXT, finished_at TEXT)")
        connection.execute("INSERT INTO tasks VALUES ('old', 'completed', NULL, 'past')")
        connection.execute("INSERT INTO tasks VALUES ('interrupted', 'running', NULL, NULL)")
        connection.execute("PRAGMA user_version=1")
    database = Database(path)
    await database.initialize()
    try:
        rows = await database.all("SELECT * FROM tasks ORDER BY id")
        assert rows[0]["state"] == "failed"
        assert rows[1]["state"] == "completed"
        assert await database.all("SELECT * FROM chat_conversations") == []
        assert (await database.one("PRAGMA user_version"))["user_version"] == 2
    finally:
        await database.close()
