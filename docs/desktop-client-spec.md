# Newsbot desktop client — spec for a separate project

Status: draft, 2026-12-05. Nothing in this document is implemented yet.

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

### Threads

| Method | Path | Purpose |
|---|---|---|
| GET | `/threads` | List threads: `id`, `title`, `source` (`app` / `telegram`), `last_message_at`. |
| POST | `/threads` | Create an app thread. Returns `id`. |
| GET | `/threads/{id}/messages` | Messages, oldest first: `id`, `role`, `content`, `ts`, `kind`. |
| POST | `/threads/{id}/messages` | Send a question. Body: `{ "text": "..." }`. Response is an SSE stream (below). |
| POST | `/threads/{id}/cancel` | Cancel the in-flight answer. |

A thread is the client's only handle on a conversation. The server decides which Claude session backs it and may rotate sessions behind one thread. The client never sees or sends a Claude session id.

### SSE events for an answer

| Event | Data | Meaning |
|---|---|---|
| `tool` | `{ "name": "...", "summary": "..." }` | A tool call started. |
| `delta` | `{ "text": "..." }` | Partial answer text. |
| `final` | `{ "message_id": "...", "text": "...", "refs": [...] }` | Complete answer, already stored. `refs` lists cited reports, articles and entities for the right pane. |
| `error` | `{ "message": "..." }` | The run failed or was cancelled. |

The stream ends after `final` or `error`. If the connection drops mid-answer, the client reloads `/threads/{id}/messages`; the answer is stored server-side either way.

### Read-only data

| Method | Path | Backed by |
|---|---|---|
| GET | `/reports?category=&n=` | `workspace/cycles/{tech,markets}`, weekly, market_daily |
| GET | `/reports/{category}/{slot}` | One report |
| GET | `/graph/entity/{name}?days=` | Neo4j context and influence chains |
| GET | `/market?instruments=&start=&end=&freq=` | Market store (SPX, NDX, KOSPI, USDKRW, USDJPY, DXY, VIX, TNX) |
| GET | `/articles/search?q=&category=&n=` | Ingested articles |

### Jobs

| Method | Path | Purpose |
|---|---|---|
| GET | `/jobs` | Running and recent jobs. |
| POST | `/jobs` | Start a job: `{ "bot": "cycle" }`. |
| DELETE | `/jobs/{id}` | Kill a job. The client asks for confirmation first. |

## Server-side notes (for the newsbot repo)

- Run the API as its own systemd unit, separate from the dispatcher, so restarting the API does not kill background jobs. Job start and kill go through the dispatcher's existing file queue.
- Token-level `delta` events need `--include-partial-messages` on the `claude` call. Without it the stream carries whole assistant messages only.
- Nginx Proxy Manager buffers responses by default. The proxy host needs `proxy_buffering off;` for the SSE route, or answers arrive in one piece.
- CORS: allow the Tauri webview origins, `http://tauri.localhost` (Windows) and `tauri://localhost` (Linux), plus the Vite dev origin.
- Answers to app threads are stored in `conversations.db` like Telegram turns, under a per-thread chat id, so search and graph projection keep working.

## Open items

- Shape of `refs`: how the server extracts cited reports, articles and entities from an answer.
- Whether the Telegram chat is shown as one read-only thread or split by the server's session boundaries.
- Whether desktop notifications are wanted for finished jobs (would be the first real use of the Rust side).
