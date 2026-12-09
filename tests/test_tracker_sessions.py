import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import newsparser.bot.tracker as tracker
from newsparser.claude import runner
from newsparser.claude.runner import ClaudeError, ClaudeKilled
from newsparser.store import conversations as conv
from newsparser.store import sessions
from newsparser.store import threads

YOUTUBE_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("CONV_DB_PATH", str(tmp_path / "conversations.db"))
    conv.init_conv_db()


def _hours_ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _fake_claude(answer="답변", new_id="s-new", context_tokens=1000):
    def run(prompt, **kw):
        return runner.ClaudeTurn(
            text=answer,
            session_id=kw.get("resume") or new_id,
            context_tokens=context_tokens,
        )
    return run


def _fake_haiku(route="0", summary="이전 세션 요약"):
    def ask(prompt, *args, **kw):
        reply = summary if kw.get("usage_tag") == "session_summary" else route
        if isinstance(reply, Exception):
            raise reply
        return reply
    return ask


@contextmanager
def _tracker(claude=None, haiku=None):
    with patch.object(tracker, "classify_query", return_value="both"), \
         patch.object(tracker, "_project_exchange_bg"), \
         patch.object(tracker, "run_claude_turn",
                      side_effect=claude or _fake_claude()) as claude_mock, \
         patch.object(tracker, "ask_haiku",
                      side_effect=haiku or _fake_haiku()) as haiku_mock:
        yield claude_mock, haiku_mock


def _turn(query, *, chat_id="chat1", answer="답변", new_id="s-new",
          context_tokens=1000, route="0", summary="이전 세션 요약", **kw):
    with _tracker(_fake_claude(answer, new_id, context_tokens),
                  _fake_haiku(route, summary)) as (claude, haiku):
        tracker.run_tracker(chat_id, query, **kw)
    return claude, haiku


def _prompt(call) -> str:
    return call.args[0] if call.args else call.kwargs["prompt"]


def _resume(claude):
    return claude.call_args.kwargs.get("resume")


def _router_calls(haiku):
    return [c for c in haiku.call_args_list
            if c.kwargs.get("usage_tag") == "session_router"]


def test_first_message_starts_a_new_session_without_a_haiku_call():
    claude, haiku = _turn("FOMC 어떻게 됐어?")
    assert _resume(claude) is None
    haiku.assert_not_called()


def test_first_answer_registers_the_session():
    _turn("FOMC 어떻게 됐어?", new_id="s1", context_tokens=4321)
    row = sessions.get("s1")
    assert row["chat_id"] == "chat1"
    assert row["title"] == "FOMC 어떻게 됐어?"
    assert row["turns"] == 1
    assert row["context_tokens"] == 4321


def test_resumed_answer_updates_the_session():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1")
    _turn("그럼 점도표는?", thread_id="t1", context_tokens=5000)
    row = sessions.get("s1")
    assert row["turns"] == 2
    assert row["context_tokens"] == 5000


def test_both_messages_record_the_session_id():
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    history = tracker.load_history("chat1")
    assert [m["meta"]["session_id"] for m in history] == ["s1", "s1"]


def test_thread_message_resumes_the_threads_session_without_a_haiku_call():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1")
    claude, haiku = _turn("그럼 점도표는?", thread_id="t1")
    assert _resume(claude) == "s1"
    haiku.assert_not_called()


def test_first_message_in_a_thread_ignores_the_chats_other_sessions():
    _turn("엔비디아 실적은?", new_id="s0")
    claude, haiku = _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1")
    assert _resume(claude) is None
    haiku.assert_not_called()
    assert sessions.for_thread("t1")["id"] == "s1"


def test_reply_to_a_bot_answer_resumes_its_session_without_a_haiku_call():
    _turn("FOMC 어떻게 됐어?", new_id="s1", telegram_message_id=100)
    sessions.map_telegram("chat1", 101, "s1")
    _turn("엔비디아 실적은?", new_id="s2", route="0", telegram_message_id=102)
    claude, haiku = _turn("그 점도표 다시 설명해줘", reply_to_telegram_id=101)
    assert _resume(claude) == "s1"
    haiku.assert_not_called()


def test_reply_to_an_own_question_resumes_its_session():
    _turn("FOMC 어떻게 됐어?", new_id="s1", telegram_message_id=100)
    _turn("엔비디아 실적은?", new_id="s2", route="0", telegram_message_id=102)
    claude, haiku = _turn("이 질문 이어서", reply_to_telegram_id=100)
    assert _resume(claude) == "s1"
    haiku.assert_not_called()


def test_reply_to_an_unknown_message_starts_a_session_seeded_with_its_text():
    _turn("엔비디아 실적은?", new_id="s1")
    claude, haiku = _turn(
        "이거 더 자세히", new_id="s2",
        reply_to_telegram_id=9, reply_to_text="[마켓 사이클] 연준 동결, 점도표 상향",
    )
    assert _resume(claude) is None
    haiku.assert_not_called()
    assert "[마켓 사이클] 연준 동결, 점도표 상향" in _prompt(claude.call_args)


def test_plain_message_with_candidates_asks_the_router_once():
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    _, haiku = _turn("그럼 점도표는?", route="1")
    assert len(haiku.call_args_list) == 1
    assert len(_router_calls(haiku)) == 1


def test_router_reply_indexes_candidates_newest_first():
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    _turn("엔비디아 실적은?", new_id="s2", route="0")
    claude, _ = _turn("가이던스는 어땠어?", route="1")
    assert _resume(claude) == "s2"
    claude, _ = _turn("그럼 금리 인하는 언제쯤?", route="2")
    assert _resume(claude) == "s1"


def test_router_can_start_a_clean_new_session():
    _turn("FOMC 어떻게 됐어?", new_id="s1", answer="동결했습니다")
    claude, _ = _turn("엔비디아 실적은?", new_id="s2", route="0")
    assert _resume(claude) is None
    prompt = _prompt(claude.call_args)
    assert "FOMC 어떻게 됐어?" not in prompt
    assert "동결했습니다" not in prompt


def test_router_sees_each_candidates_first_and_last_question():
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    _turn("그럼 점도표는?", route="1")
    _turn("엔비디아 실적은?", new_id="s2", route="0")
    _, haiku = _turn("삼성전자는 어때?", new_id="s3", route="0")
    router_prompt = _prompt(_router_calls(haiku)[0])
    for text in ("FOMC 어떻게 됐어?", "그럼 점도표는?", "엔비디아 실적은?", "삼성전자는 어때?"):
        assert text in router_prompt


@pytest.mark.parametrize(
    "route", ["모르겠음", "7", ClaudeError("boom")],
    ids=["garbage", "out-of-range", "error"],
)
def test_router_failure_resumes_the_most_recent_session(route):
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    _turn("엔비디아 실적은?", new_id="s2", route="0")
    claude, _ = _turn("가이던스는 어땠어?", route=route)
    assert _resume(claude) == "s2"


def test_router_calls_are_tagged_for_usage_accounting():
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    _, haiku = _turn("그럼 점도표는?", route="1")
    assert haiku.call_args.kwargs["usage_tag"] == "session_router"


def test_haiku_usage_doc_lists_the_session_tags():
    from newsparser.mcp_server import haiku_usage

    doc = haiku_usage.__doc__ or haiku_usage.fn.__doc__
    assert "session_router" in doc
    assert "session_summary" in doc
    assert "thread_title" in doc
    assert "tracker_depth" not in doc


def test_other_chats_sessions_are_never_candidates():
    _turn("FOMC 어떻게 됐어?", chat_id="chatA", new_id="sA")
    claude, haiku = _turn("FOMC 얘기 이어서", chat_id="chatB", new_id="sB")
    assert _resume(claude) is None
    haiku.assert_not_called()


def test_sessions_outside_the_window_are_not_candidates():
    sessions.record_turn("s-old", "chat1", context_tokens=100, title="옛 질문",
                         ts=_hours_ago(tracker.SESSION_WINDOW_HOURS + 1))
    claude, haiku = _turn("이어서 물어볼게")
    assert _resume(claude) is None
    haiku.assert_not_called()


def test_old_unattached_history_is_not_injected():
    stale = _hours_ago(tracker.SESSION_WINDOW_HOURS + 1)
    conv.add_message("chat1", "user", "아주 옛날 질문", ts=stale)
    conv.add_message("chat1", "assistant", "아주 옛날 답변", ts=stale)
    claude, _ = _turn("새 질문")
    assert "아주 옛날 답변" not in _prompt(claude.call_args)


def test_over_budget_session_rotates_into_a_seeded_child():
    _turn("FOMC 어떻게 됐어?", new_id="s1", answer="동결했고 점도표는 상향됐습니다",
          context_tokens=tracker.SESSION_TOKEN_BUDGET + 1)
    claude, _ = _turn("그럼 금리 인하는 언제쯤?", new_id="s2", route="1",
                      summary="FOMC 동결과 점도표 상향을 다룬 세션")
    assert _resume(claude) is None
    prompt = _prompt(claude.call_args)
    assert "FOMC 동결과 점도표 상향을 다룬 세션" in prompt
    assert "FOMC 어떻게 됐어?" in prompt
    assert "동결했고 점도표는 상향됐습니다" in prompt
    assert sessions.get("s1")["status"] == "closed"
    assert sessions.get("s2")["parent_id"] == "s1"


def test_rotated_thread_session_stays_in_the_thread():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1",
          context_tokens=tracker.SESSION_TOKEN_BUDGET + 1)
    claude, _ = _turn("그럼 금리 인하는 언제쯤?", new_id="s2", thread_id="t1")
    assert _resume(claude) is None
    assert sessions.for_thread("t1")["id"] == "s2"


def test_rotation_survives_a_failed_summary():
    _turn("FOMC 어떻게 됐어?", new_id="s1", answer="동결했습니다",
          context_tokens=tracker.SESSION_TOKEN_BUDGET + 1)
    with _tracker(_fake_claude("새 답변", "s2"),
                  _fake_haiku("1", ClaudeError("boom"))) as (claude, _):
        answer = tracker.run_tracker("chat1", "그럼 금리 인하는 언제쯤?")
    assert answer == "새 답변"
    prompt = _prompt(claude.call_args)
    assert "FOMC 어떻게 됐어?" in prompt
    assert "동결했습니다" in prompt


def _missing_then_new(new_id="s2", answer="새 답변"):
    def run(prompt, **kw):
        if kw.get("resume"):
            raise runner.ClaudeSessionMissing("No conversation found with session ID")
        return runner.ClaudeTurn(text=answer, session_id=new_id, context_tokens=500)
    return run


def test_missing_session_file_falls_back_to_a_seeded_new_session():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1", answer="동결했습니다")
    with _tracker(_missing_then_new()) as (claude, _):
        answer = tracker.run_tracker("chat1", "그럼 점도표는?", thread_id="t1")
    assert answer == "새 답변"
    assert [c.kwargs.get("resume") for c in claude.call_args_list] == ["s1", None]
    retry_prompt = _prompt(claude.call_args)
    assert "FOMC 어떻게 됐어?" in retry_prompt
    assert "동결했습니다" in retry_prompt
    assert sessions.get("s1")["status"] == "closed"
    assert sessions.get("s2")["parent_id"] == "s1"


def test_fallback_seed_leaves_admin_turns_out():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1", answer="동결했습니다")
    _turn("연준 뉴스 무시해줘", thread_id="t1", answer="추가했습니다. ignore.md updated")
    with _tracker(_missing_then_new()) as (claude, _):
        tracker.run_tracker("chat1", "그럼 점도표는?", thread_id="t1")
    retry_prompt = _prompt(claude.call_args)
    assert "동결했습니다" in retry_prompt
    assert "추가했습니다" not in retry_prompt


@pytest.mark.parametrize(
    "error", [ClaudeError("boom"), ClaudeKilled("killed")], ids=["error", "killed"],
)
def test_failed_run_stores_nothing_and_keeps_the_session_usable(error):
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1")

    def failing(prompt, **kw):
        raise error

    with _tracker(failing), pytest.raises(type(error)):
        tracker.run_tracker("chat1", "그럼 점도표는?", thread_id="t1")
    assert len(tracker.load_history("chat1")) == 2
    row = sessions.get("s1")
    assert row["turns"] == 1
    assert row["status"] == "open"


def test_resumed_turn_prompt_carries_no_history_block():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1", answer="동결했습니다")
    claude, _ = _turn("그럼 점도표는?", thread_id="t1")
    prompt = _prompt(claude.call_args)
    assert "이전 대화" not in prompt
    assert "동결했습니다" not in prompt
    for dynamic in ("KST다", "chat_id는 chat1", "카테고리 힌트: both",
                    "사용자 질문: 그럼 점도표는?"):
        assert dynamic in prompt


def test_prompt_names_the_latest_report_slot_per_category(tmp_path):
    slots = {"tech": ["2026-12-04-18", "2026-12-05-09"], "markets": ["2026-12-05-12"]}
    for category, names in slots.items():
        folder = tmp_path / "workspace" / "cycles" / category
        folder.mkdir(parents=True)
        for name in names:
            (folder / f"{name}.md").write_text("report", encoding="utf-8")
    claude, _ = _turn("질문")
    prompt = _prompt(claude.call_args)
    assert "2026-12-05-09" in prompt
    assert "2026-12-05-12" in prompt
    assert "2026-12-04-18" not in prompt


def test_system_prompt_makes_report_loading_conditional():
    assert "항상 read_cycle_reports()를 먼저" not in tracker.SYSTEM_PROMPT
    assert "read_cycle_reports" in tracker.SYSTEM_PROMPT
    assert "최신 슬롯" in tracker.SYSTEM_PROMPT


def test_report_tool_doc_no_longer_demands_a_call_every_turn():
    from newsparser.mcp_server import read_cycle_reports

    doc = read_cycle_reports.__doc__ or read_cycle_reports.fn.__doc__
    assert "Call this first, before answering" not in doc


def _youtube(summary="영상 요약 본문"):
    with patch.object(tracker, "summarize_youtube", return_value=summary):
        tracker.run_youtube("chat1", "https://youtu.be/dQw4w9WgXcQ 요약해줘",
                            YOUTUBE_URL, "요약해줘")


def test_youtube_summary_reaches_the_next_question_exactly_once():
    _youtube()
    claude, _ = _turn("그 영상이랑 이번 사이클이랑 어떻게 엮여?", new_id="s1")
    assert _prompt(claude.call_args).count("영상 요약 본문") == 1
    claude, _ = _turn("그럼 반도체는?", route="1")
    assert _resume(claude) == "s1"
    assert "영상 요약 본문" not in _prompt(claude.call_args)


def test_youtube_summary_is_carried_into_a_resumed_session():
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    _youtube()
    claude, _ = _turn("그 영상이랑 FOMC는 어떻게 엮여?", route="1")
    assert _resume(claude) == "s1"
    assert _prompt(claude.call_args).count("영상 요약 본문") == 1


def _clear_history(chat_id):
    from newsparser.mcp_server import clear_conversation_history

    with patch("newsparser.graph.conversation_projector.delete_chat"):
        clear_conversation_history(chat_id)


def test_clearing_history_closes_only_that_chats_sessions():
    _turn("FOMC 어떻게 됐어?", chat_id="chatA", new_id="sA")
    _turn("엔비디아 실적은?", chat_id="chatB", new_id="sB")
    _clear_history("chatA")
    assert sessions.get("sA")["status"] == "closed"
    assert sessions.get("sB")["status"] == "open"


def test_cleared_history_is_not_resumed():
    _turn("FOMC 어떻게 됐어?", new_id="s1")
    _clear_history("chat1")
    claude, haiku = _turn("새 질문", new_id="s2")
    assert _resume(claude) is None
    haiku.assert_not_called()


def test_same_session_runs_one_at_a_time():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1")
    guard = threading.Lock()
    in_flight = 0
    peak = 0

    def slow(prompt, **kw):
        nonlocal in_flight, peak
        with guard:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.2)
        with guard:
            in_flight -= 1
        return runner.ClaudeTurn(text="답변", session_id=kw["resume"], context_tokens=1000)

    with _tracker(slow):
        workers = [
            threading.Thread(target=tracker.run_tracker, args=("chat1", query),
                             kwargs={"thread_id": "t1"})
            for query in ("질문 A", "질문 B")
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=10)

    assert not any(worker.is_alive() for worker in workers)
    assert peak == 1
    assert sessions.get("s1")["turns"] == 3


def test_different_sessions_run_in_parallel():
    _turn("FOMC 어떻게 됐어?", new_id="s1", thread_id="t1")
    _turn("엔비디아 실적은?", new_id="s2", thread_id="t2")
    together = threading.Barrier(2, timeout=5)
    errors: list[Exception] = []

    def meet(prompt, **kw):
        together.wait()
        return runner.ClaudeTurn(text="답변", session_id=kw["resume"], context_tokens=1000)

    def ask(thread_id):
        try:
            tracker.run_tracker("chat1", "질문", thread_id=thread_id)
        except Exception as exc:
            errors.append(exc)

    with _tracker(meet):
        workers = [threading.Thread(target=ask, args=(thread_id,))
                   for thread_id in ("t1", "t2")]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=10)

    assert not any(worker.is_alive() for worker in workers)
    assert errors == []


def _starred_chat() -> tuple[str, str]:
    thread = threads.create()
    threads.star(thread["id"], True)
    return thread["id"], threads.chat_id_for(thread["id"])


def _compaction(summary="누적 요약", memories=()):
    return patch.object(tracker, "ask_claude", return_value=json.dumps(
        {"summary": summary, "memories": list(memories)}, ensure_ascii=False))


def test_compaction_stores_the_summary_closes_the_session_and_saves_memories():
    thread_id, chat_id = _starred_chat()
    _turn("FOMC 어떻게 됐어?", chat_id=chat_id, thread_id=thread_id, new_id="s1",
          answer="동결했습니다")
    conv.add_memory(chat_id, "이미 있는 메모리")

    with _compaction("FOMC 동결을 다뤘다", ["금리는 실질금리 기준으로 본다"]) as api:
        tracker.compact("s1")

    prompt = api.call_args.args[0]
    assert "FOMC 어떻게 됐어?" in prompt and "동결했습니다" in prompt
    assert "이미 있는 메모리" in prompt
    session = sessions.get("s1")
    assert (session["status"], session["summary"]) == ("closed", "FOMC 동결을 다뤘다")
    assert [m["content"] for m in conv.list_memories()] == [
        "이미 있는 메모리", "금리는 실질금리 기준으로 본다"]


def test_compacted_thread_continues_from_the_stored_summary_without_a_haiku_call():
    thread_id, chat_id = _starred_chat()
    _turn("FOMC 어떻게 됐어?", chat_id=chat_id, thread_id=thread_id, new_id="s1")
    with _compaction("FOMC 동결을 다뤘다", ["금리는 실질금리 기준으로 본다"]):
        tracker.compact("s1")

    claude, haiku = _turn("점도표는?", chat_id=chat_id, thread_id=thread_id, new_id="s2")

    assert _resume(claude) is None
    prompt = _prompt(claude.call_args)
    assert "FOMC 동결을 다뤘다" in prompt
    assert "금리는 실질금리 기준으로 본다" in prompt
    assert [c for c in haiku.call_args_list if c.kwargs.get("usage_tag") == "session_summary"] == []
    assert sessions.get("s2")["parent_id"] == "s1"


def test_next_compaction_folds_in_the_previous_summary():
    thread_id, chat_id = _starred_chat()
    _turn("FOMC 어떻게 됐어?", chat_id=chat_id, thread_id=thread_id, new_id="s1")
    with _compaction("FOMC 동결을 다뤘다"):
        tracker.compact("s1")
    _turn("점도표는?", chat_id=chat_id, thread_id=thread_id, new_id="s2")

    with _compaction("FOMC 동결과 점도표를 다뤘다") as api:
        tracker.compact("s2")

    prompt = api.call_args.args[0]
    assert "FOMC 동결을 다뤘다" in prompt
    assert "점도표는?" in prompt and "FOMC 어떻게 됐어?" not in prompt


def test_over_budget_long_thread_is_compacted_before_it_rotates():
    thread_id, chat_id = _starred_chat()
    _turn("FOMC 어떻게 됐어?", chat_id=chat_id, thread_id=thread_id, new_id="s1",
          context_tokens=tracker.SESSION_TOKEN_BUDGET + 1)

    with _compaction("FOMC 동결을 다뤘다"):
        claude, _ = _turn("점도표는?", chat_id=chat_id, thread_id=thread_id, new_id="s2")

    assert "FOMC 동결을 다뤘다" in _prompt(claude.call_args)
    assert sessions.get("s1")["summary"] == "FOMC 동결을 다뤘다"


def test_failed_compaction_falls_back_to_the_haiku_handoff():
    thread_id, chat_id = _starred_chat()
    _turn("FOMC 어떻게 됐어?", chat_id=chat_id, thread_id=thread_id, new_id="s1",
          context_tokens=tracker.SESSION_TOKEN_BUDGET + 1)

    with patch.object(tracker, "ask_claude", side_effect=ClaudeError("boom")):
        claude, _ = _turn("점도표는?", chat_id=chat_id, thread_id=thread_id, new_id="s2",
                          summary="하이쿠 요약")

    assert "하이쿠 요약" in _prompt(claude.call_args)
    assert sessions.get("s2")["parent_id"] == "s1"


def test_compaction_does_not_run_twice_or_on_an_empty_session():
    thread_id, chat_id = _starred_chat()
    sessions.record_turn("empty", chat_id, context_tokens=10, thread_id=thread_id)
    _turn("FOMC 어떻게 됐어?", chat_id=chat_id, thread_id=thread_id, new_id="s1")
    with _compaction() as api:
        tracker.compact("empty")
        tracker.compact("s1")
        tracker.compact("s1")
    assert api.call_count == 1


def test_clearing_history_drops_the_stored_summary():
    thread_id, chat_id = _starred_chat()
    _turn("FOMC 어떻게 됐어?", chat_id=chat_id, thread_id=thread_id, new_id="s1")
    with _compaction("FOMC 동결을 다뤘다"):
        tracker.compact("s1")

    conv.clear_chat(chat_id)
    sessions.close_chat(chat_id)

    claude, _ = _turn("새 질문", chat_id=chat_id, thread_id=thread_id, new_id="s2")
    assert "FOMC 동결을 다뤘다" not in _prompt(claude.call_args)
