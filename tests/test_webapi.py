import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from neo4j.exceptions import ServiceUnavailable
from starlette.testclient import TestClient

import newsparser.bot.tracker as tracker
from newsparser import webapi
from newsparser.bots.core.jobs import KILL_FILE, REQUEST_DIR, STATE_FILE
from newsparser.claude import runner
from newsparser.claude.runner import ClaudeKilled
from newsparser.market import store as market_store
from newsparser.store import conversations as conv
from newsparser.store import sessions
from newsparser.store import sqlite as article_store
from newsparser.store import threads

TAURI = "tauri://localhost"


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("CONV_DB_PATH", str(tmp_path / "conversations.db"))
    monkeypatch.setenv("MARKET_DB_PATH", str(tmp_path / "market.db"))
    monkeypatch.setenv("ALLOWED_CHAT_ID", "4242")
    monkeypatch.delenv("NEWSBOT_API_ORIGINS", raising=False)
    conv.init_conv_db()
    market_store.init_market_db()
    webapi._RUNS.clear()
    yield
    webapi._RUNS.clear()


@pytest.fixture
def client():
    return TestClient(webapi.create_app())


@pytest.fixture
def workspace(tmp_path):
    return tmp_path / "workspace"


def _events(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "event" in lines:
            events.append((lines["event"], json.loads(lines["data"])))
    return events


def _tool_use(name, args):
    return {"type": "assistant", "parent_tool_use_id": None,
            "message": {"content": [{"type": "tool_use", "name": name, "input": args}]}}


def _text_delta(text, parent=None):
    return {"type": "stream_event", "parent_tool_use_id": parent,
            "event": {"type": "content_block_delta", "index": 0,
                      "delta": {"type": "text_delta", "text": text}}}


@contextmanager
def _claude(fake):
    with patch.object(tracker, "classify_query", return_value="both"), \
         patch.object(tracker, "_project_exchange_bg"), \
         patch.object(tracker, "ask_haiku", side_effect=lambda *a, **kw: (
             f"제목: {a[0].splitlines()[-1]}" if kw.get("usage_tag") == "thread_title" else "0")), \
         patch.object(tracker, "run_claude_turn", side_effect=fake) as claude:
        yield claude


def _ask(client, thread_id, text):
    response = client.post(f"/threads/{thread_id}/messages", json={"text": text})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    return _events(response.text)


def test_create_and_list_threads_with_the_telegram_chat(client):
    conv.add_message("4242", "user", "텔레그램 질문", ts="2026-12-01T00:00:00+00:00")
    created = client.post("/threads", json={"title": "FOMC"})
    assert created.status_code == 201

    listed = client.get("/threads").json()

    assert [t["source"] for t in listed] == ["telegram", "app"]
    assert listed[1] == {"id": created.json()["id"], "title": "FOMC", "source": "app",
                         "starred": False,
                         "last_message_at": listed[1]["last_message_at"],
                         "context_tokens": None, "cache_expires_at": None}
    assert listed[0]["id"] == "telegram"
    assert listed[0]["last_message_at"] == "2026-12-01T00:00:00+00:00"


def test_telegram_thread_is_omitted_without_an_allowed_chat(client, monkeypatch):
    monkeypatch.delenv("ALLOWED_CHAT_ID")
    client.post("/threads")
    assert [t["source"] for t in client.get("/threads").json()] == ["app"]


def test_telegram_thread_is_read_only(client):
    conv.add_message("4242", "user", "질문")
    conv.add_message("4242", "assistant", "답", kind="admin")

    messages = client.get("/threads/telegram/messages").json()

    assert [(m["role"], m["kind"]) for m in messages] == [("user", "chat"), ("assistant", "admin")]
    assert client.post("/threads/telegram/messages", json={"text": "hi"}).status_code == 403


def test_telegram_thread_shows_alerts_between_the_chat_turns(client):
    article_store.insert_article("g1", "Reuters", "Fed cuts", "https://example.com/fed", None, "b")
    conv.add_message("4242", "user", "질문", ts="2026-12-10T01:00:00+00:00")
    conv.add_message("4242", "assistant", "답", ts="2026-12-10T05:00:00+00:00")
    with patch.object(article_store, "datetime") as clock:
        clock.now.return_value = datetime.fromisoformat("2026-12-10T02:00:00+00:00")
        alert_id = article_store.record_alert(
            "breaking", [{"guid": "g1", "category": "markets"}], "⚡ Breaking (Reuters)\nFed cuts")
    with patch.object(market_store, "datetime") as clock:
        clock.now.return_value = datetime.fromisoformat("2026-12-10T03:00:00+00:00")
        market_store.record_pulse(
            instrument="TNX", interval="15m", ts="2026-12-10T02:45:00+00:00", delta_pct=-1.2,
            z_score=4.0, floor_pct=0.3, guids=["g1"], message="📉 미 10Y 15분 -0.06%p")

    messages = client.get("/threads/telegram/messages").json()

    assert [(m["kind"], m["content"].splitlines()[0]) for m in messages] == [
        ("chat", "질문"), ("breaking", "⚡ Breaking (Reuters)"),
        ("pulse", "📉 미 10Y 15분 -0.06%p"), ("chat", "답")]
    assert messages[1]["id"] == f"alert-{alert_id}" and messages[1]["role"] == "assistant"
    assert [r["title"] for m in messages[1:3] for r in m["refs"]] == ["Fed cuts", "Fed cuts"]
    assert [m["kind"] for m in client.get("/threads/telegram/messages?n=2").json()] == [
        "pulse", "chat"]


def test_app_threads_do_not_show_alerts(client):
    article_store.record_alert("spike", [], "📈 Volume spike: Reuters")
    thread_id = client.post("/threads").json()["id"]

    assert client.get(f"/threads/{thread_id}/messages").json() == []


def test_unknown_thread_is_404(client):
    assert client.get("/threads/nope/messages").status_code == 404
    assert client.post("/threads/nope/messages", json={"text": "hi"}).status_code == 404


def test_empty_or_malformed_question_is_400(client):
    thread_id = client.post("/threads").json()["id"]
    assert client.post(f"/threads/{thread_id}/messages", json={"text": "  "}).status_code == 400
    assert client.post(f"/threads/{thread_id}/messages", content=b"{oops").status_code == 400


def test_answer_streams_tool_delta_and_final_then_is_stored(client, workspace):
    (workspace / "cycles" / "tech").mkdir(parents=True)
    (workspace / "cycles" / "tech" / "2026-12-05-09.md").write_text("리포트")
    thread_id = client.post("/threads").json()["id"]
    answer = "2026-12-05-09 슬롯 기준 • 출처 https://example.com/a."

    def fake(prompt, **kw):
        kw["on_event"](_tool_use("mcp__newsparser__graph_query", {"entity": "Nvidia"}))
        kw["on_event"](_text_delta("sub", parent="toolu_1"))
        kw["on_event"](_text_delta("2026-12-05"))
        return runner.ClaudeTurn(text=answer, session_id="s1", context_tokens=10)

    with _claude(fake):
        events = _ask(client, thread_id, "엔비디아 어때?")

    assert [e for e, _ in events] == ["tool", "delta", "final"]
    assert events[0][1] == {"name": "graph_query", "summary": '{"entity": "Nvidia"}'}
    assert events[1][1] == {"text": "2026-12-05"}
    final = events[2][1]
    assert final["text"] == answer
    assert final["refs"] == [
        {"type": "entity", "name": "Nvidia"},
        {"type": "report", "category": "tech", "slot": "2026-12-05-09"},
        {"type": "article", "url": "https://example.com/a"},
    ]
    messages = client.get(f"/threads/{thread_id}/messages").json()
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "엔비디아 어때?"), ("assistant", answer)]
    assert messages[1]["id"] == final["message_id"]
    assert messages[1]["refs"] == final["refs"]
    assert sessions.for_thread(thread_id)["id"] == "s1"
    assert threads.get(thread_id)["title"] == "제목: 최신 질문: 엔비디아 어때?"


def test_answer_runs_on_the_chosen_model_and_effort(client):
    thread_id = client.post("/threads").json()["id"]

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id="s1", context_tokens=10)

    with _claude(fake) as claude:
        _ask(client, thread_id, "기본값")
        response = client.post(f"/threads/{thread_id}/messages", json={
            "text": "고른 값", "model": "claude-sonnet-5-5", "effort": "low"})
        assert response.status_code == 200

    assert [(c.kwargs["model"], c.kwargs["effort"]) for c in claude.call_args_list] == [
        ("claude-opus-5-5", "medium"), ("claude-sonnet-5-5", "low")]


@pytest.mark.parametrize("choice", [
    {"model": "claude-opus-4"}, {"model": ["claude-opus-5-5"]}, {"effort": "ultra"}])
def test_unknown_model_or_effort_is_400(client, choice):
    thread_id = client.post("/threads").json()["id"]
    response = client.post(f"/threads/{thread_id}/messages", json={"text": "hi", **choice})
    assert response.status_code == 400
    assert thread_id not in webapi._RUNS


def test_answer_options_list_the_choices_and_defaults(client):
    with patch.object(runner, "claude_version", return_value="2.1.337"):
        options = client.get("/answer-options").json()
    assert options["claude_code_version"] == "2.1.337"
    assert options["models"][0] == {"id": "claude-opus-5-5", "label": "Opus 5.5"}
    assert options["default_model"] in [m["id"] for m in options["models"]]
    assert options["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert options["default_effort"] == "medium"


def test_tool_calls_are_stored_with_the_text_written_before_each(client):
    thread_id = client.post("/threads").json()["id"]

    def fake(prompt, **kw):
        kw["on_event"](_text_delta("그래프부터 "))
        kw["on_event"](_text_delta("볼게요."))
        kw["on_event"](_tool_use("mcp__newsparser__graph_query", {"entity": "Nvidia"}))
        kw["on_event"](_text_delta("sub", parent="toolu_1"))
        kw["on_event"](_tool_use("mcp__newsparser__search_articles", {"keyword": "Nvidia"}))
        kw["on_event"](_text_delta("답"))
        return runner.ClaudeTurn(text="답", session_id="s1", context_tokens=10)

    with _claude(fake):
        events = _ask(client, thread_id, "엔비디아 어때?")

    assert [e for e, _ in events] == ["delta", "delta", "tool", "tool", "delta", "final"]
    messages = client.get(f"/threads/{thread_id}/messages").json()
    assert messages[0]["tools"] == []
    assert messages[1]["tools"] == [
        {"name": "graph_query", "summary": '{"entity": "Nvidia"}', "prompt": "그래프부터 볼게요."},
        {"name": "search_articles", "summary": '{"keyword": "Nvidia"}', "prompt": ""},
    ]


def test_article_refs_carry_the_stored_article(client):
    article_store.insert_article("g1", "GeekNews", "Mirage", "https://news.hada.io/topic?id=1&utm_source=geeknews",
                                 "2026-12-06T16:35:19+00:00", None, "tech")
    thread_id = client.post("/threads").json()["id"]
    answer = "https://news.hada.io/topic?id=1 와 https://example.com/b 참고."

    with _claude(lambda prompt, **kw: runner.ClaudeTurn(text=answer, session_id="s1", context_tokens=10)):
        final = _ask(client, thread_id, "출처?")[-1][1]

    expected = [
        {"type": "article", "url": "https://news.hada.io/topic?id=1", "title": "Mirage",
         "source": "GeekNews", "published": "2026-12-06T16:35:19+00:00"},
        {"type": "article", "url": "https://example.com/b"},
    ]
    assert final["refs"] == expected
    assert client.get(f"/threads/{thread_id}/messages").json()[1]["refs"] == expected


def test_clock_time_at_a_slot_hour_is_not_a_report_ref(workspace):
    (workspace / "cycles" / "tech").mkdir(parents=True)
    (workspace / "cycles" / "tech" / "2026-12-05-09.md").write_text("리포트")
    report = {"type": "report", "category": "tech", "slot": "2026-12-05-09"}

    assert webapi._refs("KOSPI는 2026-12-05 09:15 KST 기준 2,731.40이다.", []) == []
    assert webapi._refs("2026-12-05 09 슬롯 기준이다.", []) == [report]
    assert webapi._refs("(2026-12-05-09)", []) == [report]


def test_article_ref_stops_where_korean_text_starts(workspace):
    text = "출처는 https://news.ycombinator.com/rss이고 [링크](https://example.com/a?b=1&c=2)."

    assert webapi._refs(text, []) == [
        {"type": "article", "url": "https://news.ycombinator.com/rss"},
        {"type": "article", "url": "https://example.com/a?b=1&c=2"},
    ]


def test_follow_up_resumes_the_threads_session(client):
    thread_id = client.post("/threads").json()["id"]

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id=kw.get("resume") or "s1",
                                 context_tokens=10)

    with _claude(fake) as claude:
        _ask(client, thread_id, "첫 질문")
        _ask(client, thread_id, "후속 질문")

    assert claude.call_args_list[0].kwargs["resume"] is None
    assert claude.call_args_list[1].kwargs["resume"] == "s1"
    assert claude.call_args_list[1].args[0].count(f"chat_id는 app:{thread_id}") == 1


def test_title_follows_the_latest_question(client):
    thread_id = client.post("/threads", json={"title": "FOMC"}).json()["id"]

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id="s1", context_tokens=10)

    with _claude(fake), patch.object(tracker, "ask_haiku", return_value=" 점도표\n전망 ") as haiku:
        _ask(client, thread_id, "그럼 점도표는?")

    assert haiku.call_args.args[0] == "이전 제목: FOMC\n최신 질문: 그럼 점도표는?"
    assert haiku.call_args.kwargs["usage_tag"] == "thread_title"
    assert threads.get(thread_id)["title"] == "점도표 전망"


def test_thread_list_carries_the_sessions_tokens_and_cache_expiry(client):
    thread_id = client.post("/threads").json()["id"]

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id="s1", context_tokens=18420,
                                 cache_ttl_seconds=3600)

    with _claude(fake):
        _ask(client, thread_id, "질문")

    listed = next(t for t in client.get("/threads").json() if t["id"] == thread_id)
    session = sessions.for_thread(thread_id)
    assert listed["context_tokens"] == 18420
    assert listed["cache_expires_at"] == session["cache_expires_at"]
    assert (datetime.fromisoformat(session["cache_expires_at"])
            - datetime.fromisoformat(session["last_used_at"])) == timedelta(hours=1)


def test_title_survives_a_haiku_failure(client):
    thread_id = client.post("/threads", json={"title": "FOMC"}).json()["id"]

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id="s1", context_tokens=10)

    with _claude(fake), patch.object(tracker, "ask_haiku", side_effect=runner.ClaudeError("down")):
        events = _ask(client, thread_id, "그럼 점도표는?")

    assert events[-1][0] == "final"
    assert threads.get(thread_id)["title"] == "FOMC"


def test_renamed_thread_keeps_its_name(client):
    thread_id = client.post("/threads").json()["id"]

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id="s1", context_tokens=10)

    renamed = client.patch(f"/threads/{thread_id}", json={"title": "  내 이름  "})
    with _claude(fake) as claude, patch.object(tracker, "ask_haiku") as haiku:
        _ask(client, thread_id, "질문")

    assert renamed.json() == {"id": thread_id, "title": "내 이름", "starred": False}
    claude.assert_called_once()
    haiku.assert_not_called()
    assert [t["title"] for t in client.get("/threads").json() if t["id"] == thread_id] == ["내 이름"]


def test_starred_thread_keeps_its_title(client):
    thread_id = client.post("/threads").json()["id"]

    with _claude(_answers("s1")):
        _ask(client, thread_id, "첫 질문")
        title = threads.get(thread_id)["title"]
        client.patch(f"/threads/{thread_id}", json={"starred": True})
        with patch.object(tracker, "ask_haiku") as haiku:
            _ask(client, thread_id, "후속 질문")
        haiku.assert_not_called()
        client.patch(f"/threads/{thread_id}", json={"starred": False})
        _ask(client, thread_id, "별표 해제 뒤 질문")

    assert title == "제목: 최신 질문: 첫 질문"
    assert threads.get(thread_id)["title"] == "제목: 최신 질문: 별표 해제 뒤 질문"


def test_rename_rejects_bad_input(client):
    thread_id = client.post("/threads").json()["id"]
    assert client.patch(f"/threads/{thread_id}", json={"title": " "}).status_code == 400
    assert client.patch("/threads/nope", json={"title": "x"}).status_code == 404
    assert client.patch("/threads/telegram", json={"title": "x"}).status_code == 403


def _answers(*session_ids, context_tokens=10):
    ids = iter(session_ids)

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id=kw.get("resume") or next(ids),
                                 context_tokens=context_tokens)
    return fake


def test_starred_thread_lists_first_then_telegram_then_the_rest_newest_first(client):
    conv.add_message("4242", "user", "텔레그램 질문", ts="2026-12-01T00:00:00+00:00")
    starred, older, newer = (client.post("/threads").json()["id"] for _ in range(3))
    with _claude(_answers("s1", "s2")):
        _ask(client, older, "먼저 한 질문")
        _ask(client, newer, "나중에 한 질문")

    patched = client.patch(f"/threads/{starred}", json={"starred": True})

    assert patched.json()["starred"] is True
    listed = client.get("/threads").json()
    assert [t["id"] for t in listed] == [starred, "telegram", newer, older]
    assert [t["starred"] for t in listed] == [True, False, False, False]


def test_only_one_thread_can_be_starred(client):
    first, second = (client.post("/threads").json()["id"] for _ in range(2))
    client.patch(f"/threads/{first}", json={"starred": True})

    refused = client.patch(f"/threads/{second}", json={"starred": True})

    assert refused.status_code == 409
    assert threads.starred()["id"] == first
    client.patch(f"/threads/{first}", json={"starred": False})
    assert client.patch(f"/threads/{second}", json={"starred": True}).status_code == 200
    assert threads.starred()["id"] == second


def test_star_rejects_bad_input(client):
    assert client.patch("/threads/telegram", json={"starred": True}).status_code == 403
    assert client.patch("/threads/nope", json={"starred": True}).status_code == 404
    thread_id = client.post("/threads").json()["id"]
    assert client.patch(f"/threads/{thread_id}", json={"starred": "yes"}).status_code == 400


def test_short_thread_turns_stay_out_of_the_graph_and_the_demand_signal(client):
    thread_id = client.post("/threads").json()["id"]

    with _claude(_answers("s1")) as claude, \
         patch.object(tracker, "_project_exchange_bg") as project:
        _ask(client, thread_id, "단순 질문")

    project.assert_not_called()
    assert conv.recent_user_queries() == []
    kwargs = claude.call_args.kwargs
    assert kwargs["env"] == {"NEWSBOT_CHAT_ID": f"app:{thread_id}", "NEWSBOT_THREAD_KIND": "short"}
    for tool in ("write_interests", "write_manifesto", "clear_interest_events",
                 "project_conversation", "remember", "read_memory", "forget"):
        assert f"mcp__newsparser__{tool}" in kwargs["disallowed_tools"]
    assert "단기 스레드" in kwargs["append_system_prompt"]


def test_starred_thread_feeds_the_graph_the_demand_signal_and_gets_memory(client):
    thread_id = client.post("/threads").json()["id"]
    client.patch(f"/threads/{thread_id}", json={"starred": True})
    conv.add_memory(f"app:{thread_id}", "금리 얘기는 항상 실질금리 기준으로 답한다")

    with _claude(_answers("s1")) as claude, \
         patch.object(tracker, "_project_exchange_bg") as project:
        _ask(client, thread_id, "FOMC 어떻게 됐어?")
        _ask(client, thread_id, "점도표는?")

    assert project.call_count == 2
    assert [q["content"] for q in conv.recent_user_queries()] == ["점도표는?", "FOMC 어떻게 됐어?"]
    first, resumed = claude.call_args_list
    assert first.kwargs["disallowed_tools"] == []
    assert first.kwargs["env"]["NEWSBOT_THREAD_KIND"] == "long"
    assert "실질금리 기준으로 답한다" in first.args[0]
    assert "실질금리 기준으로 답한다" not in resumed.args[0]


def test_telegram_keeps_feeding_weights_but_has_no_memory_tools():
    with _claude(_answers("s1")) as claude:
        tracker.run_tracker("4242", "FOMC 어떻게 됐어?")

    kwargs = claude.call_args.kwargs
    assert kwargs["disallowed_tools"] == tracker._MEMORY_TOOLS
    assert kwargs["env"]["NEWSBOT_THREAD_KIND"] == "telegram"
    assert [q["content"] for q in conv.recent_user_queries()] == ["FOMC 어떻게 됐어?"]


def test_rewind_drops_the_question_and_everything_after_it(client):
    thread_id = client.post("/threads").json()["id"]
    with _claude(_answers("s1")):
        _ask(client, thread_id, "FOMC 어떻게 됐어?")
        _ask(client, thread_id, "잘못 물어본 질문")
        _ask(client, thread_id, "그 다음 질문")
    stored = client.get(f"/threads/{thread_id}/messages").json()

    with patch.object(webapi, "delete_messages") as graph:
        rewound = client.post(f"/threads/{thread_id}/rewind", json={"message_id": stored[2]["id"]})

    assert rewound.json() == {"text": "잘못 물어본 질문", "removed": 4}
    graph.assert_called_once_with([m["id"] for m in stored[2:]])
    assert [m["content"] for m in client.get(f"/threads/{thread_id}/messages").json()] == [
        "FOMC 어떻게 됐어?", "답"]
    assert [conv.get_message(m["id"])["visible"] for m in stored] == [1, 1, 0, 0, 0, 0]
    assert conv.search_messages("잘못 물어본 질문") == []
    assert [m["content"] for m in conv.iter_all_messages()] == ["FOMC 어떻게 됐어?", "답"]
    assert [q["content"] for q in conv.recent_user_queries(chat_id=f"app:{thread_id}")] == []
    assert client.post(f"/threads/{thread_id}/rewind",
                       json={"message_id": stored[2]["id"]}).status_code == 400
    assert sessions.get("s1")["status"] == "closed"

    with _claude(_answers("s2")) as claude:
        _ask(client, thread_id, "다시 묻는 질문")
    assert claude.call_args.kwargs.get("resume") is None
    assert "FOMC 어떻게 됐어?" in claude.call_args.args[0]
    assert "잘못 물어본 질문" not in claude.call_args.args[0]
    assert sessions.get("s2")["parent_id"] == "s1"


def test_rewind_to_the_first_question_leaves_an_empty_thread(client):
    thread_id = client.post("/threads").json()["id"]
    with _claude(_answers("s1")):
        _ask(client, thread_id, "처음 질문")
    first = client.get(f"/threads/{thread_id}/messages").json()[0]

    with patch.object(webapi, "delete_messages"):
        client.post(f"/threads/{thread_id}/rewind", json={"message_id": first["id"]})

    assert client.get(f"/threads/{thread_id}/messages").json() == []
    assert sessions.get("s1") is None
    with _claude(_answers("s2")) as claude:
        _ask(client, thread_id, "새 질문")
    assert claude.call_args.kwargs.get("resume") is None


def test_rewind_in_the_starred_thread_undoes_memory_and_interest_events(client):
    thread_id = client.post("/threads").json()["id"]
    chat_id = f"app:{thread_id}"
    client.patch(f"/threads/{thread_id}", json={"starred": True})
    conv.add_memory(chat_id, "먼저 저장된 메모리")
    conv.log_interest_event("엔비디아", chat_id=chat_id)
    with _claude(_answers("s1")):
        _ask(client, thread_id, "FOMC 어떻게 됐어?")
        _ask(client, thread_id, "잘못 물어본 질문")
    conv.add_memory(chat_id, "되감을 메모리")
    conv.log_interest_event("되감을 테마", chat_id=chat_id)
    conv.log_interest_event("텔레그램 테마", chat_id="4242")
    wrong = client.get(f"/threads/{thread_id}/messages").json()[2]

    with patch.object(webapi, "delete_messages"):
        client.post(f"/threads/{thread_id}/rewind", json={"message_id": wrong["id"]})

    assert [m["content"] for m in conv.list_memories()] == ["먼저 저장된 메모리"]
    assert dict(conv.interest_theme_counts()) == {"엔비디아": 1, "텔레그램 테마": 1}


def test_rewind_rejects_bad_input(client):
    thread_id = client.post("/threads").json()["id"]
    other = client.post("/threads").json()["id"]
    with _claude(_answers("s1", "s2")):
        _ask(client, thread_id, "질문")
        _ask(client, other, "다른 스레드 질문")
    question, answer = client.get(f"/threads/{thread_id}/messages").json()
    foreign = client.get(f"/threads/{other}/messages").json()[0]

    assert client.post("/threads/telegram/rewind", json={"message_id": "x"}).status_code == 403
    assert client.post("/threads/nope/rewind", json={"message_id": "x"}).status_code == 404
    for message_id in ("", "nope", answer["id"], foreign["id"]):
        assert client.post(f"/threads/{thread_id}/rewind",
                           json={"message_id": message_id}).status_code == 400
    webapi._RUNS[thread_id] = webapi._Run(1)
    assert client.post(f"/threads/{thread_id}/rewind",
                       json={"message_id": question["id"]}).status_code == 409


def test_memories_are_listed_oldest_first(client):
    assert client.get("/memories").json() == []
    conv.add_memory("app:t1", "금리는 실질금리 기준으로 본다")
    conv.add_memory("app:t1", "반도체는 수출 규제를 먼저 확인한다")

    listed = client.get("/memories").json()

    assert [m["content"] for m in listed] == [
        "금리는 실질금리 기준으로 본다", "반도체는 수출 규제를 먼저 확인한다"]
    assert set(listed[0]) == {"id", "content", "ts"}


def _idle_starred_thread(client, *, context_tokens, idle_hours):
    thread_id = client.post("/threads").json()["id"]
    client.patch(f"/threads/{thread_id}", json={"starred": True})
    used = (datetime.now().astimezone() - timedelta(hours=idle_hours)).isoformat()
    sessions.record_turn("s1", f"app:{thread_id}", context_tokens=context_tokens,
                         thread_id=thread_id, ts=used)
    return thread_id


def test_idle_starred_thread_is_compacted(client):
    _idle_starred_thread(client, context_tokens=tracker.COMPACT_MIN_TOKENS, idle_hours=2)
    with patch.object(tracker, "compact") as compact:
        asyncio.run(webapi._compact_if_idle())
    compact.assert_called_once_with("s1")
    assert webapi._COMPACTING == set()


@pytest.mark.parametrize("context_tokens, idle_hours, answering", [
    (tracker.COMPACT_MIN_TOKENS - 1, 2, False),
    (tracker.COMPACT_MIN_TOKENS, 0, False),
    (tracker.COMPACT_MIN_TOKENS, 2, True),
])
def test_small_recent_or_busy_thread_is_not_compacted(client, context_tokens, idle_hours, answering):
    thread_id = _idle_starred_thread(client, context_tokens=context_tokens, idle_hours=idle_hours)
    if answering:
        webapi._RUNS[thread_id] = webapi._Run(1)
    with patch.object(tracker, "compact") as compact:
        asyncio.run(webapi._compact_if_idle())
    compact.assert_not_called()


def test_unstarred_threads_are_never_compacted(client):
    thread_id = client.post("/threads").json()["id"]
    sessions.record_turn("s1", f"app:{thread_id}", context_tokens=tracker.COMPACT_MIN_TOKENS,
                         thread_id=thread_id, ts="2026-01-01T00:00:00+00:00")
    with patch.object(tracker, "compact") as compact:
        asyncio.run(webapi._compact_if_idle())
    compact.assert_not_called()


def test_delete_removes_the_thread_and_its_messages(client):
    thread_id = client.post("/threads").json()["id"]
    kept = client.post("/threads").json()["id"]

    session_ids = iter(["s1", "s2"])

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id=next(session_ids), context_tokens=10)

    with _claude(fake):
        _ask(client, thread_id, "지울 질문")
        _ask(client, kept, "남길 질문")
    with patch.object(webapi, "delete_chat") as graph:
        deleted = client.delete(f"/threads/{thread_id}")

    assert deleted.json() == {}
    graph.assert_called_once_with(f"app:{thread_id}")
    assert [t["id"] for t in client.get("/threads").json() if t["source"] == "app"] == [kept]
    assert client.get(f"/threads/{thread_id}/messages").status_code == 404
    assert conv.get_recent_messages(f"app:{thread_id}", 10, kinds=None) == []
    assert sessions.for_thread(thread_id) is None
    assert len(client.get(f"/threads/{kept}/messages").json()) == 2


def test_delete_rejects_bad_input(client):
    thread_id = client.post("/threads").json()["id"]
    webapi._RUNS[thread_id] = webapi._Run(tag=1)
    assert client.delete(f"/threads/{thread_id}").status_code == 409
    assert client.delete("/threads/nope").status_code == 404
    assert client.delete("/threads/telegram").status_code == 403
    assert threads.get(thread_id) is not None


def test_threads_keep_separate_histories(client):
    first = client.post("/threads").json()["id"]
    second = client.post("/threads").json()["id"]

    def fake(prompt, **kw):
        return runner.ClaudeTurn(text="답", session_id=kw.get("resume") or prompt[-5:],
                                 context_tokens=10)

    with _claude(fake):
        _ask(client, first, "첫 스레드 질문")
        _ask(client, second, "둘째 스레드 질문")

    assert len(client.get(f"/threads/{first}/messages").json()) == 2
    assert len(client.get(f"/threads/{second}/messages").json()) == 2


def test_failed_run_streams_error_and_stores_nothing(client):
    thread_id = client.post("/threads").json()["id"]

    with _claude(runner.ClaudeError("claude exited 1")):
        events = _ask(client, thread_id, "질문")

    assert events == [("error", {"message": "claude exited 1"})]
    assert client.get(f"/threads/{thread_id}/messages").json() == []
    assert threads.get(thread_id)["title"] == "질문"
    assert webapi._RUNS == {}


def test_second_question_while_answering_is_409(client):
    thread_id = client.post("/threads").json()["id"]
    webapi._RUNS[thread_id] = webapi._Run(tag=1)
    assert client.post(f"/threads/{thread_id}/messages", json={"text": "q"}).status_code == 409


def test_cancel_kills_the_threads_run(client):
    webapi._RUNS["t1"] = webapi._Run(tag=99)
    with patch.object(runner, "kill_job", return_value=1) as kill:
        response = client.post("/threads/t1/cancel")

    assert response.status_code == 202
    kill.assert_called_once_with(99)
    assert webapi._RUNS["t1"].cancelled


def test_cancel_without_a_run_is_404(client):
    assert client.post("/threads/t1/cancel").status_code == 404


def test_cancel_before_claude_starts_kills_on_its_first_event(client):
    thread_id = client.post("/threads").json()["id"]
    killed = []

    def fake(prompt, **kw):
        run = webapi._RUNS[thread_id]
        run.cancelled = True
        killed.append(run.tag)
        with patch.object(runner, "kill_job") as kill:
            kw["on_event"]({"type": "system", "subtype": "init"})
        assert kill.call_args.args == (run.tag,)
        assert runner.CURRENT_JOB.get() == run.tag
        raise ClaudeKilled("killed")

    with _claude(fake):
        events = _ask(client, thread_id, "질문")

    assert killed
    assert events == [("error", {"message": "cancelled"})]


def test_youtube_link_goes_to_gemini_not_claude(client):
    thread_id = client.post("/threads").json()["id"]
    link = "https://youtu.be/dQw4w9WgXcQ 요약해줘"

    with patch.object(tracker, "summarize_youtube", return_value="영상 요약") as gemini, \
         _claude(AssertionError("claude must not run")):
        events = _ask(client, thread_id, link)

    gemini.assert_called_once_with("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "요약해줘")
    assert events[-1][0] == "final"
    assert events[-1][1]["text"] == "영상 요약"


def test_foreign_origin_cannot_post(client):
    blocked = client.post("/threads", headers={"Origin": "https://evil.example"})
    allowed = client.post("/threads", headers={"Origin": TAURI})
    assert blocked.status_code == 403
    assert allowed.status_code == 201
    assert allowed.headers["access-control-allow-origin"] == TAURI


def test_preflight_from_the_tauri_webview_is_allowed(client):
    response = client.options("/threads", headers={
        "Origin": "http://tauri.localhost",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://tauri.localhost"


def test_origins_are_configurable(monkeypatch):
    monkeypatch.setenv("NEWSBOT_API_ORIGINS", "http://localhost:1420")
    client = TestClient(webapi.create_app())
    assert client.post("/threads", headers={"Origin": TAURI}).status_code == 403
    assert client.post("/threads", headers={"Origin": "http://localhost:1420"}).status_code == 201


def test_reports_list_newest_first_and_strip_the_graph_block(client, workspace):
    for category, slot in [("tech", "2026-12-05-09"), ("markets", "2026-12-05-15"),
                           ("weekly", "2026-11-30")]:
        (workspace / "cycles" / category).mkdir(parents=True, exist_ok=True)
        (workspace / "cycles" / category / f"{slot}.md").write_text(
            "본문\n\n## Graph updates\n{}\n트리아지: 3건")

    assert client.get("/reports").json() == [
        {"category": "markets", "slot": "2026-12-05-15"},
        {"category": "tech", "slot": "2026-12-05-09"},
        {"category": "weekly", "slot": "2026-11-30"},
    ]
    assert client.get("/reports?category=tech&n=1").json() == [
        {"category": "tech", "slot": "2026-12-05-09"}]
    assert client.get("/reports/tech/2026-12-05-09").json() == {
        "category": "tech", "slot": "2026-12-05-09", "content": "본문\n\n트리아지: 3건\n"}


def test_report_lookups_reject_bad_input(client):
    assert client.get("/reports?category=secrets").status_code == 400
    assert client.get("/reports/tech/2026-12-05-09").status_code == 404
    assert client.get("/reports/me/manifesto").status_code == 404
    assert client.get("/reports/tech/..%2F..%2Fme%2Fmanifesto").status_code == 404


def test_graph_entity(client):
    ego = {"entity": "Nvidia",
           "neighbors": [{"name": "TSMC", "label": "Company", "mentions": 3, "hops": 1}],
           "edges": [{"source": "Nvidia", "target": "TSMC", "type": "INFLUENCES", "impact": 0.8}]}
    with patch.object(webapi, "get_ego_graph", return_value=ego) as ctx, \
         patch.object(webapi, "get_influence_chain",
                      return_value=[{"chain": ["Nvidia", "TSMC"], "depth": 1}]):
        response = client.get("/graph/entity/Nvidia?days=14&category=tech")

    ctx.assert_called_once_with("Nvidia", 14, category="tech")
    assert response.json() == {**ego, "chains": [{"chain": ["Nvidia", "TSMC"], "depth": 1}]}


def test_graph_overview(client):
    overview = {"nodes": [{"name": "Nvidia", "label": "Company", "mentions": 9}], "edges": []}
    with patch.object(webapi, "get_overview", return_value=overview) as get:
        response = client.get("/graph/overview?days=30&category=both")

    get.assert_called_once_with(30, category=None)
    assert response.json() == overview


def test_graph_outage_is_503(client):
    with patch.object(webapi, "get_ego_graph", side_effect=ServiceUnavailable("down")):
        assert client.get("/graph/entity/Nvidia").status_code == 503
    with patch.object(webapi, "get_overview", side_effect=ServiceUnavailable("down")):
        assert client.get("/graph/overview").status_code == 503


def test_market_daily_bars(client):
    market_store.upsert_daily([
        {"instrument": "SPX", "date": d, "open": 1.0, "high": 2.0, "low": 0.5,
         "close": 1.5, "volume": 10}
        for d in ("2026-12-01", "2026-12-02", "2026-12-08")
    ])

    body = client.get("/market?instruments=SPX,VIX&start=2026-12-01&end=2026-12-05").json()

    assert [r["date"] for r in body["SPX"]] == ["2026-12-01", "2026-12-02"]
    assert body["VIX"] == []


@pytest.mark.parametrize("query", [
    "instruments=AAPL&start=2026-12-01&end=2026-12-02",
    "instruments=SPX&start=yesterday&end=2026-12-02",
    "instruments=SPX&start=2026-12-01&end=2026-12-02&freq=1w",
    "start=2026-12-01&end=2026-12-02",
])
def test_market_rejects_bad_input(client, query):
    assert client.get(f"/market?{query}").status_code == 400


def test_article_search(client):
    article_store.insert_article("g1", "Reuters", "Nvidia earnings", "https://r/1",
                                 "2026-12-01T00:00:00+00:00", "x" * 1000, "tech")

    rows = client.get("/articles/search?q=nvidia&category=tech").json()

    assert [r["guid"] for r in rows] == ["g1"]
    assert len(rows[0]["preview"]) == 600
    assert client.get("/articles/search?q=").status_code == 400


def test_jobs_read_the_dispatcher_state(client, workspace):
    workspace.mkdir()
    state = {"updated_at": "x", "running": [{"id": 3, "bot": "cycle"}], "recent": []}
    (workspace / STATE_FILE).write_text(json.dumps(state))
    assert client.get("/jobs").json() == state


def test_jobs_without_state_file(client):
    assert client.get("/jobs").json() == {"running": [], "recent": []}


def test_start_job_queues_a_request_for_the_dispatcher(client, workspace):
    response = client.post("/jobs", json={"bot": "weekly"})

    assert response.status_code == 202
    [request] = (workspace / REQUEST_DIR).glob("*.json")
    assert json.loads(request.read_text())["bot"] == "weekly"
    assert json.loads(request.read_text())["chat_id"] is None


def test_start_job_rejects_unknown_and_running_bots(client, workspace):
    workspace.mkdir()
    (workspace / STATE_FILE).write_text(json.dumps({"running": [{"id": 1, "bot": "cycle"}]}))
    assert client.post("/jobs", json={"bot": "tracker"}).status_code == 400
    assert client.post("/jobs", json={"bot": "cycle"}).status_code == 409


def test_kill_job_marks_running_job(client, workspace):
    workspace.mkdir()
    (workspace / STATE_FILE).write_text(json.dumps({"running": [{"id": 5, "bot": "cycle"}]}))

    assert client.delete("/jobs/6").status_code == 404
    assert client.delete("/jobs/5").status_code == 202
    assert json.loads((workspace / KILL_FILE).read_text()) == [5]
