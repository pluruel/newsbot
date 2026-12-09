import re
import sqlite3
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Generator
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo


def _db_path() -> str:
    return os.environ.get("DB_PATH", "workspace/newsparser.db")


def _connect() -> sqlite3.Connection:
    path = _db_path()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _connection() -> Generator[sqlite3.Connection, None, None]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    conn = _connect()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS pending_articles (
                guid        TEXT PRIMARY KEY,
                source      TEXT NOT NULL,
                title       TEXT NOT NULL,
                url         TEXT NOT NULL,
                published   TEXT,
                body        TEXT,
                fetched_at  TEXT NOT NULL,
                processed   INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_pending_articles_url ON pending_articles(url);
            CREATE TABLE IF NOT EXISTS seen_articles (
                guid    TEXT PRIMARY KEY,
                seen_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS feed_health (
                source               TEXT PRIMARY KEY,
                last_ok              TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_error           TEXT
            );
            CREATE TABLE IF NOT EXISTS haiku_usage (
                day           TEXT NOT NULL,
                tag           TEXT NOT NULL,
                calls         INTEGER NOT NULL DEFAULT 0,
                input_tokens  INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, tag)
            );
            -- One row per Telegram alert the poller sent (breaking/spike), with
            -- its articles in alert_articles. Market pulse keeps its own record
            -- in market.db (market_pulse). Also the breaking dedup source: an
            -- article already in a breaking alert is not clustered again.
            CREATE TABLE IF NOT EXISTS alerts (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                kind       TEXT NOT NULL CHECK (kind IN ('breaking', 'spike')),
                category   TEXT CHECK (category IN ('tech', 'markets', 'both')),
                sent_at    TEXT NOT NULL,
                message    TEXT,
                backfilled INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_alerts_sent_at ON alerts(sent_at);
            CREATE TABLE IF NOT EXISTS alert_articles (
                alert_id INTEGER NOT NULL REFERENCES alerts(id),
                guid     TEXT NOT NULL,
                PRIMARY KEY (alert_id, guid)
            );
            CREATE INDEX IF NOT EXISTS idx_alert_articles_guid ON alert_articles(guid);
        """)
        # Idempotent column additions. SQLite raises OperationalError if column exists.
        for ddl in ("ALTER TABLE pending_articles ADD COLUMN category TEXT",
                    "ALTER TABLE pending_articles ADD COLUMN duplicate_of TEXT",
                    "ALTER TABLE pending_articles ADD COLUMN bucket TEXT",
                    "ALTER TABLE pending_articles ADD COLUMN salience REAL"):
            try:
                conn.execute(ddl)
                conn.commit()
            except sqlite3.OperationalError:
                pass
        _migrate_alerted_column(conn)
    finally:
        conn.close()


# Gap that splits legacy alerted=1 rows into separate alerts. The flag kept no
# alert boundary or send time, so backfilled alerts are approximate: rows
# fetched within this gap of each other are taken as one cluster, sent at the
# last row's fetched_at. 15 = the convergence window (alert.WINDOW_MINUTES).
_BACKFILL_GAP_MIN = 15


def _migrate_alerted_column(conn: sqlite3.Connection) -> None:
    """Move legacy pending_articles.alerted=1 rows into alerts (backfilled=1)
    and drop the column. Runs once; the column check happens under the write
    lock so concurrent init_db callers can't both backfill."""
    if "alerted" not in {r[1] for r in conn.execute("PRAGMA table_info(pending_articles)")}:
        return  # common case: skip taking the write lock
    conn.execute("BEGIN IMMEDIATE")
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(pending_articles)")}
        if "alerted" not in cols:
            conn.rollback()
            return
        rows = conn.execute(
            "SELECT guid, fetched_at, category FROM pending_articles "
            "WHERE alerted = 1 ORDER BY fetched_at"
        ).fetchall()
        groups: list[list[sqlite3.Row]] = []
        prev: datetime | None = None
        for r in rows:
            ts = _as_utc(r["fetched_at"])
            if prev is None or ts - prev > timedelta(minutes=_BACKFILL_GAP_MIN):
                groups.append([])
            groups[-1].append(r)
            prev = ts
        for g in groups:
            _insert_alert(conn, "breaking", alert_category(g), _as_utc(g[-1]["fetched_at"]).isoformat(),
                          None, [r["guid"] for r in g], backfilled=True)
        conn.execute("ALTER TABLE pending_articles DROP COLUMN alerted")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _as_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def alert_category(articles) -> str | None:
    """tech/markets when every categorized article agrees, 'both' when they
    split, None when none is categorized yet (triage hasn't reached them)."""
    cats = {a["category"] for a in articles if a["category"] in ("tech", "markets")}
    if len(cats) == 2:
        return "both"
    return cats.pop() if cats else None


def _insert_alert(conn: sqlite3.Connection, kind: str, category: str | None, sent_at: str,
                  message: str | None, guids: list[str], backfilled: bool = False) -> int:
    cur = conn.execute(
        "INSERT INTO alerts (kind, category, sent_at, message, backfilled) VALUES (?, ?, ?, ?, ?)",
        (kind, category, sent_at, message, int(backfilled)),
    )
    alert_id = cur.lastrowid
    conn.executemany(
        "INSERT OR IGNORE INTO alert_articles (alert_id, guid) VALUES (?, ?)",
        [(alert_id, g) for g in guids],
    )
    return alert_id


def is_seen(guid: str) -> bool:
    with _connection() as conn:
        return conn.execute(
            "SELECT 1 FROM seen_articles WHERE guid = ?", (guid,)
        ).fetchone() is not None


def mark_seen(guid: str) -> None:
    with _connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO seen_articles (guid, seen_at) VALUES (?, ?)",
            (guid, datetime.now(timezone.utc).isoformat()),
        )


def record_feed_ok(source: str) -> None:
    with _connection() as conn:
        conn.execute(
            """INSERT INTO feed_health (source, last_ok, consecutive_failures, last_error)
               VALUES (?, ?, 0, NULL)
               ON CONFLICT(source) DO UPDATE SET
                   last_ok = excluded.last_ok,
                   consecutive_failures = 0,
                   last_error = NULL""",
            (source, datetime.now(timezone.utc).isoformat()),
        )


def record_feed_failure(source: str, error: str) -> None:
    with _connection() as conn:
        conn.execute(
            """INSERT INTO feed_health (source, last_ok, consecutive_failures, last_error)
               VALUES (?, NULL, 1, ?)
               ON CONFLICT(source) DO UPDATE SET
                   consecutive_failures = feed_health.consecutive_failures + 1,
                   last_error = excluded.last_error""",
            (source, error),
        )


def get_failing_feeds(min_consecutive: int) -> list[dict]:
    """Sources whose last min_consecutive polls all failed (fetch error or empty feed)."""
    with _connection() as conn:
        rows = conn.execute(
            """SELECT source, last_ok, consecutive_failures, last_error
               FROM feed_health WHERE consecutive_failures >= ?
               ORDER BY consecutive_failures DESC""",
            (min_consecutive,),
        ).fetchall()
        return [dict(r) for r in rows]


def insert_article(
    guid: str, source: str, title: str, url: str,
    published: str | None, body: str | None, category: str | None = None,
) -> None:
    with _connection() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO pending_articles
               (guid, source, title, url, published, body, fetched_at, category)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (guid, source, title, url, normalize_published(published, source), body,
             datetime.now(timezone.utc).isoformat(), category),
        )


# 매일경제 writes RFC-822 dates with an ISO-style "+09:00" offset, which
# parsedate_to_datetime silently drops (returning a naive datetime that would
# then be misread as UTC, +9h off). Collapse the colon to the RFC form first.
_OFFSET_COLON_RE = re.compile(r"([+-]\d{2}):(\d{2})\s*$")


# Feeds that publish dates without a UTC offset, and the zone they mean.
_NAIVE_TIMEZONES = {"연합인포맥스": ZoneInfo("Asia/Seoul")}


def parse_published(raw: str | None, source: str | None = None) -> datetime | None:
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        try:
            ts = parsedate_to_datetime(_OFFSET_COLON_RE.sub(r"\1\2", raw))
        except (ValueError, TypeError):
            return None
    return ts if ts.tzinfo else ts.replace(tzinfo=_NAIVE_TIMEZONES.get(source, timezone.utc))


def normalize_published(raw: str | None, source: str | None = None) -> str | None:
    ts = parse_published(raw, source)
    if ts is None:
        return raw
    return ts.astimezone(timezone.utc).isoformat(timespec="seconds")


def article_ts(row: dict) -> datetime:
    """Best-effort article timestamp. `published` is UTC ISO for rows stored
    after normalization and the raw feed string (ISO or RFC-822) for older
    ones; `fetched_at` is always our own ISO."""
    for key in ("published", "fetched_at"):
        ts = parse_published(row.get(key), row.get("source"))
        if ts is not None:
            return ts
    return datetime.now(timezone.utc)


def get_unprocessed(category: str | None = None) -> list[dict]:
    sql = "SELECT * FROM pending_articles WHERE processed = 0"
    params: tuple = ()
    if category is not None:
        sql += " AND category = ?"
        params = (category,)
    with _connection() as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    # Oldest first. Sorted here, not in SQL: `published` mixes ISO and RFC-822
    # strings per source, and a string ORDER BY groups by format (digits sort
    # before weekday names), starving RFC-822 sources behind the ISO backlog.
    rows.sort(key=article_ts)
    return rows


def get_recent(minutes: int = 60) -> list[dict]:
    with _connection() as conn:
        rows = conn.execute(
            """SELECT * FROM pending_articles
               WHERE fetched_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)
               ORDER BY fetched_at""",
            (f"-{minutes} minutes",),
        ).fetchall()
        return [dict(r) for r in rows]


def hourly_counts(days: int = 14) -> list[dict]:
    """소스별 (날짜, 시각) 버킷 기사 수. 스파이크 baseline 시딩용."""
    with _connection() as conn:
        rows = conn.execute(
            """SELECT source, date(fetched_at) AS day,
                      strftime('%H', fetched_at) AS hour, COUNT(*) AS n
               FROM pending_articles
               WHERE fetched_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)
               GROUP BY source, day, hour""",
            (f"-{days} days",),
        ).fetchall()
        return [dict(r) for r in rows]


def get_between(start: datetime, end: datetime, category: str | None = None,
                limit: int = 100) -> list[dict]:
    """Articles fetched within [start, end], oldest-first.

    Unlike get_unprocessed this ignores the `processed` flag: the cycle marks
    rows processed on its own 6-hourly schedule, and a volatility alert must see
    the same window regardless of whether a cycle happened to run in between.
    Both bounds are UTC; stored timestamps are ISO-8601 UTC (naive for
    pre-migration rows, which compare correctly against the same prefix).

    When the window holds more than `limit` rows the *newest* are kept: the
    caller is headlines.candidates during a burst, and the articles nearest the
    move are the ones worth keeping.
    """
    sql = "SELECT * FROM pending_articles WHERE fetched_at >= ? AND fetched_at <= ?"
    params: list = [start.isoformat(), end.isoformat()]
    if category is not None:
        sql += " AND category = ?"
        params.append(category)
    sql += " ORDER BY fetched_at DESC LIMIT ?"
    params.append(limit)
    with _connection() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in reversed(rows)]


def mark_processed(guids: list[str]) -> None:
    with _connection() as conn:
        conn.executemany(
            "UPDATE pending_articles SET processed = 1 WHERE guid = ?",
            [(g,) for g in guids],
        )


def mark_duplicates(pairs: list[tuple[str, str]]) -> None:
    """Mark each (duplicate_guid, kept_guid) pair's duplicate as processed
    without a cycle ever seeing it, recording which article absorbed it."""
    with _connection() as conn:
        conn.executemany(
            "UPDATE pending_articles SET processed = 1, duplicate_of = ? WHERE guid = ?",
            [(kept, dup) for dup, kept in pairs],
        )


def get_processed_since(category: str, since_iso: str) -> list[dict]:
    """Processed non-duplicate rows fetched at/after since_iso — dedup anchors,
    so a story analyzed last cycle still absorbs copies arriving this cycle."""
    with _connection() as conn:
        rows = conn.execute(
            """SELECT * FROM pending_articles
               WHERE processed = 1 AND duplicate_of IS NULL
                 AND category = ? AND fetched_at >= ?""",
            (category, since_iso),
        ).fetchall()
        return [dict(r) for r in rows]


def record_alert(kind: str, articles: list[dict], message: str) -> int:
    """Log one sent alert and the articles it carried; returns the alert id."""
    with _connection() as conn:
        return _insert_alert(conn, kind, alert_category(articles),
                             datetime.now(timezone.utc).isoformat(), message,
                             [a["guid"] for a in articles])


def recent_alerts(n: int) -> list[dict]:
    with _connection() as conn:
        alerts = [dict(r) for r in conn.execute(
            "SELECT id, kind, sent_at, message FROM alerts WHERE message IS NOT NULL "
            "ORDER BY sent_at DESC LIMIT ?", (n,)).fetchall()]
        for alert in alerts:
            alert["urls"] = [r[0] for r in conn.execute(
                """SELECT p.url FROM alert_articles aa
                   JOIN pending_articles p ON p.guid = aa.guid
                   WHERE aa.alert_id = ? ORDER BY p.fetched_at""", (alert["id"],))]
    return alerts


def article_urls(guids: list[str]) -> list[str]:
    if not guids:
        return []
    with _connection() as conn:
        return [r[0] for r in conn.execute(
            f"SELECT url FROM pending_articles WHERE guid IN ({','.join('?' * len(guids))}) "
            "ORDER BY fetched_at", guids)]


def get_alerted_guids(guids: list[str], kind: str) -> set[str]:
    """Subset of guids already carried by an alert of this kind."""
    if not guids:
        return set()
    with _connection() as conn:
        marks = ",".join("?" * len(guids))
        rows = conn.execute(
            f"""SELECT DISTINCT aa.guid FROM alert_articles aa
                JOIN alerts a ON a.id = aa.alert_id
                WHERE a.kind = ? AND aa.guid IN ({marks})""",
            (kind, *guids),
        ).fetchall()
        return {r[0] for r in rows}


def get_unclassified() -> list[dict]:
    """Return unprocessed rows with NULL category — input for haiku classification."""
    with _connection() as conn:
        rows = conn.execute(
            "SELECT * FROM pending_articles WHERE processed = 0 AND category IS NULL "
            "ORDER BY COALESCE(published, fetched_at)"
        ).fetchall()
        return [dict(r) for r in rows]


def update_category(guid: str, category: str) -> None:
    with _connection() as conn:
        conn.execute(
            "UPDATE pending_articles SET category = ? WHERE guid = ?",
            (category, guid),
        )


def get_untriaged(limit: int) -> list[dict]:
    """Unprocessed rows with no triage bucket yet, oldest first — input for
    the poller's triage pass and the cycle-time backstop."""
    with _connection() as conn:
        rows = conn.execute(
            "SELECT * FROM pending_articles WHERE processed = 0 AND bucket IS NULL "
            "ORDER BY COALESCE(published, fetched_at) LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def record_haiku_usage(tag: str, input_tokens: int, output_tokens: int) -> None:
    """Accumulate one Haiku call's token usage into the per-(UTC day, tag)
    counters — the cost record for per-article call sites like triage."""
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _connection() as conn:
        conn.execute(
            """INSERT INTO haiku_usage (day, tag, calls, input_tokens, output_tokens)
               VALUES (?, ?, 1, ?, ?)
               ON CONFLICT(day, tag) DO UPDATE SET
                 calls = calls + 1,
                 input_tokens = input_tokens + excluded.input_tokens,
                 output_tokens = output_tokens + excluded.output_tokens""",
            (day, tag, input_tokens, output_tokens),
        )


def get_haiku_usage(days: int = 7) -> list[dict]:
    """Recent per-(day, tag) Haiku token totals, newest first."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    with _connection() as conn:
        rows = conn.execute(
            "SELECT * FROM haiku_usage WHERE day >= ? ORDER BY day DESC, tag",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]


def update_triage(guid: str, category: str, bucket: str, salience: float) -> None:
    """Record one triage verdict. Sets category too: triage supersedes both
    the source-config hint and the old category-only classifier."""
    with _connection() as conn:
        conn.execute(
            "UPDATE pending_articles SET category = ?, bucket = ?, salience = ? "
            "WHERE guid = ?",
            (category, bucket, salience, guid),
        )


def search_articles(
    keyword: str,
    category: str | None = None,
    limit: int = 5,
) -> list[dict]:
    """Case-insensitive LIKE search over title and body across all ingested articles
    (regardless of `processed`). Returns rows newest-first."""
    if not keyword.strip():
        return []
    pattern = f"%{keyword.strip()}%"
    sql = ("SELECT guid, published, fetched_at FROM pending_articles "
           "WHERE (title LIKE ? OR body LIKE ?)")
    params: list = [pattern, pattern]
    if category is not None:
        sql += " AND category = ?"
        params.append(category)
    with _connection() as conn:
        hits = [dict(r) for r in conn.execute(sql, params).fetchall()]
        # `published` mixes ISO and RFC-822 strings, so SQL cannot order it.
        hits.sort(key=article_ts, reverse=True)
        guids = [h["guid"] for h in hits[:limit]]
        rows = conn.execute(
            "SELECT guid, source, title, url, published, body, fetched_at, category "
            f"FROM pending_articles WHERE guid IN ({','.join('?' * len(guids))})",
            guids,
        ).fetchall()
    by_guid = {r["guid"]: dict(r) for r in rows}
    return [by_guid[g] for g in guids]


def _without_tracking(url: str) -> str:
    parts = urlsplit(url)
    query = "&".join(p for p in parts.query.split("&") if p and not p.startswith("utm_"))
    return urlunsplit(parts._replace(query=query))


def articles_by_url(urls: list[str]) -> dict[str, dict]:
    keys = {url: _without_tracking(url) for url in urls}
    if not keys:
        return {}
    exact = sorted(set(keys) | set(keys.values()))
    tracked = [re.sub(r"[*?\[]", r"[\g<0>]", key) + "[?&]utm_*" for key in set(keys.values())]
    sql = ("SELECT source, title, url, published, fetched_at FROM pending_articles "
           f"WHERE url IN ({','.join('?' * len(exact))})" + " OR url GLOB ?" * len(tracked)
           + " ORDER BY fetched_at")
    with _connection() as conn:
        rows = [dict(r) for r in conn.execute(sql, [*exact, *tracked]).fetchall()]
    by_key: dict[str, dict] = {}
    for row in rows:
        by_key.setdefault(_without_tracking(row["url"]), row)
    return {url: by_key[key] for url, key in keys.items() if key in by_key}
