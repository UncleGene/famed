#!/usr/bin/env python3
"""Repair family links in famed.db from current relationship rules, then refresh pages."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from famed.person_sync import (
    PersonSyncError,
    apply_relationship_closure,
    check_relationship_age_plausibility,
    load_persons,
    store_person,
    write_person_page,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Backfill inferred family links (including sibling-derived parents) and resync DB"
        )
    )
    parser.add_argument("--vault-path", default="famed-vault", help="Path to Obsidian vault")
    parser.add_argument("--db-path", default="data/famed.db", help="Path to SQLite DB")
    return parser.parse_args()


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def main() -> int:
    args = parse_args()
    root = repo_root()
    vault_root = (root / args.vault_path).resolve()
    db_path = (root / args.db_path).resolve()

    try:
        with sqlite3.connect(db_path) as conn:
            persons_by_id = load_persons(conn)
            if not persons_by_id:
                print(f"No people found in: {db_path}")
                return 0
            changed_ids = apply_relationship_closure(persons_by_id)
            for person_id in sorted(changed_ids):
                store_person(conn, persons_by_id[person_id])
            conn.commit()
    except (sqlite3.Error, PersonSyncError) as exc:
        print(f"Failed to repair relationships in famed.db: {exc}")
        return 1

    for warning in check_relationship_age_plausibility(persons_by_id):
        print(f"[relationship warning] {warning}")

    try:
        for person_id in sorted(changed_ids):
            write_person_page(vault_root, persons_by_id[person_id])
    except OSError as exc:
        print(f"Failed to write updated person pages: {exc}")
        return 1

    print(f"Repaired family links for {len(changed_ids)} person(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
