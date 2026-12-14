#!/usr/bin/env python3
"""Take a pre-change snapshot of famed.db under data/backups/, keeping the newest five."""

from __future__ import annotations

import argparse
from pathlib import Path


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        default="data/famed.db",
        help="Path to SQLite database (default: data/famed.db)",
    )
    args = parser.parse_args(argv)

    from famed.user_facts import backup_database

    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = repo_root() / db_path
    if not db_path.is_file():
        parser.error(f"database not found: {db_path}")
    print(backup_database(db_path, db_path.parent / "backups"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
