"""Human terminal views. No package manager or network calls."""

import contextlib
import os
import re
import shutil
import subprocess
import sys
import unicodedata

import app_channels


def interactive():
    return (sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
            and shutil.get_terminal_size().columns >= 26)


@contextlib.contextmanager
def checking(enabled):
    """Show a single temporary status while waiting for remote checks."""
    if not (enabled and interactive() and sys.stderr.isatty()):
        yield
        return
    message = "  Checking for updates..."
    print(message, end="", file=sys.stderr, flush=True)
    try:
        yield
    finally:
        print("\r" + " " * len(message) + "\r", end="", file=sys.stderr, flush=True)


def safe_line(value):
    """Keep column padding, but never interpret metadata as terminal instructions."""
    return "".join(c if c.isprintable() else " " for c in str(value))


def plain_line(value, *, file=None):
    print(safe_line(value), file=file)


def clean(value):
    return " ".join(safe_line(value).split())


def cell_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def cells(text):
    return sum(map(cell_width, text))


def wrap(text, width):
    """Preserve table spacing on lines that fit. Split even long paths safely."""
    if cells(text) <= width:
        yield text
        return
    line = ""
    used = 0
    for char in text:
        size = cell_width(char)
        if used + size > width:
            left, gap, right = line.rpartition(" ")
            if gap and left.strip():
                yield left.rstrip()
                line = right
            else:
                yield line.rstrip()
                line = ""
            used = cells(line)
        if line or char != " ":
            line += char
            used += size
    if line:
        yield line


def chartli_bars(executable, counts, columns):
    """Chartli scales each series independently. Give all of them the same bounds."""
    labels, values = list(counts), list(counts.values())
    ceiling = max(values, default=0)
    if not ceiling or len(labels) < 2:
        return []
    label_width = max(map(len, labels))
    width = min(20, columns - label_width - len(str(ceiling)) - 8)
    if width < 8:
        return []
    rows = [[0] * len(values), [ceiling] * len(values), values]
    numbers = "".join(" ".join(map(str, row)) + "\n" for row in rows)
    try:
        result = subprocess.run(
            [executable, "--type", "bars", "--width", str(width),
             "--series-labels", ",".join(labels), "--data-labels"],
            input=numbers, capture_output=True, encoding="utf-8", timeout=2,
            cwd=os.path.abspath(os.sep),
            env={"PATH": os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p)),
                 "NO_COLOR": "1"},
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return []
    if result.returncode:
        return []
    bars = {}
    for line in result.stdout.splitlines():
        fields = [field.strip() for field in line.split("|")]
        if len(fields) == 3 and fields[0] in counts:
            label, bar, value = fields
            if (value != str(counts[label]) or len(bar) > width
                    or not re.fullmatch(r"[█▓▒░■□]*", bar)):
                return []
            bars[label] = bar
    if len(bars) != len(labels):
        return []
    return [(label.ljust(label_width), bars[label].ljust(width), str(counts[label]))
            for label in labels]


def target_version(entry):
    return (entry.get("current_version") or entry.get("newVersion")
            or entry.get("latestVersion") or entry.get("latest"))


def versions(entry):
    name = entry.get("name") or entry.get("displayName") or entry.get("adamID", "App")
    old = entry.get("installed_versions") or entry.get("installed_version") or entry.get("installed") or entry.get("version")
    if isinstance(old, list):
        old = ", ".join(map(str, old))
    new = target_version(entry)
    change = f"{old} → {new}" if old and new else new or old or "Update available"
    return clean(name), clean(change)


class Report:
    """Group results by what the user needs to do, independently of run order."""

    def __init__(self):
        self.failures = []
        self.review = []
        self.available = []
        self.done = []
        self.notes = []
        self.groups = {}

    def checks(self, data):
        groups = {}
        direct = []
        verified = False
        for item in data["checks"]:
            source = item["source"]
            if source == "homebrew-candidate":
                if item.get("update_available") or item.get("update_unconfirmed"):
                    self.review.append("Check separately · " + item["name"] + " — " +
                                       (item.get("reason") or versions(item)[1]))
                continue
            if source == "managed-cask":
                if item.get("update_available"):
                    groups.setdefault("Brew casks", []).append(item)
                continue
            if item.get("review_required"):
                self.review.append(item["name"] + " · " + versions(item)[1] + " — release ordering needs review")
                continue
            verified = True
            if source == "homebrew":
                groups["Brew formulae"] = item["outdated"].get("formulae", [])
                groups["Brew casks"] = list(item["outdated"].get("casks", []))
            elif source == "app-store":
                groups["App Store"] = item["outdated"]
            elif item.get("update_available"):
                direct.append(item)
        groups["Direct apps"] = direct
        self.groups = {name: entries for name, entries in groups.items() if entries}
        if not self.groups and not data.get("errors") and not self.review and not self.available:
            if verified:
                self.done.append("Managed apps up to date")
            else:
                self.review.append("No managed app checks completed")

    def results(self, data):
        labels = {"homebrew-formulae": "Homebrew packages", "homebrew-casks": "Homebrew apps",
                  "homebrew": "Homebrew", "app-store": "App Store"}
        completed = []
        current = 0
        for item in data["results"]:
            name = labels.get(item["name"], item["name"])
            status = item["status"]
            reason = item.get("reason")
            if status == "failed":
                if not reason and "exit_code" in item:
                    reason = f"exit {item['exit_code']}"
                self.failures.append(name + (" — " + reason if reason else ""))
            elif status == "action_required":
                if item.get("installed") and item.get("latest"):
                    name += " · " + versions(item)[1]
                self.review.append(name + (" — " + reason if reason else ""))
                if item.get("installer_directory"):
                    self.notes.append("Installer files · " + item["installer_directory"])
            elif status == "completed":
                completed.append(name)
            elif status in ("current", "already_managed"):
                current += 1
            elif status == "vendor_managed":
                continue
            elif status in ("updated", "repaired", "adopted"):
                detail = reason or item.get("version")
                self.done.append(f"{status.capitalize()} · {name}" + (f" · {detail}" if detail else ""))
            else:
                self.notes.append(name + " · " + status.replace("_", " ") + (" — " + reason if reason else ""))
        if completed:
            self.done.append("Completed · " + ", ".join(completed))
        elif current:
            self.done.append(f"Already current · {current}")
        other = len(data.get("vendor_managed", []))
        if other:
            self.notes.append(f"{other} {'app uses' if other == 1 else 'apps use'} other channels · update-apps list")

    def inventory(self, data):
        labels = {"app-store": "Mac App Store", "homebrew": "Homebrew", "github": "GitHub",
                  "homebrew-candidate": "Homebrew candidates", "vendor": "Vendor updater",
                  "macos": "macOS", "app-store-ios": "iOS apps · outside MAS"}
        for app in data["apps"]:
            source = app["source"]
            self.groups.setdefault(labels.get(source, source.title()), []).append(app)
        count = len(data["apps"])
        self.notes.append(f"{count} installed app{'s' if count != 1 else ''}")

    def show(self, data):
        if not interactive():
            return False
        self.width = min(84, shutil.get_terminal_size().columns)
        self.color = "NO_COLOR" not in os.environ
        if "checks" in data:
            title = "Check"
            self.checks(data)
        elif "results" in data:
            title = "Update"
            self.results(data)
        elif "apps" in data:
            title = "Coverage"
            self.inventory(data)
        else:
            return False
        notice = app_channels.native_notice(data)
        if notice:
            self.notes.append(notice)
        for error in data.get("errors", []):
            if isinstance(error, dict):
                error = f"{error['source']} check failed — {error['error']}"
            self.failures.append(error)
        if not any((self.groups, self.done, self.available, self.failures, self.review, self.notes)):
            self.notes.append("No results reported")
        header = f"update-apps  /  {title}"
        rule = "─" * (self.width - len(header) - 5)
        print("  " + self.paint(header, "1") + ("  " + rule if rule else ""))
        for symbol, label, items, color in (("×", "Failed", self.failures, "31"),
                                            ("!", "Needs attention", self.review, "33")):
            if items:
                self.row(symbol, label, color)
                for item in items:
                    self.detail(clean(item))
        if self.groups and "checks" in data:
            count = sum(map(len, self.groups.values()))
            self.row("↑", f"{count} app update{'s' if count != 1 else ''} available", "36")
            self.table(check=True)
        for symbol, items, color in (("↑", self.available, "36"), ("✓", self.done, "32"),
                                     ("·", self.notes, "")):
            for item in items:
                self.row(symbol, clean(item), color)
        if "apps" in data:
            self.table(check=False)
        if "checks" in data and (self.groups or self.available) and not (self.failures or self.review):
            self.row("›", "Run update-apps to apply updates", "1")
        return True

    def paint(self, text, code):
        return f"\033[{code}m{text}\033[0m" if self.color and code else text

    def row(self, symbol, text, color):
        for line in wrap(text, self.width - 5):
            style = "1" if color in ("31", "33", "1") else ""
            print("  " + self.paint(symbol, color) + "  " + self.paint(line, style))
            symbol = " "

    def detail(self, text, indent=7):
        for line in wrap(text, self.width - indent):
            print(" " * indent + line)

    def table(self, check):
        counts = {name: len(entries) for name, entries in self.groups.items()}
        bars = {}
        if check and len(counts) > 1 and self.width >= 40:
            executable = shutil.which("chartli")
            if executable and os.path.isabs(executable):
                bars = {name.strip(): bar.rstrip() for name, bar, _ in
                        chartli_bars(executable, counts, self.width - 5)}
        label_width = max((cells(name) for name in counts), default=0)
        number_width = len(str(max(counts.values(), default=0)))
        groups = {}
        for name, entries in self.groups.items():
            rows = []
            visible = entries[:5] if check else entries
            for item in visible:
                if check:
                    rows.append(versions(item))
                    continue
                value = clean(item["version"])
                if item["source"] not in ("app-store", "app-store-ios", "macos"):
                    value += " · " + clean(app_channels.channel(item))
                rows.append((clean(item["name"]), value))
            groups[name] = rows
        longest = max((cells(key) for rows in groups.values() for key, _ in rows), default=0)
        column = min((self.width - 7) // 2, longest)
        hidden = 0
        for name, rows in groups.items():
            label = clean(name)
            heading = label + " " * (label_width - cells(label)) + f"  {counts[name]:>{number_width}}"
            if cells(heading) > self.width - 5:
                heading = f"{label} · {counts[name]}"
            bar = "  " + self.paint(bars[name], "36") if bars.get(name) else ""
            for line in wrap(heading, self.width - 5):
                print("     " + self.paint(line, "1") + bar)
            hidden += counts[name] - len(rows)
            for key, value in rows:
                padding = max(2, column - cells(key) + 2)
                if cells(key) + padding + cells(value) <= self.width - 7:
                    self.detail(key + " " * padding + value)
                elif cells(key) + cells(value) + 2 <= self.width - 7:
                    self.detail(key + "  " + value)
                else:
                    self.detail(key)
                    self.detail(value, indent=9)
        if hidden:
            self.detail(f"+{hidden} more · update-apps check --plain")
