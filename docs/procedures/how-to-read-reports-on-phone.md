# How to Read Reports on a Phone

## Goal

Build an encrypted, read-only copy of every household member's reports that a
phone browser can open (REQ-026, ADR-046).

## One-time: set the passphrase

Run this in your own terminal; it prompts for the passphrase (at least 12
characters) and stores it in the macOS Keychain. Never paste it into a chat.

```bash
security add-generic-password -s famed -a FAMED_PHONE_PASSPHRASE -w
```

## Build the bundle

Ask your AI CLI:

```text
Use fm-export-phone.
```

Output: `data/exports/phone/`, holding the app files and `bundle.json`
(encrypted). Rebuild after reports change; the phone keeps its remembered key.

## Preview on this Mac

```bash
python -m http.server 8765 --bind 127.0.0.1 --directory data/exports/phone
```

Open `http://127.0.0.1:8765/` and unlock with the passphrase. If that address
still shows an older copy, serve on another port (for example 8766): each port
is a fresh browser origin, with nothing cached or remembered.

## Notes

- The phone needs the folder served over HTTPS; plain-HTTP Wi-Fi does not work.
  Hosting is a separate step (see `docs/PLAN.md`).
- Lock forgets the key on that device. A forgotten passphrase loses nothing:
  set a new one and rebuild.
