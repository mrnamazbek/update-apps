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
        configured = patch.object(app.dev_updates, "configured", return_value=None)
        self.configured = configured.start()
        self.addCleanup(configured.stop)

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

    def test_installed_bundle_version_is_not_the_latest_cask_version(self):
        for name, token, installed_version, latest_version in (
            ("DBeaverEE", "dbeaver-enterprise", "26.1.0", "26.2.0"),
            ("Docker", "docker-desktop", "4.91.0", "4.97.0,244584"),
        ):
            with self.subTest(name=name):
                data = {"casks": [{"version": latest_version,
                                   "bundle_short_version": installed_version,
                                   "artifacts": [{"app": [name + ".app"]}]}]}
                installed = {"name": name, "path": "/Applications/" + name + ".app",
                             "version": installed_version, "updater": token}
                with patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute") as execute:
                    status = app.cask_status(installed)
                    result = app.safe_adopt(installed)
                self.assertEqual(status["latest"], latest_version.split(",")[0])
                self.assertTrue(status["update_available"])
                self.assertFalse(status["adoptable"])
                self.assertEqual(result["status"], "action_required")
                execute.assert_not_called()

    def test_native_packages_are_not_run_during_adoption(self):
        data = {"casks": [{"version": "2", "artifacts": [{"app": ["Tool.app"]}, {"pkg": ["Install.pkg"]}]}]}
        installed = {"name": "Tool", "path": "/Applications/Tool.app", "version": "1", "updater": "tool"}
        with patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute") as execute:
            status = app.cask_status(installed)
            result = app.safe_adopt(installed)
        self.assertTrue(status["update_available"])
        self.assertFalse(status["update_unconfirmed"])
        self.assertEqual(result["status"], "action_required")
        execute.assert_not_called()

    def test_timestamped_vendor_installer_is_reported_without_an_adoption_attempt(self):
        installed = {"name": "Cisco Jabber", "path": str(self.root / "Cisco Jabber.app"), "version": "15.3.0",
                     "bundle_id": "com.cisco.Jabber", "source": "homebrew-candidate", "updater": "cisco-jabber"}
        inventory = {"apps": [installed], "counts": {"homebrew-candidate": 1}}
        cask_version = "20260917083054"
        cask = {"casks": [{"version": cask_version, "artifacts": [{"pkg": ["Install_Cisco-Jabber-Mac.pkg"]}]}]}

        def capture(command):
            if command[1] == "outdated":
                return '{"formulae": [], "casks": []}' if command[0] == "brew" else ""
            return json.dumps(cask)

        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), patch.object(app, "HOME_DIR", self.root), patch.object(app, "discover", return_value=inventory), patch.object(app, "capture", side_effect=capture), patch.object(app, "execute", return_value=0) as execute, contextlib.redirect_stdout(output):
            self.assertEqual(app.main(["--json", "check"]), 0)
            self.assertEqual(app.main(["--json", "update"]), 0)
            self.assertEqual(app.main(["--json", "adopt", "cisco-jabber"]), 2)

        preview, updated, adoption = (json.loads(line)["data"] for line in output.getvalue().splitlines())
        status = next(row for row in preview["checks"] if row.get("name") == installed["name"])
        self.assertFalse(status["update_available"])
        self.assertTrue(status["update_unconfirmed"])
        self.assertEqual(preview["vendor_managed"], [installed])
        self.assertEqual(updated["vendor_managed"], [installed])
        self.assertEqual(updated["results"][0]["status"], "vendor_managed")
        refusal = adoption["results"][0]
        self.assertEqual(refusal["status"], "action_required")
        self.assertEqual(refusal["cask_version"], cask_version)
        self.assertNotIn("latest", refusal)
        self.assertFalse(any("install" in call.args[0] for call in execute.call_args_list))

    def test_matching_adoption_uses_adopt_without_force(self):
        data = {"casks": [{"version": "3.0.23", "artifacts": [{"app": ["Stats.app"]}]}]}
        installed = {"name": "Stats", "path": "/Applications/Stats.app", "version": "3.0.23", "updater": "stats"}
        with patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute", return_value=0) as execute:
            self.assertEqual(app.safe_adopt(installed)["status"], "adopted")
        self.assertEqual(execute.call_args.args[0], ["brew", "install", "--cask", "--adopt", "stats"])

    def test_repeated_explicit_adoption_is_a_successful_noop(self):
        installed = {"name": "Google Chrome", "path": "/Applications/Google Chrome.app",
                     "version": "156.0.8078.80", "bundle_id": "com.google.Chrome",
                     "source": "homebrew", "updater": "google-chrome"}
        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), patch.object(app, "HOME_DIR", self.root), patch.object(app, "discover", return_value={"apps": [installed]}), patch.object(app, "execute") as execute, contextlib.redirect_stdout(output):
            codes = [app.main(["--json", "adopt", "google-chrome"]) for _ in range(2)]
        self.assertEqual(codes, [0, 0])
        for line in output.getvalue().splitlines():
            self.assertEqual(json.loads(line)["data"]["results"][0]["status"], "already_managed")
        execute.assert_not_called()

    def test_adoption_converges_after_the_first_successful_registration(self):
        registered = False
        installed = {"name": "Stats", "path": "/Applications/Stats.app", "version": "3.0.23",
                     "bundle_id": "eu.exelban.Stats", "updater": "stats"}
        def discover(*, include_formulae):
            self.assertFalse(include_formulae)
            return {"apps": [dict(installed, source="homebrew" if registered else "homebrew-candidate")]}
        def register(command, label, *, verbose=False):
            nonlocal registered
            registered = True
            return 0
        data = {"casks": [{"version": "3.0.23", "artifacts": [{"app": ["Stats.app"]}]}]}
        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), patch.object(app, "HOME_DIR", self.root), patch.object(app, "discover", side_effect=discover), patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute", side_effect=register) as execute, contextlib.redirect_stdout(output):
            codes = [app.main(["--json", "adopt", "stats"]) for _ in range(2)]
        self.assertEqual(codes, [0, 0])
        self.assertEqual([json.loads(line)["data"]["results"][0]["status"] for line in output.getvalue().splitlines()], ["adopted", "already_managed"])
        execute.assert_called_once()

    def test_default_update_leaves_manual_self_updating_apps_with_vendor(self):
        installed = {"name": "Google Chrome", "path": "/Applications/Google Chrome.app",
                     "version": "156.0.8078.80", "source": "homebrew-candidate", "updater": "google-chrome"}
        data = {"casks": [{"version": "156.0.8078.80", "auto_updates": True,
                           "artifacts": [{"app": ["Google Chrome.app"]}]}]}
        inventory = {"apps": [installed]}
        with patch.object(app, "discover", return_value=inventory), patch.object(app, "capture", return_value=json.dumps(data)), patch.object(app, "execute", return_value=0) as execute:
            app.update(inventory)
            app.update(inventory)
        self.assertFalse(any("install" in call.args[0] for call in execute.call_args_list))
        self.assertFalse(any("--greedy" in call.args[0] for call in execute.call_args_list))

    def test_self_updating_casks_are_excluded_even_with_greedy_environment(self):
        environment = {"HOMEBREW_UPGRADE_GREEDY": "1", "HOMEBREW_UPGRADE_GREEDY_CASKS": "google-chrome"}
        with patch.dict(app.os.environ, environment), patch.object(app.subprocess, "run", return_value=Mock(returncode=0, stdout="", stderr="")) as run:
            app.capture(["brew", "outdated", "--json=v2"])
            app.execute(["brew", "upgrade", "--cask"], "Updating Homebrew apps")
        for call in run.call_args_list:
            env = call.kwargs["env"]
            self.assertEqual(env.get("HOMEBREW_NO_UPGRADE_AUTO_UPDATES_CASKS"), "1")
            self.assertNotIn("HOMEBREW_UPGRADE_GREEDY", env)
            self.assertNotIn("HOMEBREW_UPGRADE_GREEDY_CASKS", env)

    def test_native_manager_logs_keep_prompts_and_allow_verbose_commands(self):
        output = io.StringIO()
        command = ["brew", "upgrade", "--cask"]
        with patch.dict(app.os.environ, {}, clear=True), patch.object(app.subprocess, "run", return_value=Mock(returncode=1)) as run, contextlib.redirect_stderr(output):
            self.assertEqual(app.execute(command, "Updating Homebrew apps"), 1)
            self.assertEqual(output.getvalue().strip(), "Updating Homebrew apps…")
            self.assertEqual(run.call_args.args[0], command + ["--quiet"])
            self.assertIs(run.call_args.kwargs["stdout"], output)
            self.assertNotIn("stdin", run.call_args.kwargs)
            self.assertNotIn("stderr", run.call_args.kwargs)
            app.execute(command, "Updating Homebrew apps", verbose=True)
            self.assertEqual(run.call_args.args[0], command)
            self.assertIn("Running: brew upgrade --cask", output.getvalue())
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["HOMEBREW_NO_ENV_HINTS"], "1")
            self.assertNotIn("HOMEBREW_NO_INSTALL_CLEANUP", call.kwargs["env"])

    def test_discovery_deduplicates_aliases_and_matches_exact_cask_path(self):
        bundle = self.bundle("Google Chrome", "com.google.Chrome", "156.0.8078.80")
        (self.root / "Chrome Alias.app").symlink_to(bundle, target_is_directory=True)
        nested = self.root / "Other"
        (nested / "Google Chrome.app/Contents").mkdir(parents=True)
        (nested / "Google Chrome.app/Contents/Info.plist").write_bytes((bundle / "Contents/Info.plist").read_bytes())
        casks = {"casks": [{"token": "google-chrome", "auto_updates": True,
                            "artifacts": [{"app": ["Google Chrome.app"], "target": str(bundle)}]}]}
        with patch.object(app, "APP_DIRS", (self.root, self.root)), \
                patch.object(app, "capture", side_effect=self.inventory_responses(json.dumps(casks))):
            inventory = app.discover()
        self.assertEqual(len(inventory["apps"]), 2)
        managed = [item for item in inventory["apps"] if item["source"] == "homebrew"]
        self.assertEqual(len(managed), 1)
        self.assertEqual(Path(managed[0]["path"]).resolve(), bundle.resolve())
        self.assertTrue(managed[0]["auto_updates"])

    def test_app_store_owned_bundle_excludes_stale_cask_from_check_and_update(self):
        shared = self.bundle("Stats", "eu.exelban.Stats", "3.0.23")
        receipt = shared / "Contents/_MASReceipt/receipt"
        receipt.parent.mkdir()
        receipt.touch()
        self.bundle("Other", "com.example.other", "1.0")
        casks = [{"token": "stats", "artifacts": [{"app": ["Stats.app"]}]},
                 {"token": "other", "artifacts": [{"app": ["Other.app"]}]}]
        outdated_casks = [{"name": "stats"}, {"name": "other"}]

        def metadata(command):
            if command[:2] == ["brew", "info"]:
                return json.dumps({"casks": casks})
            if command[:2] == ["brew", "outdated"]:
                return json.dumps({"casks": outdated_casks, "formulae": []})
            return "[]"

        with patch.object(app, "HOME_DIR", self.root), patch.object(app, "APP_DIRS", (self.root, self.root / "absent")), \
                patch.object(app, "capture", side_effect=metadata), patch.object(app, "execute", return_value=0) as execute:
            inventory = app.discover()
            self.assertEqual(next(item for item in inventory["apps"] if item["name"] == "Stats")["source"], "app-store")
            check = app.check_updates(inventory)
            updates = next(row for row in check["checks"] if row["source"] == "homebrew")
            self.assertEqual(updates["outdated"]["casks"], [{"name": "other"}])
            app.update(inventory)
            outdated_casks.pop()
            app.update(inventory)

        upgrades = [call.args[0] for call in execute.call_args_list if call.args[0][:3] == ["brew", "upgrade", "--cask"]]
        self.assertEqual(upgrades, [["brew", "upgrade", "--cask", "other"]])
        self.assertEqual([call.args[0] for call in execute.call_args_list].count(["mas", "update"]), 2)

    def test_mutation_locks_before_reading_inventory(self):
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), patch.object(app, "HOME_DIR", self.root), app.update_lock():
            with patch.object(app, "discover") as discover, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.main(["--json", "update"]), 1)
            discover.assert_not_called()

    def test_update_refreshes_inventory_after_metadata_changes(self):
        stale = {"apps": [{"name": "Chrome", "source": "homebrew-candidate"}]}
        with patch.object(app, "discover", return_value={"apps": []}) as discover, patch.object(app, "execute", return_value=0), patch.object(app, "safe_adopt") as adopt:
            app.update(stale)
        discover.assert_called_once_with(include_formulae=False)
        adopt.assert_not_called()

    def test_dry_run_never_runs_update_or_adoption(self):
        output = io.StringIO()
        with patch.object(app.sys, "platform", "darwin"), patch.object(app, "discover", return_value={}), patch.object(app, "check_updates", return_value={"checks": [], "errors": []}), patch.object(app, "update") as update, contextlib.redirect_stdout(output):
            code = app.main(["--json", "update", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())["ok"])
        update.assert_not_called()
        self.configured.assert_called_once_with("check")

    def test_dev_cli_inherits_lock_and_does_not_touch_app_managers(self):
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), \
                patch.object(app, "HOME_DIR", self.root), patch.object(app, "discover") as discover, \
                patch.object(app.dev_updates, "run", return_value=({"kind": "dev", "results": []}, 0)) as run, \
                app.update_lock(), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(app.main(["dev", "update", "--json"]), 1)
            run.assert_not_called()
            self.assertEqual(app.main(["dev", "update", "--dry-run", "--json"]), 0)
            self.assertTrue(run.call_args.args[0].dry_run)
            self.assertTrue(json.loads(out.getvalue().splitlines()[-1])["ok"])
            discover.assert_not_called()

    def test_configured_developer_failure_keeps_app_results(self):
        self.configured.side_effect = ValueError("Invalid dev config")
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), \
                patch.object(app, "HOME_DIR", self.root), patch.object(app, "discover", return_value={}), \
                patch.object(app, "update", return_value={"results": [{"name": "app-store", "status": "completed"}]}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(app.main(["--json"]), 2)
            data = json.loads(out.getvalue())["data"]
            self.assertEqual(data["results"][0]["status"], "completed")
            self.assertIn("Invalid dev config", str(data["dev"]["errors"]))
            self.configured.assert_called_once_with("update")

    def test_configured_targets_follow_the_main_command_and_report_their_own_status(self):
        row = {"name": "pyenv:3.12", "status": "available", "current": "3.12.1", "latest": "3.12.2"}
        self.configured.return_value = ({"kind": "dev", "action": "check", "results": [row], "errors": []}, 0)
        with patch.object(app.sys, "platform", "darwin"), patch.object(app, "discover", return_value={}), \
                patch.object(app, "check_updates", return_value={"checks": [], "errors": []}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(app.main(["check", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["data"]["dev"]["results"], [row])
        self.configured.assert_called_once_with("check")
        self.configured.return_value = ({"kind": "dev", "action": "update", "errors": ["dev target failed"],
                                         "results": [{"name": "fastapi", "status": "action_required",
                                                      "reason": "New dependencies require review"}]}, 2)
        with patch.object(app.sys, "platform", "darwin"), patch.object(app.os, "geteuid", return_value=501), \
                patch.object(app, "HOME_DIR", self.root), patch.object(app, "discover", return_value={}), \
                patch.object(app, "update", return_value={"results": []}), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(app.main([]), 2)
        self.assertIn("New dependencies require review", out.getvalue())
        self.configured.assert_called_with("update")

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
        execute.assert_any_call(["brew", "upgrade", "--formula"], "Updating Homebrew packages", verbose=False)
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
