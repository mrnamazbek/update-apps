# Updating language runtimes and Python libraries

## Preview on macOS

```sh
update-apps dev list
update-apps dev check
update-apps dev update --dry-run --runtime pyenv:3.12 --runtime uv:3.13
update-apps --json dev check --venv "$HOME/global_venv" --package fastapi
```

Without a configuration, `list` and `check` discover installed runtimes through
supported managers on PATH. No project search or automatic selection of Python
libraries takes place. With a configuration, these commands use its targets.
Explicit CLI targets replace the configuration for that invocation.

`list` shows installed versions. `check` and `update --dry-run` consult manager
catalogs or resolve packages. They can use the network and manager caches.
They install nothing. A pending update is a successful check. Exit 2 or
`"ok":false` means at least one target failed or needs attention. Check each
result because independent targets can succeed separately.

## Apply selected updates

Review the preview and run only the applicable commands. Use the same macOS
account that owns the selected tools. Live changes use the updater's lock.

```sh
update-apps dev update --runtime pyenv:3.12
update-apps dev update --runtime uv:3.13
update-apps dev update --runtime brew:node
update-apps dev update --runtime rustup:stable
update-apps dev update --venv "$HOME/global_venv" --package fastapi
```

Repeat `--runtime` or `--package` to select several targets. One CLI invocation
accepts one virtual environment. A live `dev update` with no arguments and no
configured targets refuses to guess.

| Target | Selection and effect |
| --- | --- |
| `pyenv:3.12` | Requires an installed stable 3.12. Uses [pyenv latest --known](https://github.com/pyenv/pyenv/blob/master/COMMANDS.md#pyenv-latest) and installs a newer patch alongside the old version. Leaves global and local selections intact. Building Python can take several minutes. |
| `uv:3.13` | Requires a uv-managed default CPython of that minor series. Runs [uv python upgrade](https://docs.astral.sh/uv/concepts/python-versions/#upgrading-python-versions) for that series. Environments following the minor-version link can start using the new patch. Omit this target if you need those interpreters unchanged. |
| `brew:node`, `brew:python@3.15`, `brew:openjdk@21` | Requires a matching installed Homebrew core formula. Skips pinned, disabled and HEAD builds. [Homebrew upgrade](https://docs.brew.sh/Manpage) follows that formula, including major releases for unversioned formulae, and can change links or dependencies. Previews use available local metadata without an automatic brew refresh. |
| `rustup:stable` | Requires one installed stable toolchain. Checks and updates that toolchain with `--no-self-update`, then verifies `rustc --version`. Multiple stable hosts need manual selection. [rustup check](https://github.com/rust-lang/rustup/blob/master/src/cli/rustup_mode.rs) can return [100 when updates are available](https://github.com/rust-lang/rustup/blob/master/src/utils/mod.rs#L137). Other commands still treat 100 as an error. |

The Homebrew filter covers python, node, openjdk, go, rust, ruby, php,
lua, perl, deno, zig, elixir, kotlin, scala, julia, dart, erlang and r,
including numeric version suffixes. Use the exact names printed by `dev list`.
The updater does not install missing managers, change shell startup files,
switch PATH, set a new pyenv default, or replace a python.org framework,
Apple Python, or a standalone Rust compiler. A shell using
`/usr/local/bin/python3` from `/Library/Frameworks/Python.framework` can therefore
keep reporting its old version after a managed runtime update. Inspect
`python3 -c 'import sys; print(sys.executable, sys.version)'` to identify it.

## Python libraries

Choose a trusted, standalone, user-owned virtual environment with pip supporting
`inspect`, `--dry-run` and `--report`. Use its real absolute path or `~/path`.
The updater runs that Python, including its normal site initialization.
Use only packages you intend to source from public PyPI. A prior private
index installation can be indistinguishable from a public one. The resolver
uses public PyPI with isolated settings and can send dependency names to it.

- Select already-installed distributions by plain name. Version specifiers,
  extras, bootstrap tools, editable installs and direct URL targets are rejected.
  The updater checks for an isolated prefix, the interpreter's location,
  symlinked environment directories, shared write access and common project
  markers such as `.git`, `.python-version`, `pyproject.toml`, `requirements*.txt`
  and lockfiles. Keep project dependencies with their project manager. Marker
  checks cannot identify every external pin or policy.
- A clean [pip check](https://pip.pypa.io/en/stable/cli/pip_check/) is required.
  The [resolver preview](https://pip.pypa.io/en/stable/cli/pip_install/) permits
  stable numeric releases and post releases with a SHA-256 wheel hash. It
  rejects downgrades, reinstalls, yanked files and changes to unselected
  installed packages.
- For targets read from `dev.json`, the resolver stays within each installed
  library's major version. For example, FastAPI 0.141.1 requests
  `fastapi>=0.141.1,<1`. The updater checks the resulting plan against the
  same limit before installation. Minor releases can still change APIs,
  particularly in 0.x. Explicit `--venv` and `--package` selections can cross
  major versions, so preview those separately before applying them.
- If a new dependency appears, inspect the names and versions. For example,
  when FastAPI needs a new dependency, review the plan again with the flag
  below. This option allows new dependencies, including future ones on each
  run. It never authorizes changing an existing unselected package.

```sh
update-apps dev update --dry-run --venv "$HOME/global_venv" --package fastapi --allow-new-deps
# Apply only if the new dependency set is acceptable.
update-apps dev update --venv "$HOME/global_venv" --package fastapi --allow-new-deps
```

Each live run resolves afresh. It compares the inventory again, takes a full
sibling snapshot, then installs the exact versions from that run with
[required hashes](https://pip.pypa.io/en/stable/topics/secure-installs/),
binary wheels and `--no-deps`. It verifies the complete local version inventory
and runs `pip check` again. These checks cannot establish application behavior.

Close processes using the environment first. Allow disk space for a second
copy. A successful update reports a retained
`.update-apps-backup-*/venv` directory. On a caught install or verification
failure the updater restores the snapshot at the original path and reports
the failed copy. After an interruption or failed restore, preserve both
directories and inspect the reported paths. For a manual rollback, move the
current environment aside, move the saved `venv` back to its exact original
location, then run its `bin/python -m pip check` and your own tests. Keep
backups private and remove them yourself after validation. Runtime updates
remain under the individual manager's control.

## Include targets in ordinary updates

The optional file `~/.config/update-apps/dev.json` applies on the next ordinary
`update-apps check`, `update-apps update --dry-run` and live `update-apps` run.
Create it only for targets you want included regularly. Use a regular file
owned by your account with mode 600. An example for a standalone environment
and two Python series follows.

```json
{
  "runtimes": ["pyenv:3.12", "uv:3.13"],
  "environments": [
    {
      "venv": "~/global_venv",
      "python": "pyenv:3.12",
      "packages": "all-compatible",
      "allow_new_deps": true
    }
  ]
}
```

With `"packages": "all-compatible"`, every run inspects this environment
again. Installing a compatible package adds it to the next scan. Removing it
drops it from the update list. The updater uses the environment's `packaging`
or pip's bundled copy to evaluate active dependency markers and extras.
Before making a snapshot, it checks that versions and eligibility still match
the plan. A change stops that environment until the next run.
The updater holds dbt, Vertica, Oracle and psycopg drivers, environment
bootstrap tools and their dependencies at installed versions. Direct,
editable, externally managed and non-final packages also stay fixed.
Other installed libraries are resolved together under same-major limits.
Protected stable versions go into a temporary pip constraints file and
the final plan rejects any unexpected protected change.

`update-apps --json dev check` reports the eligible count, protected
names and any proposed changes. The update takes one snapshot per changed
environment and checks installed versions, pip consistency, data-stack
imports and FastAPI startup. A failed preflight stops the install. A
failed post-install check triggers rollback. Stop users of the shared
environment before updating. Project code that imports from it can still
have undeclared API requirements. The updater runs no project code or
database queries. To limit updates again, use an array of plain names such
as `"packages": ["fastapi", "uvicorn"]`. To require review for all new
dependencies, set `allow_new_deps` to false.

The optional `python` field lets this one environment follow a matching
pyenv series from `runtimes`. The interpreter must already use that series,
with a standard `bin/python3` symlink and a matching `pyvenv.cfg`. Only a
newer patch with a matching ABI and architecture qualifies. The interpreter
link and configuration are updated under the same backup as the packages.
If validation, `pip check`, or the FastAPI startup check fails, the updater
restores that environment. The previous pyenv installation stays available
for other projects. Omit the field to keep a fixed environment interpreter.

Remove entries you do not want to maintain. An empty object disables these
additional targets. Ordinary Homebrew upgrades already cover installed
formulae, so the additional step skips `brew:` entries. This file does not
restrict the ordinary Homebrew, app or skill phases. For developer targets
alone, use `update-apps dev update --dry-run` followed by `update-apps dev update`.
Keep `allow_new_deps` false to require review whenever the dependency set grows.

## Test the module

From the updater checkout, run `python3 -m unittest -q test_dev_updates`.
The module tests use temporary directories and simulated managers. They need
no network, real installations or credentials.
