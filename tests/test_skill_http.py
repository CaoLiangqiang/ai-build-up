import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import ai_build_up_web as web
from skill_runtime import SkillCenter


class SkillHttpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        manager = self.home / "code/manager"
        manager.mkdir(parents=True)
        self.manifest = manager / "projects.toml"
        self.manifest.write_text('version=1\n[[projects]]\nname="sample"\npath="repos/sample"\nurl="https://example.invalid/sample"\n')
        self.server = web.create_server(self.manifest, "macos", ("core",))
        self.center = SkillCenter(self.manifest, home=self.home)
        self.server.context.skills = lambda: self.center
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path):
        with urlopen(self.url + path) as response:
            return response.read()

    def post(self, path, payload, token=True):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-AI-Build-Up-Token"] = self.server.context.token
        req = Request(self.url + path, data=json.dumps(payload).encode(), headers=headers)
        with urlopen(req) as response:
            return json.load(response)

    def test_project_override_and_actual_skill_host_are_identified(self):
        with patch("ai_build_up.detect_platform", return_value="wsl-ubuntu"):
            projects = json.loads(self.get("/api/state"))["state"]
            skills = json.loads(self.get("/api/skills"))
        self.assertEqual(projects["platform"], "macos")
        self.assertEqual(skills["platform"], "wsl-ubuntu")

    def test_project_checks_run_reviewed_manifest_commands(self):
        repo = self.manifest.parent / "repos/sample"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://example.invalid/sample"], check=True)
        with self.manifest.open("a") as manifest:
            manifest.write('check=["touch", "check-ran"]\n')
        self.get("/api/state")
        self.assertFalse((repo / "check-ran").exists())
        checked = self.post("/api/check-all", {})
        self.assertIn("verify", [result["command"] for result in checked["checks"]])
        self.assertTrue((repo / "check-ran").is_file())
        self.assertIn("含项目检查脚本".encode(), self.get("/"))

    def test_navigation_inventory_and_authentication(self):
        self.assertIn(b"/skills", self.get("/"))
        self.assertIn(self.server.context.token.encode(), self.get("/skills"))
        for asset in ("/skills.css", "/skills.js", "/skill-contour.webp"):
            self.assertGreater(len(self.get(asset)), 100)
        payload = json.loads(self.get("/api/skills"))
        self.assertEqual(payload["items"], [])
        self.assertFalse(payload["schedule"]["enabled"])
        self.assertFalse(self.center.state_dir.exists())
        with self.assertRaises(HTTPError) as caught:
            self.post("/api/skills/run", {"id": "sample"}, token=False)
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()
        self.assertFalse(self.center.state_dir.exists())

    def test_research_result_visible_in_durable_history(self):
        root = self.home / "external sources/research"
        repo = root / "category/example"
        repo.mkdir(parents=True)
        config = self.home / ".config/ai-build-up/skill-roots.toml"
        config.parent.mkdir(parents=True)
        config.write_text(f'version = 1\n[discovery]\nresearch_roots = [{json.dumps(str(root))}]\n')
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c",
                        "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "initial"], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(repo)], check=True)
        row = json.loads(self.get("/api/skills"))["items"][0]
        result = self.post("/api/skills/run", {"id": row["id"]})
        self.assertTrue(result["ok"], result)
        history = json.loads(self.get("/api/skills"))["history"]
        self.assertEqual(history[0]["name"], "example")
        self.assertIn("一致", history[0]["message"])
