from datetime import datetime, timedelta, timezone

from newsparser.store.conversations import _connection


def record_turn(
    session_id: str,
    chat_id: str,
    *,
    context_tokens: int,
    cache_ttl_seconds: int = 300,
    title: str | None = None,
    thread_id: str | None = None,
    parent_id: str | None = None,
    ts: str | None = None,
) -> None:
    used_at = datetime.fromisoformat(ts) if ts else datetime.now(timezone.utc)
    with _connection() as conn:
        conn.execute(
            """INSERT INTO sessions
               (id, chat_id, thread_id, parent_id, title, last_used_at, context_tokens,
                cache_expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   last_used_at = excluded.last_used_at,
                   turns = turns + 1,
                   context_tokens = excluded.context_tokens,
                   cache_expires_at = excluded.cache_expires_at""",
            (session_id, chat_id, thread_id, parent_id, title, used_at.isoformat(),
             context_tokens, (used_at + timedelta(seconds=cache_ttl_seconds)).isoformat()),
        )


def get(session_id: str) -> dict | None:
    with _connection() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def candidates(
    chat_id: str,
    *,
    window_hours: float,
    limit: int,
    now: datetime | None = None,
) -> list[dict]:
    since = (now or datetime.now(timezone.utc)) - timedelta(hours=window_hours)
    with _connection() as conn:
        rows = conn.execute(
            """SELECT * FROM sessions
               WHERE chat_id = ? AND status = 'open' AND last_used_at >= ?
               ORDER BY last_used_at DESC, rowid DESC LIMIT ?""",
            (chat_id, since.isoformat(), limit),
        ).fetchall()
    return [dict(r) for r in rows]


def for_thread(thread_id: str) -> dict | None:
    with _connection() as conn:
        row = conn.execute(
            """SELECT * FROM sessions
               WHERE thread_id = ? AND status = 'open'
               ORDER BY last_used_at DESC, rowid DESC LIMIT 1""",
            (thread_id,),
        ).fetchone()
    return dict(row) if row else None


def close(session_id: str) -> None:
    with _connection() as conn:
        conn.execute("UPDATE sessions SET status = 'closed' WHERE id = ?", (session_id,))


def close_chat(chat_id: str | None = None) -> int:
    with _connection() as conn:
        if chat_id is None:
            cur = conn.execute("UPDATE sessions SET status = 'closed' WHERE status = 'open'")
        else:
            cur = conn.execute(
                "UPDATE sessions SET status = 'closed' WHERE status = 'open' AND chat_id = ?",
                (chat_id,),
            )
        return cur.rowcount


def map_telegram(chat_id: str, telegram_message_id: int, session_id: str) -> None:
    with _connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO telegram_messages VALUES (?, ?, ?)",
            (chat_id, telegram_message_id, session_id),
        )


def for_telegram(chat_id: str, telegram_message_id: int) -> dict | None:
    with _connection() as conn:
        row = conn.execute(
            """SELECT s.* FROM telegram_messages t
               JOIN sessions s ON s.id = t.session_id
               WHERE t.chat_id = ? AND t.telegram_message_id = ?""",
            (chat_id, telegram_message_id),
        ).fetchone()
    return dict(row) if row else None
