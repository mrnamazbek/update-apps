"""Track explicitly selected GitHub skills without running their contents."""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

import skill_merge


CONFIG = ".config/update-apps/skill-sources.json"
STATE = ".local/state/update-apps/skills-state.json"
HOST_ROOTS = (
    ".codex/skills",
    ".claude/skills",
    ".gemini/config/skills",
    ".gemini/antigravity-ide/skills",
)
MAX_PACKAGE_BYTES = 16 * 1024 * 1024
IGNORED = {".git", "__pycache__", ".DS_Store"}
OBJECT_ID = re.compile(r"[0-9a-f]{40}\Z")


def relative_path(value):
    if not isinstance(value, str) or "\\" in value or any(ord(char) < 32 for char in value):
        raise ValueError("Invalid GitHub skill path")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or str(path) != value or not path.parts or ".." in path.parts:
        raise ValueError("Invalid GitHub skill path")
    return path


def valid_ref(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]*", value) is not None
            and all(part not in ("", ".", "..") for part in value.split("/")))


def load_sources(home):
    config = Path(home) / CONFIG
    if config.is_symlink():
        raise ValueError("GitHub skill source configuration is a symlink")
    if not config.exists():
        return []
    document = json.loads(config.read_text())
    if not isinstance(document, dict) or type(document.get("version")) is not int or document["version"] != 1:
        raise ValueError("GitHub skill source configuration must use version 1")
    entries = document.get("sources")
    if not isinstance(entries, list):
        raise ValueError("GitHub skill sources must be a list")
    sources, seen = [], set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid GitHub skill source")
        name, repo = entry.get("name"), entry.get("repo")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", name):
            raise ValueError("Invalid GitHub skill name")
        if name in seen:
            raise ValueError("Multiple declared sources for GitHub skill " + name)
        if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*", repo):
            raise ValueError("GitHub skill repository must be owner/name")
        path = str(relative_path(entry.get("path")))
        if "track" in entry:
            if entry["track"] != "latest-release" or "ref" in entry:
                raise ValueError("Set GitHub skill track to latest-release without a ref")
            selector = {"track": "latest-release"}
        else:
            ref = entry.get("ref", "HEAD")
            if not valid_ref(ref):
                raise ValueError("Invalid GitHub skill ref")
            selector = {"ref": ref}
        description, triggers = entry.get("description", ""), entry.get("triggers", [])
        if not isinstance(description, str) or not isinstance(triggers, list) or any(
            not isinstance(trigger, str) or not trigger.strip() for trigger in triggers
        ):
            raise ValueError("GitHub skill description and triggers must be text")
        sources.append(dict(name=name, repo=repo, path=path, description=description, triggers=triggers, **selector))
        seen.add(name)
    return sources


def upstream(source, revisions, trees):
    """Resolve a ref once, then read only its selected directory's blob identities."""
    from skill_updates import read_json

    repo, ref, track = source["repo"], source.get("ref"), source.get("track")
    api = "https://api.github.com/repos/" + repo
    key = (repo.casefold(), ref, track)
    if key not in revisions:
        query = {"per_page": 1}
        if track == "latest-release":
            release = read_json(api + "/releases/latest")
            tag = release.get("tag_name") if isinstance(release, dict) else None
            if not valid_ref(tag) or release.get("draft") is not False or release.get("prerelease") is not False:
                raise ValueError("Could not verify a published stable GitHub release")
            query["sha"] = "refs/tags/" + tag
        elif ref != "HEAD":
            query["sha"] = ref
        entries = read_json(api + "/commits?" + urllib.parse.urlencode(query))
        if not isinstance(entries, list) or len(entries) != 1:
            raise ValueError("Could not resolve GitHub skill source to a commit")
        entry = entries[0]
        revision, tree = entry["sha"], entry["commit"]["tree"]["sha"]
        if not all(isinstance(value, str) and OBJECT_ID.fullmatch(value) for value in (revision, tree)):
            raise ValueError("Invalid GitHub skill commit or tree identity")
        revisions[key] = (revision, tree)
    revision, tree = revisions[key]

    def read_tree(oid, recursive):
        cache_key = (repo.casefold(), oid, recursive)
        if cache_key not in trees:
            reply = read_json(api + "/git/trees/" + oid + ("?recursive=1" if recursive else ""))
            if not isinstance(reply, dict) or reply.get("sha") != oid or reply.get("truncated") is not False:
                raise ValueError("GitHub skill tree could not be verified")
            trees[cache_key] = reply["tree"]
        return trees[cache_key]

    for directory in relative_path(source["path"]).parts:
        entry = next((row for row in read_tree(tree, False) if row.get("path") == directory), None)
        if not entry or entry.get("type") != "tree" or not OBJECT_ID.fullmatch(entry.get("sha", "")):
            raise ValueError("Declared GitHub skill directory is unavailable at the resolved commit")
        tree = entry["sha"]

    files, identities, total = {}, set(), 0
    for entry in read_tree(tree, True):
        path = relative_path(entry["path"])
        key = str(path).casefold()
        if IGNORED.intersection(path.parts) or key in identities:
            raise ValueError("GitHub skill contains colliding or unsupported paths")
        identities.add(key)
        if entry.get("type") == "tree" and entry.get("mode") == "040000":
            files[path] = None
            continue
        size, oid, mode = entry.get("size"), entry.get("sha"), entry.get("mode")
        if (entry.get("type") != "blob" or mode not in ("100644", "100755") or not isinstance(oid, str)
                or not OBJECT_ID.fullmatch(oid) or type(size) is not int or size < 0):
            raise ValueError("GitHub skill contains a symlink, submodule or unsupported file")
        total += size
        if total > MAX_PACKAGE_BYTES:
            raise ValueError("GitHub skill exceeds the package size limit")
        files[path] = (oid, size, mode == "100755")
    if not files.get(PurePosixPath("SKILL.md")):
        raise ValueError("GitHub skill directory has no regular SKILL.md")
    return revision, files


def blob_id(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def matches_upstream(target, files):
    if not target.is_dir() or target.is_symlink():
        return False
    local = set()
    for item in target.rglob("*"):
        path = PurePosixPath(item.relative_to(target).as_posix())
        if IGNORED.intersection(path.parts):
            continue
        if path not in files or item.is_symlink():
            return False
        local.add(path)
        entry = files[path]
        if entry is None:
            if not item.is_dir():
                return False
        else:
            oid, size, executable = entry
            if not item.is_file():
                return False
            info = item.stat()
            if info.st_size != size or bool(info.st_mode & 0o111) != executable or blob_id(item.read_bytes()) != oid:
                return False
    return local == files.keys()


def download_package(source, revision, files, destination):
    prefix = "https://raw.githubusercontent.com/{}/{}/{}/".format(source["repo"], revision, urllib.parse.quote(source["path"]))
    for path, entry in files.items():
        target = destination / path
        if entry is None:
            target.mkdir(parents=True, exist_ok=True)
            continue
        oid, size, executable = entry
        url = prefix + urllib.parse.quote(str(path))
        request = urllib.request.Request(url, headers={"User-Agent": "mac-update-apps"})
        with urllib.request.urlopen(request, timeout=30) as response:
            address = urllib.parse.urlparse(response.geturl())
            if address.scheme != "https" or address.hostname != "raw.githubusercontent.com":
                raise ValueError("Unexpected GitHub skill download source")
            content = response.read(size + 1)
        if len(content) != size or blob_id(content) != oid:
            raise ValueError("GitHub skill file did not match its declared commit: " + str(path))
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as handle:
            handle.write(content)
        target.chmod(0o755 if executable else 0o644)


def verify_skill_name(path, name):
    lines = (path / "SKILL.md").read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("GitHub skill lacks a frontmatter header")
    header = lines[1:lines.index("---", 1)]
    names = [line.partition(":")[2].strip().strip("\"'") for line in header if line.startswith("name:")]
    if names != [name] or not any(line.startswith("description:") for line in header):
        raise ValueError("GitHub skill header does not match the selected name and description format")


def skill_paths(home, name):
    roots = [(home / relative).resolve() for relative in HOST_ROOTS]
    if any(home.resolve() not in root.parents for root in roots):
        raise ValueError("GitHub skill destination resolves outside the home directory")
    return tuple(dict.fromkeys(root / name for root in roots))


def guard_catalog_ownership(paths, data, name):
    for path in paths:
        manifest = path.parent / ".antigravity-install-manifest.json"
        if manifest.exists() or manifest.is_symlink():
            if manifest.is_symlink() or not manifest.is_file():
                raise ValueError("Existing catalog ownership requires review")
            if name in json.loads(manifest.read_text()).get("entries", []):
                raise ValueError("Skill is already registered to the Antigravity catalog")
    if any(row.get("name") == name and row.get("source") == "gstack" for row in data.get("skills", [])):
        raise ValueError("Skill is already registered to gstack")


def linked_to(path, target):
    return path.is_symlink() and path.exists() and path.resolve() == target


def saved_base(home, source, digest):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Missing verified skill baseline. Local edits kept.")
    identity = hashlib.sha256((source["repo"] + "/" + source["path"]).encode()).hexdigest()
    path = home / ".local/state/update-apps/github-skill-bases" / identity / digest
    if path.resolve() != home.resolve() / path.relative_to(home):
        raise ValueError("Unsafe GitHub skill baseline path")
    return path


def remember_base(home, source, path, digest):
    import skill_updates as skills

    destination = saved_base(home, source, digest)
    if not destination.exists():
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
            copy = Path(tmp) / "source"
            shutil.copytree(path, copy, symlinks=True, ignore=shutil.ignore_patterns(*IGNORED))
            if skills.digest_tree(copy) != digest:
                raise ValueError("GitHub source changed while saving its baseline")
            copy.rename(destination)
    if skills.digest_tree(destination) != digest:
        raise ValueError("Cannot verify the saved GitHub skill baseline")


def install_or_update(home, data, source, apply, state, state_file, recovery_issues, revisions, trees):
    import skill_updates as skills

    name = source["name"]
    target, *aliases = skill_paths(home, name)
    result = {"name": name, "path": str(target), "source": "github", "repo": source["repo"]}
    issue = recovery_issues.get("*") or next(
        (recovery_issues[os.fspath(path)] for path in (target, *aliases) if os.fspath(path) in recovery_issues), None
    )
    if issue:
        return {**result, "status": "action_required", "reason": issue}, set()
    guard_catalog_ownership((target, *aliases), data, name)
    current = skills.digest_tree(target)
    if os.path.lexists(target) and (current is None or not (target / "SKILL.md").is_file()):
        raise ValueError("Existing canonical installation needs review; preserved")
    expected = state.get(str(target))
    covered = {str(target)} if expected and current is not None else set()
    if expected and current is None:
        return {**result, "status": "action_required", "reason": "Tracked skill is missing; review its removal"}, covered
    if (target / ".pinned").is_file():
        return {**result, "status": "current", "version": "pinned"}, covered

    revision, files = upstream(source, revisions, trees)
    result["version"] = revision
    missing, conflicts, dangling = [], [], {}
    for alias in aliases:
        if not os.path.lexists(alias):
            missing.append(alias)
        elif linked_to(alias, target):
            covered.add(str(alias))
        elif (expected and alias.is_symlink() and not alias.exists()
              and home.resolve() in alias.resolve().parents and alias.resolve().name == name):
            dangling[alias] = os.readlink(alias)
        else:
            conflicts.append(alias)

    exact = matches_upstream(target, files)
    custom = not exact and current != expected
    if custom and (not expected or conflicts):
        return {**result, "status": "action_required", "reason": "Local or conflicting skill copy preserved"}, covered
    if custom:
        base = saved_base(home, source, expected)
        if skills.digest_tree(base) != expected:
            raise ValueError("Cannot verify the previous GitHub skill. Local edits kept.")
        result["customized"] = True
    if current and (exact or custom):
        verify_skill_name(target, name)
    available = not exact and not (custom and matches_upstream(base, files))
    changed = bool(missing or dangling)
    if not apply:
        if conflicts:
            return {**result, "status": "action_required", "reason": "Different skill copy preserved at " + str(conflicts[0])}, covered
        result["repairable_links"] = list(map(str, dangling))
        if not (custom and available):
            return {**result, "status": "update_available" if available or changed else "current"}, covered | ({str(target)} if exact else set())

    wanted = expected if custom else current
    if available:
        with tempfile.TemporaryDirectory(prefix=".update-apps-source-") as directory:
            upstream_tree = Path(directory) / "upstream"
            download_package(source, revision, files, upstream_tree)
            if not matches_upstream(upstream_tree, files):
                raise ValueError("Staged GitHub skill does not match the declared source")
            verify_skill_name(upstream_tree, name)
            wanted = skills.digest_tree(upstream_tree)
            staged = upstream_tree
            if custom:
                staged = Path(directory) / "merged"
                skill_merge.merge_tree(base, target, upstream_tree, staged)
                if skills.digest_tree(base) != expected or skills.digest_tree(target) != current:
                    raise ValueError("Skill changed during merge. Local copy kept.")
                verify_skill_name(staged, name)
            if not apply:
                return {**result, "status": "update_available"}, covered
            remember_base(home, source, upstream_tree, wanted)
            if current is None:
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if os.path.lexists(target):
                    raise ValueError("Canonical skill appeared during installation; preserved")
                staged.rename(target)
                changed = True
            elif skills.digest_tree(staged) != current:
                backup = home / ".local/state/update-apps/skill-backups" / str(time.time_ns())
                result["backup"] = skills.replace_skill(target, staged, current, backup, version=revision,
                                                        defer_clear=True, home=home, upstream_digest=wanted)
                changed = True
    elif exact:
        remember_base(home, source, target, wanted)

    # The next merge needs the pristine origin hash, never the edited result.
    if expected != wanted:
        skills.atomic_json(state_file, {**state, str(target): wanted})
        state[str(target)] = wanted
    if "backup" in result:
        skills._clear_skill_recovery(skills.skill_recovery_file(home), str(target))
    if expected and expected != wanted:
        previous = saved_base(home, source, expected)
        if skills.digest_tree(previous) == expected:
            shutil.rmtree(previous)
    covered.add(str(target))
    for alias in [*missing, *dangling]:
        alias.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        old = None
        if alias in dangling:
            if not alias.is_symlink() or os.readlink(alias) != dangling[alias] or alias.exists():
                raise ValueError("Skill link changed during repair. Both copies kept.")
            old = skills.archive_link(home, alias)
        try:
            alias.symlink_to(target, target_is_directory=True)
        except FileExistsError:
            if not linked_to(alias, target):
                conflicts.append(alias)
        except OSError:
            if old and not os.path.lexists(alias):
                old.rename(alias)
            raise
        if old:
            result.setdefault("link_backups", []).append(str(old))
    covered.update(str(alias) for alias in aliases if linked_to(alias, target))
    if conflicts:
        return {**result, "status": "action_required", "reason": "Different skill copy preserved at " + str(conflicts[0])}, covered
    return {**result, "status": "updated" if changed else "current"}, covered


def manage(home, data, apply=False, recovery_issues=None, *, verbose=False):
    home = Path(home)
    sources = load_sources(home)
    if not sources:
        return [], set()
    state_file = home / STATE
    if (state_file.is_symlink() or home.resolve() not in state_file.resolve().parents
            or (state_file.exists() and not state_file.is_file())):
        raise ValueError("Skill state must be a regular file inside the home directory")
    state = json.loads(state_file.read_text()) if state_file.is_file() else {}
    if not isinstance(state, dict):
        raise ValueError("Skill state must be a JSON object")
    results, covered, revisions, trees = [], set(), {}, {}
    for source in sources:
        if verbose:
            print(f"GitHub skills: {source['repo']}/{source['path']}", file=sys.stderr)
        try:
            result, paths = install_or_update(home, data, source, apply, state, state_file, recovery_issues or {}, revisions, trees)
            covered.update(paths)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as error:
            result = {"name": source["name"], "source": "github", "repo": source["repo"],
                      "status": "action_required", "reason": str(error)}
        results.append(result)

    known = {str(path.resolve()) for path in map(Path, covered)}
    covered.update(row["path"] for row in data.get("skills", []) if row.get("resolved") in known)
    return results, covered
