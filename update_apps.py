#!/usr/bin/env python3
"""Update macOS tools through their existing distribution channels."""

import argparse
import collections
import concurrent.futures
import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

import app_channels
import cask_repair
import dev_updates
import rustyard
import skill_index
import skill_sources
import skill_updates
import update_apps_ui as ui
from update_apps_ui import chartli_bars

VERSION = "0.2.0"
SITE_URL = "https://update-apps.vercel.app/"
PROJECT_URL = "https://github.com/mrnamazbek/update-apps"
HOME_DIR = Path.home()
APP_DIRS = (Path("/Applications"), HOME_DIR / "Applications")
FORTI_URL = "https://links.fortinet.com/forticlient/mac/vpnagent"
GITHUB_APPS = {
    "com.mikeli.duobar": ("Mikeli7666/DuoBar", "duobar"),
    "com.kgarg.insomnia": ("krishhgg/Insomnia", "insomnia-keep-awake"),
}
# Match bundle identifiers, never display names (there are unrelated Insomnia apps).
BREW_APPS = {
    "eu.exelban.Stats": "stats",
    "com.caldis.Mos": "mos",
    "com.google.Chrome": "google-chrome",
    "com.microsoft.edgemac": "microsoft-edge",
    "com.anthropic.claudefordesktop": "claude",
    "com.todesktop.230313mzl4w4u92": "cursor",
    "com.docker.docker": "docker-desktop",
    "md.obsidian": "obsidian",
    "com.jetbrains.toolbox": "jetbrains-toolbox",
    "com.jetbrains.datagrip": "datagrip",
    "com.jetbrains.rider": "rider",
    "com.microsoft.teams2": "microsoft-teams",
    "Cisco-Systems.Spark": "webex",
    "com.cisco.Jabber": "cisco-jabber",
    "com.daisydiskapp.DaisyDiskStandAlone": "daisydisk",
    "com.macpaw.site.Gemini2": "gemini",
    "org.tabby": "tabby",
    "com.dbeaver.product.enterprise": "dbeaver-enterprise",
    "com.google.antigravity": "antigravity",
    "io.tailscale.ipn.macsys": "tailscale-app",
    "com.logi.optionsplus": "logi-options+",
}


def manager_environment():
    env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ENV_HINTS="1")
    # One updater owns self-updating apps. Do not let shell-wide greedy flags
    # silently opt them back into Homebrew installs or check results.
    env["HOMEBREW_NO_UPGRADE_AUTO_UPDATES_CASKS"] = "1"
    env.pop("HOMEBREW_UPGRADE_GREEDY", None)
    env.pop("HOMEBREW_UPGRADE_GREEDY_CASKS", None)
    return env


def capture(args, timeout=120):
    monitor = (ui.download("App download", ui.brew_reader(False))
               if args[:2] == ["brew", "fetch"] and ui.downloads_enabled() else contextlib.nullcontext())
    with monitor:
        result = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=manager_environment(), timeout=timeout)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip()[-1500:])
    return result.stdout


def execute(args, label, *, verbose=False):
    message = "Running: " + shlex.join(args) if verbose else label + "…"
    print(ui.safe_line(message), file=sys.stderr, flush=True)
    if not verbose and args[0] == "brew":
        args = [*args, "--quiet"]
    # Keep stdout machine-readable in --json mode; managers own their auth prompts.
    env = manager_environment()
    if args[:3] == ["brew", "reinstall", "--cask"]:
        env["HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK"] = "1"
    if args[:2] == ["brew", "update"] and ui.downloads_enabled() and hasattr(sys.stderr, "buffer"):
        sample = ui.brew_reader(True)
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env) as process:
            ui.relay_metadata(process.stdout, sample)
            return process.wait()
    return subprocess.run(args, stdout=sys.stderr, env=env).returncode


def json_lines(text):
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def get_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "update-apps/" + VERSION})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def download_file(url, destination, max_bytes=512 * 1024 * 1024):
    request = urllib.request.Request(url, headers={"User-Agent": "update-apps/" + VERSION})
    with urllib.request.urlopen(request, timeout=60) as response:
        if urllib.parse.urlparse(response.geturl()).scheme != "https":
            raise RuntimeError("Download redirected away from HTTPS")
        size = 0
        total = getattr(response, "length", None)
        if not isinstance(total, int) or not 0 < total <= max_bytes:
            total = None
        with Path(destination).open("xb") as output, ui.download("Download", lambda: (1, size, total)) as live:
            # read1 reports partial network reads even on very slow connections.
            read = getattr(response, "read1", response.read) if live else response.read
            while True:
                chunk = read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise RuntimeError("Download exceeds its size limit")
                output.write(chunk)


@contextlib.contextmanager
def update_lock():
    directory = HOME_DIR / "Library/Caches/update-apps"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "update.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another update-apps mutation is already running")
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def atomic_write_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".recovery-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(value, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def numeric_version(version):
    return tuple(int(part) for part in re.findall(r"\d+", version.split(",")[0]))


def version_newer(latest, installed):
    left, right = numeric_version(str(latest)), numeric_version(str(installed))
    return bool(left and right and left > right)


def app_info(path):
    plist_path = path / "Contents/Info.plist"
    if not plist_path.is_file():
        wrappers = list((path / "Wrapper").glob("*.app/Info.plist"))
        if not wrappers:
            return None
        plist_path = wrappers[0]
    with plist_path.open("rb") as handle:
        info = plistlib.load(handle)
    receipt_roots = (path / "Contents", plist_path.parent)
    return {
        "name": path.stem, "path": str(path),
        "bundle_id": info.get("CFBundleIdentifier", ""),
        "version": info.get("CFBundleShortVersionString") or info.get("CFBundleVersion", "unknown"),
        "app_store": any((root / "_MASReceipt/receipt").exists() for root in receipt_roots),
        "update_feed": info.get("SUFeedURL", ""),
    }


def user_excluded_casks():
    path = HOME_DIR / ".config/update-apps/excluded-casks.txt"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError(f"Broken cask exclusion file: {path}") from None
        return set()
    tokens = {line.strip().lower() for line in lines if line.strip()}
    if any(not app_channels.TOKEN.fullmatch(token) for token in tokens):
        raise ValueError(f"Expected one unqualified Homebrew cask token per line in {path}")
    return tokens


def discover(*, include_formulae=True):
    # Only JSON list exposes formula names. Upgrades use brew upgrade --formula.
    brew_command = ["brew", "info", "--json=v2", "--installed"]
    if not include_formulae:
        brew_command.append("--cask")
    # Read both inventories concurrently, then check results in provider order.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        brew_query = pool.submit(capture, brew_command)
        store_query = pool.submit(capture, ["mas", "list", "--json"])
    brew = json.loads(brew_query.result())
    if not isinstance(brew, dict) or not isinstance(brew.get("casks"), list):
        raise RuntimeError("Invalid Homebrew inventory format")
    store_apps = json_lines(store_query.result())
    if not isinstance(store_apps, list) or not all(isinstance(item, dict) for item in store_apps):
        raise RuntimeError("Invalid Mac App Store inventory format")
    store_ids = {entry.get("bundleID") for entry in store_apps}
    ignored = user_excluded_casks()
    selected = app_channels.selected(HOME_DIR) - ignored
    managed_paths = collections.defaultdict(list)
    casks = brew["casks"]
    for cask in casks:
        for artifact in cask.get("artifacts", []):
            if "app" in artifact:
                target = app_channels.target(artifact, APP_DIRS[0])
                managed_paths[target.resolve()].append(cask)
    cask_tokens = [cask["token"] for cask in casks]
    # A pkg can own a known app without exposing a destination in its receipt.
    packages = {c["token"]: c for c in casks
                if any("pkg" in a or "installer" in a for a in c.get("artifacts", []))
                and not any("app" in a for a in c.get("artifacts", []))}
    known = {**BREW_APPS, **{bundle: info[1] for bundle, info in GITHUB_APPS.items()},
             "com.fortinet.FortiClient": "forticlient-vpn"}
    apps, seen_paths, app_store_casks = [], set(), set()
    ambiguous_casks = set()
    for root in APP_DIRS:
        paths = list(root.glob("*.app")) + list(root.glob("*/*.app"))
        for path in paths:
            resolved = path.resolve()
            if resolved in seen_paths or path.name.startswith(".") or path.parent.name.startswith("."):
                continue
            seen_paths.add(resolved)
            try:
                app = app_info(resolved)
            except (OSError, plistlib.InvalidFileException):
                continue
            if not app or "uninstall" in app["name"].lower():
                continue
            bundle_id = app["bundle_id"]
            package = packages.get(known.get(bundle_id))
            if app["app_store"] or bundle_id in store_ids:
                app.update(source="app-store", updater="mas")
                if package:
                    app_store_casks.add(package["token"])
                app_store_casks.update(cask["token"] for cask in managed_paths.get(resolved, ()))
            elif resolved in managed_paths:
                owners = managed_paths[resolved]
                # If another receipt claims the same target, neither cask may
                # bypass the managed app check via the bulk upgrade.
                cask = next((item for item in owners if item["token"] in selected), owners[-1])
                if len(owners) > 1:
                    ambiguous_casks.update(item["token"] for item in owners)
                    if cask["token"] not in selected:
                        app["ownership_conflict"] = "Multiple Homebrew receipts claim this app. Upgrades skipped"
                app.update(source="homebrew", updater=cask["token"], auto_updates=bool(cask.get("auto_updates")))
            elif "/System/" in str(resolved):
                app.update(source="macos", updater="macOS Software Update")
            elif not any(directory.resolve() in resolved.parents for directory in APP_DIRS):
                # A shortcut is not permission to replace a bundle outside the app roots.
                app.update(source="vendor", updater="External app alias")
            elif package and resolved.parent == APP_DIRS[0].resolve():
                app.update(source="homebrew", updater=package["token"], auto_updates=bool(package.get("auto_updates")))
            elif bundle_id in GITHUB_APPS:
                app.update(source="github", updater=GITHUB_APPS[bundle_id][1])
            elif bundle_id == "com.fortinet.FortiClient":
                app.update(source="fortinet", updater="forticlient-vpn")
            elif bundle_id in BREW_APPS and path.parent == APP_DIRS[0]:
                app.update(source="homebrew-candidate", updater=BREW_APPS[bundle_id])
            elif (path / "Wrapper").is_dir():
                app.update(source="app-store-ios", updater="App Store app (MAS does not support iOS apps)")
            else:
                app.update(source="vendor", updater="app's own updater")
            if app["source"] in ("homebrew", "homebrew-candidate") and app["updater"].lower() in ignored:
                app.update(source="excluded", auto_updates=False)
            apps.append(app)
    identities = collections.defaultdict(list)
    for app in apps:
        if app["bundle_id"]:
            identities[app["bundle_id"]].append(app["path"])
    for app in apps:
        copies = identities[app["bundle_id"]]
        if len(copies) > 1:
            app["duplicate_paths"] = copies
    blocked = ignored | set(cask_tokens) | set(BREW_APPS.values())
    app_channels.identify_manual(apps, APP_DIRS[0], HOME_DIR, blocked, capture)
    result = {
        "apps": sorted(apps, key=lambda app: app["name"].casefold()),
        "counts": dict(collections.Counter(app["source"] for app in apps)),
        "homebrew_casks": cask_tokens,
    }
    if include_formulae:
        result["homebrew_formulae"] = [formula["name"] for formula in brew.get("formulae", [])]
    if app_store_casks:
        result["app_store_casks"] = sorted(app_store_casks)
    if ignored:
        result["excluded_casks"] = sorted(ignored)
    if selected or ambiguous_casks:
        # Never allow a bulk upgrade to bypass the per-app preflight.
        result["managed_tokens"] = sorted(selected | ambiguous_casks)
    room = None
    for app in apps:
        if app["source"] != "homebrew":
            continue
        owners = managed_paths[Path(app["path"])]
        if app["updater"] in selected:
            try:
                if len(owners) != 1:
                    raise ValueError("Cannot confirm sole ownership")
                if room is None:
                    room = Path(capture(["brew", "--caskroom"]).strip())
                app["managed_cask"] = app_channels.plan(
                    app, owners[0], APP_DIRS[0], room, version_newer, capture)
            except Exception as error:
                app["managed_cask"] = {"source": "managed-cask", "name": app["name"],
                                       "installed": app["version"], "latest": "unknown",
                                       "status": "action_required", "update_available": False,
                                       "review_required": True, "reason": str(error)}
        elif app.get("auto_updates") and len(owners) == 1 and owners[0].get("tap") == "homebrew/cask":
            version = str(owners[0].get("version") or "").split(",")[0]
            if version_newer(version, app["version"]):
                app["native_latest"] = version
    repairs = cask_repair.inspect(casks, APP_DIRS, apps, store_ids, BREW_APPS, capture, excluded=ignored)
    if repairs:
        result["cask_repairs"] = repairs
    return result


def release_status(app):
    repo, _ = GITHUB_APPS[app["bundle_id"]]
    release = get_json("https://api.github.com/repos/" + repo + "/releases/latest")
    if release.get("draft") or release.get("prerelease"):
        raise RuntimeError("GitHub's latest endpoint returned an unstable release")
    latest = release["tag_name"].lstrip("v")
    return {"name": app["name"], "installed": app["version"], "latest": latest,
            "update_available": numeric_version(latest) > numeric_version(app["version"]),
            "url": release["html_url"], "release": release}


def forti_status(app):
    request = urllib.request.Request(FORTI_URL, method="HEAD")
    with urllib.request.urlopen(request, timeout=30) as response:
        url = response.geturl()
    parsed_url = urllib.parse.urlparse(url)
    if parsed_url.scheme != "https" or parsed_url.hostname != "filestore.fortinet.com":
        raise RuntimeError("Fortinet download redirected to an unexpected host")
    match = re.search(r"FortiClientVPN_(\d+\.\d+\.\d+\.\d+)_OnlineInstaller\.dmg", url)
    if not match:
        raise RuntimeError("Fortinet changed its download format; inspect the official site")
    latest = match.group(1)
    # Fortinet's March 2026 release 4323 is newer than the December 2025 build 6667.
    known_transition = (app["version"], latest) == ("7.4.3.6667", "7.4.3.4323")
    newer = numeric_version(latest) > numeric_version(app["version"]) or known_transition
    return {"name": app["name"], "installed": app["version"], "latest": latest,
            "update_available": newer, "download_url": url,
            "review_required": latest != app["version"] and not newer,
            "note": "Official VPN-only channel; unknown lower build numbers require review."}


def check_updates(inventory, *, verbose=False):
    checks, errors = [], []
    vendor_managed = vendor_managed_apps(inventory)
    excluded = excluded_casks(inventory)
    repairs = inventory.get("cask_repairs", [])
    for issue in repairs:
        if issue["status"] == "action_required":
            errors.append({"source": issue["name"], "error": issue["reason"]})
    for source, command in (
        ("homebrew", ["brew", "outdated", "--json=v2"]),
        ("app-store", ["mas", "outdated", "--json"]),
    ):
        try:
            output = capture(command)
            data = json.loads(output) if source == "homebrew" else json_lines(output)
            if source == "homebrew" and excluded:
                data["casks"] = eligible_brew_casks(data, excluded)
            checks.append({"source": source, "outdated": data})
        except Exception as error:
            errors.append({"source": source, "error": str(error)})
    for app in inventory["apps"]:
        if app.get("ownership_conflict"):
            errors.append({"source": app["name"], "error": app["ownership_conflict"]})
        if "managed_cask" in app:
            status = app["managed_cask"]
            checks.append(status)
            if status["status"] == "action_required":
                errors.append({"source": app["name"], "error": status["reason"]})
        if app["source"] not in ("github", "fortinet"):
            continue
        try:
            status = release_status(app) if app["source"] == "github" else forti_status(app)
            status.pop("release", None)
            checks.append({"source": app["source"], **status})
        except Exception as error:
            errors.append({"source": app["name"], "error": str(error)})
    candidates = [app for app in inventory["apps"] if app["source"] == "homebrew-candidate"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {pool.submit(cask_status, app): app for app in candidates}
        for future, app in tasks.items():
            try:
                status = future.result()
                checks.append({"source": "homebrew-candidate", **status})
                if status.get("auto_updates") or status.get("vendor_installer"):
                    vendor_managed.append(app)
            except Exception as error:
                errors.append({"source": app["name"], "error": str(error)})
    skills = skill_updates.manage("check", HOME_DIR, verbose=verbose)
    if skill_updates.needs_attention(skills):
        errors.append({"source": "agent-skills", "error": skill_updates.summary(skills)})
    return {"counts": inventory["counts"], "checks": checks, "errors": errors, "skills": skills,
            "cask_repairs": repairs,
            "adoption_candidates": candidates,
            "vendor_managed": vendor_managed}


def cask_status(app, *, explicit=False):
    if app.get("duplicate_paths"):
        raise RuntimeError("Multiple app copies found; choose one installation before adoption")
    token = app["updater"]
    if not explicit or "catalog_sha256" in app:
        token = "homebrew/cask/" + token
    cask, = json.loads(capture(["brew", "info", "--cask", "--json=v2", token]))["casks"]
    if "catalog_sha256" in app:
        app_channels.verify_candidate(refresh_app(app), cask, APP_DIRS[0], capture)
    artifacts = cask.get("artifacts", [])
    names = [Path(item["app"][0]).name for item in artifacts if "app" in item]
    # bundle_short_version describes the installed app, not the cask download.
    latest = str(cask["version"].split(",")[0])
    installed = cask.get("bundle_short_version") or app["version"]
    vendor_installer = any("pkg" in item or "installer" in item for item in artifacts)
    # Some vendor casks, including Jabber, version the installer by timestamp.
    update_unconfirmed = (vendor_installer and bool(re.fullmatch(r"[0-9]{14}", latest))
                          and not re.fullmatch(r"[0-9]{14}", str(installed)))
    update_available = not update_unconfirmed and version_newer(latest, installed)
    base = {"name": app["name"], "installed": installed, "latest": latest,
            "already_managed": bool(cask.get("installed")),
            "auto_updates": bool(cask.get("auto_updates") or app.get("update_feed")
                                 or (not vendor_installer and app.get("bundle_id") in app_channels.NATIVE)),
            "update_available": update_available}
    if vendor_installer:
        return {**base, "adoptable": False, "vendor_installer": True, "update_unconfirmed": update_unconfirmed,
                "reason": "Vendor package requires its own installer"}
    if Path(app["path"]).name not in names:
        return {**base, "adoptable": False, "reason": "Installed bundle name does not match Homebrew cask artifact"}
    if app.get("ownership_unverified"):
        return {**base, "adoptable": False, "reason": "App Store inventory unavailable; verify ownership before adoption"}
    matches = latest == str(installed) == str(app["version"])
    register = matches and not base["already_managed"] and not base["auto_updates"]
    if register and not explicit and "catalog_sha256" not in app:
        known = BREW_APPS.get(app["bundle_id"]) == app["updater"]
        app_channels.verify_candidate(refresh_app(app), cask, APP_DIRS[0], capture, known=known)
    return {**base, "adoptable": matches, "will_register": register}


def safe_adopt(app, dry_run=False, explicit=True, *, verbose=False):
    if app.get("source") == "homebrew":
        return {"name": app["name"], "status": "already_managed", "version": app["version"]}
    if app.get("ownership_unverified"):
        return {"name": app["name"], "status": "action_required",
                "reason": "Owner inventory unavailable; verify Homebrew and MAS before adopting"}
    status = cask_status(app, explicit=explicit)
    if status.get("already_managed"):
        return {"name": app["name"], "status": "already_managed", "version": status["installed"]}
    if status.get("vendor_installer") and not explicit:
        return {"name": app["name"], "status": "vendor_managed", "reason": status["reason"]}
    if status.get("auto_updates") and not explicit:
        return {"name": app["name"], "status": "vendor_managed",
                "reason": "Uses its own updater; Homebrew adoption requires an explicit adopt command"}
    if not status["adoptable"]:
        latest_key = "cask_version" if status.get("update_unconfirmed") else "latest"
        return {"name": app["name"], "status": "action_required",
                "reason": status.get("reason", "Update with the app's updater first, then rerun to adopt without replacement"),
                "installed": status["installed"], latest_key: status["latest"]}
    if dry_run:
        return {"name": app["name"], "status": "would_adopt", "version": status["latest"]}
    args = [app["updater"]]
    verify_registration = not explicit or "catalog_sha256" in app
    if verify_registration:
        if app not in discover(include_formulae=False)["apps"]:
            raise RuntimeError("Installation or update channel changed before registration")
        args = ["--require-sha", "homebrew/cask/" + app["updater"]]
    code = execute(["brew", "install", "--cask", "--adopt", *args],
                   "Registering " + app["name"] + " with Homebrew", verbose=verbose)
    if not code and verify_registration:
        updated = discover(include_formulae=False)
        if not any(
                row["source"] == "homebrew" and row["updater"] == app["updater"]
                and row["path"] == app["path"] and row["bundle_id"] == app["bundle_id"]
                and row["version"] == app["version"] and not row.get("duplicate_paths")
                and not row.get("ownership_conflict") for row in updated["apps"]):
            raise RuntimeError("Homebrew registration could not be confirmed")
    return {"name": app["name"], "status": "adopted" if code == 0 else "action_required",
            "reason": "Homebrew verifies an exact match; existing app is never forcibly replaced"}


def verify_app(bundle, bundle_id, team_id):
    info = app_info(bundle)
    if not info or info["bundle_id"] != bundle_id:
        raise RuntimeError("Downloaded app does not match the installed bundle identifier")
    capture(["codesign", "--verify", "--deep", "--strict", str(bundle)])
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", bundle_id) or not re.fullmatch(r"[A-Z0-9]{10}", team_id):
        raise RuntimeError("Invalid app signing identity")
    requirement = (f'anchor apple generic and identifier "{bundle_id}" '
                   f'and certificate leaf[subject.OU] = "{team_id}"')
    capture(["codesign", "--verify", "--strict", "-R", "=" + requirement, str(bundle)])
    capture(["spctl", "--assess", "--type", "execute", str(bundle)])
    return info


def refresh_app(app):
    if app.get("duplicate_paths"):
        raise RuntimeError("Multiple app copies found; choose one installation before updating")
    current = app_info(Path(app["path"]))
    if not current or current["bundle_id"] != app["bundle_id"]:
        raise RuntimeError("Installed app identity changed; scan again before updating")
    if current["app_store"]:
        raise RuntimeError("App Store now owns this bundle; scan again before updating")
    return {**app, **current}


def stop_own_duobar():
    """Only signal and wait for DuoBar processes owned by the updating user."""
    match = ["-u", str(os.geteuid()), "-x", "DuoBar"]

    def running():
        code = subprocess.run(["pgrep", *match], stdout=subprocess.DEVNULL).returncode
        if code not in (0, 1):
            raise RuntimeError("Cannot check whether DuoBar is running")
        return code == 0

    if not running():
        return False
    subprocess.run(["pkill", "-TERM", *match], check=True)
    for _ in range(10):
        if not running():
            return True
        time.sleep(0.5)
    raise RuntimeError("DuoBar did not quit. No files replaced")


def duobar_update(app):
    status = release_status(app)
    if not status["update_available"]:
        return {"name": app["name"], "status": "current", "version": app["version"]}
    assets = [asset for asset in status["release"]["assets"] if re.fullmatch(r"DuoBar-[\d.]+\.dmg", asset["name"])]
    if len(assets) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", assets[0].get("digest") or ""):
        raise RuntimeError("DuoBar release needs a single DMG with a published SHA-256")
    asset = assets[0]
    url = asset["browser_download_url"]
    if not url.startswith("https://github.com/Mikeli7666/DuoBar/releases/download/"):
        raise RuntimeError("Unexpected DuoBar download source")
    root = Path(tempfile.mkdtemp(prefix="update-apps-"))
    mounted = False
    image_path, mount, staging = root / "release.dmg", root / "mounted", root / "DuoBar.app"
    try:
        download_file(url, image_path)
        if hashlib.sha256(image_path.read_bytes()).hexdigest() != asset["digest"].split(":")[1]:
            raise RuntimeError("DuoBar checksum mismatch")
        capture(["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", str(mount), str(image_path)])
        mounted = True
        info = verify_app(mount / "DuoBar.app", app["bundle_id"], "M42BR3TVW4")
        if info["version"] != status["latest"]:
            raise RuntimeError("DuoBar bundle version does not match its release")
        capture(["ditto", str(mount / "DuoBar.app"), str(staging)])
        if not os.access(Path(app["path"]).parent, os.W_OK) or not os.access(HOME_DIR / ".Trash", os.W_OK):
            raise RuntimeError("App or Trash directory is not writable; no app was closed or replaced")
        was_running = stop_own_duobar()
        trash = HOME_DIR / ".Trash" / ("DuoBar-" + app["version"] + "-" + str(time.time_ns()) + ".app")
        try:
            Path(app["path"]).rename(trash)
        except Exception:
            if was_running:
                subprocess.run(["open", "-a", app["path"]])
            raise
        try:
            staging.rename(app["path"])
        except Exception:
            trash.rename(app["path"])
            if was_running:
                subprocess.run(["open", "-a", app["path"]])
            raise
        if was_running:
            capture(["open", "-a", app["path"]])
        return {"name": app["name"], "status": "updated", "version": info["version"], "previous_app": str(trash)}
    finally:
        if mounted:
            # Preserve the directory and image if macOS cannot eject the volume.
            if subprocess.run(["hdiutil", "detach", str(mount)], stdout=sys.stderr).returncode:
                raise RuntimeError("Could not eject DuoBar image; files retained at " + str(root))
        shutil.rmtree(root)


def vendor_update(app):
    if app["source"] == "github":
        status = release_status(app)
        if not status["update_available"]:
            return {"name": app["name"], "status": "current", "version": app["version"]}
        # Insomnia also upgrades a recovery agent and sudoers rule: use its own instructions.
        capture(["open", status["url"]])
        return {"name": app["name"], "status": "action_required", "url": status["url"],
                "reason": "Finish the official Insomnia installer, including its recovery-agent checks"}
    status = forti_status(app)
    if status["review_required"]:
        return {"name": app["name"], "status": "action_required",
                "reason": "Fortinet published an unfamiliar lower build number; review before replacing the app",
                "installed": app["version"], "latest": status["latest"]}
    if not status["update_available"]:
        return {"name": app["name"], "status": "current", "version": app["version"]}
    connections = capture(["scutil", "--nc", "list"])
    if any("fortinet" in line.lower() and "(Disconnected)" not in line for line in connections.splitlines()):
        return {"name": app["name"], "status": "action_required", "reason": "Disconnect FortiClient VPN before updating"}
    root = Path(tempfile.mkdtemp(prefix="update-apps-fortinet-"))
    os.chmod(root, 0o700)
    conf = Path("/Library/Application Support/Fortinet/FortiClient/conf")
    if conf.is_dir():
        capture(["ditto", str(conf), str(root / "settings-backup")])
        os.chmod(root / "settings-backup", 0o700)
    image_path, mount = root / "installer.dmg", root / "mounted"
    download_file(status["download_url"], image_path)
    capture(["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", str(mount), str(image_path)])
    installer = mount / "FortiClientInstaller.app"
    verify_app(installer, "com.fortinet.fct.FortiClientInstaller", "AH4XFXJ7DK")
    capture(["open", "-a", str(installer)])
    return {"name": app["name"], "status": "action_required", "version": status["latest"],
            "reason": "Finish the open Fortinet installer and macOS administrator authentication",
            "installer_directory": str(root), "settings_backup": str(root / "settings-backup")}


def vendor_managed_apps(inventory):
    return [app for app in inventory["apps"]
            if "managed_cask" not in app and (
                app["source"] in ("vendor", "macos", "app-store-ios") or app.get("auto_updates"))]


def excluded_casks(inventory):
    return (set(inventory.get("app_store_casks", [])) | set(inventory.get("excluded_casks", []))
            | set(inventory.get("managed_tokens", []))
            | {a["updater"] for a in inventory["apps"] if a["source"] == "homebrew" and a.get("auto_updates")}
            | {i["token"] for i in inventory.get("cask_repairs", [])})


def eligible_brew_casks(outdated, excluded):
    casks = outdated.get("casks", [])
    if not isinstance(casks, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("name"), str)
        or not app_channels.valid_cask_name(item["name"])
        for item in casks
    ):
        raise RuntimeError("Invalid Homebrew outdated cask inventory")
    excluded = {token.lower() for token in excluded}
    return [item for item in casks if item["name"].split("/")[-1].lower() not in excluded and not item.get("pinned")
            and not item.get("pinned_version")]


def update(inventory, *, verbose=False):
    results = []
    if execute(["brew", "update"], "Refreshing Homebrew metadata", verbose=verbose) != 0:
        return {"results": [], "errors": ["Homebrew metadata update failed; no app updates attempted"]}
    # Re-read ownership and available versions after the metadata refresh.
    inventory = discover(include_formulae=False)
    vendor_managed = vendor_managed_apps(inventory)
    # Even a failed or interrupted registration can leave a receipt behind.
    candidates = {a["updater"] for a in inventory["apps"] if a["source"] == "homebrew-candidate"}
    for app in inventory["apps"]:
        if app.get("ownership_conflict"):
            results.append({"name": app["name"], "status": "action_required", "reason": app["ownership_conflict"]})
        if app["source"] == "homebrew-candidate":
            try:
                result = safe_adopt(app, explicit=False, verbose=verbose)
                results.append(result)
                if result["status"] == "vendor_managed":
                    vendor_managed.append(app)
            except Exception as error:
                results.append({"name": app["name"], "status": "action_required", "reason": str(error)})
    code = execute(["brew", "upgrade", "--formula"], "Updating Homebrew packages", verbose=verbose)
    results.append({"name": "homebrew-formulae", "status": "completed" if code == 0 else "failed", "exit_code": code})
    for issue in inventory.get("cask_repairs", []):
        if issue["status"] == "repair_available":
            results.append(cask_repair.repair(issue, discover, capture, execute, app_info, verbose=verbose))
        else:
            results.append(issue)
    command = ["brew", "upgrade", "--cask"]
    try:
        excluded = excluded_casks(inventory) | candidates
        if excluded:
            outdated = json.loads(capture(["brew", "outdated", "--cask", "--json=v2"]))
            casks = eligible_brew_casks(outdated, excluded)
            command = [*command, *(item["name"] for item in casks)] if casks else []
    except Exception as error:
        results.append({"name": "homebrew-casks", "status": "failed", "reason": str(error)})
    else:
        code = execute(command, "Updating Homebrew apps", verbose=verbose) if command else 0
        results.append({"name": "homebrew-casks", "status": "completed" if code == 0 else "failed", "exit_code": code})
    for app in inventory["apps"]:
        if "managed_cask" in app:
            results.append(app_channels.apply(app, discover, capture, execute, verify_app, verbose))
    code = execute(["mas", "update"], "Updating App Store apps", verbose=verbose)
    results.append({"name": "app-store", "status": "completed" if code == 0 else "failed", "exit_code": code})
    for app in inventory["apps"]:
        if app["source"] not in ("github", "fortinet"):
            continue
        try:
            result = duobar_update(app) if app["updater"] == "duobar" else vendor_update(app)
            results.append(result)
        except Exception as error:
            results.append({"name": app["name"], "status": "failed", "reason": str(error)})
    try:
        skills = skill_updates.manage("update", HOME_DIR, verbose=verbose)
        results.append({"name": "agent-skills", "status": "action_required" if skill_updates.needs_attention(skills) else "completed",
                        "reason": skill_updates.summary(skills), "details": skills})
    except Exception as error:
        results.append({"name": "agent-skills", "status": "failed", "reason": str(error)})
    return {"results": results, "vendor_managed": vendor_managed}


def include_configured_dev(data, action):
    """Keep unrelated app checks and updates useful if a dev target fails."""
    try:
        configured = dev_updates.configured(action)
        if configured is None:
            return
        details, code = configured
    except Exception as error:
        details, code = {"kind": "dev", "action": action, "results": [], "errors": [str(error)]}, 2
    data["dev"] = details
    if code:
        data.setdefault("errors", []).append({"source": "dev", "error": "Developer targets need attention"})


def doctor():
    tools = {}
    for name in ("brew", "mas", "codesign", "spctl", "hdiutil"):
        tools[name] = shutil.which(name)
    return {"version": VERSION, "python": sys.executable, "tools": tools,
            "auth": "Delegated to Homebrew, the Mac App Store and vendor installers; no credentials stored",
            "ready": sys.platform == "darwin" and all(tools.values())}


def chart_sections(data):
    if "checks" in data:
        counts = {}
        direct = []
        for item in data["checks"]:
            if item["source"] == "homebrew":
                counts["Brew formulae"] = len(item["outdated"].get("formulae", []))
                counts["Brew casks"] = len(item["outdated"].get("casks", []))
            elif item["source"] == "app-store":
                counts["App Store"] = len(item["outdated"])
            elif item["source"] == "managed-cask":
                counts["Brew casks"] = counts.get("Brew casks", 0) + int(item["update_available"])
            elif item["source"] in ("github", "fortinet"):
                direct.append(bool(item.get("update_available")))
        if direct:
            counts["Direct apps"] = sum(direct)
        if counts:
            yield "Updates found", counts
    elif data.get("kind") != "skills" and data.get("results"):
        results = collections.Counter(item["status"] for item in data["results"])
        yield "Update results", {label: results[status] for status, label in (
            ("updated", "Updated"), ("repaired", "Repaired"), ("completed", "Completed"),
            ("current", "Current"), ("adopted", "Registered"),
            ("action_required", "Needs review"), ("failed", "Failed"),
        ) if results[status]}

    skills = data if data.get("kind") == "skills" else data.get("skills")
    if skills is None:
        skills = next((item.get("details") for item in data.get("results", [])
                       if item["name"] == "agent-skills"), None)
    if skills is not None and "results" in skills:
        statuses = collections.Counter(item["status"] for item in skills["results"])
        counts = {label: statuses[status] for status, label in (
            ("update_available", "Updates available"), ("updated", "Updated"),
            ("action_required", "Needs review"),
        ) if statuses[status]}
        if skills.get("broken"):
            counts["Broken links"] = len(skills["broken"])
        if counts:
            yield "Agent skills", counts


def chart_output(data):
    if not sys.stdout.isatty() or os.environ.get("TERM") == "dumb":
        return False
    executable = shutil.which("chartli")
    if not executable:
        return False
    columns = shutil.get_terminal_size().columns
    color = "NO_COLOR" not in os.environ
    rendered = False
    for title, counts in chart_sections(data):
        if not counts:
            continue
        rows = chartli_bars(executable, counts, columns)
        if not rows:
            continue
        print("\n  " + (f"\033[1m{title}\033[0m" if color else title))
        for label, bar, value in rows:
            shade = "33" if label.strip() in ("Needs review", "Failed", "Broken links") else "36"
            styled = f"\033[{shade}m{bar}\033[0m" if color else bar
            print(f"  {label}  │{styled}│ {value}")
        rendered = True
    if rendered:
        print()
    return rendered


def skill_check_counts(sections):
    counts = sections.get("Agent skills", {})
    labels = {"Updates available": "available", "Needs review": "to review",
              "Broken links": "broken link" if counts.get("Broken links") == 1 else "broken links"}
    return " · ".join(f"{count} {labels[label]}" for label, count in counts.items() if label in labels)


def skill_warnings(skills):
    # A source failure is one diagnosis, not another individual skill to merge.
    grouped = collections.defaultdict(list)
    for item in skills.get("results", []):
        if item.get("status") not in ("action_required", "failed"):
            continue
        reason = item.get("reason") or "Source needs review"
        if item.get("path"):
            grouped[reason].append(item["name"])
            continue
        timeout = re.search(r"timed out after (\d+) seconds$", reason)
        if timeout and reason.startswith("Command "):
            reason = f"Check timed out after {timeout[1]}s"
        elif "RPC failed" in reason and "unexpected disconnect" in reason:
            reason = "Git download interrupted. Retry the check."
        elif reason.startswith("<urlopen error EOF occurred in violation of protocol"):
            reason = "Secure connection closed unexpectedly"
        yield item["name"] + " — " + reason
    for reason, entries in sorted(grouped.items(), key=lambda item: -len(item[1])):
        sample = " · " + ", ".join(entries) if len(entries) <= 3 else ""
        yield f"Skills · {len(entries)} — {reason}{sample}"
    broken = skills.get("broken", [])
    if broken:
        names = sorted({Path(item["path"]).name for item in broken if item.get("path")})
        sample = " · " + ", ".join(names) if 0 < len(names) <= 3 else ""
        yield f"Skills · {len(broken)} broken link{'s' if len(broken) != 1 else ''}{sample}"


def skill_panel(report, skills):
    counts = collections.Counter(item["status"] for item in skills.get("results", []))
    review = list(skill_warnings(skills))
    report.review.extend(review)
    if skills.get("broken") or any(row.get("path") and row["status"] == "action_required"
                                   for row in skills.get("results", [])):
        report.notes.append("Skill details · update-apps skills check --verbose")
    if counts["update_available"]:
        names = [row["name"] for row in skills.get("results", [])
                 if row["status"] == "update_available" and row.get("name")]
        sample = " · " + ", ".join(names) if 0 < len(names) <= 3 else ""
        report.available.append(f'Skills · {counts["update_available"]} available' + sample)
    if counts["updated"]:
        report.done.append(f'Skills · {counts["updated"]} updated')
    elif not review and not counts["update_available"] and counts["current"]:
        report.done.append("Managed skills up to date")


def developer_panel(report, dev):
    rows = dev["results"]
    if rows and all(row["status"] == "current" for row in rows):
        report.done.append("Developer tools up to date")
    for row in rows:
        status = row["status"]
        if status == "current":
            continue
        if status in ("failed", "action_required"):
            target = report.failures if status == "failed" else report.review
            name = row["name"].replace(str(HOME_DIR) + "/", "~/")
            target.append(name + " — " + row["reason"])
            continue
        target = report.available if status == "available" else report.done
        latest = row.get("latest")
        if isinstance(latest, dict):
            name = Path(row["venv"]).name
            for package, version in latest.items():
                old = row["current"].get(package, "new")
                target.append(f"{name} · {package} {old} → {version}")
        else:
            target.append(dev_updates.human_output({"results": [row]}))
        if row.get("backup"):
            report.notes.append("Backup · " + str(row["backup"]))
    if not rows:
        report.failures.extend(dev.get("errors", []))


def check_panel(data):
    # Keep provider details and their aggregate errors from appearing twice.
    report = ui.Report()
    view = dict(data)
    if "skills" in data:
        skill_panel(report, data["skills"])
    if "results" in data:
        view["results"] = []
        for row in data["results"]:
            if row["name"] == "agent-skills" and "details" in row:
                skill_panel(report, row["details"])
            else:
                view["results"].append(row)
    if "dev" in data:
        developer_panel(report, data["dev"])
    view["errors"] = [err for err in data.get("errors", [])
                      if not isinstance(err, dict) or not (
                          (err["source"] == "agent-skills" and "skills" in data)
                          or (err["source"] == "dev" and "dev" in data))]
    for item in data.get("checks", []):
        if item.get("will_register"):
            report.available.append(f'Register with Homebrew · {item["name"]} {item["installed"]}')
    for issue in data.get("cask_repairs", []):
        if issue["status"] == "repair_available":
            report.available.append(f'Restore {issue["name"]} · missing {issue["path"]}')
        elif "apps" in data:
            report.review.append(issue["name"] + " — " + issue["reason"])
    return report.show(view)


def human_output(data, compact=False, detailed=False):
    if data.get("kind") == "rustyard":
        print(rustyard.human_output(data))
        return
    if "rustyard" in data:
        ui.plain_line("Rustyard — " + data["rustyard"])
    if compact:
        return
    if data.get("kind") == "support":
        print("  update-apps  /  Support")
        print("  Update Receipt · preview the offline PDF report")
        print("    " + data["receipt"])
        print("  Coffee · optional support")
        print("    " + data["coffee"])
        print("  Star the project")
        print("    " + data["project"])
        print("  Request an app for free · public, omit logs and personal details")
        print("    " + data["request"])
        print("  Sponsor an integration · discuss scope on LinkedIn")
        print("    " + data["sponsor"])
        return
    notice = app_channels.native_notice(data)
    if notice:
        ui.plain_line(notice)
    if data.get("kind") == "dev":
        for line in dev_updates.human_output(data).split("\n"):
            ui.plain_line(line)
        return
    if "dev" in data:
        for line in dev_updates.human_output(data["dev"]).split("\n"):
            ui.plain_line(line)
    for issue in data.get("cask_repairs", []):
        if issue["status"] == "repair_available":
            ui.plain_line(f'{issue["name"]} — missing {issue["path"]}, will restore on update')
        elif "apps" in data:
            ui.plain_line(f'{issue["name"]} — {issue["reason"]}')
    if data.get("kind") == "skill-catalog":
        if "matches" in data:
            for skill in data["matches"]:
                ui.plain_line(skill["name"] + (" — " + skill["description"] if skill.get("description") else ""))
                if skill.get("multiple_installations"):
                    ui.plain_line("  Multiple copies · use --host to select an IDE")
                elif detailed and skill.get("installed"):
                    ui.plain_line("  " + skill["installed"])
            if not data["matches"]:
                ui.plain_line("No matching skills")
        else:
            ui.plain_line(f'Skills catalog · {len(data.get("entries", []))} directories · '
                  f'{len(data.get("duplicates", []))} duplicate groups · '
                  f'{len(data.get("host_variants", []))} host variants · '
                  f'{len(data.get("conflicts", []))} names to review')
            if detailed:
                for conflict in data.get("conflicts", []):
                    ui.plain_line("Review · " + conflict["name"])
                    for path in conflict["resolved"]:
                        ui.plain_line("  " + path)
                for variant in data.get("host_variants", []):
                    ui.plain_line("Host variants · " + variant["name"])
        return
    if data.get("kind") == "skills":
        ui.plain_line("Agent skills: " + skill_updates.summary(data))
        show_paths = detailed or "skills" in data
        if show_paths:
            ui.plain_line("{} entries across {} roots".format(data["counts"]["entries"], data["counts"]["roots"]))
            for item in data.get("skills", []):
                ui.plain_line("{}: {} ({})".format(item["name"], item["path"], item["source"]))
        reviews = []
        for item in data.get("results", []):
            if item.get("status") == "action_required":
                if show_paths or not item.get("path"):
                    ui.plain_line("Needs review: {} — {}".format(item.get("path", item["name"]), item["reason"]))
                else:
                    reviews.append(item)
        if show_paths:
            for item in data.get("broken", []):
                ui.plain_line("Broken skill: " + item["path"])
            if data.get("note"):
                ui.plain_line(data["note"])
        else:
            for warning in skill_warnings({"results": reviews, "broken": data.get("broken", [])}):
                ui.plain_line("  " + warning)
            if reviews or data.get("broken"):
                ui.plain_line("Use update-apps skills check --verbose for paths.")
    elif "apps" in data:
        for app in data["apps"]:
            updater = app_channels.channel(app)
            ui.plain_line("{:<25} {:<17} {:<21} {}".format(app["name"], app["version"], app["source"], updater))
        print()
        ui.plain_line("Coverage: " + ", ".join("{} {}".format(count, source) for source, count in data["counts"].items()))
        for error in data.get("errors", []):
            ui.plain_line("Discovery error ({}): {}".format(error["source"], error["error"]))
    elif "checks" in data:
        if not detailed:
            sections = dict(chart_sections(data))
            pending = sum(sections.get("Updates found", {}).values())
            needs_review = (any(error["source"] not in ("agent-skills", "dev") for error in data["errors"])
                            or any(item.get("review_required") for item in data["checks"]))
            registrations = [item["name"] for item in data["checks"] if item.get("will_register")]
            if registrations:
                ui.plain_line("Will register with Homebrew · " + ", ".join(registrations))
            if pending:
                ui.plain_line(f"Managed app updates available: {pending}")
            elif data["checks"] and not registrations and not needs_review and not data.get("cask_repairs"):
                ui.plain_line("Managed apps up to date")
        candidates = []
        for item in data["checks"]:
            if "name" in item:
                if not detailed and not (item.get("update_available") or item.get("review_required") or item.get("update_unconfirmed")):
                    continue
                note = " — update available" if item.get("update_available") else ""
                if item.get("review_required"):
                    note += " — release ordering needs review"
                if item["source"] == "homebrew-candidate":
                    if not detailed:
                        candidates.append(item["name"])
                        continue
                    if item.get("update_unconfirmed"):
                        note += " — update status unconfirmed"
                    elif item.get("auto_updates"):
                        note += " — uses its own updater"
                    else:
                        note += " — can adopt" if item["adoptable"] else " — vendor action needed"
                    if item.get("reason"):
                        note += f' — {item["reason"]}'
                    ui.plain_line(f'{item["name"]}: {item["installed"]} (Homebrew cask {item["latest"]}){note}')
                else:
                    ui.plain_line(f'{item["name"]}: {item["installed"]} (latest {item["latest"]}){note}')
            else:
                groups = item["outdated"]
                entries = (groups.get("formulae", []) + groups.get("casks", [])) if isinstance(groups, dict) else groups
                if not detailed and not entries:
                    continue
                ui.plain_line(item["source"] + " pending updates:")
                if not entries:
                    ui.plain_line("  None")
                for entry in entries:
                    name = entry.get("name") or entry.get("displayName") or str(entry.get("adamID", "app"))
                    installed = entry.get("installed_versions") or entry.get("installed_version") or entry.get("version", "")
                    latest = ui.target_version(entry) or "App Store update"
                    if isinstance(installed, list):
                        installed = ", ".join(installed)
                    ui.plain_line("  {}: {} -> {}".format(name, installed, latest))
        for error in data["errors"]:
            if error["source"] in ("agent-skills", "dev"):
                continue
            ui.plain_line(f'{error["source"]} check failed — {error["error"]}')
        if detailed:
            print()
            ui.plain_line("{} Homebrew adoption candidates · {} apps use other channels".format(len(data["adoption_candidates"]), len(data["vendor_managed"])))
            ui.plain_line("Use update-apps list for exact coverage. Checks never install updates.")
        elif candidates:
            ui.plain_line("Check separately: " + ", ".join(candidates))
        if "skills" in data:
            skills = skill_updates.summary(data["skills"]) if detailed else skill_check_counts(sections) or "current"
            ui.plain_line("Agent skills: " + skills)
            for warning in skill_warnings(data["skills"]):
                ui.plain_line("  " + warning)
    elif "results" in data:
        labels = {"homebrew-formulae": "Homebrew packages", "homebrew-casks": "Homebrew apps",
                  "homebrew": "Homebrew", "app-store": "App Store", "agent-skills": "Agent skills"}
        for item in data["results"]:
            if not detailed and "vendor_managed" in data and item["status"] in ("current", "already_managed", "vendor_managed"):
                continue
            extra = f" (installed {item['installed']}, latest {item['latest']})" if item.get("status") == "action_required" and item.get("installed") and item.get("latest") else ""
            reason = " — " + item["reason"] + extra if item.get("reason") else extra
            ui.plain_line("{}: {}{}".format(labels.get(item["name"], item["name"]), item["status"].replace("_", " "), reason))
            if item["name"] == "agent-skills":
                for warning in skill_warnings(item.get("details", {})):
                    ui.plain_line("  " + warning)
            else:
                for detail in item.get("details", {}).get("results", []):
                    if detail.get("status") in ("failed", "action_required") and not detail.get("path"):
                        ui.plain_line("  {}: {}".format(detail["name"], detail.get("reason", "Source needs review")))
        if data.get("vendor_managed"):
            if detailed:
                ui.plain_line("Vendor-managed apps: " + ", ".join(app["name"] for app in data["vendor_managed"]))
            else:
                ui.plain_line(f'{len(data["vendor_managed"])} apps use other update channels. See update-apps list.')
        for error in data.get("errors", []):
            if not isinstance(error, dict) or error.get("source") != "dev":
                ui.plain_line(error)
    else:
        print(json.dumps(data, indent=2))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    plain = "--plain" in argv
    verbose = "--verbose" in argv
    argv = [arg for arg in argv if arg not in ("--json", "--plain", "--verbose")]
    parser = argparse.ArgumentParser(prog="update-apps", description="Update installed macOS tools through MAS, Homebrew and verified vendor sources. With no subcommand, update all supported tools.")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--json", action="store_true", help="Emit a stable JSON envelope (also accepted after subcommands)")
    parser.add_argument("--plain", action="store_true", help="Show full details without charts")
    parser.add_argument("--verbose", action="store_true", help="Show detailed results and provider logs")
    subs = parser.add_subparsers(dest="command")
    dev_updates.add_parser(subs)
    rustyard.add_parser(subs)
    subs.add_parser("doctor", help="Check required tools and explain authentication")
    subs.add_parser("support", help="Show Update Receipt, coffee and project links offline")
    subs.add_parser("list", help="List installed apps, identities and updater coverage")
    subs.add_parser("check", help="Read pending updates without changing apps")
    resolve = subs.add_parser("resolve", help="Resolve an installed app name or bundle identifier")
    resolve.add_argument("name")
    apply = subs.add_parser("update", help="Update managed tools and start necessary vendor installers")
    apply.add_argument("--dry-run", action="store_true", help="Check only; install nothing")
    adopt = subs.add_parser("adopt", help="Register matching existing desktop apps with Homebrew")
    adopt.add_argument("names", nargs="*", help="Exact app name, bundle ID or cask token; default: all candidates")
    adopt.add_argument("--dry-run", action="store_true", help="Preview adoption without changing package registrations")
    request = subs.add_parser("request", help="Read a public GitHub or Homebrew JSON endpoint")
    request.add_argument("url")
    skills = subs.add_parser("skills", help="Inspect or update agent skills across IDEs")
    actions = skills.add_subparsers(dest="action")
    skills.set_defaults(action="check", host=None)
    for action in ("list", "check", "update", "catalog"):
        actions.add_parser(action)
    find = actions.add_parser("find", help="Find installed or approved skills")
    find.add_argument("query", nargs="+", help="Search terms")
    find.add_argument("--host", choices=sorted(skill_index.HOST_ROOTS),
                      help="Only search skills installed in this host")
    try:
        args = parser.parse_args(argv)
        if args.command == "skills" and args.action == "find" and not " ".join(args.query).strip():
            parser.error("skills find requires a search query")
    except SystemExit as error:
        if error.code and as_json:
            print(json.dumps({"ok": False, "error": {"type": "ArgumentError", "message": "Invalid arguments; run update-apps --help"}}))
            return int(error.code)
        raise
    try:
        command = args.command or "update"
        read_only = (command in ("doctor", "support", "request", "list", "resolve", "check")
                     or getattr(args, "dry_run", False)
                     or command == "rustyard" and args.action != "sync"
                     or command in ("skills", "dev") and args.action != "update")
        if command not in ("doctor", "support", "request") and sys.platform != "darwin":
            raise RuntimeError("App management requires macOS; --help and doctor work on other platforms")
        if not read_only and os.geteuid() == 0:
            raise RuntimeError("Run update-apps as your normal user; package managers request administrator access when needed")
        exit_code = 0
        if command == "rustyard":
            with contextlib.nullcontext() if read_only else update_lock():
                data = rustyard.run(args, HOME_DIR, atomic_write_json)
        elif command == "dev":
            with contextlib.nullcontext() if read_only else update_lock():
                data, exit_code = dev_updates.run(args)
        elif command == "doctor":
            data = doctor()
        elif command == "support":
            data = {"kind": "support", "receipt": SITE_URL + "#receipt", "coffee": SITE_URL + "#coffee",
                    "project": PROJECT_URL, "request": PROJECT_URL + "/issues/new",
                    "sponsor": "https://www.linkedin.com/in/namazbek-bekzhanov/"}
        elif command == "skills" and args.action in ("catalog", "find"):
            query = " ".join(args.query) if args.action == "find" else None
            data = {"kind": "skill-catalog", **skill_index.catalog(
                HOME_DIR, skill_updates.inventory(HOME_DIR), skill_sources.load_sources(HOME_DIR),
                query=query, host=args.host,
            )}
        elif command == "skills":
            with contextlib.nullcontext() if read_only else update_lock():
                data = {"kind": "skills", **skill_updates.manage(args.action, HOME_DIR, verbose=verbose)}
                if skill_updates.needs_attention(data):
                    data["errors"] = ["Some skill sources or links require review; see results"]
        elif command == "request":
            parsed = urllib.parse.urlparse(args.url)
            if parsed.scheme != "https" or parsed.hostname not in ("api.github.com", "formulae.brew.sh") or parsed.username or parsed.password:
                raise ValueError("Raw reads are restricted to public GitHub and Homebrew HTTPS JSON endpoints")
            data = get_json(args.url)
        else:
            lock = contextlib.nullcontext() if read_only else update_lock()
            with lock, ui.live_downloads(not (read_only or as_json or plain or verbose)):
                inventory = discover(include_formulae=as_json and command == "list")
                if command == "list":
                    data = inventory
                elif command == "resolve":
                    matches = [app for app in inventory["apps"] if args.name.casefold() in (app["name"].casefold(), app["bundle_id"].casefold(), app["updater"].casefold())]
                    if not matches:
                        raise ValueError("No installed app matches " + args.name)
                    data = {"matches": matches}
                elif command == "adopt":
                    candidates = [app for app in inventory["apps"] if app["source"] in ("homebrew-candidate", "homebrew")]
                    if args.names:
                        selected = set(name.casefold() for name in args.names)
                        blocked = selected.intersection(inventory.get("excluded_casks", []))
                        if blocked:
                            raise ValueError("Excluded Homebrew cask: " + ", ".join(sorted(blocked)))
                        candidates = [app for app in candidates if selected.intersection((app["name"].casefold(), app["bundle_id"].casefold(), app["updater"].casefold()))]
                        matched = {value.casefold() for app in candidates for value in (app["name"], app["bundle_id"], app["updater"])}
                        if not selected.issubset(matched):
                            raise ValueError("Unknown adoption target: " + ", ".join(sorted(selected - matched)))
                    data = {"results": [safe_adopt(app, args.dry_run, verbose=verbose) for app in candidates]}
                elif command == "check" or getattr(args, "dry_run", False):
                    with ui.checking(not (as_json or plain or verbose)):
                        data = check_updates(inventory, verbose=verbose)
                        include_configured_dev(data, "check")
                else:
                    data = update(inventory, verbose=verbose)
                    include_configured_dev(data, "update")
                    refresh = rustyard.auto_sync(HOME_DIR, atomic_write_json)
                    if refresh:
                        data["rustyard"] = refresh
        incomplete = bool(exit_code or data.get("errors")) or any(item.get("status") in ("failed", "action_required") for item in data.get("results", []))
        if "ready" in data and not data["ready"]:
            incomplete = True
        if as_json:
            lookup = data.get("kind") == "skill-catalog" and "matches" in data
            print(json.dumps({"ok": not incomplete, "data": data}, ensure_ascii=not lookup,
                             separators=(",", ":") if lookup else None))
        else:
            compact = False
            if not plain:
                if command in ("check", "update", "list") and not verbose:
                    compact = check_panel(data)
                elif verbose and command in ("update", "skills"):
                    chart_output(data)
            human_output(data, compact=compact, detailed=plain or verbose)
        return exit_code or (2 if incomplete else 0)
    except Exception as error:
        if as_json:
            print(json.dumps({"ok": False, "error": {"type": type(error).__name__, "message": str(error)}}))
        else:
            ui.plain_line("update-apps: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
