# newsparser/scripts/run_cycle.py
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

from newsparser.bot.sender import send_long_message
from newsparser.claude.api import ask_claude
from newsparser.claude.input_builder import build_input_file
from newsparser.claude.runner import ClaudeError, ClaudeKilled
from newsparser.classifier import CATEGORIES
from newsparser.collector.sources import load_sources
from newsparser.dedup import dedupe_pending
from newsparser.market import snapshot as market_snapshot
from newsparser.market import store as market_store
from newsparser.prompts import system_prompt
from newsparser.scheduler.reports import previous_report
from newsparser.scripts import apply_graph, fetch_market_daily
from newsparser.store.sqlite import (
    article_ts,
    get_failing_feeds,
    get_unprocessed,
    get_untriaged,
    mark_processed,
    update_triage,
)
from newsparser import triage
from newsparser.scheduler.workspace import ensure_workspace
from newsparser.ignore import load_ignore

logger = logging.getLogger(__name__)

_KST = ZoneInfo("Asia/Seoul")

_CYCLE_ITEM_RE = re.compile(r"^\s*[•\-\*]\s*\(중요도\s*([0-9]*\.?[0-9]+)\)\s*(.+)$")

# Max articles fed to one category run. A failed run never reaches the
# mark_processed step below, so its articles stay pending and the next
# slot's input file is strictly larger — without a cap a single failure
# compounds into a permanent outage (tech stalled 5 days behind a growing
# backlog while markets, which never failed, kept running). Capping bounds the
# input so a backlog drains over successive cycles instead of guaranteeing the
# next run fails too. Oldest-first (get_unprocessed orders by published), so
# nothing is dropped — only deferred. ~20x normal per-slot volume. Raised from 60
# when the headless `claude -p` run became a single API call that takes the
# whole input in one message.
CYCLE_MAX_ARTICLES = 120

# Articles older than this at cycle time are retired unanalyzed: a week-old
# story is no longer "새 소식", and a backlog of them starves fresh news out of
# the CYCLE_MAX_ARTICLES cap for days. Mirrors the poller's MAX_AGE_DAYS — an
# article too old to collect today is too old to analyze today. Retired rows
# stay in the DB for search/get_between; they just never reach a report.
CYCLE_MAX_AGE_DAYS = 7

# "Success" for a cycle run is a non-blank response, not ask_claude returning —
# a run can come back in seconds with no output (observed 2026-08-05: 16s, no
# report), and treating that as success let mark_processed eat 18 articles
# that then appeared in no report and were never retried. A truncated response
# (max_tokens) raises ClaudeError instead. Retry the call (fresh timeout each
# attempt) and, if it still yields no report, raise so the articles stay
# pending for the next slot instead of being marked processed.
CYCLE_CLAUDE_ATTEMPTS = 3

# Digest section headers in the report (cycle.md "Report file format").
_SCORED_SECTIONS = ("새 소식", "이어지는 흐름")        # items carry a 중요도 score
_UNSCORED_SECTIONS = ("조용한 영역", "오픈 스레드")     # items have no score
_ALL_SECTIONS = _SCORED_SECTIONS + _UNSCORED_SECTIONS
# Timestamp header line: "사이클 2026-05-08 12:00 KST".
_TIMESTAMP_RE = re.compile(r"^\s*사이클\s+\d{4}-\d{2}-\d{2}.*KST\s*$")
# Indented "엔티티: … / 출처: …" line that follows a scored item.
_META_RE = re.compile(r"^\s*(엔티티|출처)\s*[:：]")
# Any bullet item (used for the score-less quiet/open-thread sections).
_BULLET_RE = re.compile(r"^\s*[•\-\*]\s*(.+)$")

# Section-header matching tolerant of LLM drift. The report (cycle.md) emits bare
# headers, but a stray `## `, `**…**`, a trailing `(3건)` count, a colon, or a
# dropped inner space must still be recognized — otherwise a whole section's
# items silently vanish from Telegram.
_SECTION_BY_NOSPACE = {name.replace(" ", ""): name for name in _ALL_SECTIONS}
_HEADER_SUFFIX_RE = re.compile(r"\s*[（(].*$")


def _section_of(line: str) -> str | None:
    """Return the canonical section name for a header line, tolerating `## `,
    `**…**`, a trailing `(…)` count, a trailing colon, or a missing inner space.
    Returns None when the line is not a recognizable section header."""
    s = line.strip().strip("#*").strip()
    s = _HEADER_SUFFIX_RE.sub("", s).rstrip(":：").strip()
    if s in _ALL_SECTIONS:
        return s
    return _SECTION_BY_NOSPACE.get(s.replace(" ", ""))

# Tokens that legitimately end with a period and must NOT be treated as the
# headline/body sentence boundary when splitting on ". ".
_ABBREV = {"inc.", "corp.", "co.", "ltd.", "vs.", "etc.", "e.g.", "i.e.", "no."}
# An initialism like "u.s." / "a.i." or a number+period like "2026." / "6.".
_NON_BOUNDARY_RE = re.compile(r"(?:[a-z]\.)+|\d+\.")


def _headline_only(text: str) -> str:
    """Return just the headline portion of a digest item — the text before the
    first sentence-ending ``. `` — without truncating inside abbreviations
    ("U.S.", "Apple Inc.") or Korean-style numeric dates ("2026. 6. 28.")."""
    i = 0
    while True:
        idx = text.find(". ", i)
        if idx == -1:
            return text.rstrip(". ").strip()
        token = text[:idx + 1].rsplit(" ", 1)[-1].lower()
        if token in _ABBREV or _NON_BOUNDARY_RE.fullmatch(token):
            i = idx + 2  # this ". " is inside an abbreviation; keep scanning
            continue
        return text[:idx].rstrip(". ").strip()


def _render_telegram(report_text: str, ignore, label: str = "") -> list[str]:
    """Build the Telegram lines from a saved cycle report, preserving section
    structure so context survives into the message.

    From the digest (everything before `## Graph updates`) we keep:
      - the `사이클 … KST` timestamp header,
      - the four section headers (새 소식 / 이어지는 흐름 / 조용한 영역 / 오픈 스레드),
      - for scored sections: `• 0.NN 헤드라인` (headline only, no body) plus the
        following `엔티티: … / 출처: …` line, sorted by importance descending,
      - for score-less sections: the bullet text as-is.

    Ignored entities/storylines are dropped (including when an ignored entity
    appears only on a scored item's 엔티티/출처 line). Duplicate scored headlines
    collapse to their HIGHEST score, keeping the section of that highest instance
    and its richest meta. Empty sections (and `• 없음` placeholders) are omitted.
    Returns [] when no item renders, so the caller can fall back to "새 소식 없음".

    Scored items lost to format drift — a `(중요도 …)` bullet that fails the strict
    parse, or a well-formed scored item orphaned under an unrecognized header — are
    counted and logged (with ``label`` for context), since the message itself can
    no longer signal their absence once score-less sections also populate it.
    """
    digest = report_text.split("## Graph updates", 1)[0]

    header_line: str | None = None
    # headline -> {"score", "headline", "meta": [..], "section"} (global dedup)
    scored: dict[str, dict] = {}
    # section -> list of bullet texts (quiet / open threads)
    unscored: dict[str, list[str]] = {s: [] for s in _UNSCORED_SECTIONS}

    section: str | None = None
    pending: dict | None = None  # last scored item, to attach its meta line(s)
    drift = 0                     # scored items lost to malformed format / bad header

    for raw in digest.splitlines():
        line = raw.rstrip()
        stripped = line.strip()

        if header_line is None and _TIMESTAMP_RE.match(line):
            header_line = stripped
            continue
        sec = _section_of(line)
        if sec is not None:
            section = sec
            pending = None
            continue

        m = _CYCLE_ITEM_RE.match(line)

        if section in _SCORED_SECTIONS:
            if m:
                pending = None
                headline = _headline_only(m.group(2))
                if not headline or ignore.matches(headline):
                    continue
                score = float(m.group(1))
                existing = scored.get(headline)
                if existing is not None:
                    if score > existing["score"]:
                        existing["score"] = score
                        existing["section"] = section
                        pending = existing  # keep prior meta; new meta lines append
                    continue
                scored[headline] = {"score": score, "headline": headline,
                                    "meta": [], "section": section}
                pending = scored[headline]
                continue
            if pending is not None and _META_RE.match(line):
                if not ignore.matches(stripped):    # drop meta carrying an ignored entity
                    pending["meta"].append(stripped)
                continue
            if _BULLET_RE.match(line):
                if "중요도" in line:                  # a malformed scored bullet
                    drift += 1
                pending = None                       # a non-scored bullet ends the meta window
            # blank line / wrapped body: keep `pending` so a later 엔티티 line still attaches
            continue

        # Not inside a scored section.
        if m:
            drift += 1   # well-formed scored item orphaned by an unrecognized header
            continue
        if section is None:
            continue
        bm = _BULLET_RE.match(line)  # score-less quiet / open-thread bullet
        if not bm:
            continue
        text = bm.group(1).strip()
        if not text or text == "없음" or ignore.matches(text):
            continue
        if text not in unscored[section]:
            unscored[section].append(text)

    if drift:
        logger.warning("[%s] cycle render: %d scored item(s) lost to format drift "
                       "(malformed 중요도 line or unrecognized section header)",
                       label or "?", drift)

    body: list[str] = []
    for name in _ALL_SECTIONS:
        if name in _SCORED_SECTIONS:
            items = sorted((it for it in scored.values() if it["section"] == name),
                           key=lambda it: it["score"], reverse=True)
            rendered: list[str] = []
            for it in items:
                rendered.append(f"• {it['score']:.2f} {it['headline']}")
                rendered.extend(f"  {meta}" for meta in dict.fromkeys(it["meta"]))
        else:
            rendered = [f"• {text}" for text in unscored[name]]
        if not rendered:
            continue
        if body:
            body.append("")
        body.append(name)
        body.extend(rendered)

    if not body:
        return []
    out: list[str] = []
    if header_line:
        out += [header_line, ""]
    out += body
    return out


# Backstop cap: the poller normally keeps the untriaged set near zero, so a
# large batch here means the poller was down — bound the serial Haiku calls
# so a cycle isn't delayed indefinitely; the rest score DEFAULT_SCORE and get
# tagged by later poller passes.
CYCLE_TRIAGE_BACKSTOP = 300


def _triage_pending() -> None:
    rows = get_untriaged(limit=CYCLE_TRIAGE_BACKSTOP)
    if not rows:
        return
    logger.info("Triaging %d untagged articles (cycle backstop)", len(rows))
    for r in rows:
        try:
            result = triage.triage_article(r["title"], r["body"],
                                           category_hint=r["category"])
        except Exception as exc:
            logger.warning("Triage error on %s: %s — leaving untriaged", r["guid"], exc)
            continue
        if result is not None:
            update_triage(r["guid"], result.category, result.bucket, result.salience)


def _append_daily_log(workspace: Path, slot: str, message: str) -> None:
    log_path = workspace / "logs" / f"{slot[:10]}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now(_KST).isoformat()} {message}\n")


def _read_or_none(path: Path) -> str:
    """File text for a prompt block, "없음" when the file is missing or blank."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "없음"
    return text or "없음"


def _build_cycle_prompt(slot: str, category: str, workspace: Path, input_text: str) -> str:
    """User message for one cycle call. The block names are the contract with
    prompts/cycle.md — the model has no tools, so everything it may use is here."""
    me = workspace / "me"
    prev = previous_report(workspace, category, slot)
    if prev is None:
        prev_block = "<previous_report>없음</previous_report>"
    else:
        prev_text = prev.read_text(encoding="utf-8")
        prev_block = f'<previous_report slot="{prev.stem}">\n{prev_text}\n</previous_report>'
    return (
        f"이번 사이클: {slot} KST, 카테고리 {category}\n"
        f"\n"
        f"<interests>\n{_read_or_none(me / f'interests_{category}.md')}\n</interests>\n"
        f"\n"
        f"<ignore>\n{_read_or_none(me / 'ignore.md')}\n</ignore>\n"
        f"\n"
        f"{prev_block}\n"
        f"\n"
        f"<input>\n{input_text}\n</input>"
    )


def _run_for_category(slot: str, category: str, workspace: Path) -> None:
    # Retire aged-out articles first: with an oldest-first cap, a stale backlog
    # would otherwise monopolize every run until it drains. Slot-relative, not
    # wall-clock, so a catch-up run for an old slot judges age as of that slot.
    slot_dt = datetime.strptime(slot, "%Y-%m-%d-%H").replace(tzinfo=_KST)
    cutoff = slot_dt - timedelta(days=CYCLE_MAX_AGE_DAYS)
    stale = [a for a in get_unprocessed(category=category) if article_ts(a) < cutoff]
    if stale:
        mark_processed([a["guid"] for a in stale])
        logger.warning("[%s] retired %d article(s) older than %d days unanalyzed",
                       category, len(stale), CYCLE_MAX_AGE_DAYS)

    # Collapse re-reported stories so the CYCLE_MAX_ARTICLES cap is spent
    # on distinct events, not on outlets re-filing what a previous cycle (or an
    # earlier article in this batch) already covers. Fail-open: a dedup error
    # must never cost a cycle — worst case the run just sees duplicates again.
    try:
        n_dup = dedupe_pending(category)
        if n_dup:
            logger.info("[%s] pre-cycle dedup collapsed %d duplicate article(s)",
                        category, n_dup)
    except Exception as exc:
        logger.warning("[%s] dedup failed — running cycle without it: %s", category, exc)

    candidates = get_unprocessed(category=category)
    if not candidates:
        logger.info("No unprocessed articles for category=%s slot=%s", category, slot)
        return

    # Triage selection: score = bucket_weight × salience (ranked with a recency
    # decay on top), computed here (not in the model) so the weekly weight
    # refresh applies retroactively to the whole queue. Below-threshold rows are retired immediately — recorded and
    # searchable, absorbed by dedup, just never analyzed. Above-threshold rows
    # that miss the cap stay pending and compete again next cycle by score;
    # the age-out above still bounds how long they can wait.
    weights = triage.load_weights(category)
    # now=slot_dt: like the age-out above, a catch-up run for an old slot
    # judges recency as of that slot, not the wall clock.
    articles, cut, n_passed = triage.select(candidates, weights, CYCLE_MAX_ARTICLES,
                                            now=slot_dt)
    if cut:
        mark_processed([a["guid"] for a in cut])
        logger.info("[%s] triage cut %d article(s) below threshold %.2f",
                    category, len(cut), triage.THRESHOLD)
    triage_stats = (f"트리아지: 후보 {len(candidates)}건 · threshold {triage.THRESHOLD:.2f} "
                    f"통과 {n_passed}건 · 상위 {len(articles)}건 분석 · 컷 {len(cut)}건")
    logger.info("[%s] %s", category, triage_stats)
    if not articles:
        logger.info("[%s] every candidate fell below the triage threshold — no cycle run",
                    category)
        _append_daily_log(workspace, slot, f"cycle {category}-{slot} SKIP {triage_stats}")
        return

    guids_path = workspace / "input" / category / f"{slot}-guids.txt"
    guids_path.parent.mkdir(parents=True, exist_ok=True)
    guids_path.write_text("\n".join(a["guid"] for a in articles), encoding="utf-8")

    # Same list the guids file was written from — see build_input_file's docstring.
    input_path = build_input_file(slot, category, articles=articles)
    logger.info("[%s] Built input file (%d articles)", category, len(articles))
    # Without the file the call would carry no articles, yet its report would
    # still mark the whole batch processed — fail before that, articles stay pending.
    if not input_path.exists():
        raise ClaudeError(f"input file missing after build ({input_path})")

    try:
        fetch_market_daily.main()
    except Exception as exc:
        logger.warning("[%s] market refresh failed: %s", category, exc)

    # Prepend a market snapshot block to the input file so Claude sees it first.
    try:
        market_store.init_market_db()
        slot_date = date.fromisoformat(slot[:10])
        snapshot_block = market_snapshot.build_snapshot_block(slot_date)
    except Exception as exc:
        logger.warning("[%s] market snapshot failed: %s", category, exc)
        snapshot_block = ""
    if snapshot_block:
        existing = input_path.read_text(encoding="utf-8")
        input_path.write_text(snapshot_block + "\n\n" + existing, encoding="utf-8")

    report_path = workspace / "cycles" / category / f"{slot}.md"

    prompt = _build_cycle_prompt(slot, category, workspace,
                                 input_path.read_text(encoding="utf-8"))
    system = system_prompt("cycle")

    # The model has no tools: the whole response is the report, and Python
    # writes it. Scraped article text can't reach anything beyond that.
    report_text = None
    last_error: ClaudeError | None = None
    for attempt in range(1, CYCLE_CLAUDE_ATTEMPTS + 1):
        try:
            result = ask_claude(prompt, system, timeout=3600)
        except ClaudeKilled:
            raise
        except ClaudeError as exc:
            logger.error("[%s] claude attempt %d/%d failed: %s",
                         category, attempt, CYCLE_CLAUDE_ATTEMPTS, exc)
            last_error = exc
            continue
        last_error = None
        if result and result.strip():
            report_text = result
            break
        # Returned cleanly but blank. The text is the only trace of why the
        # model stopped (it isn't persisted anywhere else) — log it before
        # retrying so a repeat of the silent-early-exit case is diagnosable.
        logger.error("[%s] claude attempt %d/%d returned a blank report — "
                     "result text: %s", category, attempt, CYCLE_CLAUDE_ATTEMPTS,
                     (result or "<empty>")[:500])
    else:
        msg = f"no report after {CYCLE_CLAUDE_ATTEMPTS} claude attempts ({report_path})"
        if last_error is not None:
            # Keep the real cause (e.g. max_tokens) in the FAIL daily-log line.
            raise ClaudeError(f"{msg}: {last_error}") from last_error
        raise ClaudeError(msg)
    logger.info("[%s] Claude cycle complete", category)

    report_path.parent.mkdir(parents=True, exist_ok=True)
    if report_path.exists():
        logger.warning("[%s] overwriting existing report %s", category, report_path)
    report_path.write_text(report_text, encoding="utf-8")

    # A graph failure must not discard the cycle: the report is already saved,
    # so mark the articles processed and deliver the digest anyway, and warn.
    try:
        # Without the block apply() parses nothing and "succeeds" — the articles
        # would be marked processed with nothing in the graph. Report it instead.
        if not any(ln.strip() == "## Graph updates" for ln in report_text.splitlines()):
            raise ValueError("리포트에 '## Graph updates' 블록이 없음")
        n_entities, n_relations = apply_graph.apply(category, slot)
        logger.info("[%s] graph applied: %d entities, %d relations",
                    category, n_entities, n_relations)
    except Exception as exc:
        logger.error("[%s] graph apply failed: %s", category, exc, exc_info=True)
        _append_daily_log(workspace, slot,
                          f"cycle {category}-{slot} GRAPH-FAIL {type(exc).__name__}: {exc}")
        try:
            send_long_message(f"⚠️ [{category.upper()}] {slot} 그래프 반영 실패: {exc}")
        except Exception as send_exc:
            logger.error("Telegram send failed for graph warning %s/%s: %s",
                         category, slot, send_exc)

    # After apply(): it resolves src:A001 indices through the guids file.
    guids = [g for g in guids_path.read_text(encoding="utf-8").splitlines() if g.strip()]
    if guids:
        mark_processed(guids)
    guids_path.unlink()

    # Telegram gets a terse, importance-sorted list rendered deterministically
    # from the saved report file (NOT the LLM stdout), with ignored
    # entities/storylines dropped. The full digest stays in the report file.
    ignore = load_ignore(workspace)
    # _render_telegram logs precisely which scored items (if any) were lost to
    # format drift — it can detect malformed/orphaned items that a coarse
    # "0 lines rendered" check misses now that score-less sections also populate
    # the message.
    lines = _render_telegram(report_text, ignore, label=f"{category}/{slot}")
    body = "\n".join(lines) if lines else "새 소식 없음"
    try:
        send_long_message(f"[{category.upper()}]\n{body}\n\n{triage_stats}")
    except Exception as e:
        logger.error("Telegram send failed for %s/%s: %s", category, slot, e)
    # Persist the coverage stats in the report too (after rendering, so the
    # renderer never sees the line) — reflect reads these files and can use
    # threshold-pass counts when it re-derives the bucket weights.
    try:
        with report_path.open("a", encoding="utf-8") as f:
            f.write(f"\n\n{triage_stats}\n")
    except OSError as exc:
        logger.warning("[%s] could not append triage stats to report: %s",
                       category, exc)

    _append_daily_log(workspace, slot,
                      f"cycle {category}-{slot} OK articles={len(articles)} | {triage_stats}")


# ~1h of continuous failure at the poller's 300s cadence — long enough to
# ignore transient outages, short enough to surface a dead feed the same day.
FEED_HEALTH_MIN_FAILURES = 12


def _report_feed_health() -> None:
    """Nag about dead feeds at the end of each cycle until they get fixed.

    Rendered from feed_health rows (never model prose) and sent plain-text —
    last_error can carry verbatim HTML fragments from a broken endpoint.
    """
    failing = get_failing_feeds(FEED_HEALTH_MIN_FAILURES)
    # feed_health rows outlive their source — once a feed is dropped from
    # sources.md, stop nagging about it.
    active = {s.name for s in load_sources()}
    failing = [row for row in failing if row["source"] in active]
    if not failing:
        return
    lines = ["⚠️ 피드 이상 — sources.md 점검 필요"]
    for row in failing:
        last_ok = (row["last_ok"] or "")[:16].replace("T", " ") or "기록 없음"
        error = (row["last_error"] or "?")[:80]
        lines.append(
            f"· {row['source']}: {row['consecutive_failures']}회 연속 실패"
            f" (마지막 성공 {last_ok}) — {error}"
        )
    send_long_message("\n".join(lines))


def main(slot: str | None = None) -> None:
    if slot is None:
        slot = datetime.now(_KST).strftime("%Y-%m-%d-%H")
    workspace = ensure_workspace()

    try:
        _triage_pending()
    except Exception as exc:
        logger.warning("triage_pending failed: %s", exc)

    for category in CATEGORIES:
        try:
            _run_for_category(slot, category, workspace)
        except ClaudeKilled:
            # Intentional kill — skip the remaining categories and let the
            # JobManager consume the marker and report 🛑.
            raise
        except Exception as exc:
            # The daily log is the first place a stalled category gets checked, and
            # until now only successes were written there — a failing category left
            # no trace at all, so an outage looked like "nothing ran" and the reason
            # was buried in the dispatcher journal.
            logger.error("[%s] cycle failed: %s", category, exc, exc_info=True)
            _append_daily_log(workspace, slot,
                              f"cycle {category}-{slot} FAIL {type(exc).__name__}: {exc}")

    try:
        _report_feed_health()
    except Exception as exc:
        logger.warning("feed health report failed: %s", exc)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
