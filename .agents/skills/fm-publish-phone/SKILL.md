---
name: fm-publish-phone
description: Rebuild the encrypted phone bundle and upload it to the user's Cloudflare Pages project, so the phone app opens over HTTPS. Each upload is an explicit user action.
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
- Use when the user wants the phone app online, or to refresh the online copy after reports changed.
- Do not use to build a local copy only; that is `fm-export-phone`.
- Do not use to share one person's records with someone else; that is a per-person export (ADR-010).

# Inputs
- Everything `fm-export-phone` needs (generated reports, the Keychain passphrase).
- The user's Cloudflare account, signed in to Wrangler on this Mac.
- The Pages project name in `data/exports/phone-host.txt` (untracked; written on first use).

# Procedure
1. Resolve the project name. Read `data/exports/phone-host.txt`; when it is
   missing (first use), generate a random name that reveals nothing about the
   household or this project, but do not create anything yet.

2. Ask the user to approve this upload, naming the target
   (`https://<project>.pages.dev`, or the address recorded at creation). Never
   upload without that approval, and never reuse an approval from an earlier
   upload.
3. Rebuild through `fm-export-phone` steps 1-2. The export refuses stray files in
   the folder, so a successful rebuild leaves only the app files, `_headers` and
   the encrypted `bundle.json`, all current.
4. Run every Wrangler command from an empty temporary folder, so no git details
   of this repository reach Cloudflare and no `.wrangler/` folder lands in it:

   ```bash
   WRANGLER_DIR=$(mktemp -d)
   PHONE_DIR="$PWD/data/exports/phone"
   (cd "$WRANGLER_DIR" && npx --yes wrangler@4.173.1 whoami)
   ```

   If it is not signed in, ask the user to run
   `! cd "$(mktemp -d)" && npx --yes wrangler@4.173.1 login` (it opens the
   browser). Never handle Cloudflare credentials yourself.
5. First use only: create the project, then save the name. If Wrangler reports
   the name as taken, generate another and ask again (step 2). Read the
   project's `*.pages.dev` address from Wrangler's output; it may differ from
   the name. `--force` is needed here only: when Wrangler detects an agent it
   otherwise turns a new Pages project into a Workers deploy and fails in the
   empty folder. Once the project exists, Wrangler targets Pages directly, so
   step 6 takes no `--force`.

   ```bash
   (cd "$WRANGLER_DIR" && npx --yes wrangler@4.173.1 pages project create <project> --production-branch main --force)
   printf '%s\n' <project> > data/exports/phone-host.txt
   ```

6. Upload:

   ```bash
   PROJECT="$(cat data/exports/phone-host.txt)"  # read before the cd below
   (cd "$WRANGLER_DIR" && npx --yes wrangler@4.173.1 pages deploy "$PHONE_DIR" \
     --project-name "$PROJECT" --branch main \
     --commit-message "phone bundle" --commit-dirty=true)
   ```

7. Check from this Mac, without the passphrase, that the online bundle is the
   one just built and that search engines are told not to index it (a fresh
   upload can take a minute to reach every edge; retry twice before reporting
   a mismatch):

   ```bash
   curl -s "https://<address>/bundle.json" | cmp - data/exports/phone/bundle.json
   curl -sI "https://<address>/" | grep -i '^x-robots-tag: noindex'
   ```

8. Report the result. On first use, tell the user to open the address in Safari
   on the iPhone, unlock with the passphrase and use Share → Add to Home Screen.

# Skeptic pass
- Stop if the rebuild fails; never upload a bundle the current run did not build.
- Stop if the upload folder holds anything but the app files, `_headers` and `bundle.json`.
- Do not claim the phone can read the reports until the user has unlocked them there.
- A project name must not contain a person's name, a family name or a place.
- Never write the project name, its address or its naming pattern into a tracked
  file or commit message: the site's certificate makes its name searchable in
  public logs.

# Output
```md
## Phone Publish
- Address:
- Persons / pages:
- Encrypted bundle size:
- Remote bundle matches local: yes | no
- Next step: open the address on the phone (first use) or reload the app
```

# Hand-off
- Reports look stale -> refresh them through their owning skills, then publish again.
- Wrangler sign-in fails -> the user signs in again (step 4).
