from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "ai-build-up"


def run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)


class AiBuildUpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def create_remote(self, name: str) -> Path:
        remote = self.root / f"{name}.git"
        seed = self.root / f"{name}-seed"
        self.assertEqual(run(["git", "init", "--bare", "--initial-branch=main", str(remote)]).returncode, 0)
        self.assertEqual(run(["git", "init", "--initial-branch=main", str(seed)]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "config", "user.name", "Test User"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "config", "user.email", "test@example.com"]).returncode, 0)
        (seed / "configure.sh").write_text(
            "#!/bin/sh\nset -eu\ncase \"$1\" in\n"
            "  --install) printf applied > \"$HOME/applied-" + name + "\" ;;\n"
            "  --check) test -f \"$HOME/applied-" + name + "\" ;;\n"
            "  *) exit 2 ;;\nesac\n",
            encoding="utf-8",
        )
        (seed / "configure.sh").chmod(0o755)
        self.assertEqual(run(["git", "-C", str(seed), "add", "configure.sh"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "commit", "-m", "initial"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "remote", "add", "origin", str(remote)]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "push", "-u", "origin", "main"]).returncode, 0)
        return remote

    def write_manifest(self, projects: str) -> Path:
        manifest = self.root / "projects.toml"
        manifest.write_text("version = 1\n[defaults]\nprofiles = [\"core\"]\n" + projects, encoding="utf-8")
        return manifest

    def cli(self, manifest: Path, platform: str, command: str, *projects: str) -> subprocess.CompletedProcess[str]:
        return run(
            [str(CLI), "--manifest", str(manifest), "--platform", platform, command, *projects],
            cwd=ROOT,
            env=self.env,
        )

    def test_manifest_adds_arbitrary_repositories_without_code_changes(self) -> None:
        first = self.create_remote("first")
        second = self.create_remote("second")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "first"
                url = "{first}"
                path = "repos/first"
                platforms = ["all"]
                profiles = ["core"]
                check = ["./configure.sh", "--check"]
                apply = ["./configure.sh", "--install"]

                [[projects]]
                name = "second"
                url = "{second}"
                path = "repos/second"
                platforms = ["all"]
                profiles = ["core"]
                depends_on = ["first"]
                check = ["./configure.sh", "--check"]
                apply = ["./configure.sh", "--install"]
                """
            )
        )

        result = self.cli(manifest, "macos", "apply")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue((self.root / "repos/first/.git").is_dir())
        self.assertTrue((self.root / "repos/second/.git").is_dir())
        self.assertTrue((self.home / "applied-first").is_file())
        self.assertTrue((self.home / "applied-second").is_file())
        verify = self.cli(manifest, "macos", "verify")
        self.assertEqual(verify.returncode, 0, verify.stdout)

    def test_platform_selection_distinguishes_wsl_ubuntu_and_macos(self) -> None:
        remote = self.create_remote("platform")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "shared"
                url = "{remote}"
                path = "repos/shared"
                platforms = ["all"]
                profiles = ["core"]

                [[projects]]
                name = "wsl-only"
                url = "{remote}"
                path = "repos/wsl"
                platforms = ["wsl-ubuntu"]
                profiles = ["core"]

                [[projects]]
                name = "mac-only"
                url = "{remote}"
                path = "repos/mac"
                platforms = ["macos"]
                profiles = ["core"]
                """
            )
        )

        wsl = self.cli(manifest, "wsl-ubuntu", "plan")
        self.assertEqual(wsl.returncode, 0, wsl.stdout)
        self.assertIn("shared", wsl.stdout)
        self.assertIn("wsl-only", wsl.stdout)
        self.assertNotIn("mac-only", wsl.stdout)

        ubuntu = self.cli(manifest, "ubuntu", "plan")
        self.assertEqual(ubuntu.returncode, 0, ubuntu.stdout)
        self.assertIn("shared", ubuntu.stdout)
        self.assertNotIn("wsl-only", ubuntu.stdout)
        self.assertNotIn("mac-only", ubuntu.stdout)

        macos = self.cli(manifest, "macos", "plan")
        self.assertEqual(macos.returncode, 0, macos.stdout)
        self.assertIn("shared", macos.stdout)
        self.assertIn("mac-only", macos.stdout)
        self.assertNotIn("wsl-only", macos.stdout)

    def test_update_refuses_dirty_repository_and_preserves_changes(self) -> None:
        remote = self.create_remote("dirty")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "dirty"
                url = "{remote}"
                path = "repos/dirty"
                platforms = ["all"]
                profiles = ["core"]
                """
            )
        )
        applied = self.cli(manifest, "ubuntu", "apply")
        self.assertEqual(applied.returncode, 0, applied.stdout)
        marker = self.root / "repos/dirty/local-change.txt"
        marker.write_text("keep me", encoding="utf-8")

        result = self.cli(manifest, "ubuntu", "update")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("local changes are present", result.stdout)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep me")

    def test_update_fast_forwards_clean_repository(self) -> None:
        remote = self.create_remote("fresh")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "fresh"
                url = "{remote}"
                path = "repos/fresh"
                platforms = ["all"]
                profiles = ["core"]
                """
            )
        )
        applied = self.cli(manifest, "ubuntu", "apply")
        self.assertEqual(applied.returncode, 0, applied.stdout)

        seed = self.root / "fresh-seed"
        (seed / "upstream.txt").write_text("new upstream content", encoding="utf-8")
        self.assertEqual(run(["git", "-C", str(seed), "add", "upstream.txt"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "commit", "-m", "upstream change"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "push"]).returncode, 0)

        result = self.cli(manifest, "ubuntu", "update")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("fast-forwarding", result.stdout)
        self.assertEqual(
            (self.root / "repos/fresh/upstream.txt").read_text(encoding="utf-8"),
            "new upstream content",
        )

    def test_refresh_updates_remote_state_without_touching_local_changes(self) -> None:
        remote = self.create_remote("refresh")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "refresh"
                url = "{remote}"
                path = "repos/refresh"
                platforms = ["all"]
                profiles = ["core"]
                """
            )
        )
        self.assertEqual(self.cli(manifest, "ubuntu", "apply").returncode, 0)
        local_marker = self.root / "repos/refresh/local.txt"
        local_marker.write_text("keep local", encoding="utf-8")

        seed = self.root / "refresh-seed"
        (seed / "remote.txt").write_text("remote change", encoding="utf-8")
        self.assertEqual(run(["git", "-C", str(seed), "add", "remote.txt"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "commit", "-m", "remote change"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "push"]).returncode, 0)

        refreshed = self.cli(manifest, "ubuntu", "refresh", "refresh")
        self.assertEqual(refreshed.returncode, 0, refreshed.stdout)
        status = self.cli(manifest, "ubuntu", "status", "refresh")
        self.assertIn("behind cached upstream; local changes present", status.stdout)
        self.assertEqual(local_marker.read_text(encoding="utf-8"), "keep local")
        self.assertFalse((self.root / "repos/refresh/remote.txt").exists())

    def test_publish_commits_all_visible_changes_and_pushes(self) -> None:
        remote = self.create_remote("publish")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "publish"
                url = "{remote}"
                path = "repos/publish"
                platforms = ["all"]
                profiles = ["core"]
                """
            )
        )
        self.assertEqual(self.cli(manifest, "ubuntu", "apply").returncode, 0)
        repository = self.root / "repos/publish"
        self.assertEqual(run(["git", "-C", str(repository), "config", "user.name", "Test User"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(repository), "config", "user.email", "test@example.com"]).returncode, 0)
        (repository / "local.txt").write_text("publish me", encoding="utf-8")

        published = self.cli(
            manifest,
            "ubuntu",
            "publish",
            "--message",
            "feat: publish local change",
            "publish",
        )
        self.assertEqual(published.returncode, 0, published.stdout)
        self.assertIn("synchronized with origin/main", published.stdout)
        self.assertEqual(run(["git", "-C", str(repository), "status", "--porcelain"]).stdout, "")
        remote_file = run(["git", f"--git-dir={remote}", "show", "main:local.txt"])
        self.assertEqual(remote_file.returncode, 0, remote_file.stdout)
        self.assertEqual(remote_file.stdout, "publish me")

    def test_publish_stops_before_commit_when_remote_is_ahead(self) -> None:
        remote = self.create_remote("publish-blocked")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "publish-blocked"
                url = "{remote}"
                path = "repos/publish-blocked"
                platforms = ["all"]
                profiles = ["core"]
                """
            )
        )
        self.assertEqual(self.cli(manifest, "ubuntu", "apply").returncode, 0)
        repository = self.root / "repos/publish-blocked"
        local_marker = repository / "local.txt"
        local_marker.write_text("keep local", encoding="utf-8")

        seed = self.root / "publish-blocked-seed"
        (seed / "remote.txt").write_text("remote change", encoding="utf-8")
        self.assertEqual(run(["git", "-C", str(seed), "add", "remote.txt"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "commit", "-m", "remote change"]).returncode, 0)
        self.assertEqual(run(["git", "-C", str(seed), "push"]).returncode, 0)

        published = self.cli(
            manifest,
            "ubuntu",
            "publish",
            "--message",
            "feat: keep local change",
            "publish-blocked",
        )
        self.assertEqual(published.returncode, 1, published.stdout)
        self.assertIn("local branch is behind", published.stdout)
        self.assertEqual(local_marker.read_text(encoding="utf-8"), "keep local")
        self.assertIn("?? local.txt", run(["git", "-C", str(repository), "status", "--porcelain"]).stdout)

    def test_apply_does_not_overwrite_existing_non_repository(self) -> None:
        remote = self.create_remote("occupied")
        destination = self.root / "repos/occupied"
        destination.mkdir(parents=True)
        marker = destination / "keep.txt"
        marker.write_text("keep me", encoding="utf-8")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "occupied"
                url = "{remote}"
                path = "repos/occupied"
                platforms = ["all"]
                profiles = ["core"]
                """
            )
        )

        result = self.cli(manifest, "ubuntu", "apply")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not an independent Git repository", result.stdout)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep me")

    def test_verify_does_not_clone_missing_repository(self) -> None:
        remote = self.create_remote("verify-missing")
        destination = self.root / "repos/verify-missing"
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "verify-missing"
                url = "{remote}"
                path = "repos/verify-missing"
                platforms = ["all"]
                profiles = ["core"]
                """
            )
        )

        result = self.cli(manifest, "ubuntu", "verify")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("repository has not been cloned", result.stdout)
        self.assertFalse(destination.exists())

    def test_invalid_dependency_cycle_is_rejected(self) -> None:
        remote = self.create_remote("cycle")
        manifest = self.write_manifest(
            textwrap.dedent(
                f"""
                [[projects]]
                name = "one"
                url = "{remote}"
                path = "one"
                depends_on = ["two"]

                [[projects]]
                name = "two"
                url = "{remote}"
                path = "two"
                depends_on = ["one"]
                """
            )
        )
        result = self.cli(manifest, "ubuntu", "doctor")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("dependency cycle", result.stdout)


if __name__ == "__main__":
    unittest.main()
