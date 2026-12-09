import logging
import random
import time
from datetime import date, datetime, time as clock, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

TICKERS: dict[str, str] = {
    "SPX":    "^GSPC",
    "NDX":    "^IXIC",
    "KOSPI":  "^KS11",
    "USDKRW": "KRW=X",
    "USDJPY": "JPY=X",
    "DXY":    "DX-Y.NYB",
    "VIX":    "^VIX",
    "TNX":    "^TNX",
}

# VIX prints until 16:15 ET; 16:00 lets the 06:00 KST cycle read it with the US close.
_SESSION_CLOSE: dict[str, tuple[str, clock]] = {
    "SPX":   ("America/New_York", clock(16, 0)),
    "NDX":   ("America/New_York", clock(16, 0)),
    "VIX":   ("America/New_York", clock(16, 0)),
    "TNX":   ("America/New_York", clock(15, 0)),
    "KOSPI": ("Asia/Seoul", clock(15, 30)),
}

_RETRIES = 3
_BACKOFF_BASE = 1.0   # seconds


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _call_with_retry(fn, label: str) -> Any:
    last_exc: Exception | None = None
    for attempt in range(_RETRIES):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt == _RETRIES - 1:
                break
            wait = _BACKOFF_BASE * (2 ** attempt) + random.uniform(0, 0.25)
            logger.warning("%s attempt %d failed (%s); sleeping %.2fs",
                           label, attempt + 1, exc, wait)
            _sleep(wait)
    logger.warning("%s gave up after %d attempts: %s", label, _RETRIES, last_exc)
    return None


def _df_to_daily_bars(alias: str, df: pd.DataFrame) -> list[dict]:
    if df is None or df.empty:
        return []
    bars: list[dict] = []
    for idx, row in df.iterrows():
        dt = idx.date() if hasattr(idx, "date") else idx
        # Yahoo emits placeholder rows for weekends and unfinalized sessions.
        if isinstance(dt, date) and dt.weekday() >= 5:
            continue
        if not all(pd.notna(row[c]) and row[c] > 0 for c in ("Open", "High", "Low", "Close")):
            continue
        bars.append({
            "instrument": alias,
            "date": dt.isoformat() if isinstance(dt, date) else str(dt),
            "open": round(float(row["Open"]), 4),
            "high": round(float(row["High"]), 4),
            "low": round(float(row["Low"]), 4),
            "close": round(float(row["Close"]), 4),
            "volume": int(row["Volume"]) if pd.notna(row["Volume"]) else 0,
        })
    return bars


def _df_to_intraday_bars(alias: str, df: pd.DataFrame) -> list[dict]:
    if df is None or df.empty:
        return []
    bars: list[dict] = []
    for idx, row in df.iterrows():
        ts = idx
        if not isinstance(ts, datetime):
            ts = pd.Timestamp(ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        else:
            ts = ts.tz_convert("UTC")
        bars.append({
            "instrument": alias,
            "ts": ts.isoformat(),
            "open": round(float(row["Open"]), 4) if pd.notna(row["Open"]) else None,
            "high": round(float(row["High"]), 4) if pd.notna(row["High"]) else None,
            "low":  round(float(row["Low"]),  4) if pd.notna(row["Low"])  else None,
            "close": round(float(row["Close"]), 4) if pd.notna(row["Close"]) else None,
            "volume": int(row["Volume"]) if pd.notna(row["Volume"]) else 0,
        })
    return bars


def fetch_daily(alias: str, start: date, end: date) -> list[dict]:
    symbol = TICKERS.get(alias)
    if symbol is None:
        logger.warning("Unknown alias: %s", alias)
        return []

    # yfinance's `end` is exclusive; bump by one day so `end` is included.
    end_excl = end + timedelta(days=1)

    def call() -> pd.DataFrame:
        return yf.Ticker(symbol).history(
            start=start.isoformat(),
            end=end_excl.isoformat(),
            interval="1d",
            auto_adjust=False,
        )

    df = _call_with_retry(call, f"fetch_daily {alias}")
    bars = _df_to_daily_bars(alias, df)
    if bars and alias in _SESSION_CLOSE:
        zone, close = _SESSION_CLOSE[alias]
        now = datetime.now(ZoneInfo(zone))
        if bars[-1]["date"] == now.date().isoformat() and now.time() < close:
            bars.pop()
    return bars


def fetch_intraday(alias: str, start: datetime, end: datetime,
                   interval: str = "1h") -> list[dict]:
    symbol = TICKERS.get(alias)
    if symbol is None:
        logger.warning("Unknown alias: %s", alias)
        return []

    # yfinance's history() parser rejects fractional-second ISO strings
    # (e.g. 2026-05-11T00:08:38.556157+00:00). Pass POSIX timestamps instead —
    # accepted unambiguously across yfinance versions.
    start_ts = int(start.timestamp())
    end_ts = int(end.timestamp())

    def call() -> pd.DataFrame:
        return yf.Ticker(symbol).history(
            start=start_ts,
            end=end_ts,
            interval=interval,
            auto_adjust=False,
        )

    df = _call_with_retry(call, f"fetch_intraday {alias} {interval}")
    return _df_to_intraday_bars(alias, df)


def fetch_intraday_hourly(alias: str, start: datetime, end: datetime) -> list[dict]:
    return fetch_intraday(alias, start, end, interval="1h")


def fetch_intraday_batch(interval: str, period: str = "5d",
                         aliases: list[str] | None = None) -> dict[str, list[dict]]:
    """Fetch `interval` bars for several instruments in ONE yfinance request.

    The per-ticker path above costs 8 HTTP round-trips; at the poller's cadence
    that is thousands of requests a day against an endpoint that rate-limits.
    yf.download batches them into a single call (~1s for all eight).

    Note yfinance has no 10m interval — valid values are 1m/2m/5m/15m/30m/60m/
    90m/1h/4h/1d and up — and sub-hourly history only reaches back ~60 days.
    Returns {alias: bars}; instruments that came back empty are omitted.
    """
    aliases = aliases or list(TICKERS)
    symbols = [TICKERS[a] for a in aliases if a in TICKERS]
    if not symbols:
        return {}

    def call() -> pd.DataFrame:
        return yf.download(
            symbols, period=period, interval=interval, auto_adjust=False,
            progress=False, group_by="ticker", threads=True, timeout=30,
        )

    df = _call_with_retry(call, f"fetch_intraday_batch {interval}")
    if df is None or df.empty:
        return {}

    out: dict[str, list[dict]] = {}
    for alias in aliases:
        symbol = TICKERS.get(alias)
        if symbol is None:
            continue
        try:
            sub = df[symbol] if isinstance(df.columns, pd.MultiIndex) else df
        except KeyError:
            continue
        bars = _df_to_intraday_bars(alias, sub.dropna(how="all"))
        if bars:
            out[alias] = bars
    return out
