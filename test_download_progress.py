import contextlib
import io
import json
import subprocess
import threading
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import update_apps as app
import update_apps_ui as ui
from test_update_apps_ui import terminal


class DownloadTests(unittest.TestCase):
    def test_meter_formats_rate_eta_and_estimated_sizes(self):
        meter = ui.Transfer("Homebrew", 10, estimated=True)
        meter.line(11, ("index", 2_000_000, 8_000_000), 80)
        text = meter.line(13, ("index", 4_000_000, 8_000_000), 80)
        self.assertIn("≈50%", text)
        self.assertIn("1.0 MB/s", text)
        self.assertIn("ETA 00:04", text)
        self.assertIn("━", text)
        self.assertLess(ui.cells(text), 80)
        for size in (8_000_000, 9_000_000):
            text = meter.line(14, ("index", size, 8_000_000), 80)
            self.assertNotIn("100%", text)
            self.assertNotIn("ETA", text)

    def test_stall_and_retry_do_not_reuse_old_rate(self):
        meter = ui.Transfer("Download", 0)
        meter.line(1, (1, 1000, 4000), 80)
        self.assertIn("ETA", meter.line(2, (1, 2000, 4000), 80))
        stalled = meter.line(10, (1, 2000, 4000), 80)
        self.assertIn("Waiting", stalled)
        self.assertNotIn("ETA", stalled)
        self.assertNotIn("ETA", meter.line(11, (1, 2500, 4000), 80))
        self.assertNotIn("ETA", meter.line(11.5, (1, 50, 4000), 80))
        self.assertNotIn("ETA", meter.line(12, (2, 200, 4000), 80))
        text = meter.line(13, (2, 400, None), 80)
        self.assertIn("200 B/s", text)
        self.assertNotIn("%", text)
        self.assertNotIn("ETA", text)
        self.assertNotIn("200 B/s", meter.line(14, None, 80))

    def test_narrow_terminal_preserves_useful_values(self):
        meter = ui.Transfer("Download", 0)
        meter.line(1, (1, 1000, 4000), 80)
        for columns in (26, 32, 40, 54, 80, 120):
            line = meter.line(2, (1, 2000, 4000), columns)
            self.assertLess(ui.cells(line), columns)
            self.assertIn("50%", line)
            self.assertIn("/s", line)
            self.assertIn("00:02", line)

    def test_cache_reader_uses_only_recent_regular_files(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            api = cache / "api/internal"
            api.mkdir(parents=True)
            old = api / "packages.arm64_test.jws.json"
            old.write_bytes(b"previous")
            (api / "packages.arm64_test.jws.json.etag.new").write_bytes(b"etag")
            new = old.with_suffix(".json.new")
            with patch.dict(os.environ, HOMEBREW_CACHE=str(cache)), patch.object(ui.time, "time_ns", return_value=0):
                sample = ui.brew_reader(True)
                packages = ui.brew_reader(False)
            new.symlink_to(old)
            self.assertIsNone(sample())
            new.unlink()
            new.write_bytes(b"new")
            self.assertEqual(sample()[1:], (3, 8))
            with patch.object(ui.os, "scandir", side_effect=AssertionError("unnecessary rescan")):
                new.write_bytes(b"newer")
                self.assertEqual(sample()[1:], (5, 8))
            with patch.dict(os.environ, HOMEBREW_CACHE=str(cache)), \
                    patch.object(ui.time, "time_ns", return_value=new.stat().st_ctime_ns + 1):
                self.assertIsNone(ui.brew_reader(True)())
            new.unlink()
            self.assertIsNone(sample())
            files = cache / "downloads"
            files.mkdir()
            (files / "artifact.incomplete").write_bytes(b"data")
            self.assertEqual(packages()[1:], (4, None))

    def test_cli_keeps_progress_off_pipes_and_machine_output(self):
        stderr = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
        stderr.isatty = lambda: True
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stderr(stderr))
            stack.enter_context(patch.object(app.sys, "platform", "darwin"))
            stack.enter_context(patch.object(app.os, "geteuid", return_value=501))
            stack.enter_context(patch.object(app, "discover", return_value={}))
            stack.enter_context(patch.object(app, "include_configured_dev"))
            stack.enter_context(patch.object(app.rustyard, "auto_sync", return_value=None))
            stack.enter_context(patch.object(app, "update_lock", return_value=contextlib.nullcontext()))
            stack.enter_context(patch.object(app.subprocess, "run", return_value=Mock(returncode=0)))
            child = stack.enter_context(patch.object(app.subprocess, "Popen"))
            stack.enter_context(patch.object(ui, "relay_metadata"))
            child.return_value.__enter__.return_value.wait.return_value = 0

            def update(*args, **kwargs):
                app.execute(["brew", "update"], "Refreshing Homebrew metadata")
                return {"results": []}

            stack.enter_context(patch.object(app, "update", side_effect=update))
            for flags, options in ((["--json"], {}), (["--plain"], {}), (["--verbose"], {}),
                                   ([], {"tty": False}), ([], {"columns": 20}), ([], {"term": "dumb"})):
                with terminal(**options) as output:
                    self.assertEqual(app.main(flags), 0)
                    if "--json" in flags:
                        self.assertTrue(json.loads(output.getvalue())["ok"])
            self.assertNotIn(b"\r", stderr.buffer.getvalue())
            child.assert_not_called()
            with terminal():
                self.assertEqual(app.main([]), 0)
            child.assert_called_once()
            self.assertFalse(ui.downloads_enabled())

    def test_direct_download_preserves_bytes_and_uses_response_length(self):
        response = io.BytesIO(b"exact payload")
        response.geturl = lambda: "https://example.org/test"
        response.length = 13
        snapshots = []

        @contextlib.contextmanager
        def observe(label, sample):
            snapshots.append(sample())
            yield True
            snapshots.append(sample())

        with tempfile.TemporaryDirectory() as root, patch.object(ui, "download", observe), \
                patch.object(app.urllib.request, "urlopen", return_value=response):
            dest = Path(root) / "file"
            app.download_file(response.geturl(), dest)
            self.assertEqual(dest.read_bytes(), b"exact payload")
        self.assertEqual([s[1:] for s in snapshots], [(0, 13), (13, 13)])

    def test_manager_output_clears_meter_before_partial_prompt_and_preserves_status(self):
        err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)
        err.isatty = lambda: True
        with terminal(), contextlib.redirect_stderr(err), ui.live_downloads(True), \
                patch.object(app.subprocess, "Popen") as start, patch.object(ui, "brew_reader") as reader, \
                patch.object(ui.select, "select") as select:
            process = start.return_value.__enter__.return_value
            process.stdout.read1.side_effect = [b"Confirm? ", b"cancelled\n", b""]
            process.wait.return_value = 7
            sample = reader.return_value
            sample.return_value = (1, 12000, 24000)
            select.side_effect = [(ready, [], []) for ready in ([], [1], [], [1], [1])]
            self.assertEqual(app.execute(["brew", "update"], "Refreshing Homebrew metadata"), 7)
            self.assertNotIn("stdin", start.call_args.kwargs)
            self.assertEqual(start.call_args.args[0], ["brew", "update", "--quiet"])
            text = err.buffer.getvalue().decode()
            self.assertNotIn("\x1b", text)
            self.assertIn("≈50%", text)
            self.assertRegex(text, r"\r +\rConfirm\? cancelled\n$")
            sample.assert_called_once()

    def test_download_thread_stops_on_interruption(self):
        err = io.StringIO()
        err.isatty = lambda: True
        drawn = threading.Event()
        def sample():
            drawn.set()
            return (1, 1024, 2048)

        with terminal(color=True), contextlib.redirect_stderr(err), ui.live_downloads(True):
            with self.assertRaises(KeyboardInterrupt), ui.download("Download", sample):
                self.assertTrue(drawn.wait(3))
                raise KeyboardInterrupt
        self.assertIn("\x1b[36m", err.getvalue())
        self.assertRegex(err.getvalue(), r"\r +\r$")
        self.assertFalse(any(t.name == "download-progress" for t in threading.enumerate()))

    def test_fetch_keeps_captured_output_and_timeout(self):
        err = io.StringIO()
        err.isatty = lambda: True
        with terminal(), contextlib.redirect_stderr(err), ui.live_downloads(True), \
                patch.object(app.subprocess, "run") as run, patch.object(ui.threading, "Thread") as worker:
            run.return_value = subprocess.CompletedProcess([], 0, "downloaded")
            self.assertEqual(app.capture(["brew", "fetch", "--cask", "sample"], 900), "downloaded")
            self.assertEqual(run.call_args.kwargs["timeout"], 900)
            worker.return_value.start.assert_called_once()
            worker.return_value.join.assert_called_once()
            self.assertFalse(err.getvalue())

    def test_live_read_still_enforces_size_limit(self):
        response = io.BytesIO(b"abcde")
        response.geturl = lambda: "https://example.org/test"
        response.length = 5
        err = io.StringIO()
        err.isatty = lambda: True
        with terminal(), contextlib.redirect_stderr(err), ui.live_downloads(True), \
                tempfile.TemporaryDirectory() as tmp, patch.object(app.urllib.request, "urlopen", return_value=response):
            dest = Path(tmp) / "file"
            with self.assertRaisesRegex(RuntimeError, "size limit"):
                app.download_file(response.geturl(), dest, max_bytes=4)
            self.assertEqual(dest.read_bytes(), b"")
            self.assertFalse(err.getvalue())

    def test_no_worker_for_non_tty_stderr(self):
        with terminal(), contextlib.redirect_stderr(io.StringIO()), ui.live_downloads(True), \
                patch.object(ui.threading, "Thread") as worker, ui.download("Download", lambda: None):
            worker.assert_not_called()
