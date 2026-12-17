# Sources

| Name | RSS URL | Tier | Category | Paywall | Kind |
|------|---------|------|----------|---------|------|
| 매일경제 | https://www.mk.co.kr/rss/30000001/ | domestic | markets | no | rss |
| 한국경제 | https://www.hankyung.com/feed/all-news | domestic | markets | no | rss |
| 연합인포맥스 | https://news.einfomax.co.kr/rss/allArticle.xml | domestic | markets | no | rss |
| 한겨레 | https://www.hani.co.kr/rss/ | domestic | markets | no | rss |
| Yahoo Finance | https://feeds.finance.yahoo.com/rss/2.0/headline?s=^GSPC,^IXIC,^DJI&region=US&lang=en-US | international | markets | no | rss |
| Financial Times | https://www.ft.com/rss/home | international | markets | yes | rss |
| Federal Reserve | https://www.federalreserve.gov/feeds/press_all.xml | international | markets | no | rss |
| Bloomberg Markets | https://feeds.bloomberg.com/markets/news.rss | international | markets | yes | rss |
| OpenAI Blog | https://openai.com/news/rss.xml | international | tech | no | rss |
| Claude Code Releases | https://github.com/anthropics/claude-code/releases.atom | international | tech | no | rss |
| Google DeepMind Blog | https://deepmind.google/blog/rss.xml | international | tech | no | rss |
| TechCrunch AI | https://techcrunch.com/category/artificial-intelligence/feed/ | international | tech | no | rss |
| Ars Technica | https://feeds.arstechnica.com/arstechnica/index | tech |  | no | rss |
| MIT Technology Review | https://www.technologyreview.com/feed/ | tech |  | no | rss |
| Bloomberg Technology | https://feeds.bloomberg.com/technology/news.rss | tech |  | yes | rss |
| GeekNews | https://news.hada.io/rss/news | domestic | tech | yes | rss |
| Anthropic News | https://www.anthropic.com/news | international | tech | no | html-index |
| Anthropic Research | https://www.anthropic.com/research | international | tech | no | html-index |
| Micron IR | https://investors.micron.com/rss/pressrelease.aspx | international | markets | no | rss |
| CISA Alerts | https://www.cisa.gov/cybersecurity-advisories/alerts.xml | international | tech | no | rss |
| The Hacker News | https://feeds.feedburner.com/TheHackersNews | international | tech | no | rss |
| The Record | https://therecord.media/feed | international | tech | no | rss |
| Pandaily | https://pandaily.com/feed/ | international | tech | no | rss |
| Recode China AI | https://recodechinaai.substack.com/feed | international | tech | no | rss |

Yahoo Finance: `finance.yahoo.com/news/rssindex` went 404 on 2026-10-06 (and had
already stopped serving fresh items around 2026-09-24). The legacy
`feeds.finance.yahoo.com/rss/2.0/headline` endpoint still works; it is scoped by
ticker but `^GSPC,^IXIC,^DJI` returns general US market headlines. It caps at
~19 entries per fetch, far below the old index feed's volume.

Anthropic ships no feed: rss.xml, news/rss.xml, feed.xml, news/feed and
research/rss.xml all 404 (checked 2026-11-12; engineering/rss.xml 308s to
research/rss.xml, which also 404s). Until these two rows existed its
announcements reached us only when someone posted them to Hacker News, which had
missed 17 of the 25 posts then on /news. The rows are its listing pages scraped
into entries instead (`collector/html_index.py`): each tile carries date, title
and summary, and the post URL doubles as the guid a Hacker News item would
carry, so a post that arrives both ways is stored once. /engineering is not
listed separately because engineering posts also appear on the /research index.

GeekNews is not paywalled; `Paywall: yes` is there to stop the poller fetching
its topic pages. news.hada.io answers 403 to the server for every page except the
feed (checked 2026-12-07, any user agent), so a body fetch would hit a blocked
endpoint on each new entry and fall back to the feed summary anyway. With `yes`
the poller stores that summary directly: a Korean excerpt of about 460
characters, cut off with "…". The feed carries no link to the original article,
so a story that also arrives through another source is stored twice under two
guids. The row is a discovery source for titles and timing, not for full text.

Hacker News was removed on 2026-12-07: stories reached it too late for it to be
useful as a discovery source.

Six rows were added on 2026-12-17 to cover three gaps the cycles kept reporting:
company results arriving only through paywalled leads, security stories arriving
only through business-press rewrites without CVE numbers, and Chinese AI labs
arriving only as Bloomberg lead sentences. Each was fetched with the poller's
own agent and body scraper from a dev machine (not from the server, which some
hosts treat differently, as GeekNews shows), so `feed_health` is the check after
deploy. Measured that day:

- Micron IR: about 4 releases a month; the page scrapes to 5,400-8,600
  characters, and a results release carries revenue, net income and EPS in its
  text. The feed has no summary, so a failed scrape stores an empty body.
- CISA Alerts: about 4 a week, mostly "CISA Adds N Known Exploited
  Vulnerabilities to Catalog" with the CVE ids in the body. The sibling
  `all.xml` and `ics-advisories.xml` feeds add about 24 Siemens-style ICS
  advisories a week and are deliberately not used. Guids are site-relative
  (`/node/25946`).
- The Hacker News (thehackernews.com, unrelated to the removed Hacker News):
  about 8 a day, 4,000-5,000 characters scraped.
- The Record: 4,500-5,500 characters scraped. The feed holds only the latest 5
  entries, so a long poller outage loses the ones in between.
- Pandaily: about 15 short posts a day (2,100-2,500 characters) on ByteDance,
  DeepSeek and other Chinese labs.
- Recode China AI: about 2 long posts a week (2,700-23,500 characters
  scraped), a roundup of the same labs.

Candidates rejected the same day, with the reason, so they are not retried
blind:

- MSRC Security Update Guide (`api.msrc.microsoft.com/update-guide/rss`): 324
  entries in 7 days, one per CVE, and each page scrapes to 46 characters.
- SEC EDGAR per-company 8-K feed: every title is "8-K - Current report" and the
  filing index page scrapes to nothing. Micron IR carries the same release.
- NVD: `nvd-rss.xml` is 404; only the API remains.
- TrendForce (`trendforce.com/news/feed/`): answers 200 but its newest entry is
  dated 2026-07-01. DRAM and NAND contract prices still have no source.
- DIGITIMES: paywalled, pages scrape to 245-293 characters. EE Times: the page
  scrape hung for over a minute, and `fetch_body` has no timeout.
- TechNode, Synced, Rest of World: feed 403. KrASIA, DRAMeXchange and DeepSeek's
  API docs: the guessed feed paths 404.
- BleepingComputer: feed works, pages scrape to nothing.

MIT Technology Review pages scrape to nothing (0 characters on 3 of 3, checked
2026-12-17), which is why its stored bodies were the 330-character feed summary.
The feed itself carries the full article in `content:encoded` (5,400 characters
median), so the poller now falls back to that before the summary whenever the
page scrape fails.
