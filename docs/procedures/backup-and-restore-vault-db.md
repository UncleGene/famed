# Backup and Restore Vault + Database

## Goal

Create a local backup copy of the vault and SQLite database, and restore safely when needed.

## Automatic backups

`famed.db` is the only copy of user-entered facts: dated updates, corrections
and history refutations. Every `fm-record-user-update` and `fm-correct-fact`
write first takes a consistent copy to `data/backups/famed-<stamp>.db` and
keeps the five newest. After the write, a readable list of that person's user
facts is refreshed at `data/exports/<person_id>-user-facts.md`. These copies
stay on the same disk, so they do not replace the full backup below.

Before any other in-place data change (a reprocess, restore or repair), take
the snapshot with `python scripts/backup_db.py`. It writes the same
`famed-<stamp>.db` copy, so one five-copy limit covers every database snapshot
under `data/backups/`. When the change regenerates reports, or you need to
compare them before and after, add `--vault`: it also copies the vault to
`data/backups/famed-vault-<stamp>/`, keeping the five newest vault copies.
Never copy the vault, a report or `famed.db` into `data/backups/` by hand (the
full backup below goes to a separate top-level `backups/`): hand copies are
never pruned. Setup's note and person-page migration backups
(`retired-record-notes-*`, `person-pages-*`) are small and kept.

## Backup

Run from repository root:

```bash
mkdir -p backups
stamp=$(date +%Y%m%d-%H%M%S)
cp -R famed-vault "backups/famed-vault-$stamp"
sqlite3 data/famed.db ".backup 'backups/famed-db-$stamp.sqlite'"
```

Optional integrity check:

```bash
sqlite3 "backups/famed-db-$stamp.sqlite" "PRAGMA integrity_check;"
```

Expected output is `ok`.

## Restore

1. Close Obsidian if open.
2. Copy backup vault and DB back into place:

```bash
cp -R "backups/famed-vault-YYYYMMDD-HHMMSS" famed-vault
cp "backups/famed-db-YYYYMMDD-HHMMSS.sqlite" data/famed.db
```

3. Re-open Obsidian and verify notes are visible.
4. Optional DB check:

```bash
sqlite3 data/famed.db "PRAGMA integrity_check;"
```

## Notes

- Keep backups on encrypted storage when possible.
- `famed.db` is the only store of records, person identity and user-authored facts (ADR-045): back it up with the vault. The vault's reports and person pages are regenerated from it (`python scripts/sync_vault.py` regenerates pages and indexes).

## Reference Data Cache — Not Backup Material

The `data/reference/` directory holds rebuildable public datasets such as RxNorm and manually downloaded LOINC files. It is not user-owned medical data.

- **Do not** include `data/reference/` in backups. It is excluded by `.gitignore` for the same reason.
- After a fresh checkout or restore of the vault and DB, rebuild non-credentialed reference caches and restore manually downloaded files as needed:
  ```bash
  python scripts/cache.py download
  ```
- For LOINC, download the current zip from <https://loinc.org/downloads/>, extract it under `data/reference/loinc/`, then run `python scripts/cache.py --dataset loinc refresh` to parse `Loinc.csv`.
- Use `python scripts/cache.py status` to check cache health, and `python scripts/cache.py refresh` to update stale datasets.
