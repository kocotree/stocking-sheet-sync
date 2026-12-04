# JD historical snapshot repair

> **For agentic workers:** Use executing-plans to implement this plan task-by-task.

**Goal:** Read existing JD history from both current and archive tables while preserving filled cells.
**Architecture:** Extend the existing snapshot reader with an optional archive table. Use the same bounded SKU/date predicates on both tables. Deduplicate identical cross-table copies only; retain conflicts and within-table duplicates for existing validation.
**Tech Stack:** Python, PostgreSQL, pytest, Docker.
**Spec:** User request in this chat: verify the cause before changing anything, restore future automatic filling, never overwrite the manually completed delivery sheet.

## Global Constraints
- Do not change forecasts, formulas, trigger conditions, notification recipients or other platforms.
- No production sheet writes or replay of existing business tasks during verification.
- Read-only production queries limited to known SKUs/date ranges with a 5-second timeout.
- Preserve production configuration differences; deploy only tested reader changes and the archive setting after evidence establishes necessity.

## Review Focus
- Current-only, archive-only and windows spanning both sources.
- Identical overlap must not double count; conflicting overlap must not silently choose a value.
- Duplicate, missing and invalid data must retain existing protections.
- Existing values, formulas and human demand cells must remain unchanged.
- Source data arriving after a task runs is separate from archive lookup; do not claim this repair guarantees upstream availability.

### Task 1: Archive-aware snapshot reads
**Files:** warehouse.py, settings.py, config/rules.toml, tests/infrastructure/test_archive_reader.py, docs/business-rules.md.
**Interfaces:** Existing sales_window/daily_window return contracts stay compatible; optional archive_table in the JD source.
- [x] Add SQL-backed local tests for archive-only rolling history, split daily coverage, identical overlap, conflict and duplicates; watch archive cases fail.
- [x] Add bounded current/archive reads and config propagation/validation.
- [x] Run full pytest suite and lint; add a fill-path regression that proves missing history is planned while existing cells survive.
- [x] Review the change and commit on the user's maintenance branch.

### Task 2: Verify and release
**Interfaces:** Consume the tested Task 1 files; preserve current deployment config.
- [x] Compare read-only results against the known failing case using the deployed reader in an isolated process.
- [x] Prepare a reversible image update without invoking existing publish/deploy workflows that prune unrelated images.
- [x] Wait for the business worker to be idle, retain rollback files/image, update only this service.
- [x] Verify health, queue state and deployed code hashes; distinguish live read-only verification from a future natural business run.

## Execution ledger
- Baseline: clean sunny/handoff branch, deployed reader and settings hashes match local HEAD; no repository on server.
- Cause: November source switch retained the current-table name; the required history is in the archive. No combined source relation or archive configuration currently exists.
- Ruling: Keep the existing clean user maintenance checkout; the user requested direct completion and cautioned against unrelated changes.

- Task 1 complete: 611 tests passed, lint/format checks passed. Archive cases and fill-path were verified RED with the original reader, then GREEN.
- Review: added source_tables diagnostics; bounded latest-date lookups to 100 SKUs per SQL. 2,000-SKU boundary regression passed. Production EXPLAIN uses barcode/date indexes; the representative read-only check took 0.155 seconds.
- Ruling: upstream late data remains an explicitly reported limitation; do not add automatic replays or change the established business trigger.

- Task 2 complete: targeted release activated while queue length, pending count and lag were all zero. Public health check and deployed code hashes verified. Both historical windows now resolve all requested SKUs; current quantities are unchanged. No production sheet writes or business task replays were invoked. A new natural business run remains unobserved.
