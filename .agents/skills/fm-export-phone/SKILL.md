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
- Do not use to upload or host the bundle; hosting is a separate, explicit user action.
- Do not use to share one person's records with someone else; that is a per-person export (ADR-010).

# Inputs
- Generated reports in the vault and persons in `famed.db` (paths per the project guide).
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

3. To preview on this Mac, serve the folder on localhost only, then open `http://127.0.0.1:8765/`:

   ```bash
   python -m http.server 8765 --bind 127.0.0.1 --directory data/exports/phone
   ```

   A phone cannot use the app over plain-HTTP Wi-Fi: browser decryption and offline support need HTTPS or localhost.
4. Report the result.

# Skeptic pass
- Stop if the helper exits non-zero; report its message as written.
- Do not claim the bundle is uploaded or reachable from the phone; this skill only builds it.
- Confirm the output folder holds only the app files and `bundle.json`.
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
- User wants the bundle online for the phone -> hosting step in the plan (not yet a skill).
- Reports look stale -> refresh them through their owning skills first, then rebuild.
