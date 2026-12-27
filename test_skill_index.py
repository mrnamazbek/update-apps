import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import skill_index
import skill_updates


def source(name, description, triggers=()):
    return {"name": name, "repo": "team/library", "path": f"skills/{name}", "ref": "HEAD",
            "description": description, "triggers": list(triggers)}


class SkillCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()

    def skill(self, host, name, description="same header"):
        path = self.home / host / name
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(description)
        return path

    def test_audit_collapses_aliases_and_checks_entire_duplicate_directory(self):
        canonical = self.skill(".codex/skills", "research")
        copy = self.skill(".gemini/config/skills", "research")
        variant = self.skill(".gemini/antigravity-ide/skills", "research")
        unrelated = self.skill(".codex/skills", "solo")
        for path in (canonical, copy, variant):
            (path / "example.txt").write_text("local change" if path == variant else "same example")
        alias = self.home / ".claude/skills/research"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(canonical, target_is_directory=True)
        data = skill_updates.inventory(self.home)

        with patch.object(skill_updates, "digest_tree", wraps=skill_updates.digest_tree) as digest:
            result = skill_index.catalog(self.home, data, [])

        self.assertEqual(result["counts"]["unique_directories"], 4)
        self.assertEqual(result["counts"]["entries"], 5)
        self.assertEqual(result["duplicates"], [{"name": "research", "resolved": [str(canonical), str(copy)]}])
        self.assertEqual(result["conflicts"], [{"name": "research", "resolved": sorted(
            str(path) for path in (canonical, copy, variant)
        )}])
        self.assertEqual({call.args[0] for call in digest.call_args_list}, {canonical, copy, variant})
        self.assertTrue(unrelated.is_dir())
        self.assertEqual((variant / "example.txt").read_text(), "local change")
        entry = next(row for row in result["entries"] if row["resolved"] == str(canonical))
        self.assertEqual(entry["paths"], sorted([str(canonical), str(alias)]))

    def test_query_ranks_bilingual_triggers_and_returns_three_short_matches(self):
        graph = self.skill(".codex/skills", "scientific-visualization")
        entries = [source("scientific-visualization", "Publication figures " * 15, ["график диссертация"])]
        entries.extend(source(f"plot-{index}", "Figure export", ["график"]) for index in range(4))
        with patch.object(skill_updates, "digest_tree", side_effect=AssertionError("Query hashed a skill")):
            result = skill_index.catalog(self.home, skill_updates.inventory(self.home), entries, "График для ДИССЕРТАЦИЯ")

        self.assertEqual(set(result), {"matches"})
        self.assertEqual(len(result["matches"]), 3)
        best = result["matches"][0]
        self.assertEqual(best["name"], "scientific-visualization")
        self.assertEqual(best["installed"], str(graph))
        self.assertLessEqual(len(best["description"]), 180)
        self.assertEqual(best["repo"], "team/library")

    def test_explicit_local_name_wins_and_ambiguous_target_is_not_selected(self):
        self.skill(".codex/skills", "dbt-clean-code")
        self.skill(".claude/skills", "dbt-clean-code")
        data = skill_updates.inventory(self.home)
        entries = [source("data-catalog", "dbt", ["clean code dbt"])]

        result = skill_index.catalog(self.home, data, entries, "Use `dbt-clean-code`")

        match = result["matches"][0]
        self.assertEqual(match["name"], "dbt-clean-code")
        self.assertTrue(match["multiple_installations"])
        self.assertIsNone(match["installed"])
        self.assertEqual(skill_index.catalog(self.home, data, entries, "unrelated task"), {"matches": []})

    def test_russian_queries_use_installed_names_and_frontmatter_descriptions(self):
        skills = {
            "pre-release-review": "Checks deploy readiness and rollback.",
            "design-token-contrast": "Checks contrast for dark themes.",
            "iterative-retrieval": "Refine context retrieval for subagents.",
            "rag-observability-evals": "Evaluate RAG quality.",
            "saas-authorization": "Review access for tenants.",
        }
        for name, description in skills.items():
            self.skill(".codex/skills", name, f"---\nname: {name}\ndescription: >-\n  {description}\n---\n")
        data = skill_updates.inventory(self.home)

        queries = {
            "проверка релиза": "pre-release-review",
            "контраст тёмной темы": "design-token-contrast",
            "поиск контекста для подагентов": "iterative-retrieval",
            "оценка раг": "rag-observability-evals",
            "права доступа между клиентами": "saas-authorization",
        }
        for query, name in queries.items():
            with self.subTest(query=query):
                results = skill_index.catalog(self.home, data, [], query)["matches"]
                self.assertEqual(results[0]["name"], name)
                self.assertEqual(results[0]["description"], skills[name])

    def test_host_search_only_returns_installed_copies_in_that_host(self):
        codex = self.skill(".codex/skills", "report", "---\ndescription: Codex report\n---")
        other = self.skill(".claude/skills", "report", "---\ndescription: Claude report\n---")
        alias = self.home / ".gemini/config/skills/report"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(codex, target_is_directory=True)
        rows = skill_updates.inventory(self.home)
        for host, expected in (("codex", codex), ("claude", other), ("antigravity", codex)):
            result = skill_index.catalog(self.home, rows, [], "report", host=host)
            self.assertEqual(result["matches"][0]["installed"], str(expected))
        sources = [source("report", "Approved elsewhere")]
        self.assertEqual(skill_index.catalog(self.home, rows, sources, "report",
                                             host="antigravity-ide")["matches"], [])

    def test_host_variants_require_registered_renders_of_one_source(self):
        folder = self.home / "gstack"
        codex = self.skill("gstack/.agents/skills", "gstack-ship", "codex")
        claude = self.skill(".claude/skills", "gstack-ship", "claude")
        marker = claude / ".gstack-owned"
        marker.write_text(str(folder))
        root = self.home / ".codex/skills"
        root.mkdir(parents=True)
        (root / codex.name).symlink_to(codex, target_is_directory=True)
        registry = self.home / ".gstack/installs.tsv"
        registry.parent.mkdir()
        registry.write_text("".join(
            f"{host}\tglobal\t-\t{path}\t{path}/gstack\t{folder}\t1.0\n"
            for host, path in (("codex", root), ("claude", claude.parent))
        ))

        def audit():
            return skill_index.catalog(self.home, skill_updates.inventory(self.home), [])

        with patch.object(skill_updates, "digest_tree", side_effect=AssertionError("hashed host render")):
            result = audit()
        self.assertEqual(result["conflicts"], [])
        self.assertEqual(result["host_variants"][0]["name"], codex.name)
        self.assertEqual(result["counts"]["host_variants"], 1)
        marker.write_text(str(self.home / "unrelated"))
        self.assertEqual(len(audit()["conflicts"]), 1)
        marker.unlink()
        marker.symlink_to(self.home / "marker")
        (self.home / "marker").write_text(str(folder))
        self.assertEqual(len(audit()["conflicts"]), 1)
        marker.unlink()
        marker.write_text(str(folder))
        self.skill(".gemini/config/skills", codex.name, "third-party copy")
        self.assertEqual(len(audit()["conflicts"]), 1)

    def test_description_read_is_bounded_to_frontmatter(self):
        self.skill(".claude/skills", "published", '\ufeff---\nname: published\n'
                   'description: "Checks release\n  notes and packages."\n'
                   'metadata: reports-only\n---\ndescription: body-only')
        self.skill(".claude/skills", "incomplete", f"---\ndescription: {'x' * 8192}\n---")
        data = skill_updates.inventory(self.home)

        match = skill_index.catalog(self.home, data, [], "packages")["matches"][0]
        self.assertEqual(match["name"], "published")
        self.assertEqual(match["description"], "Checks release notes and packages.")
        for query in ("body-only", "reports-only", "incomplete"):
            with self.subTest(query=query):
                result = skill_index.catalog(self.home, data, [], query)["matches"]
                if query == "incomplete":
                    self.assertEqual(result[0]["description"], "Installed locally")
                else:
                    self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
