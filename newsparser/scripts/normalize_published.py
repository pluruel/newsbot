import sys

from dotenv import load_dotenv

from newsparser.store.sqlite import _connection, normalize_published, parse_published


def main(apply: bool) -> None:
    changed = unparseable = 0
    with _connection() as conn:
        rows = conn.execute(
            "SELECT guid, source, published FROM pending_articles WHERE published IS NOT NULL"
        ).fetchall()
        for row in rows:
            if parse_published(row["published"], row["source"]) is None:
                unparseable += 1
                continue
            normalized = normalize_published(row["published"], row["source"])
            if normalized == row["published"]:
                continue
            changed += 1
            if apply:
                conn.execute("UPDATE pending_articles SET published = ? WHERE guid = ?",
                             (normalized, row["guid"]))
    print(f"{len(rows)} rows with a publish date: "
          f"{changed} {'rewritten' if apply else 'would be rewritten'} as UTC ISO, "
          f"{unparseable} left as-is (unparseable)")
    if not apply:
        print("dry run: re-run with --apply to write")


if __name__ == "__main__":
    load_dotenv()
    main("--apply" in sys.argv[1:])
