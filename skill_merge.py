"""Three-way merges of verified skill trees. Only the private staging tree is written."""

import difflib
import re
import shutil
import stat
import unicodedata


def conflict(path):
    raise ValueError(f"Merge conflict in {path}. Local copy kept.")


def choose(base, local, incoming, path):
    if local == base:
        return incoming
    if incoming == base or local == incoming:
        return local
    conflict(path)


def merge_text(base, local, incoming, path):
    # Only combine disjoint edits against the same original line coordinates.
    # In particular, a new field can follow a locally removed metadata block.
    lines = []
    for data in (base, local, incoming):
        if len(data) > 1024 * 1024 or b"\0" in data:
            conflict(path)
        data.decode("utf-8")
        lines.append(data.splitlines(keepends=True))
    original, left, right = lines
    if len(original) * max(len(left), len(right)) > 16_000_000:
        raise ValueError(f"File too large for a safe line merge in {path}. Local copy kept.")
    edits = set()
    for variant in (left, right):
        matcher = difflib.SequenceMatcher(None, original, variant, autojunk=False)
        for op, start, end, i, j in matcher.get_opcodes():
            if op == "replace" and end - start == j - i:
                # A shared change may be next to a second, independent edit.
                for offset, line in enumerate(variant[i:j]):
                    edits.add((start + offset, start + offset + 1, line))
            elif op != "equal":
                edits.add((start, end, b"".join(variant[i:j])))
    merged, cursor, insertion = [], 0, None
    for start, end, text in sorted(edits):
        if start < cursor or (start == end and start == insertion):
            conflict(path)
        merged.extend(original[cursor:start])
        if merged and not merged[-1].endswith((b"\r", b"\n")) and (text or end < len(original)):
            conflict(path)
        if text:
            if end < len(original) and not text.endswith((b"\r", b"\n")):
                conflict(path)
            merged.append(text)
        insertion = start if start == end else None
        cursor = end
    merged.extend(original[cursor:])
    return b"".join(merged)


def entries(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Merge needs a verified source directory")
    files = {}
    for item in root.rglob("*"):
        rel = item.relative_to(root)
        if item.is_symlink() or ".git" in rel.parts or not (item.is_file() or item.is_dir()):
            raise ValueError(f"Unsafe merge path {rel}. Local copy kept.")
        files[rel] = item
    return files


def merge_tree(base, local, incoming, output):
    trees = [entries(root) for root in (base, local, incoming)]
    output.mkdir(mode=0o700)
    seen = set()
    for path in sorted(set().union(*trees)):
        key = unicodedata.normalize("NFC", str(path)).casefold()
        if key in seen:
            conflict(path)
        seen.add(key)
        nodes = [tree.get(path) for tree in trees]
        dest = output / path
        if any(node and node.is_dir() for node in nodes):
            if any(node and node.is_file() for node in nodes):
                conflict(path)
            if choose(*(bool(node) for node in nodes), path):
                if not dest.parent.is_dir():
                    conflict(path)
                dest.mkdir(mode=0o700)
            continue
        if any(node and node.stat().st_size > 16 * 1024 * 1024 for node in nodes):
            raise ValueError(f"File too large for automatic merge in {path}")
        modes = [stat.S_IMODE(node.stat().st_mode) if node else None for node in nodes]
        execute = choose(*(None if mode is None else mode & 0o111 for mode in modes), path)
        data = [node.read_bytes() if node else None for node in nodes]
        if None not in data and len(set(data)) == 3:
            content = merge_text(*data, path)
        else:
            content = choose(*data, path)
        if content is None:
            continue
        if not dest.parent.is_dir() or execute is None:
            conflict(path)
        original = nodes[1] or nodes[2]
        shutil.copy2(original, dest)
        if content != (data[1] if nodes[1] else data[2]):
            dest.chmod(0o600)
            dest.write_bytes(content)
        dest.chmod((stat.S_IMODE(original.stat().st_mode) & 0o666) | execute)
    md = output / "SKILL.md"
    if not md.is_file():
        conflict("SKILL.md")
    text = md.read_text(encoding="utf-8")
    if not text.strip() or re.search(r"^<<<<<<< .*?^=======\r?$.*?^>>>>>>> ", text, re.M | re.S):
        conflict("SKILL.md")
    if (local / "SKILL.md").read_text(encoding="utf-8").splitlines()[:1] == ["---"]:
        lines = text.splitlines()
        if lines[:1] != ["---"] or "---" not in lines[1:]:
            conflict("SKILL.md header")
        header = lines[1:lines.index("---", 1)]
        keys = [line.split(":", 1)[0] for line in header if re.match(r"^[\w-]+:", line)]
        if len(set(keys)) != len(keys) or not {"name", "description"} <= set(keys):
            conflict("SKILL.md header")
