# Family Members

```dataview
TABLE display_name AS "Name", birth_year AS "Birth Year", sex AS "Sex"
FROM ""
WHERE record_type = "person"
SORT display_name ASC
```

## Family Relationships

```dataview
TABLE WITHOUT ID
    file.link AS "Person",
    rel.relationship_type AS "Relationship",
    link(rel.target_person_id) AS "Related Person"
FROM ""
WHERE record_type = "person"
FLATTEN relationships AS rel
SORT display_name ASC
```

## Reports

Each person has one folder named by their person id. Its person page
(`<person_id>/<person_id>.md`) links every report: lab results, flagged items
to raise with a clinician, medications, history, genetics and doctor-visit
packets.
