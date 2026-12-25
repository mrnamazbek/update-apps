import contextlib
import io
import json
import os
import re
import subprocess
import unittest
from unittest.mock import patch

import update_apps as app
import update_apps_ui as ui


def preview(count=2):
    formulae = [{"name": f"pkg{i}", "installed_versions": ["1.0"], "current_version": "1.2"}
                for i in range(count)]
    store = [{"displayName": "Notes", "version": "3", "latestVersion": "4"}]
    return {"checks": [{"source": "homebrew", "outdated": {"formulae": formulae}},
                       {"source": "app-store", "outdated": store}],
            "errors": [], "adoption_candidates": [], "vendor_managed": []}


@contextlib.contextmanager
def terminal(columns=64, *, color=False, tty=True, term="xterm"):
    output = io.StringIO()
    output.isatty = lambda: tty
    with contextlib.redirect_stdout(output), patch.dict(os.environ, TERM=term), \
            patch.object(ui.shutil, "get_terminal_size", return_value=os.terminal_size((columns, 20))):
        if color:
            os.environ.pop("NO_COLOR", None)
        else:
            os.environ["NO_COLOR"] = ""
        yield output


class TerminalTests(unittest.TestCase):
    def test_shared_chart_scale_only_receives_provider_totals(self):
        fixture = "banner\nBrew formulae |████| 2\nApp Store |▓▓  | 1\n"
        with terminal() as out, patch.object(ui.shutil, "which", return_value="/bin/chartli"), \
                patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, fixture)) as run:
            ui.Report().show(preview())
        args, kwargs = run.call_args
        self.assertNotIn("pkg0", repr(args))
        self.assertEqual(kwargs["input"], "0 0\n2 2\n2 1\n")
        self.assertFalse(kwargs.get("shell"))
        self.assertLessEqual(kwargs["timeout"], 3)
        self.assertNotIn("banner", out.getvalue())
        self.assertNotIn("\x1b", out.getvalue())
        self.assertIn("Brew formulae  2  ████", out.getvalue())
        self.assertIn("App Store      1  ▓▓", out.getvalue())
        self.assertIn("3 app updates available", out.getvalue())
        self.assertIn("1.0 → 1.2", out.getvalue())
        self.assertIn("3 → 4", out.getvalue())

    def test_mas_installed_and_new_versions_in_terminal_and_plain_text(self):
        data = preview(0)
        data["checks"][1]["outdated"] = [
            {"name": "Editor", "version": "1.2", "newVersion": "1.3", "installerVersionID": "99"}]
        with terminal() as out:
            ui.Report().show(data)
            self.assertIn("1.2 → 1.3", out.getvalue())
        with terminal() as out:
            app.human_output(data)
            self.assertIn("1.2 -> 1.3", out.getvalue())

    def test_current_and_single_source_skip_chartli(self):
        with terminal() as out, patch.object(ui.shutil, "which") as which:
            ui.Report().show({"checks": [{"source": "app-store", "outdated": []}]})
            self.assertEqual(len(out.getvalue().splitlines()), 2)
            self.assertIn("Managed apps up to date", out.getvalue())
            ui.Report().show(preview(0))
            self.assertIn("1 app update available", out.getvalue())
            which.assert_not_called()

    def test_missing_chartli_and_failed_or_malformed_charts_keep_exact_totals(self):
        for failure in (OSError(), subprocess.TimeoutExpired("chartli", 2),
                        subprocess.CompletedProcess([], 1, ""),
                        subprocess.CompletedProcess([], 0, "Brew formulae |██| 8\nApp Store |█| 1"),
                        subprocess.CompletedProcess([], 0, "Brew formulae |\x1b[2J| 2\nApp Store |█| 1")):
            with self.subTest(failure=failure), terminal() as out, \
                    patch.object(ui.shutil, "which", return_value="/bin/chartli"), \
                    patch.object(ui.subprocess, "run", side_effect=[failure]):
                ui.Report().show(preview())
                self.assertIn("3 app updates available", out.getvalue())
                self.assertIn("Brew formulae  2\n", out.getvalue())
                self.assertIn("Notes", out.getvalue())
                self.assertNotIn("\x1b", out.getvalue())

    def test_partial_check_is_actionable_without_false_success_or_run_hint(self):
        data = preview(0)
        data["errors"] = [{"source": "Homebrew", "error": "offline"}]
        data["checks"].append({"source": "homebrew-candidate", "name": "Manual app",
                               "update_available": True, "installed": "1", "latest": "2"})
        with terminal() as out:
            ui.Report().show(data)
        text = out.getvalue()
        self.assertLess(text.index("offline"), text.index("1 app update available"))
        self.assertIn("Check separately · Manual app", text)
        self.assertNotIn("up to date", text)
        self.assertNotIn("Run update-apps", text)

    def test_statuses_and_action_order_work_without_color(self):
        data = {"results": [{"name": "app-store", "status": "completed"},
                            {"name": "DuoBar", "status": "updated", "version": "1.4"},
                            {"name": "VPN", "status": "action_required", "reason": "Open installer"},
                            {"name": "homebrew-casks", "status": "failed", "exit_code": 7}]}
        with terminal() as plain:
            ui.Report().show(data)
        with terminal(color=True) as color:
            ui.Report().show(data)
        text = plain.getvalue()
        self.assertIn("\x1b[31m", color.getvalue())
        self.assertEqual(re.sub(r"\x1b\[[0-9;]+m", "", color.getvalue()), text)
        self.assertLess(text.index("Homebrew apps — exit 7"), text.index("Open installer"))
        self.assertLess(text.index("Needs attention"), text.index("Updated · DuoBar · 1.4"))
        self.assertIn("Completed · App Store", text)
        self.assertNotIn("Updated · App Store", text)

    def test_responsive_width_and_unsafe_control_sequences(self):
        data = preview(7)
        data["checks"][0]["outdated"]["formulae"][0]["name"] = "\033]52;c;bad\007\r\n工具" * 6
        data["errors"] = [{"source": "source", "error": "\u202eBad\t" + "長" * 60}]
        for width in (26, 30, 39, 40, 64, 128):
            with self.subTest(width=width), terminal(width) as out, patch.object(ui.shutil, "which", return_value=None):
                ui.Report().show(data)
                text = out.getvalue()
                self.assertNotRegex(text, r"[\x00-\x09\x0b-\x1f\u202e]")
                self.assertTrue(all(ui.cells(line) <= width for line in text.splitlines()))
                self.assertIn("工具", text)
                self.assertIn("+2 more", text)
                self.assertNotIn("pkg6", text)

    def test_inventory_groups_apps_and_keeps_their_update_channel(self):
        data = {"apps": [{"name": "Notes", "version": "7", "source": "app-store", "updater": "mas"},
                         {"name": "App", "version": "8", "source": "homebrew", "updater": "app-cask"}]}
        with terminal() as out:
            ui.Report().show(data)
        self.assertIn("Mac App Store", out.getvalue())
        self.assertIn("8 · app-cask", out.getvalue())
        self.assertEqual(out.getvalue().count("Notes"), 1)
        with terminal(26) as narrow:
            ui.Report().show(data)
            self.assertTrue(all(ui.cells(line) <= 26 for line in narrow.getvalue().splitlines()))

    def test_cli_interactive_dry_run_and_unstyled_fallbacks(self):
        data = preview(6)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(app.sys, "platform", "darwin"))
            stack.enter_context(patch.object(app, "discover", return_value={}))
            stack.enter_context(patch.object(app, "check_updates", return_value=data))
            stack.enter_context(patch.object(app, "include_configured_dev", create=True))
            which = stack.enter_context(patch.object(ui.shutil, "which", return_value=None))
            update = stack.enter_context(patch.object(app, "update"))
            with terminal() as out:
                self.assertEqual(app.main(["update", "--dry-run"]), 0)
                self.assertIn("7 app updates available", out.getvalue())
                self.assertIn("update-apps check --plain", out.getvalue())
            update.assert_not_called()
            which.reset_mock()
            for flags, kwargs in ((["--plain"], {}), ([], {"term": "dumb"}),
                                  ([], {"tty": False}), ([], {"columns": 23})):
                with terminal(**kwargs) as out:
                    self.assertEqual(app.main(["check", *flags]), 0)
                    self.assertNotIn("─", out.getvalue())
                    self.assertIn("pkg5", out.getvalue())
            with terminal(color=True) as out:
                self.assertEqual(app.main(["--json", "check"]), 0)
                self.assertEqual(json.loads(out.getvalue()), {"ok": True, "data": data})
            which.assert_not_called()

    def test_cli_update_error_still_returns_two(self):
        with terminal() as out, patch.object(app.sys, "platform", "darwin"), \
                patch.object(app.os, "geteuid", return_value=501), \
                patch.object(app, "discover", return_value={}), \
                patch.object(app, "include_configured_dev", create=True), \
                patch.object(app, "update_lock", return_value=contextlib.nullcontext()), \
                patch.object(app, "update", return_value={"results": [], "errors": ["Metadata failed"]}):
            self.assertEqual(app.main([]), 2)
            self.assertIn("×  Failed", out.getvalue())
            self.assertIn("Metadata failed", out.getvalue())
            self.assertNotIn("Completed", out.getvalue())

    def test_transient_check_status_is_cleared_after_an_error(self):
        err = io.StringIO()
        err.isatty = lambda: True
        with terminal(), contextlib.redirect_stderr(err):
            with ui.checking(False):
                pass
            self.assertEqual(err.getvalue(), "")
            with self.assertRaises(RuntimeError), ui.checking(True):
                raise RuntimeError("offline")
        self.assertIn("Checking for updates", err.getvalue())
        self.assertTrue(err.getvalue().endswith("\r"))

    def test_plain_views_cannot_emit_terminal_controls_from_metadata(self):
        label = "Odd\033[2J\n\rApp\u202e\007"
        data = {"apps": [{"name": label, "version": "1", "source": "vendor", "updater": "vendor"}],
                "counts": {"vendor": 1}}
        with terminal() as out:
            app.human_output(data)
            app.human_output({"results": [{"name": "Agent", "status": "failed", "reason": label}]})
        self.assertNotRegex(out.getvalue(), r"[\x00-\x09\x0b-\x1f\u202e]")
        self.assertEqual(out.getvalue().count("Odd"), 2)
        self.assertNotIn("\nApp", out.getvalue())
