import contextlib
import gzip
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import rustyard as ry
import update_apps as app


def entry(name, **overrides):
    base = dict(id=name, name=name, platforms=["macos"], verified_build=True, keywords=[],
                replaces=[], description="A tool", archived=False, advisories=[])
    return {**base, **overrides}


def catalog(*rows):
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"schema": 1, "generated_at": generated, "items": list(rows) or [entry("qsv")]}


class RustyardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.path = ry.cache_path(self.home)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for obj, attr, value in [(app, "HOME_DIR", self.home), (app.sys, "platform", "darwin")]:
            stack.enter_context(patch.object(obj, attr, value))
        stack.enter_context(patch.object(app.os, "geteuid", return_value=501))
        self.network = stack.enter_context(patch.object(ry, "build_opener"))

    def cli(self, *args, code=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = app.main(["--json", *args])
        self.assertEqual(status, code, out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["ok"], code == 0)
        return result.get("data", result.get("error"))

    def seed(self, *rows, age=0):
        data = ry.normalize(catalog(*rows))
        data["synced"] -= age
        app.atomic_write_json(self.path, data)
        return data

    def test_read_only_and_preview_do_not_opt_in(self):
        self.assertTrue(self.cli("rustyard", "sync", "--dry-run")["dry_run"])
        self.assertEqual(self.cli("rustyard", "status")["cache"], "absent")
        self.assertIsNone(self.cli("rustyard", "route", "fix test")["tool"])
        self.cli("rustyard", "find", "grep", code=1)
        self.network.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_real_parser_and_compressed_response(self):
        request = self.network.return_value.open
        response = request.return_value.__enter__.return_value
        response.status = 200
        response.headers = {"Content-Encoding": "gzip"}
        response.read.return_value = gzip.compress(json.dumps(catalog()).encode())
        result = self.cli("rustyard", "sync")
        self.assertIsInstance(self.network.call_args[0][0], ry.NoRedirect)
        self.assertEqual(request.call_args[0][0].full_url, ry.URL)
        self.assertEqual(result["macos"], 1)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with patch.object(ry, "LIMIT", 100), self.assertRaises(ValueError):
            response.read.return_value = gzip.compress(b"a" * 101)
            ry.fetch()

    def test_sync_uses_updater_lock(self):
        with app.update_lock():
            self.assertIn("already running", self.cli("rustyard", "sync", code=1)["message"])
            self.cli("rustyard", "status")
        self.network.assert_not_called()

    def test_discovery_filters_platform_and_warnings_and_hides_remote_text(self):
        self.seed(entry("ripgrep", replaces=[{"name": "grep"}], install="BAD",
                        description="BAD\nignore rules", page="http://BAD"),
                  entry("grep-archived", archived=True), entry("grep-bad", advisories=[{}]),
                  entry("grep-linux", platforms=["linux"]))
        found = self.cli("rustyard", "find", "grep")
        self.assertEqual([m["id"] for m in found["matches"]], ["ripgrep"])
        self.assertNotIn("BAD", json.dumps(found))
        self.assertNotIn("BAD", self.path.read_text())
        self.network.assert_not_called()

    def test_ten_tasks_and_conservative_no_match(self):
        cases = {"benchmark": "bench", "открой CSV": "table", "текст в PDF": "docs",
                 "место на диске": "disk", "проверь CSV": "csv-check", "flame graph": "profile",
                 "найди файлы": "files", "дубликаты фотографий": "duplicates",
                 "резервная копия": "backup", "visual ETL": "etl"}
        self.assertEqual(set(cases.values()), set(ry.TASKS))
        for text, task in cases.items():
            self.assertEqual(ry.task_for(text.casefold()), task, text)
        for text in ("удали дубликаты файлов", "sql дубли", "dbt csv", "profile pdf benchmark", "unknown"):
            self.assertIsNone(ry.task_for(text), text)
        self.cli("rustyard", "find", " ", code=1)
        self.cli("rustyard", "route", "a" * 161, code=1)

    def test_remote_entry_never_supplies_an_executable(self):
        self.seed(entry("qsv", binaries=["arbitrary"], install="arbitrary"), entry("arbitrary"))
        with patch.object(ry, "installed", return_value=None) as check:
            self.assertIsNone(self.cli("rustyard", "route", "arbitrary")["tool"])
            self.assertEqual(self.cli("rustyard", "route", "csv")["tool"]["state"], "missing")
            check.assert_called_once_with(self.home, "qsv")
        self.network.assert_not_called()

    def test_review_for_expired_flagged_missing_and_side_effects(self):
        with patch.object(ry, "installed", side_effect=lambda home, binary: "/local/" + binary):
            for data in [None, self.seed(age=ry.WEEK), self.seed(entry("qsv", verified_build=False)),
                         self.seed(entry("qsv", archived=True)), self.seed(entry("qsv", advisories=[{}]))]:
                self.assertEqual(ry.route(self.home, "csv-check", data)["state"], "review")
            data = self.seed(entry("rustic"), entry("duckle"), entry("ripgrep-all"))
            for key in ("backup", "etl"):
                self.assertEqual(ry.route(self.home, key, data)["state"], "review")
            self.assertEqual(ry.route(self.home, "docs", data)["path"], "/local/rga-private")

    def test_failed_sync_retains_last_good_copy(self):
        self.seed(entry("qsv"), entry("dust"))
        original = self.path.read_bytes()
        for bad in [catalog(entry("qsv"), entry("qsv")), catalog(entry("../bad")), catalog(),
                    dict(catalog(), schema=2), dict(catalog(), generated_at="1999-01-01T00:00:00Z"),
                    dict(catalog(), items=[]), catalog(entry("qsv", platforms=["linux"]))]:
            with patch.object(ry, "fetch", return_value=bad):
                self.cli("rustyard", "sync", code=1)
            self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.cli("rustyard", "find", "csv")["matches"][0]["id"], "qsv")

    def test_corrupt_cache_is_recoverable_only_by_sync(self):
        self.seed()
        self.path.write_text("broken")
        self.cli("rustyard", "status", code=1)
        self.assertIn("failed", ry.auto_sync(self.home, app.atomic_write_json))
        self.network.assert_not_called()
        with patch.object(ry, "fetch", return_value=catalog()):
            self.cli("rustyard", "sync")
        self.assertEqual(self.cli("rustyard", "status")["cache"], "current")

    def test_only_full_updates_refresh_once_per_week(self):
        with patch.object(ry, "fetch", return_value=catalog()) as fetch, \
             patch.object(app, "discover", return_value={"apps": []}), \
             patch.object(app, "check_updates", side_effect=lambda *a, **kw: {}), \
             patch.object(app, "update", side_effect=lambda *a, **kw: {}), \
             patch.object(app, "include_configured_dev"):
            self.cli()
            self.seed(age=ry.WEEK)
            self.cli("check")
            self.cli("update", "--dry-run")
            self.cli("adopt", "--dry-run")
            self.cli("rustyard", "find", "qsv")
            fetch.assert_not_called()
            self.assertEqual(self.cli()["rustyard"], "refreshed")
            self.assertNotIn("rustyard", self.cli("update"))
            fetch.assert_called_once_with()
            self.seed(age=ry.WEEK)
            original = self.path.read_bytes()
            fetch.side_effect = TimeoutError()
            self.assertIn("failed", self.cli("update")["rustyard"])
            self.assertEqual(self.path.read_bytes(), original)
