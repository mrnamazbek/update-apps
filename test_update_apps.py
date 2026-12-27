import contextlib
import io
import json
import os
import plistlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import update_apps as app


class AppUpdaterTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

        skills = patch.object(app.skill_updates, "manage", return_value={"results": [], "broken": [], "untracked": []})
        skills.start()
        self.addCleanup(skills.stop)

    def bundle(self, name, identifier, version):
        bundle = self.root / (name + ".app")
        (bundle / "Contents").mkdir(parents=True)
        with (bundle / "Contents/Info.plist").open("wb") as handle:
            plistlib.dump({"CFBundleIdentifier": identifier, "CFBundleShortVersionString": version}, handle)
        return bundle

    def forti_response(self, version, host="filestore.fortinet.com"):
        response = Mock()
        response.geturl.return_value = "https://" + host + "/forticlient/downloads/FortiClientVPN_" + version + "_OnlineInstaller.dmg"
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    @staticmethod
    def inventory_responses(brew='{"casks": [], "formulae": []}', store=""):
        # Match the request, since either worker may reach capture first.
        replies = {
            ("brew", "info", "--json=v2", "--installed"): brew,
            ("mas", "list", "--json"): store,
        }
        return lambda args: replies[tuple(args)]

    def test_inventory_reads_overlap_and_app_store_ownership_wins(self):
        self.bundle("Stats", "eu.exelban.Stats", "3.0.23")
        brew = {"casks": [{"token": "stats", "artifacts": [{"app": ["Stats.app"]}]}]}
        reply = self.inventory_responses(json.dumps(brew), json.dumps([{"bundleID": "eu.exelban.Stats"}]))
        both_started = threading.Barrier(2, timeout=5)

        def read(args):
            both_started.wait()
            return reply(args)

        with patch.object(app, "HOME_DIR", self.root), \
                patch.object(app, "APP_DIRS", (self.root, self.root / "absent")), \
                patch.object(app, "capture", side_effect=read) as capture:
            inventory = app.discover()
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(inventory["apps"][0]["source"], "app-store")
        self.assertEqual(inventory["homebrew_casks"], ["stats"])

    def test_only_json_list_needs_formula_metadata(self):
        self.bundle("Stats", "eu.exelban.Stats", "3.0")
        casks = [{"token": "stats", "artifacts": [{"app": ["Stats.app"]}]}]
        full = ["brew", "info", "--json=v2", "--installed"]
        replies = {
            tuple(full): json.dumps({"casks": casks, "formulae": [{"name": "python"}]}),
            (*full, "--cask"): json.dumps({"casks": casks, "formulae": []}),
            ("mas", "list", "--json"): "[]",
        }
        with patch.object(app.sys, "platform", "darwin"), patch.object(app, "HOME_DIR", self.root), \
                patch.object(app, "APP_DIRS", (self.root, self.root / "absent")), \
                patch.object(app, "capture", side_effect=lambda args: replies[tuple(args)]) as capture:
            for args in (["list", "--plain"], ["--json", "resolve", "Stats"], ["list", "--json"]):
                with self.subTest(args=args), contextlib.redirect_stdout(io.StringIO()) as out:
                    capture.reset_mock()
                    self.assertEqual(app.main(args), 0)
                    if args == ["list", "--json"]:
                        capture.assert_any_call(full)
                        data = json.loads(out.getvalue())["data"]
                        self.assertEqual(data["homebrew_formulae"], ["python"])
                        self.assertEqual(data["homebrew_casks"], ["stats"])
                    else:
                        capture.assert_any_call(full + ["--cask"])
                        if "resolve" in args:
                            self.assertEqual(json.loads(out.getvalue())["data"]["matches"][0]["source"], "homebrew")

    def test_cask_only_scan_requires_explicit_cask_inventory(self):
        with patch.object(app, "HOME_DIR", self.root), patch.object(app, "APP_DIRS", (self.root,)), \
                patch.object(app, "capture", side_effect=lambda args: "[]" if args[0] == "mas" else "{}"):
            with self.assertRaisesRegex(RuntimeError, "Invalid Homebrew inventory"):
                app.discover(include_formulae=False)

    def test_inventory_errors_keep_homebrew_first_when_mas_fails_first(self):
        store_started = threading.Event()

        def fail(args):
            if args[0] == "mas":
                store_started.set()
                raise RuntimeError("MAS unavailable")
            if not store_started.wait(timeout=5):
                raise AssertionError("MAS inventory was never requested")
            raise RuntimeError("Homebrew unavailable")

        with patch.object(app.sys, "platform", "darwin"), patch.object(app, "HOME_DIR", self.root), \
                patch.object(app, "APP_DIRS", (self.root, self.root / "absent")), \
                patch.object(app, "capture", side_effect=fail), contextlib.redirect_stdout(io.StringIO()) as out:
            code = app.main(["--json", "list"])
        result = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["message"], "Homebrew unavailable")

    def test_installed_insomnia_resolves_to_keep_awake_project(self):
        bundle = self.bundle("Insomnia", "com.kgarg.insomnia", "0.1.0")
        with patch.object(app, "APP_DIRS", (self.root, self.root / "absent")), \
                patch.object(app, "capture", side_effect=self.inventory_responses()):
            inventory = app.discover()
        self.assertEqual(inventory["apps"][0]["source"], "github")
        self.assertEqual(inventory["apps"][0]["updater"], "insomnia-keep-awake")
        self.assertEqual(app.app_info(bundle)["bundle_id"], "com.kgarg.insomnia")
        self.assertNotIn("com.kgarg.insomnia", app.BREW_APPS)

    def test_app_store_receipt_takes_precedence_over_homebrew_candidate(self):
        bundle = self.bundle("Stats", "eu.exelban.Stats", "3.0.23")
        receipt = bundle / "Contents/_MASReceipt"
        receipt.mkdir()
        (receipt / "receipt").touch()
        with patch.object(app, "APP_DIRS", (self.root, self.root / "absent")), \
                patch.object(app, "capture", side_effect=self.inventory_responses()):
            inventory = app.discover()
        self.assertEqual(inventory["apps"][0]["source"], "app-store")

    def test_mas_ndjson_and_empty_results(self):
        self.assertEqual(app.json_lines('{"adamID":1}\n{"adamID":2}\n'), [{"adamID": 1}, {"adamID": 2}])
        self.assertEqual(app.json_lines(""), [])

    def test_fortinet_documented_lower_number_is_newer(self):
        with patch.object(app.urllib.request, "urlopen", return_value=self.forti_response("7.4.3.4323")):
            result = app.forti_status({"name": "FortiClient", "version": "7.4.3.6667"})
        self.assertTrue(result["update_available"])
        self.assertFalse(result["review_required"])

    def test_fortinet_unknown_lower_build_requires_review(self):
        with patch.object(app.urllib.request, "urlopen", return_value=self.forti_response("7.4.3.1000")):
            result = app.forti_status({"name": "FortiClient", "version": "7.4.3.4323"})
        self.assertFalse(result["update_available"])
        self.assertTrue(result["review_required"])

    def test_fortinet_redirect_to_another_vendor_is_rejected(self):
        with patch.object(app.urllib.request, "urlopen", return_value=self.forti_response("7.4.3.4323", "example.com")):
            with self.assertRaisesRegex(RuntimeError, "unexpected host"):
                app.forti_status({"name": "FortiClient", "version": "7.4.3.6667"})

    def test_older_manual_app_is_not_forcibly_replaced(self):
        data = {"casks": [{"version": "3.0.24", "artifacts": [{"app": ["Stats.app"]}]}]}
        installed = {"name": "Stats", "path": "/Applications/Stats.app", "version": "3.0.23", "updater": "stats"}
        with patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute") as execute:
            result = app.safe_adopt(installed)
        self.assertEqual(result["status"], "action_required")
        execute.assert_not_called()

    def test_native_packages_are_not_run_during_adoption(self):
        data = {"casks": [{"version": "1", "artifacts": [{"app": ["Tool.app"]}, {"pkg": ["Install.pkg"]}]}]}
        installed = {"name": "Tool", "path": "/Applications/Tool.app", "version": "1", "updater": "tool"}
        with patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute") as execute:
            result = app.safe_adopt(installed)
        self.assertEqual(result["status"], "action_required")
        execute.assert_not_called()

    def test_matching_adoption_uses_adopt_without_force(self):
        data = {"casks": [{"version": "3.0.23", "artifacts": [{"app": ["Stats.app"]}]}]}
        installed = {"name": "Stats", "path": "/Applications/Stats.app", "version": "3.0.23", "updater": "stats"}
        with patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute", return_value=0) as execute:
            self.assertEqual(app.safe_adopt(installed)["status"], "adopted")
        execute.assert_called_once_with(["brew", "install", "--cask", "--adopt", "stats"])

    def test_dry_run_never_runs_update_or_adoption(self):
        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app, "discover", return_value={}), patch.object(app, "check_updates", return_value={"checks": [], "errors": []}), patch.object(app, "update") as update, contextlib.redirect_stdout(output):
            code = app.main(["--json", "update", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())["ok"])
        update.assert_not_called()

    def test_skill_catalog_and_find_are_read_only(self):
        skill = self.root / ".codex/skills/scientific-visualization"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: scientific-visualization\ndescription: Draw thesis figures.\n---\n"
            "Full instructions should only be read after selection.\n"
        )
        config = self.root / ".config/update-apps/skill-sources.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"version": 1, "sources": [{
            "name": "scientific-visualization", "repo": "example/skills",
            "path": "skills/scientific-visualization", "ref": "HEAD",
            "description": "Draw thesis figures", "triggers": ["графики диссертации"],
        }]}))

        def run(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(app.main(["--json", "skills", *args]), 0)
            return json.loads(out.getvalue())["data"]

        with patch.object(app.sys, "platform", "darwin"), patch.object(app, "HOME_DIR", self.root), \
                patch.object(app, "discover") as discover, patch.object(app, "update_lock") as lock:
            catalog = run("catalog")
            search = run("find", "графики", "диссертации")
            scoped = run("find", skill.name, "--host", "codex")
            self.assertEqual(scoped["matches"][0]["installed"], str(skill.resolve()))
            self.assertEqual(run("find", "--host", "codex", skill.name), scoped)
            self.assertEqual(run("find", skill.name, "--host", "claude")["matches"], [])
            discover.assert_not_called()
            lock.assert_not_called()
        self.assertTrue(any(entry["name"] == skill.name for entry in catalog["entries"]))
        self.assertEqual([item["name"] for item in search["matches"]], [skill.name])
        self.assertNotIn("Full instructions", json.dumps(search))

    def test_skill_inventory_does_not_require_app_store_discovery(self):
        output = io.StringIO()
        data = {"counts": {"entries": 1, "roots": 1}, "skills": [], "broken": [], "untracked": []}
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.skill_updates, "manage", return_value=data), patch.object(app, "discover") as discover, contextlib.redirect_stdout(output):
            code = app.main(["--json", "skills", "list"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["data"]["kind"], "skills")
        discover.assert_not_called()

    def test_broken_skill_links_report_partial_completion(self):
        output = io.StringIO()
        data = {"counts": {"entries": 0, "roots": 1}, "results": [], "broken": [{"path": "/missing"}], "untracked": []}
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), patch.object(app, "HOME_DIR", self.root), patch.object(app.skill_updates, "manage", return_value=data), contextlib.redirect_stdout(output):
            code = app.main(["--json", "skills", "update"])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_unified_update_includes_skill_sources_once(self):
        with patch.object(app, "discover", return_value={"apps": []}) as discover, \
                patch.object(app, "execute", return_value=0) as execute, \
                patch.object(app.skill_updates, "manage", return_value={"results": [], "broken": [], "untracked": []}) as manage:
            result = app.update({"apps": []})
        discover.assert_called_once_with(include_formulae=False)
        execute.assert_any_call(["brew", "upgrade", "--formula"])
        manage.assert_called_once_with("update", app.HOME_DIR, verbose=False)
        self.assertEqual(result["results"][-1]["name"], "agent-skills")

    def test_unified_output_shows_skill_source_failure_reason(self):
        data = {"results": [{"name": "agent-skills", "status": "action_required",
                             "reason": "1 action required", "details": {"results": [
                                 {"name": "antigravity catalog", "status": "action_required", "reason": "Cached Git object fetch failed"},
                                 {"name": "custom", "path": "/skills/custom", "status": "action_required", "reason": "Customized skill preserved"},
                             ]}}]}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app.human_output(data)
        self.assertIn("antigravity catalog — Cached Git object fetch failed", output.getvalue())
        self.assertIn("Skills · 1 — Customized skill preserved", output.getvalue())
        self.assertNotIn("/skills/custom", output.getvalue())

    def test_chartli_uses_one_scale_for_counts_and_keeps_only_bar_rows(self):
        result = Mock(returncode=0, stdout="Chartli banner\n\nFormulae |████| 8\nCasks    |█   | 2\n")
        with patch.object(app.subprocess, "run", return_value=result) as run:
            bars = app.chartli_bars("/bin/chartli", {"Formulae": 8, "Casks": 2}, 80)
        self.assertEqual(run.call_args.kwargs["input"], "0 0\n8 8\n8 2\n")
        self.assertEqual(run.call_args.args[0][0], "/bin/chartli")
        self.assertEqual(bars[0][1].strip(), "████")
        self.assertEqual(bars[1][1].strip(), "█")
        self.assertEqual([row[2] for row in bars], ["8", "2"])

    def test_chart_summaries_use_confirmed_pending_counts_and_skill_exceptions(self):
        data = {"checks": [
            {"source": "homebrew", "outdated": {"formulae": [{}], "casks": [{}, {}]}},
            {"source": "github", "update_available": True},
            {"source": "fortinet", "update_available": False},
            {"source": "homebrew-candidate", "update_available": True},
        ], "skills": {"results": [{"status": "current"}, {"status": "action_required"}],
                      "broken": [{"path": "/missing"}]}}
        self.assertEqual(list(app.chart_sections(data)), [
            ("Updates found", {"Brew formulae": 1, "Brew casks": 2, "Direct apps": 1}),
            ("Agent skills", {"Needs review": 1, "Broken links": 1}),
        ])

    def test_chart_output_selection_preserves_plain_and_json_modes(self):
        data = {"checks": [], "errors": [], "adoption_candidates": [], "vendor_managed": []}
        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app, "discover", return_value={}), patch.object(app, "check_updates", return_value=data), patch.object(app, "check_panel") as chart, contextlib.redirect_stdout(output):
            self.assertEqual(app.main(["check"]), 0)
            self.assertEqual(app.main(["check", "--plain"]), 0)
            self.assertEqual(app.main(["check", "--json"]), 0)
        chart.assert_called_once_with(data)
        self.assertEqual(json.loads(output.getvalue().splitlines()[-1]), {"ok": True, "data": data})

    def test_compact_check_reports_provider_failures_without_a_success_claim(self):
        data = {"checks": [], "adoption_candidates": [], "vendor_managed": [],
                "errors": [{"source": "homebrew", "error": "Unavailable"},
                           {"source": "agent-skills", "error": "1 action required"}],
                "skills": {"results": [{"name": "antigravity catalog", "status": "action_required",
                                        "reason": "Source unavailable"}]}}
        output = io.StringIO()
        output.isatty = lambda: True
        with contextlib.redirect_stdout(output), patch.dict(app.os.environ, {"TERM": "xterm", "NO_COLOR": "1"}):
            self.assertTrue(app.check_panel(data))
            app.human_output(data, compact=True)
        text = output.getvalue()
        self.assertIn("homebrew check failed — Unavailable", text)
        self.assertIn("antigravity catalog — Source unavailable", text)
        self.assertNotIn("1 to review", text)
        self.assertNotIn("Managed apps up to date", text)
        self.assertNotIn("1 action required", text)

    def test_skill_panel_separates_protected_edits_from_provider_and_broken_links(self):
        reason = "Upstream changed, local edits kept. Merge needed."
        results = [{"name": str(i), "path": f"/private/skills/{i}", "status": "action_required",
                    "reason": reason} for i in range(58)]
        results.append({"name": "gstack", "status": "action_required", "reason": "Broken instruction links"})
        data = {"results": results, "broken": [{"path": "/a/qa"}, {"path": "/b/qa"}]}
        report = app.ui.Report()
        app.skill_panel(report, data)
        self.assertIn("Skills · 58 — " + reason, report.review)
        self.assertIn("gstack — Broken instruction links", report.review)
        self.assertIn("Skills · 2 broken links · qa", report.review)
        self.assertEqual(len(report.review), 3)
        self.assertNotIn("Managed skills up to date", report.done)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app.human_output({"results": [{"name": "agent-skills", "status": "action_required", "details": data}]})
        self.assertEqual(output.getvalue().count(reason), 1)
        self.assertNotIn("/private/", output.getvalue())

    def test_plain_check_distinguishes_skill_review_from_provider_failure(self):
        skills = {"results": [{"name": "catalog", "status": "action_required", "reason": "Source unavailable"}]}
        summary = app.skill_updates.summary(skills)
        data = {"checks": [], "adoption_candidates": [], "vendor_managed": [], "skills": skills,
                "errors": [{"source": "homebrew", "error": "Inventory unavailable"},
                           {"source": "agent-skills", "error": summary}]}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            app.human_output(data, detailed=True)
        text = output.getvalue()
        self.assertEqual(text.count(summary), 1)
        self.assertIn("Agent skills: " + summary, text)
        self.assertIn("catalog — Source unavailable", text)
        self.assertIn("Inventory unavailable", text)

    def test_conflict_identifies_skill_and_file_without_expanding_private_path(self):
        data = {"results": [{"status": "action_required", "name": "airflow", "path": "/private/skills/airflow",
                             "reason": "Merge conflict in SKILL.md. Local copy kept."}]}
        warnings = list(app.skill_warnings(data))
        self.assertEqual(len(warnings), 1)
        self.assertIn("airflow", warnings[0])
        self.assertIn("SKILL.md", warnings[0])
        self.assertNotIn("/private", warnings[0])

    def test_skill_review_groups_repeat_reasons_and_keeps_details_available(self):
        data = {"counts": {"entries": 2, "roots": 1}, "broken": [{"path": "/broken"}],
                "results": [{"name": name, "path": f"/skills/{name}", "status": "action_required",
                             "reason": "Local edits"} for name in ("one", "two")]}
        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.skill_updates, "manage", return_value=data) as manage, contextlib.redirect_stdout(output):
            self.assertEqual(app.main(["skills", "check"]), 2)
            self.assertIn("2 — Local edits", output.getvalue())
            self.assertNotIn("/skills/one", output.getvalue())
            output.seek(0)
            output.truncate()
            self.assertEqual(app.main(["skills", "check", "--verbose"]), 2)
        manage.assert_called_with("check", app.HOME_DIR, verbose=True)
        self.assertIn("/skills/one", output.getvalue())
        self.assertIn("/broken", output.getvalue())

    def test_current_terminal_check_shows_panel_without_empty_charts_or_current_versions(self):
        data = {"checks": [{"source": "github", "name": "DuoBar", "installed": "1.4.1",
                            "latest": "1.4.1", "update_available": False}],
                "errors": [], "skills": {"results": [{"status": "current"}]}}
        output = io.StringIO()
        output.isatty = lambda: True
        with contextlib.redirect_stdout(output), patch.dict(app.os.environ, {"TERM": "xterm", "NO_COLOR": "1"}), patch.object(app, "chartli_bars") as bars:
            self.assertTrue(app.check_panel(data))
            app.human_output(data, compact=True)
        bars.assert_not_called()
        self.assertIn("Managed apps up to date", output.getvalue())
        self.assertIn("Managed skills up to date", output.getvalue())
        self.assertNotIn("DuoBar", output.getvalue())

    def test_missing_or_failed_chartli_leaves_update_details_visible(self):
        data = {"kind": "skills", "counts": {"entries": 1, "roots": 1},
                "results": [{"name": "example", "status": "action_required", "reason": "Source needs review"}]}
        for executable in (None, "/bin/chartli"):
            with self.subTest(executable=executable):
                output = io.StringIO()
                output.isatty = lambda: True
                with patch.object(app.sys, "platform", "darwin"), patch.dict(app.os.environ, {"TERM": "xterm"}), patch.object(app.skill_updates, "manage", return_value=data), patch.object(app.shutil, "which", return_value=executable), patch.object(app.subprocess, "run", side_effect=OSError("Chartli could not launch")), contextlib.redirect_stdout(output):
                    self.assertEqual(app.main(["skills", "check"]), 2)
                self.assertIn("Needs review: example", output.getvalue())

    def test_duobar_process_checks_and_quit_only_target_the_updating_user(self):
        with patch.object(app.os, "geteuid", return_value=501), patch.object(app.subprocess, "run") as run:
            run.side_effect = [Mock(returncode=0), Mock(returncode=0), Mock(returncode=1)]
            self.assertTrue(app.stop_own_duobar())
            match = ["-u", "501", "-x", "DuoBar"]
            self.assertEqual([call.args[0] for call in run.call_args_list],
                             [["pgrep", *match], ["pkill", "-TERM", *match], ["pgrep", *match]])

    def test_duobar_process_lookup_error_stops_before_quit(self):
        with patch.object(app.subprocess, "run", return_value=Mock(returncode=2)) as run:
            with self.assertRaisesRegex(RuntimeError, "Cannot check"):
                app.stop_own_duobar()
            run.assert_called_once()

    def duobar_release(self):
        return {"update_available": True, "latest": "1.3.3", "release": {"assets": [{
            "name": "DuoBar-1.3.3.dmg", "digest": "sha256:" + "0" * 64,
            "browser_download_url": "https://github.com/Mikeli7666/DuoBar/releases/download/v1.3.3/DuoBar-1.3.3.dmg",
        }]}}

    def test_checksum_failure_cannot_replace_installed_duobar(self):
        bundle = self.bundle("DuoBar", "com.mikeli.duobar", "1.3.2")
        installed = app.app_info(bundle)
        def fake_download(url, destination):
            Path(destination).write_bytes(b"incorrect download")
        with patch.object(app, "release_status", return_value=self.duobar_release()), patch.object(app, "download_file", side_effect=fake_download), patch.object(app, "capture") as capture:
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                app.duobar_update(installed)
        capture.assert_not_called()
        self.assertTrue(bundle.is_dir())
        self.assertEqual(app.app_info(bundle)["version"], "1.3.2")

    def test_detach_failure_retains_temporary_directory(self):
        staging_root = self.root / "staging"
        staging_root.mkdir()
        data = self.duobar_release()
        data["release"]["assets"][0]["digest"] = "sha256:" + app.hashlib.sha256(b"data").hexdigest()
        def fake_download(url, destination):
            Path(destination).write_bytes(b"data")
        with patch.object(app, "release_status", return_value=data), patch.object(app.tempfile, "mkdtemp", return_value=str(staging_root)), patch.object(app, "download_file", side_effect=fake_download), patch.object(app, "capture", return_value=""), patch.object(app, "verify_app", side_effect=RuntimeError("not notarized")), patch.object(app.subprocess, "run", return_value=Mock(returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "files retained"):
                app.duobar_update({"name": "DuoBar", "version": "1.3.2", "bundle_id": "com.mikeli.duobar"})
        self.assertTrue(staging_root.is_dir())

    def test_failed_atomic_replacement_restores_the_original_app(self):
        installed_path = self.bundle("DuoBar", "com.mikeli.duobar", "1.3.2")
        staging_root = self.root / "staging"
        staging_root.mkdir()
        (self.root / ".Trash").mkdir()
        data = self.duobar_release()
        data["release"]["assets"][0]["digest"] = "sha256:" + app.hashlib.sha256(b"data").hexdigest()
        original_rename = Path.rename
        def fake_download(url, destination):
            Path(destination).write_bytes(b"data")
        def fake_capture(command):
            if command[0] == "ditto":
                app.shutil.copytree(installed_path, command[-1])
            return ""
        def failing_rename(source, target):
            if source == staging_root / "DuoBar.app":
                raise OSError("simulated cross-device rename failure")
            return original_rename(source, target)
        with patch.object(app, "HOME_DIR", self.root), patch.object(app, "release_status", return_value=data), patch.object(app.tempfile, "mkdtemp", return_value=str(staging_root)), patch.object(app, "download_file", side_effect=fake_download), patch.object(app, "capture", side_effect=fake_capture), patch.object(app, "verify_app", return_value={"version": "1.3.3"}), patch.object(app.subprocess, "run", return_value=Mock(returncode=1)) as run, patch.object(Path, "rename", failing_rename):
            # pgrep=1 means the app was not running; detach must succeed.
            run.side_effect = lambda command, **kwargs: Mock(returncode=0 if command[0] == "hdiutil" else 1)
            with self.assertRaisesRegex(OSError, "cross-device"):
                app.duobar_update(app.app_info(installed_path))
        self.assertEqual(app.app_info(installed_path)["version"], "1.3.2")
        self.assertEqual(list((self.root / ".Trash").iterdir()), [])

    def test_json_argument_errors_are_machine_readable(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = app.main(["--json", "invalid-command"])
        self.assertEqual(code, 2)
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_raw_request_cannot_send_credentials_to_an_arbitrary_host(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(app, "get_json") as request:
            code = app.main(["--json", "request", "https://token@example.com/data"])
        self.assertEqual(code, 1)
        request.assert_not_called()
        self.assertFalse(json.loads(output.getvalue())["ok"])

    def test_non_macos_mutation_is_rejected_before_discovery(self):
        output = io.StringIO()
        with patch.object(app.sys, "platform", "linux"), patch.object(app, "discover") as discover, contextlib.redirect_stdout(output):
            code = app.main(["--json", "update"])
        self.assertEqual(code, 1)
        discover.assert_not_called()
        self.assertIn("requires macOS", json.loads(output.getvalue())["error"]["message"])

    def test_root_mutation_is_rejected_before_discovery(self):
        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=0), patch.object(app, "discover") as discover, contextlib.redirect_stdout(output):
            code = app.main(["--json", "update"])
        self.assertEqual(code, 1)
        discover.assert_not_called()
        self.assertIn("normal user", json.loads(output.getvalue())["error"]["message"])

    def test_second_mutating_invocation_cannot_take_the_lock(self):
        with patch.object(app, "HOME_DIR", self.root), app.update_lock():
            with self.assertRaisesRegex(RuntimeError, "already running"):
                with app.update_lock():
                    self.fail("A second updater acquired the same lock")

    def test_download_rejects_https_downgrade(self):
        response = self.forti_response("7.4.3.4323")
        response.geturl.return_value = "http://filestore.fortinet.com/download.dmg"
        with patch.object(app.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "HTTPS"):
                app.download_file("https://filestore.fortinet.com/download.dmg", self.root / "file")
        self.assertFalse((self.root / "file").exists())

    def test_download_size_is_bounded(self):
        response = self.forti_response("7.4.3.4323")
        response.read.side_effect = [b"oversized response", b""]
        with patch.object(app.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "size limit"):
                app.download_file("https://filestore.fortinet.com/download.dmg", self.root / "file", max_bytes=3)
        self.assertEqual((self.root / "file").read_bytes(), b"")

    def test_vercel_web_app_preserves_modern_web_guidance_contracts(self):
        repo_dir = Path(__file__).resolve().parent
        vercel = json.loads((repo_dir / "vercel.json").read_text())
        self.assertEqual(vercel["outputDirectory"], "dist/site")
        self.assertEqual(vercel["buildCommand"], "python3 build_site.py")
        html = (repo_dir / "web/index.html").read_text()
        css = (repo_dir / "web/styles.css").read_text()
        js = (repo_dir / "web/app.js").read_text()
        self.assertIn('<meta name="color-scheme" content="light dark">', html)
        self.assertIn('command="--copy"', html)
        self.assertIn('command="--sort"', html)
        self.assertIn('command="--toggle-all"', html)
        self.assertIn('closedby="any"', html)
        self.assertIn('hidden="until-found"', html)
        self.assertIn('light-dark(', css)
        self.assertIn('prefers-reduced-motion', css)
        self.assertIn('forced-colors: active', css)
        self.assertIn('Intl.Collator', js)
        self.assertIn('startViewTransition', js)


if __name__ == "__main__":
    unittest.main()
