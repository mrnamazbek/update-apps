import http.client
import io
import json
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import skill_sources as provider
import skill_updates as skills


class GitHubMetadataTests(unittest.TestCase):
    def test_incomplete_metadata_or_timeout_retries_one_read(self):
        url = "https://api.github.com/repos/owner/repo/commits/main"
        for error in (http.client.IncompleteRead(b"partial"), URLError(TimeoutError()), TimeoutError()):
            with self.subTest(error=error), patch.object(skills.urllib.request, "urlopen",
                    side_effect=[error, io.BytesIO(b'{"id":1}')]) as fetch:
                self.assertEqual(skills.read_json(url), {"id": 1})
                self.assertEqual(fetch.call_count, 2)

    def test_metadata_retry_is_bounded_and_respects_other_failures(self):
        url = "https://api.github.com/repos/owner/repo/commits/main"
        for error, count in ((TimeoutError(), 2), (URLError("certificate verification failed"), 1),
                             (HTTPError(url, 403, "forbidden", {}, None), 1)):
            with self.subTest(error=error), patch.object(skills.urllib.request, "urlopen",
                    side_effect=error) as fetch, patch.object(skills, "run") as run:
                with self.assertRaises(type(error)):
                    skills.read_json(url)
                self.assertEqual(fetch.call_count, count)
                run.assert_not_called()

    def test_read_only_gh_fallback_for_exhausted_public_quota(self):
        endpoint = "https://api.github.com/repos/owner/repo/commits?per_page=1"
        quota_error = HTTPError(endpoint, 403, "rate limit exceeded", {"X-RateLimit-Remaining": "0"}, None)
        with patch.object(skills.urllib.request, "urlopen", side_effect=quota_error), \
                patch.object(skills.shutil, "which", return_value="/example/gh"), \
                patch.object(skills, "run", return_value='[{"sha":"example"}]') as run:
            self.assertEqual(skills.read_json(endpoint), [{"sha": "example"}])
            run.assert_called_once_with(
                ["/example/gh", "api", "--hostname", "github.com", "--method", "GET", "repos/owner/repo/commits?per_page=1"],
                timeout=30,
            )
            run.reset_mock()
            with self.assertRaises(HTTPError):
                skills.read_json("https://example.test/repos/owner/repo")
            run.assert_not_called()


class GitHubSkillSourcesTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name).resolve()
        self.name = "example-skill"
        self.source = {
            "name": self.name,
            "repo": "author/repo",
            "path": "skills/" + self.name,
            "ref": "HEAD",
            "description": "An example skill",
            "triggers": ["example workflow"],
        }
        self.target, *self.aliases = provider.skill_paths(self.home, self.name)
        self.state_file = self.home / provider.STATE

    def config(self, sources=None):
        skills.atomic_json(self.home / provider.CONFIG, {"version": 1, "sources": sources if sources is not None else [self.source]})

    def package(self, content="From GitHub", *, name=None):
        text = f"---\nname: {name or self.name}\ndescription: An example skill\n---\n\n{content}\n"
        return {PurePosixPath("SKILL.md"): text.encode(), PurePosixPath("references/notes.txt"): b"original notes"}

    def fixtures(self, contents, revision="a" * 40):
        identities = {path: (provider.blob_id(blob), len(blob), False) for path, blob in contents.items()}
        identities[PurePosixPath("references")] = None

        def download(source, actual_revision, files, destination):
            self.assertEqual(actual_revision, revision)
            for relative, content in contents.items():
                output = destination / relative
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(content)
        return patch.object(provider, "upstream", return_value=(revision, identities)), patch.object(provider, "download_package", side_effect=download)

    def run_source(self, apply=False, recovery=None):
        entries, covered = provider.manage(self.home, skills.inventory(self.home), apply, recovery)
        self.assertEqual(len(entries), 1)
        return entries[0], covered

    def test_missing_config_skips_network_and_filesystem_writes(self):
        with patch.object(provider, "upstream") as remote:
            self.assertEqual(provider.manage(self.home, {}, True), ([], set()))
        remote.assert_not_called()
        self.assertEqual(list(self.home.iterdir()), [])

    def test_install_once_and_read_only_check_share_one_package(self):
        self.config()
        remote, download = self.fixtures(self.package())
        with remote, download as fetch:
            preview, _ = self.run_source()
            self.assertEqual(preview["status"], "update_available")
            self.assertFalse(self.target.exists())
            self.assertFalse(self.state_file.exists())
            fetch.assert_not_called()
            installed, covered = self.run_source(apply=True)
            self.assertEqual(installed["status"], "updated")
            paths = [self.target, *self.aliases]
            self.assertEqual(covered, set(map(str, paths)))
            self.assertTrue(all(alias.is_symlink() and alias.resolve() == self.target for alias in self.aliases))
            self.assertEqual(json.loads(self.state_file.read_text())[str(self.target)], skills.digest_tree(self.target))
            before = self.state_file.stat().st_mtime_ns
            self.assertEqual(self.run_source(apply=True)[0]["status"], "current")
            self.assertEqual(self.state_file.stat().st_mtime_ns, before)
            self.assertEqual(self.target.joinpath("references/notes.txt").read_bytes(), b"original notes")
        fetch.assert_called_once()

    def test_preserve_local_edit_and_other_hosts_conflicting_paths(self):
        self.config()
        foreign = self.aliases[0]
        foreign.mkdir(parents=True)
        (foreign / "SKILL.md").write_text("Local alternate skill")
        remote, download = self.fixtures(self.package())
        with remote, download:
            result, covered = self.run_source(apply=True)
        self.assertEqual(result["status"], "action_required")
        self.assertNotIn(str(foreign), covered)
        self.assertEqual((foreign / "SKILL.md").read_text(), "Local alternate skill")
        self.assertTrue(all(alias.resolve() == self.target for alias in self.aliases[1:]))
        (self.target / "references/notes.txt").write_text("private changes")
        remote, download = self.fixtures(self.package("Upstream revision"), "b" * 40)
        with remote, download as fetch:
            self.assertEqual(self.run_source(apply=True)[0]["status"], "action_required")
        fetch.assert_not_called()
        self.assertEqual((self.target / "references/notes.txt").read_text(), "private changes")

    def test_github_custom_text_and_files_merge_and_do_not_reinstall(self):
        self.config()
        remote, download = self.fixtures(self.package("first\nsecond"))
        with remote, download:
            self.run_source(apply=True)
        local = self.target / "SKILL.md"
        local.write_text(local.read_text().replace("first", "local"))
        (self.target / "private").write_text("keep")
        remote, download = self.fixtures(self.package("first\nupstream"), "b" * 40)
        with remote, download:
            self.assertEqual(self.run_source()[0]["status"], "update_available")
            self.assertIn("local\nsecond", local.read_text())
            result, _ = self.run_source(apply=True)
            self.assertEqual(result["status"], "updated")
            self.assertIn("local\nupstream", local.read_text())
            self.assertIn("local\nsecond", (Path(result["backup"]) / "SKILL.md").read_text())
            self.assertEqual((self.target / "private").read_text(), "keep")
            self.assertEqual(self.run_source(apply=True)[0]["status"], "current")
        remote, download = self.fixtures(self.package("overlap\nupstream"), "c" * 40)
        with remote, download:
            self.assertIn("conflict", self.run_source(apply=True)[0]["reason"])
            self.assertIn("local\nupstream", local.read_text())

    def test_dangling_managed_alias_repaired_and_external_or_live_preserved(self):
        self.config()
        remote, download = self.fixtures(self.package())
        with remote, download:
            self.run_source(apply=True)
            alias = self.aliases[0]
            alias.unlink()
            alias.symlink_to(self.home / "old" / self.name)
            preview = skills.manage("check", self.home)
            self.assertFalse(skills.needs_attention(preview))
            self.assertEqual(preview["results"][0]["status"], "update_available")
            self.assertFalse(alias.exists())
            repaired = skills.manage("update", self.home)
            self.assertEqual(repaired["broken"], [])
            self.assertTrue(alias.samefile(self.target))
            self.assertTrue(Path(repaired["results"][0]["link_backups"][0]).is_symlink())
            self.assertEqual(self.run_source(apply=True)[0]["status"], "current")
            alias.unlink()
            alias.symlink_to(self.home.parent / "foreign" / self.name)
            self.assertTrue(skills.needs_attention(skills.manage("update", self.home)))
            self.assertEqual(alias.resolve(), self.home.parent / "foreign" / self.name)

    def test_updates_keep_backup_and_recover_failed_state_write(self):
        self.config()
        remote, download = self.fixtures(self.package())
        with remote, download:
            self.assertEqual(self.run_source(apply=True)[0]["status"], "updated")
        before = skills.digest_tree(self.target)
        atomic = skills.atomic_json

        def interrupted(path, value):
            if path == self.state_file:
                raise OSError("Could not write state")
            atomic(path, value)

        remote, download = self.fixtures(self.package("Upstream revision"), "b" * 40)
        with remote, download, patch.object(skills, "atomic_json", side_effect=interrupted):
            self.assertEqual(self.run_source(apply=True)[0]["status"], "action_required")
        self.assertIn("Upstream revision", (self.target / "SKILL.md").read_text())
        self.assertEqual(json.loads(self.state_file.read_text())[str(self.target)], before)
        journal = skills.skill_recovery_file(self.home)
        record = json.loads(journal.read_text())[str(self.target)]
        backup = Path(record["backup"])
        self.assertEqual(skills.digest_tree(backup), before)
        self.assertEqual(skills.recover_skills(self.home), {})
        self.assertFalse(journal.exists())
        self.assertTrue(backup.exists())
        self.assertEqual(json.loads(self.state_file.read_text())[str(self.target)], skills.digest_tree(self.target))

    def test_catalog_ownership_and_unresolved_recovery_block_before_network(self):
        self.config()
        manifest = self.target.parent / ".antigravity-install-manifest.json"
        skills.atomic_json(manifest, {"entries": [self.name]})
        with patch.object(provider, "upstream") as upstream:
            result, _ = self.run_source(apply=True)
            self.assertIn("catalog", result["reason"])
            manifest.unlink()
            result, _ = self.run_source(apply=True, recovery={str(self.target): "Recovery conflict"})
            self.assertEqual(result["reason"], "Recovery conflict")
        upstream.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_invalid_skill_name_and_blob_are_rejected_before_writes(self):
        self.config()
        remote, download = self.fixtures(self.package(name="different-skill"))
        with remote, download:
            self.assertEqual(self.run_source(apply=True)[0]["status"], "action_required")
        self.assertFalse(self.target.exists())
        self.assertFalse(self.state_file.exists())

        class WrongBlob(io.BytesIO):
            def geturl(self):
                return "https://raw.githubusercontent.com/author/repo/abc/skills/example-skill/SKILL.md"

        with patch.object(provider.urllib.request, "urlopen", return_value=WrongBlob(b"bad")):
            with self.assertRaisesRegex(ValueError, "did not match"):
                provider.download_package(self.source, "a" * 40, {PurePosixPath("SKILL.md"): (provider.blob_id(b"new"), 3, False)}, self.target)
        self.assertFalse(self.target.exists())

    def test_github_metadata_resolves_once_and_rejects_symlinks(self):
        root, skills_tree, target, commit = [c * 40 for c in "abcd"]
        summary = [dict(sha=commit, commit={"tree": {"sha": root}})]
        root_files = [{"path": "skills", "type": "tree", "sha": skills_tree}]
        skill_directories = [{"path": name, "type": "tree", "sha": target} for name in (self.name, "another")]
        blob = {"path": "SKILL.md", "type": "blob", "mode": "100644", "sha": provider.blob_id(b"x"), "size": 1}
        url = "https://api.github.com/repos/author/repo"
        replies = {
            url + "/commits?per_page=1": summary,
            url + "/git/trees/" + root: dict(sha=root, truncated=False, tree=root_files),
            url + "/git/trees/" + skills_tree: dict(sha=skills_tree, truncated=False, tree=skill_directories),
            url + "/git/trees/" + target + "?recursive=1": dict(sha=target, truncated=False, tree=[blob]),
        }
        revisions, trees = {}, {}
        with patch.object(skills, "read_json", side_effect=replies.__getitem__) as fetch:
            for source in (self.source, {**self.source, "name": "another", "path": "skills/another"}):
                revision, files = provider.upstream(source, revisions, trees)
                self.assertEqual(revision, commit)
                self.assertEqual(list(files), [PurePosixPath("SKILL.md")])
            self.assertEqual(fetch.call_count, 4)
            replies[url + "/git/trees/" + target + "?recursive=1"]["tree"].append({**blob, "path": "link", "mode": "120000"})
            with self.assertRaisesRegex(ValueError, "symlink"):
                provider.upstream(self.source, revisions, {})

    def test_release_tracking_upgrades_pinned_skill_once(self):
        original, newer = "a" * 40, "b" * 40
        packages = {original: self.package(), newer: self.package("New stable release")}
        api = "https://api.github.com/repos/author/repo"
        old_root, new_root, old_skills, new_skills, old_tree, new_tree, notes = [digit * 40 for digit in "1234567"]
        releases = api + "/releases/latest"
        latest = {"tag_name": "v1.0.0", "draft": False, "prerelease": False}
        responses = {
            releases: latest,
            api + "/commits?per_page=1&sha=" + original: [{"sha": original, "commit": {"tree": {"sha": old_root}}}],
            api + "/commits?per_page=1&sha=refs%2Ftags%2Fv1.0.0": [{"sha": original, "commit": {"tree": {"sha": old_root}}}],
            api + "/commits?per_page=1&sha=refs%2Ftags%2Fv2.0.0": [{"sha": newer, "commit": {"tree": {"sha": new_root}}}],
        }
        for revision, parent, directory, skill_tree in ((original, old_root, old_skills, old_tree),
                                                        (newer, new_root, new_skills, new_tree)):
            responses[api + "/git/trees/" + parent] = {
                "sha": parent, "truncated": False, "tree": [{"path": "skills", "type": "tree", "sha": directory}],
            }
            responses[api + "/git/trees/" + directory] = {
                "sha": directory, "truncated": False,
                "tree": [{"path": self.name, "type": "tree", "sha": skill_tree}],
            }
            responses[api + "/git/trees/" + skill_tree + "?recursive=1"] = {
                "sha": skill_tree, "truncated": False,
                "tree": [{"path": str(path), "type": "blob", "mode": "100644", "sha": provider.blob_id(content),
                          "size": len(content)} for path, content in packages[revision].items()]
                + [{"path": "references", "type": "tree", "mode": "040000", "sha": notes}],
            }

        def download(source, revision, files, destination):
            for path, content in packages[revision].items():
                file = destination / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(content)

        self.config([{**self.source, "ref": original}])
        with patch.object(skills, "read_json", side_effect=responses.__getitem__), \
                patch.object(provider, "download_package", side_effect=download) as transfer:
            self.assertEqual(self.run_source(apply=True)[0]["status"], "updated")
            before = skills.digest_tree(self.target)
            tracked = {key: value for key, value in self.source.items() if key != "ref"}
            self.config([{**tracked, "track": "latest-release"}])
            config_before = (self.home / provider.CONFIG).read_bytes()
            self.assertEqual(self.run_source(apply=True)[0]["status"], "current")
            transfer.assert_called_once()

            latest["tag_name"] = "v2.0.0"
            preview, _ = self.run_source()
            self.assertEqual(preview["status"], "update_available")
            self.assertEqual(preview["version"], newer)
            self.assertEqual(skills.digest_tree(self.target), before)
            transfer.assert_called_once()

            updated, _ = self.run_source(apply=True)
            self.assertEqual(updated["status"], "updated")
            self.assertEqual(skills.digest_tree(Path(updated["backup"])), before)
            self.assertTrue(all(alias.resolve() == self.target for alias in self.aliases))
            self.assertEqual(self.run_source(apply=True)[0]["status"], "current")
            self.assertEqual(transfer.call_count, 2)

            latest["prerelease"] = True
            result, _ = self.run_source(apply=True)
            self.assertEqual(result["status"], "action_required")
            self.assertIn("stable", result["reason"])
            latest["prerelease"] = False
            (self.target / "references/notes.txt").write_text("your local changes")
            local, _ = self.run_source(apply=True)
            self.assertEqual(local["status"], "current")
            self.assertTrue(local["customized"])
            self.assertEqual((self.target / "references/notes.txt").read_text(), "your local changes")
            self.assertEqual((self.home / provider.CONFIG).read_bytes(), config_before)
            self.assertEqual(transfer.call_count, 2)

    def test_source_paths_cannot_escape_destination(self):
        for field, value in [("path", "../evil"), ("repo", "../../evil"), ("name", "../evil"), ("ref", "refs/../evil")]:
            with self.subTest(field=field):
                self.config([{**self.source, field: value}])
                with self.assertRaises(ValueError):
                    provider.load_sources(self.home)

    def test_release_tracking_and_explicit_ref_are_mutually_exclusive(self):
        self.config([{**self.source, "track": "latest-release"}])
        with self.assertRaisesRegex(ValueError, "without a ref"):
            provider.load_sources(self.home)


if __name__ == "__main__":
    unittest.main()
