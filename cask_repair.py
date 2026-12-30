"""Detect missing Homebrew app bundles without claiming or replacing existing apps."""

import json
import os
import re
from pathlib import Path


TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_@.+-]*")


def target(artifact, app_dir):
    source = artifact["app"][0]
    return Path(artifact.get("target") or app_dir / Path(source).name)


def _validate_artifacts(artifacts, path, prefix):
    """Allow a single app, links into it, and inert zap metadata. No installer hooks."""
    if not isinstance(artifacts, list) or sum("app" in a for a in artifacts) != 1:
        raise ValueError("Expected exactly one app in the cask and its receipt")
    links = []
    for artifact in artifacts:
        kinds = set(artifact) - {"target"}
        if kinds == {"zap"}:
            continue  # Never pass --zap.
        if kinds == {"uninstall"} and all(isinstance(step, dict) and set(step) == {"quit"}
                                         for step in artifact["uninstall"]):
            continue
        if kinds == {"app"}:
            if artifact["app"] != [path.name] or target(artifact, path.parent) != path:
                raise ValueError("Renamed or redirected app needs review")
            continue
        if kinds == {"binary"}:
            source, *options = artifact["binary"]
            name = options[0].get("target") if options else Path(source).name
            if (not isinstance(name, str) or not TOKEN.fullmatch(name)
                    or path / "Contents" not in Path(source).parents or ".." in Path(source).parts):
                raise ValueError("Unexpected helper binary")
            link = prefix / "bin" / name
            if Path(artifact.get("target", link)) != link:
                raise ValueError("Unexpected helper location")
            if os.path.lexists(link) and (not link.is_symlink() or link.resolve() != Path(source).resolve()):
                raise ValueError(f"Another tool owns {link}")
            links.append((link, Path(source)))
            continue
        raise ValueError("Installer, extra files or uninstall actions need manual review")
    return links


def _preflight(cask, path, roots, apps, store_ids, known_ids, capture):
    token, full, tap = cask["token"], cask["full_token"], cask["tap"]
    if (not TOKEN.fullmatch(token) or not isinstance(tap, str) or len(tap.split("/")) != 2
            or not all(TOKEN.fullmatch(part) for part in tap.split("/"))
            or full != (token if tap == "homebrew/cask" else f"{tap}/{token}")):
        raise ValueError("Ambiguous Homebrew tap or token")
    if cask.get("pinned") or cask.get("pinned_version") or cask.get("disabled"):
        raise ValueError("Pinned or disabled cask")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", str(cask.get("sha256", ""))):
        raise ValueError("No verifiable Homebrew download checksum")
    if (path.parent not in roots or path.suffix != ".app" or not path.is_absolute()
            or path.parent.is_symlink() or not path.parent.is_dir() or os.path.lexists(path)):
        raise ValueError("Unexpected, linked or occupied installation path")
    # Distinguish absence from a filesystem error (including denied access).
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError("Installation path has reappeared")
    name = full
    if full != token:
        trust = json.loads(capture(["brew", "trust", "--json=v1"]))
        if full not in trust.get("casks", []):
            if tap not in trust.get("taps", []):
                raise ValueError("Cask is not trusted")
            # A qualified reinstall can add an item-level grant to a trusted tap.
            name = token
    room = Path(capture(["brew", "--caskroom"]).strip())
    if not room.is_absolute():
        raise ValueError("Cannot locate the Homebrew Caskroom")
    receipt_file = room / token / ".metadata/INSTALL_RECEIPT.json"
    if receipt_file.resolve() != room.resolve() / token / ".metadata/INSTALL_RECEIPT.json":
        raise ValueError("Linked Homebrew receipt")
    receipt = json.loads(receipt_file.read_text())
    origin = receipt["source"]
    if (not cask.get("installed") or not cask.get("version") or origin["tap"] != tap
            or receipt.get("installed_as_dependency") or receipt.get("installed_on_request") is False
            or origin["version"] != cask["installed"] or receipt.get("uninstall_flight_blocks") is not False):
        raise ValueError("Homebrew receipt changed or contains uninstall hooks")
    previous = receipt["uninstall_artifacts"]
    _validate_artifacts(previous, path, room.parent)
    _validate_artifacts(cask["artifacts"], path, room.parent)
    known = {bundle for bundle, owner in known_ids.items() if owner == token}
    identities = set(known)
    for a in previous + cask["artifacts"]:
        for step in a.get("uninstall", []):
            quit_ids = step["quit"]
            identities.update([quit_ids] if isinstance(quit_ids, str) else quit_ids)
        for step in a.get("zap", []):
            for entry in step.get("trash", []) if isinstance(step, dict) else []:
                if isinstance(entry, str) and entry.startswith("~/Library/Preferences/") and entry.endswith(".plist"):
                    identities.add(Path(entry).stem)
    if any(os.path.lexists(root / path.name) for root in roots if root != path.parent):
        raise ValueError("Another installation path is occupied")
    if identities.intersection(store_ids) or any(
            app["bundle_id"] in identities or Path(app["path"]).name.casefold() == path.name.casefold()
            for app in apps):
        raise ValueError("Possible moved copy or App Store ownership")
    expected = known or (identities if len(identities) == 1 else set())
    return name, sorted(expected)


def inspect(casks, roots, apps, store_ids, known_ids, capture, *, excluded=()):
    issues = []
    for cask in casks:
        # An excluded receipt still participates in the ownership check below.
        if cask["token"].lower() in excluded:
            continue
        paths = [target(a, roots[0]) for a in cask.get("artifacts", []) if "app" in a]
        missing = next((p for p in paths if not p.is_dir()), None)
        if missing is None:
            continue
        issue = {"name": cask.get("full_token") or cask["token"], "token": cask["token"],
                 "path": str(missing), "installed": cask.get("installed"), "latest": cask.get("version")}
        try:
            if store_ids is None or sum(missing == target(a, roots[0]) for c in casks
                                        for a in c.get("artifacts", []) if "app" in a) != 1:
                raise ValueError("Cannot verify sole ownership")
            name, expected = _preflight(cask, missing, roots, apps, store_ids, known_ids, capture)
            issue.update(status="repair_available", argument=name, sha256=cask["sha256"], bundle_ids=expected)
        except Exception as error:
            issue.update(status="action_required", reason=f"Missing app, repair skipped: {error}")
        issues.append(issue)
    return issues


def repair(issue, discover, capture, execute, app_info, *, verbose):
    result = {"name": issue["name"], "path": issue["path"]}
    try:
        # The metadata refresh and formula upgrades may have changed ownership.
        if issue not in discover().get("cask_repairs", []):
            raise ValueError("App or receipt changed, run check again")
        name, path = issue["argument"], Path(issue["path"])

        def metadata():
            cask, = json.loads(capture(["brew", "info", "--json=v2", "--cask", name]))["casks"]
            if (cask["full_token"] != issue["name"] or cask["version"] != issue["latest"]
                    or cask.get("pinned") or cask.get("disabled") or cask["sha256"] != issue["sha256"]):
                raise ValueError("Cask identity, pin or release changed")
            return cask

        current = metadata()
        room = Path(capture(["brew", "--caskroom"]).strip())
        links = _validate_artifacts(current["artifacts"], path, room.parent)
        if current["installed"] != issue["installed"] or os.path.lexists(path):
            raise ValueError("Installation changed during repair")
        code = execute(["brew", "reinstall", "--cask", "--require-sha", "--yes", name],
                       "Restoring " + path.stem, verbose=verbose)
        if code:
            return dict(result, status="failed", exit_code=code, reason="Homebrew reinstall failed")
        info = app_info(path)
        if (not info or path.is_symlink() or not info["bundle_id"] or info["app_store"]
                or (issue["bundle_ids"] and info["bundle_id"] not in issue["bundle_ids"])
                or metadata()["installed"] != issue["latest"]
                or any(not link.is_symlink() or link.resolve() != src.resolve()
                       or path.resolve() not in src.resolve().parents or not src.is_file() for link, src in links)):
            raise ValueError("Could not verify restored bundle, helper links or Homebrew version")
        capture(["codesign", "--verify", "--deep", "--strict", str(path)])
        capture(["spctl", "--assess", "--type", "execute", str(path)])
        return dict(result, status="repaired", version=info["version"])
    except Exception as error:
        return dict(result, status="action_required", reason=str(error))
