"""User-authored facts in famed.db: dated updates, corrections and refutations (ADR-045).

famed.db is the only store of these facts. Lab and medication updates and
corrections are rows in ``lab_results`` and ``medications`` (``source_type``
``user_update`` or ``user_correction``); dated history updates and history
refutations, and hand-written remarks on a retained lab source, have their own
tables here. Because the DB is the only copy, every
user write is preceded by a backup and followed by a readable export.
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

USER_FACT_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS user_history_updates (
    person_id TEXT NOT NULL,
    update_date TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    description TEXT NOT NULL,
    category TEXT,
    recorded_date TEXT,
    details TEXT,
    PRIMARY KEY (person_id, update_date, ordinal)
) WITHOUT ROWID""",
    """CREATE TABLE IF NOT EXISTS history_refutations (
    person_id TEXT NOT NULL,
    description TEXT NOT NULL,
    recorded_date TEXT NOT NULL,
    reason TEXT,
    refuted_at TEXT,
    corrected_value TEXT,
    corrected_unit TEXT,
    PRIMARY KEY (person_id, description, recorded_date)
) WITHOUT ROWID""",
    # A remark on one retained lab source; test_name '' means the whole panel.
    """CREATE TABLE IF NOT EXISTS lab_source_remarks (
    person_id TEXT NOT NULL,
    source_path TEXT NOT NULL,
    test_name TEXT NOT NULL DEFAULT '',
    remark TEXT NOT NULL,
    recorded_at TEXT,
    PRIMARY KEY (person_id, source_path, test_name, remark)
) WITHOUT ROWID""",
)

USER_FACT_TABLES = ("user_history_updates", "history_refutations", "lab_source_remarks")
BACKUP_KEEP = 5
VAULT_BACKUP_PREFIX = "famed-vault-"

_USER_UPDATE_KEY_PREFIX = "user_update:"
# source_path of a correction row that no source import produced.
USER_CORRECTION_SOURCE = "__user_correction__"


def ensure_user_fact_tables(conn: sqlite3.Connection) -> None:
    for statement in USER_FACT_STATEMENTS:
        conn.execute(statement)
    for column in ("corrected_value", "corrected_unit"):
        if column in _refutation_columns(conn):
            continue
        try:
            conn.execute(f"ALTER TABLE history_refutations ADD COLUMN {column} TEXT")
        except sqlite3.OperationalError as exc:
            # A read-only connection reads an unmigrated table as it is.
            if "readonly" not in str(exc):
                raise
            return


def _refutation_columns(conn: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in conn.execute("PRAGMA table_info(history_refutations)")}


def user_update_source_key(person_id: str, date_str: str, category: str) -> str:
    """The ``source_path`` of a dated user update's lab or medication rows."""
    return f"{_USER_UPDATE_KEY_PREFIX}{person_id}/{date_str}/{category}"


def user_update_key_date(source_path: str) -> str:
    """The update date a ``user_update_source_key`` carries, or '' for another path."""
    if not source_path.startswith(_USER_UPDATE_KEY_PREFIX):
        return ""
    parts = source_path[len(_USER_UPDATE_KEY_PREFIX) :].split("/")
    return parts[1] if len(parts) == 3 else ""


def history_refutation_key(description: str, recorded_date: object) -> tuple[str, str]:
    """Identity of a refuted fact: whitespace/case-normalized label plus its date."""
    return " ".join(description.split()).casefold(), str(recorded_date or "")


_REFUTATION_FIELDS = (
    "description",
    "recorded_date",
    "reason",
    "refuted_at",
    "corrected_value",
    "corrected_unit",
)


def load_history_refutations(conn: sqlite3.Connection, person_id: str) -> list[dict[str, str]]:
    """Return the person's refutations and value corrections of history facts (ADR-004).

    A row with ``corrected_value`` replaces the source fact's value and unit
    instead of only hiding it.
    """
    ensure_user_fact_tables(conn)
    present = _refutation_columns(conn)
    fields = [field for field in _REFUTATION_FIELDS if field in present]
    rows = conn.execute(
        f"SELECT {', '.join(fields)} FROM history_refutations "
        "WHERE person_id = ? ORDER BY refuted_at, recorded_date, description",
        (person_id,),
    ).fetchall()
    return [
        {key: str(value) for key, value in zip(fields, row, strict=True) if value is not None}
        for row in rows
    ]


def add_history_refutation(
    conn: sqlite3.Connection, person_id: str, refutation: dict[str, str]
) -> bool:
    """Store a refutation or value correction; return whether the stored row changed.

    A row with the same identity is replaced, so a correction can supersede a
    plain refutation of the same fact.
    """
    key = history_refutation_key(refutation["description"], refutation["recorded_date"])
    wanted = (refutation.get("corrected_value"), refutation.get("corrected_unit"))
    for existing in load_history_refutations(conn, person_id):
        if history_refutation_key(existing["description"], existing["recorded_date"]) != key:
            continue
        if (existing.get("corrected_value"), existing.get("corrected_unit")) == wanted:
            return False
        remove_history_refutation(
            conn, person_id, existing["description"], existing["recorded_date"]
        )
    conn.execute(
        f"INSERT INTO history_refutations (person_id, {', '.join(_REFUTATION_FIELDS)}) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            person_id,
            " ".join(refutation["description"].split()),
            refutation["recorded_date"],
            refutation.get("reason"),
            refutation.get("refuted_at"),
            *wanted,
        ),
    )
    return True


def remove_history_refutation(
    conn: sqlite3.Connection, person_id: str, description: str, recorded_date: str
) -> bool:
    """Delete the refutation with this identity; return whether one existed."""
    key = history_refutation_key(description, recorded_date)
    removed = False
    for refutation in load_history_refutations(conn, person_id):
        if history_refutation_key(refutation["description"], refutation["recorded_date"]) == key:
            conn.execute(
                "DELETE FROM history_refutations "
                "WHERE person_id = ? AND description = ? AND recorded_date = ?",
                (person_id, refutation["description"], refutation["recorded_date"]),
            )
            removed = True
    return removed


def load_user_history_updates(conn: sqlite3.Connection, person_id: str) -> list[dict[str, Any]]:
    """Return the person's dated history updates, oldest update first."""
    ensure_user_fact_tables(conn)
    cursor = conn.execute(
        "SELECT update_date, description, category, recorded_date, details "
        "FROM user_history_updates WHERE person_id = ? ORDER BY update_date, ordinal",
        (person_id,),
    )
    columns = [d[0] for d in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def add_user_history_updates(
    conn: sqlite3.Connection,
    person_id: str,
    update_date: str,
    facts: list[dict[str, Any]],
) -> int:
    """Store new history facts for one update date; a repeated description is skipped."""
    ensure_user_fact_tables(conn)
    existing = conn.execute(
        "SELECT description FROM user_history_updates WHERE person_id = ? AND update_date = ?",
        (person_id, update_date),
    ).fetchall()
    seen = {str(row[0]).strip().casefold() for row in existing}
    ordinal = len(existing)
    inserted = 0
    for fact in facts:
        description = " ".join(str(fact.get("description") or "").split())
        if not description or description.casefold() in seen:
            continue
        conn.execute(
            "INSERT INTO user_history_updates VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                person_id,
                update_date,
                ordinal,
                description,
                _optional_text(fact.get("category")),
                _optional_text(fact.get("date") or fact.get("recorded_date")),
                _optional_text(fact.get("details")),
            ),
        )
        seen.add(description.casefold())
        ordinal += 1
        inserted += 1
    return inserted


def _optional_text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def add_lab_source_remark(
    conn: sqlite3.Connection,
    person_id: str,
    source_path: str,
    remark: str,
    *,
    test_name: str | None = None,
) -> bool:
    """Store a remark on one retained lab source (one test, or the panel); False if present."""
    ensure_user_fact_tables(conn)
    cursor = conn.execute(
        "INSERT OR IGNORE INTO lab_source_remarks VALUES (?, ?, ?, ?, ?)",
        (
            person_id,
            source_path,
            (test_name or "").strip(),
            " ".join(remark.split()),
            datetime.now(UTC).replace(microsecond=0).isoformat(),
        ),
    )
    return cursor.rowcount > 0


def load_lab_source_remarks(conn: sqlite3.Connection, person_id: str) -> list[dict[str, Any]]:
    """Every lab source remark for one person, by source then test (panel first)."""
    ensure_user_fact_tables(conn)
    return _rows(
        conn,
        "SELECT source_path, test_name, remark, recorded_at FROM lab_source_remarks "
        "WHERE person_id = ? ORDER BY source_path, test_name, remark",
        (person_id,),
    )


def _backup_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def _keep_newest(backups: list[Path], keep: int) -> None:
    for old in sorted(backups)[: max(len(backups) - keep, 0)]:
        if old.is_dir():
            shutil.rmtree(old)
        else:
            old.unlink()


def backup_database(db_path: Path, backup_dir: Path, *, keep: int = BACKUP_KEEP) -> Path:
    """Write a consistent copy of *db_path* and keep only the *keep* newest copies."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{db_path.stem}-{_backup_stamp()}.db"
    with closing(sqlite3.connect(db_path)) as source, closing(sqlite3.connect(target)) as copy:
        source.backup(copy)
    _keep_newest(list(backup_dir.glob(f"{db_path.stem}-*.db")), keep)
    return target


def backup_vault(vault_root: Path, backup_dir: Path, *, keep: int = BACKUP_KEEP) -> Path:
    """Copy the vault before a change and keep only the *keep* newest vault copies.

    Reports are regenerated from ``famed.db``, but a copy lets a change be
    compared before and after, and live synthesis exists only in the vault.
    """
    if backup_dir.resolve().is_relative_to(vault_root.resolve()):
        raise ValueError(f"backup folder {backup_dir} is inside the vault {vault_root}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = _backup_stamp()
    target = backup_dir / f"{VAULT_BACKUP_PREFIX}{stamp}"
    # Copy under a name the prune never matches, so a failed copy cannot
    # displace a complete one.
    partial = backup_dir / f".partial-{VAULT_BACKUP_PREFIX}{stamp}"
    shutil.copytree(vault_root, partial)
    partial.rename(target)
    _keep_newest([p for p in backup_dir.glob(f"{VAULT_BACKUP_PREFIX}*") if p.is_dir()], keep)
    return target


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, params)
    columns = [d[0] for d in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def _cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")


def _table(headers: tuple[str, ...], rows: list[tuple[Any, ...]]) -> list[str]:
    if not rows:
        return ["_None._", ""]
    return [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(_cell(value) for value in row) + " |" for row in rows),
        "",
    ]


def render_user_facts_export(conn: sqlite3.Connection, person_id: str) -> str | None:
    """Render every user-authored fact for one person, or None when there are none."""
    medications = _rows(
        conn,
        "SELECT source_type, source_path, medication_name, medication_type, dose, frequency, "
        "start_date, end_date, status FROM medications WHERE person_id = ? "
        "AND source_type IN ('user_update', 'user_correction') "
        "ORDER BY source_type DESC, source_path, medication_name COLLATE NOCASE",
        (person_id,),
    )
    labs = _rows(
        conn,
        "SELECT source_type, source_path, test_name, value_text, value, unit, observed_at "
        "FROM lab_results WHERE person_id = ? "
        "AND source_type IN ('user_update', 'user_correction') "
        "ORDER BY source_type DESC, observed_at, test_name COLLATE NOCASE",
        (person_id,),
    )
    history = load_user_history_updates(conn, person_id)
    refutations = load_history_refutations(conn, person_id)
    remarks = load_lab_source_remarks(conn, person_id)
    if not (medications or labs or history or refutations or remarks):
        return None

    def kind(row: dict[str, Any]) -> str:
        if row["source_type"] == "user_correction":
            return "correction"
        return f"update {user_update_key_date(str(row['source_path'] or ''))}".strip()

    lines = [
        f"# User-authored facts — {person_id}",
        "",
        f"Exported {datetime.now(UTC).date().isoformat()} from famed.db, the only store of "
        "these facts. Regenerated after every update or correction.",
        "",
        "## Medications",
        "",
        *_table(
            ("Kind", "Medication", "Type", "Dose", "Frequency", "Start", "End", "Status"),
            [
                (
                    kind(r),
                    r["medication_name"],
                    r["medication_type"],
                    r["dose"],
                    r["frequency"],
                    r["start_date"],
                    r["end_date"],
                    r["status"],
                )
                for r in medications
            ],
        ),
        "## Labs",
        "",
        *_table(
            ("Kind", "Test", "Value", "Unit", "Observed"),
            [
                (
                    kind(r),
                    r["test_name"],
                    r["value_text"] if r["value_text"] is not None else r["value"],
                    r["unit"],
                    r["observed_at"],
                )
                for r in labs
            ],
        ),
        "## History updates",
        "",
        *_table(
            ("Update", "Description", "Category", "Date", "Details"),
            [
                (
                    r["update_date"],
                    r["description"],
                    r["category"],
                    r["recorded_date"],
                    r["details"],
                )
                for r in history
            ],
        ),
        "## Refuted or corrected history facts",
        "",
        *_table(
            ("Description", "Date", "Corrected to", "Reason", "Recorded"),
            [
                (
                    r["description"],
                    r["recorded_date"],
                    " ".join(v for v in (r.get("corrected_value"), r.get("corrected_unit")) if v)
                    or "refuted",
                    r.get("reason"),
                    r.get("refuted_at"),
                )
                for r in refutations
            ],
        ),
        "## Lab source remarks",
        "",
        *_table(
            ("Source", "Test", "Remark", "Recorded"),
            [
                (r["source_path"], r["test_name"] or "(panel)", r["remark"], r["recorded_at"])
                for r in remarks
            ],
        ),
    ]
    return "\n".join(lines).rstrip() + "\n"


def write_user_facts_export(conn: sqlite3.Connection, person_id: str, export_dir: Path) -> Path:
    """Refresh ``<export_dir>/<person_id>-user-facts.md``; remove it when no facts remain."""
    path = export_dir / f"{person_id}-user-facts.md"
    content = render_user_facts_export(conn, person_id)
    if content is None:
        path.unlink(missing_ok=True)
    else:
        export_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return path


@contextmanager
def user_write(db_path: Path, person_id: str) -> Iterator[sqlite3.Connection]:
    """Open famed.db for one user write: back up first, commit, then refresh the export.

    Backups go to ``backups/`` and the export to ``exports/`` beside the database.
    Nothing is committed when the body raises. A backup taken for a write that
    failed or changed nothing is dropped, so it never evicts an older useful one.
    """
    backup = backup_database(db_path, db_path.parent / "backups")
    with closing(sqlite3.connect(db_path)) as conn:
        try:
            yield conn
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
        if conn.total_changes == 0:
            backup.unlink(missing_ok=True)
        conn.commit()
        write_user_facts_export(conn, person_id, db_path.parent / "exports")
