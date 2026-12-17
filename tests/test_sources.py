import textwrap
from pathlib import Path
from newsparser.collector.sources import load_sources, Source


def test_load_sources_parses_table(tmp_path):
    md = textwrap.dedent("""\
        # Sources

        | Name | RSS URL | Tier | Category | Paywall |
        |------|---------|------|----------|---------|
        | Reuters | https://feeds.reuters.com/reuters/topNews | international | markets | no |
        | Financial Times | https://www.ft.com/rss/home | international | markets | yes |
    """)
    p = tmp_path / "sources.md"
    p.write_text(md)
    sources = load_sources(str(p))
    assert len(sources) == 2
    assert sources[0].name == "Reuters"
    assert sources[0].rss_url == "https://feeds.reuters.com/reuters/topNews"
    assert sources[0].tier == "international"
    assert sources[0].category == "markets"
    assert sources[0].paywall is False
    assert sources[1].paywall is True


def test_load_sources_blank_category_is_none(tmp_path):
    md = textwrap.dedent("""\
        | Name | RSS URL | Tier | Category | Paywall |
        |------|---------|------|----------|---------|
        | Hacker News | https://news.ycombinator.com/rss | tech |  | no |
    """)
    p = tmp_path / "sources.md"
    p.write_text(md)
    sources = load_sources(str(p))
    assert len(sources) == 1
    assert sources[0].category is None


def test_load_sources_skips_separator_rows(tmp_path):
    md = textwrap.dedent("""\
        | Name | RSS URL | Tier | Category | Paywall |
        |------|---------|------|----------|---------|
        | Reuters | https://feeds.reuters.com/reuters/topNews | international | markets | no |
    """)
    p = tmp_path / "sources.md"
    p.write_text(md)
    sources = load_sources(str(p))
    assert len(sources) == 1


def test_load_sources_handles_legacy_layout_without_category(tmp_path):
    """If the Category column is absent, sources still load with category=None."""
    md = textwrap.dedent("""\
        | Name | RSS URL | Tier | Paywall |
        |------|---------|------|---------|
        | Reuters | https://feeds.reuters.com/reuters/topNews | international | no |
    """)
    p = tmp_path / "sources.md"
    p.write_text(md)
    sources = load_sources(str(p))
    assert len(sources) == 1
    assert sources[0].category is None


def test_poll_source_passes_category_to_insert():
    from unittest.mock import patch, MagicMock
    from newsparser.collector.poller import poll_source

    fake_entry = MagicMock()
    fake_entry.id = "guid-x"
    fake_entry.link = "https://example.com/x"
    fake_entry.title = "Hello"
    fake_entry.published = "2026-05-07T00:00:00"
    fake_entry.published_parsed = None
    fake_entry.updated_parsed = None
    fake_entry.summary = "summary"

    fake_feed = MagicMock()
    fake_feed.entries = [fake_entry]

    src = Source(name="OpenAI Blog", rss_url="https://openai.com/rss",
                 tier="international", paywall=False, category="tech")

    with patch("newsparser.collector.poller._fetch_feed", return_value=b""), \
         patch("newsparser.collector.poller.feedparser.parse", return_value=fake_feed), \
         patch("newsparser.collector.poller.fetch_body", return_value="body"), \
         patch("newsparser.collector.poller.insert_article") as mock_insert:
        poll_source(src)

    mock_insert.assert_called_once()
    _, kwargs = mock_insert.call_args
    args = mock_insert.call_args[0]
    assert "category" in mock_insert.call_args.kwargs or len(args) >= 7
    if "category" in mock_insert.call_args.kwargs:
        assert mock_insert.call_args.kwargs["category"] == "tech"
    else:
        assert args[6] == "tech"


def test_poll_source_skips_stale_backfill():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch, MagicMock
    from newsparser.collector.poller import poll_source

    def entry(guid, published_dt):
        e = MagicMock()
        e.id = guid
        e.link = f"https://example.com/{guid}"
        e.title = guid
        e.published = published_dt.isoformat()
        e.published_parsed = published_dt.utctimetuple()
        e.updated_parsed = None
        e.summary = "summary"
        return e

    now = datetime.now(timezone.utc)
    stale = entry("guid-old", now - timedelta(days=30))
    fresh = entry("guid-new", now - timedelta(hours=1))

    fake_feed = MagicMock()
    fake_feed.entries = [stale, fresh]

    src = Source(name="OpenAI Blog", rss_url="https://openai.com/news/rss.xml",
                 tier="international", paywall=False, category="tech")

    with patch("newsparser.collector.poller._fetch_feed", return_value=b""), \
         patch("newsparser.collector.poller.feedparser.parse", return_value=fake_feed), \
         patch("newsparser.collector.poller.fetch_body", return_value="body") as mock_fetch, \
         patch("newsparser.collector.poller.insert_article") as mock_insert, \
         patch("newsparser.collector.poller.is_seen", return_value=False), \
         patch("newsparser.collector.poller.mark_seen") as mock_seen:
        new = poll_source(src)

    assert [a["guid"] for a in new] == ["guid-new"]
    mock_insert.assert_called_once()
    assert mock_insert.call_args[0][0] == "guid-new"
    # stale entry is marked seen but never scraped
    assert mock_seen.call_args_list[0][0][0] == "guid-old"
    mock_fetch.assert_called_once_with("https://example.com/guid-new")


def test_poll_source_records_feed_health():
    from unittest.mock import patch, MagicMock
    from newsparser.collector.poller import poll_source
    from newsparser.store.sqlite import get_failing_feeds

    src = Source(name="중앙일보", rss_url="https://rss.joins.com/dead.xml",
                 tier="domestic", paywall=False, category="markets")

    # fetch 실패 → failure 기록
    with patch("newsparser.collector.poller._fetch_feed", side_effect=OSError("boom")):
        assert poll_source(src) == []
    # 200이지만 엔트리 0건 → failure 기록
    empty = MagicMock()
    empty.entries = []
    with patch("newsparser.collector.poller._fetch_feed", return_value=b""), \
         patch("newsparser.collector.poller.feedparser.parse", return_value=empty):
        assert poll_source(src) == []
    assert get_failing_feeds(min_consecutive=2)[0]["source"] == "중앙일보"

    # 엔트리가 돌아오면 카운터 리셋
    entry = MagicMock()
    entry.id = "g1"
    entry.link = "https://example.com/g1"
    entry.title = "t"
    entry.published = "2026-08-03T00:00:00"
    entry.published_parsed = None
    entry.updated_parsed = None
    entry.summary = "s"
    ok = MagicMock()
    ok.entries = [entry]
    with patch("newsparser.collector.poller._fetch_feed", return_value=b""), \
         patch("newsparser.collector.poller.feedparser.parse", return_value=ok), \
         patch("newsparser.collector.poller.fetch_body", return_value="body"), \
         patch("newsparser.collector.poller.insert_article"):
        poll_source(src)
    assert get_failing_feeds(min_consecutive=1) == []


def test_fetch_feed_uses_per_host_ua_override():
    from unittest.mock import patch, MagicMock
    from newsparser.collector.poller import USER_AGENT, _fetch_feed

    resp = MagicMock()
    resp.content = b"<rss/>"
    with patch("newsparser.collector.poller.requests.get", return_value=resp) as mock_get:
        _fetch_feed("https://news.ycombinator.com/rss")
        _fetch_feed("https://www.hankyung.com/feed/all-news")

    hn_ua = mock_get.call_args_list[0].kwargs["headers"]["User-Agent"]
    hk_ua = mock_get.call_args_list[1].kwargs["headers"]["User-Agent"]
    # HN 419s on browser-like agents; hankyung's WAF needs exactly the stub.
    assert "Mozilla" not in hn_ua
    assert hk_ua == USER_AGENT


def test_load_sources_preserves_query_string_url(tmp_path):
    """Yahoo's working endpoint carries ?s=^GSPC,^IXIC,^DJI&region=... — the
    table parser must not truncate at the '?', ',' or '&'."""
    url = ("https://feeds.finance.yahoo.com/rss/2.0/headline"
           "?s=^GSPC,^IXIC,^DJI&region=US&lang=en-US")
    md = textwrap.dedent(f"""\
        | Name | RSS URL | Tier | Category | Paywall |
        |------|---------|------|----------|---------|
        | Yahoo Finance | {url} | international | markets | no |
    """)
    p = tmp_path / "sources.md"
    p.write_text(md)
    sources = load_sources(str(p))
    assert len(sources) == 1
    assert sources[0].rss_url == url


def test_repo_sources_yahoo_endpoint_is_not_the_dead_index_feed():
    """The news/rssindex path 404s; guard against it creeping back in."""
    yahoo = [s for s in load_sources("sources.md") if s.name == "Yahoo Finance"]
    assert len(yahoo) == 1
    assert "news/rssindex" not in yahoo[0].rss_url


def test_load_sources_reads_kind_column(tmp_path):
    md = textwrap.dedent("""\
        | Name | RSS URL | Tier | Category | Paywall | Kind |
        |------|---------|------|----------|---------|------|
        | OpenAI Blog | https://openai.com/news/rss.xml | international | tech | no |  |
        | Anthropic News | https://www.anthropic.com/news | international | tech | no | html-index |
        | Typo'd | https://example.com/news | international | tech | no | html index |
    """)
    p = tmp_path / "sources.md"
    p.write_text(md)
    sources = load_sources(str(p))
    # blank Kind is plain RSS; an unknown kind is dropped rather than polled as a feed
    assert [(s.name, s.kind) for s in sources] == [
        ("OpenAI Blog", "rss"),
        ("Anthropic News", "html-index"),
    ]


def test_load_sources_defaults_kind_without_the_column(tmp_path):
    md = textwrap.dedent("""\
        | Name | RSS URL | Tier | Category | Paywall |
        |------|---------|------|----------|---------|
        | OpenAI Blog | https://openai.com/news/rss.xml | international | tech | no |
    """)
    p = tmp_path / "sources.md"
    p.write_text(md)
    assert load_sources(str(p))[0].kind == "rss"


def test_poll_source_scrapes_html_index_instead_of_parsing_a_feed():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from newsparser.collector.poller import poll_source

    # dated relative to now, or the tile would age past MAX_AGE_DAYS and the
    # insert this asserts on would stop happening
    listed = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%b %d, %Y")
    html = (
        '<article data-listing-row="1">'
        f'<time>{listed}</time>'
        '<h3><a href="/news/roadshow-launch">Roadshow</a></h3><p>Summary.</p>'
        '</article>'
    )
    src = Source(name="Anthropic News", rss_url="https://www.anthropic.com/news",
                 tier="international", paywall=False, category="tech",
                 kind="html-index")

    with patch("newsparser.collector.poller._fetch_feed",
               return_value=html.encode()), \
         patch("newsparser.collector.poller.feedparser.parse") as mock_feedparser, \
         patch("newsparser.collector.poller.fetch_body", return_value="body"), \
         patch("newsparser.collector.poller.is_seen", return_value=False), \
         patch("newsparser.collector.poller.mark_seen"), \
         patch("newsparser.collector.poller.insert_article") as mock_insert:
        new = poll_source(src)

    mock_feedparser.assert_not_called()
    assert [a["guid"] for a in new] == ["https://www.anthropic.com/news/roadshow-launch"]
    args = mock_insert.call_args[0]
    assert args[0] == "https://www.anthropic.com/news/roadshow-launch"  # guid = post URL
    assert args[3] == "https://www.anthropic.com/news/roadshow-launch"  # url
    assert mock_insert.call_args.kwargs["category"] == "tech"


def test_poll_source_uses_updated_when_an_atom_entry_has_no_published():
    from unittest.mock import patch
    from newsparser.collector.poller import poll_source

    atom = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>tag:example.com,2026:release/1</id>
    <link href="https://example.com/releases/1"/>
    <title>v1</title>
    <updated>2026-12-04T19:25:32Z</updated>
  </entry>
</feed>"""
    src = Source(name="Claude Code Releases", rss_url="https://example.com/releases.atom",
                 tier="international", paywall=True, category="tech")

    with patch("newsparser.collector.poller._fetch_feed", return_value=atom), \
         patch("newsparser.collector.poller._is_stale", return_value=False), \
         patch("newsparser.collector.poller.is_seen", return_value=False), \
         patch("newsparser.collector.poller.mark_seen"), \
         patch("newsparser.collector.poller.record_feed_ok"), \
         patch("newsparser.collector.poller.insert_article") as mock_insert:
        poll_source(src)

    assert mock_insert.call_args.args[4] == "2026-12-04T19:25:32Z"


def test_poll_source_falls_back_to_feed_content_when_the_page_scrape_fails():
    from unittest.mock import patch
    from newsparser.collector.poller import poll_source

    paragraphs = "".join(
        f"<p>Paragraph {i} of the full article text carried in the feed itself.</p>"
        for i in range(8)
    )
    rss = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <item>
      <guid>https://example.com/?p=1</guid>
      <link>https://example.com/a</link>
      <title>Bots outnumber humans</title>
      <description>Short teaser.</description>
      <content:encoded><![CDATA[{paragraphs}]]></content:encoded>
    </item>
  </channel>
</rss>""".encode()
    src = Source(name="MIT Technology Review", rss_url="https://example.com/feed/",
                 tier="tech", paywall=False)

    with patch("newsparser.collector.poller._fetch_feed", return_value=rss), \
         patch("newsparser.collector.poller.fetch_body", return_value=None), \
         patch("newsparser.collector.poller.is_seen", return_value=False), \
         patch("newsparser.collector.poller.mark_seen"), \
         patch("newsparser.collector.poller.record_feed_ok"), \
         patch("newsparser.collector.poller.insert_article") as mock_insert:
        poll_source(src)

    body = mock_insert.call_args.args[5]
    assert "Paragraph 7 of the full article text" in body
    assert "<p>" not in body


def test_poll_source_keeps_the_summary_when_scrape_fails_and_feed_has_no_content():
    from unittest.mock import patch
    from newsparser.collector.poller import poll_source

    rss = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <guid>https://example.com/b</guid>
      <link>https://example.com/b</link>
      <title>Teaser only</title>
      <description>Short teaser.</description>
    </item>
  </channel>
</rss>"""
    src = Source(name="Example", rss_url="https://example.com/feed/",
                 tier="international", paywall=False, category="tech")

    with patch("newsparser.collector.poller._fetch_feed", return_value=rss), \
         patch("newsparser.collector.poller.fetch_body", return_value=None), \
         patch("newsparser.collector.poller.is_seen", return_value=False), \
         patch("newsparser.collector.poller.mark_seen"), \
         patch("newsparser.collector.poller.record_feed_ok"), \
         patch("newsparser.collector.poller.insert_article") as mock_insert:
        poll_source(src)

    assert mock_insert.call_args.args[5] == "Short teaser."
