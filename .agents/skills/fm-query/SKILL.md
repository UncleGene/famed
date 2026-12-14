---
name: fm-query
description: Answer a plain-language question about one person's health data using its generated reports and famed.db records as context, with source citations for every claim.
metadata:
  reasoning_class: high
  business_logic: true
  minimum_capability: C3
  capability_reference: docs/references/model-capability-matrix.md
  related_requirements:
    - REQ-015
    - REQ-019
  related_decisions:
    - ADR-013
    - ADR-014
    - ADR-015
---

# When to use
- Use when the user asks a plain-language question about a specific person's health data, such as "What are dummy_alice's current medications?", "Summarize dummy_bob's recent labs", "Does dummy_alice have any lab conflicts?", or "What diagnoses are recorded for dummy_carol?"
- Use when the user wants a cited answer grounded in the person's records rather than a raw lookup.
- Do not use when the user wants to ingest or correct data; route to `fm-ingest-inbox` or `fm-correct-fact`.
- Do not use when the user asks about a report that needs regenerating; run the relevant ingestion or sync workflow first.

# Inputs
- `person_id` - required. The person identifier, for example `dummy_alice`. If unknown, ask the user or enumerate stored IDs with `list_person_ids(conn)`.
- `question` - required. The plain-language question to answer.
- Local repo with `famed-vault/` and `data/famed.db` available.

# Procedure
1. Verify the person exists in `famed.db` (the `persons` table); the helper stops if not. If not found, list available person IDs and ask the user to clarify.
2. Read `docs/references/model-capability-matrix.md` and apply its live-agent-session rule: the agent executing this skill performs the C3 reasoning itself and does not invoke a separately configured model.
3. Assemble the person's context: run `python scripts/query_context.py --person-id <person_id>`. It prints the generated reports first, then the person's lab results, medications and accepted History facts from `famed.db` (ADR-045), each row with its retained source path or user-update key. History facts from notes marked `needs_review` come in a separate block labeled `[UNVERIFIED]`. Do not read record notes under `Labs/`, `Medications/` or `History/` as evidence; the database is the record. Exclude stale artifacts from evidence; mention them only as a coverage gap that may require regeneration.
4. Check for missing expected reports: `lab-results.md`, `current-medications.md`, and `medical-history-summary.md`. If any are absent, preserve that gap and tell the user before presenting the answer.
5. Answer only from the assembled context. Every factual claim must cite its source in brackets: a report filename such as `[Reports/lab-results.md]`, or the retained source path or user-update key of a database row, such as `[data/processed/<person_id>/Labs/<file>]`, and include confidence metadata or verification status appropriate to its supporting rows.

# Skeptic pass
- Do not answer from memory or training data. Use only the context assembled in Procedure step 3.
- The agent executing this skill answers from the person's records itself. There is no separate model provider to invoke.
- Re-check every cited report or row and verify that it supports the claim before answering; surface unsupported claims instead of treating them as valid.
- Notes labeled `[UNVERIFIED]` have not been reviewed. If the answer relies on them, include that caveat.
- Missing expected reports mean the answer may be incomplete. Say so explicitly.

# Output
Return the answer text with source citations. Example:

```md
Dummy Alice's current medications include Zetia 10 mg (active) and Vitamin D
2000 IU (supplement, active) [Reports/current-medications.md]. A medication
conflict was flagged for Atorvastatin because two sources report different
doses [Reports/medication-conflicts.md].
```

If the context is insufficient to answer, state that explicitly and list which reports or record categories are missing.

# Hand-off
- Missing or stale reports -> run `fm-ingest-inbox` or the relevant sync workflow, then re-invoke `fm-query`.
- Correction needed on a persisted fact -> `fm-correct-fact`.
- User wants a structured visit packet -> `fm-prepare-doctor-visit`.
