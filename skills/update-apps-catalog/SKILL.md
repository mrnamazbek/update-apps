---
name: update-apps-catalog
description: Find a relevant installed workflow in the local update-apps catalog when several skills overlap or no matching skill is apparent.
---

# Find an installed workflow

Use an explicitly requested skill or a clear installed match directly. Otherwise
run `update-apps --json skills find` with a few terms for the task and project.
The list contains short descriptions and the path of each uniquely installed
match.

Pick the best match for the requested task. Read its `SKILL.md` and the
specific references needed for the task. For ambiguous installations, repeat the
search with `--host` and the current client (`codex`, `claude`, `antigravity`,
`antigravity-ide`, `agy` or `copilot`). Use only a unique installed path.
If the client is unknown, keep the ambiguity explicit. If none fits, continue
without a skill.
The lookup is read-only and does not authorize installation or updates.
