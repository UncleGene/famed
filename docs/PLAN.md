# famed — Plan

Forward-looking work only. Completed work is described by the current docs and
code, not recorded here. Remove an item in the commit that completes it.

## Planning Rules

Project rules (authority order, AI non-authority, completion gates, Pyrefly,
confirmation before implementation) live in `AGENTS.md`. Rules for every new
slice:

- An importer is complete only when repeated runs are idempotent and equivalent
  facts from different sources converge without duplicates.
- A note type is complete only when it is reachable from vault navigation.
- Public reference data stays in the untracked cache.
- Deterministic parsing stays bounded (ADR-018). Semantic gaps go to the Clinical
  Interpreter plus deterministic validation, not to new phrase lists.
- User-facing vertical slices come before platform generalization.
- Format support is demand-driven: add a format when real files or
  representative fixtures need it.
- Structured caregiver-prepared inputs (CSV/YAML) are valid as exports,
  migration aids, or fixtures; they do not displace free-form text/PDF intake.
- AI-dependent behavior lands as skills, schemas, fixtures, and manual
  verification flows (ADR-013).
- Every user-facing workflow is a skill (ADR-015). Scripts are internal helpers.
- New report types need explicit approval.

## Failure Modes Registry

Guardrails every importer and report must honor.

| Area | Failure mode | Guardrail |
|---|---|---|
| Medication import | Weak person match accepted | Deterministic person resolution or explicit confirmation before persistence |
| Medication import | Unparseable document date persisted | Quarantine invalid or ambiguous dates |
| Medication import | RxNorm null with no review path | Reviewed RxNorm lane + visible `unresolved` state |
| Medication import | Refill window stored as therapy end | `authorized_through` separate from `end_date` (ADR-041) |
| Medication import | Export date taken as list currency | Judge a list by its drugs' start dates, never by archive or import date (ADR-041) |
| Legacy migration | A user-fact note deleted before its facts are proven in the DB | Check every note and copy against `famed.db` in one transaction; delete files only after commit |
| History summary | One finding restated several ways on one day renders as several lines | The interpreter names the shared finding in its tag; no render-time phrase matching (ADR-018) |
| History summary | A source vital entered in the wrong unit widens the snapshot range | Correct its value and unit through `fm-correct-fact` once the user confirms (ADR-004); never drop it silently |
| Retained-source replay | A replay silently removes or rewrites rows outside the category being fixed | Compare the person's rows in every category against the pre-run backup and explain each removal before continuing |
| Lab import | One retained source key shared by several imports, so the last import replaces the others' rows | Each archive member is its own `source_path`; record unmatched rows during note retirement, including different analytes with the same numeric value |
| Test isolation | A test writes fixtures into the live processed tree | Writers resolve storage from an injected root; tests run from an unrelated CWD |
| Cross-source matching | The same draw dated differently across sources (local date vs UTC timestamp) | Match on analyte plus value with a one-day tolerance anchored on the value |
| Review surfaces | "Nothing found" read as "checked, nothing found" | Report only absence that was established; an empty report or section is left out, while a "not available yet" note stays; a composite counts an absent conflicts report as none, never as checked when its source is missing; verify suppression rules against real data (ADR-031, ADR-042) |
| Fact comparison | A missing value compared as a value | Compare per axis; exclude silent rows from that axis (ADR-042) |
| C-CDA dates | UTC timestamp truncated to the next calendar day | Re-express in the document's declared offsets; fail closed on disagreement (ADR-041) |

## Release Gates

- Re-running an ingest is idempotent.
- Equivalent facts from different sources converge without duplicates.
- Generated notes are linked into the vault graph.
- Retained sources keep their meaningful original filenames and stable paths.
- Reference data is rebuildable from the untracked cache.
- Tests cover normalization and duplicate detection for touched categories.
- No AI-assisted path bypasses deterministic validation.
- Corrections and deletions refresh or mark affected outputs.
- Docs and traceability are current.
- Simplification and review passes are done; tests and Pyrefly pass.

## Not In Scope

- Dosing recommendations, clinical-grade PGx interpretation, diagnosis, or
  treatment plans.
- TTS, voice, chat UI, or genome-browser surfaces.
- New report types without explicit approval.

## Next

In order. Each item still goes through scoping and user confirmation before
implementation.

1. **Storage reduction.** Retire processed files whose facts other retained
   files already cover; let a newer health-history export from the same network
   replace the older one; replace re-downloadable DNA sources with a textual
   reference to what to re-download from the vendor; sweep data the vault and DB
   keep without need. Must keep source-first authority (ADR-003) and reversible,
   audited removal (ADR-006); likely amends ADR-017 and ADR-044.
   - **Further lossless DB compaction.** Remaining candidate: `genotype_calls`
     (about 94 MB: text rsIDs and allele pairs). Its size repeats in every
     database snapshot in `data/backups/` (up to five), while all retained
     health-summary ZIPs total about 70 MB and DNA files about 33 MB, of which
     only superseded or re-downloadable ones would go.
2. **Native phone app (probably).** Reads the Mac over home Wi-Fi, beside the
   encrypted web app (REQ-026, ADR-046).

## Possible Future Work

Not scheduled. Each item needs a concrete trigger and its own decision before
work starts.

| Item | Trigger |
|---|---|
| HL7 v2 lab messages | A real source or representative fixture |
| Local web UI / API (localhost only) | Explicit request; must not create conflicting editable state |
| Public demo fixtures ("drop documents, get a packet") | Explicit request |
| Wearable summaries (Apple Health, Oura) | Explicit request; daily summaries only, evidence capped at E3 |
| PRS score rendering | A model-specific decision pinning score models and reporting rules (ADR-024) |
| GWAS Catalog ingestion | A concrete PRS need |
| Interaction severity scoring | A source-backed non-normal phenotype × medication pair and an approved non-dosing contract |
| External FHIR profile validation | A concrete exchange target |
| Per-person export for sharing | A sharing requirement (ADR-010) |
| Encryption of `famed.db`, its backups and user-fact exports | The data leaves a FileVault-protected disk (sync, cloud backup, shared machine), or a concrete threat model; needs its own decision on key storage and the SQLite build. The phone bundle is already encrypted (ADR-046) |

## Open Findings

| Finding | State | Handling |
|---|---|---|
| Only the medication C-CDA extractor resolves UTC timestamps to the document's local date; lab, vital, immunization, and document-date paths still truncate. | Adopting `local_offsets` is one change per extractor, but labs already rely on the ±1-day matching guard. | Adopt per extractor when a concrete defect appears; verify against retained sources. |
| Frequency normalization treats a titration instruction ("start ½ tablet daily, then increase…") as a frequency, and parses a tablet count as a dose. | Latent: both are excluded from contradiction comparison. | Fix with other frequency-normalization work. Do not rewrite provider text. |
| `_medication_conflict_name_key` groups by the first parenthetical brand alias, so a brand-labeled and a generic-labeled entry for the same drug are compared separately. | No contradiction is lost today. | Decide between brand alias and ingredient as the key; check dedup impact first. |
| Structured C-CDA vitals in the `vitals` table stay `needs_review` with no step that confirms them; the history snapshot shows vitals from History facts instead, so the two stores hold the same readings and only one reaches a report. | Every `vitals` row is `needs_review`; diagnosis-support prompts skip them. | Decide whether one store is retired or the structured rows are accepted on import (REQ-010). |
| Some vitals, medication and History rows cite retained C-CDA visit summaries that `data/processed` no longer holds (only same-date PDFs), so replay cannot reproduce them; History replay fails closed on those two sources. | Rows kept in `famed.db`; replay parity excludes them. | Trace where the XML sources went (backups, archive members) before restoring or retiring those rows. |
| Two retained domain-study PDFs carry a filing date in their name that differs from the study date in the text (an ECG and an echocardiogram, filed two months late), so their History records are keyed on the filing date. | Facts carry the study date; the record key does not. | Decide whether a record key follows the study date; if so, re-key through an audited rename after re-reading the source. |
| Ingestion keeps no source-bound decision for facts the Clinical Interpreter accepts from narrative History sources, so each such import is again unreplayable until its decision is added to the reviewed bundle by hand. | Every retained source imported so far is covered. | Decide whether accepted interpreter extractions are recorded as retained decisions at ingestion (ADR-039). |
| A medication started, changed or stopped in a narrative visit note is accepted only as a History fact, so it never reaches the medication list or the safety alerts. | Nothing compares accepted `medication` History facts with `medications`. | Decide whether such facts are proposed as medication updates at review, or listed under Pending review. |
| The advisory's lung, aneurysm and osteoporosis reminders say "if …" even when the History already records the risk factor, and the blood pressure reminder ignores recent readings. | Reminders are age-based; only labs and colonoscopy set currency (ADR-019). | Needs a structured risk-factor fact and a chosen blood pressure interval; no keyword matching (ADR-018). |
| `lab_sync.py` and `history_sync.py` are very large modules. | No decomposition planned. | Revisit when one fix touches more than three unrelated concerns, or a bug is hard to isolate. |
