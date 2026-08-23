from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import ai_build_up
import ai_build_up_web


class WebControlRoomTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.manifest = self.root / "projects.toml"
        self.manifest.write_text(
            """version = 1

[defaults]
profiles = ["core"]

[[projects]]
name = "existing"
url = "https://github.com/example/existing.git"
path = "existing"
branch = "main"
platforms = ["all"]
profiles = ["core"]
""",
            encoding="utf-8",
        )
        self.environment = patch.dict(
            os.environ,
            {"AI_BUILD_UP_HOME": str(self.home)},
            clear=False,
        )
        self.environment.start()
        self.opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        self.environment.stop()
        self.tempdir.cleanup()

    def test_github_urls_are_normalized_to_https(self) -> None:
        expected = ("https://github.com/example/my-skill.git", "my-skill")
        self.assertEqual(ai_build_up_web.normalize_github_url("https://github.com/example/my-skill"), expected)
        self.assertEqual(ai_build_up_web.normalize_github_url("git@github.com:example/my-skill.git"), expected)
        self.assertEqual(ai_build_up_web.normalize_github_url("ssh://git@github.com/example/my-skill.git"), expected)
        with self.assertRaises(ai_build_up_web.UserInputError):
            ai_build_up_web.normalize_github_url("https://gitlab.com/example/my-skill")

    def test_new_projects_default_to_repositories_directory(self) -> None:
        manifest = ai_build_up.load_manifest(self.manifest)
        payload = ai_build_up_web.validate_project_payload(
            manifest,
            {
                "url": "https://github.com/example/my-skill",
                "platforms": ["all"],
            },
        )
        self.assertEqual(payload["path"], "repos/my-skill")

    def test_state_payload_reports_manager_repository(self) -> None:
        commands = (
            ["git", "init", "--initial-branch=main", str(self.root)],
            ["git", "-C", str(self.root), "config", "user.name", "Test User"],
            ["git", "-C", str(self.root), "config", "user.email", "test@example.com"],
            ["git", "-C", str(self.root), "add", "projects.toml"],
            ["git", "-C", str(self.root), "commit", "-m", "initial"],
            ["git", "-C", str(self.root), "remote", "add", "origin", "https://github.com/example/manager.git"],
            ["git", "-C", str(self.root), "update-ref", "refs/remotes/origin/main", "HEAD"],
            ["git", "-C", str(self.root), "branch", "--set-upstream-to=origin/main", "main"],
        )
        for command in commands:
            self.assertEqual(subprocess.run(command, check=False).returncode, 0)

        state = ai_build_up_web.state_payload(self.manifest, "ubuntu")
        self.assertEqual(state["workspace"]["name"], "AI Build Up")
        self.assertEqual(state["workspace"]["status"]["kind"], "ok")
        self.assertEqual(state["workspace"]["repository"]["branch"], "main")
        self.assertEqual(state["workspace"]["repository"]["relation"], "synced")
        self.assertEqual(state["workspace"]["lastCommit"]["subject"], "initial")

        (self.root / "local.txt").write_text("local\n", encoding="utf-8")
        changed = ai_build_up_web.state_payload(self.manifest, "ubuntu")["workspace"]
        self.assertEqual(changed["status"]["kind"], "attention")
        self.assertTrue(changed["repository"]["dirty"])
        self.assertEqual(changed["repository"]["changeCount"], 1)

    def test_repository_payload_lists_changes_and_diff(self) -> None:
        remote = self.root / "existing.git"
        repository = self.root / "existing"
        commands = (
            ["git", "init", "--bare", "--initial-branch=main", str(remote)],
            ["git", "init", "--initial-branch=main", str(repository)],
            ["git", "-C", str(repository), "config", "user.name", "Test User"],
            ["git", "-C", str(repository), "config", "user.email", "test@example.com"],
        )
        for command in commands:
            self.assertEqual(subprocess.run(command, check=False).returncode, 0)
        tracked = repository / "tracked.txt"
        tracked.write_text("before\n", encoding="utf-8")
        self.assertEqual(subprocess.run(["git", "-C", str(repository), "add", "tracked.txt"], check=False).returncode, 0)
        self.assertEqual(subprocess.run(["git", "-C", str(repository), "commit", "-m", "initial"], check=False).returncode, 0)
        self.assertEqual(subprocess.run(["git", "-C", str(repository), "remote", "add", "origin", str(remote)], check=False).returncode, 0)
        self.assertEqual(subprocess.run(["git", "-C", str(repository), "push", "-u", "origin", "main"], check=False).returncode, 0)
        self.manifest.write_text(
            self.manifest.read_text(encoding="utf-8").replace(
                "https://github.com/example/existing.git",
                str(remote),
            ),
            encoding="utf-8",
        )
        tracked.write_text("after\n", encoding="utf-8")
        (repository / "new.txt").write_text("new\n", encoding="utf-8")

        manifest = ai_build_up.load_manifest(self.manifest)
        project = manifest.projects[0]
        payload = ai_build_up_web.project_payload(project, manifest, "ubuntu")
        self.assertTrue(payload["repository"]["available"])
        self.assertTrue(payload["repository"]["dirty"])
        self.assertEqual(payload["repository"]["changeCount"], 2)
        self.assertEqual({change["path"] for change in payload["repository"]["changes"]}, {"tracked.txt", "new.txt"})
        diff, truncated = ai_build_up_web.repository_diff(project)
        self.assertFalse(truncated)
        self.assertIn("+after", diff)
        self.assertIn("?? new.txt", diff)

        server = ai_build_up_web.create_server(self.manifest, "ubuntu", ("core",), 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            publish_request = Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/publish",
                data=json.dumps(
                    {"project": "existing", "message": "feat: synchronize local changes"}
                ).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-AI-Build-Up-Token": server.context.token,
                },
            )
            with self.opener.open(publish_request, timeout=15) as response:
                published = json.loads(response.read().decode("utf-8"))
            self.assertTrue(published["ok"], published["output"])
            self.assertFalse(published["project"]["repository"]["dirty"])
            self.assertEqual(published["project"]["repository"]["relation"], "synced")
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()

    def test_add_project_validates_backs_up_and_updates_manifest(self) -> None:
        project, backup = ai_build_up_web.add_project_to_manifest(
            self.manifest,
            {
                "url": "https://github.com/example/my-skill",
                "name": "my-skill",
                "path": "skills/my-skill",
                "branch": "main",
                "platforms": ["ubuntu", "macos"],
                "profiles": ["core"],
                "dependsOn": ["existing"],
                "checkCommand": "bash scripts/configure.sh --check",
                "applyCommand": "bash scripts/configure.sh --install",
            },
        )

        self.assertEqual(project.name, "my-skill")
        self.assertEqual(project.url, "https://github.com/example/my-skill.git")
        self.assertEqual(project.depends_on, ("existing",))
        self.assertEqual(project.check, ("bash", "scripts/configure.sh", "--check"))
        self.assertTrue(backup.is_file())
        self.assertNotIn("my-skill", backup.read_text(encoding="utf-8"))
        loaded = ai_build_up.load_manifest(self.manifest)
        self.assertEqual([item.name for item in loaded.projects], ["existing", "my-skill"])

    def test_invalid_project_does_not_change_manifest(self) -> None:
        original = self.manifest.read_text(encoding="utf-8")
        with self.assertRaises(ai_build_up_web.UserInputError):
            ai_build_up_web.add_project_to_manifest(
                self.manifest,
                {
                    "url": "https://github.com/example/existing",
                    "name": "duplicate-url",
                    "path": "duplicate-url",
                    "platforms": ["all"],
                },
            )
        self.assertEqual(self.manifest.read_text(encoding="utf-8"), original)

    def test_web_server_reports_port_conflicts_as_configuration_errors(self) -> None:
        occupied = ai_build_up_web.create_server(self.manifest, "ubuntu", ("core",), 0)
        try:
            with self.assertRaises(ai_build_up.ConfigError):
                ai_build_up_web.serve_web(
                    self.manifest,
                    "ubuntu",
                    ("core",),
                    occupied.server_address[1],
                )
        finally:
            occupied.server_close()

    def test_web_api_serves_ui_requires_token_and_adds_project(self) -> None:
        server = ai_build_up_web.create_server(self.manifest, "ubuntu", ("core",), 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with self.opener.open(f"{base_url}/", timeout=5) as response:
                page = response.read().decode("utf-8")
                content_security_policy = response.headers["Content-Security-Policy"]
            self.assertIn("工作环境控制台", page)
            self.assertNotIn("__API_TOKEN__", page)
            self.assertIn("default-src 'self'", content_security_policy)

            invalid_host = Request(f"{base_url}/api/state", headers={"Host": "example.invalid"})
            with self.assertRaises(HTTPError) as context:
                self.opener.open(invalid_host, timeout=5)
            self.assertEqual(context.exception.code, 403)
            context.exception.close()

            with self.opener.open(f"{base_url}/api/state", timeout=5) as response:
                state = json.loads(response.read().decode("utf-8"))["state"]
            self.assertEqual(state["platform"], "ubuntu")
            self.assertEqual(state["workspace"]["name"], "AI Build Up")
            self.assertEqual(state["projects"][0]["status"]["kind"], "missing")
            self.assertFalse(state["projects"][0]["repository"]["available"])

            check_all_request = Request(
                f"{base_url}/api/check-all",
                data=b"{}",
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-AI-Build-Up-Token": server.context.token,
                },
            )
            with self.opener.open(check_all_request, timeout=15) as response:
                checked = json.loads(response.read().decode("utf-8"))
            self.assertFalse(checked["ok"])
            self.assertEqual([item["command"] for item in checked["checks"]], ["doctor", "status", "verify"])
            self.assertIn("AI Build Up 主仓库", checked["output"])
            self.assertIn("环境检查", checked["output"])
            self.assertIn("仓库状态", checked["output"])
            self.assertIn("配置验证", checked["output"])

            body = json.dumps(
                {
                    "url": "https://github.com/example/new-repo",
                    "name": "new-repo",
                    "path": "new-repo",
                    "branch": "main",
                    "platforms": ["all"],
                    "profiles": ["core"],
                }
            ).encode("utf-8")
            unauthorized = Request(
                f"{base_url}/api/projects",
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(HTTPError) as context:
                self.opener.open(unauthorized, timeout=5)
            self.assertEqual(context.exception.code, 403)
            context.exception.close()

            authorized = Request(
                f"{base_url}/api/projects",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-AI-Build-Up-Token": server.context.token,
                },
            )
            with self.opener.open(authorized, timeout=5) as response:
                added = json.loads(response.read().decode("utf-8"))
            self.assertTrue(added["ok"])
            self.assertEqual(added["project"]["name"], "new-repo")

            run_body = json.dumps({"command": "status", "projects": ["new-repo"]}).encode("utf-8")
            run_request = Request(
                f"{base_url}/api/run",
                data=run_body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-AI-Build-Up-Token": server.context.token,
                },
            )
            with self.opener.open(run_request, timeout=10) as response:
                result = json.loads(response.read().decode("utf-8"))
            self.assertFalse(result["ok"])
            self.assertEqual(result["exitCode"], 1)
            self.assertIn("clone required", result["output"])
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()


if __name__ == "__main__":
    unittest.main()
