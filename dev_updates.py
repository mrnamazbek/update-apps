"""Explicit, manager-owned runtime and virtual environment updates (Python 3.9+)."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit

CONFIG = Path.home() / ".config/update-apps/dev.json"
BREW = re.compile(r"(?:python|node|openjdk|go|rust|ruby|php|lua|perl|deno|zig|elixir|kotlin|scala|julia|dart|erlang|r)(?:@\d+(?:\.\d+)*)?")
PATCH = re.compile(r"3\.\d+\.\d+")
RELEASE = re.compile(r"(\d+(?:\.\d+)*)(?:\.post(\d+))?")
ALL_COMPATIBLE = "all-compatible"
BOOTSTRAP = {"pip", "setuptools", "wheel"}


class ReviewRequired(ValueError):
    """A valid operation needs a different selection or manual review."""


def add_parser(subparsers):
    parser = subparsers.add_parser("dev", help="List, check or update selected runtimes and Python libraries")
    parser.add_argument("action", nargs="?", choices=("list", "check", "update"), default="list")
    parser.add_argument("--runtime", action="append", default=[], metavar="MANAGER:TARGET",
                        help="Repeatable: pyenv:3.12, uv:3.13, brew:node, rustup:stable")
    parser.add_argument("--venv", help="Absolute path to a trusted, standalone Python environment")
    parser.add_argument("--package", action="append", default=[], metavar="NAME",
                        help="Installed PyPI library in --venv (repeatable)")
    parser.add_argument("--allow-new-deps", action="store_true", help="Permit new wheel dependencies for --venv")
    parser.add_argument("--dry-run", action="store_true", help="Preview the update without installing anything")


def _name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]+(?:[._-]+[A-Za-z0-9]+)*", value):
        raise ValueError("Expected a plain PyPI distribution name")
    return re.sub(r"[-_.]+", "-", value.lower())


def _validate(config):
    if not isinstance(config, dict) or set(config) - {"runtimes", "environments"}:
        raise ValueError("Expected runtimes and/or environments in dev.json")
    targets = config.get("runtimes", [])
    envs = config.get("environments", [])
    if not isinstance(targets, list) or not isinstance(envs, list):
        raise ValueError("runtimes and environments must be arrays")
    for target in targets:
        if not isinstance(target, str) or not (
            re.fullmatch(r"(pyenv|uv):3\.\d+", target) or target == "rustup:stable"
            or target.startswith("brew:") and BREW.fullmatch(target[5:])
        ):
            raise ValueError("Unsupported runtime. See update-apps dev --help")
    selected = {}
    for spec in envs:
        if not isinstance(spec, dict) or set(spec) - {"venv", "packages", "allow_new_deps", "python"}:
            raise ValueError("Expected venv, packages, optional python and allow_new_deps")
        runtime = spec.get("python")
        if runtime is not None and (runtime not in targets or not runtime.startswith("pyenv:")):
            raise ValueError("An environment's python must be a configured pyenv minor series")
        path = spec.get("venv")
        packages = spec.get("packages")
        allow = spec.get("allow_new_deps", False)
        if (not isinstance(path, str) or not path or type(allow) is not bool or
                (packages != ALL_COMPATIBLE and (not isinstance(packages, list) or not packages))):
            raise ValueError("Specify --venv and at least one --package together. allow_new_deps must be boolean")
        root = Path(path).expanduser()
        if not root.is_absolute() or ".." in root.parts or root in selected:
            raise ValueError("Use one absolute path or ~/path per environment")
        names = ALL_COMPATIBLE if packages == ALL_COMPATIBLE else sorted({_name(n) for n in packages})
        if names != ALL_COMPATIBLE and BOOTSTRAP.intersection(names):
            raise ValueError("Environment bootstrap tools are not library targets")
        selected[root] = (names, allow, runtime)
    return list(dict.fromkeys(targets)), selected


def _config():
    if not CONFIG.exists() and not CONFIG.is_symlink():
        return {}
    if CONFIG.is_symlink() or not CONFIG.is_file() or CONFIG.stat().st_uid != os.getuid() or CONFIG.stat().st_mode & 0o022:
        raise ValueError("dev.json must be a regular file owned by you without group or other write access")
    return json.loads(CONFIG.read_text(encoding="utf-8"))


def _call(*args, timeout=90):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "PYTHON", "UV_"))
           and k not in ("VIRTUAL_ENV", "PYENV_VERSION", "RUSTUP_TOOLCHAIN", "CONDA_PREFIX")}
    env.update(HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ANALYTICS="1", NO_COLOR="1",
               PIP_CONFIG_FILE=os.devnull, RUSTUP_TERM_COLOR="never")
    # In particular, never run managers from the invoking project's directory.
    label = Path(args[0]).name
    try:
        proc = subprocess.run(args, cwd=Path.home(), env=env, text=True, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label} timed out after {timeout}s") from None
    # rustup check reports an available update as status 100.
    if proc.returncode and not (args[:2] == ("rustup", "check") and proc.returncode == 100):
        # pip and registry diagnostics can include credentials and private URLs.
        step = " ".join(str(s) for s in args[1:] if s in ("install", "check", "list", "upgrade", "update"))
        raise RuntimeError(f"{label} {step} failed (exit {proc.returncode}). Check manager and network access")
    return proc.stdout.strip()


def _versions(rows):
    return max(rows, key=lambda version: tuple(map(int, version.split("."))), default=None)


def _brew():
    rows = json.loads(_call("brew", "info", "--json=v2", "--installed", "--formula"))["formulae"]
    return {"brew:" + row["name"]: row for row in rows if row.get("tap") == "homebrew/core"
            and BREW.fullmatch(row["name"]) and row.get("installed")}


def _brew_target(target, row, action):
    if not row:
        raise ValueError("Not installed as a Homebrew core runtime")
    installed = [x["version"] for x in row["installed"]]
    current = row.get("linked_keg") or installed[-1]
    result = {"current": current}
    if action == "list":
        return dict(result, status="listed")
    latest = row["versions"]["stable"]
    if row.get("revision"):
        latest += "_" + str(row["revision"])
    result["latest"] = latest
    if row.get("pinned") or row.get("disabled") or any(v.startswith("HEAD") for v in installed):
        return dict(result, status="action_required", reason="Pinned, disabled or HEAD formula left unchanged")
    if row["outdated"] is False:
        return dict(result, status="current")
    if row["outdated"] is not True or not latest:
        raise ValueError("Missing Homebrew release information")
    if action == "check":
        return dict(result, status="available")
    _call("brew", "upgrade", "--formula", row["name"], timeout=1800)
    after = _brew().get(target)
    if not after or after.get("outdated") is not False or latest not in [v["version"] for v in after["installed"]]:
        raise ValueError("Homebrew did not confirm the expected keg")
    return dict(result, status="updated")


def _python_versions(manager, downloads=False, series=None):
    if manager == "pyenv":
        if downloads:
            rows = [_call("pyenv", "latest", "--known", series)]
        else:
            rows = _call("pyenv", "versions", "--bare").splitlines()
    else:
        mode = "--only-downloads" if downloads else "--only-installed"
        data = json.loads(_call("uv", "python", "list", "--no-config", "--managed-python",
                                mode, "--output-format", "json"))
        rows = [v["version"] for v in data if v["implementation"] == "cpython"
                and v.get("variant") == "default" and (v.get("url") if downloads else v.get("path"))]
    return [v for v in rows if PATCH.fullmatch(v) and (not series or v.rsplit(".", 1)[0] == series)]


def _python_target(manager, series, installed, action):
    current = _versions(v for v in installed if v.rsplit(".", 1)[0] == series)
    if not current:
        raise ValueError("No installed stable CPython in this manager and minor series")
    if action == "list":
        return {"status": "listed", "current": current}
    latest = _versions(_python_versions(manager, True, series))
    if not latest:
        raise ValueError("Manager has no stable patch for this series")
    result = {"current": current, "latest": latest}
    if _versions([current, latest]) == current:
        return dict(result, status="current")
    if action == "check":
        return dict(result, status="available")
    if manager == "pyenv":
        _call("pyenv", "install", latest, timeout=2400)
    else:
        _call("uv", "python", "upgrade", "--no-config", series, timeout=900)
    if latest not in _python_versions(manager, series=series):
        raise ValueError("Manager did not confirm the requested Python patch")
    if manager == "pyenv":
        return dict(result, status="installed", reason="Installed alongside previous version. Selection unchanged")
    return dict(result, status="updated")


def _stable_rust():
    rows = _call("rustup", "toolchain", "list").splitlines()
    stable = [v.split()[0] for v in rows if re.match(r"^stable(?:-|\s|$)", v)]
    if len(stable) > 1:
        raise ReviewRequired("Multiple stable toolchains. Select the host using rustup directly")
    return stable[0] if stable else None


def _rust_target(toolchain, action):
    if not toolchain:
        raise ValueError("No stable rustup toolchain installed")
    current = _call("rustup", "run", toolchain, "rustc", "--version").split()[1]
    if action == "list":
        return {"status": "listed", "current": current}
    lines = _call("rustup", "check", "--no-self-update").splitlines()
    line = next((s for s in lines if s.strip().startswith(toolchain + " ")), "")
    if "up to date" in line:
        return {"status": "current", "current": current}
    match = re.search(r"update available.*->\s*(?:rustc )?(\d+\.\d+\.\d+)(?:\s|$)", line)
    if not match:
        raise ValueError("Could not verify rustup's stable channel")
    latest = match.group(1)
    if _versions([current, latest]) == current:
        raise ReviewRequired("rustup did not report a newer stable version")
    if action == "update":
        _call("rustup", "update", "--no-self-update", toolchain, timeout=1200)
        if _call("rustup", "run", toolchain, "rustc", "--version").split()[1] != latest:
            raise ValueError("rustup did not confirm the requested release")
    return {"status": "updated" if action == "update" else "available", "current": current, "latest": latest}


def _venv(root):
    cfg = root / "pyvenv.cfg"
    python = root / "bin/python"
    if root == Path.home() or not cfg.is_file() or not python.is_file():
        raise ValueError("Use a standalone virtual environment")
    for path in (root, cfg, root / "bin", root / "lib", *root.glob("lib/python*/site-packages")):
        if path.resolve() != path or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022:
            raise ValueError("Use an owned, private venv without directory aliases or shared write access")
    settings = {}
    for line in cfg.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            settings[key.strip().lower()] = value.strip()
    home = Path(settings.get("home", ""))
    if not home.is_absolute() or settings.get("include-system-site-packages", "").lower() != "false":
        raise ValueError("Expected a Python home and disabled system site packages")
    exe = python.resolve(strict=True)
    if (not re.fullmatch(r"python(?:3(?:\.\d+)?)?", exe.name) or exe.stat().st_uid not in (0, os.getuid())
            or exe.stat().st_mode & 0o022 or exe.parent not in (root / "bin", home.resolve())):
        raise ValueError("Interpreter must belong to the venv or its declared Python home")
    markers = (".git", ".hg", "pyproject.toml", "uv.lock", ".python-version", "Pipfile", "Pipfile.lock",
               "poetry.lock", "dbt_project.yml", ".idea", "setup.py", "setup.cfg", "pylock.toml",
               "requirements.lock", "pdm.lock")
    for parent in (root, *root.parents):
        if parent == Path.home():
            break
        if (any((parent / name).exists() for name in markers)
                or any(parent.glob("requirements*.txt")) or any(parent.glob("pylock.*.toml"))):
            raise ValueError("Project or locked environment. Use its own dependency manager")
    prefix = _call(str(python), "-IB", "-c", "import sys; print(sys.prefix if sys.prefix != sys.base_prefix else '')")
    if prefix != str(root):
        raise ValueError("Interpreter did not confirm the selected virtual environment")
    return str(python)


def _pip(python, *args):
    return _call(python, "-IB", "-m", "pip", "--isolated", "--disable-pip-version-check", "--no-input",
                 "--no-cache-dir", "--timeout", "15", "--retries", "1", "--require-virtualenv", *args, timeout=300)


def _inventory(meta, names):
    versions = {}
    for dist in meta:
        name = _name(dist["metadata"]["name"])
        if name in names and ("direct_url" in dist or dist.get("installer") not in ("pip", "uv")):
            raise ReviewRequired(f"{name} is a direct URL, editable or externally managed distribution")
        if name in versions:
            raise ValueError("Duplicate installed distribution: " + name)
        versions[name] = dist["metadata"]["version"]
    for name in names:
        if name not in versions:
            raise ValueError(f"{name} is not installed in this venv")
    return versions


def _installed(python, names):
    return _inventory(json.loads(_pip(python, "inspect", "--local"))["installed"], names)


def _protected_root(name):
    return (name in BOOTSTRAP or name in {"oracledb", "psycopg", "psycopg2", "psycopg2-binary"}
            or name.startswith(("dbt-", "vertica-")) or name in {"dbt", "vertica"})


# Evaluate environment markers and extras with the target interpreter, not macOS Python.
_DEPENDENCIES = """
import importlib.metadata as md, json, sys
try:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ModuleNotFoundError:
    from pip._vendor.packaging.requirements import Requirement
    from pip._vendor.packaging.utils import canonicalize_name
catalog = {canonicalize_name(d.metadata['Name']): d for d in md.distributions()}
pending = [(name, '') for name in json.loads(sys.argv[1])]
seen = set()
while pending:
    name, extra = pending.pop()
    if (name, extra) in seen:
        continue
    seen.add((name, extra))
    for raw in catalog[name].requires or ():
        req = Requirement(raw)
        if req.marker and not req.marker.evaluate({'extra': extra}):
            continue
        child = canonicalize_name(req.name)
        if child in catalog:
            pending.extend((child, key) for key in req.extras | {''})
print(json.dumps(sorted({name for name, _ in seen})))
"""


def _compatible(python):
    meta = json.loads(_pip(python, "inspect", "--local"))["installed"]
    installed = _inventory(meta, [])
    fixed = set()
    for dist in meta:
        name = _name(dist["metadata"]["name"])
        if (_protected_root(name) or "direct_url" in dist or dist.get("installer") not in ("pip", "uv")
                or not RELEASE.fullmatch(installed[name])):
            fixed.add(name)
    fixed.update(json.loads(_call(python, "-IB", "-c", _DEPENDENCIES, json.dumps(sorted(fixed)))))
    if not fixed.issubset(installed):
        raise ReviewRequired("Inconsistent local dependency inventory")
    return installed, sorted(installed.keys() - fixed)


def _release(version):
    # Compare only final and post releases. 1.2 and 1.2.0 are the same release.
    match = RELEASE.fullmatch(version)
    if not match:
        raise ReviewRequired(f"Cannot compare nonstandard or non-final version {version}")
    parts = list(map(int, match[1].split(".")))
    while parts and not parts[-1]:
        parts.pop()
    return tuple(parts), int(match[2] or "-1")


def _major(version):
    if not RELEASE.fullmatch(version):
        raise ReviewRequired(f"Cannot determine the major version of {version}")
    return int(version.partition(".")[0])


def _plan(report, installed, names, *, automatic=False):
    if report.get("version") != "1" or not isinstance(report.get("install"), list):
        raise ValueError("Unsupported pip report")
    changes = {}
    pins = []
    for item in report["install"]:
        meta, src = item["metadata"], item["download_info"]
        name, version = _name(meta["name"]), meta["version"]
        url = urlsplit(src["url"])
        sha = src["archive_info"]["hashes"]["sha256"]
        if (item.get("is_direct") or item.get("is_yanked") or name in changes
                or url.scheme != "https" or url.netloc != "files.pythonhosted.org" or not url.path.endswith(".whl")
                or not re.fullmatch("[a-f0-9]{64}", sha)):
            raise ValueError("Expected a stable, hashed PyPI wheel for " + name)
        candidate = _release(version)
        if name in installed and name not in names:
            raise ReviewRequired("Resolver would change unselected package " + name + ". Review the package set")
        if name in installed and candidate <= _release(installed[name]):
            raise ReviewRequired("Resolver would downgrade or reinstall " + name)
        if automatic and name in installed and _major(version) != _major(installed[name]):
            raise ReviewRequired("Automatic update would change the major version of " + name)
        if name in BOOTSTRAP:
            raise ValueError("Resolver would modify environment bootstrap tools")
        changes[name] = version
        pins.append(f"{name}=={version} --hash=sha256:{sha}\n")
    return changes, "".join(pins)


def _patch_plan(root, runtime):
    """Only follow a matching pyenv patch line in an explicitly selected venv."""
    series = runtime["name"].split(":")[1]
    link = root / "bin/python3"
    old = link.resolve(strict=True)
    current = old.parent.parent.name
    manager = Path(_call("pyenv", "root")).resolve(strict=True) / "versions"
    if (not link.is_symlink() or not PATCH.fullmatch(current) or current.rsplit(".", 1)[0] != series
            or old != manager / current / "bin" / ("python" + series)
            or (root / "bin/python").resolve() != old
            or (root / "bin" / ("python" + series)).resolve() != old):
        raise ReviewRequired("Expected a matching, symlinked pyenv virtual environment")
    latest = runtime["latest"]
    if not PATCH.fullmatch(latest) or latest.rsplit(".", 1)[0] != series:
        raise ReviewRequired("Cannot change Python minor series")
    return current, latest


def _switch_patch(root, runtime, plan):
    if _patch_plan(root, runtime) != plan:
        raise ReviewRequired("Virtual environment interpreter changed during resolution")
    current, latest = plan
    link = root / "bin/python3"
    old = link.resolve().parent.parent
    new = old.parent / latest
    replacement = new / "bin/python3"
    if replacement.resolve(strict=True) != new / "bin" / link.resolve().name:
        raise ReviewRequired("Unexpected pyenv interpreter path")
    probe = "import sys,sysconfig,platform; print(platform.python_version(), sysconfig.get_config_var('SOABI'), platform.machine())"
    before = _call(str(link), "-IB", "-c", probe).split()
    after = _call(str(replacement), "-IB", "-c", probe).split()
    if before[0] != current or after != [latest, *before[1:]]:
        raise ReviewRequired("Python version or ABI mismatch")
    config = root / "pyvenv.cfg"
    text = config.read_text()
    if f"version = {current}" not in text.splitlines() or f"home = {old}/bin" not in text.splitlines():
        raise ReviewRequired("Unexpected pyvenv.cfg, leaving interpreter unchanged")
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staged = Path(tmp) / "pyvenv.cfg"
        staged.write_text(text.replace(str(old) + "/", str(new) + "/").replace(
            f"version = {current}\n", f"version = {latest}\n"))
        staged.chmod(config.stat().st_mode & 0o777)
        launcher = Path(tmp) / "python3"
        launcher.symlink_to(replacement)
        staged.replace(config)
        launcher.replace(link)
    for name in ("python", "python3", link.resolve().name):
        if (root / "bin" / name).resolve() != replacement.resolve():
            raise ReviewRequired("Environment has independent launcher links")
    if _call(_venv(root), "-IB", "-c", probe).split() != after:
        raise ReviewRequired("Virtual environment did not select the requested Python")


def _smoke(python, installed):
    probes = {"dbt-core": "dbt.cli.main", "dbt-vertica": "dbt.adapters.vertica",
              "vertica-python": "vertica_python", "oracledb": "oracledb", "psycopg2-binary": "psycopg2",
              "numpy": "numpy", "pandas": "pandas", "scikit-learn": "sklearn",
              "imbalanced-learn": "imblearn", "sqlalchemy": "sqlalchemy", "uvicorn": "uvicorn"}
    commands = ["import " + module for name, module in probes.items() if name in installed]
    if "fastapi" in installed:
        commands.append("from fastapi import FastAPI\nFastAPI().openapi()")
    if commands:
        try:
            _call(python, "-IB", "-c", "\n".join(commands), timeout=120)
        except RuntimeError as error:
            raise ReviewRequired("Environment import or FastAPI startup test failed") from error


def _apply(root, names, installed, changes, pins, *, patch=None, bulk=False):
    # Snapshot the venv including scripts and symlinks. pip has no transactional rollback.
    with tempfile.TemporaryDirectory(prefix="update-apps-") as tmp:
        req = Path(tmp) / "wheels.txt"
        req.write_text(pins)
        python = _venv(root)
        current, eligible = _compatible(python) if bulk else (_installed(python, names), names)
        if current != installed or eligible != names:
            raise ValueError("The environment or protected dependencies changed during resolution")
        if bulk:
            _smoke(python, installed)
        backup = Path(tempfile.mkdtemp(prefix=".update-apps-backup-", dir=root.parent))
        try:
            shutil.copytree(root, backup / "venv", symlinks=True)
        except OSError:
            shutil.rmtree(backup, ignore_errors=True)
            raise
        try:
            if patch:
                _switch_patch(root, *patch)
            if changes:
                _pip(python, "install", "--only-binary=:all:", "--no-deps",
                     "--require-hashes", "--index-url", "https://pypi.org/simple", "-r", str(req))
            if _installed(python, names) != {**installed, **changes}:
                raise ValueError("Post-install package inventory does not match the preview")
            _pip(python, "check")
            if bulk:
                _smoke(python, {**installed, **changes})
            elif "fastapi" in names:
                _call(python, "-IB", "-c", "from fastapi import FastAPI; FastAPI().openapi()")
        except (Exception, KeyboardInterrupt) as error:
            try:
                root.rename(backup / "failed")
                (backup / "venv").rename(root)
            except OSError as restore:
                raise RuntimeError(f"Manual recovery required. Saved environment: {backup}/venv") from restore
            raise RuntimeError(f"{error}. Restored previous environment. Failed copy: {backup}/failed") from error
        return str(backup / "venv")


def _resolve(python, installed, names, automatic, bulk):
    if not names:
        return {}, ""
    requested = names
    if automatic:
        requested = [f"{name}>={installed[name]},<{_major(installed[name]) + 1}" for name in names]
    with tempfile.TemporaryDirectory(prefix="update-apps-resolve-") as tmp:
        options = []
        if bulk:
            # Constrain the resolver before it selects a wheel that would move a protected pin.
            frozen = Path(tmp) / "constraints.txt"
            frozen.write_text("".join(f"{n}=={installed[n]}\n" for n in sorted(installed.keys() - set(names))
                                      if RELEASE.fullmatch(installed[n])))
            options = ["--constraint", str(frozen)]
        report = json.loads(_pip(python, "install", "--only-binary=:all:", "--upgrade",
                                 "--index-url", "https://pypi.org/simple", "--quiet", "--dry-run",
                                 "--report", "-", *options, *requested))
    changes, pins = _plan(report, installed, names, automatic=automatic)
    if bulk and any(_protected_root(n) for n in changes):
        raise ReviewRequired("Resolver requested a protected database or bootstrap package")
    return changes, pins


def _libraries(root, names, allow, action, runtime=None, automatic=False):
    python = _venv(root)
    bulk = names == ALL_COMPATIBLE
    if bulk:
        installed, names = _compatible(python)
    else:
        installed = _installed(python, names)
    result = {"venv": str(root), "current": {name: installed[name] for name in names}}
    if bulk:
        result["eligible"] = len(names)
        result["protected"] = sorted(installed.keys() - set(names))
    patch = None
    if runtime:
        current, latest = _patch_plan(root, runtime)
        result["current"]["python"] = current
        if _versions([current, latest]) != current:
            patch = runtime, (current, latest)
    if action == "list":
        return dict(result, status="listed")
    _pip(python, "check")
    changes, pins = _resolve(python, installed, names, automatic or bulk, bulk)
    if bulk:
        result["current"] = {n: v for n, v in result["current"].items() if n in changes or n == "python"}
    if not changes and not patch:
        return dict(result, status="current")
    result["latest"] = dict(changes)
    if patch:
        result["latest"]["python"] = latest
    added = sorted(set(changes) - set(installed))
    if added and not allow:
        return dict(result, status="action_required",
                    reason="New dependencies require --allow-new-deps: " + ", ".join(added))
    if action == "check":
        return dict(result, status="available")
    backup = _apply(root, names, installed, changes, pins, patch=patch, bulk=bulk)
    return dict(result, status="updated", backup=backup)


def _collect(action, targets, envs, discover=False, *, automatic=True):
    results = []

    def attempt(name, func, *args):
        try:
            return func(*args)
        except ReviewRequired as error:
            results.append({"name": name, "status": "action_required", "reason": str(error)})
            return None
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            results.append({"name": name, "status": "failed", "reason": str(error)})
            return None

    for provider in ("brew", "pyenv", "uv", "rustup"):
        selected = [t for t in targets if t.startswith(provider + ":")]
        if not selected and (not discover or not shutil.which(provider)):
            continue
        if provider == "brew":
            inventory = attempt(provider, _brew)
            found = sorted(inventory or {})
        elif provider == "rustup":
            inventory = attempt(provider, _stable_rust)
            found = ["rustup:stable"] if inventory else []
            if not inventory and selected and not any(r["name"] == provider for r in results):
                results.append({"name": selected[0], "status": "action_required", "reason": "No stable rustup toolchain"})
        else:
            inventory = attempt(provider, _python_versions, provider)
            found = sorted({provider + ":" + v.rsplit(".", 1)[0] for v in inventory or []})
        if inventory is None:
            continue
        for target in (found if discover else selected):
            if provider == "brew":
                info = attempt(target, _brew_target, target, inventory.get(target), action)
            elif provider == "rustup":
                info = attempt(target, _rust_target, inventory, action)
            else:
                info = attempt(target, _python_target, provider, target.split(":")[1], inventory, action)
            if info:
                results.append({"name": target, **info})
    for root, (names, allow, target) in envs.items():
        name = ("Compatible libraries" if names == ALL_COMPATIBLE else ", ".join(names)) + " in " + str(root)
        runtime = None
        if target and action != "list":
            runtime = next((r for r in results if r["name"] == target and r.get("latest")
                            and r["status"] in ("current", "available", "installed")), None)
            if not runtime:
                results.append({"name": name, "status": "action_required", "reason": target + " unavailable"})
                continue
        info = attempt(name, _libraries, root, names, allow, action, runtime, automatic)
        if info:
            results.append({"name": name, **info})
    errors = [r["name"] + ": " + r["reason"] for r in results if r["status"] in ("failed", "action_required")]
    return {"kind": "dev", "action": action, "results": results, "errors": errors}, 2 if errors else 0


def configured(action):
    """For ordinary check/update. Homebrew already handles its own formulae."""
    if action not in ("check", "update"):
        raise ValueError("Expected check or update")
    try:
        targets, envs = _validate(_config())
        targets = [t for t in targets if not t.startswith("brew:")]
        if targets or envs:
            return _collect(action, targets, envs)
    except (ValueError, OSError, RuntimeError) as error:
        return {"kind": "dev", "action": action, "results": [], "errors": [str(error)]}, 2
    return None


def run(args):
    if args.dry_run and args.action != "update":
        raise ValueError("--dry-run is for dev update")
    action = "check" if args.dry_run else args.action
    explicit = args.runtime or args.venv is not None or args.package or args.allow_new_deps
    if explicit:
        config = {"runtimes": args.runtime}
        if args.venv is not None or args.package or args.allow_new_deps:
            config["environments"] = [{"venv": args.venv, "packages": args.package, "allow_new_deps": args.allow_new_deps}]
    else:
        config = _config()
    targets, envs = _validate(config)
    if action == "update" and not targets and not envs:
        raise ValueError("Select --runtime, --venv with --package, or configure dev.json")
    return _collect(action, targets, envs, discover=not explicit and not targets and not envs, automatic=not explicit)


def human_output(data):
    def display(value):
        if isinstance(value, dict):
            return ", ".join(f"{k} {v}" for k, v in value.items())
        return str(value)
    lines = []
    for row in data["results"]:
        line = row["name"] + ": " + row["status"]
        if "eligible" in row:
            line += f" ({row['eligible']} eligible, {len(row['protected'])} protected)"
        if "eligible" in row and "latest" in row:
            lines.append(line)
            for name, value in row["latest"].items():
                lines.append(f"  {name}: {row['current'].get(name, 'new')} → {value}")
            if "reason" in row:
                lines.append("  " + row["reason"])
            if "backup" in row:
                lines.append("  backup: " + row["backup"])
            continue
        if row.get("current"):
            line += " " + display(row["current"])
        if "latest" in row and row["status"] != "current":
            line += " → " + display(row["latest"])
        if "reason" in row:
            line += " — " + row["reason"]
        if "backup" in row:
            line += " (backup: " + row["backup"] + ")"
        lines.append(line)
    return "\n".join(lines or data["errors"] or ["No supported developer runtimes detected"])
