---
name: fm-history-extract
description: Extract structured facts automatically from the retained sources of History records awaiting review in famed.db. Auto-accepts high and medium confidence facts without interactive per-fact confirmation. Medium confidence facts are marked for review. Vitals are included. Also tags each fact description with the body system, body site and relevance that place it in the medical history report, and each medication fact with its drug and action for pending review.
metadata:
  reasoning_class: medium
  business_logic: true
  minimum_capability: C2
  capability_reference: docs/references/model-capability-matrix.md
---

# When to use
- Use to extract structured facts for one or more History records in `famed.db` that have `verification_status: needs_review`.
- Use as the default post-ingestion step after `fm-ingest-inbox` creates History review records.
- Use when re-extracting a History record after `fm-reprocess-source`.
- Use for batch extraction across all `needs_review` records for a person.
- Do NOT use when you want interactive per-fact confirmation; use `fm-inbox-freeform-processor` step 15 instead.
- Do NOT use when the source is a new document type not yet in the vault; run `fm-ingest-inbox` first.

# Inputs
- Person identifier, or one record named by its retained `source_path` and `event_date`. A person_id processes all of that person's `needs_review` records.
- Optional: `--dry-run` flag to show what would be accepted without persisting.
- Optional: `--tag-only` to run only the tagging step (step 14) over every
  untagged accepted fact.
- Optional isolated rebuild mode: explicit vault, database, and processed-source
  roots plus a decision-bundle output path. This mode proposes only; it never
  reads working accepted facts or persists directly.

# Procedure
1. Resolve the target from the History records in `famed.db` (the database in
   isolated rebuild mode; otherwise `data/famed.db`). A record is identified by
   its retained `source_path` and `event_date`. If a person_id is given, list
   that person's records with `verification_status` `needs_review`:
   ```
   python -c "
   import sqlite3
   from famed.record_tables import load_history_records
   conn = sqlite3.connect('<db_path>')
   for r in load_history_records(conn, '<person_id>'):
       if r['verification_status'] == 'needs_review':
           print(r['source_path'], r['event_date'])
   "
   ```
   If a source_path and event_date are given, verify that record exists with that status.
2. For each resolved record, take `source_path`, `person_id`, `source_file_name`, and `event_date` from the record.
3. Read the text from the retained source, the only place History text is
   kept. `load_retained_history_document` resolves canonical `data/processed/...`
   provenance (beneath the explicit processed root in isolated rebuild mode),
   reads a named archive member from its retained ZIP, parses C-CDA XML, extracts
   PDF text and OCRs `.tif`/`.tiff` scans (OCR requires Tesseract):
   ```
   python -c "
   from pathlib import Path
   from famed.history_sync import load_retained_history_document
   _, doc, _ = load_retained_history_document(Path('famed-vault'), '<source_path>')
   for s in doc.sections:
       print(s.title + ':\n' + s.text)
   "
   ```
   Pass `processed_root=Path('<processed_root>')` in isolated rebuild mode. If it
   raises because the source is unavailable or unreadable, skip the record, leave
   it at `needs_review`, and record `skipped: source_unavailable`.
4. Extract structured candidate facts from the source text using your own AI capability. Extract all of:
   - **Diagnoses** — condition name, ICD-10 code if present, recorded date (encounter date if condition-level date absent), evidence snippet.
   - **Procedures** — procedure name, CPT/SNOMED if visible, date, evidence snippet.
   - **Medication changes** — medication name, change type (started/stopped/dose changed/continued), recorded date, evidence snippet. Assign `medication_type` (prescription/otc/supplement) where determinable.
   - **Follow-up orders** — description, due date if stated, evidence snippet.
   - **Vitals** — one fact per measurement (systolic BP, diastolic BP, weight, height, BMI, temperature, O2 saturation, pulse). Include value, unit, and recorded date.
   - **Key clinical findings** — lab results embedded in visit notes, imaging findings, pathology results.
   - **Immunizations and screenings** — vaccine names/dates and explicit screening encounters or orders.
   For C-CDA/IHE health-summary documents, assume the source is mixed-category unless section evidence proves otherwise. Do not stop after diagnoses/procedures; scan medication, results, vital-sign, immunization, encounter, and plan sections.
5. Assign confidence to each extracted fact:
   - `high` — explicitly stated with an unambiguous date and value/status; ICD/code included when present. No inference required.
   - `medium` — stated but date is inferred from context, code is inferred, value is approximate, or source sections contain an apparent contradiction.
   - `low` — derived by implication, no direct textual support, or contradictory evidence.
6. Apply the acceptance policy:
   - `high` confidence → accept silently.
   - `medium` confidence → accept and set `confidence: medium` in the fact row. They appear in the medical history summary report with the confidence label so the caregiver can spot-check.
   - `low` confidence → exclude from persistence. Record in the output summary only.
7. Build the `accepted_rows` list for all accepted facts. Each row must have at minimum `description`. Include `category`, `icd_10_code`, `recorded_date`, `value`, `unit`, and `confidence` where available. For vitals, set `category: vital_sign`, `value: <numeric>`, `unit: <unit>`.
   Use category values that downstream reports already understand where possible: `diagnosis`, `procedure`, `medication`, `vital_sign`, `lab`, `immunization`, `screening`, `imaging_finding`, `follow_up`, or `other`.
8. In isolated decision-bundle mode, stop before persistence. Write
   `famed.history-extraction-decisions.v1` JSON with one decision per source:
   canonical `source_path`, SHA-256 of the isolated retained file (the containing
   ZIP for an archive member), and a complete
   `clinical_interpreter.fact_extraction.v1` extraction payload. Use numeric
   confidence, include source evidence, exclude below-threshold proposals, and
   do not read or copy facts from the working vault. Hand the bundle to
   `fm-rebuild-vault`.
9. If `--dry-run` is specified, stop here and output the candidate table. Do not call `accept_history_candidates`.
10. If accepted_rows is non-empty, call `accept_history_candidates` via:
   ```
   python -c "
   import json, sqlite3
   from pathlib import Path
   from famed.history_sync import accept_history_candidates
   rows = json.loads(open('/tmp/famed_history_extract_rows.json').read())
   conn = sqlite3.connect('data/famed.db')
   accept_history_candidates(
       conn=conn,
       vault_root=Path('famed-vault'),
       person_id='<person_id>',
       source_path='<source_path>',
       event_date='<event_date>',  # None for an undated record
       accepted_rows=rows,
       extraction_mode='clinical_interpreter',
   )
   conn.commit()
   conn.close()
   "
   ```
   Write the `accepted_rows` list as JSON to `/tmp/famed_history_extract_rows.json` before running the command. Remove the temp file after the call succeeds.
11. `accept_history_candidates` writes only the History record and its facts in `famed.db` — it does not write the `immunizations` table. If any accepted fact has `category: immunization`, also persist it into the `immunizations` table via `persist_immunization_rows`, the same Data Steward gate a structured immunization import uses:
    ```
    python -c "
    import sqlite3
    from pathlib import Path
    from famed.lab_sync import source_file_checksum
    from famed.immunization_sync import persist_immunization_rows
    conn = sqlite3.connect('data/famed.db')
    source_path = Path('<source_path>')
    persist_immunization_rows(
        conn=conn,
        vault_root=Path('famed-vault'),
        person_id='<person_id>',
        processed_source_path='<source_path>',
        checksum=source_file_checksum(source_path),
        source_type='history_extract',
        rows=[
            {
                'vaccine_name': '<vaccine name from the fact description>',
                'cvx_code': '<CVX code if stated in source, else None>',
                'administered_date': '<recorded_date>',
                'status': 'completed',
                'lot_number': '<lot number if stated in source, else None>',
                'evidence_snippet': '<evidence>',
            },
            # one dict per accepted immunization-category fact from this record
        ],
        retained_source=True,
    )
    conn.commit()
    conn.close()
    "
    ```
    Pass every accepted immunization-category fact from this record in one `rows` list (not one call per fact). Skip this step entirely when no accepted fact has `category: immunization`.
12. If accepted_rows is empty after semantic review, call `remove_history_review_without_facts` so the no-use record is deleted while the retained source file and audit trail remain:
   ```
   python -c "
   import sqlite3
   from pathlib import Path
   from famed.history_sync import remove_history_review_without_facts
   conn = sqlite3.connect('data/famed.db')
   remove_history_review_without_facts(
       conn=conn,
       vault_root=Path('famed-vault'),
       person_id='<person_id>',
       source_path='<source_path>',
       event_date='<event_date>',  # None for an undated record
       excluded_low_confidence=<low_confidence_count>,
   )
   conn.commit()
   conn.close()
   "
   ```
   Use this only after reading the source and confirming no high- or medium-confidence structured facts should be accepted. Explicit negative clinical facts, encounter metadata, care-team details, immunizations, medication absence/presence, allergy absence/presence, and active-problem absence/presence count as useful facts when source-backed. If the source could not be read, leave the record at `needs_review` and record `skipped: source_unavailable`.
13. Repeat steps 2–12 for each resolved record.
14. Tag every accepted fact description that has no navigation tag yet, or,
    for a medication fact, no `medication_action` (ADR-018). This also covers facts from deterministic C-CDA extraction and
    replays, so run it even when no record needed extraction; `--tag-only`
    runs just this step. List the untagged descriptions:
   ```
   python -c "
   import sqlite3
   from famed.history_tags import untagged_history_descriptions
   conn = sqlite3.connect('data/famed.db')
   print(*untagged_history_descriptions(conn), sep='\n')
   "
   ```
   For each description propose one tag from the description's meaning alone:
   - `body_system`: one key of `famed.history_tags.BODY_SYSTEMS`. Use the organ
     system the fact is about, even for a test, procedure, plan or medication
     change (an elbow ultrasound and a patch started for elbow tendinitis are
     both `musculoskeletal`). Use `family_history` for a relative's condition,
     `social_history` for tobacco, alcohol, occupation and similar,
     `allergy_intolerance` for allergies and drug intolerances, `prevention`
     for screening, routine exams and immunizations, `medications` only for a
     medication change with no stated condition, and `general` for
     constitutional findings or tests not tied to one organ system.
   - `body_site`: a short noun phrase naming the body part or topic, with
     laterality when the description gives it (`Right elbow`, `Colon and
     rectum`, `Lungs`, `Lipids`); reuse a site already used for the same part
     (check `load_history_fact_tags`); leave it empty when the system needs no
     subdivision.
   - `relevance`: `administrative` for visit and encounter entries, billing or
     encounter-reason codes with no clinical content (preprocedural lab
     encounter, "other specified postprocedural states", screening-encounter
     codes duplicated by a result, an abnormality code that names neither
     what is abnormal nor where, such as "abnormal finding of diagnostic
     imaging"), coverage or scheduling outcomes, and
     provider or care-team details; otherwise `clinical`. A finding, a result,
     a decision a clinician made or a risk factor is always `clinical`, and so
     is an abnormal result that names its organ or site ("abnormal CT scan" of
     the chest, "nonspecific abnormal finding of lung field").
   - `finding` (optional): a short name for the single finding the
     description states, given only when another description states the same
     finding in other words (`Tubular adenoma — rectum` for both "Rectal
     polyp: tubular adenoma" and "Tubular adenoma of rectum"). Same-day facts
     with one finding under one heading render once. Never give a summary of
     several findings, or a finding with a different size, grade or side, the
     same name as one of them. Reuse an existing finding name exactly.
   - `medication` and `medication_action` (every `category: medication` fact,
     and only those): `medication_action` is `start`, `change` (dose or
     frequency), `stop`, `hold` (a temporary pause around a procedure, after
     which the drug resumes), or `none` (no change to one drug, such as "No
     medications documented"). `medication` is the drug's lowercase generic
     name as it would appear in the medication list (`nitroglycerin`, not the
     brand or the form), required for `start`, `change` and `stop`. A start,
     change or stop that the medication list does not show is listed in
     `pending-review.md` until the user records it with
     `fm-record-user-update`. The list of untagged descriptions includes a
     medication fact whose tag has no `medication_action`.
   Write the proposals as a JSON list of `{description, body_system,
   body_site, relevance, finding, medication, medication_action}` to a temp
   file, then store them; one invalid row stores none:
   ```
   python -c "
   import json, sqlite3
   from famed.history_tags import record_history_fact_tags
   conn = sqlite3.connect('data/famed.db')
   record_history_fact_tags(conn, json.load(open('<tags_json>')))
   conn.commit()
   "
   ```
   Then regenerate the medical history summary of every person whose facts
   were tagged (`write_medical_history_summary_report`) and, for a fact tagged
   `allergy_intolerance`, the current medications report that lists it under
   Allergies (`write_current_medications_report`). After tagging a medication
   fact, refresh pending review (`refresh_pending_review_reports`). To fix a
   wrong tag, record the description again with the corrected tag.
15. Verify the person's `pending-review.md` was refreshed and the resolved record
    is absent from the current queue. A remaining entry must correspond to a
    still-current `needs_review` record.
16. Output the structured extraction result (see Output section).

# Skeptic pass
- Stop if any accepted fact would be written without going through `accept_history_candidates` (the deterministic Data Steward gate).
- Stop if an accepted `category: immunization` fact is left unpersisted to the `immunizations` table — `accept_history_candidates` alone does not write it there; `persist_immunization_rows` must also be called.
- Stop if the retained source cannot be read; do not invent facts, read text from anywhere else, or mark the record reviewed.
- Stop if the record's `person_id` does not match the person being processed.
- Stop if a vital sign is bundled as a single multi-measurement string instead of separate facts.
- Stop if a mixed C-CDA/IHE source has labs or medications in the source text but the extraction result only contains generic history narrative.
- Stop if a C-CDA source with encounter details, explicit negative clinical statements, or care-team data would be treated as having no useful facts.
- Stop if the proposed improvement would add deterministic clinical phrase lists or broad keyword inference to split/interpret heterogeneous prose. Per ADR-018, semantic interpretation belongs in this AI-assisted skill output; deterministic code validates and persists the resulting schema-shaped facts.
- Stop if `--dry-run` is not honored when specified.
- Stop if a `finding` name would merge two facts that differ in site, size,
  grade, laterality or result, or merge a summary with one of its parts.
- Stop if a tag would hide a clinical fact as `administrative`, or if a fact
  about one organ is tagged by the specialty of the visit rather than by the
  organ it concerns.
- Stop if isolated decision-bundle mode reads a working accepted fact, omits
  canonical provenance/checksum/evidence, contains a below-threshold proposal,
  or persists before the rebuild validates the bundle.

# Output
```md
## History Extraction Result
- Records processed:
- Records skipped (source unavailable / all low-confidence):
- Tags recorded: <n> (administrative: <n>); still untagged: <n>
- Per record:
  - Source: <source_path>
  - Event date: <event_date or undated>
  - Facts accepted (high confidence):
    | Description | Category | ICD-10 | Date | Value | Unit |
    | ...         | ...      | ...    | ...  | ...   | ...  |
  - Facts accepted (medium confidence — marked for review):
    | Description | Category | ICD-10 | Date | Value | Unit |
    | ...         | ...      | ...    | ...  | ...   | ...  |
  - Facts excluded (low confidence):
    - <description> — reason: <reason>
  - Outcome: accepted <n> facts / skipped / error
```

# Hand-off
- Accepted facts persisted → `accept_history_candidates` updates the History record in `famed.db` and regenerates `medical-history-summary.md`; accepted immunization-category facts additionally persist to the `immunizations` table via `persist_immunization_rows`.
- No accepted facts after semantic review → `remove_history_review_without_facts` deletes the no-use record, preserves retained source/audit history, and regenerates `medical-history-summary.md`.
- Medium confidence facts → stored with `confidence: medium`; the caregiver spot-checks them in the medical history summary report.
- Low confidence facts → listed in output only; no persistence.
- Source unavailable → record left at `needs_review`; the operator must restore the retained source or run `fm-reprocess-source`.
- Isolated decision bundle → `fm-rebuild-vault` validates source/person/checksum
  binding and applies proposals through the normal deterministic gates.
- Schema change needed → `data-contract-designer` → host-provided validation planning.
