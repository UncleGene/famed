#!/usr/bin/env python3
"""Print one person's question context: reports, then famed.db records with their sources."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from famed.query import collect_person_context, format_query_context


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--person-id", required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    root = args.root.resolve()
    db_path = root / "data" / "famed.db"
    if not db_path.is_file():
        parser.error(f"database does not exist: {db_path}")
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
        blocks = collect_person_context(conn, root / "famed-vault", args.person_id)
    print(format_query_context(blocks, args.person_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
