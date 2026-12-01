from __future__ import annotations

import json
import os
import plistlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import skill_runtime


class SkillRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.manifest = self.root / "projects.toml"
        self.manifest.write_text("version = 1\n", encoding="utf-8")
        self.items = [
            {
                "id": "git:one",
                "name": "One",
                "kind": "git",
                "status": "ok",
                "reason": "ready",
                "source": "origin",
                "path": "/tmp/one",
                "aliases": [],
                "action": "update",
                "sourceKey": "one",
            },
            {
                "id": "package:two",
                "name": "Two",
                "kind": "package",
                "status": "ok",
                "reason": "ready",
                "source": "installer",
                "path": "/tmp/two",
                "aliases": [],
                "action": "update",
                "sourceKey": "two",
            },
            {
                "id": "research:three",
                "name": "Three",
                "kind": "research",
                "status": "ok",
                "reason": "check only",
                "source": "origin",
                "path": "/tmp/three",
                "aliases": [],
                "action": "check",
                "sourceKey": "three",
            },
        ]
        self.commands: list[list[str]] = []
        self.launch_loaded = False

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def center(self, *, executor=None, operate=None, recover=None) -> skill_runtime.SkillCenter:
        return skill_runtime.SkillCenter(
            self.manifest,
            home=self.home,
            system_executor=executor if executor is not None else self.execute,
            inventory=lambda _manifest, _home: self.items,
            operate=operate if operate is not None else lambda item, _manifest, _home: f"updated {item['id']}",
            enroll_package=lambda item, _home: {"baseline": {"id": item["id"], "digest": "before"}, "message": "enrolled"},
            update_package=lambda _item, _home, _private, baseline: ("updated package", {**baseline, "digest": "after"}),
            recover_packages=recover if recover is not None else lambda _home, _private, _identifier: None,
        )

    def execute(self, command: list[str]) -> tuple[int, str]:
        self.commands.append(command)
        if command[1] == "print":
            return (0, "") if self.launch_loaded else (3, "service not found")
        if command[1] == "bootstrap":
            self.launch_loaded = True
        if command[1] == "bootout":
            self.launch_loaded = False
        return 0, ""

    def test_initial_state_is_read_only_and_enriches_items(self) -> None:
        center = self.center()
        state = center.state()
        self.assertFalse(center.state_dir.exists())
        self.assertEqual(state["schedule"]["time"], "10:00")
        self.assertFalse(state["schedule"]["enabled"])
        self.assertEqual([item["enrolled"] for item in state["items"]], [False, False, False])
        self.assertFalse(state["items"][1]["schedulable"])

    def test_interrupted_package_is_reachable_from_the_list(self) -> None:
        center = self.center()
        self.assertTrue(center.enroll("package:two")["ok"])
        state = center._read_disk_state()
        baseline = state["enrolled"]["package:two"]["baseline"]
        baseline.update(path=self.items[1]["path"], providerRevision="checked-release")
        center._write_disk_state(state)
        self.items[1].update(id="missing-row", status="missing", action=None)
        with patch("skill_packages.has_pending_transaction", return_value=True):
            item = center.state()["items"][1]
        self.assertEqual(item["id"], "package:two")
        self.assertEqual(item["action"], "update")
        self.assertEqual(item["revision"], "checked-release")
        self.assertTrue(item["enrolled"])

    def test_package_requires_enrollment_and_manual_success_before_scheduling(self) -> None:
        center = self.center()
        rejected = center.run("package:two")
        self.assertFalse(rejected["ok"])
        self.assertIn("尚未纳管", rejected["message"])
        enrolled = center.enroll("package:two")
        self.assertTrue(enrolled["ok"])
        with self.assertRaisesRegex(skill_runtime.SkillRuntimeError, "暂不能"):
            center.save_schedule(True, "10:15", ["package:two"])
        run = center.run("package:two")
        self.assertTrue(run["ok"])
        schedule = center.save_schedule(True, "10:15", ["package:two"])
        self.assertTrue(schedule["loaded"])
        self.assertEqual(schedule["time"], "10:15")
        self.assertIn(["launchctl", "bootstrap"], [command[:2] for command in self.commands])

    def test_runs_failures_without_claiming_success_and_keeps_history(self) -> None:
        center = self.center(operate=lambda _item, _manifest, _home: "error: upstream unavailable")
        result = center.run("git:one")
        self.assertFalse(result["ok"])
        state = center.state()
        self.assertEqual(state["history"][-1]["status"], "failed")
        self.assertEqual(state["history"][-1]["trigger"], "manual")
        self.assertEqual(state["history"][-1]["id"], "git:one")

    def test_failed_launchd_registration_restores_existing_plan(self) -> None:
        center = self.center()
        center.save_schedule(True, "10:00", ["git:one"])
        old_plist = center.launch_path.read_bytes()
        calls = 0

        def fail_bootstrap(command: list[str]) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            if "bootstrap" in command:
                return 1, "denied"
            return 0, ""

        failing = self.center(executor=fail_bootstrap)
        with self.assertRaisesRegex(skill_runtime.SkillRuntimeError, "bootstrap"):
            failing.save_schedule(True, "11:00", ["git:one"])
        self.assertEqual(center.launch_path.read_bytes(), old_plist)
        self.assertEqual(center.state()["schedule"]["time"], "10:00")
        self.assertGreaterEqual(calls, 2)

    def test_disabled_schedule_never_runs_and_scheduler_holds_one_lock(self) -> None:
        center = self.center()
        self.assertFalse(center.scheduled()["ok"])
        center.save_schedule(True, "10:00", ["git:one", "research:three"])
        result = center.scheduled()
        self.assertTrue(result["ok"])
        self.assertEqual([run["id"] for run in result["results"]], ["git:one", "research:three"])

    def test_missing_second_target_keeps_the_first_target_result(self) -> None:
        center = self.center()
        center.save_schedule(True, "10:00", ["git:one", "research:three"])
        self.items.pop()
        result = center.scheduled()
        self.assertEqual([item["ok"] for item in result["results"]], [True, False])
        self.assertEqual([entry["id"] for entry in center.state()["history"]], ["research:three", "git:one"])

    def test_schedule_loaded_comes_from_launchctl_and_foreign_label_is_not_touched(self) -> None:
        center = self.center()
        schedule = center.save_schedule(True, "10:00", ["git:one"])
        self.assertTrue(schedule["loaded"])
        self.launch_loaded = False
        self.assertFalse(center.state()["schedule"]["loaded"])

        foreign = self.center()
        self.launch_loaded = True
        foreign.launch_path.unlink()
        command_count = len(self.commands)
        with self.assertRaisesRegex(skill_runtime.SkillRuntimeError, "同名 LaunchAgent"):
            foreign.save_schedule(True, "10:01", ["git:one"])
        self.assertEqual(self.commands[command_count:][0][1], "print")
        self.assertNotIn("bootstrap", [command[1] for command in self.commands[command_count:]])
        self.assertNotIn("bootout", [command[1] for command in self.commands[command_count:]])

    def test_schedule_rolls_back_launchd_when_state_persistence_fails(self) -> None:
        center = self.center()
        center.save_schedule(True, "10:00", ["git:one"])
        old_plist = center.launch_path.read_bytes()
        original_write = center._write_disk_state
        center._write_disk_state = lambda _state: (_ for _ in ()).throw(OSError("disk full"))  # type: ignore[method-assign]
        with self.assertRaisesRegex(OSError, "disk full"):
            center.save_schedule(True, "10:01", ["git:one"])
        self.assertEqual(center.launch_path.read_bytes(), old_plist)
        self.assertTrue(self.launch_loaded)
        center._write_disk_state = original_write  # type: ignore[method-assign]

        fresh = self.center()
        fresh._write_disk_state = lambda _state: (_ for _ in ()).throw(OSError("disk full"))  # type: ignore[method-assign]
        self.launch_loaded = False
        fresh.state_path.unlink(missing_ok=True)
        fresh.launch_path.unlink(missing_ok=True)
        with self.assertRaisesRegex(OSError, "disk full"):
            fresh.save_schedule(True, "10:02", ["git:one"])
        self.assertFalse(fresh.launch_path.exists())
        self.assertFalse(self.launch_loaded)

    def test_enrollment_validation_survives_history_rollover_and_schedule_revalidates(self) -> None:
        center = self.center()
        self.assertTrue(center.enroll("package:two")["ok"])
        self.assertTrue(center.run("package:two")["ok"])
        for _ in range(skill_runtime.HISTORY_LIMIT + 5):
            self.assertTrue(center.run("git:one")["ok"])
        self.assertTrue(center.state()["items"][1]["schedulable"])
        center.save_schedule(True, "10:00", ["package:two"])
        self.items[1]["action"] = None
        result = center.scheduled()
        self.assertFalse(result["ok"])
        self.assertIn("不再允许", result["results"][0]["message"])
        self.assertFalse(center.save_schedule(False, "10:00", ["package:two"])["enabled"])

    def test_history_is_newest_first_and_production_home_rejects_home_mismatch(self) -> None:
        center = self.center()
        center.run("git:one")
        center.run("research:three")
        self.assertEqual([entry["id"] for entry in center.state()["history"][:2]], ["research:three", "git:one"])

        account = type("Account", (), {"pw_dir": str(self.home)})()
        with patch.object(skill_runtime.os, "getuid", return_value=501), patch.object(
            skill_runtime.os, "geteuid", return_value=501
        ), patch.object(skill_runtime.pwd, "getpwuid", return_value=account), patch.dict(
            skill_runtime.os.environ, {"HOME": str(self.root / "wrong-home")}, clear=False
        ):
            with self.assertRaisesRegex(skill_runtime.SkillRuntimeError, "HOME"):
                skill_runtime.SkillCenter(self.manifest)

    def test_linux_schedule_request_has_no_macos_side_effects(self) -> None:
        center = skill_runtime.SkillCenter(self.manifest, home=self.home)
        with patch.object(skill_runtime.sys, "platform", "linux"):
            with self.assertRaisesRegex(skill_runtime.SkillRuntimeError, "macOS"):
                center.save_schedule(False, "10:00", [])
        self.assertFalse((self.home / "Library").exists())
        self.assertFalse(center.state_dir.exists())

    def test_schedule_includes_the_interactive_node_directory(self) -> None:
        center = self.center()
        tool_bin = self.home / "tools with spaces" / "bin"
        tool_bin.mkdir(parents=True)
        for name in ("node", "npx"):
            tool = tool_bin / name
            tool.touch(mode=0o700)
        with patch.dict(os.environ, {"PATH": str(tool_bin) + os.pathsep + os.defpath,
                                     "XDG_STATE_HOME": str(self.home / "package state")}):
            center.save_schedule(True, "10:00", ["git:one"])
        installed = plistlib.loads(center.launch_path.read_bytes())
        self.assertEqual(installed["EnvironmentVariables"]["XDG_STATE_HOME"], str(self.home / "package state"))
        path = installed["EnvironmentVariables"]["PATH"].split(os.pathsep)
        self.assertIn(str(tool_bin), path)
        self.assertEqual(path.count(str(tool_bin)), 1)

    def test_state_and_launchagent_parent_symlinks_are_rejected(self) -> None:
        target = self.root / "outside"
        target.mkdir()
        (self.home / ".local").symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(skill_runtime.SkillRuntimeError, "状态目录"):
            self.center().run("git:one")

        self.home.joinpath(".local").unlink()
        (self.home / "Library").symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(skill_runtime.SkillRuntimeError, "状态目录"):
            self.center().save_schedule(True, "10:00", ["git:one"])

    def test_prior_versioned_python_plist_is_accepted_and_rewritten(self) -> None:
        center = self.center()
        center.save_schedule(True, "10:00", ["git:one"])
        document = plistlib.loads(center.launch_path.read_bytes())
        document["ProgramArguments"][0] = "/opt/homebrew/Cellar/python@3.11/3.11.9/bin/python3.11"
        center.launch_path.write_bytes(plistlib.dumps(document))
        # The fixed script, flags, and manifest still identify our job; an old
        # Homebrew interpreter path must not make disable/repair impossible.
        self.assertTrue(center.save_schedule(True, "10:01", ["git:one"])["loaded"])
        rewritten = plistlib.loads(center.launch_path.read_bytes())
        self.assertEqual(rewritten["ProgramArguments"], center._program_arguments())

    def test_busy_lock_returns_busy_result(self) -> None:
        center = self.center()
        entered = threading.Event()
        release = threading.Event()

        def block(_item, _manifest, _home):
            entered.set()
            release.wait(timeout=3)
            return "done"

        blocking = self.center(operate=block)
        thread = threading.Thread(target=lambda: blocking.run("git:one"), daemon=True)
        thread.start()
        self.assertTrue(entered.wait(timeout=2))
        busy = center.run("research:three")
        self.assertTrue(busy["busy"])
        release.set()
        thread.join(timeout=3)

    def test_state_files_are_private_and_history_is_bounded(self) -> None:
        center = self.center()
        for _ in range(skill_runtime.HISTORY_LIMIT + 5):
            self.assertTrue(center.run("git:one")["ok"])
        data = json.loads(center.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["history"]), skill_runtime.HISTORY_LIMIT)
        self.assertEqual(oct(center.state_dir.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(center.state_path.stat().st_mode & 0o777), "0o600")

    def test_cli_returns_nonzero_for_disabled_scheduler(self) -> None:
        previous = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        try:
            # Production home intentionally ignores HOME, so the CLI test only
            # verifies argument handling via a monkeypatched constructor below.
            original = skill_runtime.SkillCenter

            class FakeCenter:
                def __init__(self, manifest: Path) -> None:
                    self.manifest = manifest

                def scheduled(self):
                    return {"ok": False, "message": "disabled", "results": []}

            skill_runtime.SkillCenter = FakeCenter  # type: ignore[assignment]
            self.assertEqual(skill_runtime.main(["--scheduled", "--manifest", str(self.manifest)]), 1)
            skill_runtime.SkillCenter = original  # type: ignore[assignment]
        finally:
            if previous is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = previous


if __name__ == "__main__":
    unittest.main()
