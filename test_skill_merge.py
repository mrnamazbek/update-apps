import os
import tempfile
import unittest
from pathlib import Path

import skill_merge as merge


class SkillMergeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base, self.local, self.new, self.out = (self.root / name for name in ("base", "local", "new", "out"))
        for path in (self.base, self.local, self.new):
            path.mkdir()
            (path / "SKILL.md").write_text("unchanged")

    def run_merge(self):
        merge.merge_tree(self.base, self.local, self.new, self.out)

    def test_removed_metadata_and_new_license_with_custom_description(self):
        base = "---\nname: test\ndescription: title\nrisk: safe\n---\nbody\n"
        local = base.replace("title", "мой текст").replace("risk: safe\n", "")
        upstream = base.replace("risk: safe\n", "risk: safe\nlicense: MIT\n").replace("body", "updated")
        for path, data in zip((self.base, self.local, self.new), (base, local, upstream)):
            (path / "SKILL.md").write_text(data)
        self.run_merge()
        self.assertEqual((self.out / "SKILL.md").read_text(),
                         "---\nname: test\ndescription: мой текст\nlicense: MIT\n---\nupdated\n")

    def test_shared_change_adjacent_to_local_edit_is_applied_once(self):
        merged = merge.merge_text(b"one\ntwo\n", b"ONE\nTWO\n", b"ONE\ntwo\n", "file")
        self.assertEqual(merged, b"ONE\nTWO\n")

    def test_different_insertions_delete_edit_and_binary_conflicts(self):
        for left, right in [(b"x\na\n", b"y\na\n"), (None, b"edited"), (b"x\0", b"y\0")]:
            with self.subTest(local=left):
                (self.base / "resource").write_bytes(b"a\n")
                if left is not None:
                    (self.local / "resource").write_bytes(left)
                else:
                    (self.local / "resource").unlink()
                (self.new / "resource").write_bytes(right)
                self.out = self.root / ("attempt-" + right.hex())
                with self.assertRaisesRegex(ValueError, "conflict in resource"):
                    self.run_merge()
                self.assertEqual((self.local / "resource").exists(), left is not None)

    def test_independent_executable_bit_and_content(self):
        for path in (self.base, self.local, self.new):
            (path / "tool").write_bytes(b"new" if path == self.new else b"old")
            (path / "tool").chmod(0o700 if path == self.local else 0o600)
        self.run_merge()
        self.assertEqual((self.out / "tool").read_bytes(), b"new")
        self.assertEqual(os.stat(self.out / "tool").st_mode & 0o777, 0o700)

    def test_incoming_symlink_never_follows_or_changes_local_file(self):
        (self.local / "user").write_text("private")
        (self.new / "unsafe").symlink_to(self.local / "user")
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            self.run_merge()
        self.assertEqual((self.local / "user").read_text(), "private")
        self.assertFalse(self.out.exists())

    def test_delete_directory_containing_local_addition_is_a_conflict(self):
        for path in (self.local, self.base):
            (path / "docs").mkdir()
        (self.local / "docs/personal").write_text("keep")
        with self.assertRaisesRegex(ValueError, "docs/personal"):
            self.run_merge()
        self.assertEqual((self.local / "docs/personal").read_text(), "keep")
