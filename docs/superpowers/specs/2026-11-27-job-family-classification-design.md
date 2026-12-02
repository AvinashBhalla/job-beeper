# Distinct Job Family Classification

## Intent

Break broad role buckets into distinct, searchable occupation families across technology, engineering, business, and other common fields. Use ESCO's occupation hierarchy as a guide while keeping the member catalog small enough to browse. A selected family should not include unrelated specialties just because they share a word such as “engineer” or “analyst”.

## Behavior

- Admin title mappings remain the strongest explicit signal.
- Specific title patterns classify before generic title words.
- When a title is generic, strong skills and responsibility terms in the job description may identify a family.
- If evidence is ambiguous, classify as `Other` instead of guessing a broad family. A generic engineer title with no specialty evidence is labeled `Engineering (Unspecified)`.
- Existing broad category values stay supported for saved profiles and old URLs, but are hidden from new member selections. The classifier stops using them as catch-all rules; legacy `Engineering` maps only to `Engineering (Unspecified)`, while other legacy categories map to their specific families.
- Category filtering remains opt-in and returns only the selected families. Unclassified (`Other`) jobs remain in the unfiltered All Jobs feed and can be found with the explicit `Other` category, so uncertainty does not hide them from the dashboard or make specific filters noisy.

## Approaches

- Import the full ESCO occupation hierarchy and expose it directly. This is broad and maintainable as a source, but would add a very large, unevenly familiar member catalog and require a hierarchy-aware selector.
- Seed a curated set of distinct families informed by ESCO, then combine explicit title rules, description evidence for vague titles, and the existing admin alias review flow. This is the selected approach because it improves precision now without making category selection unwieldy.

## Scope

Add curated families across software and IT, engineering disciplines, product/design, sales/marketing, finance, operations, people, research, healthcare, education, legal, and service work. Apply the same classifier to feed filtering, displayed category, and preference matching. Do not add a new model dependency or ingest the full ESCO dataset in this change.

## Success Criteria

Software Engineer, Civil Engineer, Mechanical Engineer, Financial Analyst, Data Analyst, and Customer Support jobs resolve to distinct families. A generic title can use job-description evidence, and a weak/ambiguous job stays unclassified rather than being forced into an unrelated category.

## Reference

- [ESCO occupation and skill classification](https://esco.ec.europa.eu/en/classification)
- [ESCO hierarchy and occupation mapping FAQ](https://esco.ec.europa.eu/en/about-esco/faq)
- [ESCO API and downloadable data](https://esco.ec.europa.eu/en/use-esco)
