#!/usr/bin/env python3
"""Regenerate person pages and indexes from famed.db, validate vault notes, run DB repairs."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from famed.dependent_reports import refresh_lab_dependent_reports
from famed.lab_sync import (
    backfill_lab_units_in_db,
    fill_blank_loinc_codes_in_db,
    purge_non_result_lab_rows_in_db,
    write_category_index_note,
    write_flagged_for_discussion_report,
    write_lab_results_report,
)
from famed.medication_sync import fill_blank_rxnorm_cuis_in_db
from famed.person_sync import (
    PERSON_RECORD_SUBDIRS,
    ensure_person_inbox_scaffold,
    ensure_person_record_scaffold,
    load_persons,
    validate_vault_notes,
    write_person_page,
)
from famed.reference_cache import load_loinc_index, load_rxnorm_index


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Regenerate person pages and category indexes from data/famed.db; "
            "flags run DB repairs or vault validation instead"
        )
    )
    parser.add_argument(
        "--vault-path",
        default="famed-vault",
        help="Path to Obsidian vault (default: famed-vault)",
    )
    parser.add_argument(
        "--db-path",
        default="data/famed.db",
        help="Path to SQLite database (default: data/famed.db)",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate generated vault note front matter without syncing the database.",
    )
    parser.add_argument(
        "--repair-loinc",
        action="store_true",
        help=(
            "Fill blank lab LOINC codes in famed.db using the local LOINC reference "
            "cache, refresh lab reports, then exit. Existing codes are never overwritten."
        ),
    )
    parser.add_argument(
        "--repair-rxnorm",
        action="store_true",
        help=(
            "Fill blank RxNorm CUIs in famed.db medication rows using the local RxNorm "
            "reference cache, then exit. Existing CUIs are never overwritten."
        ),
    )
    parser.add_argument(
        "--repair-trends",
        action="store_true",
        help=(
            "Regenerate lab-results.md for every person who has lab data in the DB, "
            "then exit. Use after adding lab data to backfill the report without a full re-import."
        ),
    )
    parser.add_argument(
        "--repair-units",
        action="store_true",
        help=(
            "Fill empty unit cells for reviewed LOINCs (ADR-035) and drop non-result "
            "narrative rows in famed.db lab rows, regenerate affected lab "
            "reports, then exit. Empty units on non-reviewed LOINCs are left untouched."
        ),
    )
    return parser.parse_args()


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def repair_navigation(conn: sqlite3.Connection, vault_root: Path) -> tuple[int, int]:
    """Regenerate person pages and person-scoped category indexes from famed.db."""
    persons = load_persons(conn)
    regenerated_indexes = 0
    for person_id, person in persons.items():
        write_person_page(vault_root, person)
        ensure_person_record_scaffold(vault_root, person_id)
        for subdir in PERSON_RECORD_SUBDIRS:
            write_category_index_note(
                vault_root / "Records" / person_id / subdir,
                person_id,
                subdir,
                display_name=person["display_name"],
            )
            regenerated_indexes += 1
    return len(persons), regenerated_indexes


def main() -> int:
    args = parse_args()
    root = repo_root()

    vault_root = (root / args.vault_path).resolve()
    db_path = (root / args.db_path).resolve()
    inbox_root = (root / "data/inbox").resolve()

    if args.repair_loinc:
        reference_root = root / "data" / "reference"
        loinc_index = load_loinc_index(reference_root)
        if not loinc_index:
            print(
                "LOINC reference cache not found. "
                "Run: python scripts/cache.py refresh --dataset loinc"
            )
            return 1
        with sqlite3.connect(db_path) as conn:
            rows_filled = fill_blank_loinc_codes_in_db(conn, loinc_index)
            conn.commit()
            if rows_filled:
                for (person_id,) in conn.execute(
                    "SELECT DISTINCT person_id FROM lab_results ORDER BY person_id"
                ).fetchall():
                    refresh_lab_dependent_reports(conn, vault_root, str(person_id))
        print(f"LOINC repair completed: {rows_filled} lab row(s) filled.")
        return 0

    if args.repair_trends:
        db_path = root / "data" / "famed.db"
        with sqlite3.connect(db_path) as conn:
            persons = [
                row[0]
                for row in conn.execute("SELECT DISTINCT person_id FROM lab_results").fetchall()
            ]
            updated = 0
            for person_id in sorted(persons):
                try:
                    _, count = write_lab_results_report(conn, vault_root, person_id)
                    write_flagged_for_discussion_report(conn, vault_root, person_id)
                    updated += 1
                except Exception as exc:
                    print(f"  {person_id}: skipped — {exc}", file=sys.stderr)
        print(f"Trends repair completed: lab-results.md regenerated for {updated} person(s).")
        return 0

    if args.repair_units:
        db_path = root / "data" / "famed.db"
        ref_db_path = root / "data" / "reference" / "famed-reference.db"
        with sqlite3.connect(db_path) as conn:
            units_filled = backfill_lab_units_in_db(conn)
            junk_deleted = purge_non_result_lab_rows_in_db(conn)
            conn.commit()
            persons = [
                row[0]
                for row in conn.execute("SELECT DISTINCT person_id FROM lab_results").fetchall()
            ]
            reports_refreshed = 0
            for person_id in sorted(persons):
                try:
                    refresh_lab_dependent_reports(
                        conn,
                        vault_root,
                        person_id,
                        ref_db_path=ref_db_path,
                    )
                    reports_refreshed += 1
                except Exception as exc:
                    print(f"  {person_id}: skipped — {exc}", file=sys.stderr)
        print(
            "Unit repair completed: "
            f"{units_filled} DB unit(s) filled, {junk_deleted} non-result row(s) purged, "
            f"reports refreshed for {reports_refreshed} person(s)."
        )
        return 0

    if args.repair_rxnorm:
        reference_root = root / "data" / "reference"
        rxnorm_index = load_rxnorm_index(reference_root)
        if not rxnorm_index:
            print(
                "RxNorm reference cache not found. "
                "Run: python scripts/cache.py refresh --dataset rxnorm"
            )
            return 1
        db_path = root / "data" / "famed.db"
        with sqlite3.connect(db_path) as conn:
            rows_filled = fill_blank_rxnorm_cuis_in_db(conn, rxnorm_index)
        print(f"RxNorm repair completed: {rows_filled} medication row(s) filled.")
        return 0

    if args.validate_only:
        issues = validate_vault_notes(vault_root)
        if not issues:
            print("Vault note validation passed.")
            return 0

        print("Vault note validation failed:")
        for issue in issues:
            print(f"- {issue.path}: {issue.message}")
        return 1

    try:
        with sqlite3.connect(db_path) as conn:
            repaired_persons, regenerated_indexes = repair_navigation(conn, vault_root)
            for person_id in load_persons(conn):
                ensure_person_inbox_scaffold(inbox_root, person_id)
    except (OSError, sqlite3.Error) as exc:
        print(f"Navigation repair failed: {exc}")
        return 1
    print(
        "Navigation repair completed: "
        f"{repaired_persons} person page(s), "
        f"{regenerated_indexes} category index note(s)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
