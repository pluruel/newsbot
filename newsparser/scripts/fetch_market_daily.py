import logging
import sys
from datetime import date, timedelta

from dotenv import load_dotenv
load_dotenv()

from newsparser.market import fetcher, store

logger = logging.getLogger(__name__)
_BACKFILL_DAYS = 365 * 5
# Yahoo revises a day's bar after we first see it, so recent days are re-fetched.
_REFRESH_DAYS = 7


def main(since: date | None = None) -> None:
    store.init_market_db()
    today = date.today()

    for alias in fetcher.TICKERS:
        try:
            last = store.latest_daily_date(alias)
            start = since or (last - timedelta(days=_REFRESH_DAYS) if last
                              else today - timedelta(days=_BACKFILL_DAYS))
            bars = fetcher.fetch_daily(alias, start, today)
            store.replace_daily(alias, bars)
            logger.info("%s: %d rows from %s", alias, len(bars), start)
        except Exception as exc:
            logger.error("%s: failed (%s)", alias, exc)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    main(date.fromisoformat(sys.argv[2]) if sys.argv[1:2] == ["--since"] else None)
