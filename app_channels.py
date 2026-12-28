"""Opt-in, single-app Homebrew upgrades and native update channel hints."""

import grp
import hashlib
import json
import os
import re
import stat
from pathlib import Path

TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_@.+-]*")

# A cask token alone is insufficient to identify an installed app.
PROFILES = {
    "antigravity": ("Antigravity", "com.google.antigravity", "EQHXZ8M8AV"),
    "antigravity-ide": ("Antigravity IDE", "com.google.antigravity-ide", "EQHXZ8M8AV"),
    "chatgpt": ("ChatGPT", "com.openai.codex", "2DC432GLL2"),
    "claude": ("Claude", "com.anthropic.claudefordesktop", "Q6L2SF6YDW"),
    "crystalfetch": ("CrystalFetch", "llc.turing.CrystalFetch", "WDNLXAD4W8"),
    "gemini": ("Gemini 2", "com.macpaw.site.Gemini2", "S8EX82NJP6"),
    "hammerspoon": ("Hammerspoon", "org.hammerspoon.Hammerspoon", "VQCYSNZB89"),
    "mos": ("Mos", "com.caldis.Mos", "N7Z52F27XK"),
    "tabby": ("Tabby", "org.tabby", "V4JSMC46SY"),
    "utm": ("UTM", "com.utmapp.UTM", "WDNLXAD4W8"),
    "wave": ("Wave", "dev.commandline.waveterm", "M4LA8V687Y"),
}

NATIVE = {
    "com.google.Chrome": "Google Updater",
    "com.microsoft.edgemac": "EdgeUpdater",
    "com.microsoft.teams2": "Teams built-in updater",
    "com.jetbrains.datagrip": "JetBrains Toolbox or DataGrip",
    "com.jetbrains.toolbox": "JetBrains Toolbox",
    "com.docker.docker": "Docker Desktop · update when workloads are stopped",
    "com.logi.optionsplus": "Logi Options+ updater",
    "com.logi.pluginservice": "Logitech parent installer",
    "com.lihaoyun6.AirBattery": "AirBattery · verify publisher before updating",
    "Cisco-Systems.Spark": "Webex · built-in rollout",
    "com.daisydiskapp.DaisyDiskStandAlone": "DaisyDisk · Sparkle",
    "eu.exelban.Stats": "Stats · built-in updater",
    "boosung.wallux": "Wallux · approval required for installation",
    "org.python.IDLE": "Python.org installer · shared interpreter",
    "org.python.PythonLauncher": "Python.org installer · shared interpreter",
    "kz.gov.pki.ncalayer": "NCALayer · official PKI updater",
    "com.mxterm.desktop": "MXterm Pro · approve in app",
}


def channel(app):
    if "managed_cask" in app:
        return app["updater"] + " · " + app["managed_cask"]["status"] + " · when closed"
    if app["source"] in ("vendor", "homebrew-candidate") or app.get("auto_updates"):
        if (app.get("bundle_id") or "").startswith("local."):
            return "Local app · project updater"
        default = "Own updater" if app.get("bundle_id") else "Unknown publisher"
        text = NATIVE.get(app.get("bundle_id"), default)
        if app.get("native_latest"):
            text += " · Homebrew lists " + app["native_latest"]
        return text
    return app["updater"]


def native_notice(data):
    names = [row["name"] for row in data.get("vendor_managed", []) if row.get("native_latest")]
    return "Newer versions listed · check in app · " + ", ".join(names) if names else ""


def valid_cask_name(name):
    parts = name.split("/")
    return len(parts) in (1, 3) and all(TOKEN.fullmatch(part) for part in parts)


def selected(home):
    path = home / ".config/update-apps/managed-casks.txt"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Managed cask list must be a regular file")
    if not path.exists():
        return set()
    tokens = set(path.read_text().split())
    if not tokens <= PROFILES.keys():
        raise ValueError("Unrecognized token in managed-casks.txt")
    return tokens


def target(artifact, app_dir):
    return Path(artifact.get("target") or app_dir / Path(artifact["app"][0]).name)


def _artifacts(items, path, prefix, identity):
    """Accept one app, its own quit actions, helper links and inert zap metadata."""
    if not isinstance(items, list) or sum("app" in item for item in items) != 1:
        raise ValueError("Expected exactly one app in the cask and its receipt")
    for item in items:
        if set(item) == {"zap"}:
            continue  # We never pass --zap.
        if set(item) == {"uninstall"}:
            for step in item["uninstall"]:
                if set(step) != {"quit"}:
                    raise ValueError("Uninstall hooks require the native updater")
                ids = step["quit"]
                ids = [ids] if isinstance(ids, str) else ids
                if not isinstance(ids, list) or not set(ids) <= {identity, identity + ".helper"}:
                    raise ValueError("Cask may quit an unrelated app")
            continue
        if set(item) - {"target"} == {"app"}:
            if item["app"] != [path.name] or target(item, path.parent) != path:
                raise ValueError("Renamed or redirected app")
            continue
        if set(item) - {"target"} == {"binary"}:
            source, *options = item["binary"]
            if options and (len(options) != 1 or set(options[0]) != {"target"}):
                raise ValueError("Unexpected helper options")
            name = options[0]["target"] if options else Path(source).name
            if (not TOKEN.fullmatch(name) or path / "Contents" not in Path(source).parents
                    or ".." in Path(source).parts
                    or path / "Contents" not in Path(source).resolve().parents):
                raise ValueError("Unexpected helper binary")
            link = prefix / "bin" / name
            if Path(item.get("target", link)) != link:
                raise ValueError("Unexpected helper location")
            if os.path.lexists(link) and (not link.is_symlink() or not link.is_file()
                                            or link.resolve() != Path(source).resolve()):
                raise ValueError("Another tool owns the helper link")
            continue
        raise ValueError("Additional installer actions require manual review")


def _check_receipt(receipt, version, path, room, identity):
    if not room.is_absolute() or receipt.resolve() != receipt:
        raise ValueError("Unexpected receipt path")
    tab = json.loads(receipt.read_text())
    if (tab["source"]["tap"] != "homebrew/cask" or tab["source"]["version"] != version
            or tab.get("uninstall_flight_blocks") is not False or tab.get("installed_as_dependency")
            or tab.get("installed_on_request") is not True):
        raise ValueError("Unexpected receipt or uninstall hooks")
    _artifacts(tab["uninstall_artifacts"], path, room.parent, identity)


def plan(app, cask, root, room, newer, capture):
    """Check both the installed receipt and the incoming cask before opting in."""
    token = app["updater"]
    name, identity, _ = PROFILES[token]
    path = root / (name + ".app")
    row = dict(source="managed-cask", name=name, installed=app["version"], latest="unknown",
               update_available=False, status="action_required")
    try:
        if (app["source"] != "homebrew" or app["bundle_id"] != identity or app.get("app_store")
                or app.get("duplicate_paths") or Path(app["path"]) != path or path.resolve() != path
                or cask["tap"] != "homebrew/cask" or cask["full_token"] != token
                or cask["token"] != token or not cask.get("installed")):
            raise ValueError("Cannot verify the sole owner and path")
        if cask.get("pinned") or cask.get("pinned_version"):
            return dict(row, status="pinned", reason="Pinned in Homebrew")
        if (cask.get("disabled") or cask.get("deprecated")
                or not re.fullmatch(r"[0-9a-fA-F]{64}", str(cask.get("sha256", "")))):
            raise ValueError("Disabled, deprecated or unverified cask")
        receipt = room / token / ".metadata/INSTALL_RECEIPT.json"
        _check_receipt(receipt, cask["installed"], path, room, identity)
        _artifacts(cask["artifacts"], path, room.parent, identity)
        latest = cask["version"].split(",")[0]
        if token == "utm":
            latest = re.sub(r"-\d+$", "", latest)
        if not all(re.fullmatch(r"\d+(?:\.\d+)*", v) for v in (latest, app["version"])):
            raise ValueError("Unrecognized stable release version")
        row.update(latest=latest, sha256=cask["sha256"], release=cask["version"])
        available = newer(latest, app["version"])
        if available:
            # Our normal brew environment excludes self-updaters. Expand the
            # read-only query, then require an exact match for this one token.
            pending = json.loads(capture(["brew", "outdated", "--cask", "--greedy-auto-updates",
                                          "--json=v2"]))["casks"]
            releases = [x for x in pending if x["name"] == token]
            if (len(releases) != 1 or releases[0]["current_version"] != cask["version"]
                    or releases[0].get("pinned") or releases[0].get("pinned_version")):
                raise ValueError("Homebrew cannot confirm the upgrade")
        row.update(status="available" if available else "current", update_available=available)
    except (OSError, KeyError, TypeError, AttributeError, ValueError, IndexError, RuntimeError) as exc:
        row.update(reason=str(exc), review_required=True)
    return row


def _file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _path_stamp(item, *, directory=False):
    if not item.is_absolute() or item.resolve(strict=True) != item:
        raise ValueError("Unexpected path during Homebrew verification")
    info = item.lstat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & stat.S_IWOTH:
        raise ValueError("Unexpected Homebrew file type, owner or permissions")
    if info.st_mode & stat.S_IWGRP and grp.getgrgid(info.st_gid).gr_name not in ("admin", "wheel", "root"):
        raise ValueError("Unexpected writable group on Homebrew path")
    if directory:
        # Ignore unrelated changes to other apps and cached downloads.
        return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)
    return _file_stamp(info)


def _installation_stamp(path, receipt):
    """Detect local changes during preflight. Homebrew owns the subsequent move."""
    plist = path / "Contents/Info.plist"
    directories = (path.parent, path, plist.parent, receipt.parents[2], receipt.parents[1], receipt.parent)
    return (tuple(_path_stamp(p, directory=True) for p in directories),
            _file_stamp(path.lstat()), _path_stamp(plist), _path_stamp(receipt))


def _download_stamp(archive):
    return (_path_stamp(archive.parent.parent, directory=True),
            _path_stamp(archive.parent, directory=True), _path_stamp(archive))


def _fetch_release(cask, sha256, capture):
    """Check the actual download against the digest selected by the inventory."""
    capture(["brew", "fetch", "--cask", cask], timeout=900)
    cache = Path(capture(["brew", "--cache"]).strip())
    archive = Path(capture(["brew", "--cache", "--cask", cask]).strip())
    if not cache.is_absolute() or archive.parent != cache / "downloads" or archive.resolve(strict=True) != archive:
        raise ValueError("Unexpected Homebrew download path")
    stamp = _download_stamp(archive)
    digest = hashlib.sha256()
    with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _file_stamp(opened) != stamp[-1]:
            raise ValueError("Homebrew download changed before verification")
        while block := stream.read(1024 * 1024):
            digest.update(block)
        if _file_stamp(os.fstat(stream.fileno())) != stamp[-1]:
            raise ValueError("Homebrew download changed during verification")
    if digest.hexdigest() != sha256.lower():
        raise ValueError("Homebrew download checksum differs from the selected release")
    return archive, stamp


def _preflight(app, discover, capture, verify, receipt, initial, archive=None):
    expected = app["managed_cask"]
    path = Path(app["path"])
    token = app["updater"]
    _, identity, team = PROFILES[token]
    fresh, = [a for a in discover(include_formulae=False)["apps"] if a["path"] == app["path"]]
    if (fresh.get("managed_cask", {}).get("status") == "current"
            and fresh["updater"] == token and fresh["bundle_id"] == identity):
        return dict(fresh["managed_cask"])
    if fresh.get("managed_cask") != expected or fresh["updater"] != token:
        raise ValueError("App, release or ownership changed during the run")
    if archive is not None:
        selected = Path(capture(["brew", "--cache", "--cask", "homebrew/cask/" + token]).strip())
        if selected != archive:
            return dict(expected, status="deferred", reason="Homebrew download changed · retry after rescan")
    before = verify(path, identity, team)
    if before["version"] != expected["installed"] or before.get("app_store"):
        raise ValueError("Installed app changed during the run")
    processes = capture(["/bin/ps", "-axo", "comm="])
    if not processes.strip():
        raise ValueError("Could not check running apps")
    if any(str(path) + "/" in line for line in processes.splitlines()):
        return dict(expected, status="deferred", reason="App is open · retry when closed")
    if _installation_stamp(path, receipt) != initial:
        return dict(expected, status="deferred", reason="App or receipt changed · retry after rescan")
    return None


def apply(app, discover, capture, execute, verify, verbose):
    expected = app["managed_cask"]
    if not expected["update_available"]:
        return dict(expected)
    name = app["name"]
    path = Path(app["path"])
    token = app["updater"]
    _, identity, team = PROFILES[token]
    try:
        room = Path(capture(["brew", "--caskroom"]).strip())
        receipt = room / token / ".metadata/INSTALL_RECEIPT.json"
        initial = _installation_stamp(path, receipt)
        cask = "homebrew/cask/" + token
        stop = _preflight(app, discover, capture, verify, receipt, initial)
        if stop:
            return stop
        archive, downloaded = _fetch_release(cask, expected["sha256"], capture)
        # A download may take minutes. Recheck ownership, pins and running apps.
        stop = _preflight(app, discover, capture, verify, receipt, initial, archive)
        if stop:
            return stop
        try:
            final_download = _download_stamp(archive)
        except FileNotFoundError:
            final_download = None
        if final_download != downloaded:
            return dict(expected, status="deferred", reason="Homebrew download changed · retry after rescan")
        code = execute(["brew", "upgrade", "--cask", "--no-ask", "--require-sha", "--no-quit", cask],
                       "Updating " + name, verbose=verbose)
        if code:
            raise RuntimeError(f"Homebrew upgrade exited {code}")
        installed = _installation_stamp(path, receipt)
        _check_receipt(receipt, expected["release"], path, room, identity)
        after = verify(path, identity, team)
        if _installation_stamp(path, receipt) != installed:
            raise RuntimeError("App or receipt changed during final verification")
        if after["version"] != expected["latest"] or after.get("app_store"):
            raise RuntimeError("Could not verify installed release")
        return dict(expected, status="updated", update_available=False, version=after["version"],
                    reason=f'{expected["installed"]} → {after["version"]}')
    except Exception as exc:
        return {"name": name, "status": "failed", "reason": str(exc)}
