"""Local, read-only discovery for installed and approved agent skills."""

import json
import re
import unicodedata
from collections import defaultdict
from pathlib import Path


STOP_WORDS = frozenset(
    ("a an and for i in of the to with в во для и из как мне на по под с у что это между "
     "навык навыки найди помоги сделать").split()
)
TERM_GROUPS = (
    "release releases релиз релиза релизы релизов выпуск выпуска",
    "review reviews проверка проверки проверку проверить проверь аудит",
    "contrast контраст контраста контрастность контрастности",
    "dark темная темной темную темное темные темный",
    "theme themes тема темы тему тем",
    "retrieval search поиск поиска искать подбери",
    "context contexts контекст контекста контекстом контексту",
    "subagent subagents подагент подагенты подагентов подагента подагентам",
    "evaluation evaluate evaluations eval evals оценка оценку оценки оценить",
    "rag раг",
    "authorization authorisation authz авторизация авторизации полномочия права",
    "access доступ доступа доступом доступы",
    "tenant tenants tenancy клиентами арендаторы арендаторами тенант тенанты тенантами",
    "snapshot snapshots снапшот снапшоты снапшотов снимок снимки снимков",
    "schema schemas схема схемы схем схему",
    "rollback rollbacks откат отката откаты откатить",
    "partition partitions партиция партиции партиций разделы",
)
TERM_ALIASES = {
    word: group.split()[0]
    for group in TERM_GROUPS
    for word in group.split()
}
HEADER_LIMIT = 8192
DESCRIPTION_LIMIT = 1024


def _words(value):
    normalized = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return re.findall(r"[^\W_]+", normalized)


def _terms(words):
    return {TERM_ALIASES.get(word, word) for word in words if word not in STOP_WORDS}


def _description(value):
    clean = "".join(char for char in value if char.isprintable() or char.isspace())
    return " ".join(clean.split())[:180]


def _read_description(home, directory):
    """Read a scalar from local frontmatter without importing a YAML parser."""
    try:
        path = (Path(directory) / "SKILL.md").resolve(strict=True)
        if not path.is_relative_to(home) or not path.is_file():
            return ""
        with path.open("rb") as file:
            lines = file.read(HEADER_LIMIT).decode("utf-8-sig", errors="replace").splitlines()
    except (OSError, RuntimeError, ValueError):
        return ""
    if not lines or lines[0].strip() != "---":
        return ""
    for end, line in enumerate(lines[1:], 1):
        if line.rstrip() in {"---", "..."}:
            break
    else:
        return ""
    for index, line in enumerate(lines[1:end], 1):
        if line.startswith("description:"):
            break
    else:
        return ""

    first = line.partition(":")[2].strip()
    parts = [] if re.fullmatch(r"[|>][0-9+-]*", first) else [first]
    for line in lines[index + 1:end]:
        if line and not line[0].isspace():
            break
        if line.strip() and not line.lstrip().startswith("#"):
            parts.append(line.strip())
    value = " ".join(parts).strip()
    if value.startswith('"') and value.endswith('"'):
        try:
            value = json.loads(value)
        except ValueError:
            value = value[1:-1]
    elif value.startswith("'") and value.endswith("'"):
        value = value[1:-1].replace("''", "'")
    return value[:DESCRIPTION_LIMIT]


def _find(sources, installations, descriptions, query):
    words = _words(query[:512])[:48]
    terms = _terms(words)
    phrase = " ".join(words)
    if not phrase:
        return []

    approved = {source["name"].casefold(): source for source in sources}
    ranked = []
    for key in approved.keys() | installations.keys():
        source = approved.get(key)
        paths, installed_name = installations.get(key, (set(), key))
        name = source["name"] if source else installed_name
        name_words = _words(name)
        label = " ".join(name_words)
        exact = phrase == label
        mentioned = f" {label} " in f" {phrase} "
        configured = source.get("description", "") if source else ""
        local = [descriptions[path] for path in paths]
        description = configured or (local[0] if len(local) == 1 else "")
        fallback = "Multiple local installations" if len(paths) > 1 else "Installed locally"
        triggers = source.get("triggers", []) if source else []
        hints = _terms(_words(" ".join(triggers)))
        score = 4 * len(terms.intersection(_terms(name_words))) + 3 * len(terms.intersection(hints))
        score += max(len(terms.intersection(_terms(_words(value)))) for value in [configured, *local])
        if not mentioned and not score:
            continue

        match = {
            "name": name,
            "description": _description(description or fallback),
            "source": "github" if source else "local",
            "installed": next(iter(paths)) if len(paths) == 1 else None,
        }
        if source:
            match.update({key: source[key] for key in ("repo", "path", "ref", "track") if key in source})
        if len(paths) > 1:
            match["multiple_installations"] = True
        ranked.append(((not exact, not mentioned, -score, name.casefold(), name), match))

    ranked.sort(key=lambda row: row[0])
    return [match for _, match in ranked[:3]]


HOST_ROOTS = {
    "codex": (".codex/skills",),
    "claude": (".claude/skills",),
    "antigravity": (".gemini/config/skills", ".gemini/antigravity/skills"),
    "antigravity-ide": (".gemini/antigravity-ide/skills",),
    "agy": (".gemini/antigravity-cli/skills",),
    "copilot": (".copilot/skills",),
}


def _host_variants(home, name, paths, installs):
    """Recognize gstack's host-specific output, never a name prefix alone."""
    if name != "gstack" and not name.startswith("gstack-"):
        return False
    from skill_updates import GSTACK_RENDERS

    origins = defaultdict(dict)
    for entry in installs:
        root, source = Path(entry["root"]), Path(entry["source"])
        host = entry["host"]
        if (host not in HOST_ROOTS or root not in {home / p for p in HOST_ROOTS[host]}
                or Path(entry["installation"]) != root / "gstack"):
            continue
        try:
            source = source.resolve(strict=True)
            target = (root / name).resolve(strict=True)
            if (str(target) not in paths or not source.is_relative_to(home)
                    or not target.is_relative_to(home)):
                continue
            if name != "gstack" and host in GSTACK_RENDERS:
                if target != source / GSTACK_RENDERS[host] / "skills" / name:
                    continue
            elif name != "gstack" or target != source:
                marker = target / (".source-path" if name == "gstack" else ".gstack-owned")
                if (target != root / name or marker.is_symlink() or not marker.is_file()
                        or marker.stat().st_size > 4096 or marker.read_text().strip() != str(source)):
                    continue
        except (OSError, RuntimeError, ValueError):
            continue
        origins[source][host] = str(target)
    return any(set(hosts.values()) == paths for hosts in origins.values())


def catalog(home, inventory, sources, query=None, *, host=None):
    """Return a local audit, or at most three short matches when querying."""
    paths_by_name = defaultdict(set)
    names = {}
    rows = inventory["skills"]
    if host is not None:
        roots = {str(Path(home) / root) for root in HOST_ROOTS[host]}
        boundary = Path(home).resolve()
        rows = [row for row in rows if row["root"] in roots
                and Path(row["resolved"]).is_relative_to(boundary)]
    for row in rows:
        key = row["name"].casefold()
        paths_by_name[key].add(row["resolved"])
        names.setdefault(key, row["name"])
    if query is not None:
        home = Path(home).resolve()
        if host is not None:
            sources = [source for source in sources if source["name"].casefold() in names]
        installations = {key: (paths, names[key]) for key, paths in paths_by_name.items()}
        descriptions = {path: _read_description(home, path) for path in {row["resolved"] for row in rows}}
        return {"matches": _find(sources, installations, descriptions, query)}

    from skill_updates import digest_tree

    physical = defaultdict(list)
    for row in rows:
        physical[row["resolved"]].append(row)
    entries = []
    for resolved, copies in sorted(physical.items()):
        labels = sorted({row["name"] for row in copies})
        entries.append({"name": labels[0], "names": labels, "resolved": resolved,
                        "paths": sorted({row["path"] for row in copies}),
                        "sources": sorted({row["source"] for row in copies})})

    duplicates, conflicts, variants, digests = [], [], [], {}
    home = Path(home).resolve()
    for key, paths in sorted(paths_by_name.items()):
        if len(paths) < 2:
            continue
        if _host_variants(home, names[key], paths, inventory.get("gstack_installs", [])):
            variants.append({"name": names[key], "resolved": sorted(paths)})
            continue
        by_digest = defaultdict(list)
        for resolved in sorted(paths):
            if resolved not in digests:
                path = Path(resolved)
                try:
                    digests[resolved] = digest_tree(path) if path.resolve().is_relative_to(home) else None
                except (OSError, RuntimeError, ValueError):
                    digests[resolved] = None
            by_digest[digests[resolved]].append(resolved)
        for digest, matches in by_digest.items():
            if digest is not None and len(matches) > 1:
                duplicates.append({"name": names[key], "resolved": matches})
        if len(by_digest) > 1 or None in by_digest:
            conflicts.append({"name": names[key], "resolved": sorted(paths)})

    return {
        "counts": {"entries": len(rows), "unique_directories": len(entries),
                   "approved_sources": len(sources), "duplicate_groups": len(duplicates),
                   "host_variants": len(variants), "conflicts": len(conflicts)},
        "host_variants": variants,
        "entries": entries,
        "sources": sorted(sources, key=lambda source: source["name"].casefold()),
        "duplicates": duplicates,
        "conflicts": conflicts,
    }
