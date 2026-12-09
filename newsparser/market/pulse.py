"""Intraday volatility alerts: flag an unusual bar, attach the headlines that
might explain it.

Thresholding is two-sided on purpose, calibrated against 60 days of real 15m
bars for all eight instruments:

* **z-score alone over-fires on 24h instruments.** USDKRW/USDJPY/DXY print ~85
  bars a day against an index's ~25, and thin overnight sessions make a 0.03%
  move look extreme relative to its neighbours. z>3.0 alone fires 7.2×/day
  across the eight, over half of it FX noise.
* **An absolute floor alone misses regime shifts** — a fixed percentage that
  suits a calm week screams all day in a volatile one.

Requiring both (z > Z_THRESHOLD *and* |return| ≥ the instrument's rolling p99)
lands at ~3.4 alerts/day across all eight. A 60-minute cooldown was measured too
and only removed a further 0.3/day — the p99 floor already collapses the
clustering that a cooldown exists to suppress — so it is deliberately omitted.
"""
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from newsparser.market import fetcher, headlines, store
from newsparser.market.snapshot import DISPLAY, _fmt_close

logger = logging.getLogger(__name__)

_KST = ZoneInfo("Asia/Seoul")

INTERVAL = "15m"
INTERVAL_MINUTES = 15
Z_THRESHOLD = 3.0
FLOOR_QUANTILE = 0.99
# Trailing bars for the z-score baseline and for the absolute floor. The floor
# needs the longer window: a p99 estimated from 100 samples is one order
# statistic and jumps around.
BASELINE_BARS = 100
FLOOR_BARS = 500
# How much history to pull each refresh. 5d comfortably re-covers a weekend gap
# while staying far inside yfinance's ~60-day limit for sub-hourly bars.
FETCH_PERIOD = "5d"
FETCH_PERIOD_DAYS = 5
# A FETCH_PERIOD pull only reaches FETCH_PERIOD_DAYS back, so once the newest
# stored bar is older than that the regular refresh lands *after* the gap and
# leaves a hole nothing ever revisits — the poller being down for a week is
# exactly this case. Backfill instead. The one-day margin absorbs the fetch's
# own latency; a long market holiday can trip it too, which costs one wider
# download and fills correctly anyway.
STALE_AFTER = timedelta(days=FETCH_PERIOD_DAYS - 1)
# Cold start: 5d only yields ~120 bars for an index, and a p99 estimated from
# 120 samples is a noisy order statistic — the floor would sit wherever that
# window's worst bar happened to land. Pull the provider's full sub-hourly
# history once so the floor starts out well-estimated. 60d is yfinance's limit
# for intervals under 1h.
BACKFILL_PERIOD = "60d"
# A bar is only judged once it has closed. The grace period keeps a bar that
# closed moments ago from being read while the provider is still filling it.
BAR_CLOSE_GRACE_S = 30
# A bar is only alertable while it is still news. After poller downtime, a
# weekend, or a first-deploy backfill the newest closed bar can be hours or
# days old; alerting on it then reads as a live move (the message shows HH:MM
# with no date) and attaches headlines from the entire gap.
MAX_ALERT_AGE_MIN = 60
# A bar is only judged against a neighbour it actually follows. The first bar
# after a session break (overnight, weekend, VIX's daily 20:00→07:15 UTC halt)
# is compared with the previous session's close, so its "15m" return is really
# the whole gap's move — VIX fired +3.77% this way on a bar that itself moved
# 0.01pt. Past this spacing the pair is not a 15m move and is not alerted.
MAX_BAR_GAP_MIN = 60
# Cold start: with fewer bars than this the rolling statistics are meaningless.
MIN_BARS = BASELINE_BARS + 1


def _quantile(values: list[float], q: float) -> float:
    """Nearest-rank quantile. Avoids a numpy import on the poller's hot path."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
    return ordered[idx]


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = _mean(values)
    return (sum((v - m) ** 2 for v in values) / (len(values) - 1)) ** 0.5


# Aliases owed a BACKFILL_PERIOD pull that has not yet produced bars.
#
# Detection is one-way: `_needs_backfill` can see that the newest stored bar is
# old, but once any bar lands the hole *behind* it is invisible — a gap has no
# marker of its own. So an alias that has been flagged stays flagged until a
# widened pull actually returns something; re-deriving the answer from the DB on
# the next tick would silently retract it. An earlier version did exactly that
# (it keyed a memo on the pre-fetch `latest` ts), which made one transient
# failure permanent: the memo suppressed the retry, the alias fell through to
# the ordinary FETCH_PERIOD tier, and the first bar to arrive pushed `latest`
# past STALE_AFTER — hiding the original multi-day hole for good, restart
# included, because the recomputation read the now-recent `latest`.
_BACKFILL_PENDING: set[str] = set()

# Consecutive fruitless pulls per alias. A symbol yfinance no longer serves
# (Yahoo does rename tickers) would otherwise drag the poll loop back into the
# 60d download every tick, so it is abandoned after this many tries.
_BACKFILL_FAILURES: dict[str, int] = {}
_MAX_BACKFILL_FAILURES = 3


def _needs_backfill(alias: str, now: datetime) -> bool:
    """True if a plain FETCH_PERIOD pull would not give `alias` a usable series.

    Two ways that happens: too few bars to estimate the floor from (cold start),
    or a newest bar so old that FETCH_PERIOD no longer reaches back to it
    (poller downtime). The second is the one a bar *count* cannot see — a fully
    stocked instrument that has been offline a week is still well over
    FLOOR_BARS while accumulating a permanent hole.
    """
    if _BACKFILL_FAILURES.get(alias, 0) >= _MAX_BACKFILL_FAILURES:
        return False   # provider keeps returning nothing for this alias
    if alias in _BACKFILL_PENDING:
        return True    # still owed one; fresher bars do not fill the old hole
    latest = store.latest_intraday_ts(alias, INTERVAL)
    if store.count_intraday(alias, INTERVAL) < FLOOR_BARS:
        return True
    if latest is None:
        return True
    try:
        latest_dt = datetime.fromisoformat(latest)
    except ValueError:
        logger.warning("pulse: unparseable latest ts for %s: %r", alias, latest)
        return True
    if latest_dt.tzinfo is None:
        latest_dt = latest_dt.replace(tzinfo=timezone.utc)
    return latest_dt < now - STALE_AFTER


def refresh(aliases: list[str] | None = None, now: datetime | None = None) -> int:
    """Pull the latest bars for every instrument in one request and store them.

    An instrument a FETCH_PERIOD pull cannot serve — too few bars for the floor
    (first run after a deploy), or a newest bar older than FETCH_PERIOD reaches
    (the poller was down long enough to open a gap) — gets one widened
    BACKFILL_PERIOD pull; everything else fetches FETCH_PERIOD.
    """
    aliases = aliases or list(fetcher.TICKERS)
    now = now or datetime.now(timezone.utc)
    thin = [a for a in aliases if _needs_backfill(a, now)]
    total = 0
    if thin:
        logger.info("pulse: backfilling %s (%s) — %d instrument(s) below %d bars "
                    "or staler than %s", INTERVAL, BACKFILL_PERIOD, len(thin),
                    FLOOR_BARS, STALE_AFTER)
        _BACKFILL_PENDING.update(thin)
        batch = fetcher.fetch_intraday_batch(INTERVAL, period=BACKFILL_PERIOD,
                                             aliases=thin)
        for a in thin:
            bars = batch.get(a) or []
            if bars:
                total += store.upsert_intraday(bars, interval=INTERVAL)
                _BACKFILL_PENDING.discard(a)
                _BACKFILL_FAILURES.pop(a, None)
                continue
            failures = _BACKFILL_FAILURES.get(a, 0) + 1
            _BACKFILL_FAILURES[a] = failures
            if failures >= _MAX_BACKFILL_FAILURES:
                logger.warning("pulse: giving up on %s backfill after %d empty "
                               "pulls — its gap will stay unfilled", a, failures)
                _BACKFILL_PENDING.discard(a)
    fresh = [a for a in aliases if a not in thin]
    if fresh:
        batch = fetcher.fetch_intraday_batch(INTERVAL, period=FETCH_PERIOD,
                                             aliases=fresh)
        for bars in batch.values():
            total += store.upsert_intraday(bars, interval=INTERVAL)
    return total


def _closed_bars(alias: str, now: datetime) -> list[dict]:
    """Stored bars for `alias` that have finished forming, oldest-first.

    yfinance returns the in-progress bar too, and its close is wherever the
    price happens to sit mid-interval — judging it would fire on a move that
    has not happened yet and then re-fire when the bar actually closes.

    Non-positive closes are provider glitches (Yahoo emits occasional zero-price
    rows — yfinance's repair= flag exists for them), not prices: kept, a single
    0.0 close would fire a nonsense ~-100% alert and then poison the p99 floor
    for the next ~FLOOR_BARS bars.
    """
    cutoff = now - timedelta(minutes=INTERVAL_MINUTES,
                             seconds=BAR_CLOSE_GRACE_S)
    bars = store.get_intraday_tail(alias, INTERVAL, FLOOR_BARS + 1)
    return [b for b in bars
            if b["close"] is not None and b["close"] > 0
            and datetime.fromisoformat(b["ts"]) <= cutoff]


def detect(alias: str, now: datetime | None = None) -> dict | None:
    """Return the alert payload for `alias`'s newest closed bar, or None.

    None covers every non-event: not enough history, a flat bar, a market that
    has not printed since the last check, a bar that already alerted, a newest
    bar too old to be news (MAX_ALERT_AGE_MIN), and the first bar after a
    session break (MAX_BAR_GAP_MIN).
    """
    now = now or datetime.now(timezone.utc)
    bars = _closed_bars(alias, now)
    if len(bars) < MIN_BARS:
        return None

    latest = bars[-1]
    bar_end = datetime.fromisoformat(latest["ts"]) + timedelta(minutes=INTERVAL_MINUTES)
    if now - bar_end > timedelta(minutes=MAX_ALERT_AGE_MIN):
        return None
    if store.pulse_exists(alias, INTERVAL, latest["ts"]):
        return None
    gap = datetime.fromisoformat(latest["ts"]) - datetime.fromisoformat(bars[-2]["ts"])
    if gap > timedelta(minutes=MAX_BAR_GAP_MIN):
        return None

    # _closed_bars guarantees positive closes, so every adjacent pair yields a
    # return and returns[-1] is always the latest bar's move.
    closes = [b["close"] for b in bars]
    returns = [(closes[i] - closes[i - 1]) / closes[i - 1] * 100
               for i in range(1, len(closes))]

    delta = returns[-1]
    history = [abs(r) for r in returns[:-1]]
    baseline = history[-BASELINE_BARS:]
    sd = _stdev(baseline)
    if sd == 0:
        return None
    z = (abs(delta) - _mean(baseline)) / sd
    floor = _quantile(history[-FLOOR_BARS:], FLOOR_QUANTILE)

    if z <= Z_THRESHOLD or abs(delta) < floor:
        return None

    return {
        "instrument": alias,
        "ts": latest["ts"],
        "delta_pct": delta,
        "z_score": z,
        "floor_pct": floor,
        "prev_close": closes[-2],
        "close": latest["close"],
    }


def _delta_label(alias: str, delta: float, prev_close: float, close: float) -> str:
    """TNX quotes a yield, so a percentage change of it reads as nonsense
    ("금리 -3.2%"). Show it the way snapshot.py does: percentage points."""
    if alias == "TNX":
        diff = close - prev_close
        return f"{diff:+.2f}%p"
    return f"{delta:+.2f}%"


def _window_label(bar_start: datetime) -> str:
    start_kst = bar_start.astimezone(_KST)
    end_kst = start_kst + timedelta(minutes=INTERVAL_MINUTES)
    return f"{start_kst:%H:%M}~{end_kst:%H:%M}"


def build_message(hit: dict, picks: list[dict]) -> str:
    alias = hit["instrument"]
    bar_start = datetime.fromisoformat(hit["ts"])
    delta = _delta_label(alias, hit["delta_pct"], hit["prev_close"], hit["close"])
    arrow = "📈" if hit["delta_pct"] > 0 else "📉"

    lines = [
        f"{arrow} {DISPLAY.get(alias, alias)} {INTERVAL_MINUTES}분 {delta} (z={hit['z_score']:.1f})",
        f"{_fmt_close(alias, hit['prev_close'])} → {_fmt_close(alias, hit['close'])}"
        f" · {_window_label(bar_start)} KST",
    ]
    if picks:
        lines += ["", "연관 가능"]
        for a in picks:
            lines.append(f"· {a['title']}")
            lines.append(f"  {a['source']}")
    else:
        lines += ["", "연관 헤드라인 없음"]
    return "\n".join(lines)


def check(aliases: list[str] | None = None, now: datetime | None = None) -> list[str]:
    """One full pass: refresh bars, detect, attach headlines, record.

    Returns the messages to deliver. Recording happens here rather than at the
    send site so a Telegram failure cannot replay the same alert on the next
    tick. Per-instrument errors are contained — one bad symbol must not stop the
    other seven.
    """
    now = now or datetime.now(timezone.utc)
    try:
        refresh(aliases, now=now)
    except Exception as exc:
        logger.warning("pulse refresh failed: %s", exc)
        return []

    messages: list[str] = []
    for alias in (aliases or list(fetcher.TICKERS)):
        try:
            hit = detect(alias, now=now)
            if hit is None:
                continue
            bar_start = datetime.fromisoformat(hit["ts"])
            delta = _delta_label(alias, hit["delta_pct"], hit["prev_close"], hit["close"])
            picks = headlines.select(
                DISPLAY.get(alias, alias), f"{INTERVAL_MINUTES}분", delta,
                _window_label(bar_start), headlines.candidates(bar_start, now=now),
            )
            message = build_message(hit, picks)
            store.record_pulse(
                instrument=alias, interval=INTERVAL, ts=hit["ts"],
                delta_pct=hit["delta_pct"], z_score=hit["z_score"],
                floor_pct=hit["floor_pct"], guids=[a["guid"] for a in picks],
                message=message,
            )
            logger.info("pulse: %s %s delta=%.3f%% z=%.2f picks=%d",
                        alias, hit["ts"], hit["delta_pct"], hit["z_score"], len(picks))
            messages.append(message)
        except Exception as exc:
            logger.warning("pulse check failed for %s: %s", alias, exc)
    return messages
