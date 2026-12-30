import contextlib
import io
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import update_apps as app


class RepairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.room = self.root / "Caskroom"
        self.apps = self.root / "Applications"
        self.apps.mkdir()
        self.bundle = self.apps / "CodexBar.app"
        self.settings = self.root / "Library/Preferences/com.example.codexbar.plist"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_bytes(b"local settings")
        self.helper = self.bundle / "Contents/Helpers/CodexBarCLI"
        self.link = self.root / "bin/codexbar"
        self.link.parent.mkdir()
        self.name = "steipete/tap/codexbar"
        self.artifacts = [{"app": [self.bundle.name], "target": str(self.bundle)},
                          {"binary": [str(self.helper), {"target": "codexbar"}], "target": str(self.link)},
                          {"zap": [{"trash": ["~/Library/Preferences/com.example.codexbar.plist"]}]}]
        self.cask = {"token": "codexbar", "full_token": self.name, "installed": "0.18.0",
                     "tap": "steipete/tap", "version": "0.86.0", "sha256": "a" * 64,
                     "artifacts": self.artifacts}
        self.metadata = self.room / "codexbar/.metadata/INSTALL_RECEIPT.json"
        self.metadata.parent.mkdir(parents=True)
        self.receipt = {"source": {"tap": "steipete/tap", "version": "0.18.0"},
                        "uninstall_flight_blocks": False, "uninstall_artifacts": self.artifacts}
        self.metadata.write_text(json.dumps(self.receipt))
        self.trust = {"casks": [self.name]}
        self.store = []
        self.commands = []
        self.outdated = [{"name": self.name}, {"name": "other"}]
        self.exit_code = 0
        self.install = True
        for obj, key, value in (
            (app, "HOME_DIR", self.root), (app, "APP_DIRS", (self.apps, self.root / "local")),
            (app, "capture", self.capture), (app, "execute", self.execute),
            (app.sys, "platform", "darwin"), (app.os, "geteuid", lambda: 501),
            (app.skill_updates, "manage", lambda *args, **kw: {"results": []}),
            (app.dev_updates, "configured", lambda action: None),
        ):
            mock = patch.object(obj, key, value)
            mock.start()
            self.addCleanup(mock.stop)

    def capture(self, command):
        if command[0] == "mas":
            return json.dumps(self.store)
        if command[0] in ("codesign", "spctl"):
            return ""
        if command[:2] == ["brew", "info"]:
            return json.dumps({"casks": [self.cask]})
        if command[:2] == ["brew", "trust"]:
            return json.dumps(self.trust)
        if command == ["brew", "--caskroom"]:
            return str(self.room)
        if command[:2] == ["brew", "outdated"]:
            return json.dumps({"casks": self.outdated})
        raise AssertionError(command)

    def execute(self, command, label, *, verbose):
        self.commands.append(command)
        if command[1] == "reinstall":
            if self.install and not self.exit_code:
                self.helper.parent.mkdir(parents=True)
                self.helper.touch()
                self.link.symlink_to(self.helper)
                (self.bundle / "Contents/Info.plist").write_bytes(plistlib.dumps({
                    "CFBundleIdentifier": "com.example.codexbar", "CFBundleShortVersionString": "0.86.0"}))
                self.cask["installed"] = "0.86.0"
            return self.exit_code
        return 0

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = app.main(["--json", *args])
        return code, json.loads(out.getvalue())["data"]

    def test_detects_current_or_outdated_bundle_and_repairs_once_without_double_upgrading(self):
        for command in (["check"], ["update", "--dry-run"]):
            code, data = self.cli(*command)
            self.assertEqual(code, 0)
            self.assertEqual(data["cask_repairs"][0]["status"], "repair_available")
            self.assertEqual(data["checks"][0]["outdated"]["casks"], [{"name": "other"}])
        self.assertFalse(self.commands)
        code, data = self.cli("update")
        self.assertEqual(code, 0)
        self.assertIn(["brew", "upgrade", "--cask", "other"], self.commands)
        self.assertIn("repaired", [r["status"] for r in data["results"]])
        self.assertTrue(self.bundle.is_dir())
        self.assertFalse(app.discover().get("cask_repairs"))
        self.outdated = []
        self.cli("update")
        self.assertEqual([c for c in self.commands if c[1] == "reinstall"],
                         [["brew", "reinstall", "--cask", "--require-sha", "--yes", self.name]])
        self.assertEqual(self.settings.read_bytes(), b"local settings")

    def test_excluded_receipt_still_counts_as_an_owner(self):
        excluded = dict(self.cask, token="excluded", full_token="excluded")
        issues = app.cask_repair.inspect([self.cask, excluded], app.APP_DIRS, [], set(), {}, self.capture,
                                         excluded={"excluded"})
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["status"], "action_required")
        self.assertIn("sole ownership", issues[0]["reason"])

    def test_user_exclusions_block_repair_adoption_and_batch_upgrade(self):
        policy = self.root / ".config/update-apps/excluded-casks.txt"
        policy.parent.mkdir(parents=True)
        policy.write_text("cisco-jabber\ncodexbar\n")
        jabber = self.apps / "Cisco Jabber.app/Contents"
        jabber.mkdir(parents=True)
        (jabber / "Info.plist").write_bytes(plistlib.dumps(
            {"CFBundleIdentifier": "com.cisco.Jabber", "CFBundleShortVersionString": "15.3.0"}))
        self.outdated.append({"name": "homebrew/cask/cisco-jabber"})
        inventory = app.discover()
        self.assertEqual(inventory["apps"][0]["source"], "excluded")
        self.assertFalse(inventory.get("cask_repairs"))
        self.assertEqual(self.cli("adopt")[1]["results"], [])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertNotEqual(app.main(["--json", "adopt", "cisco-jabber"]), 0)
        self.assertIn("excluded", json.loads(output.getvalue())["error"]["message"].lower())
        self.assertEqual(self.cli("check")[1]["checks"][0]["outdated"]["casks"], [{"name": "other"}])
        self.assertEqual(self.cli("update")[0], 0)
        self.assertEqual([c for c in self.commands if "--cask" in c], [["brew", "upgrade", "--cask", "other"]])
        self.assertFalse(self.bundle.exists())
        self.commands.clear()
        self.outdated = [{"name": "cisco-jabber"}]
        self.assertEqual(self.cli("update")[0], 0)
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_excluded_jabber_pkg_receipt_does_not_trigger_install(self):
        policy = self.root / ".config/update-apps/excluded-casks.txt"
        policy.parent.mkdir(parents=True)
        policy.write_text("cisco-jabber\n")
        self.cask.update(token="cisco-jabber", full_token="cisco-jabber", tap="homebrew/cask",
                         artifacts=[{"pkg": ["Cisco-Jabber.pkg"]}])
        self.outdated = [{"name": "cisco-jabber"}]
        self.assertEqual(self.cli("update")[0], 0)
        self.assertFalse(any("--cask" in c for c in self.commands))
        self.assertIn(["mas", "update"], self.commands)

    def test_missing_bundle_is_detected_even_without_a_version_upgrade(self):
        self.outdated = []
        self.cask.update(version=self.cask["installed"], auto_updates=True)
        data = self.cli("check")[1]
        self.assertEqual(data["cask_repairs"][0]["status"], "repair_available")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            app.human_output(data)
        self.assertIn("will restore", out.getvalue())
        self.assertNotIn("Managed apps up to date", out.getvalue())
        self.assertNotIn("Managed app updates available", out.getvalue())
        self.assertFalse(self.commands)

    def test_never_repairs_a_conflict_or_unknown_identity(self):
        for changes in ({"pinned": True}, {"sha256": "no_check"}, {"disabled": True},
                        {"artifacts": self.artifacts + [{"pkg": ["Install.pkg"]}]},
                        {"artifacts": self.artifacts + [{"app": ["Second.app"]}]},
                        {"artifacts": self.artifacts + [{"uninstall": [{"delete": "data"}]}]},
                        {"full_token": "other/tap/codexbar"}):
            with self.subTest(changes=changes), patch.dict(self.cask, changes):
                self.assertEqual(app.discover()["cask_repairs"][0]["status"], "action_required")
        self.store = [{"bundleID": "com.example.codexbar"}]
        self.assertEqual(self.cli("check")[0], 2)
        self.store = []
        self.trust.clear()
        self.assertEqual(self.cli("update")[0], 2)
        self.assertNotIn("reinstall", [c[1] for c in self.commands])
        self.assertIn(["mas", "update"], self.commands)
        self.assertIn(["brew", "upgrade", "--cask", "other"], self.commands)

    def test_protects_moved_copies_existing_links_and_unsafe_previous_receipts(self):
        other = self.apps / "Moved.app/Contents"
        other.mkdir(parents=True)
        (other / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.example.codexbar"}))
        self.assertEqual(app.discover()["cask_repairs"][0]["status"], "action_required")
        (other / "Info.plist").unlink()
        self.link.write_bytes(b"other utility")
        self.assertEqual(app.discover()["cask_repairs"][0]["status"], "action_required")
        self.link.unlink()
        self.receipt["uninstall_artifacts"].append({"uninstall": [{"script": "dangerous"}]})
        self.metadata.write_text(json.dumps(self.receipt))
        self.assertEqual(app.discover()["cask_repairs"][0]["status"], "action_required")
        self.bundle.symlink_to(self.root / "absent")
        self.assertEqual(app.discover()["cask_repairs"][0]["status"], "action_required")
        self.assertFalse(self.commands)

    def test_failure_or_false_success_stays_partial_and_other_providers_run(self):
        self.install = False
        for self.exit_code in (1, 0):
            self.commands.clear()
            code, data = self.cli("update")
            self.assertEqual(code, 2)
            self.assertNotIn("repaired", [r["status"] for r in data["results"]])
            self.assertEqual(sum(c[1] == "reinstall" for c in self.commands), 1)
            self.assertIn(["brew", "upgrade", "--cask", "other"], self.commands)
            self.assertIn(["mas", "update"], self.commands)
            self.assertEqual(self.settings.read_bytes(), b"local settings")

    def test_receipt_changes_before_install_abort_the_repair(self):
        issue = app.discover()["cask_repairs"][0]
        self.metadata.unlink()
        result = app.cask_repair.repair(issue, app.discover, app.capture, app.execute, app.app_info, verbose=False)
        self.assertEqual(result["status"], "action_required")
        self.assertFalse(self.commands)

    def test_restored_bundle_with_an_unexpected_identity_is_not_success(self):
        issue = app.discover()["cask_repairs"][0]
        self.assertEqual(issue["bundle_ids"], ["com.example.codexbar"])
        def unexpected(path):
            return dict(app.app_info(path), bundle_id="different.application")
        result = app.cask_repair.repair(issue, app.discover, app.capture, app.execute, unexpected, verbose=False)
        self.assertEqual(result["status"], "action_required")

    def test_native_security_checks_are_required(self):
        issue = app.discover()["cask_repairs"][0]
        def reject(command):
            if command[0] == "spctl":
                raise RuntimeError("Gatekeeper rejected app")
            return self.capture(command)
        result = app.cask_repair.repair(issue, app.discover, reject, app.execute, app.app_info, verbose=False)
        self.assertEqual(result["status"], "action_required")
        self.assertIn("Gatekeeper", result["reason"])
