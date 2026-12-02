# Job Family Classification Implementation Plan

> **For agentic workers:** Follow this plan task by task.

**Goal:** Classify jobs into distinct, ESCO-informed role families across the market and use that result consistently in feed filters and preference matching.

**Architecture:** Extend the existing shared role catalog and classifier in `v2/radar.py`; pass description text to the same classifier for vague titles. Keep current admin aliases and old saved category labels compatible. Update the dashboard's initial role-filter options to match the seeded catalog.

**Tech Stack:** Python, SQLite, existing dashboard JavaScript.

**Spec:** `docs/superpowers/specs/2026-11-27-job-family-classification-design.md`

## Files

- `v2/radar.py` — curated category labels, title and description classification, and matching/feed call sites.
- `dashboard/app.js` — static initial category filter options.
- This spec and plan — intent and implementation record.

## Tasks

- [x] Add distinct canonical families across technology, engineering disciplines, business, services, and other major job areas while retaining legacy labels for saved preferences and hiding broad legacy labels from new member choices.
- [x] Refine `_feed_role_category` so exact/admin mappings and specific title rules beat generic terms; use bounded description evidence for ambiguous titles and return `Other` when evidence is weak.
- [x] Use title plus description consistently in preference matching, SQL feed category filtering, and returned job category labels.
- [x] Update the dashboard's initial role options and manually review the changed paths.

## Review Focus

- Generic `Engineer`, `Analyst`, or `Manager` titles must not be assigned by a broad keyword when description evidence is weak.
- Generic engineering titles without specialty evidence are labeled `Engineering (Unspecified)` and cannot match specific engineering families.
- Specific disciplines must classify before generic words (for example, Mechanical Engineer before Engineering).
- Existing custom/admin title mappings and saved category labels remain usable.
- All Jobs without a category filter continues to include jobs classified as `Other`.
- Selecting a category returns only that category; unclassified jobs remain reviewable through All Jobs and the explicit `Other` filter.
