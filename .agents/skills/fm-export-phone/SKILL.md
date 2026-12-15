---
name: fm-export-phone
description: Build the encrypted, read-only phone bundle of every household member's generated reports, plus the PWA that opens it, for viewing on a phone.
metadata:
  reasoning_class: low
  business_logic: true
  minimum_capability: C0
  capability_reference: docs/references/model-capability-matrix.md
  related_requirements:
    - REQ-026
    - REQ-021
  related_decisions:
    - ADR-046
    - ADR-015
---

# When to use
- Use when the user wants to read reports on a phone, or to refresh the phone copy after reports changed.
- Do not use to upload or host the bundle; that is `fm-publish-phone`, an explicit user action.
- Do not use to share one person's records with someone else; that is a per-person export (ADR-010).

# Inputs
- Generated reports in the vault and persons in `famed.db` (paths per the project guide). A person with no records of any kind is left out of the bundle.
- The household passphrase in the macOS Keychain (service `famed`, account `FAMED_PHONE_PASSPHRASE`).

# Procedure
1. Check the passphrase slot exists without reading it:

   ```bash
   security find-generic-password -s famed -a FAMED_PHONE_PASSPHRASE >/dev/null && echo present
   ```

   If it is missing, ask the user to add one themselves (at least 12 characters) by running
   `security add-generic-password -s famed -a FAMED_PHONE_PASSPHRASE -w` in their terminal, which prompts for it.
   Never ask for, type, print or store the passphrase yourself.
2. Build the bundle from the repo root:

   ```bash
   python scripts/export_phone.py
   ```

3. Verify without the passphrase that the bundle is not stale:
   `data/exports/phone/bundle.json` must be newer than every vault file
   `<page>.md` for the pages `famed.phone_export.collect_markdown(conn,
   vault_root)` lists; rebuild otherwise. The pages themselves are readable
   only after unlocking, so ask the user for a browser preview only when a
   check needs that (unlocking, content or layout on screen).
4. For a preview, stop any preview server you started earlier, then serve on a
   random free port, a new browser origin with no earlier service worker,
   cache or remembered key; never ask the user to clear site data:

   ```bash
   PORT=$(python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
   python -m http.server "$PORT" --bind 127.0.0.1 --directory data/exports/phone
   ```

   Give the user `http://127.0.0.1:<port>/`.

   A phone cannot use the app over plain-HTTP Wi-Fi: browser decryption and offline support need HTTPS or localhost.
5. Report the result.

# Skeptic pass
- Stop if the helper exits non-zero; report its message as written.
- Do not claim the bundle is uploaded or reachable from the phone; this skill only builds it.
- Confirm the output folder holds only the app files (including `_headers`) and `bundle.json`.
- Old doctor-visit packets may link to retired notes; those show as plain text, not as errors.

# Output
```md
## Phone Export
- Output folder:
- Persons:
- Pages:
- Encrypted bundle size:
- Next step: preview on localhost, or host the folder (separate step)
```

# Hand-off
- User wants the bundle online for the phone -> `fm-publish-phone`.
- Reports look stale -> refresh them through their owning skills first, then rebuild.
