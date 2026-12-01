"""Exercise a clean source distribution via its shipped launcher and HTTP endpoints."""

import argparse
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


def verify(root: Path, expected_version: str | None) -> None:
    launcher = str(root / "ai-build-up")
    version = subprocess.check_output([launcher, "--version"], cwd=root, text=True).strip()
    if not re.fullmatch(r"AI Build Up \d+\.\d+\.\d+", version):
        raise ValueError(f"Unexpected CLI version: {version}")
    if expected_version and version != f"AI Build Up {expected_version}":
        raise ValueError(f"Version mismatch: {version}, expected {expected_version}")
    subprocess.run([launcher, "plan"], cwd=root, check=True, stdout=subprocess.DEVNULL)
    wsl_plan = subprocess.check_output([launcher, "--platform", "wsl-ubuntu", "plan"], cwd=root, text=True)
    if "bootstrap-wsl-ai-dev" not in wsl_plan:
        raise ValueError("The WSL plan is missing its platform-specific project")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    opener = build_opener(ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    server = subprocess.Popen([launcher, "web", "--port", str(port)], cwd=root,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        deadline = time.monotonic() + 15
        while True:
            if server.poll() is not None:
                raise RuntimeError(f"Launcher exited: {server.communicate()[0]}")
            try:
                with opener.open(base + "/", timeout=2) as response:
                    if b"/skills" not in response.read():
                        raise ValueError("Missing skill dashboard navigation")
                break
            except URLError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

        for page in ("/skills", "/manual.html", "/app.js", "/styles.css", "/skills.js", "/skills.css", "/skill-contour.webp"):
            with opener.open(base + page, timeout=5) as response:
                if not response.read():
                    raise ValueError(f"Empty distribution asset: {page}")
        for route, key in (("/api/state", "state"), ("/api/skills", "items")):
            with opener.open(base + route, timeout=30) as response:
                payload = json.load(response)
                if not payload.get("ok") or key not in payload:
                    raise ValueError(f"Unexpected response from {route}")
    finally:
        server.terminate()
        server.communicate(timeout=10)
    print(f"{version}: launcher, platform plan, both dashboards, manual, assets and APIs passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--expected-version")
    args = parser.parse_args()
    verify(args.root.resolve(), args.expected_version)
