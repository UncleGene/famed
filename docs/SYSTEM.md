# famed — System Snapshot

The current architecture. This file is not history; decisions and their
rationale live in `DECISIONS.md`. Component detail lives in
`docs/references/component-detail.md`.

## Purpose

A local-first family medical vault with AI-assisted ingestion and
evidence-backed reports. Retained source files are the evidentiary base,
`famed.db` is the canonical store, and the Obsidian vault holds reports and
person pages generated from it.

## Layers

| Layer | Design |
|---|---|
| Data | Retained source files, Obsidian vault, SQLite index, rebuildable reference cache, append-only findings ledger. |
| Processing | Inbox orchestrator, category handlers, canonicalizers, report generators, vault validators (`src/famed/`). |
| AI | Business logic skills (`.agents/skills/fm-*`) executed by the live agent. No model-provider layer ships in the runtime (ADR-013). |
| Interface | Agent skills for every user workflow (ADR-015); Obsidian for reading. The vault is also the AI's context for reports and queries (ADR-014). |

## Ingestion Pipeline

```text
Files dropped into data/inbox/ → fm-ingest-inbox
  → Source registration (new / changed / processed / unsupported)
  → Clinical Interpreter (live agent, proposal only)
  → Canonicalizer (deterministic validation, coding, units)
  → Deduplication Engine (reversible links)
  → Human Resolver (only when ambiguous)
  → Data Steward (DB rows, retained source, audit, regenerated vault views)
  → Dependent report refresh (ADR-025)
```

- `fm-ingest-inbox` composes proposal (`fm-inbox-batch-processor` /
  `fm-inbox-freeform-processor`), in-chat verification, deterministic
  persistence (`fm-inbox-execute`), and history fact extraction
  (`fm-history-extract`).
- The orchestrator routes `data/inbox/<person_id>/` by deterministic category
  inference, defaults to a dry run, tries deterministic parsers first, and
  leaves unrecognized sources for attended interpretation (ADR-016).
  Unresolved shared files are resolved by the user (CLI arguments or a TSV
  resolution table).
- Health-summary archives fan out into labs, medications, vitals, immunizations,
  and History review records; the ZIP is the retained source (ADR-017).
- Medication contradictions are persisted and then raised for resolution
  (ADR-042).

## Roles

| Role | Implementation | Constraints |
|---|---|---|
| Clinical Interpreter | Live agent in `fm-*` skills; `clinical_interpreter.py` contracts | Proposal only; output validated by `validate_fact_extraction` (ADR-001). |
| Canonicalizer | Category sync modules (`lab_sync`, `medication_sync`, `history_sync`, …) | Deterministic; no clinical phrase lists for prose (ADR-018). |
| Deduplication Engine | Category modules + shared `dedup_links` | No destructive merge; restoration on owner loss (ADR-006). |
| Human Resolver | The user, via skill prompts and decision bundles | Asked only on ambiguity; resolutions audited (ADR-039, ADR-042). |
| Data Steward | Persistence paths + `storage_contract` | Applies ADR-003; keeps source/vault/DB/audit consistent. |

## Storage Model

Authority: `user_correction / user_update > retained source > famed.db` (ADR-003). Every record and person identity lives only in `famed.db`; the vault is generated from it (ADR-045).

| Surface | Location | Notes |
|---|---|---|
| Retained sources | `data/processed/<person_id>/<Category>/` | Untracked. Archive members referenced as `archive.zip#member.xml`. |
| Vault | `famed-vault/` | Human-readable record (ADR-009, ADR-010). |
| Index | `data/famed.db` | The only store of lab, medication, vitals and History records (`lab_results`, `medications`, `vitals`, `history_records`, `history_facts`; ADR-038, ADR-045) and of user-authored facts; other source-derived tables are rebuildable from higher layers. |
| History and vitals tables | `history_records`, `history_facts`, `vitals` in `famed.db` (`record_tables.py`) | One History record per retained `source_path` and `event_date` (`''` when undated) with its accepted and refuted facts, written by `history_sync.py`. A record awaiting review stores no document text: extraction re-reads the retained source and fails closed when it is unavailable. Vitals are one row per source row keyed by `source_path` and position, written by `vital_sync.py`. `history_fact_tags` holds one navigation tag per distinct fact description (body system, body site, clinical/administrative, optional shared finding, and for a medication fact the drug and its action; ADR-018), written by `history_tags.py` from `fm-history-extract` proposals and carried over by isolated rebuilds. The medical history summary, the Allergies section of `current-medications.md`, pending review and question context read these tables. |
| User-authored facts | `famed.db` only: `user_update`/`user_correction` rows in `lab_results` and `medications`, plus `user_history_updates`, `history_refutations` (a refutation, or a vital sign's corrected value and unit) and `lab_source_remarks` (`user_facts.py`) | No note or retained copy (ADR-045). Each user write backs up the DB to `data/backups/` (five newest kept) and refreshes `data/exports/<person_id>-user-facts.md`; `scripts/setup.py` refreshes every export. |
| Review placeholders | `famed-vault/<person_id>/<stem>-<category>-placeholder.md` | A retained source awaiting extraction; linked from the person page under "Awaiting review" and deleted when its source is imported (ADR-010). |
| Reference cache | `data/reference/`, `famed-reference.db` | RxNorm, LOINC, CPIC, ClinVar, GenCC, targeted gnomAD (ADR-011). |
| Findings ledger | `ledger/findings.jsonl` | Append-only (ADR-027). |
| Audit | `audit_events` view over `audit_event_rows` and `audit_texts` (each repeated text stored once; the view's triggers are the write path) | Append-only; never treated as current state (ADR-043). |

HealthSummary replay combines structured results and reviewed narrative labs
for each XML member before replacing its source-owned rows. Previously applied
narrative reviews require their decision bundles during replay and isolated
rebuild (ADR-039); History facts read from narrative sources replay from the
same cumulative reviewed bundle ([component-detail](references/component-detail.md#retained-semantic-decision-bundles)).
Reviewed PDF-member readings cite the exact member and pages, and replay after
the XML members.
The additive application mode imports reviewed narrative lab rows without
replacing existing records and refreshes the lab report cascade.

Provenance: every record note and source-derived DB row carries the
repo-relative retained `data/processed/...` path. A dated user update's rows
carry `user_update:<person_id>/<date>/<category>` instead (ADR-005).

## Vault Structure

```text
famed-vault/
  <person_id>/
    <person_id>.md        person page: overview, links to every report
    *.md, fhir-export.json   generated reports and exports
    *-placeholder.md      review placeholders
    doctor-visit-packets/
```

- The person page opens with an overview that `person_overview.py` reads from the
  reports in the folder, then groups links to the reports present (for the
  doctor, to discuss, records, genetics, data review, awaiting review, other, exports);
  a group with none is left out. Report writers remove a report with nothing
  to show and leave out sections that hold only a "No …"/"None" note
  (`report_rendering.write_report`; ADR-010, ADR-031). DNA imports have no
  note: `genetics.md` shows the DNA source from `dna_imports`.

- Person data is partitioned; cross-person reads only through declared
  features (family-history context, ADR-028).
- Lab and medication records have no notes: `lab-results.md` and
  `current-medications.md` are their views (ADR-038). Hand-written lab source
  remarks render in `lab-results.md`.

## Report Graph

`dependent_reports.py` declares producer/consumer edges and refreshes in
dependency order after ingestion, corrections, and reference-cache changes
(ADR-025). Main chains:

- **Labs:** `lab-results.md`, `lab-conflicts.md` → `flagged-for-discussion.md` → FHIR →
  medication-safety alerts → health advisory.
- **Medications:** `current-medications.md`, `medication-conflicts.md` →
  `genetics.md` → composites → FHIR.
- **DNA / reference cache:** `genetics.md` (PGx, carrier) → composites.
- **History:** `medical-history-summary.md` → composites for the person and for
  blood relatives whose family-history context reads them.
- **Review:** `pending-review.md` on medication, lab, history, and quarantine
  changes (ADR-043).

The doctor-visit packet is generated on demand and is a dated snapshot; a new
packet replaces earlier ones not marked `keep: true` (ADR-031). Agent-authored
synthesis lives in the health advisory; a deterministic refresh carries it
over, marked stale once anything it was drawn from changed or it is over 30
days old (ADR-026).

## Reports

| Report | Owner |
|---|---|
| `pending-review.md` | `pending_review.py` |
| `lab-results.md`, `lab-conflicts.md`, `flagged-for-discussion.md` | `lab_sync.py` |
| `current-medications.md`, `medication-conflicts.md` | `medication_sync.py` |
| `medical-history-summary.md` | `history_sync.py` |
| `immunizations.md` | `immunization_sync.py` |
| `genetics.md` | `genetics_report.py`, `pgx_coverage.py`, `carrier_screening.py` |
| `medication-safety-alerts.md` | `medication_safety_alerts.py` |
| `health-advisory.md` | `health_advisory.py`, `report_synthesis.py` |
| `doctor-visit-packets/` | `doctor_visit_packet.py` |
| `prs-validation.md` | `prs_validation.py` |
| FHIR bundle | `fhir_export.py` |
| Encrypted phone bundle and PWA, `data/exports/phone/` (ADR-046) | `phone_export.py`, `phone_app/` |

## Rebuild and Replay

- `fm-reprocess-source` replays one retained source through a shared handler
  registry; History replay preflights before mutation (ADR-039).
- `fm-rebuild-vault` replays the retained corpus into isolated storage and emits
  a read-only differential audit against the working store (ADR-040).

## Agent Operations

- Skills live in `.agents/skills/`; `.claude/skills` is a symlink; Gemini and
  Copilot adapters point back to the same files (ADR-012).
- Business logic skills cite capability levels from
  `docs/references/model-capability-matrix.md`.
- `.geminiignore` and `.aiexclude` keep agent indexing away from local medical
  data.

## Non-Success States

`awaiting_user_decision`, `quarantined`, `stale`, `superseded`,
`skipped_user_correction` (an audit event, not a failure).
