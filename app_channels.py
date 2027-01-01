"""Opt-in, single-app Homebrew upgrades and native update channel hints."""

import grp
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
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
    if app.get("ownership_conflict"):
        return app["ownership_conflict"]
    if "catalog_sha256" in app:
        return "Homebrew · eligible for registration"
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
    actions = {"app": path.name, "quit": [], "helpers": {}}
    for item in items:
        if set(item) == {"zap"}:
            continue  # We never pass --zap.
        if set(item) == {"uninstall"}:
            for step in item["uninstall"]:
                if set(step) != {"quit"}:
                    raise ValueError("Uninstall hooks require the native updater")
                ids = step["quit"]
                ids = [ids] if isinstance(ids, str) else ids
                if not isinstance(ids, list) or not ids or not set(ids) <= {identity, identity + ".helper"}:
                    raise ValueError("Cask may quit an unrelated app")
                actions["quit"].extend(ids)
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
            if name in actions["helpers"] or Path(item.get("target", link)) != link:
                raise ValueError("Unexpected helper location")
            if os.path.lexists(link) and (not link.is_symlink() or not link.is_file()
                                            or link.resolve() != Path(source).resolve()):
                raise ValueError("Another tool owns the helper link")
            actions["helpers"][name] = source
            continue
        raise ValueError("Additional installer actions require manual review")
    actions["quit"].sort()
    return actions


def _catalog_tokens(home):
    """Only use the local name index for hints. Never install from this file."""
    cache = Path(os.environ.get("HOMEBREW_CACHE") or home / "Library/Caches/Homebrew")
    path = cache / "api/cask_names.txt"
    try:
        if path.is_absolute() and path.is_file() and not path.is_symlink() and path.stat().st_size <= 2_000_000:
            return set(path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeError):
        pass
    return set()


def verify_candidate(app, cask, root, capture, *, known=False):
    """Require an exact signed bundle and a plain official single-app cask."""
    path, token, identity = Path(app["path"]), app["updater"], app["bundle_id"]
    version = cask["version"].split(",")[0]
    if (path.parent != root or path.resolve() != path or not path.is_dir()
            or app.get("app_store") or app.get("duplicate_paths") or app.get("update_feed")
            or any((path / "Contents/Frameworks" / fw).exists() for fw in ("Sparkle.framework", "Squirrel.framework"))
            or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)+", identity)
            or cask["tap"] != "homebrew/cask" or cask["full_token"] != token or cask["token"] != token
            or any(cask.get(key) for key in ("installed", "pinned", "pinned_version", "disabled", "deprecated",
                                              "auto_updates", "ruby_source_required", "conflicts_with"))
            or set(cask.get("depends_on") or {}) - {"macos", "arch"}
            or not re.fullmatch(r"[a-fA-F0-9]{64}", cask["sha256"])
            or app.get("catalog_sha256", cask["sha256"]) != cask["sha256"]
            or version != app["version"] or not re.fullmatch(r"\d+(?:\.\d+)*", version)):
        raise ValueError("Cannot verify the installed app and Homebrew release")
    artifacts = cask["artifacts"]
    if any(set(a) - {"app", "target", "uninstall", "zap"} for a in artifacts):
        raise ValueError("Additional installer actions require review")
    if not any(a.get("target") == str(path) and "app" in a for a in artifacts):
        raise ValueError("Homebrew did not confirm the exact install path")
    _artifacts(artifacts, path, root, identity)
    requirement = 'anchor apple generic and identifier "' + identity + '"'
    if token in PROFILES:
        name, expected, team = PROFILES[token]
        if identity != expected or path.name != name + ".app":
            raise ValueError("Unexpected app identity")
        requirement += ' and certificate leaf[subject.OU] = "' + team + '"'
    elif not known and not any(step["quit"] in (identity, [identity])
                               for a in artifacts for step in a.get("uninstall", [])):
        raise ValueError("Homebrew does not confirm the bundle identifier")
    capture(["codesign", "--verify", "--deep", "--strict", "-R", "=" + requirement, str(path)])
    capture(["spctl", "--assess", "--type", "execute", str(path)])


def identify_manual(apps, root, home, blocked, capture):
    """An optional catalog miss leaves the app with its vendor."""
    tokens = _catalog_tokens(home)
    profiles = {identity: token for token, (_, identity, _) in PROFILES.items()}
    hints = {}
    for app in apps:
        identity, path = app["bundle_id"], Path(app["path"])
        if (app["source"] != "vendor" or path.parent != root or not isinstance(identity, str)
                or not identity or identity in NATIVE or identity.startswith("local.")
                or app.get("update_feed") or app.get("duplicate_paths")):
            continue
        name = path.stem.lower()
        matches = {profiles[identity]} if identity in profiles else (
            {name.replace(" ", "-"), name.replace(" ", "")} & tokens)
        if len(matches) == 1:
            token = matches.pop()
            if TOKEN.fullmatch(token) and token not in blocked:
                hints.setdefault(token, []).append(app)
    unique = {key: rows[0] for key, rows in hints.items() if len(rows) == 1}
    if not unique:
        return
    # One metadata query, independent of how many manual apps are present.
    args = ["homebrew/cask/" + key for key in sorted(unique)]
    try:
        casks = json.loads(capture(["brew", "info", "--cask", "--json=v2", *args], timeout=20))["casks"]
        if not isinstance(casks, list) or any(not isinstance(c, dict) for c in casks):
            return
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired):
        return
    for token, app in unique.items():
        try:
            cask, = [c for c in casks if c.get("token") == token]
            verify_candidate(dict(app, updater=token), cask, root, capture)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, IndexError,
                subprocess.TimeoutExpired):
            continue
        app.update(source="homebrew-candidate", updater=token, catalog_sha256=cask["sha256"])


def _check_receipt(receipt, version, path, room, identity):
    if not room.is_absolute() or receipt.resolve() != receipt:
        raise ValueError("Unexpected receipt path")
    stamp = _path_stamp(receipt)
    with _open_checked(receipt, stamp) as stream:
        tab = json.load(stream)
        if _file_stamp(os.fstat(stream.fileno())) != stamp or _path_stamp(receipt) != stamp:
            raise ValueError("Homebrew receipt changed while reading")
    if (tab["source"]["tap"] != "homebrew/cask" or tab["source"]["version"] != version
            or tab.get("uninstall_flight_blocks") is not False or tab.get("installed_as_dependency")
            or tab.get("installed_on_request") is not True):
        raise ValueError("Unexpected receipt or uninstall hooks")
    actions = _artifacts(tab["uninstall_artifacts"], path, room.parent, identity)
    if any(not (room.parent / "bin" / name).is_symlink() for name in actions["helpers"]):
        raise ValueError("Missing Homebrew helper link")
    return actions


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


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
        if (cask.get("ruby_source_required") or cask.get("container")
                or set(cask.get("depends_on") or {}) - {"macos", "arch"}):
            raise ValueError("Additional Homebrew installation steps require review")
        previous = _check_receipt(receipt, cask["installed"], path, room, identity)
        incoming = _artifacts(cask["artifacts"], path, room.parent, identity)
        latest = cask["version"].split(",")[0]
        if token == "utm":
            latest = re.sub(r"-\d+$", "", latest)
        if not all(re.fullmatch(r"\d+(?:\.\d+)*", v) for v in (latest, app["version"])):
            raise ValueError("Unrecognized stable release version")
        row.update(latest=latest, sha256=cask["sha256"], release=cask["version"],
                   actions_sha256=_digest(incoming),
                   metadata_sha256=_digest([previous, cask.get("url"), cask.get("depends_on")]),
                   helpers=sorted(previous["helpers"].keys() | incoming["helpers"].keys()))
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


def _check_acl(listing):
    if re.search(r"^\s*\d+:.*\ballow\b.*\b(?:write|append|add_file|add_subdirectory|delete|"
                 r"delete_child|writeattr|writeextattr|writesecurity|chown)\b", listing, re.MULTILINE):
        raise ValueError("Unexpected writable ACL on Homebrew path")


def _tree_stamp(*files, extra_dirs=()):
    """Check all containing directories, including the cache and Homebrew prefix."""
    parents = {item.parent for item in files} | set(extra_dirs)
    directories = sorted(parents | {p for item in parents for p in item.parents})
    stamps = []
    for directory in directories:
        info = directory.lstat()
        # System scratch roots can contain private per-user directories.
        if (directory not in parents and info.st_uid == 0
                and stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX):
            continue
        stamps.append(_path_stamp(directory, directory=True))
    if sys.platform == "darwin":
        listing = subprocess.run(["/bin/ls", "-lde", *directories, *files], check=True,
                                 capture_output=True, text=True, env={"LC_ALL": "C"}, timeout=15)
        _check_acl(listing.stdout)
    return tuple(stamps)


def _installation_stamp(path, receipt, helpers=()):
    """Detect local changes during preflight. Homebrew owns the subsequent move."""
    plist = path / "Contents/Info.plist"
    links = []
    targets = []
    bin_dir = receipt.parents[3] / "bin"
    for name in helpers:
        link = bin_dir / name
        if not os.path.lexists(link):
            links.append(None)
            continue
        info = link.lstat()
        target = link.resolve(strict=True)
        if (not stat.S_ISLNK(info.st_mode) or info.st_uid not in (0, os.getuid())
                or path / "Contents" not in target.parents):
            raise ValueError("Unexpected Homebrew helper link")
        links.append((_file_stamp(info), _path_stamp(target)))
        targets.extend((link, target))
    tree = _tree_stamp(plist, receipt, *targets, extra_dirs=(bin_dir,) if helpers else ())
    return (tree, tuple(links),
            _file_stamp(path.lstat()), _path_stamp(plist), _path_stamp(receipt))


def _download_stamp(archive):
    stamp = _path_stamp(archive)
    return (_tree_stamp(archive), stamp)


@contextmanager
def _open_checked(path, stamp):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or _file_stamp(opened) != stamp:
            raise ValueError("Unexpected or changed Homebrew file")
        yield stream


def _fetch_release(cask, sha256, capture, staging):
    """Check the actual download against the digest selected by the inventory."""
    capture(["brew", "fetch", "--cask", cask], timeout=900)
    cache = Path(capture(["brew", "--cache"]).strip())
    archive = Path(capture(["brew", "--cache", "--cask", cask]).strip())
    if not cache.is_absolute() or archive.parent != cache / "downloads" or archive.resolve(strict=True) != archive:
        raise ValueError("Unexpected Homebrew download path")
    stamp = _download_stamp(archive)
    digest = hashlib.sha256()
    # Mounting even a read-only DMG can update the image's extended attributes.
    # Inspect a private copy of exactly the bytes hashed, never the cached path.
    snapshot = staging / archive.name
    with _open_checked(archive, stamp[-1]) as stream, snapshot.open("xb") as copy:
        while block := stream.read(1024 * 1024):
            digest.update(block)
            copy.write(block)
        if _file_stamp(os.fstat(stream.fileno())) != stamp[-1]:
            raise ValueError("Homebrew download changed during verification")
    if digest.hexdigest() != sha256.lower():
        raise ValueError("Homebrew download checksum differs from the selected release")
    if _download_stamp(archive) != stamp:
        raise ValueError("Homebrew download changed during verification")
    return archive, stamp, snapshot


def _signed_build(bundle):
    """Read the native code directory hash of an already verified app."""
    result = subprocess.run(["/usr/bin/codesign", "--display", "--verbose=3", bundle],
                            capture_output=True, text=True, timeout=30, check=True)
    matches = re.findall(r"^CDHash=([0-9a-f]{40})$", result.stderr, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError("Could not identify the signed build")
    return matches[0]


def _verify_payload(archive, token, version, capture, verify):
    """Inspect the selected bundle privately without launching it."""
    name, identity, team = PROFILES[token]

    def inspect(root):
        bundle = root / (name + ".app")
        if not bundle.is_dir() or bundle.resolve(strict=True) != bundle:
            raise ValueError("Missing or redirected app in Homebrew download")
        info = verify(bundle, identity, team)
        if info["version"] != version or info.get("app_store"):
            raise ValueError("Unexpected app version or owner in Homebrew download")
        return _signed_build(bundle)

    if archive.suffix.lower() == ".zip":
        with tempfile.TemporaryDirectory(prefix="update-apps-") as temp:
            root = Path(temp).resolve()
            capture(["/usr/bin/ditto", "-x", "-k", str(archive), str(root)], timeout=600)
            return inspect(root)
    if archive.suffix.lower() != ".dmg":
        raise ValueError("Unrecognized Homebrew archive format")
    # Never recursively delete a mount point, even if detach fails.
    mount = Path(tempfile.mkdtemp(prefix="update-apps-")).resolve()
    try:
        capture(["/usr/bin/hdiutil", "attach", "-readonly", "-nobrowse", "-noautoopen",
                 "-mountpoint", str(mount), str(archive)], timeout=300)
        try:
            return inspect(mount)
        finally:
            capture(["/usr/bin/hdiutil", "detach", str(mount)])
    finally:
        if mount.exists() and not mount.is_mount():
            mount.rmdir()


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
        if Path(capture(["brew", "--caskroom"]).strip()) != receipt.parents[2]:
            raise ValueError("Homebrew installation location changed")
        cache = Path(capture(["brew", "--cache"]).strip())
        selected = Path(capture(["brew", "--cache", "--cask", "homebrew/cask/" + token]).strip())
        if selected != archive or archive.parent != cache / "downloads":
            return dict(expected, status="deferred", reason="Homebrew download changed · retry after rescan")
    before = verify(path, identity, team)
    if before["version"] != expected["installed"] or before.get("app_store"):
        raise ValueError("Installed app changed during the run")
    processes = capture(["/bin/ps", "-axo", "comm="])
    if not processes.strip():
        raise ValueError("Could not check running apps")
    if any(str(path) + "/" in line for line in processes.splitlines()):
        return dict(expected, status="deferred", reason="App is open · retry when closed")
    if _installation_stamp(path, receipt, expected["helpers"]) != initial:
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
        initial = _installation_stamp(path, receipt, expected["helpers"])
        cask = "homebrew/cask/" + token
        stop = _preflight(app, discover, capture, verify, receipt, initial)
        if stop:
            return stop
        with tempfile.TemporaryDirectory(prefix="update-apps-") as staging:
            archive, downloaded, snapshot = _fetch_release(cask, expected["sha256"], capture, Path(staging))
            build = _verify_payload(snapshot, token, expected["latest"], capture, verify)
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
        installed = _installation_stamp(path, receipt, expected["helpers"])
        actions = _check_receipt(receipt, expected["release"], path, room, identity)
        if _digest(actions) != expected["actions_sha256"]:
            raise RuntimeError("Homebrew receipt actions changed during installation")
        after = verify(path, identity, team)
        if _signed_build(path) != build:
            raise RuntimeError("Installed signed build differs from the verified download")
        if _installation_stamp(path, receipt, expected["helpers"]) != installed:
            raise RuntimeError("App or receipt changed during final verification")
        if after["version"] != expected["latest"] or after.get("app_store"):
            raise RuntimeError("Could not verify installed release")
        return dict(expected, status="updated", update_available=False, version=after["version"],
                    reason=f'{expected["installed"]} → {after["version"]}')
    except Exception as exc:
        return {"name": name, "status": "failed", "reason": str(exc)}
