#!/usr/bin/env python3
"""Internal helper for fm-export-phone (REQ-026, ADR-046).

Builds a read-only, encrypted copy of every person's generated vault reports
for the phone PWA. Reports are rendered to HTML here, packed into one JSON
payload, gzip-compressed and encrypted with AES-256-GCM under a key derived
from the household passphrase (PBKDF2-SHA256). The output folder holds only
the static app and the encrypted bundle, so a host serving it never sees
readable health data.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from markdown_it import MarkdownIt
from markdown_it.token import Token

from famed.person_sync import load_persons
from famed.vault_layout import person_dir

APP_DIR = Path(__file__).resolve().parent / "phone_app"
BUNDLE_FILENAME = "bundle.json"
FORMAT = "famed-phone-v1"
KDF_ITERATIONS = 600_000
KEYCHAIN_SERVICE = "famed"
KEYCHAIN_ACCOUNT = "FAMED_PHONE_PASSPHRASE"
MIN_PASSPHRASE_LENGTH = 12

_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
_WIKILINK = re.compile(r"\[\[([^\]]*)\]\]")
_ALIAS_SPLIT = re.compile(r"\\?\|")
# Reports carry raw HTML (charts, spans). Script-capable markup is removed as a
# second guard behind the PWA's Content-Security-Policy.
_UNSAFE_TAGS = "script|iframe|object|embed|style|link|meta|base|form"
_UNSAFE_ELEMENT = re.compile(rf"<({_UNSAFE_TAGS})\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_UNSAFE_TAG = re.compile(rf"</?(?:{_UNSAFE_TAGS})\b[^>]*>", re.IGNORECASE)
_EVENT_ATTRIBUTE = re.compile(r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
_SCRIPT_URL = re.compile(r"""(href|src|xlink:href)\s*=\s*(["']?)\s*javascript:""", re.IGNORECASE)
_CALLOUT_HEADER = re.compile(r"^> ?\[!(\w+)\]([+-]?)[ \t]*(.*)$")
# CommonMark, the dialect Obsidian shows the same reports in.
_MARKDOWN = MarkdownIt("commonmark").enable("table")
# The link back to the person page; the app's own navigation replaces it.
_BACK_LINK = re.compile(r"^\[\[[^\]]*\|(?:<-|←) [^\]]*\]\][ \t]*$", re.MULTILINE)
# Long reports whose sections open on demand: report -> the heading that folds.
_FOLDED_HEADINGS = {"lab-results": "h2", "medical-history-summary": "h3"}
# A table with more columns than this does not fit a phone screen.
_MAX_PLAIN_COLUMNS = 3


class PhoneExportError(RuntimeError):
    """The phone bundle cannot be built."""


@dataclass(frozen=True)
class PhoneExportResult:
    out_dir: Path
    persons: int
    pages: int
    bundle_bytes: int


# Tables whose rows are a person's records; a person with none has only empty
# report shells, which the phone does not show.
_RECORD_TABLES = (
    "lab_results",
    "medications",
    "history_records",
    "vitals",
    "immunizations",
    "dna_imports",
    "user_history_updates",
)


def persons_with_records(conn: sqlite3.Connection) -> set[str]:
    """The persons who have at least one record of any kind."""
    existing = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    found: set[str] = set()
    for table in _RECORD_TABLES:
        if table in existing:
            found.update(
                str(row[0]) for row in conn.execute(f"SELECT DISTINCT person_id FROM {table}")
            )
    return found


def collect_markdown(conn: sqlite3.Connection, vault_root: Path) -> dict[str, str]:
    """Generated Markdown of every person with records, keyed by vault path without `.md`."""
    sources: dict[str, str] = {}
    with_records = persons_with_records(conn)
    for person_id in sorted(set(load_persons(conn)) & with_records):
        folder = person_dir(vault_root, person_id)
        for path in sorted(folder.rglob("*.md")):
            key = path.relative_to(vault_root).with_suffix("").as_posix()
            sources[key] = path.read_text(encoding="utf-8")
    return sources


def _heading_id(text: str) -> str:
    """The anchor a heading gets and a `[[page#heading]]` link points to."""
    return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", text).strip().lower())


def _add_heading_ids(tokens: list[Token]) -> None:
    seen: set[str] = set()
    for opening, inline in zip(tokens, tokens[1:], strict=False):
        if opening.type != "heading_open":
            continue
        texts = [c.content for c in inline.children or [] if c.type in ("text", "code_inline")]
        base = _heading_id("".join(texts))
        anchor, number = base, 1
        while anchor in seen:
            anchor, number = f"{base}-{number}", number + 1
        seen.add(anchor)
        opening.attrSet("id", anchor)


def _label_table_cells(tokens: list[Token]) -> None:
    """Mark up tables for a narrow screen: each cell carries its column name, and
    a table too wide for the screen is classed so the app shows rows as cards."""
    table: Token | None = None
    headers: list[str] = []
    column = 0
    for index, token in enumerate(tokens):
        if token.type == "table_open":
            table, headers = token, []
        elif token.type == "tr_open":
            column = 0
        elif token.type == "th_open":
            headers.append(tokens[index + 1].content)
        elif token.type == "thead_close" and table and len(headers) > _MAX_PLAIN_COLUMNS:
            table.attrSet("class", "wide")
        elif token.type == "td_open":
            text = tokens[index + 1].content.strip()
            token.attrSet("data-label", headers[column])
            if text in ("", "—"):
                token.attrSet("class", "none")
            elif len(text) <= 12:
                token.attrSet("class", "short")
            column += 1


def _html_token(content: str) -> Token:
    return Token("html_block", "", 0, content=content, block=True)


def _out_of_range_count(section: list[Token]) -> int:
    """Rows of a lab section whose latest result is flagged (bold in the Flag column)."""
    return sum(
        token.type == "td_open"
        and token.attrGet("data-label") == "Flag"
        and section[index + 1].content.startswith("**")
        for index, token in enumerate(section)
    )


def _fold_sections(tokens: list[Token], tag: str) -> list[Token]:
    """Wrap each section under a `tag` heading in <details>, open only when it
    holds an out-of-range result."""
    folded: list[Token] = []
    index = 0
    while index < len(tokens):
        if tokens[index].type != "heading_open" or tokens[index].tag != tag:
            folded.append(tokens[index])
            index += 1
            continue
        heading, start = tokens[index : index + 3], index + 3
        end = start
        while end < len(tokens) and not (
            tokens[end].type == "heading_open" and tokens[end].tag <= tag
        ):
            end += 1
        section = tokens[start:end]
        flagged = _out_of_range_count(section)
        badge = f'<span class="count">{flagged} out of range</span>' if flagged else ""
        folded += [
            _html_token(f'<details class="section"{" open" if flagged else ""}><summary>'),
            *heading,
            _html_token(f"{badge}</summary>\n"),
            *section,
            _html_token("</details>\n"),
        ]
        index = end
    return folded


def _resolve_target(target: str, current: str, keys: set[str]) -> str | None:
    """Resolve a wikilink target the way Obsidian does: exact vault path first,
    then a unique path suffix (a bare file name included), preferring the
    linking page's own person folder."""
    if not target:
        return current
    if target in keys:
        return target
    matches = [key for key in keys if key.endswith("/" + target)]
    if len(matches) == 1:
        return matches[0]
    own_folder = current.split("/", 1)[0] + "/"
    local = [key for key in matches if key.startswith(own_folder)]
    return local[0] if len(local) == 1 else None


def _wikilink_html(inner: str, current: str, keys: set[str]) -> str:
    parts = _ALIAS_SPLIT.split(inner, maxsplit=1)
    link, label = parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")
    page, _, heading = link.partition("#")
    resolved = _resolve_target(page.strip(), current, keys)
    text = html.escape(label or heading or page.rsplit("/", 1)[-1])
    if resolved is None:
        return f'<span class="missing-link">{text}</span>'
    anchor = f"~{_heading_id(heading)}" if heading else ""
    return f'<a href="#/{html.escape(resolved)}{anchor}">{text}</a>'


def _convert_callouts(body: str) -> str:
    """Turn each Obsidian callout into its own HTML block. A foldable callout
    (`[!type]-` or `[!type]+`) becomes a <details> element, collapsed for `-`."""
    lines = body.split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        header = _CALLOUT_HEADER.match(lines[index])
        if header is None:
            out.append(lines[index])
            index += 1
            continue
        kind, fold, title = header.group(1).lower(), header.group(2), header.group(3).strip()
        index += 1
        inner: list[str] = []
        while index < len(lines) and lines[index].startswith(">"):
            inner.append(lines[index][2:] if lines[index].startswith("> ") else lines[index][1:])
            index += 1
        title_html = html.escape(title or kind.capitalize())
        if fold:
            state = " open" if fold == "+" else ""
            opening = f'<details class="callout callout-{kind}"{state}>'
            heading, closing = f"<summary>{title_html}</summary>", "</details>"
        else:
            opening = f'<div class="callout callout-{kind}">'
            heading, closing = f'<p class="callout-title">{title_html}</p>', "</div>"
        out.extend(["", opening, heading, "", *inner, "", closing, ""])
    return "\n".join(out)


def render_page(
    source: str, current: str, keys: set[str], person_name: str = ""
) -> tuple[str, str]:
    """Return the page title and its HTML, with wikilinks as in-app links and
    Obsidian callouts as styled blocks. The app's header names the person and
    leads back, so a title's person suffix and the back-link are left out."""
    body = _BACK_LINK.sub("", _FRONT_MATTER.sub("", source, count=1), count=1)
    if person_name:
        suffix = rf"^(# .+?) [—-] {re.escape(person_name)}[ \t]*$"
        body = re.sub(suffix, r"\1", body, count=1, flags=re.MULTILINE)
    title_match = re.search(r"^# (.+)$", body, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else current.rsplit("/", 1)[-1]
    body = _WIKILINK.sub(lambda match: _wikilink_html(match.group(1), current, keys), body)
    tokens = _MARKDOWN.parse(_convert_callouts(body))
    _add_heading_ids(tokens)
    _label_table_cells(tokens)
    folded_tag = _FOLDED_HEADINGS.get(current.rsplit("/", 1)[-1])
    if folded_tag:
        tokens = _fold_sections(tokens, folded_tag)
    rendered = _MARKDOWN.renderer.render(tokens, _MARKDOWN.options, {})
    return title, _strip_unsafe_html(rendered)


def _strip_unsafe_html(rendered: str) -> str:
    rendered = _UNSAFE_TAG.sub("", _UNSAFE_ELEMENT.sub("", rendered))
    rendered = _EVENT_ATTRIBUTE.sub("", rendered)
    return _SCRIPT_URL.sub(r"\1=\2#", rendered)


def build_payload(conn: sqlite3.Connection, vault_root: Path, built_at: str) -> dict[str, Any]:
    persons = load_persons(conn)
    sources = collect_markdown(conn, vault_root)
    keys = set(sources)
    pages: dict[str, dict[str, str]] = {}
    names = {
        person_id: str(person.get("display_name") or person_id)
        for person_id, person in persons.items()
    }
    for key, source in sources.items():
        title, body = render_page(source, key, keys, names[key.split("/", 1)[0]])
        pages[key] = {"title": title, "html": body}
    index = [
        {"path": f"{person_id}/{person_id}", "name": name}
        for person_id, name in sorted(names.items())
        if f"{person_id}/{person_id}" in pages
    ]
    return {"format": FORMAT, "built_at": built_at, "persons": index, "pages": pages}


def _derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(passphrase.encode("utf-8"))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def encrypt_payload(
    payload: dict[str, Any], passphrase: str, salt: bytes, iterations: int = KDF_ITERATIONS
) -> dict[str, Any]:
    """Return the encrypted envelope. The FORMAT string is bound as associated data."""
    plaintext = gzip.compress(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0
    )
    nonce = os.urandom(12)
    key = _derive_key(passphrase, salt, iterations)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, FORMAT.encode("ascii"))
    return {
        "format": FORMAT,
        "kdf": {"name": "PBKDF2-SHA256", "iterations": iterations, "salt": _b64(salt)},
        "cipher": {"name": "AES-256-GCM", "iv": _b64(nonce)},
        "ciphertext": _b64(ciphertext),
    }


def decrypt_envelope(envelope: dict[str, Any], passphrase: str) -> dict[str, Any]:
    """Inverse of encrypt_payload; raises cryptography's InvalidTag on a wrong passphrase."""
    if envelope.get("format") != FORMAT:
        raise PhoneExportError(f"unsupported bundle format: {envelope.get('format')!r}")
    kdf = envelope["kdf"]
    key = _derive_key(passphrase, base64.b64decode(kdf["salt"]), int(kdf["iterations"]))
    plaintext = AESGCM(key).decrypt(
        base64.b64decode(envelope["cipher"]["iv"]),
        base64.b64decode(envelope["ciphertext"]),
        FORMAT.encode("ascii"),
    )
    return json.loads(gzip.decompress(plaintext))


def _reusable_salt(bundle_path: Path) -> bytes | None:
    """Keep the previous bundle's salt so a phone that remembers its key keeps working."""
    try:
        envelope = json.loads(bundle_path.read_text(encoding="utf-8"))
        kdf = envelope["kdf"]
        if envelope.get("format") == FORMAT and int(kdf["iterations"]) == KDF_ITERATIONS:
            return base64.b64decode(kdf["salt"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def write_phone_export(
    conn: sqlite3.Connection,
    vault_root: Path,
    out_dir: Path,
    passphrase: str,
    built_at: str | None = None,
) -> PhoneExportResult:
    """Write the static app and the encrypted bundle into out_dir."""
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        raise PhoneExportError(f"passphrase must have at least {MIN_PASSPHRASE_LENGTH} characters")
    payload = build_payload(
        conn, vault_root, built_at or datetime.now(UTC).isoformat(timespec="seconds")
    )
    if not payload["pages"]:
        raise PhoneExportError(f"no generated reports found under {vault_root}")
    out_dir.mkdir(parents=True, exist_ok=True)
    app_files = sorted(asset for asset in APP_DIR.iterdir() if asset.is_file())
    expected = {BUNDLE_FILENAME, *(asset.name for asset in app_files)}
    (out_dir / f"{BUNDLE_FILENAME}.tmp").unlink(missing_ok=True)
    unexpected = sorted(path.name for path in out_dir.iterdir() if path.name not in expected)
    if unexpected:
        # The folder is uploaded as is, so anything else in it would be published too.
        raise PhoneExportError(
            f"{out_dir} holds files that are not part of the export: {unexpected}"
        )
    bundle_path = out_dir / BUNDLE_FILENAME
    salt = _reusable_salt(bundle_path) or os.urandom(16)
    envelope = encrypt_payload(payload, passphrase, salt)
    if decrypt_envelope(envelope, passphrase) != payload:
        raise PhoneExportError("bundle did not decrypt back to its payload")
    for asset in app_files:
        shutil.copyfile(asset, out_dir / asset.name)
    staged = out_dir / f"{BUNDLE_FILENAME}.tmp"
    staged.write_text(json.dumps(envelope), encoding="utf-8")
    staged.replace(bundle_path)
    return PhoneExportResult(
        out_dir=out_dir,
        persons=len(payload["persons"]),
        pages=len(payload["pages"]),
        bundle_bytes=bundle_path.stat().st_size,
    )


def read_keychain_passphrase(
    service: str = KEYCHAIN_SERVICE, account: str = KEYCHAIN_ACCOUNT
) -> str:
    result = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-a", account, "-w"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise PhoneExportError(
            f"no passphrase in Keychain (service {service!r}, account {account!r}); add one with: "
            f"security add-generic-password -s {service} -a {account} -w"
        )
    return result.stdout.rstrip("\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build the encrypted phone bundle and PWA.")
    parser.add_argument(
        "--vault-path", default="famed-vault", help="Obsidian vault (default: famed-vault)."
    )
    parser.add_argument(
        "--db-path", default="data/famed.db", help="famed SQLite DB (default: data/famed.db)."
    )
    parser.add_argument(
        "--out-dir",
        default="data/exports/phone",
        help="Folder to write the static app and bundle into (default: data/exports/phone).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db_path = Path(args.db_path)
    if not db_path.exists():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1
    try:
        passphrase = read_keychain_passphrase()
        with sqlite3.connect(db_path) as conn:
            result = write_phone_export(conn, Path(args.vault_path), Path(args.out_dir), passphrase)
    except PhoneExportError as exc:
        print(f"Phone export failed: {exc}", file=sys.stderr)
        return 1
    print(f"Phone export: {result.out_dir}")
    print(f"Persons: {result.persons}")
    print(f"Pages: {result.pages}")
    print(f"Encrypted bundle: {result.bundle_bytes} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
