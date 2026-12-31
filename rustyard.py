"""Offline macOS tool discovery. Registry data is never a command source."""

import gzip
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

URL = "https://rustyard.store/api/v1/apps.json"
LIMIT = 4 * 1024 * 1024
WEEK = 7 * 86400
ID = re.compile(r"[a-z0-9][a-z0-9._+-]{0,79}")
# Local policy only. No PATH lookup or commands from downloaded metadata.
TASKS = {
    "bench": ("hyperfine", "hyperfine", r"benchmarks?|бенчмарк\w*|замер\w* времени"),
    "table": ("tabiew", "tw", r"parquet|просмотр\w* csv|откро\w* csv|view csv"),
    "docs": ("ripgrep-all", "rga", r"pdf|docx|pdfgrep|поиск в архив\w*|search archives"),
    "disk": ("dust", "dust", r"disk usage|disk space|мест\w* на диск\w*|размер\w* пап\w*"),
    "csv-check": ("qsv", "qsv", r"csv|csvkit"),
    "profile": ("samply", "samply", r"flame ?graph|cpu profil\w*|профилир\w*"),
    "files": ("fd", "fd", r"find files?|file search|най\w* файл\w*|поиск файл\w*"),
    "duplicates": ("czkawka", "czkawka_cli", r"duplicates?|дубликат\w*|дубл[иея]\w*"),
    "backup": ("rustic", "rustic", r"backups?|б[эе]кап\w*|резервн\w* коп\w*"),
    "etl": ("duckle", "duckle", r"etl|duckle"),
}


def add_parser(subs):
    parser = subs.add_parser("rustyard", help="Discover macOS tools offline, without installing them")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status", help="Show cache age and locally available tools")
    sync = actions.add_parser("sync", help="Refresh the public index and enable weekly refresh on full updates")
    sync.add_argument("--dry-run", action="store_true", help="Preview without network or writes")
    for action, help_text in (("find", "Search the local macOS index"),
                              ("route", "Suggest one reviewed tool for an unambiguous task")):
        sub = actions.add_parser(action, help=help_text)
        sub.add_argument("query", nargs="+", help="Keywords or task ID: " + ", ".join(TASKS))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch():
    req = Request(URL, headers={"Accept-Encoding": "gzip", "User-Agent": "update-apps/rustyard"})
    with build_opener(NoRedirect()).open(req, timeout=10) as response:
        raw = response.read(LIMIT + 1)
        if response.status != 200 or len(raw) > LIMIT:
            raise ValueError("Incomplete or oversized Rustyard response")
        if response.headers.get("Content-Encoding") == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Oversized Rustyard index")
    return json.loads(raw)


def normalize(payload):
    if not isinstance(payload, dict) or payload.get("schema") != 1 or not isinstance(payload.get("items"), list):
        raise ValueError("Unexpected Rustyard schema")
    generated = payload["generated_at"]
    stamp = datetime.strptime(generated, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    items, seen = {}, set()
    for row in payload["items"]:
        name = row["id"]
        if (not ID.fullmatch(name) or name in seen or not isinstance(row["platforms"], list)
                or not isinstance(row["advisories"], list) or type(row["archived"]) is not bool):
            raise ValueError("Invalid or duplicate Rustyard entry")
        seen.add(name)
        if "macos" not in row["platforms"]:
            continue
        replaces = [r["name"].casefold() for r in row["replaces"]]
        terms = [name, row["name"], row["description"], row.get("category") or "", *row["keywords"], *replaces]
        # Only search these words internally. Never return untrusted prose to agents.
        items[name] = {"words": " ".join(terms).casefold(), "replaces": replaces,
                       "verified_build": row.get("verified_build") is True,
                       "flagged": bool(row["advisories"]) or row["archived"]}
    if not items or not -300 <= time.time() - stamp.timestamp() < WEEK:
        raise ValueError("Empty, expired or future-dated Rustyard index")
    return {"generated_at": generated, "total": len(seen), "items": items, "synced": int(time.time())}


def cache_path(home):
    return home / ".local/state/update-apps/rustyard.json"


def read_cache(path):
    if not path.exists():
        return None
    try:
        with path.open("rb") as stream:
            raw = stream.read(LIMIT + 1)
        data = json.loads(raw)
        if (len(raw) > LIMIT or not data["items"] or not isinstance(data["synced"], int)
                or not isinstance(data["total"], int) or not isinstance(data["generated_at"], str)):
            raise ValueError
        for name, item in data["items"].items():
            if (not ID.fullmatch(name) or not isinstance(item["words"], str)
                    or not isinstance(item["replaces"], list) or type(item["flagged"]) is not bool
                    or type(item["verified_build"]) is not bool):
                raise ValueError
        return data
    except (KeyError, ValueError, AttributeError, TypeError, RecursionError) as error:
        raise ValueError("Invalid Rustyard cache. Run update-apps rustyard sync") from error


def refresh(path, write):
    data = normalize(fetch())
    try:
        old = read_cache(path)
    except ValueError:
        old = None
    if old and (data["generated_at"] < old["generated_at"] or len(data["items"]) < len(old["items"]) * 0.8):
        raise ValueError("Rustyard index regressed or shrank unexpectedly")
    if len(json.dumps(data)) > LIMIT:
        raise ValueError("Oversized Rustyard cache")
    write(path, data)
    return data


def due(data):
    return not 0 <= time.time() - data["synced"] < WEEK


def auto_sync(home, write):
    """Called under the updater lock. A missing cache means opt-out."""
    path = cache_path(home)
    try:
        data = read_cache(path)
        if data and due(data):
            refresh(path, write)
            return "refreshed"
    except Exception:
        # Optional provider failure must not change the result of unrelated updates.
        return "refresh failed, check rustyard status"
    return None


def installed(home, binary):
    folders = [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    if binary in ("duckle", "rga-private"):
        folders.insert(0, home / ".local/bin")
    for folder in folders:
        path = folder / binary
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def task_for(query):
    if query in TASKS:
        return query
    if re.search(r"\b(delete|remove|erase|install|удали\w*|удал[яе]\w*|установ\w*|sql|dbt|postgres\w*)\b", query):
        return None
    matches = [task for task, (name, binary, pattern) in TASKS.items()
               if query in (name, binary) or re.search(r"\b(?:" + pattern + r")\b", query)]
    if "table" in matches and "csv-check" in matches:
        matches.remove("csv-check")
    if "files" in matches and len(matches) > 1:
        matches.remove("files")
    if "duplicates" in matches and not re.search(r"файл|фото|картин|file|photo|image|czkawka", query):
        return None
    return matches[0] if len(matches) == 1 else None


def route(home, task, data):
    name, binary, _ = TASKS[task]
    path = installed(home, binary)
    item = data["items"].get(name) if data else None
    if task == "docs" and path:
        path = installed(home, "rga-private")
    if not path:
        state = "missing"
    elif not item or item["flagged"] or not item["verified_build"] or due(data) or task in ("backup", "etl"):
        state = "review"
    else:
        state = "available"
    return {"task": task, "id": name, "path": path, "state": state,
            "verified_build": item["verified_build"] if item else None}


def find(data, query):
    if not data:
        raise ValueError("Run update-apps rustyard sync before searching")
    task = task_for(query)
    preferred = TASKS[task][0] if task else None
    matches = []
    for name, item in data["items"].items():
        if item["flagged"]:
            continue
        if name == query:
            rank = 0
        elif name == preferred:
            rank = 1
        elif query in item["replaces"]:
            rank = 2
        elif all(word in item["words"] for word in query.split()):
            rank = 3
        else:
            continue
        matches.append((rank, not item["verified_build"], name))
    return [{"id": name, "verified_build": not unverified, "page": f"https://rustyard.store/apps/{name}/"}
            for _, unverified, name in sorted(matches)[:8]]


def run(args, home, write):
    path = cache_path(home)
    result = {"kind": "rustyard", "action": args.action}
    if args.action == "sync" and not args.dry_run:
        data = refresh(path, write)
    else:
        data = read_cache(path)
    result["cache"] = ("due" if due(data) else "current") if data else "absent"
    if args.action in ("status", "sync"):
        result.update(total=data["total"] if data else 0, macos=len(data["items"]) if data else 0,
                      generated_at=data["generated_at"] if data else None,
                      synced=data["synced"] if data else None, dry_run=getattr(args, "dry_run", False),
                      tools=[route(home, task, data) for task in TASKS])
    else:
        query = " ".join(args.query).strip().casefold()
        if not query or len(query) > 160:
            raise ValueError("Provide 1 to 160 characters of generic search terms")
        if args.action == "route":
            task = task_for(query)
            result["tool"] = route(home, task, data) if task else None
        else:
            result["matches"] = find(data, query)
    return result


def human_output(data):
    lines = ["Rustyard · " + data["cache"]]
    if data.get("dry_run"):
        lines.append("Preview only. Sync will fetch the public catalog and enable weekly refresh on full updates.")
    if "tools" in data:
        lines.append(f"{data['macos']} macOS / {data['total']} entries")
        if data["synced"]:
            lines.append("Last sync " + datetime.fromtimestamp(data["synced"], timezone.utc).isoformat())
    if "matches" in data:
        lines.extend(f"{m['id']}  {m['page']}" for m in data["matches"])
    for tool in data.get("tools", [data.get("tool")]):
        if tool:
            lines.append(f"{tool['task']}  {tool['id']}  {tool['state']}  {tool['path'] or ''}".rstrip())
    return "\n".join(lines if len(lines) > 1 else lines + ["No single match. Try rustyard find or rustyard status."])
