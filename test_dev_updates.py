"""Developer updates are tested without invoking package managers or the network."""

import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

import dev_updates as dev


def command(*args):
    parser = argparse.ArgumentParser()
    dev.add_parser(parser.add_subparsers())
    return dev.run(parser.parse_args(["dev", *args]))


def wheel(name="fastapi", version="0.110.0"):
    return {"metadata": {"name": name, "version": version},
            "download_info": {"url": "https://files.pythonhosted.org/packages/dist.whl",
                              "archive_info": {"hashes": {"sha256": "a" * 64}}}}


class SelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        config = patch.object(dev, "CONFIG", self.base / "dev.json")
        config.start()
        self.addCleanup(config.stop)

    def test_no_default_modifications(self):
        self.assertIsNone(dev.configured("update"))
        with self.assertRaisesRegex(ValueError, "Select"):
            command("update")

    @patch.object(dev, "_collect", return_value=({}, 0))
    def test_preview_and_explicit_targets_replace_config(self, collect):
        dev.CONFIG.write_text('{"runtimes":["uv:3.13"]}')
        command("update", "--dry-run", "--runtime", "pyenv:3.12", "--runtime", "pyenv:3.12")
        collect.assert_called_once_with("check", ["pyenv:3.12"], {}, discover=False, automatic=False)

    @patch.object(dev, "_collect")
    def test_regular_update_deduplicates_brew_and_package_names(self, collect):
        env = self.base / "venv"
        dev.CONFIG.write_text(json.dumps({"runtimes": ["brew:node", "pyenv:3.12"],
                                          "environments": [{"venv": str(env), "packages": ["Foo.bar", "foo_bar"]}]}))
        dev.configured("update")
        collect.assert_called_once_with("update", ["pyenv:3.12"], {env: (["foo-bar"], False, None)})

    @patch.object(dev, "_apply")
    @patch.object(dev, "_venv", return_value="venv/bin/python")
    @patch.object(dev, "_installed", return_value={"fastapi": "0.141.1", "foo": "2.7.post1"})
    @patch.object(dev, "_pip")
    def test_configured_resolver_caps_each_major_and_validates_report(self, pip, installed, venv, apply):
        spec = {"venv": str(self.base / "env"), "packages": ["fastapi", "foo"], "allow_new_deps": True}
        dev.CONFIG.write_text(json.dumps({"environments": [spec]}))
        ok = json.dumps({"version": "1", "install": [wheel(version="0.168.0"), wheel("new-lib", "3.0")]})
        bad = json.dumps({"version": "1", "install": [wheel(version="1.0")]})
        pip.side_effect = ["", ok, "", bad, "", bad]
        data, code = command("update", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(data["results"][0]["latest"]["new-lib"], "3.0")
        self.assertEqual(pip.call_args.args[-2:], ("fastapi>=0.141.1,<1", "foo>=2.7.post1,<3"))
        data, code = dev.configured("update")
        self.assertEqual(code, 2)
        self.assertEqual(data["results"][0]["status"], "action_required")
        self.assertIn("major", dev.human_output(data))
        self.assertIn("fastapi>=0.141.1,<1", pip.call_args.args)
        apply.assert_not_called()
        data, code = command("check", "--venv", spec["venv"], "--package", "fastapi")
        self.assertEqual(code, 0)
        self.assertEqual(pip.call_args.args[-1], "fastapi")
        self.assertEqual(data["results"][0]["latest"], {"fastapi": "1.0"})

    @patch.object(dev, "_collect")
    def test_invalid_selection_does_not_start(self, collect):
        for args in (("--runtime", "brew:--force"), ("--runtime", "rustup:nightly"), ("--runtime", "uv:3"),
                     ("--venv", "relative", "--package", "fastapi"), ("--allow-new-deps",), ("--package", "foo"),
                     ("--venv", str(self.base), "--package", "fastapi>=1"), ("--venv", str(self.base), "--package", "pip")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                command("update", *args)
        dev.CONFIG.write_text('{"runtimes":["brew:node"], "environments":[{"allow_new_deps":"true"}]}')
        self.assertEqual(dev.configured("update")[1], 2)
        collect.assert_not_called()

    def test_reject_config_alias_and_shared_write(self):
        other = self.base / "config"
        other.write_text("{}")
        dev.CONFIG.symlink_to(other)
        self.assertEqual(dev.configured("check")[1], 2)
        dev.CONFIG.unlink()
        dev.CONFIG.write_text("{}")
        dev.CONFIG.chmod(0o666)
        self.assertEqual(dev.configured("check")[1], 2)

    @patch.object(dev, "_call")
    def test_one_failure_does_not_hide_other_managers(self, run):
        run.side_effect = [RuntimeError("brew missing"), "3.12.11\n"]
        data, code = command("list", "--runtime", "brew:node", "--runtime", "pyenv:3.12")
        self.assertEqual(code, 2)
        self.assertIn("brew missing", dev.human_output(data))
        self.assertIn("pyenv:3.12: listed 3.12.11", dev.human_output(data))


class ManagerTests(unittest.TestCase):
    @patch.object(dev, "_call")
    def test_pyenv_chosen_patch_only_no_selection_change(self, run):
        run.side_effect = ["3.12.9\n3.12.10\n3.12.12rc1\n3.13.1", "3.12.11", "", "3.12.10\n3.12.11"]
        data, code = command("update", "--runtime", "pyenv:3.12")
        self.assertEqual(code, 0)
        self.assertEqual(data["results"][0]["current"], "3.12.10")
        self.assertEqual(run.call_args_list, [call("pyenv", "versions", "--bare"),
                         call("pyenv", "latest", "--known", "3.12"),
                         call("pyenv", "install", "3.12.11", timeout=2400), call("pyenv", "versions", "--bare")])

    @patch.object(dev, "_call", side_effect=["3.12.9", "3.13.1"])
    def test_wrong_minor_blocked(self, run):
        self.assertEqual(command("update", "--runtime", "pyenv:3.12")[1], 2)
        self.assertEqual(run.call_count, 2)

    @patch.object(dev, "_call")
    def test_uv_filters_variants_and_checks_install(self, run):
        item = {"implementation": "cpython", "version": "3.13.2", "path": "/python", "variant": "default"}
        installed = json.dumps([item, dict(item, version="3.13.9", variant="freethreaded")])
        run.side_effect = [installed, json.dumps([dict(item, version="3.13.3", url="download")]), "", installed]
        data, code = command("update", "--runtime", "uv:3.13")
        self.assertEqual(code, 2)
        self.assertIn("did not confirm", dev.human_output(data))
        run.assert_any_call("uv", "python", "upgrade", "--no-config", "3.13", timeout=900)

    @patch.object(dev, "_call")
    def test_brew_skips_pins_head_and_non_core(self, run):
        row = {"name": "node", "tap": "homebrew/core", "installed": [{"version": "22"}],
               "versions": {"stable": "23"}, "outdated": True}
        for changed in (dict(pinned=True), dict(disabled=True), dict(installed=[{"version": "HEAD-123"}]),
                        dict(tap="other/tap")):
            run.return_value = json.dumps({"formulae": [dict(row, **changed)]})
            with self.subTest(changed=changed):
                self.assertEqual(command("update", "--runtime", "brew:node")[1], 2)
        self.assertEqual(run.call_count, 4)

    @patch.object(dev, "_call")
    def test_brew_verifies_version_and_revision(self, run):
        row = {"name": "node", "tap": "homebrew/core", "installed": [{"version": "22"}],
               "versions": {"stable": "23"}, "revision": 1, "outdated": True}
        after = dict(row, installed=[{"version": "23_1"}], outdated=False)
        run.side_effect = [json.dumps({"formulae": [row]}), "", json.dumps({"formulae": [after]})]
        data, code = command("update", "--runtime", "brew:node")
        self.assertEqual(code, 0)
        self.assertEqual(data["results"][0]["latest"], "23_1")
        run.assert_any_call("brew", "upgrade", "--formula", "node", timeout=1800)

    @patch("subprocess.run")
    def test_rustup_available_exit_100_only_on_check(self, run):
        host = "stable-aarch64-apple-darwin"
        run.side_effect = [subprocess.CompletedProcess([], code, text) for code, text in (
            (0, host + " (active, default)"), (0, "rustc 1.89.0 (abc)"),
            (100, host + " - update available: 1.89.0 (abc) -> 1.90.0 (def)"),
            (0, ""), (0, "rustc 1.90.0 (def)"), (100, ""), (100, ""))]
        data, code = command("update", "--runtime", "rustup:stable")
        self.assertEqual(code, 0)
        self.assertEqual(data["results"][0]["latest"], "1.90.0")
        self.assertEqual(run.call_args_list[2].args[0], ("rustup", "check", "--no-self-update"))
        self.assertEqual(run.call_args_list[3].args[0], ("rustup", "update", "--no-self-update", host))
        for args in (("rustup", "update"), ("brew", "check")):
            with self.assertRaises(RuntimeError):
                dev._call(*args)

    @patch.object(dev, "_call")
    def test_rustup_no_ambiguous_or_implicit_install(self, run):
        for out in ("nightly-host", "stable-host1\nstable-host2"):
            run.return_value = out
            data, code = command("update", "--runtime", "rustup:stable")
            self.assertEqual(code, 2)
            self.assertEqual(data["results"][0]["status"], "action_required")
        self.assertEqual(run.call_count, 2)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "venv"
        self.python = self.root / "bin/python"
        self.python.parent.mkdir(parents=True)
        self.python.touch()
        (self.root / "lib").mkdir()
        (self.root / "pyvenv.cfg").write_text(f"home = {self.base}/home\ninclude-system-site-packages = false\n")
        self.installed = {"fastapi": "0.99.0"}

    def test_all_compatible_is_config_only_and_retains_project_guard(self):
        config = {"environments": [{"venv": str(self.root), "packages": "all-compatible"}]}
        self.assertEqual(dev._validate(config)[1][self.root], ("all-compatible", False, None))
        with patch.object(dev, "_collect") as collect:
            command("list", "--venv", str(self.root), "--package", "all-compatible")
            self.assertEqual(collect.call_args.args[2][self.root][0], ["all-compatible"])
        (self.base / "uv.lock").touch()
        with self.assertRaisesRegex(ValueError, "Project or locked"):
            dev._libraries(self.root, dev.ALL_COMPATIBLE, True, "update")

    @patch.object(dev, "_call")
    @patch.object(dev, "_pip")
    def test_protected_roots_and_transitive_packages(self, pip, run):
        roots = ["dbt-vertica", "dbt-core", "vertica-python", "pip", "oracledb", "psycopg2-binary"]
        rows = [{"metadata": {"name": name, "version": "1.0"}, "installer": "pip"}
                for name in roots + ["pydantic", "python_dotenv", "numpy", "local", "external"]]
        rows[-2]["direct_url"] = {}
        rows[-1]["installer"] = "custom"
        pip.return_value = json.dumps({"installed": rows})
        run.return_value = '["python-dotenv","pydantic"]'
        versions, names = dev._compatible("python")
        self.assertEqual(names, ["numpy"])
        self.assertEqual(set(json.loads(run.call_args.args[-1])), set(roots + ["local", "external"]))
        self.assertIn("python-dotenv", versions)

    @patch.object(dev, "_call", return_value="[]")
    @patch.object(dev, "_venv", return_value="python")
    def test_new_library_joins_next_run_once_and_removed_library_stays_absent(self, venv, run):
        config = {"environments": [{"venv": str(self.root), "packages": "all-compatible"}]}
        packages = {"pip": "25.1"}
        def pip(python, cmd, *args):
            if cmd == "inspect":
                return json.dumps({"installed": [{"metadata": {"name": n, "version": v}, "installer": "pip"}
                                                  for n, v in packages.items()]})
            if cmd == "check":
                return ""
            self.assertEqual(cmd, "install")
            self.assertIn("--dry-run", args)
            self.assertEqual(args[-1], f"new-tool>={packages['new-tool']},<2")
            updates = [wheel("new-tool", "1.1")] if packages["new-tool"] == "1.0" else []
            return json.dumps({"version": "1", "install": updates})

        def apply(root, names, installed, changes, pins, **kwargs):
            self.assertEqual(names, ["new-tool"])
            self.assertEqual(changes, {"new-tool": "1.1"})
            packages.update(changes)
            return "snapshot"

        def scan(action):
            data, code = dev.configured(action)
            self.assertEqual(code, 0, data)
            return data["results"][0]

        with patch.object(dev, "_config", return_value=config), patch.object(dev, "_pip", side_effect=pip), \
                patch.object(dev, "_apply", side_effect=apply) as write:
            self.assertEqual(scan("check")["eligible"], 0)
            packages["new-tool"] = "1.0"
            self.assertEqual(scan("check")["status"], "available")
            write.assert_not_called()
            self.assertEqual(scan("update")["status"], "updated")
            self.assertEqual(scan("update")["status"], "current")
            del packages["new-tool"]
            self.assertEqual(scan("update")["eligible"], 0)
            write.assert_called_once()

    def test_frozen_constraints_and_plan_reject_unexpected_changes(self):
        installed = {"fastapi": "0.99.0", "dbt-core": "1.8.5", "python-dotenv": "0.21.1"}
        for item in [wheel("python-dotenv", "1.0"), wheel("dbt-new-adapter", "2.0"), wheel("fastapi", "1.0")]:
            def resolve(*args):
                frozen = Path(args[args.index("--constraint") + 1]).read_text().splitlines()
                self.assertEqual(frozen, ["dbt-core==1.8.5", "python-dotenv==0.21.1"])
                self.assertEqual(args[-1], "fastapi>=0.99.0,<1")
                return json.dumps({"version": "1", "install": [item]})
            with patch.object(dev, "_pip", side_effect=resolve), self.assertRaises(dev.ReviewRequired):
                dev._resolve("python", installed, ["fastapi"], True, True)

    @patch.object(dev, "_venv", return_value="venv/bin/python")
    @patch.object(dev, "_pip")
    def test_bulk_smoke_failure_restores_previous_files(self, pip, venv):
        state = self.root / "state"
        state.write_text("before")
        def install(*args):
            if args[1] == "install":
                state.write_text("after")
        pip.side_effect = install
        with patch.object(dev, "_compatible", return_value=(self.installed, ["fastapi"])), \
                patch.object(dev, "_installed", return_value={"fastapi": "0.110.0"}), \
                patch.object(dev, "_smoke", side_effect=[None, RuntimeError("dbt import failed")]), \
                self.assertRaisesRegex(RuntimeError, "Restored previous environment"):
            dev._apply(self.root, ["fastapi"], self.installed, {"fastapi": "0.110.0"}, "pins", bulk=True)
        self.assertEqual(state.read_text(), "before")

    def test_same_versions_but_new_protected_dependency_blocks_install(self):
        with patch.object(dev, "_venv", return_value="python"), \
                patch.object(dev, "_compatible", return_value=(self.installed, [])), \
                patch.object(dev, "_pip") as pip, self.assertRaisesRegex(ValueError, "protected dependencies"):
            dev._apply(self.root, ["fastapi"], self.installed, {"fastapi": "0.110.0"}, "pins", bulk=True)
        pip.assert_not_called()
        self.assertFalse(list(self.base.glob(".update-apps-backup-*")))

    def patch_fixture(self):
        for ver in ("3.12.15", "3.12.16"):
            folder = self.base / "versions" / ver / "bin"
            folder.mkdir(parents=True)
            (folder / "python3.12").touch()
            (folder / "python3").symlink_to("python3.12")
        old = self.base / "versions/3.12.15/bin"
        self.python.unlink()
        self.python.symlink_to("python3")
        (self.root / "bin/python3.12").symlink_to("python3")
        (self.root / "bin/python3").symlink_to(old / "python3")
        (self.root / "pyvenv.cfg").write_text(
            f"home = {old}\ninclude-system-site-packages = false\nversion = 3.12.15\ncustom = kept\n")
        return {"name": "pyenv:3.12", "latest": "3.12.16"}

    def probe(self, *cmd):
        if cmd[0] == "pyenv":
            return str(self.base)
        if "sys.prefix" in cmd[-1]:
            return str(self.root)
        return Path(cmd[0]).resolve().parent.parent.name + " cpython-312-darwin arm64"

    def test_python_patch_only_preserves_config_and_original_launcher_in_backup(self):
        runtime = self.patch_fixture()
        with patch.object(dev, "_call", side_effect=self.probe), patch.object(dev, "_installed", return_value=self.installed), \
                patch.object(dev, "_pip", side_effect=["", '{"version":"1","install":[]}', ""]) as pip:
            result = dev._libraries(self.root, ["fastapi"], False, "update", runtime)
        self.assertEqual(result["latest"], {"python": "3.12.16"})
        self.assertIn("custom = kept", (self.root / "pyvenv.cfg").read_text())
        self.assertIn("3.12.16", str(self.python.resolve()))
        self.assertIn("3.12.15", str((Path(result["backup"]) / "bin/python").resolve()))
        self.assertNotIn("--require-hashes", str(pip.call_args_list))

    def test_python_patch_rollback_and_series_guard(self):
        runtime = self.patch_fixture()
        with patch.object(dev, "_call", side_effect=self.probe), patch.object(dev, "_installed", return_value=self.installed), \
                patch.object(dev, "_pip", side_effect=RuntimeError("incompatible packages")):
            with self.assertRaises(dev.ReviewRequired):
                dev._patch_plan(self.root, dict(runtime, latest="3.13.1"))
            with self.assertRaisesRegex(RuntimeError, "Restored previous environment"):
                dev._apply(self.root, ["fastapi"], self.installed, {}, "", patch=(runtime, ("3.12.15", "3.12.16")))
        self.assertIn("3.12.15", str(self.python.resolve()))
        self.assertIn("version = 3.12.15", (self.root / "pyvenv.cfg").read_text())

    @patch.object(dev, "_call")
    def test_check_project_markers_before_running(self, run):
        for name in (".git", "uv.lock", "pyproject.toml", ".python-version", "requirements-test.txt",
                     "setup.py", "setup.cfg", "pylock.toml", "pylock.dev.toml"):
            path = self.base / name
            path.touch()
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Project or locked"):
                dev._venv(self.root)
            path.unlink()
        run.assert_not_called()

    @patch.object(dev, "_call")
    def test_reject_external_python_and_aliased_venv(self, run):
        alias = self.base / "alias"
        alias.symlink_to(self.root)
        with self.assertRaises(ValueError):
            dev._venv(alias)
        self.python.unlink()
        other = self.base / "python3"
        other.touch()
        self.python.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "Interpreter"):
            dev._venv(self.root)
        run.assert_not_called()

    @patch.object(dev, "_call")
    def test_escaped_site_packages_and_system_packages_blocked(self, run):
        site = self.root / "lib/python3.12/site-packages"
        site.parent.mkdir()
        site.symlink_to(self.base)
        with self.assertRaises(ValueError):
            dev._venv(self.root)
        site.unlink()
        (self.root / "pyvenv.cfg").write_text(f"home = {self.base}\ninclude-system-site-packages = true\n")
        with self.assertRaises(ValueError):
            dev._venv(self.root)
        run.assert_not_called()

    @patch.object(dev, "_pip")
    def test_direct_or_missing_package_blocked(self, pip):
        pip.return_value = json.dumps({"installed": [{"metadata": {"name": "fastapi", "version": "0.99.0"},
                                                        "installer": "pip", "direct_url": {}}]})
        for names in (["fastapi"], ["missing"]):
            with self.assertRaises(ValueError):
                dev._installed(str(self.python), names)

    def test_plan_requires_stable_pypi_sha256_wheel(self):
        for field, value in (("url", "https://example.com/fixture.whl"),
                             ("url", "https://files.pythonhosted.org/fixture.tar.gz"),
                             ("archive_info", {"hashes": {"sha256": "bad"}})):
            item = wheel()
            item["download_info"][field] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                dev._plan({"version": "1", "install": [item]}, self.installed, ["fastapi"])
        for item in (dict(wheel(), is_direct=True), dict(wheel(), is_yanked=True), wheel(version="0.120rc1")):
            with self.assertRaises(ValueError):
                dev._plan({"version": "1", "install": [item]}, self.installed, ["fastapi"])

    def test_no_downgrades_reinstalls_or_unselected_changes(self):
        for item in (wheel(version="0.9.0"), wheel(version="0.99"), wheel(name="starlette", version="1.0")):
            with self.assertRaises(dev.ReviewRequired):
                dev._plan({"version": "1", "install": [item]}, dict(self.installed, starlette="0.2"), ["fastapi"])
        self.assertGreater(dev._release("1.0.post1"), dev._release("1.0"))
        self.assertLess(dev._release("1.0.post1"), dev._release("1.0.1"))

    @patch.object(dev, "_apply")
    @patch.object(dev, "_venv", return_value="venv/bin/python")
    @patch.object(dev, "_installed", return_value={"fastapi": "0.99.0"})
    @patch.object(dev, "_pip")
    def test_new_dependency_opt_in_and_preview(self, pip, installed, venv, apply):
        report = json.dumps({"version": "1", "install": [wheel(), wheel("new_lib", "1.0")]})
        pip.side_effect = ["", report, "", report, "", report]
        args = ["update", "--venv", str(self.root), "--package", "fastapi"]
        data, code = command(*args)
        self.assertEqual(code, 2)
        self.assertIn("--allow-new-deps", dev.human_output(data))
        data, code = command(*args, "--allow-new-deps", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(data["results"][0]["latest"], {"fastapi": "0.110.0", "new-lib": "1.0"})
        apply.assert_not_called()
        apply.return_value = "private-backup"
        data, code = command(*args, "--allow-new-deps")
        self.assertIn("private-backup", dev.human_output(data))
        self.assertIn("fastapi==0.110.0 --hash=sha256:" + "a" * 64, apply.call_args.args[-1])

    @patch.object(dev, "_venv", return_value="venv/bin/python")
    @patch.object(dev, "_installed", return_value={"fastapi": "0.99.0"})
    @patch.object(dev, "_pip")
    def test_restore_partial_install_and_preserve_failed_copy(self, pip, installed, venv):
        marker = self.root / "original"
        marker.write_text("clean")

        def partial(*args):
            self.assertIn("--require-hashes", args)
            self.assertIn("--no-deps", args)
            marker.write_text("changed")
            raise RuntimeError("interrupted")

        pip.side_effect = partial
        with self.assertRaisesRegex(RuntimeError, "Restored previous environment"):
            dev._apply(self.root, ["fastapi"], self.installed, {"fastapi": "0.110.0"}, "pins")
        self.assertEqual(marker.read_text(), "clean")
        self.assertEqual(next(self.base.glob(".update-apps-backup-*/failed/original")).read_text(), "changed")

    @patch.object(dev, "_venv", return_value="venv/bin/python")
    @patch.object(dev, "_installed", return_value={"fastapi": "0.100.0"})
    @patch.object(dev, "_pip")
    def test_concurrent_change_prevents_install(self, pip, installed, venv):
        with self.assertRaisesRegex(ValueError, "changed during resolution"):
            dev._apply(self.root, ["fastapi"], self.installed, {"fastapi": "0.110.0"}, "pins")
        pip.assert_not_called()


if __name__ == "__main__":
    unittest.main()
