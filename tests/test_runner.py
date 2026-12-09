import json
import threading
import time

import pytest

from newsparser.claude import runner
from newsparser.claude.runner import run_claude, ClaudeError, ClaudeKilled


def _fake_claude(tmp_path, monkeypatch, body: str):
    """Install an executable python script as the claude binary."""
    script = tmp_path / "fake_claude.py"
    script.write_text("#!/usr/bin/env python3\n" + body)
    script.chmod(0o755)
    monkeypatch.setenv("CLAUDE_BIN", str(script))
    return script


_SUCCESS_BODY = """
import json
print(json.dumps({"type": "assistant", "message": {"content": [
    {"type": "tool_use", "name": "WebSearch"}]}}))
print(json.dumps({
    "type": "result", "subtype": "success", "result": "analysis output",
    "duration_ms": 5000, "total_cost_usd": 0.002,
    "usage": {"input_tokens": 100, "output_tokens": 50},
}))
"""

# Echoes its own argv back as the result text, so tests can assert on flags.
_ARGV_BODY = """
import json, sys
print(json.dumps({"type": "result", "subtype": "success",
                  "result": json.dumps(sys.argv[1:])}))
"""


def test_run_claude_returns_result_text(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _SUCCESS_BODY)
    assert run_claude("/cycle") == "analysis output"


def test_run_claude_raises_on_nonzero_exit(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch,
                 "import sys\nsys.stderr.write('error message')\nsys.exit(1)\n")
    with pytest.raises(ClaudeError, match="error message"):
        run_claude("/cycle")


def test_run_claude_nonzero_exit_includes_stdout_diagnostics(tmp_path, monkeypatch):
    """When claude crashes with an empty stderr but a traceback on stdout (e.g. a
    skill/tool crash), that stdout tail is the only clue and must not be lost."""
    _fake_claude(tmp_path, monkeypatch,
                 "import sys\nprint('Traceback: skill exploded')\nsys.exit(1)\n")
    with pytest.raises(ClaudeError, match="skill exploded"):
        run_claude("/cycle")


def test_run_claude_raises_when_no_result_event(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, "print('not json')\n")
    with pytest.raises(ClaudeError, match="no result event"):
        run_claude("/cycle")


def test_run_claude_raises_on_error_result(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, """
import json
print(json.dumps({"type": "result", "subtype": "error_max_turns",
                  "is_error": True, "result": "ran out of turns"}))
""")
    with pytest.raises(ClaudeError, match="error_max_turns"):
        run_claude("/cycle")


def _argv_of(output: str) -> list[str]:
    return json.loads(output)


def test_run_claude_passes_prompt_and_stream_flags(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("/cycle with context"))
    assert "/cycle with context" in argv
    assert "stream-json" in argv
    assert "--verbose" in argv


def test_run_claude_includes_model_flag(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query"))
    assert "--model" in argv
    assert "claude-sonnet-5-5" in argv
    assert "--effort" not in argv


def test_claude_version_is_the_first_word_of_the_version_line(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, "print('2.1.337 (Claude Code)')\n")
    assert runner.claude_version() == "2.1.337"


@pytest.mark.parametrize("body", ["import sys\nsys.exit(1)\n", ""])
def test_claude_version_is_none_when_the_cli_fails_or_says_nothing(tmp_path, monkeypatch, body):
    _fake_claude(tmp_path, monkeypatch, body)
    assert runner.claude_version() is None


def test_claude_version_is_none_without_the_cli(monkeypatch):
    monkeypatch.setenv("CLAUDE_BIN", "/nonexistent/claude")
    assert runner.claude_version() is None


def test_effort_flag_is_passed_when_given(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(runner.run_claude_turn("query", effort="xhigh").text)
    assert argv[argv.index("--effort") + 1] == "xhigh"


def test_run_claude_includes_mcp_config_when_given(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query", mcp_config="mcp.json"))
    assert argv[argv.index("--mcp-config") + 1] == "mcp.json"


def test_run_claude_omits_mcp_config_by_default(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query"))
    assert "--mcp-config" not in argv


def test_run_claude_raises_claude_error_on_timeout(tmp_path, monkeypatch):
    """A hung claude must surface as ClaudeError('timed out'), not hang forever —
    callers only catch ClaudeError/RuntimeError/OSError to fail safe."""
    _fake_claude(tmp_path, monkeypatch, "import time\ntime.sleep(30)\n")
    start = time.monotonic()
    with pytest.raises(ClaudeError, match="timed out after 1s"):
        run_claude("query", timeout=1)
    assert time.monotonic() - start < 10


def test_active_runs_tagged_with_job_and_kill_job(tmp_path, monkeypatch):
    """A run started under CURRENT_JOB shows up in active_runs() with that job id,
    and kill_job() terminates its subprocess, surfacing as ClaudeKilled — the
    marker type run_cycle re-raises to abort the remaining categories."""
    _fake_claude(tmp_path, monkeypatch, "import time\ntime.sleep(30)\n")
    errors: list[Exception] = []

    def target():
        runner.CURRENT_JOB.set(7)
        try:
            run_claude("query", timeout=60)
        except ClaudeError as e:
            errors.append(e)

    t = threading.Thread(target=target)
    t.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if any(r["job_id"] == 7 for r in runner.active_runs()):
            break
        time.sleep(0.05)
    else:
        pytest.fail("run never appeared in active_runs()")

    assert runner.kill_job(7) == 1
    t.join(timeout=10)
    assert not t.is_alive()
    assert errors, "killed run must raise ClaudeKilled"
    assert isinstance(errors[0], ClaudeKilled)
    assert not any(r["job_id"] == 7 for r in runner.active_runs())


def test_activity_hook_called_on_events(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _SUCCESS_BODY)
    calls = []
    monkeypatch.setattr(runner, "on_activity", lambda: calls.append(1))
    run_claude("/cycle")
    assert calls


_ENV_BODY = """
import json, os
print(json.dumps({"type": "result", "subtype": "success",
                  "result": json.dumps(dict(os.environ))}))
"""


def test_run_claude_passes_only_allowlisted_env(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ENV_BODY)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    monkeypatch.setenv("NEWSBOT_API_KEY", "secret")
    monkeypatch.setenv("NEO4J_PASSWORD", "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth")
    monkeypatch.setenv("WORKSPACE_DIR", "/ws")
    env = json.loads(run_claude("query"))
    assert "secret" not in env.values()
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth"
    assert env["WORKSPACE_DIR"] == "/ws"
    assert "PATH" in env


def test_turn_env_is_added_on_top_of_the_allowlist(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ENV_BODY)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    turn = runner.run_claude_turn("query", env={"NEWSBOT_THREAD_KIND": "short"})
    env = json.loads(turn.text)
    assert env["NEWSBOT_THREAD_KIND"] == "short"
    assert "TELEGRAM_BOT_TOKEN" not in env


def test_turn_passes_disallowed_tools(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(runner.run_claude_turn(
        "query", disallowed_tools=["mcp__newsparser__remember", "Edit(workspace/me/**)"]).text)
    assert argv[argv.index("--disallowedTools") + 1] == (
        "mcp__newsparser__remember,Edit(workspace/me/**)")
    assert "--disallowedTools" not in _argv_of(runner.run_claude_turn("query").text)


def test_run_claude_permission_mode_defaults_to_deny(tmp_path, monkeypatch):
    """Deny-by-default: a call site that omits permission_mode must get
    --permission-mode default, never fall through to settings.json defaultMode."""
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query"))
    assert argv[argv.index("--permission-mode") + 1] == "default"
    argv = _argv_of(run_claude("query", permission_mode="bypassPermissions"))
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"


# One error tool_result whose text merely *mentions* Permission denied (an OS
# error, not a tool denial), plus one structured denial in the result event.
_DENIAL_BODY = """
import json
print(json.dumps({"type": "user", "message": {"content": [
    {"type": "tool_result", "is_error": True,
     "content": "bash: /root/x: Permission denied"}]}}))
print(json.dumps({"type": "result", "subtype": "success", "result": "ok",
    "permission_denials": [{"tool_name": "Bash", "tool_use_id": "t1",
                            "tool_input": {"command": "python3 apply_graph.py"}}]}))
"""


def test_denials_use_structured_signal_and_survive_run_end(tmp_path, monkeypatch):
    """Denials come from result.permission_denials (an OS 'Permission denied' in
    tool output must not count) and stay retrievable after the run finishes so
    the JobManager can persist them onto the completed job."""
    _fake_claude(tmp_path, monkeypatch, _DENIAL_BODY)
    token = runner.CURRENT_JOB.set(11)
    try:
        assert run_claude("query") == "ok"
    finally:
        runner.CURRENT_JOB.reset(token)
    denials = runner.consume_job_denials(11)
    assert len(denials) == 1
    assert denials[0].startswith("Bash ")
    assert "python3 apply_graph.py" in denials[0]
    assert runner.consume_job_denials(11) == []  # popped — no leak


def test_describe_event_reports_tool_use():
    event = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "WebSearch"},
        {"type": "tool_use", "name": "Read"},
    ]}}
    assert runner._describe_event(event) == "tool: WebSearch, Read"
    assert runner._describe_event({"type": "user"}) is None


def test_append_system_prompt_uses_the_append_flag(tmp_path, monkeypatch):
    """--append-system-prompt, never --system-prompt.

    --system-prompt REPLACES Claude Code's own system prompt, which would drop
    the agentic scaffolding the MCP tool calls depend on. Standing instructions
    must be added to it, not swapped for it.
    """
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query", append_system_prompt="standing rules"))
    assert argv[argv.index("--append-system-prompt") + 1] == "standing rules"
    assert "--system-prompt" not in argv


def test_system_prompt_and_append_are_independent(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query", system_prompt="replace me",
                               append_system_prompt="and add this"))
    assert argv[argv.index("--system-prompt") + 1] == "replace me"
    assert argv[argv.index("--append-system-prompt") + 1] == "and add this"


def test_neither_system_prompt_flag_by_default(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query"))
    assert "--system-prompt" not in argv
    assert "--append-system-prompt" not in argv


def test_register_run_visible_in_active_runs_and_killable():
    cancelled = []
    token = runner.CURRENT_JOB.set(42)
    try:
        run = runner.register_run("weekly prompt", cancel=lambda: cancelled.append(True))
    finally:
        runner.CURRENT_JOB.reset(token)
    snap = [r for r in runner.active_runs() if r["run_id"] == run.run_id]
    assert snap and snap[0]["job_id"] == 42 and snap[0]["pid"] is None
    assert runner.kill_job(42) == 1
    assert cancelled == [True] and run.killed
    runner.unregister_run(run)
    assert all(r["run_id"] != run.run_id for r in runner.active_runs())


def test_note_activity_updates_desc_and_turns():
    run = runner.register_run("p", cancel=lambda: None)
    runner.note_activity(run, "응답 작성", turn=True)
    snap = next(r for r in runner.active_runs() if r["run_id"] == run.run_id)
    assert snap["activity"] == "응답 작성" and snap["turns"] == 1
    runner.unregister_run(run)


def test_resume_passes_the_session_id_to_the_cli(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query", resume="sess-1"))
    assert argv[argv.index("--resume") + 1] == "sess-1"


def test_no_session_flag_without_resume(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude("query"))
    for flag in ("--resume", "--continue", "--session-id"):
        assert flag not in argv


def test_resumed_call_keeps_the_standing_flags(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(run_claude(
        "query", resume="sess-1", mcp_config="mcp.json", model="claude-opus-5-5",
        append_system_prompt="standing rules", permission_mode="bypassPermissions",
    ))
    assert argv[argv.index("--mcp-config") + 1] == "mcp.json"
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    assert argv[argv.index("--append-system-prompt") + 1] == "standing rules"
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"


_SESSION_BODY = """
import json

def assistant(usage):
    print(json.dumps({"type": "assistant", "message": {
        "content": [{"type": "text", "text": "..."}], "usage": usage}}))

assistant({"input_tokens": 10, "cache_read_input_tokens": 1000,
           "cache_creation_input_tokens": 500, "output_tokens": 40})
assistant({"input_tokens": 20, "cache_read_input_tokens": 3000,
           "cache_creation_input_tokens": 700, "output_tokens": 50})
print(json.dumps({
    "type": "result", "subtype": "success", "result": "answer",
    "session_id": "sess-abc",
    "usage": {"input_tokens": 30, "cache_read_input_tokens": 4000,
              "cache_creation_input_tokens": 1200, "output_tokens": 90},
}))
"""


def test_run_claude_turn_returns_text_and_session_id(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _SESSION_BODY)
    turn = runner.run_claude_turn("query")
    assert turn.text == "answer"
    assert turn.session_id == "sess-abc"


def test_context_tokens_come_from_the_last_assistant_message_not_the_run_total(
        tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _SESSION_BODY)
    assert runner.run_claude_turn("query").context_tokens == 20 + 3000 + 700


_PERMISSION_DENIED_BODY = """
import json
print(json.dumps({"type": "assistant", "message": {
    "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": "cat .env"}}],
    "usage": {"input_tokens": 10, "cache_read_input_tokens": 1000,
              "cache_creation_input_tokens": 500, "output_tokens": 40}}}))
print(json.dumps({"type": "system", "subtype": "permission_denied", "tool_name": "Bash",
                  "tool_use_id": "t1", "decision_reason_type": "rule",
                  "message": "Permission to use Bash has been denied."}))
print(json.dumps({"type": "result", "subtype": "success", "result": "answer",
                  "session_id": "sess-abc"}))
"""


def test_permission_denied_event_with_string_message_does_not_break_the_run(
        tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _PERMISSION_DENIED_BODY)
    turn = runner.run_claude_turn("query")
    assert turn.text == "answer"
    assert turn.context_tokens == 10 + 1000 + 500


def test_cache_ttl_follows_the_reported_cache_writes(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _SESSION_BODY)
    assert runner.run_claude_turn("query").cache_ttl_seconds == 300

    _fake_claude(tmp_path, monkeypatch, _SESSION_BODY.replace(
        '"cache_creation_input_tokens": 500,',
        '"cache_creation_input_tokens": 500, '
        '"cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 500},'))
    assert runner.run_claude_turn("query").cache_ttl_seconds == 3600


def test_run_claude_turn_resumes_like_run_claude(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    argv = _argv_of(runner.run_claude_turn("query", resume="sess-1").text)
    assert argv[argv.index("--resume") + 1] == "sess-1"


_MISSING_SESSION_BODY = """
import json, sys
message = "No conversation found with session ID: sess-gone"
print(message, file=sys.stderr)
print(json.dumps({"type": "result", "subtype": "error_during_execution",
                  "is_error": True, "session_id": "sess-gone",
                  "errors": [message]}))
sys.exit(1)
"""


def test_resuming_a_missing_session_raises_session_missing(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _MISSING_SESSION_BODY)
    with pytest.raises(runner.ClaudeSessionMissing):
        run_claude("query", resume="sess-gone")


def test_session_missing_is_a_claude_error():
    assert issubclass(runner.ClaudeSessionMissing, ClaudeError)


def test_other_failures_while_resuming_stay_generic(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, """
import json
print(json.dumps({"type": "result", "subtype": "error_max_turns",
                  "is_error": True, "result": "ran out of turns"}))
""")
    with pytest.raises(ClaudeError) as raised:
        run_claude("query", resume="sess-1")
    assert not isinstance(raised.value, runner.ClaudeSessionMissing)


def test_on_event_receives_every_event_and_enables_partial_messages(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, """
import json, sys
print(json.dumps({"type": "stream_event", "event": {"type": "message_start"}}))
print(json.dumps({"type": "result", "subtype": "success", "result": json.dumps(sys.argv[1:])}))
""")
    events = []

    turn = runner.run_claude_turn("q", on_event=events.append)

    assert "--include-partial-messages" in json.loads(turn.text)
    assert [e["type"] for e in events] == ["stream_event", "result"]


def test_no_partial_messages_without_on_event(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _ARGV_BODY)
    assert "--include-partial-messages" not in _argv_of(run_claude("q"))


def test_failing_on_event_does_not_break_the_run(tmp_path, monkeypatch):
    _fake_claude(tmp_path, monkeypatch, _SUCCESS_BODY)

    def boom(event):
        raise RuntimeError("client gone")

    assert runner.run_claude_turn("q", on_event=boom).text == "analysis output"
