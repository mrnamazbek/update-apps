import fcntl
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import skill_updates as skills


def catalog_json(url):
    if url.endswith("/releases/latest"):
        return {"tag_name": "v1.2.3", "draft": False, "prerelease": False}
    if url.endswith("/commits/v1.2.3"):
        return {"sha": "a" * 40}
    if "/commits?" in url:
        return [{"sha": "b" * 40}]
    raise AssertionError("Unexpected catalog URL: " + url)


class SkillUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)

    def skill(self, path, content="original"):
        path.mkdir(parents=True, exist_ok=True)
        (path / "SKILL.md").write_text(content)
        return path

    def catalog_fixture(self, content="original"):
        root = self.home / ".gemini/config/skills"
        self.skill(root / "example", content)
        (root / ".antigravity-install-manifest.json").write_text(json.dumps({"entries": ["example"], "updatedAt": "2026-01-01T00:00:00Z"}))
        latest = self.skill(self.home / "latest/skills/example", "new")
        baseline = self.skill(self.home / "baseline/skills/example", "original")
        return root, latest.parent.parent, baseline.parent.parent

    def cached_snapshot(self, revision, content="original", origin=skills.CATALOG_UPSTREAM):
        path = self.home / "Library/Caches/update-apps/skills" / ("antigravity-" + revision)
        self.skill(path / "skills/example", content)
        (path / ".git").mkdir()
        (path / ".git/HEAD").write_text(revision + "\n")
        (path / ".git/config").write_text(f'[remote "origin"]\n\turl = https://github.com/{origin}.git\n')
        (path / ".complete").touch()
        return path

    def test_digest_matches_existing_receipts_in_component_order(self):
        root = self.home / "sample"
        (root / "a").mkdir(parents=True)
        (root / "a.txt").write_bytes(b"")
        (root / "a.txt").chmod(0o600)
        body = bytes(range(256)) * 1025
        script = root / "a/script"
        script.write_bytes(body)
        script.chmod(0o751)
        (root / "a/link").symlink_to("../../external")
        (root / "empty").mkdir()
        for name in (".git", "__pycache__", ".DS_Store"):
            (root / "a" / name).mkdir()
            (root / "a" / name / "ignored").write_text("ignored")

        # A Path compares a whole component before moving to the next one.
        payload = (b"a\0dir\0a/link\0link\0../../external"
                   b"a/script\0file\0" b"73\0" + body +
                   b"a.txt\0file\0" b"0\0empty\0dir\0")
        expected = hashlib.sha256(payload).hexdigest()
        self.assertEqual(skills.digest_tree(root), expected)
        (self.home / "external").write_text("outside")
        self.assertEqual(skills.digest_tree(root), expected)
        script.chmod(0o600)
        self.assertNotEqual(skills.digest_tree(root), expected)

    def test_digest_does_not_follow_replaced_file_or_directory(self):
        root = self.home / "sample"
        root.mkdir()
        original_open = os.open
        for kind in ("file", "directory"):
            with self.subTest(kind=kind):
                entry = root / kind
                saved = self.home / kind
                if kind == "file":
                    entry.write_text("local")
                else:
                    self.skill(entry)

                def replace_then_open(name, flags, *args, **kwargs):
                    if name == kind and not entry.is_symlink():
                        entry.rename(saved)
                        entry.symlink_to(saved)
                    return original_open(name, flags, *args, **kwargs)

                with patch.object(os, "open", side_effect=replace_then_open):
                    with self.assertRaises(OSError):
                        skills.digest_tree(root)
                self.assertTrue(entry.is_symlink())
                self.assertIsNone(skills.digest_tree(entry))

    def test_digest_rejects_special_files(self):
        root = self.home / "sample"
        root.mkdir()
        os.mkfifo(root / "pipe")
        with self.assertRaisesRegex(RuntimeError, "Unsupported file"):
            skills.digest_tree(root)

    def test_link_to_a_managed_installation_is_counted_once(self):
        root, latest, _ = self.catalog_fixture(content="new")
        alias_root = self.home / ".gemini/antigravity-ide/skills"
        alias_root.mkdir(parents=True)
        (alias_root / "example").symlink_to(root / "example")
        (alias_root / "renamed").symlink_to(root / "example")
        with patch.object(skills, "catalog_release", return_value=("1", "a" * 40)), \
                patch.object(skills, "snapshot", return_value=latest):
            result = skills.manage("check", self.home)
        self.assertEqual(result["untracked"], skills.manage("list", self.home)["untracked"])
        self.assertEqual([r["name"] for r in result["untracked"]], ["renamed"])
        self.assertEqual([r["name"] for r in result["results"]], ["example"])

    def test_shared_links_are_inventoried_but_never_copied(self):
        canonical = self.skill(self.home / ".codex/skills/custom")
        other = self.home / ".cursor/skills"
        other.mkdir(parents=True)
        (other / "custom").symlink_to(canonical, target_is_directory=True)
        (other / "missing").symlink_to(self.home / "absent")
        data = skills.inventory(self.home)
        self.assertEqual(data["counts"], {"entries": 2, "unique_directories": 1, "broken": 1, "roots": 2})
        self.assertEqual(data["broken"][0]["path"], str(other / "missing"))

    def test_list_does_not_access_network_or_execute_updaters(self):
        self.skill(self.home / ".codex/skills/custom")
        with patch.object(skills, "read_json") as network, patch.object(skills, "run") as run:
            result = skills.manage("list", self.home)
        self.assertEqual(result["counts"]["entries"], 1)
        network.assert_not_called()
        run.assert_not_called()

    def test_cross_ide_alias_to_registered_gstack_copy_keeps_its_owner(self):
        source = self.home / "gstack"
        installed = self.skill(self.home / ".gemini/antigravity-cli/skills/gstack")
        alias = self.home / ".gemini/config/skills/gstack"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(installed, target_is_directory=True)
        registry = self.home / ".gstack/installs.tsv"
        registry.parent.mkdir()
        registry.write_text("\t".join(["agy", "global", "-", str(installed.parent), str(installed), str(source), "1.0"]) + "\n")
        data = skills.inventory(self.home)
        self.assertEqual(len(data["skills"]), 2)
        self.assertTrue(all(item["source"] == "gstack" for item in data["skills"]))

    def test_catalog_preview_and_repeat_update_preserve_local_changes(self):
        root, latest, baseline = self.catalog_fixture()
        custom = self.skill(root / "custom", "my private custom skill")
        def snapshot(home, revision, *, verbose=False):
            return latest if revision == "a" * 40 else baseline
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", side_effect=snapshot):
            preview = skills.manage("check", self.home)
            self.assertEqual(preview["results"][0]["status"], "update_available")
            self.assertEqual((root / "example/SKILL.md").read_text(), "original")
            first = skills.manage("update", self.home)
            second = skills.manage("update", self.home)
        self.assertEqual(first["results"][0]["status"], "updated")
        self.assertEqual(second["results"][0]["status"], "current")
        self.assertEqual((root / "example/SKILL.md").read_text(), "new")
        self.assertEqual((Path(first["results"][0]["backup"]) / "SKILL.md").read_text(), "original")
        self.assertEqual((custom / "SKILL.md").read_text(), "my private custom skill")
        self.assertEqual(len(list((self.home / ".local/state/update-apps/skill-backups").glob("*/*/example"))), 1)

    def test_modified_managed_skill_is_not_overwritten(self):
        root, latest, baseline = self.catalog_fixture("my edits")
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", side_effect=[latest, baseline]):
            result = skills.manage("update", self.home)
        self.assertEqual(result["results"][0]["status"], "action_required")
        self.assertEqual((root / "example/SKILL.md").read_text(), "my edits")
        self.assertFalse((self.home / ".local/state/update-apps/skill-backups").exists())

    def test_shared_root_keeps_legacy_baseline_and_local_edits(self):
        root, latest, _ = self.catalog_fixture()
        canonical = self.home / "shared-skills"
        root.rename(canonical)
        root.symlink_to(canonical, target_is_directory=True)
        (root / ".antigravity-install-manifest.json").write_text(json.dumps({"entries": ["example"]}))
        target = root / "example"
        state = self.home / ".local/state/update-apps/skills-state.json"
        skills.atomic_json(state, {str(target): skills.digest_tree(target)})

        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", return_value=latest):
            first = skills.manage("update", self.home)["results"][0]
            self.assertEqual(first["status"], "updated")
            self.assertEqual(json.loads(state.read_text())[str(target.resolve())], skills.digest_tree(target))
            (target / "SKILL.md").write_text("my local edits")
            second = skills.manage("update", self.home)["results"][0]

        self.assertEqual(second["status"], "current")
        self.assertTrue(second["customized"])
        self.assertEqual((target / "SKILL.md").read_text(), "my local edits")
        self.assertEqual((Path(first["backup"]) / "SKILL.md").read_text(), "original")
        self.assertTrue(root.is_symlink())

    def test_update_prunes_only_verified_stale_snapshots_and_converges(self):
        root, _, _ = self.catalog_fixture("new")
        manifest = root / ".antigravity-install-manifest.json"
        until = json.loads(manifest.read_text())["updatedAt"]
        current = self.cached_snapshot("a" * 40, "new")
        historical = self.cached_snapshot("b" * 40)
        stale = self.cached_snapshot("c" * 40, origin=skills.CATALOG)
        foreign = self.cached_snapshot("d" * 40, origin="someone/else")
        unfinished = self.cached_snapshot("e" * 40)
        (unfinished / ".complete").unlink()
        alias = current.parent / ("antigravity-" + "f" * 40)
        alias.symlink_to(foreign, target_is_directory=True)
        history = skills.history_receipt(current.parent, until)
        backup = self.skill(self.home / ".local/state/update-apps/skill-backups/previous/example", "user backup")
        with patch.object(skills, "read_json", side_effect=catalog_json) as network:
            self.assertEqual(skills.manage("check", self.home)["results"][0]["status"], "current")
            self.assertTrue(stale.is_dir())
            self.assertFalse(history.exists())
            self.assertFalse(any("/commits?" in call.args[0] for call in network.call_args_list))
            self.assertEqual(skills.manage("update", self.home)["results"][0]["status"], "current")
            self.assertFalse(stale.exists())
            self.assertEqual(json.loads(history.read_text()), {
                "source": skills.CATALOG, "until": until, "revision": "b" * 40,
            })
            self.assertEqual(skills.manage("update", self.home)["results"][0]["status"], "current")
            self.assertEqual(skills.prune_catalog_snapshots(self.home), {"removed": [], "errors": []})
            self.assertEqual([call.args[0] for call in network.call_args_list if "/commits?" in call.args[0]], [
                f"https://api.github.com/repos/{skills.CATALOG_UPSTREAM}/commits?until=2026-01-01T00%3A00%3A00Z&per_page=1",
            ])
        self.assertTrue(all(path.is_dir() for path in (current, historical, foreign, unfinished, backup)))
        self.assertTrue(alias.is_symlink())
        self.assertTrue(history.is_file())
        self.assertEqual((backup / "SKILL.md").read_text(), "user backup")

    def test_cleanup_retries_history_and_logs_only_actual_removals(self):
        self.catalog_fixture("new")
        current = self.cached_snapshot("a" * 40, "new")
        baseline = self.cached_snapshot("b" * 40)
        stale = self.cached_snapshot("c" * 40)
        interrupted = http.client.IncompleteRead(b"[")
        good = io.BytesIO(json.dumps([{"sha": "b" * 40}]).encode())
        log = io.StringIO()
        with patch.object(skills, "catalog_release", return_value=("1.2.3", "a" * 40)), \
                patch.object(skills.urllib.request, "urlopen", side_effect=[interrupted, good]) as get, \
                patch.object(sys, "stderr", log):
            for _ in range(2):
                result = skills.manage("update", self.home, verbose=True)
                self.assertEqual(result["results"][0]["status"], "current")
        self.assertEqual(get.call_count, 2)
        reports = [json.loads(line.split(": ", 1)[1]) for line in log.getvalue().splitlines()
                   if line.startswith("Skill source cache cleanup: ")]
        self.assertEqual(reports, [{"removed": ["c" * 40], "errors": []}, {"removed": [], "errors": []}])
        self.assertTrue(current.is_dir() and baseline.is_dir())
        self.assertFalse(stale.exists())

    def test_cleanup_skips_incomplete_or_ambiguous_history(self):
        self.catalog_fixture()
        current = self.cached_snapshot("a" * 40)
        stale = self.cached_snapshot("c" * 40)
        with patch.object(skills.urllib.request, "urlopen", side_effect=http.client.IncompleteRead(b"[")) as get:
            outcome = skills._prune_catalog_snapshots(self.home, current.parent, "a" * 40)
            self.assertEqual(get.call_count, 2)
            self.assertIn("skipped", outcome)
        with patch.object(skills, "read_json", return_value=[{"sha": "b" * 40}, {"sha": "c" * 40}]):
            self.assertIn("skipped", skills._prune_catalog_snapshots(self.home, current.parent, "a" * 40))
        self.assertTrue(stale.is_dir())
        self.assertFalse(list(current.parent.glob("history-*")))

    def test_cleanup_rechecks_recovery_after_history_lookup(self):
        self.catalog_fixture()
        current = self.cached_snapshot("a" * 40)
        stale = self.cached_snapshot("c" * 40)

        def lookup(url):
            skills.atomic_json(skills.skill_recovery_file(self.home), {"pending": "repair"})
            return catalog_json(url)
        with patch.object(skills, "read_json", side_effect=lookup):
            outcome = skills._prune_catalog_snapshots(self.home, current.parent, "a" * 40)
        self.assertIn("recovery", outcome["skipped"])
        self.assertTrue(stale.is_dir())

    def test_cleanup_keeps_linked_skills_and_ignores_empty_holding(self):
        self.catalog_fixture()
        current = self.cached_snapshot("a" * 40)
        linked = self.cached_snapshot("c" * 40, "linked")
        root = self.home / ".claude/skills"
        root.mkdir(parents=True)
        (root / "alias").symlink_to(linked / "skills/example")
        holding = current.parent / ".prune-abcdefgh"
        skills.atomic_json(holding / ".prune.json", {"revision": "d" * 40, "device": 1, "inode": 2})
        with patch.object(skills, "read_json", side_effect=catalog_json):
            self.assertEqual(skills.prune_catalog_snapshots(self.home), {"removed": [], "errors": []})
        self.assertFalse(holding.exists())
        self.assertEqual((root / "alias/SKILL.md").read_text(), "linked")

    def test_update_keeps_merge_sources_on_conflict(self):
        root, _, _ = self.catalog_fixture("my edits")
        self.cached_snapshot("a" * 40, "new")
        self.cached_snapshot("b" * 40)
        stale = self.cached_snapshot("c" * 40)
        with patch.object(skills, "read_json", side_effect=catalog_json):
            result = skills.manage("update", self.home)["results"][0]
        self.assertEqual(result["status"], "action_required")
        self.assertTrue(stale.is_dir())
        self.assertEqual((root / "example/SKILL.md").read_text(), "my edits")

    def test_cleanup_keeps_snapshot_changed_during_history_lookup(self):
        self.catalog_fixture()
        current = self.cached_snapshot("a" * 40)
        stale = self.cached_snapshot("c" * 40)

        def lookup(url):
            (stale / ".complete").unlink()
            return catalog_json(url)

        with patch.object(skills, "read_json", side_effect=lookup):
            outcome = skills._prune_catalog_snapshots(self.home, current.parent, "a" * 40)
        self.assertEqual(outcome["removed"], [])
        self.assertTrue(stale.is_dir())

    def test_cleanup_retains_nested_catalog_base_and_rejects_parent_paths(self):
        root, _, _ = self.catalog_fixture()
        manifest = root / ".antigravity-install-manifest.json"
        nested = "app-builder/templates"
        self.cached_snapshot("a" * 40)
        reviewed = self.cached_snapshot("b" * 40)
        base = self.skill(reviewed / "skills" / nested, "template")
        stale = self.cached_snapshot("c" * 40)
        skills.atomic_json(self.home / ".local/state/update-apps/skills-customized.json", {
            str(root / nested): {"local_digest": "f" * 64, "upstream_digest": skills.digest_tree(base)}})
        with patch.object(skills, "read_json", side_effect=catalog_json):
            skills.atomic_json(manifest, {"entries": ["../other"]})
            self.assertIn("skipped", skills.prune_catalog_snapshots(self.home))
            self.assertTrue(stale.is_dir())
            skills.atomic_json(manifest, {"entries": [nested]})
            self.assertEqual(skills.prune_catalog_snapshots(self.home), {"removed": ["c" * 40], "errors": []})
        self.assertTrue(base.is_dir())

    def test_cleanup_skips_unverified_custom_base(self):
        root, _, _ = self.catalog_fixture("local edits")
        self.cached_snapshot("a" * 40, "new")
        stale = self.cached_snapshot("c" * 40)
        receipt = self.home / ".local/state/update-apps/skills-customized.json"
        with patch.object(skills, "read_json", side_effect=catalog_json):
            for digest in ("invalid", "f" * 64):
                skills.atomic_json(receipt, {str(root / "example"): {
                    "local_digest": skills.digest_tree(root / "example"), "upstream_digest": digest}})
                self.assertIn("skipped", skills.prune_catalog_snapshots(self.home))
                self.assertTrue(stale.is_dir())

    def test_prune_keeps_snapshots_with_unknown_baseline_or_pending_recovery(self):
        root, _, _ = self.catalog_fixture()
        until = json.loads((root / ".antigravity-install-manifest.json").read_text())["updatedAt"]
        current = self.cached_snapshot("a" * 40)
        stale = self.cached_snapshot("c" * 40)
        history = skills.history_receipt(current.parent, until)

        def unavailable(url):
            if "/commits?" in url:
                raise RuntimeError("historical source offline")
            return catalog_json(url)

        def invalid_sha(url):
            return [{"sha": "b" * 39}] if "/commits?" in url else catalog_json(url)

        for lookup in (unavailable, invalid_sha):
            with self.subTest(lookup=lookup.__name__), patch.object(skills, "read_json", side_effect=lookup) as network:
                self.assertIn("skipped", skills.prune_catalog_snapshots(self.home))
                self.assertTrue(any("/commits?" in call.args[0] for call in network.call_args_list))
                self.assertTrue(stale.is_dir())
                self.assertFalse(history.exists())

        with patch.object(skills, "read_json", side_effect=catalog_json) as network:
            history.write_text("not JSON")
            corrupt = skills.prune_catalog_snapshots(self.home)
            self.assertIn("verify snapshot retention", corrupt["skipped"])
            self.assertTrue(stale.is_dir())
            self.assertEqual(history.read_text(), "not JSON")
            history.unlink()
            external = self.home / "user-receipt"
            external.write_text("another file")
            history.symlink_to(external)
            self.assertIn("skipped", skills.prune_catalog_snapshots(self.home))
            self.assertTrue(stale.is_dir())
            self.assertTrue(history.is_symlink())
            self.assertEqual(external.read_text(), "another file")
            self.assertFalse(any("/commits?" in call.args[0] for call in network.call_args_list))
            history.unlink()
            skills.atomic_json(history, {"source": skills.CATALOG, "until": until, "revision": "b" * 40})
            journal = skills.skill_recovery_file(self.home)
            skills.atomic_json(journal, {"pending": "repair"})
            self.assertIn("recovery journal", skills.prune_catalog_snapshots(self.home)["skipped"])
        self.assertTrue(stale.is_dir())
        self.assertEqual(json.loads(journal.read_text()), {"pending": "repair"})

    def test_prune_retries_interrupted_owned_removal_and_keeps_foreign_contents(self):
        root, _, _ = self.catalog_fixture()
        (root / ".antigravity-install-manifest.json").write_text(json.dumps({"entries": ["example"]}))
        current = self.cached_snapshot("a" * 40)
        stale = self.cached_snapshot("c" * 40)
        with patch.object(skills, "read_json", side_effect=catalog_json):
            def interrupted(child):
                (child / ".git/HEAD").unlink()
                raise PermissionError("simulated partial removal")
            with patch.object(skills.shutil, "rmtree", side_effect=interrupted):
                first = skills.prune_catalog_snapshots(self.home)
            self.assertEqual(first["removed"], [])
            self.assertIn("simulated partial removal", first["errors"])
            self.assertFalse(stale.exists())
            holding, = current.parent.glob(".prune-*")
            marker = holding / ".prune.json"
            self.assertTrue(marker.is_file())
            foreign = current.parent / ".prune-foreign0"
            foreign.mkdir()
            (foreign / marker.name).write_bytes(marker.read_bytes())
            (foreign / "unrelated").write_text("keep")
            self.assertEqual(skills.prune_catalog_snapshots(self.home), {"removed": ["c" * 40], "errors": []})
            self.assertFalse(holding.exists())
            self.assertEqual((foreign / "unrelated").read_text(), "keep")

    def test_prune_keeps_reviewed_upstream_base_but_ignores_inactive_receipts(self):
        root, _, _ = self.catalog_fixture("local edits")
        (root / ".antigravity-install-manifest.json").write_text(json.dumps({"entries": ["example"]}))
        current = self.cached_snapshot("a" * 40, "latest source")
        reviewed = self.cached_snapshot("b" * 40, "base for active customized skill")
        stale = self.cached_snapshot("c" * 40, "stale source")
        receipt = self.home / ".local/state/update-apps/skills-customized.json"
        skills.atomic_json(receipt, {
            str(root / "example"): {"local_digest": skills.digest_tree(root / "example"),
                                    "upstream_digest": skills.digest_tree(reviewed / "skills/example")},
            str(root / "inactive"): {"local_digest": "d" * 64,
                                     "upstream_digest": skills.digest_tree(stale / "skills/example")},
        })
        before = receipt.read_bytes()
        with patch.object(skills, "read_json", side_effect=catalog_json):
            self.assertEqual(skills.prune_catalog_snapshots(self.home), {"removed": ["c" * 40], "errors": []})
        self.assertTrue(current.is_dir())
        self.assertTrue(reviewed.is_dir())
        self.assertFalse(stale.exists())
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual((root / "example/SKILL.md").read_text(), "local edits")

    def test_catalog_check_holds_shared_cache_lock_through_content_reads(self):
        self.catalog_fixture("new")
        current = self.cached_snapshot("a" * 40, "new")
        lock = current.parent / ".catalog.lock"
        digest = skills.digest_tree
        def verify_lock(path):
            with lock.open("a") as guard:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return digest(path)
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "digest_tree", side_effect=verify_lock) as checked:
            self.assertEqual(skills.manage("check", self.home)["results"][0]["status"], "current")
        self.assertGreater(checked.call_count, 0)
        with lock.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_catalog_alias_shares_one_result_and_distinct_copy_still_updates(self):
        root, latest, baseline = self.catalog_fixture()
        alias = self.home / ".gemini/antigravity/skills"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(root, target_is_directory=True)
        other = self.home / ".gemini/antigravity-ide/skills"
        self.skill(other / "example")
        (other / ".antigravity-install-manifest.json").write_bytes(
            (root / ".antigravity-install-manifest.json").read_bytes()
        )
        inventory = skills.inventory(self.home)
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(
            skills, "snapshot", side_effect=lambda h, rev, **kwargs: latest if rev == "a" * 40 else baseline
        ), patch.object(skills, "replace_skill", wraps=skills.replace_skill) as replace:
            results, covered = skills.catalog_status(self.home, inventory, apply=True)
        self.assertEqual(inventory["counts"]["entries"], 3)
        self.assertEqual([row["path"] for row in results], [str(root / "example"), str(other / "example")])
        self.assertEqual([row["status"] for row in results], ["updated", "updated"])
        self.assertEqual(covered, {str(path / "example") for path in (root, alias, other)})
        self.assertEqual(replace.call_count, 2)

    def test_alias_recovery_blocks_shared_skill_and_alias_baseline_cannot_replace(self):
        root, latest, baseline = self.catalog_fixture("my edits")
        alias = self.home / ".gemini/antigravity/skills"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(root, target_is_directory=True)
        target = root / "example"
        state = self.home / ".local/state/update-apps/skills-state.json"
        alias_key = str(alias / "example")
        skills.atomic_json(state, {alias_key: skills.digest_tree(target)})
        inventory = skills.inventory(self.home)
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(
            skills, "snapshot", side_effect=lambda h, rev, **kwargs: latest if rev == "a" * 40 else baseline
        ), patch.object(skills, "replace_skill") as replace:
            pending, _ = skills.catalog_status(self.home, inventory, apply=True,
                                               recovery_issues={alias_key: "Repair pending"})
            no_recovery, _ = skills.catalog_status(self.home, inventory, apply=True)
        self.assertEqual([(row["path"], row["reason"]) for row in pending], [(str(target), "Repair pending")])
        self.assertEqual([row["status"] for row in no_recovery], ["action_required"])
        self.assertIn(alias_key, json.loads(state.read_text()))
        replace.assert_not_called()

    def custom_fixture(self):
        root, _, _ = self.catalog_fixture("my title\nbody\n")
        target = root / "example"
        previous = self.cached_snapshot("c" * 40, "title\nbody\n") / "skills/example"
        latest = self.cached_snapshot("a" * 40, "title\nnew body\n") / "skills/example"
        receipt = self.home / ".local/state/update-apps/skills-customized.json"
        skills.atomic_json(receipt, {str(target): {
            "local_digest": skills.digest_tree(target), "upstream_digest": skills.digest_tree(previous),
        }})
        return target, previous, latest, receipt

    @patch.object(skills, "read_json", side_effect=catalog_json)
    def test_verified_merge_preview_backup_next_release_and_repeat(self, network):
        target, previous, latest, receipt = self.custom_fixture()
        before = receipt.read_bytes()
        (target / "private").write_text("local file")
        (latest / "LICENSE").write_text("notice")
        preview = skills.manage("check", self.home)
        self.assertEqual(preview["results"][0]["status"], "update_available")
        self.assertEqual(receipt.read_bytes(), before)
        self.assertFalse((target / "LICENSE").exists())
        result = skills.manage("update", self.home)["results"][0]
        self.assertEqual(result["status"], "updated")
        self.assertEqual((Path(result["backup"]) / "SKILL.md").read_text(), "my title\nbody\n")
        self.assertEqual((target / "SKILL.md").read_text(), "my title\nnew body\n")
        self.assertEqual((target / "private").read_text(), "local file")
        self.assertEqual((target / "LICENSE").read_text(), "notice")
        self.assertEqual(json.loads(receipt.read_text())[str(target)]["upstream_digest"], skills.digest_tree(latest))
        (target / "private").write_text("more edits")
        self.assertEqual(skills.manage("update", self.home)["results"][0]["status"], "current")
        newer = self.cached_snapshot("d" * 40, "title\nnewest body\n")
        with patch.object(skills, "catalog_release", return_value=("1.2.4", "d" * 40)):
            self.assertEqual(skills.manage("update", self.home)["results"][0]["status"], "updated")
            self.assertEqual((target / "SKILL.md").read_text(), "my title\nnewest body\n")
            self.assertEqual((target / "private").read_text(), "more edits")
            self.assertFalse((target / "LICENSE").exists())
            self.assertEqual(skills.manage("update", self.home)["results"][0]["status"], "current")
        self.assertEqual(len(list((receipt.parent / "skill-backups").glob("*/*/example"))), 2)

    @patch.object(skills, "read_json", side_effect=catalog_json)
    def test_overlap_and_missing_base_keep_local_and_last_verified_receipt(self, network):
        target, previous, latest, receipt = self.custom_fixture()
        before = receipt.read_bytes()
        (target / "SKILL.md").write_text("my title\nmy body\n")
        with patch.object(skills, "replace_skill") as replace:
            row = skills.manage("update", self.home)["results"][0]
            self.assertIn("Merge conflict in SKILL.md", row["reason"])
            self.assertTrue(previous.is_dir())
            (previous / "SKILL.md").write_text("tampered")
            row = skills.manage("update", self.home)["results"][0]
            self.assertIn("Cannot verify", row["reason"])
            self.assertEqual((target / "SKILL.md").read_text(), "my title\nmy body\n")
            self.assertEqual(receipt.read_bytes(), before)
            replace.assert_not_called()

    @patch.object(skills, "read_json", side_effect=catalog_json)
    def test_crash_before_receipt_recovers_merged_baseline(self, network):
        target, previous, latest, receipt = self.custom_fixture()
        write = skills.atomic_json
        def interrupt(path, data):
            if path == receipt:
                raise OSError("interrupted")
            write(path, data)
        with patch.object(skills, "atomic_json", side_effect=interrupt):
            self.assertTrue(skills.needs_attention(skills.manage("update", self.home)))
        self.assertTrue(skills.skill_recovery_file(self.home).exists())
        self.assertEqual(skills.manage("update", self.home)["results"][0]["status"], "current")
        self.assertFalse(skills.skill_recovery_file(self.home).exists())
        self.assertEqual((target / "SKILL.md").read_text(), "my title\nnew body\n")
        self.assertEqual(json.loads(receipt.read_text())[str(target)]["upstream_digest"], skills.digest_tree(latest))

    def test_native_repair_for_active_gstack_link_without_a_version_change(self):
        status = self.gstack_fixture()
        entry = status["installations"][1]
        root = Path(entry["installation"]).parent
        entry["root"] = str(root)
        source = Path(status["source"])
        self.skill(source / "review")
        rendered = source / ".copilot/skills/gstack-review"
        (root / "gstack-review").symlink_to(rendered)
        def setup(command, **kwargs):
            if "--refresh-registered" in command:
                self.skill(rendered)
            return ""
        with patch.object(skills, "gstack_status", return_value=[status]), patch.object(skills, "run", side_effect=setup):
            result = skills.manage("update", self.home)
            self.assertEqual(result["results"][0]["status"], "updated")
            self.assertFalse(result["broken"])
            self.assertTrue((root / "gstack-review/SKILL.md").is_file())

    def test_retired_gstack_shortcut_and_stale_generated_section_are_archived_once(self):
        status = self.gstack_fixture()
        source = Path(status["source"])
        root = Path(status["installations"][1]["installation"]).parent
        status["installations"][1]["root"] = str(root)
        (source / "docs").mkdir()
        (source / "docs/cut-skills.md").write_text("| `/qa` | removed |\n")
        (root / "qa").symlink_to("gstack-qa")
        manifest = source / "review/sections/manifest.json"
        skills.atomic_json(manifest, {"sections": [{"file": "active.md"}]})
        render = self.skill(source / ".copilot/skills/gstack-review")
        (root / "gstack-review").symlink_to(render)
        (render / "sections").mkdir()
        for name in ("obsolete", "active", "mine"):
            header = f"<!-- AUTO-GENERATED from {name}.md.tmpl — do not edit directly -->\n"
            body = "../gstack-qa/sections/exploratory.md"
            (render / "sections" / (name + ".md")).write_text(body if name == "mine" else header + body)
        with patch.object(skills, "gstack_status", return_value=[status]), patch.object(skills, "run", return_value=""):
            preview = skills.manage("check", self.home)
            self.assertEqual(preview["results"][0]["status"], "update_available")
            self.assertFalse(skills.needs_attention(preview))
            self.assertTrue((root / "qa").is_symlink())
            updated = skills.manage("update", self.home)
            self.assertFalse(skills.needs_attention(updated))
            self.assertEqual(updated["counts"]["broken"], 0)
            self.assertEqual(len(updated["results"][0]["link_backups"]), 2)
            self.assertFalse(os.path.lexists(root / "qa"))
            self.assertFalse((render / "sections/obsolete.md").exists())
            self.assertTrue((render / "sections/mine.md").exists())
            self.assertTrue((render / "sections/active.md").exists())
            self.assertEqual(skills.manage("update", self.home)["results"][0]["status"], "current")
            (root / "qa").symlink_to("private-qa")
            self.assertTrue(skills.needs_attention(skills.manage("update", self.home)))
            self.assertEqual(os.readlink(root / "qa"), "private-qa")

    def test_stable_catalog_release_resolves_tag_to_pinned_commit(self):
        with patch.object(skills, "read_json", side_effect=catalog_json) as read:
            self.assertEqual(skills.catalog_release(), ("1.2.3", "a" * 40))
        self.assertEqual([call.args[0] for call in read.call_args_list], [
            "https://api.github.com/repos/sickn33/agentic-awesome-skills/releases/latest",
            "https://api.github.com/repos/sickn33/agentic-awesome-skills/commits/v1.2.3",
        ])

    def test_catalog_rejects_unverified_release_and_commit(self):
        release = catalog_json("/releases/latest")
        for response in (dict(release, draft=True), dict(release, prerelease=True),
                         dict(release, tag_name="latest"), dict(release, tag_name="v1.2.3-rc.1")):
            with self.subTest(response=response), patch.object(skills, "read_json", return_value=response) as read:
                with self.assertRaisesRegex(RuntimeError, "stable catalog release"):
                    skills.catalog_release()
                self.assertEqual(read.call_count, 1)
        with patch.object(skills, "read_json", side_effect=[release, {"sha": "unverified"}]):
            with self.assertRaisesRegex(RuntimeError, "release commit"):
                skills.catalog_release()

    def test_repeated_checks_reuse_immutable_baseline_lookup(self):
        root, latest, baseline = self.catalog_fixture("custom edit")
        with patch.object(skills, "read_json", side_effect=catalog_json) as network, patch.object(skills, "snapshot", side_effect=lambda home, rev, **kwargs: latest if rev == "a" * 40 else baseline):
            first = skills.manage("check", self.home)
            second = skills.manage("check", self.home)
        self.assertEqual(first["results"][0]["status"], "action_required")
        self.assertEqual(second["results"][0]["status"], "action_required")
        self.assertEqual(sum("/commits?" in call.args[0] for call in network.call_args_list), 1)
        self.assertEqual((root / "example/SKILL.md").read_text(), "custom edit")

    def test_manifest_cannot_update_an_outside_path(self):
        root, latest, baseline = self.catalog_fixture()
        outside = self.skill(self.home / "outside", "private")
        (root / ".antigravity-install-manifest.json").write_text(json.dumps({"entries": ["../../outside", str(outside)]}))
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", return_value=latest):
            result = skills.manage("update", self.home)
        self.assertEqual(result["results"], [])
        self.assertEqual((outside / "SKILL.md").read_text(), "private")

    def test_change_during_copy_aborts_without_replacing_the_skill(self):
        target = self.skill(self.home / "installed/example")
        source = self.skill(self.home / "new/example", "new")
        expected = skills.digest_tree(target)
        copy = skills.shutil.copytree
        def concurrent_edit(*args, **kwargs):
            result = copy(*args, **kwargs)
            (target / "SKILL.md").write_text("concurrent edit")
            return result
        with patch.object(skills.shutil, "copytree", side_effect=concurrent_edit):
            with self.assertRaisesRegex(RuntimeError, "changed during staging"):
                skills.replace_skill(target, source, expected, self.home / "backups")
        self.assertEqual((target / "SKILL.md").read_text(), "concurrent edit")

    def test_interrupted_replacement_restores_original(self):
        target = self.skill(self.home / "installed/example")
        source = self.skill(self.home / "new/example", "new")
        rename = Path.rename
        def interrupt(path, destination):
            if path.parent.name.startswith(".update-apps-"):
                raise KeyboardInterrupt()
            return rename(path, destination)
        with patch.object(Path, "rename", interrupt):
            with self.assertRaises(KeyboardInterrupt):
                skills.replace_skill(target, source, skills.digest_tree(target), self.home / "backups")
        self.assertEqual((target / "SKILL.md").read_text(), "original")

    def test_catalog_symlink_to_custom_skill_is_not_replaced(self):
        root, latest, baseline = self.catalog_fixture()
        skills.shutil.rmtree(root / "example")
        custom = self.skill(self.home / "custom", "private")
        (root / "example").symlink_to(custom, target_is_directory=True)
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", return_value=latest):
            skills.manage("update", self.home)
        self.assertTrue((root / "example").is_symlink())
        self.assertEqual((custom / "SKILL.md").read_text(), "private")

    def test_gstack_shared_source_is_checked_once(self):
        source = self.home / "gstack"
        source.mkdir()
        (source / "VERSION").write_text("1.0")
        entries = [{"source": str(source), "installation": str(source), "host": host} for host in ("codex", "cursor")]
        with patch.object(skills, "run", side_effect=["https://github.com/garrytan/gstack.git", "abc refs/heads/main", "abc"]) as run:
            result = skills.gstack_status(entries)
        self.assertEqual(len(result), 1)
        self.assertFalse(result[0]["update_available"])
        self.assertEqual(run.call_count, 3)

    def test_removed_host_is_not_refreshed_but_an_active_broken_copy_is_reported(self):
        status = self.gstack_fixture()
        registry = self.home / ".gstack/installs.tsv"
        registry.parent.mkdir()
        rows = status["installations"]
        registry.write_text("".join("\t".join([entry["host"], "global", "-",
                            str(Path(entry["installation"]).parent), entry["installation"],
                            status["source"], "1.0"]) + "\n" for entry in rows))
        shutil.rmtree(self.home / ".cursor")
        self.assertEqual([e["host"] for e in skills.registry(self.home)], ["copilot"])
        self.assertIn("cursor", registry.read_text())
        (Path(rows[1]["installation"]) / "VERSION").unlink()
        with patch.object(skills, "run", return_value=""):
            status.update(installations=skills.registry(self.home), drifted_hosts=["copilot"])
            with self.assertRaisesRegex(RuntimeError, "copilot"):
                skills.refresh_gstack(status)
        self.assertFalse((self.home / ".cursor").exists())

    def test_gstack_native_reconciliation_can_retire_a_host_during_refresh(self):
        status = self.gstack_fixture(drift=True)
        for entry in status["installations"]:
            entry["root"] = str(Path(entry["installation"]).parent)

        def setup(command, **kwargs):
            if "--refresh-registered" in command:
                shutil.rmtree(self.home / ".cursor")
                (self.home / ".copilot/skills/gstack/VERSION").write_text("1.0")
            return ""

        with patch.object(skills, "run", side_effect=setup):
            result = skills.refresh_gstack(status)
        self.assertEqual(result["hosts"], ["copilot"])

    def test_unknown_gstack_remote_cannot_execute_installer(self):
        with patch.object(skills, "run", return_value="https://example.com/other.git") as run:
            result = skills.gstack_status([{"source": str(self.home), "host": "codex"}])
        self.assertEqual(result[0]["status"], "action_required")
        self.assertEqual(run.call_count, 1)

    def test_provider_failure_preserves_other_provider_results(self):
        status = {"name": "gstack", "status": "current", "update_available": False, "drifted_hosts": []}
        with patch.object(skills, "gstack_status", return_value=[status]), patch.object(skills, "catalog_status", side_effect=RuntimeError("offline")):
            result = skills.manage("check", self.home)
        self.assertEqual(result["results"][0]["status"], "current")
        self.assertEqual(result["results"][1]["status"], "action_required")

    def gstack_fixture(self, update=False, drift=False):
        source = self.home / "gstack"
        installed = self.home / ".cursor/skills/gstack"
        second = self.home / ".copilot/skills/gstack"
        source.mkdir(parents=True)
        installed.mkdir(parents=True)
        second.mkdir(parents=True)
        (source / "VERSION").write_text("1.0")
        (installed / "VERSION").write_text("1.0")
        (second / "VERSION").write_text("0.9" if drift else "1.0")
        helper = source / "bin/gstack-ff-update"
        helper.parent.mkdir()
        helper.touch()
        return {"name": "gstack", "source": str(source), "version": "1.0",
                "remote_commit": "a" * 40, "update_available": update,
                "drifted_hosts": ["copilot"] if drift else [],
                "installations": [{"host": "cursor", "installation": str(installed)},
                                  {"host": "copilot", "installation": str(second)}]}

    def test_gstack_refresh_probes_only_the_matching_installed_browser(self):
        status = self.gstack_fixture(drift=True)
        source = Path(status["source"])
        manifest = source / "node_modules/playwright-core/browsers.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"browsers": [
            {"name": "chromium", "revision": "123"},
            {"name": "chromium-headless-shell", "revision": "456"},
        ]}))
        cache = self.home / "Library/Caches/ms-playwright/chromium_headless_shell-456"
        browser = cache / "chrome-headless-shell-mac-arm64/chrome-headless-shell"
        browser.parent.mkdir(parents=True)
        browser.touch(mode=0o700)
        (cache / "INSTALLATION_COMPLETE").touch()
        for item in status["installations"]:
            (Path(item["installation"]) / "VERSION").write_text("1.0")
        with patch.dict(os.environ, {}, clear=True), patch.object(sys, "platform", "darwin"), \
                patch.object(os, "uname", return_value=Mock(machine="arm64")), \
                patch.object(skills.subprocess, "run", return_value=Mock(returncode=0, stdout="", stderr="")) as process:
            skills.refresh_gstack(status, home=self.home)
            setup, verify = process.call_args_list
            self.assertEqual(setup.args[0], [str(source / "setup"), "--refresh-registered"])
            self.assertEqual(setup.kwargs["env"]["GSTACK_CHROMIUM_PATH"], str(browser))
            self.assertEqual(setup.kwargs["env"]["GSTACK_SKIP_FONTS"], "1")
            self.assertNotIn("GSTACK_CHROMIUM_PATH", verify.kwargs["env"])
            self.assertNotIn("GSTACK_CHROMIUM_PATH", os.environ)
            with patch.dict(os.environ, {"GSTACK_SKIP_PLAYWRIGHT": "1"}):
                self.assertIsNone(skills.gstack_chromium(source, self.home))
            browser.rename(browser.with_suffix(".old"))
            browser.symlink_to(browser.with_suffix(".old"))
            self.assertIsNone(skills.gstack_chromium(source, self.home))
            manifest.write_text("not JSON")
            self.assertIsNone(skills.gstack_chromium(source, self.home))

    def test_current_gstack_verifies_status_without_refreshing(self):
        status = self.gstack_fixture()
        with patch.object(skills, "run", return_value="") as run:
            result = skills.refresh_gstack(status)
        self.assertEqual(result["status"], "current")
        run.assert_called_once_with([Path(status["source"]) / "setup", "--status"], verbose=False)

    def test_gstack_status_failure_names_hosts_without_discarded_output_pointer(self):
        command = [self.home / "gstack/setup", "--status"]
        stdout = ("  codex global: router ok; section links: 2 of 36 broken (first: a.md)\n"
                  "  claude global: router ok; section links: 43 checked, all resolve\n"
                  "  agy global: router ok; section links: 2 of 36 broken (first: a.md)\n")
        stderr = "gstack: an install has broken section links (see Install checks above); exit 1"
        for verbose in (False, True):
            with self.subTest(verbose=verbose), patch.object(skills.sys, "stderr", io.StringIO()), \
                    patch.object(skills.subprocess, "run", return_value=subprocess.CompletedProcess(
                        command, 1, stdout, stderr)), self.assertRaises(RuntimeError) as caught:
                skills.run(command, verbose=verbose)
            reason = str(caught.exception)
            self.assertIn("Codex (2)", reason)
            self.assertIn("Antigravity CLI (2)", reason)
            self.assertIn("setup --status", reason)
            self.assertNotIn("claude", reason.lower())
            self.assertNotIn("above", reason)

    def test_skill_commands_are_quiet_by_default_and_verbose_on_stderr(self):
        command = ["git", "checkout", "--detach", "FETCH_HEAD"]
        output = io.StringIO()
        with patch.object(skills.sys, "stderr", output), patch.object(skills.subprocess, "run") as process:
            process.return_value = subprocess.CompletedProcess(command, 0, "head switched", "routine Git progress")
            skills.run(command)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(process.call_args.kwargs["stdout"], subprocess.PIPE)
            self.assertEqual(process.call_args.kwargs["stderr"], subprocess.PIPE)

            skills.run(command, verbose=True)
            self.assertIn("Skills: git checkout --detach FETCH_HEAD", output.getvalue())
            self.assertIs(process.call_args.kwargs["stdout"], output)
            self.assertIsNone(process.call_args.kwargs["stderr"])

            process.return_value = subprocess.CompletedProcess(command, 1, "Could not read source objects", "")
            with self.assertRaisesRegex(RuntimeError, "Could not read source objects"):
                skills.run(command)

    def test_gstack_native_update_checks_each_registered_copy(self):
        status = self.gstack_fixture(update=True)
        source = Path(status["source"])
        def native(command, **kwargs):
            if command[0] == "bash":
                (source / "VERSION").write_text("2.0")
                return "rescued abc def refs/gstack/rescue/abc unmerged=0\n"
            if "--refresh-registered" in command:
                for entry in status["installations"]:
                    (Path(entry["installation"]) / "VERSION").write_text("2.0")
            return ""
        output = io.StringIO()
        with patch.object(skills, "run", side_effect=native) as run, patch.object(skills.subprocess, "run", return_value=Mock(returncode=1)), patch.object(skills.sys, "stderr", output):
            result = skills.refresh_gstack(status)
        self.assertEqual(result, {"name": "gstack", "status": "updated", "version": "2.0", "hosts": ["cursor", "copilot"]})
        self.assertEqual(output.getvalue(), "gstack: local edits were saved in refs/gstack/rescue/abc\n")
        self.assertTrue(all(not call.kwargs["verbose"] for call in run.call_args_list))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0], ["git", "-C", source, "fetch", "origin", "main"])
        self.assertIn(["bash", source / "bin/gstack-ff-update", source, status["remote_commit"]], commands)
        self.assertIn([source / "setup", "--refresh-registered", "--no-browser"], commands)
        self.assertEqual(commands[-1], [source / "setup", "--status"])

    def test_gstack_runtime_hold_or_missing_helper_never_advances_source(self):
        status = self.gstack_fixture(update=True)
        source = Path(status["source"])
        for code in (0, 2):
            with self.subTest(floor_returncode=code), patch.object(skills, "run", return_value="") as run, patch.object(skills.subprocess, "run", return_value=Mock(returncode=code, stdout="runtime hold", stderr="")):
                with self.assertRaisesRegex(RuntimeError, "runtime preflight"):
                    skills.refresh_gstack(status)
                self.assertEqual(len(run.call_args_list), 1)
                self.assertEqual(run.call_args_list[0].args[0][0], "git")
        (source / "bin/gstack-ff-update").unlink()
        with patch.object(skills, "run", return_value="") as run, patch.object(skills.subprocess, "run", return_value=Mock(returncode=1)):
            with self.assertRaisesRegex(RuntimeError, "safe gstack updater is missing"):
                skills.refresh_gstack(status)
        self.assertEqual(len(run.call_args_list), 1)
        self.assertEqual((source / "VERSION").read_text(), "1.0")

    def test_gstack_bun_prompt_uses_the_terminal_when_setup_requires_it(self):
        status = self.gstack_fixture(drift=True)

        def native(command, **kwargs):
            if "--refresh-registered" in command:
                if not kwargs["verbose"]:
                    raise RuntimeError("SETUP_BUN_NONINTERACTIVE: cannot prompt to install Bun")
                for entry in status["installations"]:
                    (Path(entry["installation"]) / "VERSION").write_text("1.0")
            return ""

        with patch.object(skills, "run", side_effect=native) as run, patch.object(skills.sys.stdin, "isatty", return_value=True), patch.object(skills.sys.stderr, "isatty", return_value=True):
            result = skills.refresh_gstack(status)
        self.assertEqual(result["status"], "updated")
        self.assertEqual([call.kwargs["verbose"] for call in run.call_args_list], [False, True, False])

    def test_gstack_stale_copy_is_partial_completion_not_success(self):
        status = self.gstack_fixture(drift=True)
        with patch.object(skills, "gstack_status", return_value=[status]), patch.object(skills, "run", return_value=""), patch.object(skills, "catalog_status", return_value=([], set())):
            result = skills.manage("update", self.home)
        self.assertEqual(result["results"][0]["status"], "action_required")
        self.assertIn("copilot", result["results"][0]["reason"])
        self.assertTrue(skills.needs_attention(result))

    def test_native_gstack_setup_failure_keeps_catalog_results(self):
        status = self.gstack_fixture(drift=True)
        catalog = [{"name": "example", "status": "current"}]
        with patch.object(skills, "gstack_status", return_value=[status]), patch.object(skills, "run", side_effect=RuntimeError("native setup failed")), patch.object(skills, "catalog_status", return_value=(catalog, set())):
            result = skills.manage("update", self.home)
        self.assertEqual([entry["status"] for entry in result["results"]], ["action_required", "current"])
        self.assertIn("native setup failed", result["results"][0]["reason"])

    def test_snapshot_revision_cannot_inject_git_options_or_cache_paths(self):
        with patch.object(skills, "run") as run:
            for revision in ("../../outside", "--upload-pack=evil", "main;echo bad"):
                with self.assertRaises(ValueError):
                    skills.snapshot(self.home, revision)
        run.assert_not_called()

    def test_snapshot_holds_a_cache_lock_and_releases_it_after_build(self):
        revision = "a" * 40
        guard_path = self.home / "Library/Caches/update-apps/skills" / (revision + ".lock")
        def build(home, selected, *, verbose=False):
            with guard_path.open("a") as other:
                with self.assertRaises(BlockingIOError):
                    skills.fcntl.flock(other, skills.fcntl.LOCK_EX | skills.fcntl.LOCK_NB)
            return self.home
        with patch.object(skills, "_snapshot_locked", side_effect=build):
            self.assertEqual(skills.snapshot(self.home, revision), self.home)
        with guard_path.open("a") as other:
            skills.fcntl.flock(other, skills.fcntl.LOCK_EX | skills.fcntl.LOCK_NB)

    def test_new_snapshot_does_not_clone_a_partial_cached_repository(self):
        cache = self.home / "Library/Caches/update-apps/skills"
        previous = cache / ("antigravity-" + "a" * 40)
        self.skill(previous / "skills/existing", "cached source")
        (previous / ".git").mkdir()
        (previous / ".complete").touch()
        def git(command, **kwargs):
            if command[1] == "clone":
                raise RuntimeError("partial cache has promised objects not present locally")
            if len(command) > 3 and command[3] == "checkout":
                self.skill(Path(command[2]) / "skills/example", "new source")
            return ""
        with patch.object(skills, "run", side_effect=git) as run:
            result = skills.snapshot(self.home, "b" * 40, verbose=True)
        self.assertEqual((result / "skills/example/SKILL.md").read_text(), "new source")
        self.assertTrue((result / ".complete").is_file())
        self.assertEqual((previous / "skills/existing/SKILL.md").read_text(), "cached source")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertTrue(all(call.kwargs["verbose"] for call in run.call_args_list))
        self.assertFalse(any(command[1] == "clone" for command in commands))
        self.assertTrue(any("fetch" in command and "--depth=1" in command and command[-1] == "b" * 40 for command in commands))

    def test_escaping_source_symlink_cannot_be_installed(self):
        target = self.skill(self.home / "installed/example")
        source = self.skill(self.home / "new/example", "new")
        (source / "outside").symlink_to(self.home / "private")
        with self.assertRaisesRegex(RuntimeError, "Cross-skill symlink"):
            skills.replace_skill(target, source, skills.digest_tree(target), self.home / "backups")
        self.assertEqual((target / "SKILL.md").read_text(), "original")

    def test_skill_crash_recovery_across_move_boundaries_and_repeat_convergence(self):
        repo_dir = str(Path(__file__).resolve().parent)
        cases = [(boundary, alias) for boundary in ("before_backup", "after_backup", "after_target")
                 for alias in (False, True)]
        for boundary, alias in cases:
            with self.subTest(boundary=boundary, alias=alias):
                case_home = self.home / f"{boundary}-{alias}"
                root = case_home / ".gemini/config/skills"
                if alias:
                    canonical = case_home / "canonical/skills"
                    canonical.mkdir(parents=True)
                    root.parent.mkdir(parents=True)
                    root.symlink_to(canonical, target_is_directory=True)
                target = self.skill(root / "example", "original")
                (root / ".antigravity-install-manifest.json").write_text(
                    json.dumps({"entries": ["example"], "updatedAt": "2026-01-01T00:00:00Z"})
                )
                latest = self.skill(case_home / "latest/skills/example", "new").parent.parent
                baseline = self.skill(case_home / "baseline/skills/example", "original").parent.parent

                child_script = f"""
import os, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, {repo_dir!r})
import skill_updates as skills

home = Path({str(case_home)!r})
target = Path({str(target)!r})
latest = Path({str(latest)!r})
baseline = Path({str(baseline)!r})
boundary = {boundary!r}
original_rename = Path.rename
original_atomic = skills.atomic_json

def snap(h, rev, *, verbose=False):
    return latest if rev == "a" * 40 else baseline

def crash_rename(self, dst):
    moving_target = self.resolve() == target.resolve()
    if boundary == "before_backup" and moving_target:
        os._exit(77)
    res = original_rename(self, dst)
    if boundary == "after_backup" and moving_target:
        os._exit(77)
    if boundary == "after_target" and self.parent.name.startswith(".update-apps-"):
        os._exit(77)
    return res

def crash_atomic(path, value):
    if boundary == "after_target" and path.name == "skills-state.json":
        os._exit(77)
    return original_atomic(path, value)

with patch.object(skills, "catalog_release", return_value=("1.2.3", "a" * 40)), patch.object(skills, "read_json", return_value=[{{"sha": "b" * 40}}]), patch.object(skills, "snapshot", side_effect=snap), patch.object(Path, "rename", crash_rename), patch.object(skills, "atomic_json", crash_atomic):
    skills.manage("update", home)
"""
                proc = subprocess.run([sys.executable, "-c", child_script], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 77, proc.stderr)
                recovery_file = case_home / ".local/state/update-apps/skill-recovery.json"
                self.assertTrue(recovery_file.is_file())
                if boundary == "after_backup":
                    self.assertFalse(target.exists())
                elif boundary == "after_target":
                    self.assertEqual((target / "SKILL.md").read_text(), "new")

                def snap(h, rev, *, verbose=False):
                    return latest if rev == "a" * 40 else baseline

                with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", side_effect=snap):
                    pending_check = skills.manage("check", case_home)
                    self.assertTrue(skills.needs_attention(pending_check))
                    self.assertEqual(pending_check["untracked"], [])
                    first = skills.manage("update", case_home)
                    second = skills.manage("update", case_home)
                self.assertFalse(recovery_file.exists())
                self.assertEqual((target / "SKILL.md").read_text(), "new")
                expected_first = "current" if boundary == "after_target" else "updated"
                self.assertEqual(first["results"][0]["status"], expected_first)
                self.assertEqual(second["results"][0]["status"], "current")
                self.assertEqual(len(list((case_home / ".local/state/update-apps/skill-backups").glob("*/*/example"))), 1)

    def test_skill_recovery_preserves_the_only_staged_copy_and_record(self):
        original = self.skill(self.home / "original/example")
        target = self.home / ".gemini/config/skills/example"
        backup = self.home / ".local/state/update-apps/skill-backups/time/digest/example"
        staged = self.skill(target.parent / ".update-apps-interrupted" / target.name, "new")
        journal = skills.skill_recovery_file(self.home)
        record = {
            str(target): {
                "name": target.name,
                "target": str(target),
                "backup": str(backup),
                "stage": str(staged.parent),
                "expected_digest": skills.digest_tree(original),
                "wanted_digest": skills.digest_tree(staged),
            }
        }
        skills.atomic_json(journal, record)

        for _ in range(2):
            issues = skills.recover_skills(self.home)
            self.assertIn(f"staged copy preserved at {staged}", issues[str(target)])
            self.assertEqual((staged / "SKILL.md").read_text(), "new")
            self.assertEqual(json.loads(journal.read_text()), record)
            self.assertFalse(target.exists())

        skills.shutil.rmtree(staged)
        issues = skills.recover_skills(self.home)
        self.assertIn("missing both target and backup", issues[str(target)])
        self.assertFalse(staged.parent.exists())
        self.assertFalse(journal.exists())

    def test_skill_recovery_preserves_post_crash_custom_edits_and_rejects_unsafe_records(self):
        # E2: custom edit written at target after crash preserves both target and backup
        root, latest, baseline = self.catalog_fixture("original")
        target = root / "example"
        backup_dir = self.home / ".local/state/update-apps/skill-backups/123/deadbeef/example"
        self.skill(backup_dir, "original")
        stage_dir = root / ".update-apps-xyz"
        self.skill(stage_dir / "example", "new")
        expected = skills.digest_tree(backup_dir)
        wanted = skills.digest_tree(stage_dir / "example")
        skills.shutil.rmtree(target)
        self.skill(target, "custom post-crash edit")
        recovery = self.home / ".local/state/update-apps/skill-recovery.json"
        skills.atomic_json(recovery, {
            str(target): {
                "name": "example", "target": str(target), "backup": str(backup_dir),
                "stage": str(stage_dir), "expected_digest": expected, "wanted_digest": wanted,
            }
        })
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", side_effect=lambda h, r, **kwargs: latest if r == "a" * 40 else baseline):
            res = skills.manage("update", self.home)
        self.assertEqual(res["results"][0]["status"], "action_required")
        self.assertIn("Conflicting skill directory", res["results"][0]["reason"])
        self.assertEqual((target / "SKILL.md").read_text(), "custom post-crash edit")
        self.assertEqual((backup_dir / "SKILL.md").read_text(), "original")

        # E1: symlinked recovery journal and outside traversal rejected safely
        recovery.unlink()
        outside = self.home / "outside.json"
        outside.write_text("{}")
        recovery.symlink_to(outside)
        self.assertIn("*", skills.recover_skills(self.home))
        recovery.unlink()

        skills.atomic_json(recovery, {
            "/tmp/escape": {
                "name": "escape", "target": str(self.home / "../escape"), "backup": str(backup_dir),
                "stage": str(stage_dir), "expected_digest": expected, "wanted_digest": wanted,
            }
        })
        issues = skills.recover_skills(self.home)
        self.assertIn("/tmp/escape", issues)
        self.assertEqual((backup_dir / "SKILL.md").read_text(), "original")

    def test_failed_source_or_historical_lookup_does_not_inflate_untracked_skills(self):
        root, latest, baseline = self.catalog_fixture()
        custom = self.skill(root / "custom", "private")

        listed = skills.manage("list", self.home)
        self.assertEqual([item["path"] for item in listed["untracked"]], [str(custom)])

        with patch.object(skills, "read_json", side_effect=RuntimeError("release source offline")):
            offline = skills.manage("check", self.home)
        self.assertEqual([item["path"] for item in offline["untracked"]], [str(custom)])
        self.assertEqual(offline["results"][0]["status"], "action_required")

        def fail_history(url):
            if "/commits?" in url:
                raise RuntimeError("rate limited")
            return catalog_json(url)
        with patch.object(skills, "read_json", side_effect=fail_history), patch.object(skills, "snapshot", return_value=latest):
            hist_err = skills.manage("check", self.home)
        self.assertEqual([item["path"] for item in hist_err["untracked"]], [str(custom)])
        self.assertIn("historical source baseline", hist_err["results"][0]["reason"])

        # Pinned skills stay current and untouched
        (root / ".antigravity-install-manifest.json").write_text(
            json.dumps({"entries": ["example"], "pinned": ["example"], "updatedAt": "2026-01-01T00:00:00Z"})
        )
        with patch.object(skills, "read_json", side_effect=catalog_json), patch.object(skills, "snapshot", return_value=latest):
            pinned = skills.manage("update", self.home)
        self.assertEqual(pinned["results"][0]["status"], "current")
        self.assertEqual(pinned["results"][0]["version"], "pinned")
        self.assertEqual((root / "example/SKILL.md").read_text(), "original")


if __name__ == "__main__":
    unittest.main()
