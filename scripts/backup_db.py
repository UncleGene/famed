#!/usr/bin/env python3
"""Take a pre-change snapshot of famed.db (and, with --vault, the vault) under data/backups/.

The newest five copies of each are kept.
"""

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
    parser.add_argument(
        "--vault",
        nargs="?",
        const="famed-vault",
        help="Also copy the vault (default when given without a path: famed-vault)",
    )
    args = parser.parse_args(argv)

    from famed.user_facts import backup_database, backup_vault

    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = repo_root() / db_path
    if not db_path.is_file():
        parser.error(f"database not found: {db_path}")
    vault_root = None
    if args.vault is not None:
        vault_root = Path(args.vault)
        if not vault_root.is_absolute():
            vault_root = repo_root() / vault_root
        if not vault_root.is_dir():
            parser.error(f"vault not found: {vault_root}")
    print(backup_database(db_path, db_path.parent / "backups"))
    if vault_root is not None:
        print(backup_vault(vault_root, db_path.parent / "backups"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
