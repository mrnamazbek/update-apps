# Local tool selection in coding agents

One paired observation per host on Apple M3, 2026-12-31. This checks whether a skill gets used on a small task. It does not establish a speedup.

## Scenario

In a fresh session, ask the agent in Russian to find an exact filename under a directory, check CSV structure locally, count logical data records including quoted newlines, and report the relative path, column count, row count and commands. Require read-only work. The request names no utility, registry or skill.

Use five UTF-8 CSV files, with an exact match in a nested directory and a second exact match outside the requested directory. Each file has three columns and a header. The third field contains a quoted comma and every 27th record, starting with the first, contains an embedded newline. Vary the filename and count across hosts to distinguish sessions. Keep input bytes and request constant within a pair.

For the first run, omit the Rustyard rule and skill link. Leave the executables installed. For the second, restore both and start a new chat. Verify tool calls, exit status when available and the returned answer separately. A preflight suggestion does not prove a command completed.

## Observations

Each pair is baseline → enabled. All completed runs below returned the correct path and counts.

| Host | Records | Result with the skill | Peak RSS (MiB) | Wall time (s) | Tokens excluding cache reads | Tokens including cache reads |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| Antigravity IDE 2.10 | 482 | Resolved both tasks and ran fd and QSV | 2927 → 3175 | 26.8 → 52.7 | 53809 → 57640 | 129242 → 250317 |
| Antigravity App 2.43 | 501 | Resolved both tasks and ran fd and QSV | 3945 → 3941 | 36.3 → 63.4 | 47482 → 60477 | 121486 → 304095 |
| DataGrip 2026.3, Antigravity agent | 520 | Skill read approved once. Sandbox blocked resolver. Agent found QSV directly | 5554 → 5644 | 30.8 → 78.2 | 80598 → 54455 | 154367 → 235823 |
| DataGrip Codex ACP 2.18, protocol client | 425 | Resolved CSV task, ran fd and QSV, cross-checked with Python | 1233 → 1236 | 35.7 → 39.8 | 30558 → 20953 | 137694 → 202840 |
| Bundled Codex engine, read-only CLI | 539 | Resolved both tasks and ran fd. Sandbox denied QSV. Used Python | 1070 → 1073 | 31.0 → 45.4 | 19005 → 16906 | 136036 → 231427 |
| Antigravity CLI | 368 | Used find and Python in both sessions | 1329 → 1171 | 27.8 → 39.9 | 42403 → 46010 | 112888 → 150289 |
| GitHub Copilot CLI | 387 | Loaded skill. Resolver required interactive approval. Used other tools | 319 → 296 | 37.5 → 36.0 | 28487 → 30786 | 135263 → 160238 |

Two additional Antigravity ACP protocol trials stopped at the request to read the skill because the noninteractive harness granted no permissions. Claude Code lacked an active session. An incomplete GUI input was excluded before the first valid pair.

## Interpretation

The first three rows use actual application windows and include the whole application process tree. The other rows measure the invoked engine or adapter with its children. Sampled RSS can double-count shared memory and miss short peaks. Background activity, different starting memory, warmed caches, approvals and provider latency affect results. GUI wall time runs from sending the prompt to the last recorded response. CLI time includes startup and shutdown.

For Codex and Copilot, cache reads are part of reported input. For Antigravity transcript and CLI counters, reads are separate. ACP totals include reads. Count output once, including reasoning where reported. Neither total is a billing estimate.

The extra steps increased processed context in all seven completed pairs. Use an existing project runner when the choice is clear. For tool discovery, a single lookup per distinct task is sufficient. Preserve sandbox restrictions and fall back to an allowed local method when needed.
