"""Project links must work offline and stay out of routine updates."""

import contextlib
import io
import json
import unittest
from unittest.mock import patch

import update_apps as app


class SupportTests(unittest.TestCase):
    def output(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), patch.object(app.sys, "platform", "linux"), \
                patch.object(app, "discover") as inventory, patch.object(app, "update_lock") as lock, \
                patch("subprocess.Popen") as process, patch("urllib.request.urlopen") as network:
            self.assertEqual(app.main(list(args)), 0)
            for call in (inventory, lock, process, network):
                call.assert_not_called()
        return buf.getvalue()

    def test_explicit_support_offline(self):
        links = json.loads(self.output("support", "--json"))
        repo = "https://github.com/mrnamazbek/update-apps"
        self.assertEqual(links, {"ok": True, "data": {
            "kind": "support", "project": repo, "request": repo + "/issues/new",
            "receipt": "https://update-apps.vercel.app/#receipt",
            "coffee": "https://update-apps.vercel.app/#coffee",
            "sponsor": "https://www.linkedin.com/in/namazbek-bekzhanov/",
        }})
        plain = self.output("--plain", "support")
        self.assertNotIn("\033", plain)
        for name in ("project", "request", "sponsor"):
            self.assertIn(links["data"][name], plain)
        self.assertIn("public", plain.lower())

    def test_no_promotions_in_routine_output(self):
        for data in ({"checks": [], "errors": [], "vendor_managed": [], "adoption_candidates": []}, {"results": [], "errors": []}):
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                app.human_output(data)
            self.assertNotRegex(buf.getvalue().lower(), r"linkedin|sponsor|coffee|gumroad")

    def test_receipt_and_coffee_use_project_site(self):
        links = json.loads(self.output("--json", "support"))["data"]
        for name in ("receipt", "coffee"):
            self.assertEqual(links[name], "https://update-apps.vercel.app/#" + name)
            self.assertIn(links[name], self.output("support"))
