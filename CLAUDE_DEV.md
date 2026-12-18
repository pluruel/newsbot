# Newsparser — Developer Notes

Context for working on this codebase with Claude Code.

---

## Architecture

- Python handles all I/O, scheduling, DB, Telegram, and Neo4j.
- The scheduled jobs (cycle/weekly/reflect) and the Haiku calls go straight to the Anthropic API via `newsparser/claude/api.py` (`ask_claude` for the jobs, `ask_haiku` in `haiku.py` for the short classifier calls), authenticated with `NEWSBOT_API_KEY`. Their prompts live in `newsparser/prompts/`; the calls have no tools, so every input the model may use is embedded in the user message. Only the tracker (Telegram answers) stays on the headless CLI (`claude -p ...`, see `newsparser/claude/runner.py`), because it needs tools, MCP and a session; it runs on the subscription OAuth token.
  - Why the jobs and Haiku bypass the CLI: a `claude -p` round trip is 5-8s regardless of prompt size — each one prefills ~21k tokens of Claude Code scaffolding and spends 200-1100 output tokens thinking before emitting one word, and no CLI flag disables either (`--effort low` does not move it). The same call over `/v1/messages` is ~0.9s. The tracker paid this twice serially before the user's answer even started.
  - `ask_haiku` raises `ClaudeError` — the same type `runner.py` raises — so call sites keep one `except (ClaudeError, RuntimeError, OSError)` fallback whichever path they use.
  - Auth: `NEWSBOT_API_KEY` (a real API key, API-billed), required for both the scheduled jobs and Haiku; `api.py` raises `ClaudeError` when it is unset and the long-running processes check it at startup. There is no OAuth fallback. **Never name the key `ANTHROPIC_API_KEY`** — the tracker's `claude -p` subprocess inherits the env and the CLI prefers that variable over the OAuth token, which would move every chat answer onto API billing.
  - Model is `claude-haiku-5-5` with `thinking: disabled` + `effort: low` — 5.5 thinks by default and thinking counts toward `max_tokens`, which would eat the 8-32-token classifier caps. Sampling params (`temperature` etc.) and assistant prefill 400 on 5.5; don't add them.
  - **Every `ask_haiku` call site passes `usage_tag=`** — usage accumulates in the
    `haiku_usage` table (per UTC day × tag) and is exposed by the `haiku_usage` MCP tool.
    The tag list is *enumerated by hand in two places* — `mcp_server.py`'s `haiku_usage`
    docstring and `CLAUDE.md`'s MCP list — so adding/renaming a call site means updating
    both, or they drift silently (`classify_article` was missed once already). Current
    tags: triage, classify_article, classify_query, market_headlines, graph_resolver,
    session_router, session_summary, thread_title. Note `classify_article` has no pipeline callers anymore
    (`triage.triage_article` replaced it in `run_cycle`); it stays as a tested utility.
  - **Article triage is `newsparser/triage.py`**: the bucket axis is fixed in code; weights
    are runtime state at `workspace/me/triage_weights_{category}.json`, written weekly by
    reflect (absent file → 1.0 per bucket, i.e. pure salience ranking). Haiku returns
    only `(bucket, salience)`; the score `weight × salience` is multiplied in Python at
    cycle selection time. **Keep it that way** — putting weights into the prompt would make
    model behavior shift with every weekly refresh and lose retroactive re-scoring of the
    pending queue. The poller tags per pass (row cap + wall-clock budget, after alert
    handling); every failure is fail-open (untriaged rows score `DEFAULT_SCORE` and stay
    queued). The reflect call has no tools to ask the module, so
    `run_reflect.py` embeds the axis (`triage.axis_dict()`) in the prompt as the `<bucket_axis>` block.
  - **`ask_haiku` pins `max_retries=0`.** The SDK defaults to 2, which would turn `timeout` into a per-attempt bound instead of the wall-clock ceiling `run_claude`'s `threading.Timer` kill gave every call site — and timeouts are themselves retryable (`APITimeoutError` subclasses `APIConnectionError`). It also compounds: `resolver.py` and `scripts/audit_duplicates.py` already wrap their call in a 3-attempt backoff loop, so the default would make those 9 HTTP requests and stretch the resolver's worst case from ~183s to ~548s. Re-enable SDK retries only per call site, and divide the declared timeout when you do.
- `CLAUDE.md` is auto-loaded by every tracker `claude -p` call from the project root and acts as the system prompt — keep it minimal (role + style). Its `## Style` section is also read by the scheduled jobs (see Prompt Behavior below).
- The scheduled jobs' analysis specs are `newsparser/prompts/{cycle,weekly,reflect}.md`, run by `newsparser/scripts/run_{cycle,weekly,reflect}.py`.
- The `/tracker` flow is different: `newsparser/bot/tracker.py` builds its prompt inline and uses MCP tools via `mcp.json`.
  - **Instructions live in one of three places, and only one is right for each.** Standing policy (role, evidence rules, workspace-file conventions, output style) goes in `tracker.py`'s `SYSTEM_PROMPT`, passed via `run_claude_turn(append_system_prompt=...)`. Rules about how to *use* a tool go in that tool's docstring in `mcp_server.py` — the model gets those with the tool schema, so restating them in the prompt pays for the same text twice and lets the two copies drift. The per-turn prompt carries only what actually changes: the KST clock, `chat_id`, the category hint, the latest report slot, a handoff seed or out-of-session turns when there are any, and the question. It was 7,436 chars of mostly-static text before this split; it is now ~790, with 1,654 in the system prompt and ~1,750 chars of genuinely new docstring text (the rest was already duplicated there).
  - **Chat answers resume Claude sessions (`claude -p --resume`).** `run_tracker` picks the session, in this order: an app `thread_id` → that thread's open session; a Telegram reply → the session of the replied message (`telegram_messages` maps Telegram ids to sessions); otherwise Haiku (`session_router`) chooses among the chat's open sessions used in the last `SESSION_WINDOW_HOURS`, or starts a new one. A router failure resumes the most recent candidate. State lives in `conversations.db` (`sessions`, `telegram_messages`, and `meta.session_id` on each message) via `store/sessions.py`.
    - A session over `SESSION_TOKEN_BUDGET`, closed, or missing on disk (`ClaudeSessionMissing` — the CLI prunes old session files) is replaced by a child session seeded with a Haiku summary (`session_summary`) plus its last exchanges; the parent is closed only after the child answers.
    - Turns stored outside any session (YouTube summaries) are injected once into the next prompt and then tagged with that session.
    - A resumed session keeps earlier tool results, so the system prompt loads cycle reports only when none are loaded or the per-turn "최신 슬롯" is newer.
    - One `claude` run per session at a time (`_SESSION_LOCKS`); `clear_conversation_history` also closes the chat's sessions.
  - **`append_system_prompt`, not `system_prompt`.** `--system-prompt` *replaces* Claude Code's own system prompt and would drop the agentic scaffolding the tool calls depend on; `--append-system-prompt` adds to it. `runner.py` exposes both and `test_runner.py` pins the distinction.
  - Rules here are defensive, and each has a test: the "don't ask for a slot" rule in `start_job`'s docstring (`start_job` has no slot argument), the interpolated KST clock (nothing in `deploy/` pins the host to Asia/Seoul), and the per-tool timestamp timezones. Move one, move its test.
- **YouTube links leave the Claude stack entirely.** A chat message containing a YouTube URL is routed by `newsparser/bots/tracker/bot.py` to `run_youtube` instead of `run_tracker`: Claude cannot watch a video, so `newsparser/gemini.py` builds the prompt and sends it — with the watch URL as a `{"type": "video", "uri": ...}` part — to an internal MCP server (spec: `mcp.md`), which calls Gemini on Vertex AI (`client.interactions` + `VideoContent(uri=...)`, a YouTube URL directly — no download, no upload). This is the only non-Anthropic model call in the system.
  - **No Google credentials on this host.** The GCP service-account key lives only on the MCP server host (VPN side). The tracker has a shell (auto mode) while scraped article text is in its context, so a key on this disk was one injected `cat gcp-k*` away from leaking (the hooks were tested and bypassed). `gemini.py` speaks `mcp.client.streamable_http` to `GEMINI_MCP_URL` with bearer `GEMINI_MCP_TOKEN` (both in `.env`; unset → `GeminiError`). `GEMINI_MODEL` (default `gemini-4-hydrogen`) still picks the model; the server allow-lists it. A tool error (e.g. 429) on it retries once with `gemini-3.8-flash`; transport errors do not.
  - The server raises a tool error for blank output (blocked / private video) and for API exceptions; `gemini.py` wraps every tool error and transport failure as `GeminiError`. `google-genai` is no longer a dependency here — `VideoContent` serialization is the server's test, not ours.
  - **No fallback to Claude on failure.** Unconfigured or unreachable server, blocked video — all raise `GeminiError` and the bot reports it. A Claude answer here would be written without having seen the video, which is worse than an error.
  - **Stored in SQLite, held out of Neo4j.** `_persist_exchange(..., project=False)` — the summary is in the history `load_history` reads, so a follow-up ("그 영상이랑 이번 사이클이랑 어떻게 엮여?") reaches the tracker with the video in context and does its graph lookups on *that* turn. Projecting would entity-link the summary, putting a video's claims in the knowledge graph where `graph_query` returns them next to vetted article-derived facts with nothing to tell them apart. History bloat is not the concern — `load_history` caps at 10 turns and `_needed_history_depth` already prunes by relevance.
  - Putting a video in the graph anyway is an explicit later request, served by the `project_conversation(chat_id, n)` MCP tool. `tracker.py`'s `SYSTEM_PROMPT` has to state that YouTube turns were held back — without it the model assumes everything stored is projected and answers "이미 반영돼 있습니다". This was tried as a Haiku classifier on the original message first; it was the wrong place, because the user decides after reading the summary, not before.
  - `PLAIN_KOREAN_STYLE` lives in `gemini.py` and is injected into both this system prompt and the tracker's Claude prompt — one constant so the two answer paths cannot drift into different voices.

---

## HTTP API (desktop client)

`newsparser/webapi.py` (Starlette + uvicorn), its own unit `newsbot-api`; the contract is `docs/desktop-client-spec.md`.

- **Chat answers run in the API process**, not the dispatcher: `post_message` calls `run_tracker(chat_id="app:{thread_id}", thread_id=...)` in a worker thread. Restarting the API kills in-flight answers but never background jobs. Jobs go through the dispatcher's file queue (`jobs.enqueue_start` / `enqueue_kill`, shared with the MCP tools).
- **App threads are rows in `conversations.db.threads`**; their turns are ordinary `messages` under chat id `app:{id}`, so search, recall tools and graph projection treat them like Telegram turns. The Telegram chat (`ALLOWED_CHAT_ID`) is exposed as one read-only thread, id `telegram`. The dispatcher drops `app:` chat ids from job requests — they are not Telegram chats, and sending a completion notice there would fail the job.
- **One starred app thread is the long-term thread; every other app thread is short** (`threads.kind(chat_id)` → `long` / `short` / `telegram`). At most one star, enforced by a partial unique index; starring a second thread is refused, not moved.
  - **Short threads leave no lasting trace outside their own history.** Their turns are stored with `meta.short` (so reflect's demand digest skips them), are not projected into Neo4j, log no interest events, and run with the weight tools (`write_interests`, `clear_interest_events`, `write_manifesto`, `project_conversation`, `Edit(workspace/me/**)`) and the memory tools disallowed. The kind is fixed when a turn is written; starring a thread later does not re-count its old turns.
  - **Telegram is unchanged**: it still feeds interest events, the demand digest and the graph. It has no memory tools.
  - **Long-term memory** is the `memories` table, written by the `remember` / `forget` MCP tools and by compaction, and injected into the long thread's prompt only when a new session starts. It belongs to the star, not the thread: a newly starred thread reads the same rows.
  - **Compaction** (`tracker.compact`) is one tool-less `ask_claude` call (`prompts/compact.md`, API-billed) that folds the parent session's stored summary and this session's exchanges into `sessions.summary`, extracts memories, and closes the session; the next question starts a new session seeded from that summary. It runs from the API process's background loop once the starred thread's session is at least `COMPACT_MIN_TOKENS`, idle for `COMPACT_IDLE_SECONDS` and past its prompt-cache expiry, and also inline when the long thread goes over `SESSION_TOKEN_BUDGET`. It lives in the API process because `_SESSION_LOCKS` are per-process.
  - **Rewind** (`POST /threads/{id}/rewind`) hides a user message and everything after it (`messages.visible = 0` — the rows stay, but every read path filters them out), and deletes that chat's memories and interest events from that time on and the hidden turns' graph nodes. The CLI transcript cannot be truncated, so cut sessions are closed (emptied ones deleted) and the next question is seeded from the remaining messages — tool results from before the cut are not carried over.
- **The MCP server learns the thread from `NEWSBOT_CHAT_ID` / `NEWSBOT_THREAD_KIND`**, which the tracker passes through the runner's `env`.
- **Streaming**: `run_claude_turn(on_event=...)` adds `--include-partial-messages` and hands every stream-json event to the callback (on the reader thread). The API maps top-level `text_delta`s to `delta` and `tool_use` blocks to `tool`, and only reads the stored answer back for `final`. Responses carry `X-Accel-Buffering: no`, so Nginx does not buffer them, and a `: ping` comment every 15s keeps idle proxies from closing the stream during long tool calls.
- **Cancel** tags the run with a per-answer id in `runner.CURRENT_JOB` and uses `runner.kill_job` — the same path the dispatcher uses for jobs. A cancel that lands before the subprocess exists is applied on its first event.
- **No auth by design (Tailscale only), but there is an Origin guard.** The answers run `claude` with a shell (auto mode), so a cross-site `fetch` from any page open in the user's browser would otherwise be shell access. Non-GET requests with an `Origin` outside `NEWSBOT_API_ORIGINS` get 403; requests without `Origin` (curl, the Rust side) pass.

---

## Development Environment

- Python runtime: `.venv/` created by `uv`. Always use `.venv/bin/python` and `.venv/bin/pytest`.
- Never use `uv run python` or `uv run pytest` — invoke the venv binaries directly.
- Example: `.venv/bin/pytest tests/ -v`

---

## Deployment

Two host systemd units — `newsbot-poller` (`python -m newsparser.collector.run_poller`, a
continuous 600s loop) and `newsbot-dispatcher` (`python -m newsparser.dispatcher`) — plus one
container: `neo4j` (the only compose service, ports bound to 127.0.0.1). Provisioning is
`./deploy.sh` (also the update command); there is no Dockerfile, no image build, no system cron.
`newsbot-claude-update.timer` runs `claude update` daily as the service user — the tracker
depends on CLI behaviour (`--resume`, stream-json events, the missing-session message), so
a behaviour change after an update shows up there first.
See README "Deployment" and `plan-host-migration.md`.

Gotchas that bite, none obvious from the file tree:

- **The real entrypoint is `newsparser/dispatcher.py`.** A decoy ships in the tree but is
  unwired — don't run it: `newsparser/bot/dispatcher.py` (a dead `classify_message` enum).
- **All scheduling is APScheduler inside the dispatcher** (PTB JobQueue + `CronTrigger`), not
  system cron. Cron strings + `tz="Asia/Seoul"` live in each `newsparser/bots/*/bot.py` `Cron(...)`;
  `dispatcher._register_cron_jobs` registers them. Drop a `*/bot.py` with a `Cron` trigger and
  `registry.load()` globs it in (`/reload` re-globs at runtime).
- **Everything runs the host `.venv` directly** (`WorkingDirectory=<repo>`, `ExecStart=
  <repo>/.venv/bin/python`), so `uv sync` on the deploy host is mandatory and code changes are
  live after a unit restart — no rebuild step. `mcp.json`'s `.venv/bin/python` is relative, which
  is why `WorkingDirectory` must stay the repo root.
- **Privileged ops go through `/usr/local/sbin/newsbot-ops`** (root-owned, sudoers NOPASSWD,
  installed by `deploy.sh`): the `service_status` / `restart_service` / `tail_logs` MCP
  tools shell out to `sudo -n newsbot-ops`. The repo copy `deploy/newsbot-ops` is a template —
  editing it does nothing until a human runs `deploy.sh` and approves the diff it shows (that's the security gate).
  `restart dispatcher` and `restart api` are detached (~5s delay + import guard) so a claude run can trigger them and
  still deliver its reply.
- **systemd gives units a minimal PATH** — the dispatcher unit sets `CLAUDE_BIN` (wired by
  deploy.sh) so `runner.py` finds the CLI.
- **Only the tracker is a tool-bearing headless run.** It runs `--permission-mode auto` with
  `mcp__newsparser` and the file tools allowlisted. Bash is deliberately not in the list (auto mode
  drops a bare `Bash` allow anyway): read-only shell is auto-approved, everything else goes through
  the auto-mode classifier, and `permissions.deny` still applies. Denied tool calls are logged by
  `runner.py` and surface in `workspace/jobs.json` under `activity.denials` — except denials inside
  a sub-agent the run spawned, which do not reach the top-level `permission_denials` (measured).
  Classifier rules (`autoMode`) are read from `~/.claude/settings.json` only, never from the
  project `.claude/settings.json`. The news-tainted jobs (cycle/reflect/weekly), the
  classifier, resolver, and headline picker have no tool surface to police at all — they are direct
  API calls, so their taint is handled by construction rather than by a tool policy.
  (`plan-tool-policy.md` is the historical design for the old per-job allowlists.)
- **A `claude -p` allowlist is not the whole boundary — measured, not assumed.** The probe below was
  run when cycle/reflect/weekly still used `claude -p` allowlists; it describes the CLI's behavior and
  therefore the tracker's. Probing `claude -p` on a dev
  box with `--allowedTools "Read,Grep,Glob"` and `--permission-mode default` (i.e. no Bash): `ls`,
  `cat`, and `git log` **ran**, and did not even register as denials; `curl` (including a `; echo`
  chain), an arbitrary `.venv/bin/python -m …`, a `Read(*.tar.gz)`-denied file, and unlisted MCP
  tools were all refused. `dontAsk` behaves identically. Three consequences:
  - A read-only shell exists in **every** `claude -p` run whatever the allowlist says, so a run
    without Bash in its list is not shell-free. (A `.venv/bin/python -m` call is arbitrary
    execution and *is* refused, but the reason is the read-only classifier, not the absence of Bash
    from the list.)
  - `permissions.deny` **is** enforced on that auto-approved path, so the crown jewels hold there.
    Under `default` this does not rest on the version-dependent bypassPermissions caveat in
    `plan-tool-policy.md`.
  - With Bash *in* the list, nothing else in the list constrains anything: a run denied an MCP tool
    spontaneously tried to shell out to the same data. Narrow `Bash(...)` allowlists are not the
    fix either — an exact-match whitelist gets phrased around and the write is silently lost (the
    old cycle allowlist needed a safety net for exactly that, one reason cycle left `claude -p`).
- **The tracker's `claude` gets an allowlisted environment, not the dispatcher's.** `runner.py`
  passes only `_ENV_PASSTHROUGH` names plus `LC_*`/`CLAUDE_*`, so `.env` secrets (Telegram, API key,
  Neo4j, Gemini) are not in the CLI's or Bash's environment; the MCP server calls `load_dotenv()`
  itself. A new non-secret variable the CLI or MCP server needs from the unit file must be added to
  `_ENV_PASSTHROUGH`. Not covered: `.env` on disk and `/proc/<dispatcher pid>/environ` are still
  readable by the service user — the deny rules and the classifier guard those, not an OS boundary.
- **Considered, not done — dropping the tracker to `default` + `Read/Grep/Glob` + `mcp__newsparser`.**
  That removes arbitrary execution outright instead of classifying it; auto mode was chosen to keep
  ad-hoc shell. The ignore list was the one
  feature that depended on `Edit`/`Bash`, which is why it moved to MCP tools first. Deliberately
  **not** doing self-modification of code: it needs human review either way, so the verify/rollback
  machinery it would require costs more than it returns. Data-tier self-edit (reflect rewriting
  interests + triage weights) stays as-is.
- Auth: the env token `CLAUDE_CODE_OAUTH_TOKEN` (from `claude setup-token`) serves only the tracker's
  `claude -p`; the scheduled jobs and Haiku use `NEWSBOT_API_KEY`. Both are loaded via
  `EnvironmentFile=.env`. Persistent state is exactly `neo4j_data` + `workspace/`
  (see State & Backups below).

### Known deploy gaps (verified, not yet fixed)

- **`TELEGRAM_CHAT_ID` missing from `.env.example`.** `newsparser/bot/sender.py` reads it via
  `os.environ["TELEGRAM_CHAT_ID"]` for all report/alert delivery, but the template ships only
  `ALLOWED_CHAT_ID` (inbound auth gate) + `TELEGRAM_ALERT_CHAT_ID`. Every send site is `try/except`,
  so the system looks alive but delivers nothing. Add it to `.env.example`.
- **`.claude/hooks` are dead.** `block_env_read.py` / `block_secret_bash.py` are never registered
  under a `hooks` key in `settings.json`. Partially superseded by the `permissions.deny` Read rules
  (`.env`, `~/.claude`, backups), but registering them would add a second layer for Bash-based leaks.
- **`.gitignore` omits `workspace/market.db` and `workspace/state/`** (only `newsparser.db` is
  ignored) — risk of committing binary state.
- **The dispatcher restart guard mutates live state.** `deploy/newsbot-ops` runs
  `import newsparser.dispatcher` as the service user from the repo root; `dispatcher.py:27` builds
  `JobManager(_WORKSPACE)` at module scope, and `jobs.py:54-69` unlinks `workspace/jobs.kill` and
  rewrites `workspace/jobs.json` empty. So every ops restart clears the *running* dispatcher's job
  state and can drop a just-issued kill marker (mostly self-healing, but the kill race is real).
  Fix: run the guard with `WORKSPACE_DIR=$(mktemp -d)`. Mandatory, not optional, if the guard is
  ever widened past `dispatcher` — a full `pkgutil.walk_packages` sweep imports all 70 modules
  (verified green) and so would widen the side effect too.
- Minor: dispatcher/poller call `init_db()` but not `ensure_workspace()`, so `me/` interest /
  manifesto / ignore templates aren't seeded until the first cycle (non-crash — writers self-mkdir).

---

## Market data

Two resolutions, two writers, one table:

- **Daily bars** — `market_daily`, written by the `market_daily` cron bot (07:30 KST) and
  refreshed by every cycle right before it builds its market snapshot: the 06:00 KST cycle
  starts at the US close, an hour and a half before the cron, and used to report the session
  before it. `fetch_daily` leaves out the bar of an exchange session that is still open
  (`_SESSION_CLOSE` in `fetcher.py`), so a stored index bar is always a close and a mid-day
  cycle never reports a live price as one. FX and DXY trade round the clock and keep their
  in-progress bar.
- **Intraday bars** — `market_intraday`, keyed `(instrument, interval, ts)`. The `interval`
  column is load-bearing: it was added when 15m bars arrived because the old
  `(instrument, ts)` key silently merged resolutions, which would make `annotate.py`'s ±60m
  before/after lookup pick a 15m bar as "the previous hour". **Any new resolution must pass
  `interval=` to `upsert_intraday`/`get_intraday`** — both default to `1h` so the pre-existing
  callers (`annotate.py`, the `market_query` MCP tool) keep seeing exactly the hourly series.

**Intraday volatility alerts live in `newsparser/collector/run_poller.py`, not in a
`bots/*/bot.py` cron.** Two reasons, both easy to get wrong: the alert needs the headline
window to be as fresh as possible, so it runs immediately after articles land; and every cron
bot goes through the JobManager, whose recent-job list caps at 10 (`jobs.py:26`) — a 5-minute
bot would evict the cycle/weekly history that `job_status` exists to show. `MARKET_PULSE=0`
disables it.

Detection is in `newsparser/market/pulse.py` and fires on `z > 3.0 AND |return| ≥ rolling p99`.
Both halves are needed and the constants are measured, not guessed (60 days of real 15m bars,
all eight instruments): z alone fires 7.2×/day with over half of it thin-session FX noise; a
fixed percentage floor alone misses regime shifts. Together they land at ~3.4 alerts/day. A
60-minute cooldown was measured too and removed only a further 0.3/day, so it is deliberately
absent. **Re-measure before touching these numbers.** Headline attachment
(`newsparser/market/headlines.py`) is one haiku call that returns *indices only* — the message
is rendered from the DB rows those indices point at, never from model prose, same rule
`run_cycle.py:304` follows.

Gotcha: yfinance has **no 10m interval** (valid: 1m/2m/5m/15m/30m/60m/90m/1h/4h/1d…), and
sub-hourly history only reaches back ~60 days — which is why `market_pulse` rows are the
durable record of what fired, not the bars themselves.

---

## State & Backups

- All non-git runtime state = SQLite DBs + docs under `workspace/`, the Neo4j graph (docker volume), and `.env`. `backup.sh` / `restore.sh` snapshot and rebuild this as one gzip archive; see README "Backup & Restore".
- **Conversation history is `workspace/conversations.db`** (SQLite, `newsparser/store/conversations.py`), separate from the article DB `newsparser.db` and `market.db`. It replaced the old `workspace/sessions/*.jsonl`; one turn per row with a `reply_to_id` DAG edge, WAL-mode (concurrent tracker writes + reproject/demand scans), and a trigram `messages_fts` index for the `search_conversations` recall tool. It also holds `interest_events` (the conversation-derived demand signal, ex-`me/interest-events.jsonl`). Best-effort mirrored into Neo4j by `newsparser/graph/conversation_projector.py` (`(:Message)-[:REPLIES_TO]/[:IN_CHAT]/[:MENTIONS]`); Neo4j is a derived projection (`reproject_all()` rebuilds it), never the source of truth. Clearing history (`clear_conversation_history`) purges both SQLite and the graph.
- **Legacy migration:** `newsparser/scripts/migrate_conversations.py` folds the old `sessions/*.jsonl` + `me/interest-events.jsonl` into `conversations.db` (idempotent, renames sources to `*.migrated`). Run once on deploy, from the repo root so the default `WORKSPACE_DIR` matches the unit; then `reproject_all()` to include the migrated turns in the graph. See README "Deployment".
- `backup.sh` snapshots **every** `*.db` under `workspace/` automatically (via `find`), so adding a new SQLite DB there needs no script change (`conversations.db` is covered with no script change).
- **When the storage layout changes, update `backup.sh` AND `restore.sh` together, then re-verify.** Required whenever a change:
  - adds state **outside** `workspace/`, or a new backend/volume (another graph store, Redis, a second docker volume);
  - moves/renames a DB or changes a path convention (`DB_PATH`, `MARKET_DB_PATH`, `WORKSPACE_DIR`);
  - adds new transient files to exclude, or new secrets beyond `.env`.
- Re-verify after such a change (snapshot → restore into a throwaway dir → diff row counts):
  `WORKSPACE_DIR=/tmp/ws ./backup.sh -o /tmp/bk && WORKSPACE_DIR=/tmp/ws2 ./restore.sh -y /tmp/bk/newsparser-backup-*.tar.gz`

---

## Prompt Behavior (runtime reference)

There are no slash commands for the scheduled jobs. Their prompts live in `newsparser/prompts/`
(`cycle.md`, `weekly.md`, `reflect.md`) and are the source of truth for behavior, not this file. The
style rules come from the `## Style` section of `CLAUDE.md`, read by `prompts.style_rules()` — renaming
or restructuring that section breaks it.

Inbound Telegram routing lives in `newsparser/dispatcher.py`: `registry.telegram_bots()` regex-matches
each bot's `TelegramMatch` trigger against the message; the tracker bot's catch-all `.*` (sorted last)
handles everything else. The only true user-typed commands are `/reload` (rebuild the bot registry — a
`CommandHandler` in `dispatcher.py`) and `/rebuild` (rebuild the image — special-cased inside
`newsparser/bots/tracker/bot.py`). The tracker prompt and MCP tool list live in `newsparser/bot/tracker.py`
(invoked via `bots/tracker/bot.py`); `newsparser/bot/dispatcher.py`'s `classify_message` is a dead leftover.
