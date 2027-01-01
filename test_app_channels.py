import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import update_apps as app


class ChannelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.apps = self.home / "Applications"
        self.path = self.apps / "Claude.app"
        self.plist = self.path / "Contents/Info.plist"
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("original")
        self.config = self.home / ".config/update-apps/managed-casks.txt"
        self.config.parent.mkdir(parents=True)
        self.config.write_text("claude\n")
        for key, value in (("HOME_DIR", self.home), ("APP_DIRS", (self.apps,))):
            ctx = patch.object(app, key, value)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.room = self.home / "Caskroom"
        self.receipt = self.room / "claude/.metadata/INSTALL_RECEIPT.json"
        self.receipt.parent.mkdir(parents=True)
        self.archive = self.home / "downloads/claude.zip"
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"release")
        self.fetches = []
        self.cask = dict(token="claude", full_token="claude", tap="homebrew/cask",
                         artifacts=[{"app": ["Claude.app"]}], auto_updates=True,
                         version="2.0,abcdef", installed="0.8", outdated=True,
                         sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest())
        self.previous = dict(source=dict(tap="homebrew/cask", version="0.8"),
                             installed_on_request=True, uninstall_artifacts=self.cask["artifacts"],
                             uninstall_flight_blocks=False)
        self.receipt.write_text(json.dumps(self.previous))
        self.info = dict(name="Claude", bundle_id="com.anthropic.claudefordesktop",
                         version="1.0", path=str(self.path), app_store=False)
        self.processes = "/sbin/launchd\n"
        self.store = []
        self.commands = []
        self.incoming_version = "2.0"
        self.build = patch.object(app.app_channels, "_signed_build", return_value="a" * 40)
        self.addCleanup(self.build.stop)
        self.signed_build = self.build.start()

    def capture(self, cmd, **kwargs):
        if cmd[:2] == ["mas", "list"]:
            return json.dumps(self.store)
        if cmd == ["brew", "--caskroom"]:
            return str(self.room)
        if cmd[:2] == ["brew", "info"]:
            return json.dumps({"casks": [self.cask]})
        if cmd == ["brew", "fetch", "--cask", "homebrew/cask/claude"]:
            self.fetches.append(cmd)
            return ""
        if cmd == ["brew", "--cache"]:
            return str(self.home)
        if cmd == ["brew", "--cache", "--cask", "homebrew/cask/claude"]:
            return str(self.archive)
        if cmd[0] == "/usr/bin/ditto":
            (Path(cmd[-1]) / self.path.name).mkdir()
            return ""
        if cmd[0] == "/bin/ps":
            return self.processes
        if cmd[1] == "outdated":
            if cmd[0] == "brew":
                return json.dumps({"casks": [{"name": "claude", "current_version": "2.0,abcdef"}]})
            return "[]"
        raise AssertionError(cmd)

    def run_cli(self, check=False, post_version="2.0", fail=False, write_receipt=True):
        def execute(cmd, *args, **kwargs):
            self.commands.append(cmd)
            if "--cask" in cmd:
                if fail:
                    return 1
                self.info["version"] = post_version
                if write_receipt:
                    self.cask["installed"] = self.cask["version"]
                    source = dict(tap=self.cask["tap"], version=self.cask["version"])
                    self.receipt.write_text(json.dumps(dict(self.previous, source=source)))
            return 0

        with patch.object(app, "app_info", side_effect=lambda p: dict(self.info)), \
                patch.object(app, "execute", side_effect=execute), \
                patch.object(app, "capture", side_effect=self.capture), \
                patch.object(app, "verify_app", side_effect=self.verify), \
                patch.object(app.skill_updates, "manage", return_value={"results": [], "broken": []}):
            inventory = app.discover()
            return app.check_updates(inventory) if check else app.update(inventory)

    def verify(self, path, identity, team):
        self.assertEqual((identity, team), app.app_channels.PROFILES["claude"][1:])
        if path == self.path:
            return dict(self.info)
        self.assertTrue(path.is_dir())
        return dict(self.info, version=self.incoming_version)

    def test_incoming_signature_or_version_failure_stops_before_install(self):
        def reject(path, *args):
            if path != self.path:
                raise RuntimeError("publisher mismatch")
            return dict(self.info)

        with patch.object(self, "verify", reject):
            data = self.run_cli()
        self.assertTrue(any("publisher mismatch" in r.get("reason", "") for r in data["results"]))
        self.incoming_version = "2.1"
        data = self.run_cli()
        self.assertTrue(any("version" in r.get("reason", "") for r in data["results"]))
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_disk_image_metadata_changes_only_touch_the_private_copy(self):
        self.archive = self.archive.rename(self.archive.with_suffix(".dmg"))
        original = self.capture
        mounts = []
        images = []

        def capture(cmd, **kwargs):
            if cmd[:2] == ["/usr/bin/hdiutil", "attach"]:
                self.assertIn("-readonly", cmd)
                image = Path(cmd[-1])
                images.append(image)
                self.assertNotEqual(image, self.archive)
                self.assertEqual(image.read_bytes(), self.archive.read_bytes())
                image.touch()
                mounts.append(Path(cmd[-2]))
                (mounts[0] / self.path.name).mkdir()
                return ""
            if cmd[:2] == ["/usr/bin/hdiutil", "detach"]:
                self.assertEqual(cmd[-1], str(mounts[0]))
                (mounts.pop() / self.path.name).rmdir()
                return ""
            return original(cmd, **kwargs)

        with patch.object(self, "capture", capture):
            self.incoming_version = "1.0"
            self.assertIn("failed", [r["status"] for r in self.run_cli()["results"]])
            self.incoming_version = "2.0"
            self.assertIn("updated", [r["status"] for r in self.run_cli()["results"]])
        self.assertFalse(mounts)
        self.assertEqual(len(images), 2)
        self.assertFalse(any(image.exists() for image in images))

    def test_same_version_different_signed_build_cannot_report_success(self):
        self.signed_build.side_effect = ["a" * 40, "b" * 40]
        result = self.run_cli()
        self.assertTrue(any(r["status"] == "failed" and "build" in r["reason"] for r in result["results"]))

    def test_changed_url_or_artifact_plan_stops_upgrade_even_if_checksum_matches(self):
        original = self.capture
        for key, value in (("url", "https://example.org/other.zip"),
                           ("artifacts", [{"app": ["Claude.app"]},
                                          {"uninstall": [{"quit": self.info["bundle_id"]}]}])):
            def capture(cmd, **kwargs):
                if cmd[:2] == ["brew", "fetch"]:
                    self.cask[key] = value
                return original(cmd, **kwargs)

            with self.subTest(key=key), patch.object(self, "capture", capture):
                data = self.run_cli()
                self.assertIn("failed", [r["status"] for r in data["results"]])
                self.assertFalse(any("--cask" in c for c in self.commands))

    def test_final_receipt_must_match_selected_actions(self):
        self.previous["uninstall_artifacts"] = [{"app": ["Claude.app"]},
                                                 {"uninstall": [{"quit": self.info["bundle_id"]}]}]
        result = self.run_cli()
        self.assertTrue(any(r["status"] == "failed" and "receipt" in r["reason"] for r in result["results"]))

    def test_download_and_receipt_must_be_single_link_files(self):
        for item in (self.archive, self.receipt):
            alias = item.with_suffix(".alias")
            os.link(item, alias)
            try:
                data = self.run_cli()
                self.assertTrue(any(r["status"] in ("action_required", "failed") for r in data["results"]))
                self.assertFalse(any("--cask" in c for c in self.commands))
            finally:
                alias.unlink()

    def test_new_parent_permissions_are_checked_above_caskroom(self):
        self.home.chmod(0o777)
        data = self.run_cli()
        self.assertIn("failed", [r["status"] for r in data["results"]])
        self.assertFalse(self.fetches)

    def test_mac_acl_denies_are_not_write_grants(self):
        app.app_channels._check_acl(" 0: group:everyone deny delete\n 1: user:local allow read,execute")
        for permission in ("write", "add_file", "writeattr", "delete_child", "writesecurity"):
            with self.assertRaisesRegex(ValueError, "ACL"):
                app.app_channels._check_acl(" 0: group:staff inherited allow read," + permission)

    def test_new_helper_needs_a_trusted_destination_before_fetch(self):
        helper = self.path / "Contents/cli"
        self.cask["artifacts"].append({"binary": [str(helper)]})
        (self.home / "bin").symlink_to(self.home / "downloads")
        data = self.run_cli()
        self.assertIn("failed", [r["status"] for r in data["results"]])
        self.assertFalse(self.fetches)

    def test_helper_path_and_link_are_rechecked(self):
        helper = self.path / "Contents/cli"
        helper.write_text("helper")
        link = self.home / "bin/cli"
        link.parent.mkdir()
        link.symlink_to(helper)
        self.cask["artifacts"].append({"binary": [str(helper)]})
        self.receipt.write_text(json.dumps(self.previous))
        original = self.capture
        def capture(cmd, **kwargs):
            if self.fetches and cmd[0] == "/bin/ps":
                link.unlink()
            return original(cmd, **kwargs)
        with patch.object(self, "capture", capture):
            result = self.run_cli()
        self.assertIn("deferred", [r["status"] for r in result["results"]])
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_preview_and_single_upgrade_no_duplicate_when_receipt_stale(self):
        data = self.run_cli(check=True)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.fetches, [])
        self.assertFalse(data["vendor_managed"])
        self.assertEqual(sum(bool(c.get("update_available")) for c in data["checks"]), 1)
        self.assertFalse(data["checks"][0]["outdated"]["casks"])
        for status in ("updated", "current"):
            result = self.run_cli()
            self.assertIn(("Claude", status), [(x["name"], x["status"]) for x in result["results"]])
        self.assertEqual([c for c in self.commands if "--cask" in c],
                         [["brew", "upgrade", "--cask", "--no-ask", "--require-sha",
                           "--no-quit", "homebrew/cask/claude"]])
        self.assertEqual(len(self.fetches), 1)

    def test_open_app_waits_no_kill(self):
        self.processes = str(self.path / "Contents/MacOS/Claude") + "\n"
        self.assertIn("deferred", [i["status"] for i in self.run_cli()["results"]])
        self.assertFalse(any("--cask" in c for c in self.commands))
        self.assertEqual(self.fetches, [])

    def test_download_must_match_selected_release(self):
        self.archive.write_bytes(b"different")
        result = self.run_cli()
        self.assertTrue(any(r.get("status") == "failed" and "checksum" in r["reason"] for r in result["results"]))
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_changed_download_is_deferred_after_second_preflight(self):
        original = self.capture
        def capture(cmd, **kwargs):
            if self.fetches and cmd[0] == "/bin/ps":
                self.archive.write_bytes(b"new download")
            return original(cmd, **kwargs)

        with patch.object(self, "capture", capture):
            data = self.run_cli()
        self.assertTrue(any(r["status"] == "deferred" and "download" in r["reason"] for r in data["results"]))
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_changed_homebrew_cache_selection_defers_upgrade(self):
        original = self.capture

        def capture(cmd, **kwargs):
            value = original(cmd, **kwargs)
            if cmd[:3] == ["brew", "--cache", "--cask"]:
                self.archive = self.archive.with_name("next-release.zip")
            return value

        with patch.object(self, "capture", capture):
            result = self.run_cli()
        self.assertTrue(any(r["status"] == "deferred" and "download" in r["reason"] for r in result["results"]))
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_disappearing_download_defers_upgrade(self):
        original = self.capture

        def capture(cmd, **kwargs):
            if self.fetches and cmd[0] == "/bin/ps":
                self.archive.unlink()
            return original(cmd, **kwargs)

        with patch.object(self, "capture", capture):
            result = self.run_cli()
        self.assertTrue(any(r["status"] == "deferred" and "download" in r["reason"] for r in result["results"]))
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_shared_writable_download_directory_stops_upgrade(self):
        self.archive.parent.chmod(0o777)
        data = self.run_cli()
        self.assertIn("failed", [r["status"] for r in data["results"]])
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_receipt_change_during_final_verification_is_reported(self):
        original = app.app_channels._check_receipt
        def check(receipt, version, *args):
            policy = original(receipt, version, *args)
            if version == self.cask["version"]:
                receipt.write_text(receipt.read_text() + "\n")
            return policy

        with patch.object(app.app_channels, "_check_receipt", side_effect=check):
            data = self.run_cli()
        self.assertTrue(any(r["status"] == "failed" and "changed" in r["reason"] for r in data["results"]))

    def test_fetch_rechecks_ownership_and_running_apps(self):
        original = self.capture
        for change in ("owner", "open", "digest"):
            def capture(cmd, **kwargs):
                if cmd[:2] == ["brew", "fetch"]:
                    if change == "owner":
                        self.store = [{"bundleID": self.info["bundle_id"]}]
                    elif change == "open":
                        self.processes = str(self.path / "Contents/MacOS/Claude")
                    else:
                        self.cask["sha256"] = "b" * 64
                return original(cmd, **kwargs)

            with self.subTest(change=change), patch.object(self, "capture", capture):
                self.processes = "/sbin/launchd"
                self.store = []
                data = self.run_cli()
                self.assertTrue(any(r["status"] in ("failed", "deferred") for r in data["results"]))
                self.assertFalse(any("--cask" in c for c in self.commands))

    def test_allowed_helper_and_receipt(self):
        helper = self.path / "Contents/cli"
        helper.write_text("helper")
        link = self.home / "bin/cli"
        link.parent.mkdir()
        link.symlink_to(helper)
        self.cask["artifacts"].append({"binary": [str(helper)]})
        self.receipt.write_text(json.dumps(self.previous))
        self.assertIn("updated", [r["status"] for r in self.run_cli()["results"]])

    def test_success_requires_receipt_for_exact_build(self):
        self.previous["source"]["version"] = self.cask["installed"] = "2.0,previous"
        self.receipt.write_text(json.dumps(self.previous))
        data = self.run_cli(write_receipt=False)
        self.assertTrue(any(r.get("status") == "failed" and "receipt" in r["reason"] for r in data["results"]))

    def test_helper_must_resolve_inside_contents(self):
        helper = self.path / "Contents/cli"
        helper.symlink_to(self.archive)
        link = self.home / "bin/cli"
        link.parent.mkdir()
        link.symlink_to(helper)
        self.cask["artifacts"].append({"binary": [str(helper)]})
        self.assertIn("action_required", [r["status"] for r in self.run_cli()["results"]])
        self.assertFalse(self.fetches)

    def test_unexpected_receipt_directory_permissions_stop_before_fetch(self):
        self.receipt.parent.chmod(0o777)
        self.assertIn("failed", [r["status"] for r in self.run_cli()["results"]])
        self.assertFalse(self.fetches)

    def test_failed_or_noop_cannot_report_success(self):
        for fail in (True, False):
            self.assertIn("failed", [i["status"] for i in self.run_cli(post_version="1.0", fail=fail)["results"]])

    def test_store_owns_bundle(self):
        self.store = [{"bundleID": self.info["bundle_id"]}]
        self.run_cli()
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_block_on_changed_owner_pin_or_installer(self):
        for changes in [dict(tap="other/tap"), dict(sha256="no_check"), dict(pinned=True),
                        dict(artifacts=[{"app": ["Claude.app"]}, {"pkg": ["Install.pkg"]}]),
                        dict(artifacts=[{"app": ["Claude.app"]}, {"uninstall": [{"quit": "other"}]}])]:
            with self.subTest(changes=changes), patch.dict(self.cask, changes):
                self.run_cli()
                self.assertFalse(any("--cask" in c for c in self.commands))

    def test_receipt_hooks_and_identity_change_block(self):
        self.receipt.write_text(json.dumps(dict(self.previous, uninstall_flight_blocks=True)))
        self.run_cli()
        self.info["bundle_id"] = "com.example.wrong"
        self.receipt.write_text(json.dumps(self.previous))
        self.run_cli()
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_exclusions_take_precedence(self):
        self.config.with_name("excluded-casks.txt").write_text("claude\n")
        self.run_cli()
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_no_config_uses_only_native_channel(self):
        self.config.unlink()
        data = self.run_cli()
        self.assertEqual([r["name"] for r in data["vendor_managed"]], ["Claude"])
        self.assertIn("Claude", app.app_channels.native_notice(data))
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_newer_installed_bundle_never_downgrades(self):
        self.info["version"] = "3.0"
        self.assertIn("current", [r["status"] for r in self.run_cli()["results"]])
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_gatekeeper_rejection_does_not_run_brew_upgrade(self):
        with patch.object(app, "capture", side_effect=self.capture), \
                patch.object(app, "app_info", side_effect=lambda p: dict(self.info)), \
                patch.object(app, "execute") as execute, \
                patch.object(app, "verify_app", side_effect=RuntimeError("rejected")) as verify:
            target, = app.discover()["apps"]
            result = app.app_channels.apply(target, app.discover, app.capture, execute, verify, False)
        self.assertEqual(result["status"], "failed")
        verify.assert_called_once_with(self.path, self.info["bundle_id"], "Q6L2SF6YDW")
        execute.assert_not_called()

    def test_changed_local_state_defers_upgrade_until_rescan(self):
        for changed in (self.plist, self.receipt):
            with self.subTest(file=changed.name):
                original = changed.read_bytes()
                def check_processes(cmd, **kwargs):
                    if cmd[0] == "/bin/ps":
                        changed.write_bytes(original + b"\n")
                    return self.capture(cmd, **kwargs)

                with patch.object(app, "capture", side_effect=check_processes), \
                        patch.object(app, "app_info", return_value=self.info), \
                        patch.object(app, "verify_app", return_value=self.info), \
                        patch.object(app, "execute") as execute:
                    target, = app.discover()["apps"]
                    result = app.app_channels.apply(target, app.discover, app.capture, execute, app.verify_app, False)
                execute.assert_not_called()
                self.assertEqual(result["status"], "deferred")
                self.assertIn("changed", result["reason"])
                changed.write_bytes(original)

    def test_native_updater_wins_race(self):
        with patch.object(app, "capture", side_effect=self.capture), \
                patch.object(app, "app_info", side_effect=lambda p: dict(self.info)), \
                patch.object(app, "execute") as execute:
            target, = app.discover()["apps"]
            self.info["version"] = "2.0"
            result = app.app_channels.apply(target, app.discover, app.capture, execute, app.verify_app, False)
        self.assertEqual(result["status"], "current")
        execute.assert_not_called()

    def test_release_metadata_must_match(self):
        self.cask["version"] = "2.0,different-build"
        preview = self.run_cli(check=True)
        self.assertTrue(preview["errors"])
        self.assertIn("action_required", [r["status"] for r in self.run_cli()["results"]])
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_ambiguous_target_blocks_both_casks_in_either_order(self):
        other = dict(self.cask, token="other", full_token="other", auto_updates=False)
        original = self.capture
        for owners in ([other, self.cask], [self.cask, other]):
            def capture(cmd, **kwargs):
                if cmd[:2] == ["brew", "info"]:
                    return json.dumps({"casks": owners})
                if cmd[:2] == ["brew", "outdated"]:
                    return json.dumps({"casks": [{"name": "other"}, {"name": "claude"}]})
                return original(cmd, **kwargs)

            with self.subTest(owners=[x["token"] for x in owners]), patch.object(self, "capture", capture):
                data = self.run_cli()
                self.assertFalse(any("--cask" in c for c in self.commands))
                self.assertIn("action_required", [r["status"] for r in data["results"]])

    def test_unselected_receipts_cannot_both_upgrade_one_app(self):
        self.config.unlink()
        self.cask["auto_updates"] = False
        other = dict(self.cask, token="other", full_token="other")
        original = self.capture
        def capture(cmd, **kwargs):
            if cmd[:2] == ["brew", "info"]:
                return json.dumps({"casks": [self.cask, other]})
            if cmd[:2] == ["brew", "outdated"]:
                return json.dumps({"casks": [{"name": n} for n in ("claude", "other", "allowed")]})
            return original(cmd, **kwargs)
        with patch.object(self, "capture", capture):
            self.assertTrue(self.run_cli(check=True)["errors"])
            self.assertIn("action_required", [r["status"] for r in self.run_cli()["results"]])
        self.assertEqual([cmd for cmd in self.commands if "--cask" in cmd],
                         [["brew", "upgrade", "--cask", "allowed"]])

    def test_receipt_redirect_is_rejected(self):
        original = self.receipt.rename(self.room / "other.json")
        self.receipt.symlink_to(original)
        self.assertIn("action_required", [r["status"] for r in self.run_cli()["results"]])
        self.assertFalse(any("--cask" in c for c in self.commands))

    def test_helper_cannot_replace_an_existing_command(self):
        link = self.home / "bin/cli"
        link.parent.mkdir()
        link.write_text("unrelated")
        self.cask["artifacts"].append({"binary": [str(self.path / "Contents/MacOS/cli")]})
        self.assertIn("action_required", [r["status"] for r in self.run_cli()["results"]])
        self.assertFalse(any("--cask" in c for c in self.commands))
        self.assertEqual(link.read_text(), "unrelated")

    def test_only_safe_cask_names_reach_bulk_upgrade(self):
        for name in ("-f", "tap/../claude", "https://example.org/foo.rb", "foo/bar"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                app.eligible_brew_casks({"casks": [{"name": name}]}, {"claude"})

    def test_external_alias_does_not_redirect_direct_updates(self):
        target = self.home / "Archive/DuoBar.app"
        target.mkdir(parents=True)
        (self.apps / "DuoBar.app").symlink_to(target)
        self.info.update(name="DuoBar", path=str(target), bundle_id="com.mikeli.duobar")
        with patch.object(app, "capture", side_effect=self.capture), \
                patch.object(app, "app_info", side_effect=lambda path: dict(self.info) if path == target else None):
            row, = app.discover()["apps"]
        self.assertEqual(row["source"], "vendor")


class NewAppTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.apps = self.home / "Applications"
        self.bundle = self.apps / "New Tool.app"
        self.bundle.mkdir(parents=True)
        self.cache = self.home / "Library/Caches/Homebrew"
        index = self.cache / "api/cask_names.txt"
        index.parent.mkdir(parents=True)
        index.write_text("new-tool\n")
        self.info = dict(name="New Tool", path=str(self.bundle), version="1.0", bundle_id="com.example.newtool",
                         app_store=False, update_feed="")
        self.cask = dict(token="new-tool", full_token="new-tool", tap="homebrew/cask", version="1.0",
                         sha256="a" * 64, installed=None, auto_updates=None,
                         artifacts=[{"app": [self.bundle.name], "target": str(self.bundle)},
                                    {"uninstall": [{"quit": self.info["bundle_id"]}]}])
        self.store = []
        self.commands = []
        self.registered = False
        self.signed = True
        for ctx in (patch.object(app, "HOME_DIR", self.home), patch.object(app, "APP_DIRS", (self.apps,)),
                    patch.dict(app.os.environ, HOMEBREW_CACHE=str(self.cache)),
                    patch.object(app, "app_info", side_effect=lambda path: dict(self.info)),
                    patch.object(app, "capture", side_effect=self.capture),
                    patch.object(app, "execute", side_effect=self.execute),
                    patch.object(app.skill_updates, "manage", return_value={"results": [], "broken": []})):
            ctx.start()
            self.addCleanup(ctx.stop)

    def capture(self, cmd, **kwargs):
        if cmd[0] == "mas":
            return json.dumps(self.store)
        if cmd[:2] == ["brew", "info"]:
            if "--installed" in cmd:
                return json.dumps({"casks": [self.cask] if self.registered else []})
            self.assertEqual(cmd[-1], "homebrew/cask/new-tool")
            return json.dumps({"casks": [self.cask]})
        if cmd[:2] == ["brew", "outdated"]:
            return json.dumps({"casks": [{"name": "new-tool"}] if self.registered else []})
        if cmd[0] in ("codesign", "spctl"):
            if not self.signed:
                raise RuntimeError("unsigned")
            return ""
        raise AssertionError(cmd)

    def execute(self, cmd, *args, **kwargs):
        self.commands.append(cmd)
        if "--adopt" in cmd:
            self.registered = True
            self.cask["installed"] = "1.0"
        return 0

    def test_new_manual_install_is_registered_once_then_owned_by_brew(self):
        inventory = app.discover()
        self.assertEqual(inventory["apps"][0]["source"], "homebrew-candidate")
        preview = app.check_updates(inventory)
        self.assertTrue(preview["checks"][-1]["will_register"])
        with patch.object(app.ui, "plain_line") as line:
            app.human_output(preview)
            line.assert_any_call("Will register with Homebrew · New Tool")
        self.assertEqual(self.commands, [])
        self.assertIn("adopted", [r["status"] for r in app.update(inventory)["results"]])
        self.assertEqual([cmd for cmd in self.commands if "--cask" in cmd],
                         [["brew", "install", "--cask", "--adopt", "--require-sha", "homebrew/cask/new-tool"]])
        self.assertEqual(app.discover()["apps"][0]["source"], "homebrew")
        app.update(app.discover())
        self.assertEqual(sum("--adopt" in cmd for cmd in self.commands), 1)
        self.assertIn(["brew", "upgrade", "--cask"], self.commands)

    def test_name_alone_is_insufficient_or_another_channel_owns_app(self):
        original = self.cask
        artifact = original["artifacts"][0]
        for change in (dict(artifacts=[artifact]), dict(artifacts=[artifact, {"uninstall": [{"quit": "other"}]}]),
                       dict(artifacts=original["artifacts"] + [{"pkg": ["extra.pkg"]}]),
                       dict(tap="third/party"), dict(sha256="no_check"), dict(pinned=True),
                       dict(auto_updates=True), dict(version="1.1"), dict(installed="1.0")):
            with self.subTest(change=change):
                self.cask = dict(original, **change)
                self.assertEqual(app.discover()["apps"][0]["source"], "vendor")
        self.cask = original
        self.signed = False
        self.assertEqual(app.discover()["apps"][0]["source"], "vendor")
        self.signed = True
        self.info["update_feed"] = "https://example.org"
        self.assertEqual(app.discover()["apps"][0]["source"], "vendor")
        self.info["update_feed"] = ""
        self.store = [{"bundleID": self.info["bundle_id"]}]
        self.assertEqual(app.discover()["apps"][0]["source"], "app-store")
        self.store.clear()
        with patch.object(app, "user_excluded_casks", return_value={"new-tool"}):
            self.assertNotEqual(app.discover()["apps"][0]["source"], "homebrew-candidate")
        self.assertEqual(self.commands, [])

    def test_package_receipt_prevents_second_direct_install_and_yields_to_store(self):
        self.registered = True
        self.info.update(bundle_id="com.fortinet.FortiClient")
        self.cask.update(token="forticlient-vpn", full_token="forticlient-vpn", installed="1.0",
                         artifacts=[{"pkg": ["Client.pkg"]}])
        inventory = app.discover()
        self.assertEqual(inventory["apps"][0]["source"], "homebrew")
        with patch.object(app, "vendor_update") as direct:
            app.update(inventory)
            direct.assert_not_called()
        self.store = [{"bundleID": self.info["bundle_id"]}]
        inventory = app.discover()
        self.assertEqual(inventory["apps"][0]["source"], "app-store")
        self.assertIn("forticlient-vpn", app.excluded_casks(inventory))

    def test_known_bundle_still_needs_verified_official_cask(self):
        with patch.dict(app.BREW_APPS, {self.info["bundle_id"]: "new-tool"}):
            candidate = app.discover()["apps"][0]
            self.assertNotIn("catalog_sha256", candidate)
            self.cask["tap"] = "other/tap"
            with self.assertRaises(ValueError):
                app.safe_adopt(candidate, explicit=False)
            self.assertEqual(self.commands, [])

    def test_owner_change_after_discovery_stops_adoption(self):
        candidate = app.discover()["apps"][0]
        self.store.append({"bundleID": self.info["bundle_id"]})
        with self.assertRaisesRegex(RuntimeError, "channel changed"):
            app.safe_adopt(candidate, explicit=False)
        self.assertEqual(self.commands, [])

    def test_duplicate_or_unavailable_catalog_leaves_vendor_in_charge(self):
        original = self.capture
        def capture(cmd, **kwargs):
            if cmd[-1] == "homebrew/cask/new-tool":
                raise app.subprocess.TimeoutExpired(cmd, 20)
            return original(cmd, **kwargs)
        with patch.object(app, "capture", side_effect=capture):
            self.assertEqual(app.discover()["apps"][0]["source"], "vendor")
        (self.apps / "Another Copy.app").mkdir()
        self.assertEqual(app.discover()["counts"], {"vendor": 2})
        self.assertEqual(self.commands, [])

    def test_changed_catalog_or_app_never_triggers_install(self):
        candidate = app.discover()["apps"][0]
        self.assertEqual(candidate["source"], "homebrew-candidate")
        for change in ({"sha256": "b" * 64}, {"tap": "other/tap"}):
            with patch.dict(self.cask, change), self.assertRaises((RuntimeError, ValueError)):
                app.safe_adopt(candidate, explicit=False)
        self.info["app_store"] = True
        with self.assertRaises(RuntimeError):
            app.safe_adopt(candidate, explicit=False)
        self.assertEqual(self.commands, [])
