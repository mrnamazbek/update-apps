"""Source-aware updates for user-installed agent skills; no skill code is run."""

import configparser
import contextlib
import hashlib
import http.client
import fcntl
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import skill_merge
import skill_sources


ROOTS = (
    ".codex/skills", ".claude/skills", ".agents/skills", ".cursor/skills",
    ".copilot/skills", ".gemini/skills", ".gemini/config/skills",
    ".gemini/antigravity/skills", ".gemini/antigravity-ide/skills",
    ".gemini/antigravity-cli/skills", ".antigravity/skills",
    ".config/opencode/skills", ".codeium/skills", ".codeium/windsurf/skills",
)
CATALOG = "sickn33/antigravity-awesome-skills"  # Identifier in existing historical caches.
CATALOG_UPSTREAM = "sickn33/agentic-awesome-skills"


def run(command, timeout=180, *, verbose=False, capture_stdout=False, extra_env=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if extra_env:
        env.update(extra_env)
    if verbose:
        print("Skills: " + " ".join(map(str, command)), file=sys.stderr, flush=True)
    # gstack writes the affected hosts to stdout and only a pointer to stderr.
    status_check = Path(command[0]).name == "setup" and command[1:] == ["--status"]
    stream = verbose and not status_check
    result = subprocess.run(list(map(str, command)), text=True, env=env,
                            stdout=sys.stderr if stream and not capture_stdout else subprocess.PIPE,
                            stderr=None if stream else subprocess.PIPE, timeout=timeout)
    if verbose and status_check:
        print((result.stdout or "") + (result.stderr or ""), end="", file=sys.stderr)
    if result.returncode:
        detail = result.stderr or result.stdout or f"exit {result.returncode}"
        if status_check and "broken section links" in detail:
            labels = {"agy": "Antigravity CLI", "codex": "Codex", "copilot": "Copilot", "claude": "Claude"}
            matches = re.findall(r"^\s*([\w-]+) [^\n]*section links: (\d+) of \d+ broken", result.stdout or "", re.M)
            hosts = ", ".join(f"{labels.get(host, host)} ({count})" for host, count in matches)
            where = f" in {hosts}" if hosts else ""
            raise RuntimeError(f"Broken instruction links{where}. Run {shlex.quote(str(command[0]))} --status")
        raise RuntimeError("Skill command failed: " + detail.strip()[-1200:])
    return result.stdout or ""


def _read_metadata(request, limit):
    # Retry an interrupted GET from byte zero. Keep TLS and HTTP errors intact.
    interrupted = (http.client.IncompleteRead, TimeoutError, socket.timeout)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read(limit + 1)
        except (*interrupted, urllib.error.URLError) as error:
            cause = getattr(error, "reason", error)
            if attempt or not isinstance(cause, interrupted):
                raise


def read_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "mac-update-apps"})
    limit = 4 * 1024 * 1024
    try:
        data = _read_metadata(request, limit)
    except urllib.error.HTTPError as error:
        endpoint = urllib.parse.urlsplit(url)
        if (endpoint.scheme != "https" or endpoint.netloc != "api.github.com"
                or not endpoint.path.startswith("/repos/") or error.code != 403
                or error.headers.get("X-RateLimit-Remaining") != "0"):
            raise
        gh = shutil.which("gh")
        if not gh:
            raise
        route = urllib.parse.urlunsplit(("", "", endpoint.path[1:], endpoint.query, ""))
        try:
            data = run([gh, "api", "--hostname", "github.com", "--method", "GET", route], timeout=30).encode("utf-8")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            raise error from None
    if len(data) > limit:
        raise RuntimeError("Skill source metadata exceeds its size limit")
    return json.loads(data)


def catalog_release():
    api = "https://api.github.com/repos/" + CATALOG_UPSTREAM
    release = read_json(api + "/releases/latest")
    tag = release.get("tag_name") if isinstance(release, dict) else None
    if (not isinstance(tag, str) or not re.fullmatch(r"v\d+\.\d+\.\d+", tag)
            or release.get("draft") is not False or release.get("prerelease") is not False):
        raise RuntimeError("Could not verify a stable catalog release tag")
    commit = read_json(api + "/commits/" + tag)
    revision = commit.get("sha") if isinstance(commit, dict) else None
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise RuntimeError("Could not verify the catalog release commit")
    return tag[1:], revision


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".skills-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w") as output:
            json.dump(value, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def skill_recovery_file(home):
    return Path(home) / ".local/state/update-apps/skill-recovery.json"


def _read_recovery_records(recovery_path):
    if not recovery_path.is_file() or recovery_path.is_symlink():
        return {}
    try:
        data = json.loads(recovery_path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _clear_skill_recovery(recovery_path, key):
    records = _read_recovery_records(recovery_path)
    if key not in records:
        return
    records.pop(key, None)
    if records:
        atomic_json(recovery_path, records)
    else:
        recovery_path.unlink(missing_ok=True)


def _is_within_home(path, home_resolved):
    resolved = path.resolve()
    return resolved == home_resolved or home_resolved in resolved.parents


def save_custom_receipt(home, receipts, target, local, upstream, revision):
    # A legacy receipt may name a logical IDE root. Recovery uses its physical path.
    keys = {str(target)}
    for key in receipts:
        alias = Path(key)
        if alias.name == target.name and alias.parent.resolve() == target.parent:
            keys.add(key)
    row = {"local_digest": local, "upstream_digest": upstream, "revision": revision}
    changes = {key: row for key in keys if receipts.get(key) != row}
    if changes:
        path = home / ".local/state/update-apps/skills-customized.json"
        if path.is_symlink() or not _is_within_home(path, home.resolve()):
            raise ValueError("Unsafe custom skill receipt file")
        if (json.loads(path.read_text()) if path.exists() else {}) != receipts:
            raise ValueError("Custom skill receipts changed during update")
        atomic_json(path, {**receipts, **changes})
        receipts.update(changes)


def recover_skills(home):
    home = Path(home)
    recovery_path = skill_recovery_file(home)
    if not recovery_path.exists() and not recovery_path.is_symlink():
        return {}
    if recovery_path.is_symlink():
        return {"*": "Skill recovery file is a symlink; inspect manually"}
    try:
        records = json.loads(recovery_path.read_text())
    except (OSError, ValueError):
        return {"*": "Malformed skill recovery journal; inspect manually"}
    if not isinstance(records, dict):
        return {"*": "Malformed skill recovery journal; inspect manually"}
    state_file = home / ".local/state/update-apps/skills-state.json"
    try:
        state = json.loads(state_file.read_text()) if state_file.is_file() else {}
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    issues, remaining, state_changed = {}, {}, False
    home_resolved = home.resolve()
    required = ("name", "target", "backup", "stage", "expected_digest", "wanted_digest")
    for key, record in records.items():
        if (
            not isinstance(record, dict)
            or any(not isinstance(record.get(field), str) or not record.get(field) for field in required)
            or key != record["target"]
            or ("upstream_digest" in record and not re.fullmatch(r"[0-9a-f]{64}", str(record["upstream_digest"])))
            or ("catalog_revision" in record and ("upstream_digest" not in record
                or not re.fullmatch(r"[0-9a-f]{40}", str(record["catalog_revision"]))))
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", record["name"])
            or record["name"].startswith(".")
        ):
            issues[key] = "Unsafe or malformed skill recovery record; surviving copies preserved"
            remaining[key] = record
            continue
        target = Path(record["target"])
        backup = Path(record["backup"])
        stage = Path(record["stage"])
        if (
            not target.is_absolute()
            or not backup.is_absolute()
            or not stage.is_absolute()
            or ".." in target.parts
            or ".." in backup.parts
            or ".." in stage.parts
            or target.is_symlink()
            or backup.is_symlink()
            or stage.is_symlink()
            or target.parent.is_symlink()
            or backup.parent.is_symlink()
            or target.name != record["name"]
            or backup.name != record["name"]
            or target == backup
            or stage.parent != target.parent
            or not stage.name.startswith(".update-apps-")
            or not _is_within_home(target, home_resolved)
            or not _is_within_home(backup, home_resolved)
        ):
            issues[key] = "Unsafe or malformed skill recovery record; surviving copies preserved"
            remaining[key] = record
            continue
        target_digest = digest_tree(target)
        backup_digest = digest_tree(backup)
        if target_digest is not None and not backup.exists() and not backup.is_symlink():
            shutil.rmtree(stage, ignore_errors=True)
            if target_digest == record["wanted_digest"]:
                state[key] = record.get("upstream_digest", record["wanted_digest"])
                state_changed = True
        elif not target.exists() and not target.is_symlink() and backup_digest is not None:
            if backup_digest != record["expected_digest"]:
                issues[key] = "Recovery backup does not match expected skill content; preserved"
                remaining[key] = record
                continue
            backup.rename(target)
            shutil.rmtree(stage, ignore_errors=True)
            with contextlib.suppress(OSError):
                backup.parent.rmdir()
                backup.parent.parent.rmdir()
        elif target_digest is not None and backup_digest is not None:
            shutil.rmtree(stage, ignore_errors=True)
            if target_digest == record["wanted_digest"] and backup_digest == record["expected_digest"]:
                state[key] = record.get("upstream_digest", record["wanted_digest"])
                state_changed = True
            else:
                issues[key] = "Conflicting skill directory found during recovery; both target and backup preserved"
                remaining[key] = record
        elif target.exists() or target.is_symlink() or backup.exists() or backup.is_symlink():
            issues[key] = "Conflicting skill entry found during recovery; surviving copies preserved"
            remaining[key] = record
        else:
            staged_skill = stage / target.name
            if staged_skill.exists() or staged_skill.is_symlink():
                issues[key] = f"Interrupted skill replacement is missing target and backup; staged copy preserved at {staged_skill}"
                remaining[key] = record
            else:
                shutil.rmtree(stage, ignore_errors=True)
                issues[key] = "Interrupted skill replacement is missing both target and backup"
        if ("catalog_revision" in record and key not in remaining
                and target_digest == record["wanted_digest"]):
            receipts_path = state_file.with_name("skills-customized.json")
            if receipts_path.is_symlink():
                raise ValueError("Unsafe custom skill receipt file")
            receipts = json.loads(receipts_path.read_text()) if receipts_path.exists() else {}
            save_custom_receipt(home, receipts, target, target_digest, record["upstream_digest"],
                                record["catalog_revision"])
    if state_changed:
        atomic_json(state_file, state)
    if remaining:
        atomic_json(recovery_path, remaining)
    else:
        recovery_path.unlink(missing_ok=True)
    return issues


def digest_tree(path):
    """Hash source content and executable bits, without following symlinks."""
    if not path.is_dir() or path.is_symlink():
        return None
    digest = hashlib.sha256()

    def visit(directory, prefix):
        # Traverse in Path component order. Keep directory handles open so a
        # replaced link cannot redirect a later read to a different tree.
        with os.scandir(directory) as entries:
            ordered = sorted(entries, key=lambda item: item.name)
        for item in ordered:
            name = item.name
            if name in (".git", "__pycache__", ".DS_Store"):
                continue
            relative = prefix + name
            digest.update(relative.encode() + b"\0")
            if item.is_symlink():
                digest.update(b"link\0" + os.readlink(name, dir_fd=directory).encode())
            elif item.is_file(follow_symlinks=False):
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                try:
                    mode = os.fstat(fd).st_mode
                    if not stat.S_ISREG(mode):
                        raise RuntimeError("Unsupported file in skill: " + str(path / relative))
                    digest.update(b"file\0" + str(mode & 0o111).encode() + b"\0")
                    while chunk := os.read(fd, 128 * 1024):
                        digest.update(chunk)
                finally:
                    os.close(fd)
            elif item.is_dir(follow_symlinks=False):
                digest.update(b"dir\0")
                child = os.open(name, directory_flags, dir_fd=directory)
                try:
                    visit(child, relative + os.sep)
                finally:
                    os.close(child)
            else:
                raise RuntimeError("Unsupported file in skill: " + str(path / relative))

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = os.open(path, directory_flags)
    try:
        visit(root, "")
    finally:
        os.close(root)
    return digest.hexdigest()


def _retired_host(entry):
    # Native setup reconciles its registry during refresh. An IDE can vanish
    # between discovery and verification. A broken copy in a live root is drift.
    if not entry.get("root"):
        return False
    root = Path(entry["root"])
    if root != Path(entry["installation"]).parent:
        return False
    try:
        root.lstat()
    except FileNotFoundError:
        return not root.parent.is_symlink() and not root.parent.exists()
    return False


def registry(home):
    path = home / ".gstack/installs.tsv"
    if not path.is_file():
        return []
    entries = []
    for line in path.read_text().splitlines():
        fields = line.split("\t")
        if len(fields) >= 7 and fields[1] == "global":
            entries.append({"host": fields[0], "root": fields[3], "installation": fields[4],
                            "source": fields[5], "recorded_version": fields[6]})
    return [entry for entry in entries if not _retired_host(entry)]


def inventory(home=None):
    home = Path.home() if home is None else Path(home)
    roots, skills, broken = [], [], []
    installs = registry(home)
    gstack_roots = {str(Path(entry[key]).resolve()) for entry in installs for key in ("source", "installation")}
    for relative in ROOTS:
        root = home / relative
        if not root.is_dir():
            continue
        roots.append(str(root))
        manifest_entries = set()
        manifest_file = root / ".antigravity-install-manifest.json"
        if manifest_file.is_file():
            try:
                manifest_data = json.loads(manifest_file.read_text())
                if isinstance(manifest_data, dict):
                    manifest_entries = {
                        name for name in manifest_data.get("entries", ())
                        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", name) and not name.startswith(".")
                    }
            except (OSError, ValueError):
                pass
        for entry in sorted(root.iterdir()):
            if entry.name.startswith("."):
                continue
            skill_file = entry / "SKILL.md"
            if not skill_file.is_file():
                if entry.is_symlink() or skill_file.is_symlink():
                    broken.append({"path": str(entry), "reason": "Missing skill or symlink target"})
                continue
            resolved = entry.resolve()
            gstack = any(str(resolved) == source or str(resolved).startswith(source + os.sep)
                         for source in gstack_roots)
            gstack = gstack or ((entry.name.startswith("gstack-") or entry.name == "gstack") and any(str(root) == item["root"] for item in installs))
            if gstack:
                source = "gstack"
            elif not entry.is_symlink() and entry.name in manifest_entries:
                source = "antigravity-catalog"
            else:
                source = "untracked"
            skills.append({"name": entry.name, "path": str(entry), "resolved": str(resolved),
                           "root": str(root), "linked": entry.is_symlink(),
                           "source": source})
    return {"roots": roots, "skills": skills, "broken": broken, "gstack_installs": installs,
            "counts": {"entries": len(skills), "unique_directories": len({s["resolved"] for s in skills}),
                       "broken": len(broken), "roots": len(roots)}}


@contextlib.contextmanager
def catalog_cache_lock(home, *, exclusive):
    cache = home / "Library/Caches/update-apps/skills"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    if cache.is_symlink():
        raise RuntimeError("Skill source cache is a symlink; inspect manually")
    descriptor = os.open(cache / ".catalog.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as guard:
        # Cover reads after snapshot() returns, not just snapshot population.
        fcntl.flock(guard, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield cache


def catalog_manifests(roots):
    owned = {}
    for root in map(Path, roots):
        manifest = root / ".antigravity-install-manifest.json"
        if manifest.is_file():
            physical_root = root.resolve()
            if physical_root in owned:
                owned[physical_root][0].append(root)
            else:
                owned[physical_root] = ([root], json.loads(manifest.read_text()))
    return owned


def history_receipt(cache, until):
    return cache / ("history-" + hashlib.sha256(until.encode()).hexdigest() + ".json")


def cached_history_revision(path, until):
    if not path.is_file() or path.is_symlink():
        return ""
    receipt = json.loads(path.read_text())
    if not isinstance(receipt, dict) or receipt.get("until") != until or receipt.get("source") != CATALOG:
        return ""
    revision = receipt.get("revision")
    return revision if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision) else ""


def fetch_history_revision(cache, until):
    query = urllib.parse.urlencode({"until": until, "per_page": 1})
    history = read_json("https://api.github.com/repos/" + CATALOG_UPSTREAM + "/commits?" + query)
    if not isinstance(history, list) or len(history) != 1 or not isinstance(history[0], dict):
        return ""
    revision = history[0].get("sha")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return ""
    atomic_json(history_receipt(cache, until), {"source": CATALOG, "until": until, "revision": revision})
    return revision


def is_catalog_snapshot(path, revision):
    git = path / ".git"
    marker, checkout = path / ".complete", path / "skills"
    head, config = git / "HEAD", git / "config"
    if (any(item.is_symlink() for item in (path, git, marker, checkout, head, config))
            or not all(item.is_dir() for item in (path, git, checkout))
            or not all(item.is_file() for item in (marker, head, config))):
        return False
    settings = configparser.RawConfigParser()
    settings.read_string(config.read_text())
    origins = {"https://github.com/" + repo + ".git" for repo in (CATALOG, CATALOG_UPSTREAM)}
    return (head.read_text().strip() == revision and marker.stat().st_size == 0
            and settings.get('remote "origin"', "url", fallback="") in origins)


def keep_reviewed_skill_sources(home, owned, snapshots, keep, current):
    receipts_path = home / ".local/state/update-apps/skills-customized.json"
    if receipts_path.is_symlink():
        raise ValueError("Reviewed skill receipts are a symlink")
    receipts = json.loads(receipts_path.read_text()) if receipts_path.exists() else {}
    if not isinstance(receipts, dict):
        raise ValueError("Reviewed skill receipts must contain a JSON object")
    needed = set()
    for physical, (roots, manifest) in owned.items():
        if not isinstance(manifest.get("entries"), list):
            raise ValueError("Missing or invalid catalog entries")
        for name in manifest["entries"]:
            # Manifests can include children such as app-builder/templates.
            if not isinstance(name, str) or not all(
                    re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part) for part in name.split("/")):
                raise ValueError("Invalid catalog skill name")
            for root in (*roots, physical):
                key = str(root / name)
                if key not in receipts:
                    continue
                receipt = receipts[key]
                if not isinstance(receipt, dict) or not all(
                        isinstance(receipt.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", receipt[k])
                        for k in ("local_digest", "upstream_digest")):
                    raise ValueError("Invalid reviewed skill receipt for " + name)
                needed.add((name, receipt["upstream_digest"]))
    # Reuse an already-retained source first, and pin only one match otherwise.
    ordered = [current, *sorted(keep - {current}), *sorted(snapshots.keys() - keep)]
    for revision in ordered:
        if not needed:
            break
        if revision in snapshots:
            tree = snapshots[revision] / "skills"
            digests = {name: digest_tree(tree / name) for name in {name for name, _ in needed}}
            matched = {(name, upstream) for name, upstream in needed if digests[name] == upstream}
            if matched:
                keep.add(revision)
                needed -= matched
    if needed:
        raise ValueError("Could not verify all customized skill bases")


def keep_linked_skill_sources(home, snapshots, keep):
    # IDE aliases can point straight into a cache, even without a manifest.
    sources = {path.resolve(): revision for revision, path in snapshots.items()}
    for relative in ROOTS:
        root = home / relative
        if not root.is_dir():
            continue
        links = [root]
        for entry in root.iterdir():
            if entry.is_symlink():
                links.append(entry)
            if (entry / "SKILL.md").is_symlink():
                links.append(entry / "SKILL.md")
        for link in links:
            target = link.resolve()
            keep.update(sources[p] for p in (target, *target.parents) if p in sources)


def finish_catalog_prune(holding, keep):
    marker = holding / ".prune.json"
    if (holding.is_symlink() or not holding.is_dir() or holding.stat().st_uid != os.getuid()
            or marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 512):
        return ""
    record = json.loads(marker.read_text())
    if (not isinstance(record, dict) or set(record) != {"revision", "device", "inode"}
            or any(type(record[key]) is not int or record[key] < 0 for key in ("device", "inode"))):
        return ""
    revision = record.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision) or revision in keep:
        return ""
    child = holding / ("antigravity-" + revision)
    if set(holding.iterdir()) - {marker, child} or child.is_symlink():
        return ""
    present = child.exists()
    if present:
        identity = child.stat()
        if (not child.is_dir() or identity.st_uid != os.getuid()
                or record["device"] != identity.st_dev or record["inode"] != identity.st_ino):
            return ""
        shutil.rmtree(child)
    marker.unlink()
    holding.rmdir()
    return revision if present else ""


def _prune_catalog_snapshots(home, cache, current):
    outcome = {"removed": [], "errors": []}
    recovery = skill_recovery_file(home)
    if recovery.exists() or recovery.is_symlink():
        return {**outcome, "skipped": "A skill recovery journal is pending"}
    try:
        if not is_catalog_snapshot(cache / ("antigravity-" + current), current):
            return {**outcome, "skipped": "The current catalog snapshot is not cached and verified"}
        owned = catalog_manifests(home / relative for relative in ROOTS)
        if not owned:
            return {**outcome, "skipped": "No active catalog manifests found"}
        snapshots = {}
        identities = {}
        interrupted = []
        for path in sorted(cache.iterdir()):
            match = re.fullmatch(r"antigravity-([0-9a-f]{40})", path.name)
            if match and is_catalog_snapshot(path, match[1]):
                snapshots[match[1]] = path
                identities[match[1]] = path.lstat()
            elif re.fullmatch(r"\.prune-[a-z0-9_]{8}", path.name):
                interrupted.append(path)
        if current not in snapshots:
            return {**outcome, "skipped": "The current catalog snapshot changed during cleanup"}
        if snapshots.keys() == {current} and not interrupted:
            return outcome
        keep = {current}
        for roots, manifest in owned.values():
            until = manifest.get("updatedAt", "")
            if until == "":
                continue
            revision = ""
            if isinstance(until, str):
                receipt = history_receipt(cache, until)
                revision = cached_history_revision(receipt, until)
                if not revision and not receipt.exists() and not receipt.is_symlink():
                    revision = fetch_history_revision(cache, until)
            if not revision:
                return {**outcome, "skipped": "Historical catalog baseline unavailable for " + str(roots[0])}
            keep.add(revision)
        # History lookups may block. Revalidate before touching any cached data.
        if catalog_manifests(home / relative for relative in ROOTS) != owned:
            return {**outcome, "skipped": "Skill manifests changed during cleanup"}
        keep_reviewed_skill_sources(home, owned, snapshots, keep, current)
        keep_linked_skill_sources(home, snapshots, keep)
        if recovery.exists() or recovery.is_symlink():
            return {**outcome, "skipped": "A skill recovery journal is pending"}
        for revision, path in snapshots.items():
            if not os.path.samestat(identities[revision], path.lstat()) or not is_catalog_snapshot(path, revision):
                return {**outcome, "skipped": "A catalog snapshot changed during cleanup"}
    except (OSError, http.client.HTTPException, ValueError, RuntimeError,
            AttributeError, TypeError, configparser.Error) as error:
        return {**outcome, "skipped": "Could not verify snapshot retention: " + str(error)}
    for holding in interrupted:
        try:
            revision = finish_catalog_prune(holding, keep)
            if revision:
                outcome["removed"].append(revision)
        except (OSError, ValueError) as error:
            outcome["errors"].append(str(error))
    for revision, path in snapshots.items():
        if revision in keep:
            continue
        try:
            identity = identities[revision]
            if not os.path.samestat(identity, path.lstat()) or identity.st_uid != os.getuid():
                return {**outcome, "skipped": "Unexpected snapshot identity or owner"}
            holding = Path(tempfile.mkdtemp(prefix=".prune-", dir=str(cache)))
            atomic_json(holding / ".prune.json", {"revision": revision, "device": identity.st_dev, "inode": identity.st_ino})
            # Keep the marker outside the child while deleting its contents.
            path.rename(holding / path.name)
            if finish_catalog_prune(holding, keep) and revision not in outcome["removed"]:
                outcome["removed"].append(revision)
        except (OSError, ValueError) as error:
            outcome["errors"].append(str(error))
    return outcome


def prune_catalog_snapshots(home=None):
    """Prune stale source cache entries without checking or installing skills."""
    home = Path.home() if home is None else Path(home)
    with catalog_cache_lock(home, exclusive=True) as cache:
        _, current = catalog_release()
        return _prune_catalog_snapshots(home, cache, current)


def snapshot(home, revision, *, verbose=False):
    if not re.fullmatch(r"[0-9a-f]{40}|v\d+\.\d+\.\d+", revision):
        raise ValueError("Invalid skill source revision")
    cache = home / "Library/Caches/update-apps/skills"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Read-only checks also populate the cache. Coordinate them with updates.
    with (cache / (revision + ".lock")).open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        return _snapshot_locked(home, revision, verbose=verbose)


def _snapshot_locked(home, revision, *, verbose=False):
    cache = home / "Library/Caches/update-apps/skills"
    target = cache / ("antigravity-" + revision)
    if (target / "skills").is_dir() and (target / ".complete").is_file():
        return target
    temporary = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=str(cache)))
    try:
        root = temporary / "source"
        # Partial repositories omit promised objects. Fetch each snapshot from
        # upstream instead of cloning an incomplete cache or depending on it.
        root.mkdir()
        run(["git", "init", "-q", root], verbose=verbose)
        run(["git", "-C", root, "remote", "add", "origin", "https://github.com/" + CATALOG_UPSTREAM + ".git"], verbose=verbose)
        # Fetch only one commit and its skills, excluding history and bulky docs.
        run(["git", "-C", root, "fetch", "--depth=1", "--filter=blob:none", "origin", revision], timeout=900, verbose=verbose)
        run(["git", "-C", root, "sparse-checkout", "set", "--no-cone", "/skills/"], verbose=verbose)
        run(["git", "-C", root, "checkout", "--detach", "FETCH_HEAD"], timeout=900, verbose=verbose)
        if not (root / "skills").is_dir():
            raise RuntimeError("Skill source has no skills directory")
        for item in (root / "skills").rglob("*"):
            if item.is_symlink() and root.resolve() not in item.resolve().parents:
                raise RuntimeError("Skill source contains an escaping symlink")
        (root / ".complete").touch()
        root.rename(target)
        return target
    finally:
        shutil.rmtree(temporary)


def replace_skill(target, source, expected, backup_root, version="", defer_clear=False, home=None,
                  *, upstream_digest=None, catalog_revision=None):
    if target.is_symlink() or digest_tree(target) != expected:
        raise RuntimeError("Skill changed since inspection; original retained: " + str(target))
    for item in source.rglob("*"):
        if item.is_symlink() and source.resolve() not in item.resolve().parents:
            raise RuntimeError("Cross-skill symlink requires manual installation")
    wanted = digest_tree(source)
    if home is None:
        home = backup_root.parents[4] if backup_root.parent.name == "skill-backups" else backup_root.parent
    if (not _is_within_home(backup_root, home.resolve()) or backup_root.is_symlink()
            or not _is_within_home(target, home.resolve()) or target.parent.is_symlink()):
        raise ValueError("Skill replacement must stay inside the home directory")
    recovery_path = skill_recovery_file(home)
    stage = Path(tempfile.mkdtemp(prefix=".update-apps-", dir=str(target.parent)))
    backup = backup_root / hashlib.sha256(str(target).encode()).hexdigest()[:16] / target.name
    backup.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        shutil.copytree(source, stage / target.name, symlinks=True)
        if digest_tree(stage / target.name) != wanted:
            raise RuntimeError("Staged skill content does not match its source")
        if digest_tree(target) != expected:
            raise RuntimeError("Skill changed during staging; original retained")
        records = _read_recovery_records(recovery_path)
        records[str(target)] = {
            "name": target.name,
            "target": str(target),
            "backup": str(backup),
            "stage": str(stage),
            "expected_digest": expected,
            "wanted_digest": wanted,
            "version": version,
        }
        if upstream_digest:
            records[str(target)]["upstream_digest"] = upstream_digest
        if catalog_revision:
            records[str(target)]["catalog_revision"] = catalog_revision
        atomic_json(recovery_path, records)
        try:
            target.rename(backup)
        except BaseException:
            _clear_skill_recovery(recovery_path, str(target))
            raise
        try:
            (stage / target.name).rename(target)
        except BaseException:
            backup.rename(target)
            _clear_skill_recovery(recovery_path, str(target))
            raise
        if not defer_clear:
            _clear_skill_recovery(recovery_path, str(target))
        return str(backup)
    finally:
        current_records = _read_recovery_records(recovery_path)
        if not (stage / target.name).exists() or str(target) not in current_records:
            shutil.rmtree(stage, ignore_errors=True)


def gstack_status(entries, *, verbose=False):
    sources = sorted({entry["source"] for entry in entries})
    results = []
    for value in sources:
        source = Path(value)
        try:
            origin = run(["git", "-C", source, "remote", "get-url", "origin"], verbose=verbose, capture_stdout=True).strip()
            if origin not in ("https://github.com/garrytan/gstack.git", "https://github.com/garrytan/gstack", "git@github.com:garrytan/gstack.git"):
                raise RuntimeError("Unrecognized gstack origin; no updater will be executed")
            remote = run(["git", "-C", source, "ls-remote", "origin", "refs/heads/main"], timeout=60,
                         verbose=verbose, capture_stdout=True).split()[0]
            installed = (source / "VERSION").read_text().strip()
            copies = [entry for entry in entries if entry["source"] == value]
            drift = [entry["host"] for entry in copies
                     if not (Path(entry["installation"]) / "VERSION").is_file()
                     or (Path(entry["installation"]) / "VERSION").read_text().strip() != installed]
            head = run(["git", "-C", source, "rev-parse", "HEAD"], verbose=verbose, capture_stdout=True).strip()
            results.append({"name": "gstack", "source": value, "version": installed,
                            "remote_commit": remote, "update_available": remote != head,
                            "drifted_hosts": drift, "installations": copies})
        except Exception as error:
            results.append({"name": "gstack", "source": value, "status": "action_required", "reason": str(error)})
    return results


def archive_link(home, path):
    """Move a recognized obsolete entry to a unique, reversible backup."""
    path = Path(path)
    home = Path(home).resolve()
    original = path.parent.resolve() / path.name
    if home not in original.parents or original.is_dir():
        raise ValueError("Refusing to move a skill outside the home directory")
    root = home / ".local/state/update-apps/skill-backups"
    if root.resolve() != root:
        raise ValueError("Unsafe skill backup directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(dir=root, prefix="link-")) / original.relative_to(home)
    backup.parent.mkdir(parents=True, mode=0o700)
    original.rename(backup)
    return backup


GSTACK_RENDERS = {"codex": ".agents", "agy": ".agy", "copilot": ".copilot"}


def active_gstack_repairs(home, status, broken):
    """Let native setup regenerate missing outputs for active, registered skills."""
    if not broken or not status.get("source"):
        return []
    source = Path(status["source"]).resolve()
    repairs = []
    for entry in status.get("installations", []):
        root = Path(entry.get("root", ""))
        render = GSTACK_RENDERS.get(entry["host"])
        if (not render or root not in [home / path for path in ROOTS]
                or root.resolve() != home.resolve() / root.relative_to(home)
                or Path(entry["installation"]) != root / "gstack"):
            continue
        for item in broken:
            path = Path(item["path"])
            if (path.parent == root and path.is_symlink() and re.fullmatch(r"gstack-[a-z0-9-]+", path.name)
                    and path.resolve() == source / render / "skills" / path.name
                    and (source / path.name[7:] / "SKILL.md").is_file()):
                repairs.append(str(path))
                if entry["host"] not in status["drifted_hosts"]:
                    status["drifted_hosts"].append(entry["host"])
    return repairs


def obsolete_gstack_entries(home, status):
    """Only retire artifacts corroborated by gstack's registry, removal list and manifests."""
    source = Path(status["source"]).resolve()
    removed = source / "docs/cut-skills.md"
    if home.resolve() not in source.parents or not removed.is_file() or removed.resolve() != removed:
        return
    retired = {name for name in re.findall(r"^\|\s*`/([a-z0-9-]+)`\s*\|", removed.read_text(), re.M)
               if not (source / name / "SKILL.md").exists()}
    if not retired:
        return
    for entry in status["installations"]:
        root = Path(entry.get("root", ""))
        if (root not in [home / path for path in ROOTS] or not root.is_dir()
                or root.resolve() != home.resolve() / root.relative_to(home)
                or Path(entry["installation"]) != root / "gstack"):
            continue
        for name in sorted(retired):
            alias = root / name
            if alias.is_symlink() and os.readlink(alias) == "gstack-" + name and not alias.exists():
                yield alias
        render = GSTACK_RENDERS.get(entry["host"])
        if not render:
            continue
        for link in root.glob("gstack-*"):
            folder = source / render / "skills" / link.name
            if (not link.is_symlink() or not link.is_dir() or link.resolve() != folder
                    or not re.fullmatch(r"gstack-[a-z0-9-]+", link.name)):
                continue
            sections = source / link.name[7:] / "sections"
            manifest = sections / "manifest.json"
            router = folder / "SKILL.md"
            if not manifest.is_file() or not router.is_file() or manifest.resolve() != manifest:
                continue
            entries = json.loads(manifest.read_text()).get("sections")
            if not isinstance(entries, list) or not all(isinstance(row, dict) and row.get("file") for row in entries):
                continue
            active = {row["file"] for row in entries}
            for section in (folder / "sections").glob("*.md"):
                if (section.name in active or not section.is_file() or section.resolve() != section
                        or (sections / section.name).exists() or (sections / (section.name + ".tmpl")).exists()):
                    continue
                text = section.read_text()
                if (text.startswith(f"<!-- AUTO-GENERATED from {section.name}.tmpl ")
                        and any(f"../gstack-{name}/sections/" in text for name in retired)
                        and "sections/" + section.name not in router.read_text()):
                    yield section


def verify_gstack(status, home, result, verbose):
    backups = [str(archive_link(home, path)) for path in obsolete_gstack_entries(home, status)]
    run([Path(status["source"]) / "setup", "--status"], verbose=verbose)
    if backups:
        result.update(status="updated", link_backups=backups)
    return result


def gstack_chromium(source, home):
    """Let setup probe an existing Playwright shell without bootstrapping browsers."""
    if (sys.platform != "darwin" or os.environ.get("GSTACK_SKIP_PLAYWRIGHT") == "1"
            or os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.environ.get("GSTACK_CHROMIUM_PATH")):
        return None
    arch = {"arm64": "arm64", "x86_64": "x64"}.get(os.uname().machine)
    if not arch:
        return None
    manifest = source / "node_modules/playwright-core/browsers.json"
    try:
        if not manifest.is_file() or manifest.stat().st_size > 1024 * 1024:
            return None
        browsers = json.loads(manifest.read_text())["browsers"]
        revision, = [item["revision"] for item in browsers if item["name"] == "chromium-headless-shell"]
        if not re.fullmatch(r"[0-9]{1,10}", revision):
            return None
        cache = home / "Library/Caches/ms-playwright" / ("chromium_headless_shell-" + revision)
        binary = cache / ("chrome-headless-shell-mac-" + arch) / "chrome-headless-shell"
        if ((cache / "INSTALLATION_COMPLETE").is_file() and binary.is_file()
                and binary.resolve() == home.resolve() / binary.relative_to(home)
                and os.access(binary, os.X_OK)):
            return binary
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return None
    return None


def refresh_gstack(status, *, home=None, verbose=False):
    home = Path.home() if home is None else Path(home)
    source = Path(status["source"])
    if not status["update_available"] and not status["drifted_hosts"]:
        result = {"name": "gstack", "status": "current", "version": status["version"]}
        return verify_gstack(status, home, result, verbose)
    if status["update_available"]:
        run(["git", "-C", source, "fetch", "origin", "main"], timeout=900, verbose=verbose)
        floor = subprocess.run(["bash", "-c",
                                '. "$1/bin/gstack-bun-version.sh"; gstack_bun_incoming_hold "$1" "$2"',
                                "gstack-floor", str(source), status["remote_commit"]],
                               text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        if floor.returncode != 1:
            raise RuntimeError("gstack runtime preflight: " + (floor.stdout or floor.stderr or "could not verify Bun version"))
        helper = source / "bin/gstack-ff-update"
        if not helper.is_file():
            raise RuntimeError("Native safe gstack updater is missing; refusing to reset or overwrite the checkout")
        outcome = run(["bash", helper, source, status["remote_commit"]], timeout=180, verbose=verbose).split()
        if len(outcome) == 5 and outcome[0] == "rescued":
            print(f"gstack: local edits were saved in {outcome[3]}", file=sys.stderr, flush=True)
    refresh_command = [source / "setup", "--refresh-registered"]
    browser = gstack_chromium(source, home)
    env = None
    if browser:
        env = {"GSTACK_CHROMIUM_PATH": str(browser), "GSTACK_SKIP_FONTS": "1"}
    else:
        refresh_command.append("--no-browser")
    try:
        run(refresh_command, timeout=900, verbose=verbose, extra_env=env)
    except RuntimeError as error:
        # Setup stops before changing anything when it needs Bun but cannot
        # prompt through captured streams. Restore its actual terminal prompt.
        if verbose or "SETUP_BUN_NONINTERACTIVE:" not in str(error) or not (sys.stdin.isatty() and sys.stderr.isatty()):
            raise
        run(refresh_command, timeout=900, verbose=True, extra_env=env)
    version = (source / "VERSION").read_text().strip()
    active = [item for item in status["installations"] if not _retired_host(item)]
    for item in active:
        marker = Path(item["installation"]) / "VERSION"
        if not marker.is_file() or marker.read_text().strip() != version:
            raise RuntimeError("gstack verification failed for " + item["host"])
    result = {"name": "gstack", "status": "updated", "version": version,
              "hosts": [entry["host"] for entry in active]}
    return verify_gstack(status, home, result, verbose)


def merge_base(home, cache, name, expected, revision, verbose):
    # Legacy receipts have only a digest. Never substitute a similarly named skill.
    if revision and isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision):
        path = snapshot(home, revision, verbose=verbose) / "skills" / name
        if digest_tree(path) == expected:
            return path
    for entry in cache.glob("antigravity-*"):
        commit = entry.name[len("antigravity-"):]
        if re.fullmatch(r"[0-9a-f]{40}", commit) and is_catalog_snapshot(entry, commit):
            path = entry / "skills" / name
            if digest_tree(path) == expected:
                return path
    raise ValueError("Cannot verify the previous release. Local edits kept.")


def update_custom(home, cache, target, source, current, wanted, receipt, version, revision,
                  receipts, backups, apply, verbose):
    key = str(target)
    if (not _is_within_home(target, home.resolve()) or not current or not wanted
            or not isinstance(receipt, dict) or not all(
                isinstance(receipt.get(k), str) and re.fullmatch(r"[0-9a-f]{64}", receipt[k])
                for k in ("local_digest", "upstream_digest"))):
        raise ValueError("Cannot verify customized skill. Local copy kept.")
    previous = receipt["upstream_digest"]
    row = {"status": "current", "version": version, "customized": True}
    installed = current
    if wanted != previous and current != wanted:
        base = merge_base(home, cache, target.name, previous, receipt.get("revision"), verbose)
        with tempfile.TemporaryDirectory(prefix="skill-merge-") as tmp:
            staged = Path(tmp) / target.name
            skill_merge.merge_tree(base, target, source, staged)
            if digest_tree(base) != previous or digest_tree(source) != wanted or digest_tree(target) != current:
                raise ValueError("Skill changed during merge. Local copy kept.")
            installed = digest_tree(staged)
            if installed != current:
                if not apply:
                    return {**row, "status": "update_available"}
                row["backup"] = replace_skill(target, staged, current, backups, version=version,
                                              defer_clear=True, home=home, upstream_digest=wanted,
                                              catalog_revision=revision)
                row["status"] = "updated"
    if apply:
        if digest_tree(target) != installed:
            raise ValueError("Skill changed before saving its baseline. Local copy kept.")
        save_custom_receipt(home, receipts, target, installed, wanted, revision)
        if "backup" in row:
            _clear_skill_recovery(skill_recovery_file(home), key)
    return row


def catalog_status(home, data, apply=False, recovery_issues=None, *, verbose=False):
    recovery_issues = recovery_issues or {}
    owned = catalog_manifests(data["roots"])
    if "*" in recovery_issues:
        raise RuntimeError(recovery_issues["*"])
    if not owned:
        return [{"name": Path(key).name, "path": key, "status": "action_required", "reason": reason}
                for key, reason in recovery_issues.items()], set()
    with catalog_cache_lock(home, exclusive=apply) as cache:
        return _catalog_status(home, cache, owned, apply, recovery_issues, verbose=verbose)


def _catalog_status(home, cache, owned, apply, recovery_issues, *, verbose):
    version, revision = catalog_release()
    latest = snapshot(home, revision, verbose=verbose) / "skills"
    if latest.is_symlink() or not _is_within_home(latest, home.resolve()):
        raise ValueError("Unsafe catalog source directory")
    state_file = home / ".local/state/update-apps/skills-state.json"
    if state_file.is_symlink() or not _is_within_home(state_file, home.resolve()):
        raise ValueError("Unsafe skill state path")
    state = json.loads(state_file.read_text()) if state_file.is_file() else {}
    customized_file = state_file.with_name("skills-customized.json")
    if customized_file.is_symlink():
        raise RuntimeError("Reviewed skill receipt file is a symlink; inspect manually")
    customized = json.loads(customized_file.read_text()) if customized_file.exists() else {}
    if not isinstance(customized, dict):
        raise RuntimeError("Reviewed skill receipt file must contain a JSON object")
    recovery_path = skill_recovery_file(home)
    results, covered, historical, historical_errors = [], set(), {}, {}
    wanted_cache, baseline_cache = {}, {}
    backup_root = home / ".local/state/update-apps/skill-backups" / str(time.time_ns())
    for physical_root, (roots, manifest) in owned.items():
        root = roots[0]
        until = manifest.get("updatedAt", "")
        pinned = set(manifest.get("pinned", ()))
        for name in manifest.get("entries", []):
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name.startswith("."):
                continue
            # A journal must identify the directory even if an IDE link is moved.
            target, source = physical_root / name, latest / name
            key, state_key = str(root / name), str(target)
            alias_keys = [str(alias / name) for alias in roots]
            matching_keys = (*alias_keys, str(physical_root / name))
            issue = next((recovery_issues[path] for path in matching_keys if path in recovery_issues), None)
            if issue is not None:
                covered.update(alias_keys)
                results.append({"name": name, "path": key, "status": "action_required", "reason": issue})
                continue
            if target.is_symlink():
                continue
            installed = (target / "SKILL.md").is_file()
            if installed:
                covered.update(alias_keys)
            if not (source / "SKILL.md").is_file():
                continue
            if not installed:
                results.append({"name": name, "path": key, "status": "action_required", "reason": "Managed skill is missing; restore explicitly"})
                continue
            if name in pinned or (target / ".pinned").is_file():
                results.append({"name": name, "path": key, "status": "current", "version": "pinned"})
                continue
            if name not in wanted_cache:
                wanted_cache[name] = digest_tree(source)
            current, wanted = digest_tree(target), wanted_cache[name]
            expected = state.get(state_key, state.get(key))
            custom_key = next((path for path in (state_key, *alias_keys) if path in customized), None)
            if custom_key or (expected and current not in (expected, wanted)):
                receipt = customized[custom_key] if custom_key else {"local_digest": expected, "upstream_digest": expected}
                try:
                    row = update_custom(home, cache, target, source, current, wanted, receipt, version, revision,
                                        customized, backup_root, apply, verbose)
                except (OSError, RuntimeError, ValueError, configparser.Error) as error:
                    row = {"status": "action_required", "reason": str(error)}
                results.append({"name": name, "path": key, **row})
                continue
            if current == wanted:
                results.append({"name": name, "path": key, "status": "current", "version": version})
                if apply:
                    state[state_key] = wanted
                continue
            if expected != current and until:
                if until not in historical and until not in historical_errors:
                    try:
                        receipt = history_receipt(cache, until)
                        hist_rev = cached_history_revision(receipt, until)
                        if not hist_rev:
                            hist_rev = fetch_history_revision(cache, until)
                        historical[until] = snapshot(home, hist_rev, verbose=verbose) / "skills" if hist_rev else None
                    except Exception as error:
                        historical[until] = None
                        historical_errors[until] = str(error)
                if until in historical_errors:
                    results.append({"name": name, "path": key, "status": "action_required",
                                    "reason": "Could not verify historical source baseline: " + historical_errors[until]})
                    continue
                baseline = historical.get(until)
                if baseline:
                    cache_key = (until, name)
                    if cache_key not in baseline_cache:
                        baseline_cache[cache_key] = digest_tree(baseline / name)
                    if baseline_cache[cache_key] == current:
                        expected = current
            if expected != current:
                results.append({"name": name, "path": key, "status": "action_required",
                                "reason": "Customized or untracked source version; kept unchanged"})
            elif not _is_within_home(physical_root, home.resolve()):
                results.append({"name": name, "path": key, "status": "action_required",
                                "reason": "Skill directory resolves outside the home directory; kept unchanged"})
            elif apply:
                try:
                    backup = replace_skill(target, source, expected, backup_root, version=version, defer_clear=True, home=home)
                    state[state_key] = wanted
                    atomic_json(state_file, state)
                    _clear_skill_recovery(recovery_path, state_key)
                    results.append({"name": name, "path": key, "status": "updated", "version": version, "backup": backup})
                except Exception as error:
                    results.append({"name": name, "path": key, "status": "action_required", "reason": str(error)})
            else:
                results.append({"name": name, "path": key, "status": "update_available", "version": version})
    if apply:
        atomic_json(state_file, state)
        if any(row["status"] == "action_required" for row in results):
            outcome = {"removed": [], "errors": [], "skipped": "Keeping sources for unresolved skill updates"}
        else:
            outcome = _prune_catalog_snapshots(home, cache, revision)
        if verbose:
            print("Skill source cache cleanup: " + json.dumps(outcome), file=sys.stderr, flush=True)
    return results, covered


def _untracked(rows, covered=()):
    # A same-name alias shares the catalog target's update, never its own write.
    managed = {(row["name"], row["resolved"]) for row in rows
               if row["source"] == "antigravity-catalog"}
    return [row for row in rows if row["source"] == "untracked" and row["path"] not in covered
            and not (row["linked"] and (row["name"], row["resolved"]) in managed)]


def manage(action="check", home=None, *, verbose=False):
    home = Path.home() if home is None else Path(home)
    if action == "update":
        recovery_issues = recover_skills(home)
    else:
        recovery_issues = {}
        recovery_path = skill_recovery_file(home)
        if recovery_path.exists() or recovery_path.is_symlink():
            recovery_issues = {"*": "Interrupted skill replacement requires recovery; run update-apps skills update"}
    data = inventory(home)
    if action == "list":
        return {**data, "untracked": _untracked(data["skills"])}
    results = []
    for status in gstack_status(data["gstack_installs"], verbose=verbose):
        if status.get("status") == "action_required":
            results.append(status)
            continue
        try:
            repairs = active_gstack_repairs(home, status, data["broken"])
            if action == "update":
                results.append(refresh_gstack(status, home=home, verbose=verbose))
            else:
                retired = [str(path) for path in obsolete_gstack_entries(home, status)] if status.get("source") else []
                available = status["update_available"] or status["drifted_hosts"] or retired
                results.append({**status, "repairable_links": repairs + retired,
                                "status": "update_available" if available else "current"})
        except Exception as error:
            results.append({"name": "gstack", "status": "action_required", "reason": str(error)})
    covered = set()
    try:
        catalog, covered = catalog_status(home, data, apply=action == "update", recovery_issues=recovery_issues,
                                          verbose=verbose)
        results.extend(catalog)
    except Exception as error:
        results.append({"name": "antigravity catalog", "status": "action_required", "reason": str(error)})
    try:
        github, github_paths = skill_sources.manage(home, data, apply=action == "update",
                                                  recovery_issues=recovery_issues, verbose=verbose)
        results.extend(github)
        covered.update(github_paths)
    except Exception as error:
        results.append({"name": "GitHub skills", "status": "action_required", "reason": str(error)})
    if action == "update" and (data["broken"] or any(row["status"] == "updated" for row in results)):
        data = inventory(home)
    if action == "check":
        planned = {path for row in results if row["status"] == "update_available"
                   for path in row.get("repairable_links", [])}
        data["broken"] = [item for item in data["broken"] if item["path"] not in planned]
        data["counts"]["broken"] = len(data["broken"])
    untracked = _untracked(data["skills"], covered)
    return {"counts": data["counts"], "results": results, "broken": data["broken"],
            "untracked": untracked, "note": "Verified custom skills keep local edits. Unknown copies are left alone. Reload IDE sessions after updates."}


def needs_attention(data):
    return bool(data.get("broken")) or any(item.get("status") == "action_required" for item in data.get("results", []))


def summary(data):
    counts = {}
    for item in data.get("results", []):
        state = item["status"]
        counts[state] = counts.get(state, 0) + 1
    return ", ".join(str(value) + " " + key.replace("_", " ") for key, value in sorted(counts.items())) + "; " + str(len(data.get("untracked", []))) + " untracked/custom; " + str(len(data.get("broken", []))) + " broken links"
