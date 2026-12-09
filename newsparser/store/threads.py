import uuid
from datetime import datetime, timezone

from newsparser.store.conversations import _connection

APP_CHAT_PREFIX = "app:"


def chat_id_for(thread_id: str) -> str:
    return APP_CHAT_PREFIX + thread_id


def create(title: str = "") -> dict:
    thread = {"id": uuid.uuid4().hex, "title": title,
              "created_at": datetime.now(timezone.utc).isoformat()}
    with _connection() as conn:
        conn.execute("INSERT INTO threads (id, title, created_at) VALUES (?, ?, ?)",
                     (thread["id"], thread["title"], thread["created_at"]))
    return thread


def get(thread_id: str) -> dict | None:
    with _connection() as conn:
        row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    return dict(row) if row else None


def list_all() -> list[dict]:
    with _connection() as conn:
        rows = conn.execute(
            """SELECT t.*, (SELECT MAX(ts) FROM messages m
                               WHERE m.chat_id = ? || t.id AND m.visible = 1)
                   AS last_message_at, s.context_tokens, s.cache_expires_at
               FROM threads t LEFT JOIN sessions s ON s.id = (
                   SELECT id FROM sessions WHERE thread_id = t.id AND status = 'open'
                   ORDER BY last_used_at DESC, rowid DESC LIMIT 1)""",
            (APP_CHAT_PREFIX,),
        ).fetchall()
    return [dict(r) for r in rows]


def title_if_empty(thread_id: str, title: str) -> None:
    with _connection() as conn:
        conn.execute("UPDATE threads SET title = ? WHERE id = ? AND title = ''",
                     (title, thread_id))


def auto_title(thread_id: str, title: str) -> None:
    with _connection() as conn:
        conn.execute("UPDATE threads SET title = ? WHERE id = ? AND renamed = 0",
                     (title, thread_id))


def rename(thread_id: str, title: str) -> bool:
    with _connection() as conn:
        cur = conn.execute("UPDATE threads SET title = ?, renamed = 1 WHERE id = ?",
                           (title, thread_id))
        return cur.rowcount > 0


def starred() -> dict | None:
    with _connection() as conn:
        row = conn.execute("SELECT * FROM threads WHERE starred = 1").fetchone()
    return dict(row) if row else None


def star(thread_id: str, starred: bool) -> bool:
    with _connection() as conn:
        if starred and conn.execute("SELECT 1 FROM threads WHERE starred = 1 AND id != ?",
                                    (thread_id,)).fetchone():
            return False
        conn.execute("UPDATE threads SET starred = ? WHERE id = ?", (int(starred), thread_id))
    return True


def kind(chat_id: str) -> str:
    if not chat_id.startswith(APP_CHAT_PREFIX):
        return "telegram"
    thread = get(chat_id.removeprefix(APP_CHAT_PREFIX))
    return "long" if thread and thread["starred"] else "short"


def delete(thread_id: str) -> None:
    with _connection() as conn:
        conn.execute("DELETE FROM threads WHERE id = ?", (thread_id,))


def last_message_at(chat_id: str) -> str | None:
    with _connection() as conn:
        row = conn.execute("SELECT MAX(ts) FROM messages WHERE chat_id = ? AND visible = 1",
                           (chat_id,)).fetchone()
    return row[0]
