import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from newsparser.claude.api import ask_claude
from newsparser.claude.haiku import ask_haiku
from newsparser.claude.runner import ClaudeSessionMissing, run_claude_turn
from newsparser.classifier import classify_query
from newsparser.gemini import PLAIN_KOREAN_STYLE, summarize_youtube
from newsparser.paths import workspace_dir
from newsparser.prompts import system_prompt
from newsparser.store import conversations as conv
from newsparser.store import sessions
from newsparser.store import threads

logger = logging.getLogger(__name__)

HISTORY_MAX_TURNS = 10

SESSION_WINDOW_HOURS = 12
SESSION_CANDIDATES = 3
SESSION_TOKEN_BUDGET = 100_000

COMPACT_IDLE_SECONDS = 1800
COMPACT_MIN_TOKENS = 40_000
_COMPACT_TIMEOUT = 300
_COMPACT_MAX_TOKENS = 4000
_COMPACT_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "memories": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "memories"],
    "additionalProperties": False,
}

_MEMORY_TOOLS = ["mcp__newsparser__read_memory", "mcp__newsparser__remember",
                 "mcp__newsparser__forget"]
_WEIGHT_TOOLS = ["mcp__newsparser__write_interests", "mcp__newsparser__clear_interest_events",
                 "mcp__newsparser__write_manifesto", "mcp__newsparser__project_conversation",
                 "Edit(workspace/me/**)"]
_DISALLOWED_TOOLS = {
    "long": [],
    "telegram": _MEMORY_TOOLS,
    "short": _MEMORY_TOOLS + _WEIGHT_TOOLS,
}
_KIND_PROMPTS = {
    "long": (
        "\n\n이 스레드는 장기 스레드다. 유휴 시간에 자동으로 요약·압축되고, 압축 뒤 첫 프롬프트에 "
        "누적 요약과 장기 메모리가 주어진다. 사용자가 앞으로도 계속 유효할 선호, 판단 기준, "
        "지켜볼 대상, 답변 방식을 말하면 remember로 저장하고, 더 이상 맞지 않는 항목은 forget으로 "
        "지운다. 일회성 질문이나 뉴스 내용 자체는 저장하지 않는다."
    ),
    "short": (
        "\n\n이 스레드는 단기 스레드다. 관심사·매니페스토 수정, 장기 메모리, 지식그래프 반영은 "
        "여기서 할 수 없다. 요청받으면 별표한 장기 스레드에서 하라고 안내한다."
    ),
}

_TITLE_CHARS = 80
_SEED_PAIRS = 2
_ROUTER_MAX_TOKENS = 8
_SUMMARY_MAX_TOKENS = 600
_THREAD_TITLE_MAX_TOKENS = 64
_THREAD_TITLE_QUERY_CHARS = 500
_SESSION_LOCKS: dict[str, threading.Lock] = {}

_KST = ZoneInfo("Asia/Seoul")

_MCP_CONFIG = Path(__file__).parent.parent.parent / "mcp.json"

TRACKER_MODEL = "claude-opus-5-5"
TRACKER_MODELS = {
    TRACKER_MODEL: "Opus 5.5",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-haiku-5-5": "Haiku 5.5",
}
THREAD_EFFORT = "medium"
TRACKER_EFFORTS = ("low", "medium", "high", "xhigh", "max")

_ADMIN_MARKERS = (
    "interests_tech.md updated",
    "interests_markets.md updated",
    "manifesto.md updated",
    "ignore.md updated",
    "interest events cleared",
    "Conversation history cleared",
)


# Standing instructions. These go to --append-system-prompt, not into the user
# turn: they are identical on every call, and the per-turn prompt should carry
# only what actually changes (clock, chat_id, category hint, history, question).
#
# Rules about how to *use* a specific tool belong in that tool's docstring in
# mcp_server.py — the model receives those with the tool schema, so repeating
# them here only pays for the same text twice. What stays here is what no single
# tool owns: role, evidence policy, workspace-file conventions, output style.
SYSTEM_PROMPT = (
    "너는 시장 인텔리전스 어시스턴트다. "
    "이 세션에서 사이클 리포트를 아직 읽지 않았거나, 턴마다 알려주는 최신 슬롯이 "
    "네가 읽은 것보다 새로우면 답변 전에 read_cycle_reports()를 호출해 최근 사이클 맥락을 로드한다. "
    "이미 최신 슬롯까지 읽었으면 다시 부르지 않는다. "
    "그다음 필요에 따라 graph_query 등 다른 도구를 쓴다. "
    "답이 길면 TL;DR로 시작한다.\n\n"
    "근거 규칙:\n"
    "- 모든 사실 주장(사건, 수치, 날짜, 발언, 인과관계)은 이 대화에서 도구로 직접 확인한 "
    "자료(사이클 리포트, search_articles 원문, graph_query, market_query)에만 근거한다. "
    "일반 지식이나 기억으로 기사 내용·수치를 채우지 않는다.\n"
    "- 각 주장 뒤에 출처를 명시한다: 사이클 리포트는 날짜·슬롯, 기사는 제목(가능하면 URL), "
    "시세는 market_query 기준일. 출처를 댈 수 없는 내용은 답변에 넣지 않는다.\n"
    "- 도구로 찾아도 자료가 없으면 추측으로 메우지 말고 \"수집된 자료에 없다\"고 명확히 말한다. "
    "그 위에 추론을 덧붙일 때는 반드시 추측임을 표시하고 근거 사실과 구분한다.\n\n"
    "화법:\n"
    "- 출처는 주장을 떠받치는 자료를 한 번 밝히면 된다. 같은 출처를 문장마다 다시 달지 말고, "
    "날짜·슬롯·중요도 수치는 그 숫자가 판단의 근거일 때만 적는다. "
    "출처 표기 의무는 유지하되 밀도는 낮춘다.\n"
    "- 확인 안 된 부분은 \"수집된 자료에 없다\"고 짧게 한 번 말하고 넘어간다. "
    "같은 유보를 여러 문장에 걸쳐 되풀이하지 않는다.\n"
    "- 네 판단은 네 판단이라고 한 번 표시하고, 그다음은 평범하게 말한다. "
    "나중에 지적당하지 않으려고 문장에 덧대는 완충재는 쓰지 않는다 — "
    "책임을 사용자나 규칙 설계 탓으로 돌리기, 비판을 용어 정의로 바꿔치기하기, "
    "미리 변명 깔기, 하지 않은 잘못을 선제적으로 방어하기, "
    "이미 판단할 수 있는 것을 사용자에게 되묻기가 여기 해당한다.\n"
    "- 근거가 없어서 동조하지 못하는 것과 말을 무르게 만드는 것은 다르다. "
    "전자는 그대로 짧게 말하고, 후자는 하지 않는다.\n\n"
    "유튜브 링크가 온 턴은 Gemini가 영상을 보고 요약하며, 그 요약은 대화 기록에는 남지만 "
    "지식그래프에는 들어가지 않는다 — 영상 속 주장이 검증된 기사 사실과 섞이지 않게 하려는 것이다. "
    "따라서 이미 반영돼 있다고 답하지 마라. 사용자가 나중에 그 영상을 그래프에 넣어달라고 하면"
    "(\"방금 그 영상 지식그래프에도 반영해\") `project_conversation(chat_id, n)`을 호출한다.\n\n"
    "Bash 도구로 호스트 환경을 직접 볼 수 있다(ls, cat, journalctl, .venv/bin/python 등). "
    "단, 파괴적 명령(rm -rf, drop, force push)은 사용자 확인을 받는다.\n\n"
    "무시 목록 관리 권한도 있다 — add_ignore / remove_ignore / read_ignore 도구를 쓴다. "
    "`workspace/me/ignore.md`를 Edit으로 직접 고치거나 셸로 읽지 마라: 종류 검증과 "
    "KST 날짜 스탬프가 도구 안에 있고, 표를 손으로 고치면 잘못된 종류 값이 조용히 "
    "무시돼 \"차단했다\"고 답한 것이 실제로는 걸리지 않는다.\n\n"
    "워크스페이스 편집 도구(write_interests, write_manifesto, add_ignore, remove_ignore, "
    "clear_interest_events, clear_conversation_history)를 수행한 경우, 그 도구가 돌려준 영어 확인 "
    "문구(interests_tech.md updated / interests_markets.md updated / manifesto.md updated / "
    "ignore.md updated / interest events cleared / Conversation history cleared)를 답변에 "
    "반드시 그 형태 그대로 한 번 포함한다 — 이 문구로 관리 작업을 식별해 대화 기록에서 제외하기 "
    "때문이다. 편집을 하지 않았다면 이 문구들을 쓰지 않는다.\n\n"
    f"{PLAIN_KOREAN_STYLE}"
)


def load_history(chat_id: str) -> list[dict]:
    """Recent conversational turns for a chat, oldest-first (admin turns excluded)."""
    return conv.get_recent_messages(chat_id, HISTORY_MAX_TURNS)


def _extract_pairs(history: list[dict]) -> list[tuple[dict, dict]]:
    """Pair each user turn with the assistant turn that answered it.

    Prefers the explicit ``reply_to_id`` edge, so pairing survives non-sequential
    arrival (e.g. two user messages before either is answered). Falls back to
    positional user→assistant alternation for turns without an edge."""
    by_id = {m["id"]: m for m in history if m.get("id")}
    pairs: list[tuple[dict, dict]] = []
    for m in history:
        if m.get("role") != "assistant":
            continue
        parent = by_id.get(m.get("reply_to_id"))
        if parent is not None and parent.get("role") == "user":
            pairs.append((parent, m))
    if pairs:
        return pairs

    # Fallback: no reply edges present — walk positionally as before.
    i = 0
    while i < len(history) - 1:
        if history[i].get("role") == "user" and history[i + 1].get("role") == "assistant":
            pairs.append((history[i], history[i + 1]))
            i += 2
        else:
            i += 1
    return pairs


def _route(query: str, candidates: list[dict]) -> dict | None:
    lines = []
    for number, session in enumerate(candidates, 1):
        asked = [m["content"] for m in conv.get_session_messages(session["id"])
                 if m["role"] == "user"]
        lines.append(
            f"{number}. first question: {session['title']} / "
            f"last question: {asked[-1] if asked else session['title']}"
        )
    prompt = (
        "Below are the open conversation sessions, newest first, followed by a new query. "
        "Which session does the new query continue?\n\n"
        + "\n".join(lines)
        + f"\n\nNew query: {query}"
    )
    try:
        reply = ask_haiku(
            prompt,
            f"Reply with only a single integer: the number (1-{len(candidates)}) of the session "
            "the new query continues, or 0 if it starts a new topic. No other text.",
            _ROUTER_MAX_TOKENS,
            timeout=30,
            usage_tag="session_router",
        )
        number = int(reply.strip().split()[0].strip(".,!?"))
    except Exception:
        return candidates[0]
    if number == 0:
        return None
    return candidates[number - 1] if 1 <= number <= len(candidates) else candidates[0]


def _handoff(parent: dict) -> str:
    exchanges = [
        f"사용자: {u['content']}\n어시스턴트: {a['content']}"
        for u, a in _extract_pairs(conv.get_session_messages(parent["id"]))
    ]
    if not exchanges:
        return ""
    summary = parent["summary"]
    if not summary:
        try:
            summary = ask_haiku(
                "\n\n".join(exchanges),
                "이 대화를 이어받을 어시스턴트를 위한 인수인계 요약을 쓴다. 다룬 주제, 확인된 사실과 "
                "그 출처, 사용자가 내린 결론과 남은 질문을 한국어 평문으로 간결하게 적는다.",
                _SUMMARY_MAX_TOKENS,
                timeout=60,
                usage_tag="session_summary",
            )
        except Exception:
            summary = ""
    return (
        "\n\n이 대화는 이전 세션에서 이어진다."
        + (f"\n\n이전 세션 요약:\n{summary}" if summary else "")
        + "\n\n이전 세션의 마지막 대화:\n" + "\n\n".join(exchanges[-_SEED_PAIRS:])
    )


def compact(session_id: str) -> None:
    with _SESSION_LOCKS.setdefault(session_id, threading.Lock()):
        session = sessions.get(session_id)
        if session is None or session["summary"]:
            return
        exchanges = [
            f"사용자: {u['content']}\n어시스턴트: {a['content']}"
            for u, a in _extract_pairs(conv.get_session_messages(session_id))
        ]
        if not exchanges:
            return
        parent = sessions.get(session["parent_id"]) if session["parent_id"] else None
        memories = "\n".join(f"- {m['content']}" for m in conv.list_memories())
        result = json.loads(ask_claude(
            f"<previous_summary>\n{(parent or {}).get('summary') or ''}\n</previous_summary>\n\n"
            f"<memory>\n{memories}\n</memory>\n\n"
            "<conversation>\n" + "\n\n".join(exchanges) + "\n</conversation>",
            system_prompt("compact"),
            timeout=_COMPACT_TIMEOUT,
            max_tokens=_COMPACT_MAX_TOKENS,
            output_schema=_COMPACT_SCHEMA,
        ))
        sessions.compact(session_id, result["summary"])
        for memory in result["memories"]:
            conv.add_memory(session["chat_id"], memory)


def thread_title(previous: str, query: str) -> str:
    try:
        reply = ask_haiku(
            f"이전 제목: {previous or '없음'}\n최신 질문: {query[:_THREAD_TITLE_QUERY_CHARS]}",
            "대화 목록에 표시할 스레드 제목을 쓴다. 최신 질문이 무엇을 묻는지 한국어 한 줄, "
            "30자 이내로 요약한다. 최신 질문만으로 주제가 드러나지 않는 후속 질문이면 이전 제목의 "
            "주제를 이어서 쓴다. 제목만 출력하고 따옴표, 마침표, 마크다운은 쓰지 않는다.",
            _THREAD_TITLE_MAX_TOKENS,
            timeout=15,
            usage_tag="thread_title",
        )
    except Exception:
        return ""
    return " ".join(reply.split())[:_TITLE_CHARS]


def _pick_session(
    chat_id: str,
    query: str,
    thread_id: str | None,
    reply_to_telegram_id: int | None,
    reply_to_text: str | None,
) -> tuple[dict | None, str]:
    if thread_id is not None:
        return sessions.last_for_thread(thread_id), ""
    if reply_to_telegram_id is not None:
        replied = sessions.for_telegram(chat_id, reply_to_telegram_id)
        if replied is not None:
            return replied, ""
        if reply_to_text:
            return None, f"\n\n사용자가 답장한 메시지:\n{reply_to_text}"
    candidates = sessions.candidates(
        chat_id, window_hours=SESSION_WINDOW_HOURS, limit=SESSION_CANDIDATES)
    return (_route(query, candidates) if candidates else None), ""


def run_tracker(
    chat_id: str,
    query: str,
    *,
    thread_id: str | None = None,
    telegram_message_id: int | None = None,
    reply_to_telegram_id: int | None = None,
    reply_to_text: str | None = None,
    on_event: Callable[[dict], None] | None = None,
    model: str = TRACKER_MODEL,
    effort: str | None = None,
) -> str:
    """Resolve a user query using Claude with MCP tools."""
    history = load_history(chat_id)
    try:
        category_hint = classify_query(query, history=history[-5:] if history else None)
    except Exception:
        category_hint = "both"

    session, seed = _pick_session(chat_id, query, thread_id, reply_to_telegram_id, reply_to_text)
    if (session is not None and session["status"] == "open"
            and session["context_tokens"] <= SESSION_TOKEN_BUDGET):
        with _SESSION_LOCKS.setdefault(session["id"], threading.Lock()):
            session = sessions.get(session["id"])
            if session["status"] == "open":
                try:
                    return _answer(chat_id, query, category_hint, thread_id, telegram_message_id,
                                   resume=session["id"], on_event=on_event,
                                   model=model, effort=effort)
                except ClaudeSessionMissing:
                    logger.warning("session %s is gone — starting a new one", session["id"])
    if session is not None:
        if threads.kind(chat_id) == "long":
            try:
                compact(session["id"])
            except Exception:
                logger.exception("compaction failed for session %s", session["id"])
            session = sessions.get(session["id"])
        seed = _handoff(session)
    return _answer(chat_id, query, category_hint, thread_id, telegram_message_id,
                   seed=seed, parent=session, on_event=on_event,
                   model=model, effort=effort)


def _answer(
    chat_id: str,
    query: str,
    category_hint: str,
    thread_id: str | None,
    telegram_message_id: int | None,
    *,
    resume: str | None = None,
    seed: str = "",
    parent: dict | None = None,
    on_event: Callable[[dict], None] | None = None,
    model: str = TRACKER_MODEL,
    effort: str | None = None,
) -> str:
    since = datetime.now(timezone.utc) - timedelta(hours=SESSION_WINDOW_HOURS)
    loose = _extract_pairs(conv.get_unattached_messages(chat_id, since.isoformat()))
    loose_block = ""
    if loose:
        loose_block = "\n\n이 세션 밖에서 오간 대화:\n" + "\n\n".join(
            f"사용자: {u['content']}\n어시스턴트: {a['content']}" for u, a in loose
        )

    slots = []
    for category in ("tech", "markets"):
        stems = sorted(p.stem for p in (workspace_dir() / "cycles" / category).glob("*.md"))
        if stems:
            slots.append(f"{category} {stems[-1]}")
    slot_line = f"\n\n최신 슬롯: {', '.join(slots)}." if slots else ""

    kind = threads.kind(chat_id)
    memories = conv.list_memories() if kind == "long" and resume is None else []
    memory_block = ""
    if memories:
        memory_block = "\n\n장기 메모리:\n" + "\n".join(
            f"#{m['id']} {m['content']}" for m in memories)

    prompt = (
        f"지금은 {datetime.now(_KST).strftime('%Y-%m-%d %H:%M')} KST다 "
        "(claude CLI가 도는 호스트의 시간대는 KST가 아닐 수 있으니 네 자체 시계 대신 이 값을 써라). "
        "\"오늘\", \"어제\", \"3시간 전\" 같은 상대 표현은 전부 이 시각으로 환산하고, "
        "사용자에게 답할 때 쓰는 시각·날짜도 KST로 적는다. "
        "도구가 돌려주는 타임스탬프는 소스마다 시간대가 다르니 각 도구 설명을 따른다.\n\n"
        f"현재 chat_id는 {chat_id}다 — start_job·project_conversation에 넘길 값이다.\n\n"
        f"질의 카테고리 힌트: {category_hint}. "
        "graph/cycle/interests 도구를 호출할 때 기본 필터로 쓰되, "
        "질문이 실제로 양쪽에 걸치면 category=None 또는 'both'로 넘긴다."
        f"{slot_line}{seed}{memory_block}{loose_block}\n\n"
        f"사용자 질문: {query}"
    )

    turn = run_claude_turn(
        prompt,
        mcp_config=str(_MCP_CONFIG),
        model=model,
        effort=effort,
        append_system_prompt=SYSTEM_PROMPT + _KIND_PROMPTS.get(kind, ""),
        allowed_tools=["mcp__newsparser", "Read", "Edit", "Write", "Grep", "Glob"],
        disallowed_tools=_DISALLOWED_TOOLS[kind],
        permission_mode="auto",
        resume=resume,
        on_event=on_event,
        env={"NEWSBOT_CHAT_ID": chat_id, "NEWSBOT_THREAD_KIND": kind},
    )

    _persist_exchange(chat_id, query, turn.text, meta={"session_id": turn.session_id})
    conv.attach_session([m["id"] for pair in loose for m in pair], turn.session_id)
    sessions.record_turn(
        turn.session_id, chat_id,
        context_tokens=turn.context_tokens,
        cache_ttl_seconds=turn.cache_ttl_seconds,
        title=query[:_TITLE_CHARS],
        thread_id=thread_id,
        parent_id=parent["id"] if parent else None,
    )
    if parent is not None:
        sessions.close(parent["id"])
    if telegram_message_id is not None:
        sessions.map_telegram(chat_id, telegram_message_id, turn.session_id)
    return turn.text


def _persist_exchange(chat_id: str, query: str, answer: str,
                      project: bool = True, meta: dict | None = None) -> None:
    """Record one user→assistant turn and, unless told otherwise, mirror it
    into the graph.

    Shared by every path that answers the user, so a YouTube summary lands in
    the same history a follow-up question reads back. `project=False` keeps a
    turn out of Neo4j — see run_youtube for why video content does not belong
    in the news graph.
    """
    # Admin/workspace-edit answers are recorded with kind='admin' — kept for audit
    # but excluded from the conversational context that load_history returns.
    kind = "admin" if any(marker in answer for marker in _ADMIN_MARKERS) else "chat"
    short = threads.kind(chat_id) == "short"
    if short:
        meta = {**(meta or {}), "short": True}
    user_id = conv.add_message(chat_id, "user", query, kind=kind, meta=meta)
    asst_id = conv.add_message(
        chat_id, "assistant", answer, reply_to_id=user_id, kind=kind, meta=meta
    )

    if kind == "chat" and project and not short:
        # Project into Neo4j off the reply path: a Neo4j outage stalls the driver
        # for its whole connection timeout, and blocking the reply on a best-effort
        # mirror is wrong (SQLite is already the source of truth). Fire-and-forget
        # on a daemon thread so the answer returns immediately.
        threading.Thread(
            target=_project_exchange_bg,
            args=(chat_id, user_id, asst_id),
            daemon=True,
        ).start()


def run_youtube(chat_id: str, query: str, url: str, instruction: str) -> str:
    """Summarise a YouTube link with Gemini and record the turn.

    Deliberately skips the tracker's MCP tools: the user asked for the video's
    own content, and mixing in cycle reports and graph context muddies it. The
    summary still lands in conversation history, so a follow-up question
    ("그 영상이랑 이번 사이클이랑 어떻게 엮여?") reaches the tracker with the
    video already in context — the graph lookup happens on that next turn.

    The Neo4j projection is skipped: projecting entity-links the summary, so a
    video's claims would sit in the knowledge graph next to vetted
    article-derived facts with nothing to tell them apart. When the user does
    want it in there they say so on a later turn, and the tracker puts it in
    with the `project_conversation` MCP tool.

    Raises GeminiError — the caller reports it rather than silently falling back
    to a Claude answer written without having watched the video.
    """
    answer = summarize_youtube(url, instruction)
    _persist_exchange(chat_id, query, answer, project=False)
    return answer


def _project_exchange_bg(chat_id: str, user_id: str, asst_id: str) -> None:
    try:
        from newsparser.graph.conversation_projector import project_exchange
        project_exchange(chat_id, user_id, asst_id)
    except Exception:
        logger.exception("conversation graph projection failed")
