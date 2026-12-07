from datetime import datetime, timezone

from newsparser.scripts import normalize_published
from newsparser.store.sqlite import (
    init_db, is_seen, mark_seen, insert_article, get_unprocessed,
    mark_processed, record_alert, get_alerted_guids, get_unclassified, update_category,
    get_between, search_articles, articles_by_url, _connection,
)

def test_init_db_creates_tables():
    # 두 번 호출해도 오류 없어야 함
    init_db()

def test_is_seen_false_for_new_guid():
    assert is_seen("guid-1") is False

def test_mark_seen_and_is_seen():
    mark_seen("guid-1")
    assert is_seen("guid-1") is True

def test_insert_article_and_get_unprocessed():
    insert_article("guid-1", "Reuters", "Test Title", "https://example.com", "2026-05-05T00:00:00", "body text")
    rows = get_unprocessed()
    assert len(rows) == 1
    assert rows[0]["guid"] == "guid-1"
    assert rows[0]["source"] == "Reuters"
    assert rows[0]["processed"] == 0

def test_insert_duplicate_is_ignored():
    insert_article("guid-1", "Reuters", "Title", "https://example.com", None, "body")
    insert_article("guid-1", "Reuters", "Title", "https://example.com", None, "body")
    assert len(get_unprocessed()) == 1

def test_mark_processed():
    insert_article("guid-1", "Reuters", "Title", "https://example.com", None, "body")
    insert_article("guid-2", "Reuters", "Title 2", "https://example2.com", None, "body")
    mark_processed(["guid-1"])
    rows = get_unprocessed()
    assert len(rows) == 1
    assert rows[0]["guid"] == "guid-2"

def test_record_alert_logs_alert_and_articles():
    insert_article("guid-1", "Reuters", "T1", "https://e.com/1", None, "b", category="markets")
    insert_article("guid-2", "FT", "T2", "https://e.com/2", None, "b", category="tech")
    arts = [{"guid": "guid-1", "category": "markets"}, {"guid": "guid-2", "category": "tech"}]
    alert_id = record_alert("breaking", arts, "⚡ Breaking")
    with _connection() as conn:
        row = conn.execute("SELECT kind, category, message, backfilled FROM alerts WHERE id = ?",
                           (alert_id,)).fetchone()
        guids = {r[0] for r in conn.execute(
            "SELECT guid FROM alert_articles WHERE alert_id = ?", (alert_id,))}
    assert tuple(row) == ("breaking", "both", "⚡ Breaking", 0)
    assert guids == {"guid-1", "guid-2"}


def test_get_alerted_guids_filters_by_kind():
    record_alert("breaking", [{"guid": "g1", "category": "tech"}], "b")
    record_alert("spike", [{"guid": "g2", "category": None}], "s")
    assert get_alerted_guids(["g1", "g2", "g3"], "breaking") == {"g1"}
    assert get_alerted_guids(["g1", "g2", "g3"], "spike") == {"g2"}
    assert get_alerted_guids([], "breaking") == set()


def test_record_alert_category_rules():
    from newsparser.store.sqlite import alert_category
    assert alert_category([{"category": "tech"}, {"category": "tech"}]) == "tech"
    assert alert_category([{"category": "markets"}, {"category": None}]) == "markets"
    assert alert_category([{"category": None}]) is None


def test_init_db_migrates_legacy_alerted_column():
    """Pre-alerts DBs carry pending_articles.alerted. init_db moves alerted=1
    rows into alerts (grouped by fetch-time gap, backfilled=1) and drops the
    column — the flag's history must survive the drop."""
    import sqlite3, os
    with sqlite3.connect(os.environ["DB_PATH"]) as conn:
        conn.execute("ALTER TABLE pending_articles ADD COLUMN alerted INTEGER DEFAULT 0")
        rows = [("a1", "S1", "2026-05-18T17:43:00", "tech", 1),
                ("a2", "S2", "2026-05-18T17:53:00", "markets", 1),
                ("b1", "S1", "2026-05-19T22:01:00", "tech", 1),
                ("n1", "S1", "2026-05-19T22:02:00", "tech", 0)]
        conn.executemany(
            "INSERT INTO pending_articles (guid, source, title, url, fetched_at, category, alerted) "
            "VALUES (?, ?, 't', 'u', ?, ?, ?)", rows)
    init_db()
    init_db()  # second run is a no-op
    with sqlite3.connect(os.environ["DB_PATH"]) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pending_articles)")]
        alerts = conn.execute(
            "SELECT id, kind, category, sent_at, backfilled FROM alerts ORDER BY id").fetchall()
        members = conn.execute(
            "SELECT alert_id, guid FROM alert_articles ORDER BY alert_id, guid").fetchall()
    assert "alerted" not in cols
    assert [(k, c, b) for _, k, c, _, b in alerts] == [("breaking", "both", 1), ("breaking", "tech", 1)]
    assert alerts[0][3] == "2026-05-18T17:53:00+00:00"
    assert members == [(alerts[0][0], "a1"), (alerts[0][0], "a2"), (alerts[1][0], "b1")]


def test_init_db_adds_category_column_idempotent():
    # init_db is idempotent — running twice should not raise
    init_db()
    init_db()
    import sqlite3, os
    with sqlite3.connect(os.environ["DB_PATH"]) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pending_articles)").fetchall()]
    assert "category" in cols


def test_insert_article_with_category():
    insert_article("g1", "Reuters", "Title", "https://x.com", None, "body", category="markets")
    rows = get_unprocessed()
    assert rows[0]["category"] == "markets"


def test_insert_article_default_category_is_null():
    insert_article("g1", "HN", "Title", "https://x.com", None, "body")
    rows = get_unprocessed()
    assert rows[0]["category"] is None


def test_get_unprocessed_filters_by_category():
    insert_article("g1", "S1", "T1", "https://x.com/1", None, "b", category="tech")
    insert_article("g2", "S2", "T2", "https://x.com/2", None, "b", category="markets")
    insert_article("g3", "S3", "T3", "https://x.com/3", None, "b")  # NULL
    tech = get_unprocessed(category="tech")
    assert len(tech) == 1
    assert tech[0]["guid"] == "g1"
    markets = get_unprocessed(category="markets")
    assert len(markets) == 1
    assert markets[0]["guid"] == "g2"


def _store_raw_published(guid, source, published):
    insert_article(guid, source, "T", "u", None, "b")
    with _connection() as conn:
        conn.execute("UPDATE pending_articles SET published = ? WHERE guid = ?", (published, guid))


def _published():
    with _connection() as conn:
        return {r["guid"]: r["published"]
                for r in conn.execute("SELECT guid, published FROM pending_articles")}


def test_insert_article_stores_published_as_utc_iso():
    insert_article("naive-kst", "연합인포맥스", "T", "u", "2026-07-05 11:58:29", "b")
    insert_article("rfc-gmt", "Bloomberg Markets", "T", "u", "Sun, 05 Jul 2026 10:17:44 GMT", "b")
    insert_article("rfc-kst", "매일경제", "T", "u", "Sun, 05 Jul 2026 18:02:01 +09:00", "b")
    insert_article("iso-utc", "Yahoo Finance", "T", "u", "2026-07-05T08:00:00Z", "b")
    insert_article("naive-other", "Reuters", "T", "u", "2026-07-05 11:58:29", "b")
    insert_article("garbage", "Reuters", "T", "u", "yesterday", "b")
    insert_article("missing", "Reuters", "T", "u", None, "b")

    assert _published() == {
        "naive-kst": "2026-07-05T02:58:29+00:00",
        "rfc-gmt": "2026-07-05T10:17:44+00:00",
        "rfc-kst": "2026-07-05T09:02:01+00:00",
        "iso-utc": "2026-07-05T08:00:00+00:00",
        "naive-other": "2026-07-05T11:58:29+00:00",
        "garbage": "yesterday",
        "missing": None,
    }


def test_get_unprocessed_orders_raw_mixed_date_formats_chronologically():
    _store_raw_published("naive-kst", "연합인포맥스", "2026-07-05 11:58:29")
    _store_raw_published("rfc-gmt", "Bloomberg Markets", "Sun, 05 Jul 2026 10:17:44 GMT")
    _store_raw_published("rfc-kst", "매일경제", "Sun, 05 Jul 2026 18:02:01 +09:00")
    _store_raw_published("iso-utc", "Yahoo Finance", "2026-07-05T08:00:00Z")

    assert [r["guid"] for r in get_unprocessed()] == ["naive-kst", "iso-utc", "rfc-kst", "rfc-gmt"]


def test_normalize_published_script_rewrites_raw_rows_only_with_apply(capsys):
    _store_raw_published("naive-kst", "연합인포맥스", "2026-07-05 11:58:29")
    _store_raw_published("rfc-kst", "매일경제", "Sun, 05 Jul 2026 18:02:01 +09:00")
    _store_raw_published("garbage", "Reuters", "yesterday")
    insert_article("already", "Reuters", "T", "u", "2026-07-05T08:00:00Z", "b")
    raw = _published()

    normalize_published.main(apply=False)
    assert _published() == raw
    assert "2 would be rewritten" in capsys.readouterr().out

    normalize_published.main(apply=True)
    assert _published() == {
        "naive-kst": "2026-07-05T02:58:29+00:00",
        "rfc-kst": "2026-07-05T09:02:01+00:00",
        "garbage": "yesterday",
        "already": "2026-07-05T08:00:00+00:00",
    }
    assert "2 rewritten" in capsys.readouterr().out
    assert [r["guid"] for r in get_unprocessed()][:3] == ["naive-kst", "already", "rfc-kst"]


def test_get_unprocessed_no_filter_returns_all():
    insert_article("g1", "S1", "T1", "https://x.com/1", None, "b", category="tech")
    insert_article("g2", "S2", "T2", "https://x.com/2", None, "b")
    assert len(get_unprocessed()) == 2


def test_get_unclassified_returns_only_null_category():
    insert_article("g1", "S1", "T1", "https://x.com/1", None, "b", category="tech")
    insert_article("g2", "S2", "T2", "https://x.com/2", None, "b")  # NULL
    rows = get_unclassified()
    assert len(rows) == 1
    assert rows[0]["guid"] == "g2"


def test_update_category():
    insert_article("g1", "S1", "T1", "https://x.com/1", None, "b")
    update_category("g1", "tech")
    rows = get_unprocessed()
    assert rows[0]["category"] == "tech"


def _at(guid: str, fetched_at: str, category: str = "markets") -> None:
    insert_article(guid, "S", f"T{guid}", f"https://x.com/{guid}", None, "b",
                   category=category)
    with _connection() as conn:
        conn.execute("UPDATE pending_articles SET fetched_at=? WHERE guid=?",
                     (fetched_at, guid))


def test_get_between_filters_window_and_category():
    _at("before", "2026-07-28T05:00:00+00:00")
    _at("inside", "2026-07-28T05:40:00+00:00")
    _at("after", "2026-07-28T06:30:00+00:00")
    _at("wrongcat", "2026-07-28T05:45:00+00:00", category="tech")
    rows = get_between(
        datetime(2026, 7, 28, 5, 30, tzinfo=timezone.utc),
        datetime(2026, 7, 28, 6, 0, tzinfo=timezone.utc),
        category="markets",
    )
    assert [r["guid"] for r in rows] == ["inside"]


def test_get_between_ignores_processed_flag():
    _at("g1", "2026-07-28T05:40:00+00:00")
    mark_processed(["g1"])
    rows = get_between(
        datetime(2026, 7, 28, 5, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 28, 6, 0, tzinfo=timezone.utc),
    )
    assert [r["guid"] for r in rows] == ["g1"]


def test_get_between_matches_naive_legacy_timestamps():
    """Pre-migration rows stored fetched_at without a UTC offset; both forms are
    UTC and compare correctly on their shared prefix."""
    _at("legacy", "2026-07-28T05:40:00")
    rows = get_between(
        datetime(2026, 7, 28, 5, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 28, 6, 0, tzinfo=timezone.utc),
    )
    assert [r["guid"] for r in rows] == ["legacy"]


def test_get_between_caps_to_newest_rows_oldest_first():
    """Truncation must drop the *oldest* rows: in a burst the headlines nearest
    the move are the ones headlines.candidates needs to see."""
    for i in range(5):
        _at(f"g{i}", f"2026-07-28T05:4{i}:00+00:00")
    rows = get_between(
        datetime(2026, 7, 28, 5, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 28, 6, 0, tzinfo=timezone.utc),
        limit=3,
    )
    assert [r["guid"] for r in rows] == ["g2", "g3", "g4"]


def test_feed_health_roundtrip():
    from newsparser.store.sqlite import get_failing_feeds, record_feed_failure, record_feed_ok

    for _ in range(3):
        record_feed_failure("중앙일보", "HTTP 404")
    record_feed_failure("한겨레", "timeout")
    record_feed_ok("매일경제")

    failing = get_failing_feeds(min_consecutive=3)
    assert [r["source"] for r in failing] == ["중앙일보"]
    assert failing[0]["consecutive_failures"] == 3
    assert failing[0]["last_error"] == "HTTP 404"

    # 성공하면 카운터 리셋
    record_feed_ok("중앙일보")
    assert get_failing_feeds(min_consecutive=1) == [{"source": "한겨레", "last_ok": None,
                                                    "consecutive_failures": 1, "last_error": "timeout"}]
    row = [r for r in get_failing_feeds(min_consecutive=0) if r["source"] == "중앙일보"][0]
    assert row["consecutive_failures"] == 0
    assert row["last_ok"] is not None



def test_search_articles_orders_by_parsed_publish_date_across_formats():
    insert_article("jul", "Fed", "AI speech", "https://e/1", "Wed, 8 Jul 2026 18:00:00 GMT", "b")
    insert_article("dec", "Reuters", "AI chips", "https://e/2", "2026-12-05T09:00:00+00:00", "b")
    insert_article("sep", "MK", "AI 투자", "https://e/3", "Wed, 30 Sep 2026 23:39:23 +09:00", "b")
    insert_article("nov", "Bloomberg", "AI deal", "https://e/4", "Mon, 2 Nov 2026 01:00:00 GMT", "b")
    insert_article("other", "Reuters", "Oil", "https://e/5", "2026-12-06T00:00:00+00:00", "b")

    assert [r["guid"] for r in search_articles("AI", limit=3)] == ["dec", "nov", "sep"]
    assert search_articles("nothing-matches") == []


def test_articles_by_url_ignores_utm_parameters_on_either_side():
    insert_article("g1", "GeekNews", "Mirage", "https://news.hada.io/topic?id=1&utm_source=geeknews",
                   "2026-12-06T16:35:19+00:00", None)
    insert_article("g2", "Reuters", "NSA", "https://r.com/a", "2026-12-06T00:00:00+00:00", None)

    found = articles_by_url([
        "https://news.hada.io/topic?id=1",
        "https://r.com/a?utm_medium=rss",
        "https://news.hada.io/topic?id=12",
        "https://news.hada.io/rss/news",
    ])

    assert {url: row["title"] for url, row in found.items()} == {
        "https://news.hada.io/topic?id=1": "Mirage",
        "https://r.com/a?utm_medium=rss": "NSA",
    }
