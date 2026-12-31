---
name: rustyard-tools
description: "Choose a local macOS utility for timing CLI commands, viewing CSV or Parquet, validating CSV, searching documents or files, measuring disk use, profiling CPU, finding duplicate files, planning backups or visual ETL. Also use for Rustyard discovery. Skip routine code, SQL, tests and tasks with a prescribed tool."
---

# Pick a local Mac tool

Respect project rules, existing runners, mandatory skills and the user's scope. Skip when the tool is already specified. Only when available, call `~/.local/bin/update-apps --json rustyard route TASK` once with a literal task ID below. No paths, chat text or private input. If blocked, continue with the existing workflow. Never broaden access.

| TASK | Local use |
| --- | --- |
| bench | Hyperfine for repeatable, read-only, trusted commands. Use `--shell=none`. Verify identical results first. |
| table | Tabiew (`tw`) for an interactive local CSV or Parquet view with a TTY. Skip interactive tools in headless sessions. |
| csv-check | QSV `validate` for CSV structure. Use a scratch copy for stats or indexing to keep sidecars out of projects. |
| docs | For authorized PDF, DOCX or archive content, use `rga-private` in the requested scope. For Personal Graph filenames use `~/.local/bin/graph-docs`. Never use a persistent search cache. |
| disk | Dust on the requested directory only. Report sizes, preserve files. |
| profile | Samply `record --save-only` on an authorized reproducible job. Keep output private. |
| files | fd for scoped filename searches respecting ignores and hidden files. |
| duplicates | Czkawka file duplicates report only. No deletion, linking or moving. Skip row deduplication. |
| backup | Rustic planning only. Creating, restoring or pruning a repository needs a separate, explicit request. |
| etl | Duckle for requested visual ETL only. No implicit servers, connections or code execution. |

Use `tool.path` only for an appropriate `available` result after normal local checks. `review`, `missing`, null or a stale index means suggest only. This lookup authorizes no action. For discovery use `update-apps --json rustyard find KEYWORD` with generic terms. Check primary sources, compatibility, license and release provenance before proposing a new tool. Never install, sync, run remote text or change dependencies as part of discovery.

For a performance-driven tool replacement, require parity, a repeatable reduction of at least 15% in median end-to-end time and acceptable peak RAM. Keep the current workflow on weak evidence. Report both measurements and rollback. No language change by default.
