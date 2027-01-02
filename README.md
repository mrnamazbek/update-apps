# update-apps

One command to update your macOS tools across Homebrew, the Mac App Store, and
selected developer sources.

```sh
update-apps check    # See available updates
update-apps          # Run supported updates
update-apps list     # See which updater manages each app
update-apps skills check   # Preview agent skill updates across IDEs
update-apps dev list       # Show developer tools and configured libraries
```

`update-apps` is an independent orchestrator. It calls **Homebrew** and **MAS**
through their existing commands. Direct-download apps cannot be added to MAS.
This early release makes the boundary visible: automatic updates, adoption
candidates, vendor-installer steps, and unsupported apps are reported separately.

## Terminal preview

`update-apps check` groups pending updates by source. Failures and manual steps
appear first. The summary also covers managed agent skills and configured developer tools.

```text
  update-apps  /  Check  ────────────────────────────────
  ↑  3 app updates available
     Brew formulae  2  ████████████████████
       gh           2.106.1 → 2.107.0
       python@3.13  3.13.15 → 3.13.18
     Brew casks     1  ▓▓▓▓▓▓▓▓▓▓
       codex        0.175.0 → 0.177.1
  ›  Run update-apps to apply updates
```

In an interactive terminal, the download meter updates in place up to twice a second.

```text
  ↓ Homebrew   ━━━━━━━───────────────   ≈35%   6.3 MB   85.0 KB/s   ETA 02:13
```

Homebrew writes a decompressed catalog. The speed measures its growth on disk.
The `≈` marks estimates based on the previous catalog size. Direct downloads
use the server's reported size. If the total is unknown or the estimate is
exceeded, the line shows bytes, speed and elapsed time. After five seconds
without new data, **Waiting** replaces the speed and ETA.

The meter also tracks managed cask fetches. Installation commands and the App
Store keep their own output and prompts. No extra requests are made.
Use `--plain`, `--verbose` or `--json` to skip live progress. It also stays off
when either output stream is redirected.

After a run, **Updated** identifies an app that changed. **Completed** means a
manager finished successfully. It may have found nothing to update. Use
`update-apps list` to see which source manages each app.

- **Full detail.** The preview shows up to five items per source. Run
  `update-apps check --plain` to see every item.
- **Color.** Set `NO_COLOR=1` to keep the layout and turn off ANSI styling.
  Text and symbols carry the same status information.
- **Scripts.** Pipes and simple terminals use text. Use `--json` for automation.

Optional [Chartli](https://github.com/ahmadawais/chartli) bars compare sources
on one scale when at least two have updates and the terminal has room. The
numbers and versions stay visible without Chartli. To enable bars with Node.js
installed, run `npm install -g --prefix "$HOME/.local" chartli@1.0.0` and
include `~/.local/bin` in your `PATH`.

## Install

Requires macOS, Python 3.9+, [Homebrew](https://brew.sh), and
[MAS 7+](https://github.com/mas-cli/mas). Sign in to the Mac App Store to update
store apps. The Python program itself has no third-party runtime dependencies.

```sh
brew install mas
git clone https://github.com/mrnamazbek/update-apps.git
cd update-apps
make install-local
```

The command is installed into `~/.local/bin`. Add that directory to your shell's
`PATH` if necessary, then open a new Terminal. To choose another directory:

```sh
make install-local BIN_DIR=/your/bin/directory
```

Alternatively, install from the checkout with `uv tool install .` or inside a
Python virtual environment with `python3 -m pip install .`. No PyPI release is
currently published by this project.

Run it as your normal user, **not** with `sudo`. Homebrew, MAS, and vendor
installers request their own authentication when required. No background service
or recurring task is installed.

## Coverage

### What happens after you install something?

Run `update-apps check` to preview the next run. Run `update-apps` to apply it.
The tool rebuilds its inventory each time you run it.

- **Homebrew and Mac App Store.** Eligible new installations join the next
  update automatically. Use `update-apps list` to see which channel owns each app.
- **Manual installs.** A preview can show **Register with Homebrew**. That
  means the installed version matches a verified cask. Registration keeps
  the existing app in place. Future upgrades go through Homebrew.
- **Python.** In a standalone environment configured for
  [compatible libraries](#languages-and-libraries), newly installed packages
  join the next scan. Use `update-apps dev list` to inspect that selection.
- **Agent skills.** Registered gstack installations and configured skill
  sources participate in the same run. Use `update-apps skills check --verbose`
  to inspect individual sources and links.

If two Homebrew receipts claim one app, the updater skips both, reports
the conflict and continues with unrelated updates.

| Source | Behavior |
| --- | --- |
| Installed Homebrew formulae | Runs `brew upgrade --formula` |
| Installed Homebrew casks | Repairs eligible missing bundles first, then upgrades other eligible casks |
| [Selected closed apps](#update-selected-apps-when-they-are-closed) | Checks the installed version and upgrades supported apps individually |
| Developer tools | Updates selected runtime lines and libraries in explicitly configured virtual environments |
| Eligible Mac App Store apps | Runs `mas update` |
| Recognized manual desktop apps | [Registers verified matches](#adopting-existing-apps) without replacing the existing app |
| DuoBar | Checks stable releases and installs a verified app update |
| Insomnia keep-awake utility | Checks stable releases; opens vendor instructions when an update is needed |
| FortiClient VPN-only | Checks the official download; opens its verified installer when an update is needed |
| Other vendor-managed apps | Listed explicitly; use their existing updater |
| macOS system apps and iOS/iPadOS apps | Listed separately; this command does not update them |
| Agent skills | Checks registered gstack installs and source-verified catalog skills across IDEs |

### Recovering a missing Homebrew app

`update-apps list`, `check` and `update --dry-run` compare registered Homebrew
app targets with the filesystem, even when Homebrew reports no outdated casks.
JSON includes `cask_repairs`. A normal run repairs each eligible missing app
once with a checksum-required Homebrew reinstall. A missing bundle can be
restored even if the app normally updates itself. To keep an app removed,
unregister its cask in Homebrew. Pinning the cask blocks automatic repair.

To exclude a cask from adoption, automatic repair and upgrades on this Mac,
add its unqualified Homebrew token (for example, `cisco-jabber`) on its own line
in `~/.config/update-apps/excluded-casks.txt`. Remove that line to opt back in.
`update-apps --json list` reports these tokens in `excluded_casks`. The file
only affects Homebrew casks managed through `update-apps`. It leaves standalone
Homebrew commands, App Store updates and vendor installers unchanged.

Recovery requires a matching Homebrew receipt, a trusted source and one missing
app in an Applications directory. Only simple app installs with optional helper
links and quit directives qualify. Existing bundles, ambiguous ownership, moved
copies detected by name or identifier, unsafe uninstall steps, native installers
and multi-app casks require review. The updater skips those casks in the batch
upgrade and continues with other tools.

The repair leaves settings and data in place. It never uses `--force` or
[`--zap`](https://docs.brew.sh/Manpage),
never launches the restored app, and verifies its bundle, signature, Gatekeeper
assessment, helper links and Homebrew version before reporting `repaired`.
It does not back up arbitrary application data or scan unrelated directories.

### Languages and libraries

```sh
update-apps dev list
update-apps dev check --runtime brew:node
update-apps dev check --venv ~/global_venv --package fastapi
update-apps dev update --dry-run --venv ~/global_venv --package fastapi
```

Ordinary updates already cover installed Homebrew formulae, including Python
and Node.js. Add explicit targets to `~/.config/update-apps/dev.json` to
include other runtimes or virtual environments in `check` and `update`.
See [developer targets and safety checks](DEVELOPMENT.md) for the format,
supported managers and dependency rules. Select a standalone virtual environment
explicitly. Set `"packages": "all-compatible"` in that environment's entry
to include newly installed compatible Python libraries on the next run.
Explicit package lists keep their original scope. The updater skips
environments with project or lock files.

For example, this entry in the `environments` array of `dev.json` includes
a standalone environment. Keep any other entries you already use.

```json
{"venv": "~/global_venv", "packages": "all-compatible", "allow_new_deps": false}
```

The resolver stays within each installed library's major version and holds
protected dependencies fixed. This example asks for review if an upgrade
would add a dependency. A changed environment gets a backup before installation.
Check the reported backup path and run your own application tests before
discarding it. A successful dependency check cannot guarantee API compatibility.

### Adopting existing apps

For manual installs in `/Applications`, the updater checks known bundle
identifiers and uses Homebrew's local cask index to find additional candidates.
A filename is only a search hint. Additional candidates require a single
official cask with a matching app path, bundle identifier and release, a
download checksum, a valid app signature and Gatekeeper approval. Installers,
extra artifacts, conflicting owners and apps with recognized self-updaters
stay outside this automatic registration path.

Homebrew checks the existing app with `--adopt`. A successful registration
skips that cask in the same run. Future releases use Homebrew. If the local
index is unavailable, known mappings and existing managers still work.
An explicit `adopt` command remains available for recognized self-updating
apps without changing which updater owns their updates.

```sh
update-apps adopt stats --dry-run
update-apps adopt stats
```

If versions differ, update through the existing channel first. A vendor
installer stays with the vendor. An unmatched catalog entry remains
unmanaged by Homebrew. If an attempted registration fails, review the
message before retrying. The tool never forces a replacement to make a match.

Repeating adoption of an already registered app succeeds with `already_managed`
and performs no installation or download.

The mapping includes tools such as Stats, Mos, Chrome, Edge, Obsidian, Cursor,
JetBrains Toolbox, and others. It preserves existing Homebrew pins, tap trust,
and selected stable/beta casks.

### Apps that update themselves and repeated runs

Chrome and other casks declaring `auto_updates true` use the app's own updater.
A Homebrew registration describes the same app bundle; it is not a second app.
The default command leaves present bundles alone, including when a shell has enabled
Homebrew's greedy upgrade settings. `list` identifies them and update results
include them among vendor-managed apps. Their native updater must finish any
pending update or restart.

### Update selected apps when they are closed

By default, apps such as Chrome keep their own updater. A Homebrew receipt
can lag behind the app on disk. `update-apps` checks the installed bundle
version to avoid downloading an update the app has already installed.

To let Homebrew update selected apps when you run `update-apps`, first use
`update-apps list` to confirm that Homebrew already manages each app. Create
the folder with `mkdir -p ~/.config/update-apps` if needed. Edit
`~/.config/update-apps/managed-casks.txt` and add one token per line.
For example, to select Claude, Mos and UTM, keep any existing entries and add

```text
claude
mos
utm
```

| Supported apps | Homebrew tokens, in the same order |
| --- | --- |
| Antigravity, Antigravity IDE | `antigravity`, `antigravity-ide` |
| ChatGPT, Claude | `chatgpt`, `claude` |
| CrystalFetch, Gemini 2, Hammerspoon | `crystalfetch`, `gemini`, `hammerspoon` |
| Mos, Tabby, UTM, Wave | `mos`, `tabby`, `utm`, `wave` |

Run `update-apps check` to preview, then `update-apps` to apply updates.
The file selects existing installations. It does not install missing apps
or create a schedule. Each selected token is excluded from the bulk upgrade.
The expanded Homebrew lookup is read-only.

**What happens during an upgrade**

1. **Before downloading**, `update-apps` checks that the app is closed and
   belongs to the selected official cask. It checks the receipt, helper links,
   file ownership and permissions, bundle ID, signing team and Gatekeeper
   assessment. An open app waits until a later run.
2. **After downloading**, it checks the cache path, parent directories,
   ownership, permissions and macOS access control lists. It reads the archive
   once to verify the selected SHA-256 and make a private temporary copy.
3. **Before installation**, it unpacks the ZIP or mounts the copied DMG
   read-only. The app must match the selected version, signed identifier,
   signing team and Gatekeeper policy. The check records the signed build
   (CDHash) without launching the app. It removes the temporary copy, then
   rechecks the release metadata, cache selection, app, receipt, helper links
   and running processes. A changed or missing download defers the update.
4. **During installation**, Homebrew receives the specific
   `homebrew/cask/<token>` with `--require-sha` and `--no-quit`. Homebrew
   opens the archive itself. These checks cannot lock its cache or prevent
   another updater from changing files during installation.
5. **After installation**, the version, signature and CDHash must match
   the inspected build. The receipt must match the exact release and the
   approved app, quit actions and helper links. Zap cleanup is never requested.
   If the app or receipt changes during this final check, the result is
   `failed`. The new version may already be installed. Run `update-apps check`
   to rescan before retrying.

| Result | What to do |
| --- | --- |
| `current` | The installed version already matches or exceeds the target. |
| `deferred` | Close the app or wait for the other update or download to finish. Run `update-apps check`, then `update-apps` to retry. |
| `pinned` | The Homebrew pin is respected. |
| `action_required` or `failed` | Read the reason before retrying. The command returns a nonzero exit code. |
| Newer version listed for another channel | Check the app's own updater. Its rollout may differ from Homebrew's. |

Remove a token to restore its usual update policy. To exclude it from
Homebrew actions in this tool, put the bare token on its own line in
`~/.config/update-apps/excluded-casks.txt`. Exclusions take precedence.
The app's own preferences and system update settings remain in effect.

### Agent skills across IDEs

```sh
update-apps skills list     # Inventory roots, shared copies and broken links
update-apps skills check    # Preview available updates; install nothing
update-apps skills update   # Update supported sources without app upgrades
update-apps skills catalog  # Compare local copies and identify host variants
update-apps skills find sql --host codex --verbose  # Show the installed path
update-apps skills find thesis figures  # Show up to three relevant skills
```

The ordinary `update-apps` command also updates supported skill sources. Skills
have a separate module and can be checked even if MAS is unavailable.

Registered **gstack** installations use their canonical Git source, native safe
fast-forward helper, and `setup --refresh-registered`. A shared source is updated
once, then the registered IDE copies and their versions are verified. A removed
IDE whose entire host directory disappeared is ignored. Broken links to active
gstack renders trigger a native refresh. When gstack retires a command such
as `/qa`, the updater archives its dangling shortcuts and obsolete generated
sections after checking the removal list, current manifests and templates.
It then checks the installation again. Divergent Git history and user-authored
sections are left alone.

For **Antigravity Awesome Skills** installs with an ownership manifest, the tool
checks the latest stable GitHub release and reads its commit-pinned snapshot
without running its installer or skill scripts. Only existing, recognized
entries are considered. Paths that point to the same physical skills directory
share one update decision.
Only a verified previous version can serve as a merge base. The updater checks
the entire skill directory against saved hashes. A manifest date alone cannot
establish ownership. Pinned skills (`.pinned` or manifest `pinned`), unknown
copies, and custom catalog symlinks stay in place.

#### Local edits and conflicts

`update-apps` and `update-apps skills update` automatically merge independent
changes in tracked catalog and configured GitHub skills. The updater compares
the previous release, your copy and the new release in a temporary directory.
It preserves local files, executable permissions and independent edits within
text files. Local edits alone count as current. `skills check` previews a merge
without installing it. Catalog receipts in `skills-customized.json` record the
local and upstream fingerprints separately.

When both sides change the same lines differently, one side deletes a file
the other edits, or the baseline cannot be verified, the entire skill stays
in place. Other skills continue updating. Use `update-apps skills check --verbose`
to identify the affected path. Source failures, unsafe links and recovery
problems still appear in the report.

Successful replacements retain recovery copies under
`~/.local/state/update-apps/skill-backups/`; baseline hashes and crash recovery
journals are stored beside them in `skills-state.json` and `skill-recovery.json`.
If a replacement is interrupted mid-move, the next `skills update` recovers or
flags conflicting targets without overwriting custom edits. Shared IDE skill
directories are recorded at their physical path for recovery.

#### Automatic snapshot cleanup

The first check may take longer while `update-apps` caches source snapshots
in `~/Library/Caches/update-apps/skills/`. No tokens or skill contents are
uploaded. Read-only checks never remove snapshots.

During `update-apps` or `update-apps skills update`, cleanup waits for active
catalog checks. It keeps the current release, the earlier versions needed to
merge local edits, and snapshots linked from IDE skill directories. Rollback
copies stay in the separate backup directory.

Cleanup waits if a catalog update needs attention, recovery is pending, or
the updater cannot verify which versions to keep. It retries an interrupted
GitHub history request once. If the history is still unavailable, the next
update can try again.

To see what cleanup did, run `update-apps skills update --verbose`. This
command also installs available skill updates. When the catalog is active,
look for a line like this on standard error.

```text
Skill source cache cleanup: {"removed": [], "errors": []}
```

This example means cleanup ran and had nothing to remove. A `skipped` field
explains why cleanup waited. Use `update-apps skills check --verbose` to
inspect skill conflicts without installing anything.

#### Selected GitHub skills

Add the skills you want to manage to `~/.config/update-apps/skill-sources.json`.
Each entry identifies one directory from a public GitHub repository.

```json
{
  "version": 1,
  "sources": [
    {
      "name": "scientific-visualization",
      "repo": "K-Dense-AI/scientific-agent-skills",
      "path": "skills/scientific-visualization",
      "ref": "HEAD",
      "description": "Prepare figures for a thesis or research paper.",
      "triggers": ["thesis figures", "графики диссертации"]
    }
  ]
}
```

Use `"track": "latest-release"` in place of `ref` to follow published stable
GitHub releases. `"ref": "HEAD"` follows the repository's default branch, and
a commit SHA keeps the skill pinned. A missing release leaves the installed
skill intact and is reported for review.

If a GitHub metadata request times out or the HTTP client reports an
incomplete response, `update-apps` retries that read once from the start.
Certificate failures and access denials do not trigger this retry. If the
source still cannot be verified, the installed skill stays in place.

`skills check` previews changes. `skills update` and the unified updater resolve
the configured source to a commit and verify the files before updating the
canonical copy in Codex's user skills directory. Claude Code, Antigravity, and
Antigravity IDE share that copy. The previous verified source is stored under
`~/.local/state/update-apps/github-skill-bases/` for future merges. The updater
recreates missing aliases and backs up dangling aliases to the same tracked
skill inside your home directory before relinking. Working links to another
copy and conflicting directories stay untouched.
Skill files are available for the IDE to use when the skill is invoked.

`skills catalog --json` reports physical directories, shared links, identical
copies and same-name conflicts. Registered gstack renders from the same source
appear under `host_variants`. These contain host-specific instructions and stay
separate. `skills catalog --verbose` shows paths for unresolved names. A
same-name link to a managed catalog skill shares the target's update. The
updater leaves independent copies in place.

Use `skills find QUERY --host HOST` to search just the installed copies for
`codex`, `claude`, `antigravity`, `antigravity-ide`, `agy` (Antigravity CLI)
or `copilot`. A missing host copy returns no match for that skill. Add
`--verbose` to see the selected path. Without a host, ambiguous results
keep `installed` set to `null`.

`skills find` searches installed names and
frontmatter descriptions alongside configured triggers. It expands common
Russian and English terms locally and returns at most three short matches.
Agents can then open the relevant skill and the reference material needed for
the task. The
[`update-apps-catalog` skill](skills/update-apps-catalog/SKILL.md) exposes that
lookup to IDEs that support Agent Skills.

The inventory covers existing user skill roots for Codex, Claude Code, Cursor,
Copilot, Gemini/Antigravity, OpenCode, and Codeium/Windsurf. Unsupported custom
adapters, missing Lazyweb sources, host-owned bundled skills, and plugin caches
remain with their original owners. A readable local file is not proof that a
running IDE has loaded it: reload IDE sessions after updates. `--json` includes
per-source and per-path results; `action_required` or broken links prevent a
claim that everything is current.

### Developer-specific utilities

**DuoBar:** a newer stable release must have a published SHA-256, the correct
bundle identifier, the expected Apple Developer ID, and Gatekeeper acceptance.
Only its app bundle is replaced; the previous bundle is moved to Trash. A failed
replacement restores the previous app. Preferences remain outside that operation.

**Insomnia:** this integration targets
[`krishhgg/Insomnia`](https://github.com/krishhgg/Insomnia), bundle identifier
`com.kgarg.insomnia`. It is the keep-awake utility, not Kong's HTTP client with
the same display name. Its own installer also manages a recovery agent and a
sudoers rule, so an available update opens its release-specific instructions
and remains `action_required` until completed separately.

**FortiClient:** uses Fortinet's official VPN-only download, rather than replacing
the free client with a paid edition. It checks that the VPN is disconnected,
backs up configuration, verifies the downloader's signing identity and Gatekeeper
acceptance, and opens the official installer. Complete the macOS authentication
and vendor installation steps yourself. The result reports the protected backup
and temporary installer directory. A restart can be needed to remove an old VPN
extension. Unknown lower build numbers require review; the documented
`7.4.3.6667 → 7.4.3.4323` re-release is recognized explicitly.

## Commands

```sh
update-apps                              # Update all supported tools
update-apps check                        # Read-only preview
update-apps update --dry-run              # Same preview
update-apps list                         # Inventory and update sources
update-apps dev check                    # Preview configured developer updates
update-apps resolve Insomnia              # Resolve an installed app's identity
update-apps adopt stats --dry-run          # Preview Homebrew adoption
update-apps adopt stats                   # Register an exact matching app
update-apps --json doctor                 # Dependencies and auth requirements
update-apps --json check                  # Machine-readable preview
update-apps request https://api.github.com/repos/Caldis/Mos/releases/latest
```

`--json` works before or after the subcommand. The raw `request` escape hatch
performs HTTPS GET requests only to public GitHub or Homebrew JSON endpoints.

Updates can close running applications and change installed packages. Preview
first when deciding when to update work tools. No VPN connection or reboot is
initiated automatically. Concurrent mutating invocations are blocked by a local
lock in `~/Library/Caches/update-apps/`.

### Optional Rustyard discovery

```sh
update-apps rustyard sync --dry-run   # Offline preview
update-apps rustyard sync             # First download or manual refresh
update-apps rustyard status           # Cache and executable paths
update-apps rustyard find grep        # Search macOS apps and replacements
update-apps --json rustyard route csv-check
```

Sync downloads [one public index](https://rustyard.store/api/v1/apps.json).
Queries, local paths and inventory stay on the Mac. The first successful sync
opts this user into a refresh on the next full update after seven days.
Failures keep the previous index and allow a retry on the next full update.
Move `~/.local/state/update-apps/rustyard.json` aside to opt out. No timer,
service, dependency or additional installer is used. Preview, targeted updates
and search never refresh Rustyard.

`find` returns up to eight suggestions, excluding archived and flagged entries.
`route` uses the [task IDs in rustyard-tools](skills/rustyard-tools/SKILL.md)
and a small local executable list. No downloaded commands are executed.
Use only an appropriate `available` result within the existing permissions.
Treat `missing`, `review` and a null match as suggestions only. The catalog's
`verified_build` flag does not authenticate a local binary. Document searches
require a separate local `rga-private` wrapper. The skill is optional and
installing the CLI alone leaves IDE settings unchanged.
See the [paired agent trials](RUSTYARD-TRIAL.md) for measured latency, memory,
token usage and sandbox limitations.

## JSON, exit codes, and authentication

The CLI owns the outer envelope; provider-specific data is nested under `data`:

```json
{"ok": true, "data": {"matches": []}}
```

Failures use a structured error, or per-provider results for partial completion:

```json
{"ok": false, "error": {"type": "RuntimeError", "message": "Explanation"}}
```

```json
{"ok": false, "data": {"results": [{"name": "FortiClient", "status": "action_required", "reason": "Finish the vendor installer"}]}}
```

Progress and package-manager output go to stderr. Exit codes:

- `0`: the read or supported operation completed.
- `1`: fatal runtime or request error.
- `2`: invalid arguments, incomplete checks, failed provider operation, or user action required.

Vendor-managed exclusions are always listed; exit `0` does not mean those apps
were updated. The CLI stores no credentials. MAS uses the existing App Store
account; package managers and vendor installers manage their own authentication.
Skill checks can use a signed-in GitHub CLI if the public API quota is exhausted.
Check-only commands may refresh metadata or caches but do not install updates.

## Inventory performance

### Reading only the app metadata needed

`update-apps list` now asks Homebrew for installed casks only. On the public
build, median time fell by **15.0%**. `update-apps list --json` still returns
the full formula and cask inventory. Formula upgrades run as before.

| Build | Median before | Median after | Time saved | Median peak RSS |
| --- | ---: | ---: | ---: | ---: |
| Public CLI (base `1c41b8a`) | 893.9 ms | 760.2 ms | 15.0% | 110.9 → 98.6 MiB |
| Local development build | 884.3 ms | 723.1 ms | 18.2% | 110.1 → 98.4 MiB |

Each comparison ran `update-apps list` on an Apple M3 Mac with Python 3.9.6.
We rotated two unchanged controls and the optimized build through one warmup
and seven timed runs each, including startup. The table uses the faster
control median for each build. Output and exit codes matched throughout.
Peak RSS comes from macOS `/usr/bin/time -l`. These timings cover app listing
only and exclude downloads and installation.

### Reading Homebrew and App Store inventories in parallel

`update-apps list` reads Homebrew and Mac App Store inventories concurrently.
It processes results in a fixed order and keeps App Store ownership checks
ahead of Homebrew matching.

| Build | Runs per version | Sequential | Concurrent | Time saved | Median peak RSS |
| --- | ---: | ---: | ---: | ---: | ---: |
| Public CLI (0.1.0) | 45 | 851.0 ms | 789.5 ms | 7.2% | 110.5 → 111.5 MiB |
| Development build (0.2.0) | 45 | 797.1 ms | 734.8 ms | 7.8% | 105.6 → 106.0 MiB |

On an Apple M3 Mac with 63 installed apps, Fast Anything 4.0.1 interleaved
the original command, an unchanged control, and the optimized command.
The public CLI's 95% speedup interval was 1.075× to 1.082×.
Standard output matched byte for byte within each comparison.

```sh
/usr/bin/python3 update_apps.py --json list
```

Times are medians for this read-only command on Python 3.9.6. RSS uses the
largest individual process peak reported by macOS. Results depend on the
machine and installed apps. The benchmark excludes downloads and installs.

## Skill performance

The optimized Python implementation cut median catalog time by **27%** and
local snapshot comparison time by **36%**. It walks directories in sorted
order and reads files in 128 KiB chunks. Existing skill fingerprints stay valid.

| Implementation | Catalog time | Peak RSS | Snapshot time | Peak RSS |
| --- | ---: | ---: | ---: | ---: |
| Original Python | 1,328 ms | 40.2 MiB | 832 ms | 22.8 MiB |
| **Optimized Python** | **967 ms** | **29.1 MiB** | 529 ms | **20.8 MiB** |
| Python + Rust prototype | 982 ms | 30.6 MiB | **521 ms** | 23.8 MiB |
| Python + Blood prototype | 1,028 ms | 30.3 MiB | 522 ms | 25.1 MiB |

- **Catalog** ran `update-apps --json skills catalog` on 1,778 entries across
  1,625 directories. It hashed 181 directories to check for duplicates.
- **Snapshot** measured local inventory and comparison of 1,493 managed skills
  with a cached GitHub snapshot. It excluded network requests and installation.

Both prototypes kept the Python CLI and delegated tree hashing to a separate
process. Blood fell back to Python for trees with symlinks or files over 16 MiB.
The fastest prototype saved less than 9 ms on the snapshot comparison and used
more memory. The CLI keeps the Python implementation without extra dependencies.

Measured on an Apple M3 Mac with 24 GiB RAM using a development build with
Python 3.9.6, Rust 1.101.0 and Blood 0.0.23. Times are medians of seven
interleaved runs per implementation after warmup, including process startup.
Output matched byte for byte. Memory figures are medians of five separate
peak RSS measurements, sampled about every 4 ms across the CLI and its helper.
Summing RSS can count shared pages twice and sampling can miss short peaks.

## Support the project

[Update Receipt](https://update-apps.vercel.app/#receipt) is an optional offline
viewer for two successful `update-apps --json check` files. Compare pending counts
and print a single page without giving anyone your app list. Keep raw JSON private.
Fewer pending items alone cannot confirm which installations succeeded.

[Coffee and support](https://update-apps.vercel.app/#coffee) are optional.
When available, purchases and tips use hosted Gumroad pages. The CLI stays free.

**One team funds the work. Everyone gets the integration.**
If your team needs a particular Mac app, [discuss a sponsored integration
with Namazbek](https://www.linkedin.com/in/namazbek-bekzhanov/). Share the
app's public download page and how you install it. Agree on scope and cost
before work starts. Every integration must pass the same safety checks.

[Request an app for free](https://github.com/mrnamazbek/update-apps/issues/new)
or [star the project](https://github.com/mrnamazbek/update-apps).
Issues are public. Omit logs, private paths and account details.
Run `update-apps support` to see the links offline. The command never opens
a browser, scans installed apps or collects payments.

## Development

Build the static site with `python3 build_site.py` in a clean checkout.
Only `dist/site` is served. To activate a published product, set the public
`GUMROAD_RECEIPT_URL` or `GUMROAD_COFFEE_URL` in Vercel and rebuild.
Confirm ownership, checkout and payouts in the seller dashboard first. Both URLs
must use the same seller subdomain and the exact `/l/product` or `/coffee` path.
Omit unavailable links. Invalid URLs fail the build. No API keys are needed.

```sh
make test
```

Tests use temporary app and skill fixtures and mocked network/package-manager calls. They
do not install real updates. CI tests Python 3.11 and 3.13 on macOS and Linux;
Linux supports the test suite, help, and dependency diagnostics, not app management.

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and the
[MIT license](LICENSE). No third-party app binaries or VPN settings are distributed.

## Upstream documentation

- [MAS commands and platform limitations](https://github.com/mas-cli/mas#commands)
- [Homebrew adoption](https://docs.brew.sh/Tips-and-Tricks#appoint-homebrew-cask-to-manage-a-manually-installed-app)
- [Homebrew upgrade options](https://docs.brew.sh/Manpage)
- [DuoBar releases](https://github.com/Mikeli7666/DuoBar/releases)
- [Insomnia installation](https://github.com/krishhgg/Insomnia/blob/main/docs/install.md)
- [Fortinet downloads](https://www.fortinet.com/support/product-downloads)
