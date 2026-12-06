from datetime import datetime, timedelta, timezone

import pytest

from newsparser.store import conversations as conv
from newsparser.store import sessions

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def _at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("CONV_DB_PATH", str(tmp_path / "conversations.db"))
    conv.init_conv_db()


def test_first_turn_creates_the_session():
    sessions.record_turn("s1", "chat1", context_tokens=1200,
                         title="FOMC 어떻게 됐어?", ts=_at(1))
    row = sessions.get("s1")
    assert row["id"] == "s1"
    assert row["chat_id"] == "chat1"
    assert row["title"] == "FOMC 어떻게 됐어?"
    assert row["last_used_at"] == _at(1)
    assert row["turns"] == 1
    assert row["context_tokens"] == 1200
    assert row["status"] == "open"


def test_later_turns_update_usage_and_keep_the_title():
    sessions.record_turn("s1", "chat1", context_tokens=1200, title="첫 질문", ts=_at(2))
    sessions.record_turn("s1", "chat1", context_tokens=5400, ts=_at(1))
    row = sessions.get("s1")
    assert row["turns"] == 2
    assert row["context_tokens"] == 5400
    assert row["last_used_at"] == _at(1)
    assert row["cache_expires_at"] == (NOW - timedelta(minutes=55)).isoformat()
    assert row["title"] == "첫 질문"


def test_unknown_session_is_none():
    assert sessions.get("nope") is None


def test_candidates_are_newest_first():
    sessions.record_turn("s-old", "chat1", context_tokens=100, ts=_at(3))
    sessions.record_turn("s-new", "chat1", context_tokens=100, ts=_at(1))
    found = sessions.candidates("chat1", window_hours=12, limit=3, now=NOW)
    assert [s["id"] for s in found] == ["s-new", "s-old"]


def test_candidates_exclude_other_chats():
    sessions.record_turn("s1", "chat1", context_tokens=100, ts=_at(1))
    sessions.record_turn("s2", "chat2", context_tokens=100, ts=_at(1))
    found = sessions.candidates("chat1", window_hours=12, limit=3, now=NOW)
    assert [s["id"] for s in found] == ["s1"]


def test_candidates_exclude_sessions_outside_the_window():
    sessions.record_turn("s-stale", "chat1", context_tokens=100, ts=_at(13))
    sessions.record_turn("s-fresh", "chat1", context_tokens=100, ts=_at(11))
    found = sessions.candidates("chat1", window_hours=12, limit=3, now=NOW)
    assert [s["id"] for s in found] == ["s-fresh"]


def test_candidates_exclude_closed_sessions():
    sessions.record_turn("s1", "chat1", context_tokens=100, ts=_at(2))
    sessions.record_turn("s2", "chat1", context_tokens=100, ts=_at(1))
    sessions.close("s2")
    found = sessions.candidates("chat1", window_hours=12, limit=3, now=NOW)
    assert [s["id"] for s in found] == ["s1"]


def test_candidates_are_capped_at_the_limit():
    for hours_ago in (4, 3, 2, 1):
        sessions.record_turn(f"s{hours_ago}", "chat1", context_tokens=100, ts=_at(hours_ago))
    found = sessions.candidates("chat1", window_hours=12, limit=3, now=NOW)
    assert [s["id"] for s in found] == ["s1", "s2", "s3"]


def test_recording_a_turn_does_not_reopen_a_closed_session():
    sessions.record_turn("s1", "chat1", context_tokens=100, ts=_at(2))
    sessions.close("s1")
    sessions.record_turn("s1", "chat1", context_tokens=200, ts=_at(1))
    assert sessions.get("s1")["status"] == "closed"


def test_close_chat_closes_only_that_chat():
    sessions.record_turn("s1", "chat1", context_tokens=100)
    sessions.record_turn("s2", "chat1", context_tokens=100)
    sessions.record_turn("s3", "chat2", context_tokens=100)
    assert sessions.close_chat("chat1") == 2
    assert sessions.get("s1")["status"] == "closed"
    assert sessions.get("s2")["status"] == "closed"
    assert sessions.get("s3")["status"] == "open"


def test_close_chat_without_an_id_closes_every_chat():
    sessions.record_turn("s1", "chat1", context_tokens=100)
    sessions.record_turn("s2", "chat2", context_tokens=100)
    assert sessions.close_chat() == 2
    assert sessions.get("s1")["status"] == "closed"
    assert sessions.get("s2")["status"] == "closed"


def test_thread_resolves_to_its_open_session():
    sessions.record_turn("s1", "chat1", context_tokens=100, thread_id="t1", ts=_at(2))
    sessions.close("s1")
    sessions.record_turn("s2", "chat1", context_tokens=100, thread_id="t1",
                         parent_id="s1", ts=_at(1))
    assert sessions.for_thread("t1")["id"] == "s2"
    assert sessions.get("s2")["parent_id"] == "s1"


def test_unknown_thread_is_none():
    assert sessions.for_thread("nope") is None


def test_telegram_message_resolves_to_its_session():
    sessions.record_turn("s1", "chat1", context_tokens=100)
    sessions.map_telegram("chat1", 101, "s1")
    assert sessions.for_telegram("chat1", 101)["id"] == "s1"


def test_telegram_lookup_is_scoped_to_the_chat():
    sessions.record_turn("s1", "chat1", context_tokens=100)
    sessions.map_telegram("chat1", 101, "s1")
    assert sessions.for_telegram("chat2", 101) is None


def test_unmapped_telegram_message_is_none():
    assert sessions.for_telegram("chat1", 999) is None
