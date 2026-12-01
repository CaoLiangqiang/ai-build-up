import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import skill_sources as sources


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args],
                                   stderr=subprocess.STDOUT, text=True).strip()


class SourceCases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        root = self.home / "Code/AI-BuildUp"
        root.mkdir(parents=True)
        self.manifest = root / "projects.toml"
        self.remote = self.home / "upstream.git"
        git(self.home, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.dev = self.home / "dev"
        git(self.home, "clone", "-q", str(self.remote), str(self.dev))
        git(self.dev, "config", "user.name", "Fixture")
        git(self.dev, "config", "user.email", "fixture@example.invalid")
        self.publish("first")
        self.checkout = root / "repos/sample"
        self.checkout.parent.mkdir()
        git(root, "clone", "-q", str(self.remote), str(self.checkout))
        self.manifest.write_text(f'''version = 1
[[projects]]
name = "sample"
path = "repos/sample"
url = "{self.remote}"
branch = "main"
''')
        self.entries = self.home / ".agents/skills"
        self.entries.mkdir(parents=True)
        (self.entries / "sample").symlink_to(self.checkout)

    def publish(self, text):
        (self.dev / "SKILL.md").write_text(text)
        git(self.dev, "add", ".")
        git(self.dev, "commit", "-qm", text)
        git(self.dev, "push", "-q", "origin", "main")

    def rows(self):
        return sources.inventory(self.manifest, self.home)

    def sample(self):
        return next(r for r in self.rows() if r["kind"] == "git")

    def configure_roots(self, *, projects=(), research=()):
        config = self.home / sources.ROOTS_CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("\n".join((
            "version = 1",
            "[discovery]",
            f"project_roots = {json.dumps([str(path) for path in projects])}",
            f"research_roots = {json.dumps([str(path) for path in research])}",
            "",
        )))
        return config

    def test_git_fast_forward_reaches_effective_skill_and_protects_dirty_files(self):
        self.publish("second")
        result = sources.operate(self.sample(), self.manifest, self.home)
        self.assertIn("生效入口", result)
        self.assertEqual((self.entries / "sample/SKILL.md").read_text(), "second")
        (self.checkout / "notes").write_text("local")
        self.publish("third")
        with self.assertRaisesRegex(ValueError, "本地改动"):
            sources.operate(self.sample(), self.manifest, self.home)
        self.assertEqual((self.checkout / "notes").read_text(), "local")
        self.assertEqual((self.entries / "sample/SKILL.md").read_text(), "second")

    def test_configured_research_different_remote_never_touches_git_metadata(self):
        root = self.home / "outside layout/research skills"
        directory = root / "category/sample"
        directory.parent.mkdir(parents=True)
        git(self.home, "clone", "-q", str(self.remote), str(directory))
        self.configure_roots(research=(root,))
        self.publish("second")
        def snapshot():
            return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*") if p.is_file()}
        before = snapshot()
        row = next(r for r in self.rows() if r["kind"] == "research")
        self.assertIn("不同", sources.operate(row, self.manifest, self.home))
        self.assertEqual(snapshot(), before)

    def test_configured_roots_support_spaces_deduplicate_and_exclude_manifest_sources(self):
        project_root = self.home / "outside layout/project skills"
        project_skill = project_root / "category/local tool/.agents/skills/project-only"
        project_skill.mkdir(parents=True)
        (project_skill / "SKILL.md").write_text("project")
        git(self.home, "init", "-q", str(project_skill.parents[2]))

        research_root = self.home / "outside layout/research skills"
        research = research_root / "group/research tool"
        research.parent.mkdir(parents=True)
        git(self.home, "clone", "-q", str(self.remote), str(research))
        self.configure_roots(projects=(project_root,), research=(research_root, research_root / "group"))
        rows = self.rows()

        research_rows = [r for r in rows if r["kind"] == "research" and r["name"] == "research tool"]
        self.assertEqual(len(research_rows), 1)
        self.assertEqual(len([r for r in rows if r["kind"] == "project" and r["name"] == "project-only"]), 1)

        # Root declarations do not affect the physical-source identity used by schedules.
        self.configure_roots(research=(research_root / "group", research_root))
        repeated = next(r for r in self.rows() if r["kind"] == "research" and r["name"] == "research tool")
        self.assertEqual(research_rows[0]["id"], repeated["id"])

        # An explicitly managed source is not also treated as a research checkout.
        self.configure_roots(research=(self.checkout,))
        self.assertFalse(any(r["kind"] == "research" and r["name"] == "sample" for r in self.rows()))

    def test_tilde_root_expands_from_the_runtime_home(self):
        root = self.home / "research space"
        repository = root / "category/tilde-source"
        repository.parent.mkdir(parents=True)
        git(self.home, "clone", "-q", str(self.remote), str(repository))
        config = self.configure_roots(research=())
        config.write_text('version = 1\n[discovery]\nresearch_roots = ["~/research space"]\n')
        self.assertTrue(any(r["kind"] == "research" and r["name"] == "tilde-source"
                            for r in self.rows()))

    def test_fresh_home_has_no_extra_roots_and_malformed_settings_are_safe(self):
        external = self.home / "outside/research/sample"
        external.parent.mkdir(parents=True)
        git(self.home, "clone", "-q", str(self.remote), str(external))

        self.assertFalse(any(r["kind"] == "research" for r in self.rows()))
        config = self.home / sources.ROOTS_CONFIG
        config.parent.mkdir(parents=True)
        config.write_text("version = 1\n[discovery]\nresearch_roots = [\"relative/path\"]\n")
        rows = self.rows()
        self.assertFalse(any(r["kind"] == "research" for r in rows))
        error = next(r for r in rows if r["name"] == "技能发现配置")
        self.assertEqual(error["status"], "broken")
        self.assertIsNone(error["action"])

    def test_inventory_filters_manifest_sources_for_current_platform(self):
        self.manifest.write_text(f'''version = 1
[[projects]]
name = "sample"
path = "repos/sample"
url = "{self.remote}"
branch = "main"
platforms = ["macos"]
''')
        with patch("skill_sources.core.detect_platform", return_value="ubuntu"):
            self.assertFalse(any(r["kind"] == "git" and r["name"] == "sample" for r in self.rows()))

    def test_conflict_broken_missing_and_project_aliases(self):
        (self.entries / "sample").unlink()
        (self.entries / "sample").mkdir()
        (self.entries / "sample/SKILL.md").write_text("copy")
        (self.entries / "broken").symlink_to(self.home / "no-such-dir")
        (self.entries.parent / ".skill-lock.json").write_text(json.dumps({"skills": {
            "sample": {"source": "foo/sample", "sourceType": "github"},
            "missing": {"source": "foo/old", "sourceType": "github"},
        }}))
        nested = self.checkout / ".agents/skills/only-this-project"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").touch()
        (self.checkout / ".claude").mkdir()
        (self.checkout / ".claude/skills").symlink_to(nested.parent)
        rows = self.rows()
        self.assertEqual(self.sample()["status"], "drift")
        self.assertEqual({r["status"] for r in rows if r["name"] == "sample"}, {"drift", "conflict"})
        self.assertEqual({r["name"] for r in rows if r["status"] in ("broken", "missing")}, {"broken", "missing"})
        project = [r for r in rows if r["kind"] == "project"]
        self.assertEqual(len(project), 1)
        self.assertEqual(len(project[0]["aliases"]), 2)

    def test_explicit_xdg_lock_takes_precedence_and_rejects_unsafe_reads(self):
        legacy = self.entries.parent / ".skill-lock.json"
        legacy.write_text(json.dumps({"skills": {"legacy": {"sourceType": "local"}}}))
        xdg = self.home / "isolated state"
        lock = xdg / "skills/.skill-lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"skills": {"external": {"sourceType": "local"}}}))
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg)}, clear=False):
            packages, error = sources.tracked_packages(self.home)
            self.assertEqual(error, "")
            self.assertEqual(set(packages), {"external"})
            self.assertEqual(sources.external_lock_path(self.home), lock)
        with patch.dict(os.environ, {"XDG_STATE_HOME": ""}, clear=False):
            packages, error = sources.tracked_packages(self.home)
            self.assertEqual(error, "")
            self.assertEqual(set(packages), {"legacy"})
        lock.unlink()
        lock.symlink_to(legacy)
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(xdg)}, clear=False):
            packages, error = sources.tracked_packages(self.home)
        self.assertEqual(packages, {})
        self.assertIn("无法安全读取", error)

    def test_inventory_only_offers_provider_entries_the_updater_accepts(self):
        for name in ("safe", "unsafe"):
            directory = self.entries / name
            directory.mkdir()
            (directory / "SKILL.md").write_text(name)
        (self.entries.parent / ".skill-lock.json").write_text(json.dumps({"version": 3, "skills": {
            "safe": {
                "sourceType": "github", "source": "owner/safe",
                "sourceUrl": "https://github.com/owner/safe.git", "skillPath": "SKILL.md",
            },
            "unsafe": {
                "sourceType": "github", "source": "owner/unsafe",
                "sourceUrl": "https://github.com/another/repository.git", "skillPath": "SKILL.md",
            },
        }}))
        rows = {row["name"]: row for row in self.rows() if row["kind"] == "package"}
        self.assertEqual(rows["safe"]["status"], "ready")
        self.assertEqual(rows["safe"]["action"], "update")
        self.assertEqual(rows["unsafe"]["status"], "unmanaged")
        self.assertIsNone(rows["unsafe"]["action"])

    def test_upstream_removal_does_not_break_live_entry(self):
        git(self.dev, "rm", "SKILL.md")
        git(self.dev, "commit", "-qm", "remove skill")
        git(self.dev, "push", "-q", "origin", "main")
        with self.assertRaisesRegex(ValueError, "候选版本"):
            sources.operate(self.sample(), self.manifest, self.home)
        self.assertEqual((self.entries / "sample/SKILL.md").read_text(), "first")
