# Newsbot desktop client — spec for a separate project

Status: 2026-12-06. The server API is implemented in this repo (`newsparser/webapi.py`, unit `newsbot-api`). The desktop client is not started.

## Why

Telegram is a single linear chat. Long answers, cycle reports, graph context and market data all land in one stream, and there is no way to keep several lines of inquiry apart or to look at source material next to an answer. The desktop client is a dedicated three-pane view for PC use. Telegram stays as the phone interface and the push channel (digests, alerts).

## Scope split

| Project | Owns |
|---|---|
| newsbot (this repo) | Collection, scheduling, analysis, databases, Telegram, and the HTTP API the client talks to. Thread-to-Claude-session mapping lives here. |
| Desktop client (new repo) | The Tauri app only. No business logic, no direct database access. Everything goes through the API. |

Non-goals for the client: mobile, replacing Telegram, offline use, running Claude locally.

## Stack

- Tauri 2 (Rust shell, OS webview: WebView2 on Windows, WebKitGTK on Ubuntu).
- React + Vite + TypeScript for the UI.
- Build targets: Windows `.msi`, Ubuntu `.deb` / AppImage.
- The Rust side stays at the default template (window, optional tray). All data access is HTTP from the webview, so the UI can also run in a plain browser during development and could move to Electron without UI changes.
- WebKitGTK lags Chromium on some CSS and JS features. Test on Ubuntu early.

## Layout

```
┌ Threads / feed ─┬ Conversation ────────┬ Context ──────────────┐
│ app threads     │ question             │ reports the answer    │
│ telegram (r/o)  │ streamed answer      │   cited               │
│ cycle reports   │ tool calls collapsed │ entity graph          │
│ weekly / daily  │                      │ market chart, jobs    │
└─────────────────┴──────────────────────┴───────────────────────┘
```

- Left: thread list (app threads are writable, the Telegram chat is shown read-only), plus a report feed (cycle, weekly, market_daily).
- Center: the selected thread. Answers stream in; tool calls show as collapsed rows while the answer is being produced.
- Right: context for the selected message or report: cited reports and articles, the entity graph around a clicked entity, an OHLCV chart, running jobs.
- Answers are plain text with `•` bullets (the server's style rules forbid Markdown in user-facing output). Render as preformatted paragraphs, not Markdown.

## Server API the client expects

Base URL is configurable in the app: `{API_BASE_URL}`. The server is reachable only inside the existing Tailscale network, behind the existing Nginx Proxy Manager with TLS. No extra auth is planned.

All bodies are JSON. Errors are `{ "error": "..." }` with 400 (bad input), 403 (read-only thread or foreign origin), 404, 409 (conflict) or 503 (Neo4j down). Timestamps from conversation endpoints are UTC ISO-8601. `GET /health` returns `{ "ok": true }`.

### Threads

| Method | Path | Purpose |
|---|---|---|
| GET | `/threads` | List threads: the starred thread first, the Telegram chat second, the rest by latest activity. Fields: `id`, `title`, `source` (`app` / `telegram`), `starred`, `last_message_at`. App threads also carry `context_tokens` and `cache_expires_at` (UTC) of the Claude session behind them, both `null` before the first answer. |
| POST | `/threads` | Create an app thread. Optional body `{ "title": "..." }`; without one, the first question becomes the title. Returns 201 `{ "id": "..." }`. |
| PATCH | `/threads/{id}` | Rename and/or star an app thread. Body: `{ "title": "..." }` (cut to 80 chars) and/or `{ "starred": true \| false }`. Returns `{ "id", "title", "starred" }`. 400 with neither field. 409 when another thread is already starred (unstar it first) or while this thread is answering or compacting. |
| DELETE | `/threads/{id}` | Delete an app thread with its messages; its sessions are closed. Returns `{}`. 409 while an answer for this thread is in flight. |
| GET | `/threads/{id}/messages?n=` | Latest `n` messages (default 500), oldest first: `id`, `role`, `content`, `ts`, `kind`, `refs`, `tools`. |
| POST | `/threads/{id}/messages` | Send a question. Body: `{ "text": "...", "model": "...", "effort": "..." }`; `model` and `effort` are optional and apply to this answer only, defaulting to `default_model` and `default_effort` of `/answer-options`. Response is an SSE stream (below). 400 for a model or effort not listed there. 409 while an answer for this thread is in flight. |
| GET | `/answer-options` | What a question may be answered with: `{ "models": [{ "id", "label" }], "efforts": [...], "default_model", "default_effort", "claude_code_version" }`. `claude_code_version` is the server's `claude` CLI version, read on each request, or `null` when it cannot be read. |
| POST | `/threads/{id}/cancel` | Cancel the in-flight answer. 202, or 404 when nothing is running. |
| POST | `/threads/{id}/rewind` | Hide a question and everything after it (the rows stay in the database with `visible = 0`). Body: `{ "message_id": "<id of a user message>" }`. Returns `{ "text", "removed" }` — `text` is the dropped question, for putting back in the input box. The next question starts a new session seeded from what is left. 400 unless the id is a user message of this thread; 409 while the thread is answering or compacting. |
| GET | `/memories` | Long-term memory written by the starred thread and by compaction, oldest first: `id`, `content`, `ts`. Read-only. |

A thread is the client's only handle on a conversation. The server decides which Claude session backs it and may rotate sessions behind one thread. The client never sees or sends a Claude session id.

After every stored answer the server replaces the title with a one-line Haiku summary of the latest question, before `final` is sent. A thread renamed with `PATCH` keeps its name; auto-titling stops for it. The starred thread also keeps its title while it is starred.

The Telegram chat is one read-only thread with id `telegram` (posting to it returns 403). `kind` is `chat` for normal turns and `admin` for workspace edits; the client may hide `admin`.

The Telegram thread also carries the alerts the poller pushed to Telegram, in time order with the chat turns: `kind` `breaking`, `spike` or `pulse`, `role` `assistant`, `content` the text that was sent, `refs` the alert's articles. Their ids start with `alert-` or `pulse-`. Pulse alerts sent before this was added are not listed.

A message containing a YouTube link is summarised by Gemini, as in Telegram. That stream carries only `final` (or `error`), and it cannot be cancelled. `model` and `effort` are ignored for it.

### SSE events for an answer

| Event | Data | Meaning |
|---|---|---|
| `tool` | `{ "name": "...", "summary": "..." }` | A tool call started. `name` drops the `mcp__newsparser__` prefix; `summary` is the tool input as JSON, cut to 200 chars. |
| `delta` | `{ "text": "..." }` | Partial answer text. |
| `final` | `{ "message_id": "...", "text": "...", "refs": [...] }` | Complete answer, already stored. `refs` lists cited reports, articles and entities for the right pane. |
| `error` | `{ "message": "..." }` | The run failed, or `"cancelled"`. Nothing is stored. |

The stream ends after `final` or `error`. If the connection drops mid-answer, the client reloads `/threads/{id}/messages`; the answer is stored server-side either way.

Deltas include any text the model writes before a tool call. Clear the streamed text on each `tool` event, and replace it with `final.text`, which is authoritative. Lines starting with `:` are keep-alive pings (every 15s) and carry no data.

Answers in app threads store their tool calls, returned as `tools` by `GET /threads/{id}/messages`: in call order, each `{ "name", "summary", "prompt" }`, where `name` and `summary` match the `tool` event and `prompt` is the text the model wrote since the previous call. Other messages carry `[]`.

`refs` items, also stored on the assistant message and returned by `GET /threads/{id}/messages`:

| `type` | Fields | Source | Open with |
|---|---|---|---|
| `entity` | `name` | `graph_query` calls during the answer | `/graph/entity/{name}` |
| `market` | `instruments`, `start`, `end`, `freq` | `market_query` calls | `/market` |
| `report` | `category`, `slot` | `YYYY-MM-DD-HH` or `YYYY-MM-DD HH` in the answer that matches a stored cycle report | `/reports/{category}/{slot}` |
| `article` | `url`, plus `title`, `source`, `published` when the URL matches a stored article (`utm_` parameters ignored) | URLs in the answer | open in a browser |

### Read-only data

| Method | Path | Returns |
|---|---|---|
| GET | `/reports?category=&n=` | `[{ "category", "slot" }]`, newest first (default 20). `category` is `tech`, `markets` or `weekly`; omitted means all. |
| GET | `/reports/{category}/{slot}` | `{ "category", "slot", "content" }`. The `## Graph updates` block is stripped. |
| GET | `/graph/entity/{name}?days=&category=` | `{ "entity", "neighbors": [{ "name", "label", "mentions", "hops" }], "edges": [{ "source", "target", "type", "impact" }], "chains": [{ "chain", "depth" }] }`. An ego graph: up to 12 entities linked directly to the entity (`hops` 1), strongest relation first, and up to 3 more behind each of them (`hops` 2). Every neighbor has exactly one edge, to the entity it hangs from; `source` and `target` give the relation's direction, `type` its predicate, `impact` its score (0 to 1). `entity` is the stored spelling of the name. Chains are distinct, shortest then most recent first (max 10). `days` defaults to 7. |
| GET | `/graph/overview?days=&category=` | `{ "nodes": [{ "name", "label", "mentions" }], "edges": [{ "source", "target", "type", "impact" }] }`. The whole graph at a glance: up to 40 entities with the heaviest relations seen in the last `days` (default 7), most connected first, and the strongest relation between each pair of them (max 80). Entities with no relation to another listed entity are left out. |
| GET | `/market?instruments=&start=&end=&freq=` | `{ "SPX": [rows], ... }`. Instruments are comma-separated (SPX, NDX, KOSPI, USDKRW, USDJPY, DXY, VIX, TNX). Dates are `YYYY-MM-DD`. `freq` is `1d` (default; rows carry the market's session `date`), `1h` or `15m` (rows carry a UTC `ts`). |
| GET | `/articles/search?q=&category=&n=` | `[{ "guid", "title", "url", "source", "category", "published", "preview" }]`, newest first (default 10, max 50). `published` is UTC ISO-8601. `preview` is the first 600 characters of the body. |

`market_daily` writes no report file, only bars into the market store, so it has no `/reports` category. Read its data through `/market`.

### Jobs

| Method | Path | Purpose |
|---|---|---|
| GET | `/jobs` | `{ "updated_at", "running": [...], "recent": [...] }`, the dispatcher's `jobs.json`. Times are KST. |
| POST | `/jobs` | Start a job: `{ "bot": "cycle" }` (`cycle`, `weekly`, `reflect`, `market_daily`). 202 when queued, 409 if already running. The dispatcher picks it up within ~3s. |
| DELETE | `/jobs/{id}` | Kill a running job. 202, or 404. The client asks for confirmation first. |

## Server-side notes (for the newsbot repo)

- The API is its own systemd unit, `newsbot-api`, separate from the dispatcher, so restarting the API does not kill background jobs. Job start and kill go through the dispatcher's existing file queue. Chat answers run inside the API process.
- It listens on `NEWSBOT_API_HOST:NEWSBOT_API_PORT` (default `127.0.0.1:8765`). If Nginx Proxy Manager runs in a container, bind to an address the container can reach.
- Token-level `delta` events use `--include-partial-messages` on the `claude` call.
- SSE responses send `X-Accel-Buffering: no`, which turns off Nginx buffering for that response. `proxy_buffering off;` on the proxy host is not needed, but does no harm.
- CORS allows `NEWSBOT_API_ORIGINS` (default `http://tauri.localhost`, `tauri://localhost`, `http://localhost:5173`). The same list guards writes: a POST or DELETE whose `Origin` header is not on it gets 403. Requests without an `Origin` header (curl, the Rust side) are allowed. Add the dev origin there if Vite runs on another port.
- Answers to app threads are stored in `conversations.db` like Telegram turns, under chat id `app:{thread_id}`, so search and graph projection keep working.

## Open items

- `refs` is a first cut: entities and market ranges come from the tool calls, reports and articles from the answer text. Reports read but not cited, and articles cited by title only, are missed.
- Whether desktop notifications are wanted for finished jobs (would be the first real use of the Rust side).
