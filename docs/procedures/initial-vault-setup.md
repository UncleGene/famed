# Initial Vault Setup

## Goal

Create a working local vault and database for famed.

## Prerequisites

- Python 3.11+
- Obsidian installed
- Terminal access on macOS

## Steps

1. Open a terminal in the repository root.
2. Run:

```bash
python -m pip install -e .
python scripts/setup.py
```

3. Confirm these paths now exist:
   - `tmp/`
   - `famed-vault/`
   - `data/famed.db`
   - `data/inbox/`
   - `data/inbox/persons/`
4. Add or sync at least one family member, then confirm the person-specific inbox root exists:
   - `data/inbox/<person_id>/`
5. Open Obsidian and choose **Open folder as vault**.
6. Select `famed-vault/`.
7. Verify the household index `_index.md` and one `<person_id>/` folder per
   family member, each holding its person page `<person_id>.md`.

## Troubleshooting

- To check dependencies without changing the vault or database:

```bash
python scripts/setup.py --check            # on Linux add --skip-keychain
```

- If keychain setup fails, rerun with:

```bash
python scripts/setup.py --skip-keychain
```

- If the vault exists already, setup will only add missing template files and directories.
- An older database's flat genotype table is moved into compact storage on the
  next setup run. If its rows cannot be moved without losing information, setup
  stops with `GenotypeMigrationError` and leaves the table unchanged.
- An older database's flat audit table is moved the same way, keeping every
  event and its order; on any difference setup stops with `AuditMigrationError`
  and leaves the table unchanged.
- Setup creates the `history_records`, `history_facts` and `vitals` tables.
  History and vitals live only in `famed.db`: setup re-keys older
  note-mirrored tables (History by retained source and event date, vitals by
  source and row position), stopping with nothing changed if a row has no
  source or two rows would share a key. It then retires the History, Vitals
  and Immunizations notes with the lab and medication notes: each note is
  checked against `famed.db` (a History or Vitals note wins over its stored
  rows),
  backed up under `data/backups/`, and deleted only after the database
  commits. Re-running setup finds no notes and changes nothing.
