"""Local-only Web control room for AI Build Up."""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import ai_build_up as core


COMMANDS = ("doctor", "status", "plan", "apply", "refresh", "update", "verify")
FULL_CHECKS = (("doctor", "环境检查"), ("status", "仓库状态"), ("verify", "配置验证"))
MAXIMUM_CHANGES = 200
NAME_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
GITHUB_HTTPS_PATTERN = re.compile(
    r"^https?://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)
GITHUB_SCP_PATTERN = re.compile(
    r"^git@github\.com:(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?$"
)
GITHUB_SSH_PATTERN = re.compile(
    r"^ssh://git@github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?$"
)


class UserInputError(Exception):
    """Raised for an invalid Web form submission."""


def normalize_github_url(value: object) -> tuple[str, str]:
    url = core.require_string(value, "GitHub URL").strip()
    match = GITHUB_HTTPS_PATTERN.fullmatch(url) or GITHUB_SCP_PATTERN.fullmatch(url) or GITHUB_SSH_PATTERN.fullmatch(url)
    if match is None:
        raise UserInputError("请输入 GitHub 仓库首页地址，例如 https://github.com/owner/repo")
    owner = match.group("owner")
    repository = match.group("repo")
    if repository.endswith(".git"):
        repository = repository[:-4]
    return f"https://github.com/{owner}/{repository}.git", repository


def parse_command(value: object, field: str) -> tuple[str, ...] | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} 必须是命令文本")
    try:
        command = tuple(shlex.split(value))
    except ValueError as exc:
        raise UserInputError(f"{field} 无法解析：{exc}") from exc
    if not command:
        return None
    if any("\x00" in part for part in command):
        raise UserInputError(f"{field} 包含无效字符")
    return command


def toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def toml_array(values: tuple[str, ...]) -> str:
    return "[" + ", ".join(toml_string(value) for value in values) + "]"


def manifest_entry(project: dict[str, Any]) -> str:
    lines = [
        "[[projects]]",
        f"name = {toml_string(project['name'])}",
        f"url = {toml_string(project['url'])}",
        f"path = {toml_string(project['path'])}",
        f"branch = {toml_string(project['branch'])}",
        f"platforms = {toml_array(project['platforms'])}",
        f"profiles = {toml_array(project['profiles'])}",
    ]
    if project["depends_on"]:
        lines.append(f"depends_on = {toml_array(project['depends_on'])}")
    if project["check"]:
        lines.append(f"check = {toml_array(project['check'])}")
    if project["apply"]:
        lines.append(f"apply = {toml_array(project['apply'])}")
    return "\n".join(lines) + "\n"


def validate_project_payload(manifest: core.Manifest, payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise UserInputError("请求内容必须是一个项目对象")
    normalized_url, repository = normalize_github_url(payload.get("url"))
    default_name = re.sub(r"[^a-z0-9]+", "-", repository.lower()).strip("-")
    name = str(payload.get("name") or default_name).strip()
    if not NAME_PATTERN.fullmatch(name):
        raise UserInputError("项目标识只能使用小写字母、数字和连字符，最长 64 个字符")

    relative_path = str(payload.get("path") or f"repos/{repository}").strip()
    if not relative_path or Path(relative_path).expanduser().is_absolute():
        raise UserInputError("保存目录必须是相对 projects.toml 的路径")
    branch = str(payload.get("branch") or "main").strip()
    if not branch or any(character.isspace() for character in branch):
        raise UserInputError("分支名称不能为空或包含空格")

    raw_platforms = payload.get("platforms", list(core.SUPPORTED_PLATFORMS))
    if not isinstance(raw_platforms, list) or not raw_platforms:
        raise UserInputError("请至少选择一个适用平台")
    platforms = tuple(str(value) for value in raw_platforms)
    invalid_platforms = set(platforms) - {*core.SUPPORTED_PLATFORMS, "all"}
    if invalid_platforms:
        raise UserInputError(f"不支持的平台：{', '.join(sorted(invalid_platforms))}")

    raw_profiles = payload.get("profiles", list(manifest.default_profiles))
    if not isinstance(raw_profiles, list) or not raw_profiles:
        raise UserInputError("请至少指定一个 Profile")
    profiles = tuple(str(value).strip() for value in raw_profiles)
    if any(not value for value in profiles):
        raise UserInputError("Profile 不能为空")

    raw_dependencies = payload.get("dependsOn", [])
    if not isinstance(raw_dependencies, list):
        raise UserInputError("依赖项目格式无效")
    dependencies = tuple(str(value) for value in raw_dependencies)
    known_names = {project.name for project in manifest.projects}
    unknown_dependencies = set(dependencies) - known_names
    if unknown_dependencies:
        raise UserInputError(f"未知依赖：{', '.join(sorted(unknown_dependencies))}")
    if name in dependencies:
        raise UserInputError("项目不能依赖自己")

    if any(project.name == name for project in manifest.projects):
        raise UserInputError(f"项目标识已存在：{name}")
    if any(core.normalize_remote(project.url) == core.normalize_remote(normalized_url) for project in manifest.projects):
        raise UserInputError("这个 GitHub 仓库已经在清单中")
    resolved_path = (manifest.path.parent / relative_path).resolve()
    if any(project.path == resolved_path for project in manifest.projects):
        raise UserInputError(f"保存目录已被其他项目使用：{relative_path}")

    return {
        "name": name,
        "url": normalized_url,
        "path": relative_path,
        "branch": branch,
        "platforms": platforms,
        "profiles": profiles,
        "depends_on": dependencies,
        "check": parse_command(payload.get("checkCommand"), "检查命令"),
        "apply": parse_command(payload.get("applyCommand"), "应用命令"),
    }


def backup_manifest(path: Path) -> Path:
    user_root = Path(os.environ.get("AI_BUILD_UP_HOME") or os.environ.get("HOME") or str(Path.home()))
    state_root = Path(os.environ.get("XDG_STATE_HOME") or user_root / ".local/state") / "ai-build-up"
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    backup_directory = state_root / "backups" / f"{timestamp}-{os.getpid()}-manifest"
    backup_directory.mkdir(parents=True, exist_ok=False)
    backup_path = backup_directory / path.name
    shutil.copy2(path, backup_path)
    return backup_path


def add_project_to_manifest(path: Path, payload: object) -> tuple[core.Project, Path]:
    manifest = core.load_manifest(path)
    project_data = validate_project_payload(manifest, payload)
    current = manifest.path.read_text(encoding="utf-8")
    candidate_text = current.rstrip() + "\n\n" + manifest_entry(project_data)

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=manifest.path.parent,
            prefix=".projects-",
            suffix=".toml",
            delete=False,
        ) as handle:
            handle.write(candidate_text)
            temporary_path = Path(handle.name)
        temporary_path.chmod(stat.S_IMODE(manifest.path.stat().st_mode))
        core.load_manifest(temporary_path)
        backup_path = backup_manifest(manifest.path)
        os.replace(temporary_path, manifest.path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    updated = core.load_manifest(manifest.path)
    return next(project for project in updated.projects if project.name == project_data["name"]), backup_path


def repository_payload(project: core.Project) -> dict[str, Any]:
    available = core.is_repository(project) and core.remote_matches(project)
    if not available:
        return {
            "available": False,
            "branch": None,
            "branchMatches": False,
            "dirty": False,
            "changeCount": 0,
            "changes": [],
            "changesTruncated": False,
            "ahead": None,
            "behind": None,
            "relation": "unavailable",
        }

    changes = core.working_tree_changes(project)
    counts = core.cached_upstream_counts(project)
    if counts is None:
        ahead = behind = None
        relation = "unknown"
    else:
        ahead, behind = counts
        if ahead == 0 and behind == 0:
            relation = "synced"
        elif ahead > 0 and behind == 0:
            relation = "ahead"
        elif ahead == 0 and behind > 0:
            relation = "behind"
        else:
            relation = "diverged"

    branch = core.current_branch(project)
    return {
        "available": True,
        "branch": branch,
        "branchMatches": branch == project.branch,
        "dirty": bool(changes),
        "changeCount": len(changes),
        "changes": [
            {
                "code": change.code,
                "path": change.path,
                "staged": change.code != "??" and change.code[0] not in {" ", "?"},
                "unstaged": change.code == "??" or change.code[1] not in {" ", "?"},
            }
            for change in changes[:MAXIMUM_CHANGES]
        ],
        "changesTruncated": len(changes) > MAXIMUM_CHANGES,
        "ahead": ahead,
        "behind": behind,
        "relation": relation,
    }


def workspace_payload(manifest: core.Manifest) -> dict[str, Any]:
    root = manifest.path.parent

    def capture(*arguments: str) -> subprocess.CompletedProcess[str]:
        return core.run_capture(("git", "-C", str(root), *arguments))

    top_level = capture("rev-parse", "--show-toplevel")
    try:
        available = top_level.returncode == 0 and Path(top_level.stdout.strip()).resolve() == root.resolve()
    except OSError:
        available = False
    if not available:
        return {
            "name": "AI Build Up",
            "path": ".",
            "absolutePath": str(root),
            "status": {"kind": "blocked", "detail": "总控目录不是独立 Git 仓库"},
            "repository": {
                "available": False,
                "branch": None,
                "dirty": False,
                "changeCount": 0,
                "changes": [],
                "changesTruncated": False,
                "ahead": None,
                "behind": None,
                "relation": "unavailable",
                "origin": None,
                "upstream": None,
            },
            "lastCommit": None,
        }

    branch_result = capture("symbolic-ref", "--quiet", "--short", "HEAD")
    branch = branch_result.stdout.strip() if branch_result.returncode == 0 else None
    origin_result = capture("remote", "get-url", "origin")
    origin = origin_result.stdout.strip() if origin_result.returncode == 0 else None
    upstream_result = capture("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    upstream = upstream_result.stdout.strip() if upstream_result.returncode == 0 else None

    changes_result = capture(
        "-c",
        "core.quotepath=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
    )
    changes = tuple(
        core.WorkingTreeChange(code=line[:2], path=line[3:])
        for line in changes_result.stdout.splitlines()
        if changes_result.returncode == 0 and len(line) >= 4
    )

    ahead = behind = None
    if upstream:
        counts_result = capture("rev-list", "--left-right", "--count", "HEAD...@{upstream}")
        if counts_result.returncode == 0:
            try:
                ahead, behind = (int(value) for value in counts_result.stdout.split())
            except (TypeError, ValueError):
                ahead = behind = None
    if ahead is None or behind is None:
        relation = "unknown"
    elif ahead == 0 and behind == 0:
        relation = "synced"
    elif ahead > 0 and behind == 0:
        relation = "ahead"
    elif ahead == 0 and behind > 0:
        relation = "behind"
    else:
        relation = "diverged"

    detail_parts: list[str] = []
    if branch is None:
        detail_parts.append("当前为 detached HEAD")
    if changes:
        detail_parts.append(f"{len(changes)} 个本地变更")
    relation_details = {
        "unknown": "上游状态未知",
        "ahead": f"本地领先 {ahead} 个提交",
        "behind": f"远端领先 {behind} 个提交",
        "diverged": "本地与远端已经分叉",
    }
    if relation in relation_details:
        detail_parts.append(relation_details[relation])
    status_kind = "ok" if not detail_parts else "attention"
    status_detail = "工作树干净，与缓存上游一致" if not detail_parts else "；".join(detail_parts)

    commit_result = capture("log", "-1", "--format=%h%x00%cI%x00%s")
    last_commit = None
    if commit_result.returncode == 0:
        parts = commit_result.stdout.rstrip("\n").split("\x00", 2)
        if len(parts) == 3:
            last_commit = {"shortHash": parts[0], "date": parts[1], "subject": parts[2]}

    return {
        "name": "AI Build Up",
        "path": ".",
        "absolutePath": str(root),
        "status": {"kind": status_kind, "detail": status_detail},
        "repository": {
            "available": True,
            "branch": branch,
            "dirty": bool(changes),
            "changeCount": len(changes),
            "changes": [
                {
                    "code": change.code,
                    "path": change.path,
                    "staged": change.code != "??" and change.code[0] not in {" ", "?"},
                    "unstaged": change.code == "??" or change.code[1] not in {" ", "?"},
                }
                for change in changes[:MAXIMUM_CHANGES]
            ],
            "changesTruncated": len(changes) > MAXIMUM_CHANGES,
            "ahead": ahead,
            "behind": behind,
            "relation": relation,
            "origin": origin,
            "upstream": upstream,
        },
        "lastCommit": last_commit,
    }


def workspace_check_output(workspace: dict[str, Any]) -> str:
    status = workspace["status"]
    repository = workspace["repository"]
    label = {"ok": "OK", "attention": "ATTENTION", "blocked": "BLOCKED"}.get(status["kind"], "INFO")
    lines = [
        f"[{label:<9}] AI Build Up: {status['detail']}",
        f"[INFO]    路径: {workspace['absolutePath']}",
    ]
    if repository["available"]:
        lines.append(f"[INFO]    分支: {repository['branch'] or 'detached HEAD'}")
        lines.append(f"[INFO]    上游: {repository['upstream'] or '未配置'}")
        if repository["origin"]:
            lines.append(f"[INFO]    远程: {repository['origin']}")
    if workspace["lastCommit"]:
        commit = workspace["lastCommit"]
        lines.append(f"[INFO]    最近提交: {commit['shortHash']} {commit['subject']}")
    return "\n".join(lines)


def repository_diff(project: core.Project) -> tuple[str, bool]:
    if not core.is_repository(project) or not core.remote_matches(project):
        raise UserInputError("这个项目目前不是可检查的 Git 仓库")
    result = core.git_capture(
        project,
        "--no-pager",
        "diff",
        "--no-ext-diff",
        "--no-color",
        "--unified=3",
        "HEAD",
        "--",
    )
    if result.returncode != 0:
        raise UserInputError("无法读取仓库 diff")
    untracked = core.git_capture(project, "ls-files", "--others", "--exclude-standard", "-z")
    untracked_paths = [path for path in untracked.stdout.split("\x00") if path] if untracked.returncode == 0 else []
    content = result.stdout
    if untracked_paths:
        content += "\n--- 未跟踪文件（提交前请单独检查内容）---\n"
        content += "\n".join(f"?? {path}" for path in untracked_paths) + "\n"
    if not content.strip():
        content = "当前没有未提交的内容差异。\n"
    maximum_length = 250_000
    truncated = len(content) > maximum_length
    if truncated:
        content = content[:maximum_length] + "\n\n[diff 已截断；请在终端检查剩余内容]\n"
    return content, truncated


def find_project(manifest: core.Manifest, name: object) -> core.Project:
    if not isinstance(name, str) or not name:
        raise UserInputError("请选择一个项目")
    try:
        return next(project for project in manifest.projects if project.name == name)
    except StopIteration as exc:
        raise UserInputError(f"未知项目：{name}") from exc


def project_payload(project: core.Project, manifest: core.Manifest, platform_name: str) -> dict[str, Any]:
    state = core.repository_state(project)
    return {
        "name": project.name,
        "url": project.url,
        "path": os.path.relpath(project.path, manifest.path.parent),
        "absolutePath": str(project.path),
        "branch": project.branch,
        "platforms": list(project.platforms),
        "profiles": list(project.profiles),
        "dependsOn": list(project.depends_on),
        "hasCheck": project.check is not None,
        "hasApply": project.apply is not None,
        "supported": core.project_supports(project, platform_name),
        "status": {"kind": state.kind, "detail": state.detail},
        "repository": repository_payload(project),
    }


def state_payload(manifest_path: Path, platform_name: str) -> dict[str, Any]:
    manifest = core.load_manifest(manifest_path)
    projects = [project_payload(project, manifest, platform_name) for project in manifest.projects]
    return {
        "platform": platform_name,
        "manifestPath": str(manifest.path),
        "defaultProfiles": list(manifest.default_profiles),
        "workspace": workspace_payload(manifest),
        "projects": projects,
    }


class WebContext:
    def __init__(self, manifest_path: Path, platform_name: str, profiles: tuple[str, ...], web_root: Path) -> None:
        self.manifest_path = manifest_path
        self.platform_name = platform_name
        self.profiles = profiles
        self.web_root = web_root
        self.token = secrets.token_urlsafe(32)
        self.operation_lock = threading.Lock()

    def skills(self):
        from skill_runtime import SkillCenter

        return SkillCenter(self.manifest_path)


class AiBuildUpServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], context: WebContext) -> None:
        self.context = context
        super().__init__(server_address, AiBuildUpHandler)


class AiBuildUpHandler(BaseHTTPRequestHandler):
    server: AiBuildUpServer

    def log_message(self, format_string: str, *args: object) -> None:
        return

    def security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")

    def send_content(self, content: bytes, content_type: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        self.send_response(status)
        self.security_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def send_json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_content(content, "application/json; charset=utf-8", status)

    def send_error_json(self, message: str, status: HTTPStatus) -> None:
        self.send_json({"ok": False, "error": message}, status)

    def host_is_allowed(self) -> bool:
        host = self.headers.get("Host", "").split(":", 1)[0].strip("[]").lower()
        return host in {"127.0.0.1", "localhost", "::1"}

    def do_GET(self) -> None:
        if not self.host_is_allowed():
            self.send_error_json("Invalid host", HTTPStatus.FORBIDDEN)
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            try:
                self.send_json({"ok": True, "state": state_payload(self.server.context.manifest_path, self.server.context.platform_name)})
            except core.ConfigError as exc:
                self.send_error_json(str(exc), HTTPStatus.CONFLICT)
            return

        if parsed.path == "/api/skills":
            try:
                self.send_json({"ok": True, "platform": core.detect_platform(), **self.server.context.skills().state()})
            except (ValueError, RuntimeError, OSError, core.ConfigError) as exc:
                self.send_error_json(str(exc), HTTPStatus.CONFLICT)
            return

        static_files = {
            "/skills.css": ("skills.css", "text/css; charset=utf-8"),
            "/skills.js": ("skills.js", "text/javascript; charset=utf-8"),
            "/skill-contour.webp": ("skill-contour.webp", "image/webp"),
            "/styles.css": ("styles.css", "text/css; charset=utf-8"),
            "/app.js": ("app.js", "text/javascript; charset=utf-8"),
            "/manual.html": ("manual.html", "text/html; charset=utf-8"),
        }
        if parsed.path in {"/", "/skills", "/skills/"}:
            path = self.server.context.web_root / ("index.html" if parsed.path == "/" else "skills.html")
            content = path.read_text(encoding="utf-8").replace("__API_TOKEN__", self.server.context.token).encode("utf-8")
            self.send_content(content, "text/html; charset=utf-8")
            return
        if parsed.path in static_files:
            filename, content_type = static_files[parsed.path]
            path = self.server.context.web_root / filename
            self.send_content(path.read_bytes(), content_type)
            return
        self.send_error_json("Not found", HTTPStatus.NOT_FOUND)

    def valid_write_request(self) -> bool:
        if not self.host_is_allowed():
            return False
        return secrets.compare_digest(self.headers.get("X-AI-Build-Up-Token", ""), self.server.context.token)

    def read_json(self) -> object:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise UserInputError("请求长度无效") from exc
        if not 0 < length <= 65536:
            raise UserInputError("请求内容为空或过大")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UserInputError("请求不是有效 JSON") from exc

    def do_POST(self) -> None:
        if not self.valid_write_request():
            self.send_error_json("Write token is missing or invalid", HTTPStatus.FORBIDDEN)
            return
        if not self.server.context.operation_lock.acquire(blocking=False):
            self.send_error_json("另一项操作仍在执行，请等待完成", HTTPStatus.CONFLICT)
            return
        try:
            payload = self.read_json()
            if self.path in {"/api/skills/run", "/api/skills/enroll", "/api/skills/schedule"}:
                self.handle_skills(payload)
            elif self.path == "/api/run":
                self.handle_run(payload)
            elif self.path == "/api/check-all":
                self.handle_check_all(payload)
            elif self.path == "/api/diff":
                self.handle_diff(payload)
            elif self.path == "/api/publish":
                self.handle_publish(payload)
            elif self.path == "/api/projects":
                self.handle_add_project(payload)
            else:
                self.send_error_json("Not found", HTTPStatus.NOT_FOUND)
        except (UserInputError, core.ConfigError) as exc:
            self.send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            self.send_error_json(f"操作失败：{exc}", HTTPStatus.INTERNAL_SERVER_ERROR)
        finally:
            self.server.context.operation_lock.release()

    def handle_skills(self, payload: object) -> None:
        if not isinstance(payload, dict):
            raise UserInputError("请求必须是 JSON 对象")
        try:
            center = self.server.context.skills()
            if self.path == "/api/skills/schedule":
                result = center.save_schedule(payload.get("enabled"), payload.get("time"), payload.get("ids"))
            else:
                target = payload.get("id")
                if not isinstance(target, str) or not target or len(target) > 128:
                    raise UserInputError("请选择有效的技能")
                result = center.enroll(target) if self.path.endswith("/enroll") else center.run(target)
            self.send_json({"ok": True, **result})
        except ValueError as exc:
            self.send_error_json(str(exc), HTTPStatus.BAD_REQUEST)
        except (RuntimeError, OSError) as exc:
            self.send_error_json(str(exc), HTTPStatus.CONFLICT)

    def run_manager(self, arguments: list[str]) -> dict[str, Any]:
        invocation = [
            sys.executable,
            "-B",
            "-u",
            str(Path(core.__file__).resolve()),
            "--manifest",
            str(self.server.context.manifest_path),
            "--platform",
            self.server.context.platform_name,
        ]
        for profile in self.server.context.profiles:
            invocation.extend(("--profile", profile))
        invocation.extend(arguments)
        try:
            result = subprocess.run(
                invocation,
                cwd=self.server.context.manifest_path.parent,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
                timeout=1800,
            )
            return {"ok": result.returncode == 0, "exitCode": result.returncode, "output": result.stdout}
        except subprocess.TimeoutExpired as exc:
            output = exc.stdout if isinstance(exc.stdout, str) else ""
            return {"ok": False, "exitCode": 124, "output": output + "\n操作超过 30 分钟，已停止等待。"}

    def handle_run(self, payload: object) -> None:
        if not isinstance(payload, dict):
            raise UserInputError("请求内容必须是对象")
        command = payload.get("command")
        if command not in COMMANDS:
            raise UserInputError("未知命令")
        projects = payload.get("projects", [])
        if not isinstance(projects, list) or any(not isinstance(name, str) for name in projects):
            raise UserInputError("项目列表无效")
        if not projects:
            raise UserInputError("请至少选择一个项目")
        self.send_json(self.run_manager([command, *projects]))

    def handle_check_all(self, payload: object) -> None:
        if not isinstance(payload, dict):
            raise UserInputError("请求内容必须是对象")
        manifest = core.load_manifest(self.server.context.manifest_path)
        project_names = [
            project.name
            for project in manifest.projects
            if core.project_supports(project, self.server.context.platform_name)
        ]
        workspace = workspace_payload(manifest)
        sections = [("AI Build Up 主仓库", workspace_check_output(workspace))]
        checks: list[dict[str, Any]] = []
        for command, label in FULL_CHECKS:
            result = self.run_manager([command, *project_names])
            checks.append({"command": command, "label": label, **result})
            sections.append((label, result["output"].strip() or "(没有输出)"))
        ok = workspace["status"]["kind"] == "ok" and all(check["ok"] for check in checks)
        output = "\n\n".join(f"=== {label} ===\n{content}" for label, content in sections)
        self.send_json(
            {
                "ok": ok,
                "exitCode": 0 if ok else 1,
                "output": output,
                "checks": checks,
                "state": state_payload(self.server.context.manifest_path, self.server.context.platform_name),
            }
        )

    def handle_diff(self, payload: object) -> None:
        if not isinstance(payload, dict):
            raise UserInputError("请求内容必须是对象")
        manifest = core.load_manifest(self.server.context.manifest_path)
        project = find_project(manifest, payload.get("project"))
        content, truncated = repository_diff(project)
        self.send_json({"ok": True, "diff": content, "truncated": truncated})

    def handle_publish(self, payload: object) -> None:
        if not isinstance(payload, dict):
            raise UserInputError("请求内容必须是对象")
        manifest = core.load_manifest(self.server.context.manifest_path)
        project = find_project(manifest, payload.get("project"))
        if not core.project_supports(project, self.server.context.platform_name):
            raise UserInputError("这个项目不适用于当前平台")
        message = payload.get("message", "")
        if not isinstance(message, str):
            raise UserInputError("提交说明必须是文本")
        if len(core.working_tree_changes(project)) > MAXIMUM_CHANGES:
            raise UserInputError("变更文件超过 200 个，Web 界面不会在清单未完整展示时发布；请先整理变更")
        result = self.run_manager(["publish", f"--message={message}", project.name])
        refreshed_manifest = core.load_manifest(self.server.context.manifest_path)
        refreshed_project = find_project(refreshed_manifest, project.name)
        result["project"] = project_payload(
            refreshed_project,
            refreshed_manifest,
            self.server.context.platform_name,
        )
        self.send_json(result)

    def handle_add_project(self, payload: object) -> None:
        project, backup_path = add_project_to_manifest(self.server.context.manifest_path, payload)
        self.send_json(
            {
                "ok": True,
                "message": f"已将 {project.name} 加入清单。运行“应用配置”即可克隆。",
                "project": project_payload(project, core.load_manifest(self.server.context.manifest_path), self.server.context.platform_name),
                "backupPath": str(backup_path),
            },
            HTTPStatus.CREATED,
        )


def create_server(manifest_path: Path, platform_name: str, profiles: tuple[str, ...], port: int = 0) -> AiBuildUpServer:
    web_root = Path(__file__).resolve().with_name("web")
    required_assets = ("index.html", "styles.css", "app.js", "manual.html",
                       "skills.html", "skills.css", "skills.js", "skill-contour.webp")
    missing = [name for name in required_assets if not (web_root / name).is_file()]
    if missing:
        raise core.ConfigError(f"Web assets are missing: {', '.join(missing)}")
    context = WebContext(manifest_path.resolve(), platform_name, profiles, web_root)
    return AiBuildUpServer(("127.0.0.1", port), context)


def serve_web(manifest_path: Path, platform_name: str, profiles: tuple[str, ...], port: int) -> int:
    try:
        server = create_server(manifest_path, platform_name, profiles, port)
    except OSError as exc:
        raise core.ConfigError(f"could not start Web control room on port {port}: {exc}") from exc
    actual_port = server.server_address[1]
    print("AI Build Up control room is ready.")
    print(f"Open http://127.0.0.1:{actual_port}")
    print("The server accepts connections from this computer only. Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nControl room stopped.")
    finally:
        server.server_close()
    return 0
