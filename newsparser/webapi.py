import asyncio
import itertools
import json
import logging
import os
import re
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import uvicorn
from dotenv import load_dotenv
from neo4j.exceptions import DriverError, Neo4jError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from newsparser.bot import tracker
from newsparser.bots.core import jobs
from newsparser.claude import runner
from newsparser.claude.runner import ClaudeKilled
from newsparser.gemini import find_youtube_url
from newsparser.graph.conversation_projector import delete_chat, delete_messages
from newsparser.graph.traversal import get_ego_graph, get_influence_chain, get_overview
from newsparser.market import store as market_store
from newsparser.market.fetcher import TICKERS
from newsparser.paths import workspace_dir
from newsparser.scheduler.reports import strip_graph_block
from newsparser.store import conversations as conv
from newsparser.store import sessions
from newsparser.store import sqlite as article_store
from newsparser.store import threads

logger = logging.getLogger(__name__)

TELEGRAM_THREAD = "telegram"
REPORT_CATEGORIES = ("tech", "markets", "weekly")
DEFAULT_ORIGINS = "http://tauri.localhost,tauri://localhost,http://localhost:5173"
PING_SECONDS = 15
COMPACT_POLL_SECONDS = 300
SHUTDOWN_GRACE_SECONDS = 5
_TITLE_CHARS = 80
_ARTICLE_PREVIEW = 600
_MCP_PREFIX = "mcp__newsparser__"
_SLOT = re.compile(r"^\d{4}-\d{2}-\d{2}(-\d{2})?$")
_SLOT_IN_TEXT = re.compile(r"\b(\d{4}-\d{2}-\d{2})[- ](\d{2})\b(?!:)")
_URL_IN_TEXT = re.compile(r"https?://[A-Za-z0-9\-._~:/?#@!$&*+,;=%]+")
_RUN_TAGS = itertools.count(1)


@dataclass
class _Run:
    tag: int
    cancelled: bool = False
    task: asyncio.Task | None = None


_RUNS: dict[str, _Run] = {}
_COMPACTING: set[str] = set()


class _OriginGuard:
    def __init__(self, app, origins: set[str]):
        self.app = app
        self.origins = origins

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            origin = dict(scope["headers"]).get(b"origin")
            if origin is not None and origin.decode("latin-1") not in self.origins:
                await JSONResponse({"error": "origin not allowed"}, 403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def _json_body(request: Request) -> dict:
    raw = await request.body()
    if not raw.strip():
        return {}
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    return body


def _clamp(value: str | None, default: int, upper: int) -> int:
    return max(1, min(int(value) if value else default, upper))


def health(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def list_threads(request: Request) -> JSONResponse:
    items = [
        {"id": t["id"], "title": t["title"], "source": "app", "starred": bool(t["starred"]),
         "last_message_at": t["last_message_at"] or t["created_at"],
         "context_tokens": t["context_tokens"], "cache_expires_at": t["cache_expires_at"]}
        for t in threads.list_all()
    ]
    telegram_chat = os.environ.get("ALLOWED_CHAT_ID")
    if telegram_chat:
        items.append({"id": TELEGRAM_THREAD, "title": "Telegram", "source": "telegram",
                      "starred": False,
                      "last_message_at": threads.last_message_at(telegram_chat)})
    items.sort(key=lambda t: t["last_message_at"] or "", reverse=True)
    items.sort(key=lambda t: 0 if t["starred"] else 1 if t["source"] == "telegram" else 2)
    return JSONResponse(items)


async def create_thread(request: Request) -> JSONResponse:
    body = await _json_body(request)
    thread = threads.create(str(body.get("title") or "")[:_TITLE_CHARS])
    return JSONResponse({"id": thread["id"]}, 201)


async def rename_thread(request: Request) -> JSONResponse:
    thread_id = request.path_params["thread_id"]
    if thread_id == TELEGRAM_THREAD:
        return JSONResponse({"error": "the Telegram thread is read-only"}, 403)
    body = await _json_body(request)
    title = str(body.get("title") or "").strip()[:_TITLE_CHARS]
    starred = body.get("starred")
    if not title and not isinstance(starred, bool):
        return JSONResponse({"error": "title or starred is required"}, 400)
    if threads.get(thread_id) is None:
        return JSONResponse({"error": "thread not found"}, 404)
    if isinstance(starred, bool):
        if thread_id in _RUNS or thread_id in _COMPACTING:
            return JSONResponse({"error": "the thread is busy"}, 409)
        if not threads.star(thread_id, starred):
            return JSONResponse({"error": "another thread is already starred"}, 409)
    if title:
        threads.rename(thread_id, title)
    thread = threads.get(thread_id)
    return JSONResponse({"id": thread_id, "title": thread["title"],
                         "starred": bool(thread["starred"])})


async def rewind_thread(request: Request) -> JSONResponse:
    thread_id = request.path_params["thread_id"]
    if thread_id == TELEGRAM_THREAD:
        return JSONResponse({"error": "the Telegram thread is read-only"}, 403)
    if threads.get(thread_id) is None:
        return JSONResponse({"error": "thread not found"}, 404)
    if thread_id in _RUNS or thread_id in _COMPACTING:
        return JSONResponse({"error": "the thread is busy"}, 409)
    chat_id = threads.chat_id_for(thread_id)
    target = conv.get_message(str((await _json_body(request)).get("message_id") or ""))
    if (target is None or target["chat_id"] != chat_id or target["role"] != "user"
            or not target["visible"]):
        return JSONResponse({"error": "message_id must be a user message of this thread"}, 400)
    removed = conv.rewind_chat(chat_id, target["id"])
    sessions.rewind(list({m["meta"]["session_id"] for m in removed
                          if isinstance(m["meta"], dict) and m["meta"].get("session_id")}))
    threading.Thread(target=delete_messages, args=([m["id"] for m in removed],),
                     daemon=True).start()
    return JSONResponse({"text": target["content"], "removed": len(removed)})


def answer_options(request: Request) -> JSONResponse:
    return JSONResponse({
        "models": [{"id": id, "label": label} for id, label in tracker.TRACKER_MODELS.items()],
        "efforts": list(tracker.TRACKER_EFFORTS),
        "default_model": tracker.TRACKER_MODEL,
        "default_effort": tracker.THREAD_EFFORT,
        "claude_code_version": runner.claude_version(),
    })


def list_memories(request: Request) -> JSONResponse:
    return JSONResponse([{"id": m["id"], "content": m["content"], "ts": m["ts"]}
                         for m in conv.list_memories()])


async def _compact_if_idle() -> None:
    thread = threads.starred()
    session = sessions.for_thread(thread["id"]) if thread else None
    if (session is None or thread["id"] in _RUNS
            or session["context_tokens"] < tracker.COMPACT_MIN_TOKENS):
        return
    last_used = datetime.fromisoformat(session["last_used_at"])
    if datetime.now(timezone.utc) < max(
            last_used + timedelta(seconds=tracker.COMPACT_IDLE_SECONDS),
            datetime.fromisoformat(session["cache_expires_at"] or session["last_used_at"])):
        return
    _COMPACTING.add(thread["id"])
    try:
        await asyncio.to_thread(tracker.compact, session["id"])
    finally:
        _COMPACTING.discard(thread["id"])


async def _compact_idle() -> None:
    while True:
        await asyncio.sleep(COMPACT_POLL_SECONDS)
        try:
            await _compact_if_idle()
        except Exception:
            logger.exception("idle compaction failed")


@asynccontextmanager
async def _lifespan(app: Starlette):
    task = asyncio.create_task(_compact_idle())
    yield
    task.cancel()


def delete_thread(request: Request) -> JSONResponse:
    thread_id = request.path_params["thread_id"]
    if thread_id == TELEGRAM_THREAD:
        return JSONResponse({"error": "the Telegram thread is read-only"}, 403)
    if threads.get(thread_id) is None:
        return JSONResponse({"error": "thread not found"}, 404)
    if thread_id in _RUNS:
        return JSONResponse({"error": "an answer is in flight for this thread"}, 409)
    chat_id = threads.chat_id_for(thread_id)
    threads.delete(thread_id)
    conv.clear_chat(chat_id)
    sessions.close_chat(chat_id)
    threading.Thread(target=delete_chat, args=(chat_id,), daemon=True).start()
    return JSONResponse({})


def get_messages(request: Request) -> JSONResponse:
    thread_id = request.path_params["thread_id"]
    if thread_id == TELEGRAM_THREAD:
        chat_id = os.environ.get("ALLOWED_CHAT_ID")
    else:
        chat_id = threads.chat_id_for(thread_id) if threads.get(thread_id) else None
    if not chat_id:
        return JSONResponse({"error": "thread not found"}, 404)
    n = _clamp(request.query_params.get("n"), 500, 5000)
    rows = conv.get_recent_messages(chat_id, n, kinds=None)
    metas = [r["meta"] if isinstance(r["meta"], dict) else {} for r in rows]
    messages = [
        {"id": r["id"], "role": r["role"], "content": r["content"], "ts": r["ts"],
         "kind": r["kind"], "refs": meta.get("refs", []), "tools": meta.get("tools", [])}
        for r, meta in zip(rows, metas)
    ]
    if thread_id == TELEGRAM_THREAD:
        messages += [
            {"id": f"alert-{a['id']}", "role": "assistant", "content": a["message"],
             "ts": a["sent_at"], "kind": a["kind"], "tools": [],
             "refs": [{"type": "article", "url": url} for url in a["urls"]]}
            for a in article_store.recent_alerts(n)
        ] + [
            {"id": f"pulse-{p['instrument']}-{p['ts']}", "role": "assistant",
             "content": p["message"], "ts": p["created_at"], "kind": "pulse", "tools": [],
             "refs": [{"type": "article", "url": url}
                      for url in article_store.article_urls(
                          [g for g in (p["guids"] or "").split("\n") if g])]}
            for p in market_store.recent_pulses(n)
        ]
        messages = sorted(messages, key=lambda m: m["ts"])[-n:]
    refs = _with_article_details([m["refs"] for m in messages])
    return JSONResponse([{**m, "refs": message_refs} for m, message_refs in zip(messages, refs)])


async def post_message(request: Request):
    thread_id = request.path_params["thread_id"]
    if thread_id == TELEGRAM_THREAD:
        return JSONResponse({"error": "the Telegram thread is read-only"}, 403)
    thread = threads.get(thread_id)
    if thread is None:
        return JSONResponse({"error": "thread not found"}, 404)
    body = await _json_body(request)
    text = str(body.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "text is required"}, 400)
    model = body.get("model") or tracker.TRACKER_MODEL
    effort = body.get("effort") or tracker.THREAD_EFFORT
    if model not in list(tracker.TRACKER_MODELS):
        return JSONResponse({"error": f"model must be one of {list(tracker.TRACKER_MODELS)}"}, 400)
    if effort not in tracker.TRACKER_EFFORTS:
        return JSONResponse({"error": f"effort must be one of {list(tracker.TRACKER_EFFORTS)}"}, 400)
    if thread_id in _RUNS:
        return JSONResponse({"error": "an answer is already in flight for this thread"}, 409)

    threads.title_if_empty(thread_id, text[:_TITLE_CHARS])
    run = _RUNS[thread_id] = _Run(next(_RUN_TAGS))
    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def emit(event: str, data: dict) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, (event, data))

    run.task = asyncio.create_task(_answer(thread, text, run, emit, model, effort))
    return StreamingResponse(
        _sse(queue), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _sse(queue: asyncio.Queue):
    while True:
        try:
            event, data = await asyncio.wait_for(queue.get(), PING_SECONDS)
        except asyncio.TimeoutError:
            yield ": ping\n\n"
            continue
        yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        if event in ("final", "error"):
            return


def _run_tagged(tag: int, fn, *args, **kwargs):
    runner.CURRENT_JOB.set(tag)
    return fn(*args, **kwargs)


async def _answer(thread: dict, text: str, run: _Run, emit, model: str, effort: str) -> None:
    thread_id = thread["id"]
    chat_id = threads.chat_id_for(thread_id)
    title = None if thread["renamed"] or thread["starred"] else asyncio.create_task(
        asyncio.to_thread(tracker.thread_title, thread["title"], text))
    tool_calls: list[tuple[str, dict]] = []
    tool_log: list[dict] = []
    said: list[str] = []

    def on_event(event: dict) -> None:
        if run.cancelled:
            runner.kill_job(run.tag)
            return
        if event.get("type") == "stream_event" and event.get("parent_tool_use_id") is None:
            raw = event.get("event") or {}
            delta = raw.get("delta") or {}
            if raw.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                said.append(delta.get("text", ""))
                emit("delta", {"text": delta.get("text", "")})
        elif event.get("type") == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = str(block.get("name", "")).removeprefix(_MCP_PREFIX)
                    args = block.get("input") or {}
                    summary = json.dumps(args, ensure_ascii=False)[:200]
                    tool_calls.append((name, args))
                    tool_log.append({"name": name, "summary": summary,
                                     "prompt": "".join(said).strip()})
                    said.clear()
                    emit("tool", {"name": name, "summary": summary})

    try:
        link = find_youtube_url(text)
        if link is not None:
            await asyncio.to_thread(tracker.run_youtube, chat_id, text, *link)
        else:
            await asyncio.to_thread(_run_tagged, run.tag, tracker.run_tracker, chat_id, text,
                                    thread_id=thread_id, on_event=on_event,
                                    model=model, effort=effort)
        stored = conv.get_recent_messages(chat_id, 1, kinds=None)[-1]
        refs = _refs(stored["content"], tool_calls)
        conv.set_meta(stored["id"], "refs", refs)
        conv.set_meta(stored["id"], "tools", tool_log)
        new_title = await title if title else ""
        if new_title:
            threads.auto_title(thread_id, new_title)
        emit("final", {"message_id": stored["id"], "text": stored["content"],
                       "refs": _with_article_details([refs])[0]})
    except ClaudeKilled:
        emit("error", {"message": "cancelled"})
    except Exception as exc:
        logger.exception("answer failed for thread %s", thread_id)
        emit("error", {"message": str(exc)[:500]})
    finally:
        _RUNS.pop(thread_id, None)
        runner.consume_job_denials(run.tag)


def _refs(text: str, tool_calls: list[tuple[str, dict]]) -> list[dict]:
    refs: list[dict] = []
    for name, args in tool_calls:
        if name == "graph_query" and args.get("entity"):
            refs.append({"type": "entity", "name": args["entity"]})
        elif name == "market_query" and args.get("instruments"):
            refs.append({"type": "market", "instruments": args["instruments"],
                         "start": args.get("start"), "end": args.get("end"),
                         "freq": args.get("freq", "1d")})
    cycles = workspace_dir() / "cycles"
    for day, hour in _SLOT_IN_TEXT.findall(text):
        for category in ("tech", "markets"):
            if (cycles / category / f"{day}-{hour}.md").exists():
                refs.append({"type": "report", "category": category, "slot": f"{day}-{hour}"})
    for url in _URL_IN_TEXT.findall(text):
        refs.append({"type": "article", "url": url.rstrip(".,;:!?")})
    unique = {json.dumps(ref, sort_keys=True, ensure_ascii=False): ref for ref in refs}
    return list(unique.values())


def _with_article_details(refs_per_message: list[list[dict]]) -> list[list[dict]]:
    found = article_store.articles_by_url(
        [ref["url"] for refs in refs_per_message for ref in refs if ref.get("type") == "article"])
    details = {url: {"title": row["title"], "source": row["source"],
                     "published": row.get("published") or row["fetched_at"]}
               for url, row in found.items()}
    return [[{**ref, **details[ref["url"]]} if ref.get("type") == "article" and ref["url"] in details
             else ref for ref in refs] for refs in refs_per_message]


async def cancel_answer(request: Request) -> JSONResponse:
    run = _RUNS.get(request.path_params["thread_id"])
    if run is None:
        return JSONResponse({"error": "no answer in flight"}, 404)
    run.cancelled = True
    runner.kill_job(run.tag)
    return JSONResponse({"cancelled": True}, 202)


def list_reports(request: Request) -> JSONResponse:
    category = request.query_params.get("category") or None
    if category is not None and category not in REPORT_CATEGORIES:
        return JSONResponse({"error": f"category must be one of {list(REPORT_CATEGORIES)}"}, 400)
    found = sorted(
        ((path.stem, c) for c in ([category] if category else REPORT_CATEGORIES)
         for path in (workspace_dir() / "cycles" / c).glob("*.md")),
        reverse=True,
    )
    n = _clamp(request.query_params.get("n"), 20, 500)
    return JSONResponse([{"category": c, "slot": slot} for slot, c in found[:n]])


def get_report(request: Request) -> JSONResponse:
    category, slot = request.path_params["category"], request.path_params["slot"]
    if category not in REPORT_CATEGORIES or not _SLOT.match(slot):
        return JSONResponse({"error": "report not found"}, 404)
    path = workspace_dir() / "cycles" / category / f"{slot}.md"
    if not path.exists():
        return JSONResponse({"error": "report not found"}, 404)
    return JSONResponse({"category": category, "slot": slot,
                         "content": strip_graph_block(path.read_text(encoding="utf-8"))})


def graph_entity(request: Request) -> JSONResponse:
    name = request.path_params["name"]
    category = request.query_params.get("category")
    category = None if category in (None, "", "both") else category
    days = _clamp(request.query_params.get("days"), 7, 365)
    try:
        ego = get_ego_graph(name, days, category=category)
        chains = get_influence_chain(name, category=category)
    except (DriverError, Neo4jError) as exc:
        return JSONResponse({"error": f"graph unavailable: {exc}"}, 503)
    return JSONResponse({**ego, "chains": chains})


def graph_overview(request: Request) -> JSONResponse:
    category = request.query_params.get("category")
    category = None if category in (None, "", "both") else category
    try:
        overview = get_overview(_clamp(request.query_params.get("days"), 7, 365), category=category)
    except (DriverError, Neo4jError) as exc:
        return JSONResponse({"error": f"graph unavailable: {exc}"}, 503)
    return JSONResponse(overview)


def market(request: Request) -> JSONResponse:
    params = request.query_params
    instruments = [i for i in params.get("instruments", "").split(",") if i]
    unknown = [i for i in instruments if i not in TICKERS]
    if not instruments or unknown:
        return JSONResponse({"error": f"instruments must be from {sorted(TICKERS)}"}, 400)
    start = date.fromisoformat(params.get("start", ""))
    end = date.fromisoformat(params.get("end", ""))
    freq = params.get("freq", "1d")
    if freq == "1d":
        rows = {i: market_store.get_daily(i, start, end) for i in instruments}
    elif freq in ("1h", "15m"):
        start_dt = datetime.combine(start, time.min, tzinfo=timezone.utc)
        end_dt = datetime.combine(end, time.max, tzinfo=timezone.utc)
        rows = {i: market_store.get_intraday(i, start_dt, end_dt, interval=freq)
                for i in instruments}
    else:
        return JSONResponse({"error": "freq must be 1d, 1h or 15m"}, 400)
    return JSONResponse(rows)


def search_articles(request: Request) -> JSONResponse:
    params = request.query_params
    q = params.get("q", "").strip()
    if not q:
        return JSONResponse({"error": "q is required"}, 400)
    category = params.get("category")
    rows = article_store.search_articles(
        q, category=None if category in (None, "", "both") else category,
        limit=_clamp(params.get("n"), 10, 50))
    return JSONResponse([
        {"guid": r["guid"], "title": r["title"], "url": r["url"], "source": r["source"],
         "category": r.get("category"), "published": r.get("published") or r["fetched_at"],
         "preview": (r.get("body") or "").strip()[:_ARTICLE_PREVIEW]}
        for r in rows
    ])


def list_jobs(request: Request) -> JSONResponse:
    return JSONResponse(jobs.read_state(workspace_dir()) or {"running": [], "recent": []})


async def start_job(request: Request) -> JSONResponse:
    bot = (await _json_body(request)).get("bot")
    if bot not in jobs.STARTABLE_BOTS:
        return JSONResponse({"error": f"bot must be one of {sorted(jobs.STARTABLE_BOTS)}"}, 400)
    workspace = workspace_dir()
    if any(j.get("bot") == bot for j in jobs.read_state(workspace).get("running", [])):
        return JSONResponse({"error": f"{bot} is already running"}, 409)
    jobs.enqueue_start(workspace, bot)
    return JSONResponse({"queued": bot}, 202)


def kill_job(request: Request) -> JSONResponse:
    job_id = request.path_params["job_id"]
    workspace = workspace_dir()
    if not any(j.get("id") == job_id for j in jobs.read_state(workspace).get("running", [])):
        return JSONResponse({"error": "no running job with that id"}, 404)
    jobs.enqueue_kill(workspace, job_id)
    return JSONResponse({"kill_requested": job_id}, 202)


async def _bad_request(request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse({"error": str(exc)}, 400)


ROUTES = [
    Route("/health", health),
    Route("/threads", list_threads, methods=["GET"]),
    Route("/threads", create_thread, methods=["POST"]),
    Route("/threads/{thread_id}", rename_thread, methods=["PATCH"]),
    Route("/threads/{thread_id}", delete_thread, methods=["DELETE"]),
    Route("/threads/{thread_id}/messages", get_messages, methods=["GET"]),
    Route("/threads/{thread_id}/messages", post_message, methods=["POST"]),
    Route("/threads/{thread_id}/cancel", cancel_answer, methods=["POST"]),
    Route("/threads/{thread_id}/rewind", rewind_thread, methods=["POST"]),
    Route("/answer-options", answer_options),
    Route("/memories", list_memories),
    Route("/reports", list_reports),
    Route("/reports/{category}/{slot}", get_report),
    Route("/graph/overview", graph_overview),
    Route("/graph/entity/{name:path}", graph_entity),
    Route("/market", market),
    Route("/articles/search", search_articles),
    Route("/jobs", list_jobs, methods=["GET"]),
    Route("/jobs", start_job, methods=["POST"]),
    Route("/jobs/{job_id:int}", kill_job, methods=["DELETE"]),
]


def create_app() -> Starlette:
    origins = {o.strip() for o in os.environ.get("NEWSBOT_API_ORIGINS", DEFAULT_ORIGINS).split(",")
               if o.strip()}
    return Starlette(
        routes=ROUTES,
        middleware=[
            Middleware(CORSMiddleware, allow_origins=sorted(origins),
                       allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["Content-Type"]),
            Middleware(_OriginGuard, origins=origins),
        ],
        exception_handlers={ValueError: _bad_request},
        lifespan=_lifespan,
    )


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from newsparser.claude.api import check_credentials
    check_credentials()
    article_store.init_db()
    conv.init_conv_db()
    market_store.init_market_db()
    uvicorn.run(create_app(),
                host=os.environ.get("NEWSBOT_API_HOST", "127.0.0.1"),
                port=int(os.environ.get("NEWSBOT_API_PORT", "8765")),
                timeout_graceful_shutdown=SHUTDOWN_GRACE_SECONDS)


if __name__ == "__main__":
    main()
