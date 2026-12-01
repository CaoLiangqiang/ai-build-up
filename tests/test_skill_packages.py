from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import skill_packages
from skill_sources import source_identity


class SkillPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.private = self.root / "private"
        self.package = self.home / ".agents" / "skills" / "demo"
        self.package.mkdir(parents=True)
        (self.package / "SKILL.md").write_text("old", encoding="utf-8")
        self.entry = {
            "source": "owner/repo",
            "sourceType": "github",
            "sourceUrl": "https://github.com/owner/repo.git",
            "skillPath": "skills/demo/SKILL.md",
            "skillFolderHash": "old",
        }
        self._write_lock({"demo": self.entry, "unrelated": {"sourceType": "local", "source": "keep"}})

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_lock(self, skills: dict[str, dict[str, str]]) -> None:
        lock = self.home / ".agents" / ".skill-lock.json"
        lock.write_text(json.dumps({"version": 3, "skills": skills}), encoding="utf-8")

    def item(self, *, aliases: list[Path] | None = None, entry: dict[str, str] | None = None) -> dict[str, object]:
        entry = entry or self.entry
        return {
            "id": "package-demo", "name": "demo", "path": str(self.package),
            "aliases": [str(path) for path in aliases or [self.package]], "source": "owner/repo",
            "sourceKey": source_identity(entry), "kind": "package", "status": "managed", "action": "update",
        }

    def staged(self, content: str = "new"):
        def acquire(item, entry, stage_root):
            result = stage_root / "payload"
            result.mkdir()
            (result / "SKILL.md").write_text(content, encoding="utf-8")
            return result, dict(self.entry)
        return acquire

    def test_enroll_and_update_replace_only_target_and_keep_lock(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        original_lock = (self.home / ".agents" / ".skill-lock.json").read_bytes()
        with patch.object(skill_packages, "_acquire_to_staging", self.staged()):
            message, updated = skill_packages.update(item, self.home, self.private, baseline)
        self.assertIn("已更新并验证 demo", message)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "new")
        self.assertNotEqual(updated["contentHash"], baseline["contentHash"])
        self.assertEqual((self.home / ".agents" / ".skill-lock.json").read_bytes(), original_lock)
        self.assertTrue((self.private / "skill-package-transactions").is_dir())

    def test_alias_drift_blocks_before_acquisition(self) -> None:
        alias = self.home / ".codex" / "skills" / "demo"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(self.package)
        item = self.item(aliases=[self.package, alias])
        baseline = skill_packages.enroll(item, self.home)
        alias.unlink()
        alias.symlink_to("../../.agents/skills/demo")
        with patch.object(skill_packages, "_acquire_to_staging") as acquire:
            with self.assertRaisesRegex(ValueError, "基线"):
                skill_packages.update(item, self.home, self.private, baseline)
        acquire.assert_not_called()
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "old")

    def test_type_and_contents_drift_block_before_acquisition(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        (self.package / "SKILL.md").write_text("edited", encoding="utf-8")
        with patch.object(skill_packages, "_acquire_to_staging") as acquire:
            with self.assertRaisesRegex(ValueError, "内容已变化"):
                skill_packages.update(item, self.home, self.private, baseline)
        acquire.assert_not_called()
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "edited")

    def test_type_drift_blocks_before_acquisition(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        skill_packages._remove_path(self.package)
        self.package.write_text("not a directory", encoding="utf-8")
        with patch.object(skill_packages, "_acquire_to_staging") as acquire:
            with self.assertRaisesRegex(ValueError, "non-symlink absolute directory"):
                skill_packages.update(item, self.home, self.private, baseline)
        acquire.assert_not_called()

    def test_new_lock_entry_replaces_only_the_selected_record(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        newer = dict(self.entry, skillFolderHash="new", updatedAt="later")

        def acquire(item, entry, stage_root):
            result = stage_root / "payload"
            result.mkdir()
            (result / "SKILL.md").write_text("new", encoding="utf-8")
            return result, newer

        with patch.object(skill_packages, "_acquire_to_staging", acquire):
            _, updated = skill_packages.update(item, self.home, self.private, baseline)
        lock = json.loads((self.home / ".agents" / ".skill-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["skills"]["demo"], self.entry)
        self.assertEqual(lock["skills"]["unrelated"], {"sourceType": "local", "source": "keep"})
        self.assertEqual(updated["lockEntryHash"], skill_packages._json_hash(self.entry))
        self.assertEqual(updated["providerRevision"], "new")

    def test_explicit_xdg_lock_is_used_for_enrollment(self) -> None:
        state_home = self.root / "external-state"
        lock = state_home / "skills" / ".skill-lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({"version": 3, "skills": {"demo": self.entry}}), encoding="utf-8")
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(state_home)}, clear=False):
            baseline = skill_packages.enroll(self.item(), self.home)
            self.assertEqual(skill_packages._validate_lock_path(self.home), lock)
        self.assertEqual(baseline["lockEntryHash"], skill_packages._json_hash(self.entry))

    def test_false_success_never_swaps_the_package(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)

        def false_success(item, entry, stage_root):
            result = stage_root / "empty"
            result.mkdir()
            return result, dict(self.entry)

        with patch.object(skill_packages, "_acquire_to_staging", false_success):
            with self.assertRaisesRegex(RuntimeError, "valid skill directory"):
                skill_packages.update(item, self.home, self.private, baseline)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "old")

    def test_recover_restores_old_package_after_interrupted_swap(self) -> None:
        old = self.package.parent / ".demo.ai-build-up-old-crash"
        replacement = self.package.parent / ".demo.ai-build-up-new-crash"
        old_hash = skill_packages._directory_hash(self.package)
        os.replace(self.package, old)
        replacement.mkdir()
        (replacement / "SKILL.md").write_text("new", encoding="utf-8")
        new_hash = skill_packages._directory_hash(replacement)
        transaction = skill_packages._transaction_path(self.private, "package-demo")
        skill_packages._write_json(transaction, {
            "version": 1, "id": "crash", "state": "old-moved", "path": str(self.package),
            "backup": str(old), "replacement": str(replacement), "home": str(self.home),
            "quarantine": str(self.package.parent / ".demo.ai-build-up-quarantine-crash"),
            "lockPath": str(self.home / ".agents" / ".skill-lock.json"),
            "oldLockEntry": self.entry, "newLockEntry": self.entry,
            "oldHash": old_hash, "newHash": new_hash,
        })
        skill_packages.recover(self.home, self.private)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "old")
        self.assertFalse(old.exists())
        self.assertFalse(replacement.exists())
        self.assertFalse(transaction.exists())

    def test_recover_infers_rename_windows_before_journal_state_write(self) -> None:
        for state, publish in (("prepared", False), ("old-moved", True)):
            with self.subTest(state=state):
                root = self.root / f"window-{state}"
                home = root / "home"
                package = home / ".agents" / "skills" / "demo"
                package.mkdir(parents=True)
                (package / "SKILL.md").write_text("old", encoding="utf-8")
                old_hash = skill_packages._directory_hash(package)
                backup = package.parent / ".demo.ai-build-up-old-window"
                replacement = package.parent / ".demo.ai-build-up-new-window"
                os.replace(package, backup)
                replacement.mkdir()
                (replacement / "SKILL.md").write_text("new", encoding="utf-8")
                new_hash = skill_packages._directory_hash(replacement)
                if publish:
                    os.replace(replacement, package)
                (home / ".agents" / ".skill-lock.json").write_text(json.dumps({"version": 3, "skills": {"demo": self.entry}}))
                private = root / "private"
                transaction = skill_packages._transaction_path(private, "package-demo")
                skill_packages._write_json(transaction, {
                    "version": 1, "id": "window", "state": state, "path": str(package), "backup": str(backup),
                    "replacement": str(replacement), "quarantine": str(package.parent / ".demo.ai-build-up-quarantine-window"),
                    "home": str(home), "lockPath": str(home / ".agents" / ".skill-lock.json"),
                    "oldHash": old_hash, "newHash": new_hash,
                })
                skill_packages.recover(home, private)
                self.assertEqual((package / "SKILL.md").read_text(encoding="utf-8"), "old")
                self.assertFalse(transaction.exists())

    def test_recover_published_crash(self) -> None:
        for state, lock_entry in (("published", self.entry),):
            with self.subTest(state=state):
                root = self.root / state
                home = root / "home"
                package = home / ".agents" / "skills" / "demo"
                package.mkdir(parents=True)
                (package / "SKILL.md").write_text("old", encoding="utf-8")
                old = package.parent / ".demo.ai-build-up-old-crash"
                replacement = package.parent / ".demo.ai-build-up-new-crash"
                old_hash = skill_packages._directory_hash(package)
                os.replace(package, old)
                package.mkdir()
                (package / "SKILL.md").write_text("new", encoding="utf-8")
                old_entry = dict(self.entry)
                new_entry = dict(self.entry, skillFolderHash="new")
                (home / ".agents" / ".skill-lock.json").write_text(
                    json.dumps({"version": 3, "skills": {"demo": lock_entry}}), encoding="utf-8"
                )
                private = root / "private"
                transaction = skill_packages._transaction_path(private, "package-demo")
                skill_packages._write_json(transaction, {
                    "version": 1, "id": "crash", "state": state, "path": str(package),
                    "backup": str(old), "replacement": str(replacement), "home": str(home),
                    "quarantine": str(package.parent / ".demo.ai-build-up-quarantine-crash"),
                    "lockPath": str(home / ".agents" / ".skill-lock.json"),
                    "oldHash": old_hash, "newHash": skill_packages._directory_hash(package),
                })
                skill_packages.recover(home, private)
                self.assertEqual((package / "SKILL.md").read_text(encoding="utf-8"), "old")
                recovered = json.loads((home / ".agents" / ".skill-lock.json").read_text())
                self.assertEqual(recovered["skills"]["demo"], old_entry)
                self.assertFalse(transaction.exists())

    def test_lock_conflict_after_swap_restores_our_directory_without_writing_lock(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        original_read = skill_packages._trusted_lock_entry
        external = dict(self.entry, skillFolderHash="external")
        reads = 0

        def conflict(item, home):
            nonlocal reads
            reads += 1
            if reads == 3:
                self._write_lock({"demo": external, "unrelated": {"sourceType": "local", "source": "keep"}})
            return original_read(item, home)

        with patch.object(skill_packages, "_acquire_to_staging", self.staged("new")), patch.object(skill_packages, "_trusted_lock_entry", conflict):
            with self.assertRaisesRegex(ValueError, "发布后安装记录"):
                skill_packages.update(item, self.home, self.private, baseline)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "old")
        lock = json.loads((self.home / ".agents" / ".skill-lock.json").read_text())
        self.assertEqual(lock["skills"]["demo"], external)
        skill_packages.recover(self.home, self.private)

    def test_recovery_retains_external_edits_made_during_quarantine(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        original_replace = os.replace
        external_lock = dict(self.entry, skillFolderHash="external")
        original_read = skill_packages._trusted_lock_entry

        def race(source, destination):
            result = original_replace(source, destination)
            if Path(destination) == self.package and ".ai-build-up-new-" in Path(source).name:
                self._write_lock({"demo": external_lock})
            if ".ai-build-up-quarantine-" in Path(destination).name:
                (Path(destination) / "SKILL.md").write_text("external-edit", encoding="utf-8")
            return result

        with patch.object(skill_packages, "_acquire_to_staging", self.staged("new")), patch.object(os, "replace", race):
            with self.assertRaisesRegex(ValueError, "发布后安装记录"):
                skill_packages.update(item, self.home, self.private, baseline)
        self.assertEqual((self.package / "SKILL.md").read_text(), "external-edit")
        self.assertEqual(original_read(item, self.home), external_lock)
        self.assertTrue(skill_packages.has_pending_transaction(self.private, item["id"]))
        skill_packages.recover(self.home, self.private, item["id"])
        self.assertEqual((self.package / "SKILL.md").read_text(), "external-edit")

    def test_race_after_old_move_preserves_changed_original(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        original_replace = os.replace

        def race(source, destination):
            result = original_replace(source, destination)
            if Path(source) == self.package and ".ai-build-up-old-" in Path(destination).name:
                (Path(destination) / "SKILL.md").write_text("external", encoding="utf-8")
            return result

        with patch.object(skill_packages, "_acquire_to_staging", self.staged("new")), patch.object(skill_packages.os, "replace", race):
            with self.assertRaisesRegex(ValueError, "保留路径"):
                skill_packages.update(item, self.home, self.private, baseline)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "external")
        self.assertEqual(json.loads((self.home / ".agents" / ".skill-lock.json").read_text())["skills"]["demo"], self.entry)
        self.assertTrue(skill_packages.has_pending_transaction(self.private, item["id"]))

    def test_unsafe_journal_lock_path_changes_nothing(self) -> None:
        old = self.package.parent / ".demo.ai-build-up-old-crash"
        replacement = self.package.parent / ".demo.ai-build-up-new-crash"
        os.replace(self.package, old)
        replacement.mkdir()
        (replacement / "SKILL.md").write_text("new", encoding="utf-8")
        os.replace(replacement, self.package)
        transaction = skill_packages._transaction_path(self.private, "package-demo")
        skill_packages._write_json(transaction, {
            "version": 1, "id": "bad", "state": "package-swapped", "path": str(self.package),
            "backup": str(old), "replacement": str(replacement), "home": str(self.home),
            "quarantine": str(self.package.parent / ".demo.ai-build-up-quarantine-bad"),
            "lockPath": str(self.root / "not-the-lock.json"), "oldLockEntry": self.entry, "newLockEntry": self.entry,
            "oldHash": "old", "newHash": skill_packages._directory_hash(self.package),
        })
        with self.assertRaisesRegex(RuntimeError, "unexpected location"):
            skill_packages.recover(self.home, self.private)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "new")
        self.assertTrue(old.exists())
        self.assertTrue(transaction.exists())

    def test_reenroll_after_committed_result_allows_next_update(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        with patch.object(skill_packages, "_acquire_to_staging", self.staged("first")):
            _, returned = skill_packages.update(item, self.home, self.private, baseline)
        # Simulate the caller losing `returned`; explicit re-enrollment verifies
        # the committed on-disk content and acknowledges the retained backup.
        reenrolled = skill_packages.enroll(item, self.home)
        self.assertNotEqual(reenrolled["contentHash"], baseline["contentHash"])
        with patch.object(skill_packages, "_acquire_to_staging", self.staged("second")):
            skill_packages.update(item, self.home, self.private, reenrolled)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "second")

    def test_explicit_reenroll_after_later_content_change_archives_prior_evidence(self) -> None:
        item = self.item()
        baseline = skill_packages.enroll(item, self.home)
        with patch.object(skill_packages, "_acquire_to_staging", self.staged("first")):
            skill_packages.update(item, self.home, self.private, baseline)
        (self.package / "SKILL.md").write_text("later local content", encoding="utf-8")
        reenrolled = skill_packages.enroll(item, self.home)
        with patch.object(skill_packages, "_acquire_to_staging", self.staged("second")):
            message, _ = skill_packages.update(item, self.home, self.private, reenrolled)
        self.assertIn("已保留旧事务证据", message)
        self.assertEqual((self.package / "SKILL.md").read_text(encoding="utf-8"), "second")
        self.assertTrue(list((self.private / "skill-package-transactions").glob("*.re-enrolled-*.json")))

    def test_github_and_official_well_known_sources_are_mapped_without_network(self) -> None:
        source, skill, extra = skill_packages._source_for(self.entry, "demo")
        self.assertEqual((source, skill, extra), ("owner/repo/skills/demo", "demo", []))
        feishu = {
            "source": "open.feishu.cn", "sourceType": "well-known",
            "sourceUrl": "https://open.feishu.cn/lark-cli/skills/regular/.well-known/agent-skills/demo.tar.gz",
            "sourceBaseUrl": "https://open.feishu.cn/lark-cli/skills/regular",
            "wellKnownDigest": "sha256:" + "a" * 64,
        }
        self._write_lock({"demo": feishu})
        package_item = self.item(entry=feishu)
        package_item["source"] = "open.feishu.cn"
        self.assertEqual(skill_packages.enroll(package_item, self.home)["sourceKey"], source_identity(feishu))
        source, skill, extra = skill_packages._source_for(feishu, "demo")
        self.assertEqual((source, skill, extra), (feishu["sourceBaseUrl"], "demo", []))

    def test_github_ref_and_subpath_are_preserved(self) -> None:
        entry = dict(self.entry, skillName="upstream-demo", ref="release/1.2.3")
        source, skill, extra = skill_packages._source_for(entry, "demo")
        self.assertEqual(source, "owner/repo/skills/demo#release/1.2.3")
        self.assertEqual(skill, "upstream-demo")
        self.assertEqual(extra, ["--rename", "demo"])

    def test_provider_metadata_must_exactly_match_the_public_endpoint(self) -> None:
        for entry in (
            dict(self.entry, source="owner/other"),
            dict(self.entry, sourceUrl="https://token@github.com/owner/repo.git"),
            dict(self.entry, skillPath="skills/../demo/SKILL.md"),
            dict(self.entry, ref="main^"),
        ):
            with self.subTest(entry=entry):
                self._write_lock({"demo": entry})
                with self.assertRaisesRegex(ValueError, "not trusted"):
                    skill_packages.enroll(self.item(entry=entry), self.home)

        feishu = {
            "source": "open.feishu.cn", "sourceType": "well-known",
            "sourceUrl": "https://open.feishu.cn/lark-cli/skills/regular/.well-known/agent-skills/not-demo.tar.gz",
            "sourceBaseUrl": "https://open.feishu.cn/lark-cli/skills/regular",
            "wellKnownDigest": "sha256:" + "a" * 64,
        }
        self._write_lock({"demo": feishu})
        with self.assertRaisesRegex(ValueError, "official Feishu"):
            skill_packages.enroll(self.item(entry=feishu), self.home)

    def test_staged_lock_must_preserve_ref_and_source_url(self) -> None:
        expected = dict(self.entry, ref="main")
        with self.assertRaisesRegex(RuntimeError, "different GitHub source"):
            skill_packages._validate_staged_lock(expected, dict(expected, ref="other"))
        with self.assertRaisesRegex(RuntimeError, "different GitHub source"):
            skill_packages._validate_staged_lock(expected, dict(expected, sourceUrl="https://github.com/owner/other.git"))

    def test_pinned_cli_uses_cold_stage_cache_and_portable_path(self) -> None:
        stage_home = self.root / "stage-home"
        with patch.dict(os.environ, {"PATH": "/custom/bin", "NPM_CONFIG_CACHE": "/warm/cache"}, clear=False):
            environment = skill_packages._staging_environment(stage_home)
        self.assertEqual(environment["NPM_CONFIG_CACHE"], str(stage_home / ".npm"))
        self.assertEqual(environment["NPM_CONFIG_USERCONFIG"], str(stage_home / ".npmrc"))
        self.assertEqual(environment["HOME"], str(stage_home))
        self.assertEqual(environment["GIT_TERMINAL_PROMPT"], "0")
        self.assertIn("/custom/bin", environment["PATH"].split(os.pathsep))
        self.assertIn("/usr/local/bin", environment["PATH"].split(os.pathsep))
        with patch.object(skill_packages.shutil, "which", side_effect=lambda name, path: f"/tools/{name}"), patch.object(
            skill_packages.subprocess, "run", return_value=subprocess.CompletedProcess(["node", "--version"], 0, "v22.20.0\n")
        ):
            self.assertEqual(skill_packages._skills_command(environment), ["/tools/npx", "--yes", "skills@1.9.0"])

    def test_missing_or_old_node_is_reported_without_running_installer(self) -> None:
        environment = skill_packages._staging_environment(self.root / "stage-home")
        with patch.object(skill_packages.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Node.js >= 22.20.0"):
                skill_packages._skills_command(environment)
        with patch.object(skill_packages.shutil, "which", side_effect=lambda name, path: f"/tools/{name}"), patch.object(
            skill_packages.subprocess, "run", return_value=subprocess.CompletedProcess(["node", "--version"], 0, "v22.19.9\n")
        ):
            with self.assertRaisesRegex(RuntimeError, "版本不受支持"):
                skill_packages._skills_command(environment)

    def test_installer_failure_does_not_return_its_output(self) -> None:
        stage_root = self.root / "stage"
        stage_root.mkdir()
        with patch.object(skill_packages, "_skills_command", return_value=["npx"]), patch.object(
            skill_packages.subprocess, "run", return_value=subprocess.CompletedProcess(["npx"], 1, "https://token@example.invalid")
        ):
            with self.assertRaisesRegex(RuntimeError, "技能源下载失败") as error:
                skill_packages._acquire_to_staging(self.item(), self.entry, stage_root)
        self.assertNotIn("token", str(error.exception))
