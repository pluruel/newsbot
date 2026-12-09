import pytest
import re
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo
from newsparser.bot.tracker import run_tracker, load_history
from newsparser.claude.runner import ClaudeTurn
from newsparser.store import conversations as conv


def _turn(text="answer"):
    return ClaudeTurn(text=text, session_id="s1", context_tokens=0)


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("CONV_DB_PATH", str(tmp_path / "conversations.db"))
    conv.init_conv_db()


def test_load_history_empty_for_new_chat():
    history = load_history("chat123")
    assert history == []


def test_save_and_load_history():
    conv.add_message("chat123", "user", "안녕")
    conv.add_message("chat123", "assistant", "안녕하세요")
    history = load_history("chat123")
    assert len(history) == 2
    assert history[0]["content"] == "안녕"


def test_load_history_returns_last_10_turns():
    for i in range(15):
        conv.add_message("chat123", "user", str(i), ts=f"2026-05-05T00:00:{i:02d}")
    history = load_history("chat123")
    assert len(history) == 10
    assert history[0]["content"] == "5"


def test_run_tracker_calls_claude_with_mcp_config():
    with patch("newsparser.bot.tracker.classify_query", return_value="both"), \
         patch("newsparser.bot.tracker.run_claude_turn", return_value=_turn("Claude answer")) as mock_claude:
        answer = run_tracker(chat_id="chat123", query="FOMC 어떻게 됐어?")
    mock_claude.assert_called_once()
    args, kwargs = mock_claude.call_args
    prompt = args[0]
    assert "FOMC" in prompt
    assert kwargs.get("mcp_config") is not None
    assert kwargs["permission_mode"] == "auto"
    assert "Bash" not in kwargs["allowed_tools"]
    assert answer == "Claude answer"


def test_run_tracker_appends_to_history():
    with patch("newsparser.bot.tracker.classify_query", return_value="both"), \
         patch("newsparser.bot.tracker.run_claude_turn", return_value=_turn("답변")):
        run_tracker(chat_id="chat123", query="질문")
    history = load_history("chat123")
    assert len(history) == 2
    assert history[0]["role"] == "user"
    assert history[1]["role"] == "assistant"


def test_run_tracker_injects_category_hint():
    captured: dict = {}

    def fake_run_claude(prompt, **kw):
        captured["prompt"] = prompt
        return _turn("answer")

    with patch("newsparser.bot.tracker.classify_query", return_value="tech") as mock_classify, \
         patch("newsparser.bot.tracker.run_claude_turn", side_effect=fake_run_claude):
        run_tracker(chat_id="t1", query="OpenAI 새 모델 어때?")

    mock_classify.assert_called_once_with("OpenAI 새 모델 어때?", history=None)
    assert "카테고리 힌트" in captured["prompt"]
    assert "tech" in captured["prompt"]


def test_start_job_docstring_routes_run_orders_to_start_job():
    """"사이클 돌려줘" must reach start_job, and the model must not ask for a slot.

    start_job has no slot/category argument (cycle derives the KST slot itself),
    so a model that asks the user for one has nowhere to put the answer.

    The rule lives in the tool's own docstring, which reaches the model with the
    tool schema — repeating it in the per-turn prompt paid for it twice.
    """
    from newsparser.mcp_server import start_job

    doc = start_job.__doc__ or start_job.fn.__doc__
    assert "slot·category를 사용자에게 되묻지 마라" in doc
    assert "실행 지시에는 언제나 start_job만 쓴다" in doc


def test_run_tracker_prompt_supplies_kst_clock():
    """The prompt must carry a KST wall clock.

    run_claude passes no TZ/date to the CLI subprocess, so the model's only clock
    is the host's — and nothing in deploy/ pins the host to Asia/Seoul. Without
    an interpolated value "오늘" resolves to the previous KST day on a UTC host
    between 00:00 and 09:00 KST.
    """
    captured: dict = {}

    def fake_run_claude(prompt, **kw):
        captured["prompt"] = prompt
        return _turn("answer")

    with patch("newsparser.bot.tracker.classify_query", return_value="markets"), \
         patch("newsparser.bot.tracker.run_claude_turn", side_effect=fake_run_claude):
        run_tracker(chat_id="t1", query="마지막 사이클 언제 돌았어?")

    # Matched by shape + KST date, not by an exact HH:MM equal to "now" — the
    # minute can tick over between prompt build and assertion.
    m = re.search(r"지금은 (\d{4}-\d{2}-\d{2}) \d{2}:\d{2} KST다", captured["prompt"])
    assert m, captured["prompt"][:400]
    assert m.group(1) == datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")


def test_each_tool_declares_its_own_timestamp_timezone():
    """Per-source timezones, not a blanket "everything is KST".

    market_query's 1h `ts` is UTC (market/fetcher.py), its 1d `date` is the
    market's session date, and the conversation tools render UTC timestamps
    verbatim — only cycle slots and job_status are KST. Each rule sits on the
    tool that returns the timestamp, so it cannot drift from its source.
    """
    import newsparser.mcp_server as mcp

    def doc(tool):
        return tool.__doc__ or tool.fn.__doc__

    market = doc(mcp.market_query)
    assert 'freq="15m"/"1h" `ts` is UTC' in market
    assert "not a KST calendar date" in market

    assert "already KST" in doc(mcp.read_cycle_reports)
    assert "이미 KST다" in doc(mcp.job_status)
    for tool in (mcp.read_conversation_history, mcp.get_conversation_thread,
                 mcp.conversations_about_entity):
        assert "`[timestamp]` on each line is UTC" in doc(tool), tool
    assert "off by 9 hours" in doc(mcp.search_conversations)


def test_run_tracker_continues_if_classify_query_fails():
    def fake_run_claude(prompt, **kw):
        return _turn("answer")

    with patch("newsparser.bot.tracker.classify_query", side_effect=RuntimeError("boom")), \
         patch("newsparser.bot.tracker.run_claude_turn", side_effect=fake_run_claude):
        # must not raise — the tracker should treat classification as best-effort
        result = run_tracker(chat_id="t1", query="anything")
    assert result == "answer"


def test_ignore_marker_registered():
    from newsparser.bot.tracker import _ADMIN_MARKERS
    assert "ignore.md updated" in _ADMIN_MARKERS


def test_ignore_marker_skips_history_save(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "workspace"))
    import newsparser.bot.tracker as tracker

    monkeypatch.setattr(tracker, "run_claude_turn",
                        lambda *a, **k: _turn("추가했습니다. ignore.md updated"))
    monkeypatch.setattr(tracker, "classify_query", lambda *a, **k: "both")

    tracker.run_tracker("chat-xyz", "무시: Opus 4.8 API 미등장")

    # admin marker present → conversation history must NOT be saved
    assert tracker.load_history("chat-xyz") == []


def test_run_tracker_runs_on_opus():
    """Chat answers opt up to opus; the cron jobs keep run_claude's sonnet default."""
    with patch("newsparser.bot.tracker.classify_query", return_value="both"), \
         patch("newsparser.bot.tracker.run_claude_turn", return_value=_turn("답변입니다")) as mock_claude:
        run_tracker(chat_id="chat123", query="질문")
    assert mock_claude.call_args.kwargs["model"] == "claude-opus-5-5"
    assert mock_claude.call_args.kwargs["effort"] is None


def test_run_youtube_does_not_invoke_claude():
    """The video summary is Gemini's alone — no cycle reports mixed in."""
    from newsparser.bot.tracker import run_youtube

    with patch("newsparser.bot.tracker.summarize_youtube", return_value="요약"), \
         patch("newsparser.bot.tracker.run_claude_turn") as mock_claude:
        run_youtube("c1", "link", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "")

    mock_claude.assert_not_called()


def test_standing_instructions_go_to_the_system_prompt_not_the_user_turn():
    """They are identical every call, so they belong in the system-prompt slot.

    --append-system-prompt (not --system-prompt): replacing Claude Code's own
    system prompt would drop the scaffolding the tool calls depend on.
    """
    from newsparser.bot.tracker import SYSTEM_PROMPT
    from newsparser.gemini import PLAIN_KOREAN_STYLE
    captured: dict = {}

    def fake_run_claude(prompt, **kw):
        captured["prompt"] = prompt
        captured["kw"] = kw
        return _turn("answer")

    with patch("newsparser.bot.tracker.classify_query", return_value="both"), \
         patch("newsparser.bot.tracker.run_claude_turn", side_effect=fake_run_claude):
        run_tracker(chat_id="t1", query="질문")

    assert captured["kw"]["append_system_prompt"] == SYSTEM_PROMPT
    assert captured["kw"].get("system_prompt") is None
    assert PLAIN_KOREAN_STYLE in SYSTEM_PROMPT
    assert "근거 규칙" in SYSTEM_PROMPT
    assert PLAIN_KOREAN_STYLE not in captured["prompt"]


def test_per_turn_prompt_carries_only_what_changes():
    """The whole point of the split — anything static here is paid for twice."""
    captured: dict = {}

    def fake_run_claude(prompt, **kw):
        captured["prompt"] = prompt
        return _turn("answer")

    with patch("newsparser.bot.tracker.classify_query", return_value="tech"), \
         patch("newsparser.bot.tracker.run_claude_turn", side_effect=fake_run_claude):
        run_tracker(chat_id="t1", query="질문")

    prompt = captured["prompt"]
    assert len(prompt) < 1500, f"per-turn prompt regrew to {len(prompt)} chars"
    for dynamic in ("KST다", "chat_id는 t1", "카테고리 힌트: tech", "사용자 질문: 질문"):
        assert dynamic in prompt


def test_run_youtube_saves_the_summary_to_history():
    """A follow-up question must reach the tracker with the video in context."""
    from newsparser.bot.tracker import run_youtube

    with patch("newsparser.bot.tracker.summarize_youtube", return_value="영상 요약입니다"):
        answer = run_youtube(
            chat_id="chat123",
            query="https://youtu.be/dQw4w9WgXcQ 요약해줘",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            instruction="요약해줘",
        )

    assert answer == "영상 요약입니다"
    history = load_history("chat123")
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[1]["content"] == "영상 요약입니다"


def test_run_youtube_is_not_projected_into_the_graph():
    """Video claims must stay out of the knowledge graph — graph_query would
    otherwise surface them next to article-derived facts with nothing to tell
    them apart. Putting one in is an explicit later request."""
    from newsparser.bot.tracker import run_youtube

    with patch("newsparser.bot.tracker.summarize_youtube", return_value="영상 요약"), \
         patch("newsparser.bot.tracker._project_exchange_bg") as mock_project:
        run_youtube("chat123", "링크", "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "")

    mock_project.assert_not_called()


def test_tracker_answers_are_still_projected():
    """The opt-out is scoped to the YouTube path, not applied to every turn."""
    import newsparser.bot.tracker as tracker

    with patch("newsparser.bot.tracker.classify_query", return_value="both"), \
         patch("newsparser.bot.tracker.run_claude_turn", return_value=_turn("답변")), \
         patch("newsparser.bot.tracker._project_exchange_bg") as mock_project, \
         patch.object(tracker.threading, "Thread") as mock_thread:
        run_tracker(chat_id="chat123", query="질문")

    mock_thread.assert_called_once()
    assert mock_thread.call_args.kwargs["target"] is mock_project


def test_youtube_graph_opt_in_is_explained_to_the_model():
    """Without this the model has no way to know YouTube turns were held back,
    and would answer "이미 반영돼 있습니다" to a request to project one.

    The policy is standing (system prompt); only chat_id is per-turn.
    """
    from newsparser.bot.tracker import SYSTEM_PROMPT
    captured: dict = {}

    def fake_run_claude(prompt, **kw):
        captured["prompt"] = prompt
        return _turn("answer")

    with patch("newsparser.bot.tracker.classify_query", return_value="both"), \
         patch("newsparser.bot.tracker.run_claude_turn", side_effect=fake_run_claude):
        run_tracker(chat_id="chat-777", query="방금 그 영상 그래프에 넣어줘")

    assert "지식그래프에는 들어가지 않는다" in SYSTEM_PROMPT
    assert "project_conversation(chat_id, n)" in SYSTEM_PROMPT
    assert "chat-777" in captured["prompt"]
