from datetime import date
from unittest.mock import patch, MagicMock

import pytest

from newsparser.market import store
import newsparser.scripts.fetch_market_daily as script


@pytest.fixture(autouse=True)
def market_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_DB_PATH", str(tmp_path / "market.db"))


def _bar(alias: str, d: str, close: float) -> dict:
    return {"instrument": alias, "date": d,
            "open": close, "high": close, "low": close, "close": close, "volume": 1}


def test_backfill_when_empty_db_calls_fetch_daily_for_every_alias():
    calls: list[tuple[str, date, date]] = []

    def fake_fetch(alias, start, end):
        calls.append((alias, start, end))
        return [_bar(alias, "2026-05-08", 100.0)]

    with patch("newsparser.scripts.fetch_market_daily.fetcher.fetch_daily",
               side_effect=fake_fetch):
        script.main()

    aliases = sorted({c[0] for c in calls})
    assert aliases == sorted(["SPX", "NDX", "KOSPI", "USDKRW", "USDJPY", "DXY", "VIX", "TNX"])
    # Backfill window should be 5 years
    for _, start, _ in calls:
        assert (date.today() - start).days >= 365 * 5 - 1


def test_incremental_refetches_the_trailing_week():
    store.init_market_db()
    store.upsert_daily([_bar("SPX", "2026-05-08", 5230.0)])

    captured = {}

    def fake_fetch(alias, start, end):
        if alias == "SPX":
            captured["start"] = start
        return []

    with patch("newsparser.scripts.fetch_market_daily.fetcher.fetch_daily",
               side_effect=fake_fetch):
        script.main()

    assert captured["start"] == date(2026, 5, 1)
    assert store.get_daily("SPX", date(2026, 5, 8), date(2026, 5, 8))[0]["close"] == 5230.0


def test_refresh_replaces_provisional_and_withdrawn_bars():
    store.init_market_db()
    store.upsert_daily([
        {**_bar("KOSPI", "2026-12-02", 5348.86), "open": 0.0, "high": 0.0, "low": 0.0, "volume": 0},
        _bar("KOSPI", "2026-12-03", 5518.27),
        _bar("KOSPI", "2026-12-05", 5241.55),
        _bar("KOSPI", "2026-11-20", 4869.96),
        _bar("SPX", "2026-12-03", 7405.98),
    ])
    final = [
        {"instrument": "KOSPI", "date": "2026-12-02", "open": 5383.17, "high": 5461.1,
         "low": 5307.91, "close": 5348.86, "volume": 288700},
        _bar("KOSPI", "2026-12-07", 5300.0),
    ]

    with patch("newsparser.scripts.fetch_market_daily.fetcher.fetch_daily",
               side_effect=lambda alias, start, end: final if alias == "KOSPI" else []):
        script.main()

    kospi = store.get_daily("KOSPI", date(2026, 11, 1), date(2026, 12, 31))
    assert [(r["date"], r["open"]) for r in kospi] == [
        ("2026-11-20", 4869.96), ("2026-12-02", 5383.17), ("2026-12-07", 5300.0)]
    assert len(store.get_daily("SPX", date(2026, 12, 3), date(2026, 12, 3))) == 1


def test_since_overrides_the_refresh_window():
    store.init_market_db()
    store.upsert_daily([_bar("SPX", "2026-12-04", 7297.07)])
    starts = set()

    with patch("newsparser.scripts.fetch_market_daily.fetcher.fetch_daily",
               side_effect=lambda alias, start, end: starts.add(start) or []):
        script.main(since=date(2026, 5, 1))

    assert starts == {date(2026, 5, 1)}


def test_one_alias_failure_doesnt_stop_others():
    counts: dict[str, int] = {}

    def fake_fetch(alias, start, end):
        counts[alias] = counts.get(alias, 0) + 1
        if alias == "SPX":
            raise RuntimeError("boom")
        return []

    with patch("newsparser.scripts.fetch_market_daily.fetcher.fetch_daily",
               side_effect=fake_fetch):
        script.main()

    # All 8 aliases were attempted, even though SPX raised
    assert set(counts.keys()) >= {"SPX", "NDX", "KOSPI", "USDKRW", "USDJPY", "DXY", "VIX", "TNX"}
