# Family Members

```dataview
TABLE display_name AS "Name", birth_year AS "Birth Year", sex AS "Sex"
FROM "Persons"
WHERE person_id
SORT display_name ASC
```

## Family Relationships

```dataview
TABLE WITHOUT ID
    file.link AS "Person",
    rel.relationship_type AS "Relationship",
    link(rel.target_person_id) AS "Related Person"
FROM "Persons"
FLATTEN relationships AS rel
WHERE rel
SORT display_name ASC
```

## Lab Results

Each person's lab results are in their reports: `lab-results.md` (all results,
newest first) and `flagged-for-discussion.md` (what to raise with a clinician),
linked from `Records/<person_id>/Reports/_index`.
