#!/usr/bin/env python3
"""Manage the independent repositories that make up a personal AI workstation."""

from __future__ import annotations

import argparse
import os
import platform as platform_module
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
from urllib.parse import urlparse


VERSION = "0.2.0"
SUPPORTED_PLATFORMS = ("wsl-ubuntu", "ubuntu", "macos")


class ConfigError(Exception):
    """Raised when projects.toml is invalid."""


@dataclass(frozen=True)
class Project:
    name: str
    url: str
    path: Path
    branch: str
    platforms: tuple[str, ...]
    profiles: tuple[str, ...]
    depends_on: tuple[str, ...]
    check: tuple[str, ...] | None
    apply: tuple[str, ...] | None


@dataclass(frozen=True)
class Manifest:
    path: Path
    default_profiles: tuple[str, ...]
    projects: tuple[Project, ...]


@dataclass(frozen=True)
class RepoState:
    kind: str
    detail: str


@dataclass(frozen=True)
class WorkingTreeChange:
    code: str
    path: str


def require_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} must be a non-empty string")
    return value


def string_list(value: object, field: str, *, allow_empty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ConfigError(f"{field} must be an array of non-empty strings")
    if not allow_empty and not value:
        raise ConfigError(f"{field} must not be empty")
    return tuple(value)


def optional_command(value: object, field: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    command = string_list(value, field, allow_empty=False)
    if any("\x00" in part for part in command):
        raise ConfigError(f"{field} must not contain NUL bytes")
    return command


def load_manifest(path: Path) -> Manifest:
    path = path.expanduser().resolve()
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(f"manifest does not exist: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc

    if data.get("version") != 1:
        raise ConfigError("manifest version must be 1")

    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ConfigError("defaults must be a table")
    default_profiles = string_list(defaults.get("profiles", ["core"]), "defaults.profiles", allow_empty=False)

    raw_projects = data.get("projects")
    if not isinstance(raw_projects, list) or not raw_projects:
        raise ConfigError("projects must contain at least one project table")

    projects: list[Project] = []
    names: set[str] = set()
    paths: set[Path] = set()
    root = path.parent
    for index, raw in enumerate(raw_projects):
        field = f"projects[{index}]"
        if not isinstance(raw, dict):
            raise ConfigError(f"{field} must be a table")
        name = require_string(raw.get("name"), f"{field}.name")
        if name in names:
            raise ConfigError(f"duplicate project name: {name}")
        names.add(name)

        relative_path = require_string(raw.get("path"), f"{field}.path")
        candidate = Path(relative_path).expanduser()
        if candidate.is_absolute():
            raise ConfigError(f"{field}.path must be relative to the manifest")
        resolved_path = (root / candidate).resolve()
        git_directory = root / ".git"
        if resolved_path == root or resolved_path == git_directory or git_directory in resolved_path.parents:
            raise ConfigError(f"{field}.path must not target the manager repository")
        if resolved_path in paths:
            raise ConfigError(f"duplicate project path: {relative_path}")
        paths.add(resolved_path)

        project_platforms = string_list(raw.get("platforms", ["all"]), f"{field}.platforms", allow_empty=False)
        invalid_platforms = set(project_platforms) - {*SUPPORTED_PLATFORMS, "all"}
        if invalid_platforms:
            raise ConfigError(f"{field}.platforms contains unsupported values: {', '.join(sorted(invalid_platforms))}")

        projects.append(
            Project(
                name=name,
                url=require_string(raw.get("url"), f"{field}.url"),
                path=resolved_path,
                branch=require_string(raw.get("branch", "main"), f"{field}.branch"),
                platforms=project_platforms,
                profiles=string_list(raw.get("profiles", ["core"]), f"{field}.profiles", allow_empty=False),
                depends_on=string_list(raw.get("depends_on", []), f"{field}.depends_on"),
                check=optional_command(raw.get("check"), f"{field}.check"),
                apply=optional_command(raw.get("apply"), f"{field}.apply"),
            )
        )

    known_names = {project.name for project in projects}
    for project in projects:
        unknown = set(project.depends_on) - known_names
        if unknown:
            raise ConfigError(f"{project.name}.depends_on contains unknown projects: {', '.join(sorted(unknown))}")
        if project.name in project.depends_on:
            raise ConfigError(f"{project.name} cannot depend on itself")

    ordered_projects(projects, {project.name for project in projects})
    return Manifest(path=path, default_profiles=default_profiles, projects=tuple(projects))


def detect_platform() -> str:
    system = platform_module.system()
    if system == "Darwin":
        return "macos"
    if system != "Linux":
        raise ConfigError(f"unsupported operating system: {system or 'unknown'}")

    os_release: dict[str, str] = {}
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                os_release[key] = value.strip().strip('"')
    except OSError:
        pass
    if os_release.get("ID") != "ubuntu":
        raise ConfigError(f"unsupported Linux distribution: {os_release.get('ID', 'unknown')}")

    release = platform_module.release().lower()
    if os.environ.get("WSL_DISTRO_NAME") or "microsoft" in release or "wsl" in release:
        return "wsl-ubuntu"
    return "ubuntu"


def project_supports(project: Project, platform_name: str) -> bool:
    return "all" in project.platforms or platform_name in project.platforms


def ordered_projects(projects: Sequence[Project], selected_names: set[str]) -> list[Project]:
    by_name = {project.name: project for project in projects}
    visiting: set[str] = set()
    visited: set[str] = set()
    result: list[Project] = []

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise ConfigError(f"dependency cycle includes: {name}")
        visiting.add(name)
        project = by_name[name]
        for dependency in project.depends_on:
            if dependency in selected_names:
                visit(dependency)
        visiting.remove(name)
        visited.add(name)
        result.append(project)

    for project in projects:
        if project.name in selected_names:
            visit(project.name)
    return result


def select_projects(
    manifest: Manifest,
    platform_name: str,
    profiles: tuple[str, ...],
    explicit_names: Sequence[str],
    all_profiles: bool,
) -> list[Project]:
    by_name = {project.name: project for project in manifest.projects}
    if explicit_names:
        unknown = set(explicit_names) - set(by_name)
        if unknown:
            raise ConfigError(f"unknown projects: {', '.join(sorted(unknown))}")
        selected = set(explicit_names)
    else:
        selected = {
            project.name
            for project in manifest.projects
            if all_profiles or set(project.profiles).intersection(profiles)
        }

    def add_dependencies(name: str) -> None:
        for dependency in by_name[name].depends_on:
            if dependency not in selected:
                selected.add(dependency)
                add_dependencies(dependency)

    for name in tuple(selected):
        add_dependencies(name)

    unsupported = sorted(name for name in selected if not project_supports(by_name[name], platform_name))
    if explicit_names and unsupported:
        raise ConfigError(f"projects do not support {platform_name}: {', '.join(unsupported)}")
    selected.difference_update(unsupported)
    return ordered_projects(manifest.projects, selected)


def run_capture(command: Sequence[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)


def git_capture(project: Project, *arguments: str) -> subprocess.CompletedProcess[str]:
    return run_capture(("git", "-C", str(project.path), *arguments))


def is_repository(project: Project) -> bool:
    if not project.path.is_dir():
        return False
    result = git_capture(project, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        return False
    try:
        return Path(result.stdout.strip()).resolve() == project.path.resolve()
    except OSError:
        return False


def normalize_remote(url: str) -> str:
    value = url.strip().rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    if "://" not in value and "@" in value and ":" in value:
        user_host, path = value.split(":", 1)
        host = user_host.rsplit("@", 1)[-1].lower()
        return f"{host}/{path.lstrip('/')}"
    parsed = urlparse(value)
    if parsed.hostname:
        return f"{parsed.hostname.lower()}/{parsed.path.lstrip('/')}"
    return value


def remote_matches(project: Project) -> bool:
    result = git_capture(project, "remote", "get-url", "origin")
    return result.returncode == 0 and normalize_remote(result.stdout) == normalize_remote(project.url)


def working_tree_dirty(project: Project) -> bool:
    result = git_capture(project, "status", "--porcelain")
    return result.returncode != 0 or bool(result.stdout.strip())


def working_tree_changes(project: Project) -> tuple[WorkingTreeChange, ...]:
    result = git_capture(
        project,
        "-c",
        "core.quotepath=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
    )
    if result.returncode != 0:
        return ()
    return tuple(
        WorkingTreeChange(code=line[:2], path=line[3:])
        for line in result.stdout.splitlines()
        if len(line) >= 4
    )


def current_branch(project: Project) -> str | None:
    result = git_capture(project, "symbolic-ref", "--quiet", "--short", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else None


def commit_exists(project: Project, revision: str) -> bool:
    return git_capture(project, "rev-parse", "--verify", "--quiet", revision).returncode == 0


def is_ancestor(project: Project, older: str, newer: str) -> bool:
    return git_capture(project, "merge-base", "--is-ancestor", older, newer).returncode == 0


def cached_upstream_counts(project: Project) -> tuple[int, int] | None:
    remote_revision = f"refs/remotes/origin/{project.branch}"
    if not commit_exists(project, remote_revision):
        return None
    result = git_capture(project, "rev-list", "--left-right", "--count", f"HEAD...{remote_revision}")
    if result.returncode != 0:
        return None
    try:
        ahead, behind = (int(value) for value in result.stdout.split())
    except (TypeError, ValueError):
        return None
    return ahead, behind


def repository_state(project: Project) -> RepoState:
    if project.path.is_symlink() and not project.path.exists():
        return RepoState("blocked", "path is a broken symlink")
    if not project.path.exists():
        return RepoState("missing", "clone required")
    if not is_repository(project):
        return RepoState("blocked", "path exists but is not this repository")
    if not remote_matches(project):
        return RepoState("blocked", "origin does not match manifest")

    dirty = working_tree_dirty(project)
    branch = current_branch(project)
    if branch != project.branch:
        detail = f"branch {branch or 'detached HEAD'}; expected {project.branch}"
        return RepoState("attention", detail)

    counts = cached_upstream_counts(project)
    if counts is None:
        return RepoState("attention", "upstream state unknown; run refresh")
    ahead, behind = counts
    if ahead == 0 and behind == 0:
        relation = "synced"
    elif ahead > 0 and behind == 0:
        relation = "ahead of cached upstream"
    elif ahead == 0 and behind > 0:
        relation = "behind cached upstream"
    else:
        relation = "diverged from cached upstream"
    if dirty:
        relation = f"{relation}; local changes present"
    kind = "ok" if relation == "synced" else "attention"
    return RepoState(kind, relation)


def clone_project(project: Project) -> bool:
    if project.path.exists() or project.path.is_symlink():
        if project.path.is_dir() and not project.path.is_symlink() and not any(project.path.iterdir()):
            pass
        else:
            print(f"[BLOCKED] {project.name}: destination already exists: {project.path}")
            return False
    project.path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[CLONE]   {project.name} -> {project.path}")
    result = subprocess.run(
        ("git", "clone", "--branch", project.branch, "--single-branch", project.url, str(project.path)),
        check=False,
    )
    return result.returncode == 0


def ensure_project(project: Project) -> bool:
    if not project.path.exists() and not project.path.is_symlink():
        return clone_project(project)
    if not is_repository(project):
        print(f"[BLOCKED] {project.name}: path exists but is not an independent Git repository")
        return False
    if not remote_matches(project):
        print(f"[BLOCKED] {project.name}: origin does not match the manifest")
        return False
    return True


def run_action(project: Project, label: str, command: tuple[str, ...] | None) -> bool:
    if command is None:
        print(f"[SKIP]    {project.name}: no {label} action")
        return True
    print(f"[{label.upper()}] {project.name}: {' '.join(command)}")
    try:
        result = subprocess.run(command, cwd=project.path, check=False)
    except FileNotFoundError:
        print(f"[FAILED]  {project.name}: command not found: {command[0]}")
        return False
    if result.returncode != 0:
        print(f"[FAILED]  {project.name}: {label} exited with {result.returncode}")
        return False
    return True


def command_doctor(manifest: Manifest, platform_name: str, projects: Sequence[Project]) -> int:
    failures = 0
    print(f"[OK]      platform: {platform_name}")
    print(f"[OK]      manifest: {manifest.path}")
    print(f"[OK]      Python: {platform_module.python_version()}")
    git_path = shutil.which("git")
    if git_path:
        print(f"[OK]      Git: {git_path}")
    else:
        print("[FAILED]  Git is not available")
        failures += 1
    print(f"[OK]      selected projects: {len(projects)}")
    for project in projects:
        if not project.path.exists() and not project.path.is_symlink():
            print(f"[READY]   {project.name}: will clone to {project.path}")
        elif is_repository(project) and remote_matches(project):
            print(f"[OK]      {project.name}: independent repository at {project.path}")
        else:
            print(f"[FAILED]  {project.name}: existing path is not the configured repository")
            failures += 1
    return 1 if failures else 0


def command_plan(projects: Sequence[Project]) -> int:
    for project in projects:
        if project.path.exists() or project.path.is_symlink():
            source = "use existing clone"
        else:
            source = f"clone {project.url} ({project.branch})"
        action = "run apply action" if project.apply else "repository only"
        verification = "run check action" if project.check else "verify repository presence"
        print(f"[PLAN]    {project.name}: {source}; {action}; {verification}")
    return 0


def command_status(projects: Sequence[Project]) -> int:
    attention = 0
    for project in projects:
        state = repository_state(project)
        label = {"ok": "OK", "missing": "MISSING", "blocked": "BLOCKED", "attention": "ATTENTION"}[state.kind]
        print(f"[{label:<9}] {project.name}: {state.detail}")
        if state.kind != "ok":
            attention += 1
    return 1 if attention else 0


def command_apply(projects: Sequence[Project]) -> int:
    failed: set[str] = set()
    for project in projects:
        blocked_dependencies = sorted(set(project.depends_on).intersection(failed))
        if blocked_dependencies:
            print(f"[BLOCKED] {project.name}: failed dependencies: {', '.join(blocked_dependencies)}")
            failed.add(project.name)
            continue
        if not ensure_project(project):
            failed.add(project.name)
            continue
        if working_tree_dirty(project):
            print(f"[LOCAL]   {project.name}: applying the current working tree with local changes")
        if not run_action(project, "apply", project.apply):
            failed.add(project.name)
            continue
        if project.check and not run_action(project, "check", project.check):
            failed.add(project.name)
    return 1 if failed else 0


def command_verify(projects: Sequence[Project]) -> int:
    failed: set[str] = set()
    for project in projects:
        blocked_dependencies = sorted(set(project.depends_on).intersection(failed))
        if blocked_dependencies:
            print(f"[BLOCKED] {project.name}: failed dependencies: {', '.join(blocked_dependencies)}")
            failed.add(project.name)
            continue
        if not project.path.exists() and not project.path.is_symlink():
            print(f"[MISSING] {project.name}: repository has not been cloned")
            failed.add(project.name)
            continue
        if not is_repository(project):
            print(f"[BLOCKED] {project.name}: path is not an independent Git repository")
            failed.add(project.name)
            continue
        if not remote_matches(project):
            print(f"[BLOCKED] {project.name}: origin does not match the manifest")
            failed.add(project.name)
            continue
        if project.check:
            if not run_action(project, "check", project.check):
                failed.add(project.name)
        else:
            print(f"[OK]      {project.name}: repository is present")
    return 1 if failed else 0


def fetch_project(project: Project) -> bool:
    if not project.path.exists() and not project.path.is_symlink():
        print(f"[MISSING] {project.name}: repository has not been cloned")
        return False
    if not is_repository(project):
        print(f"[BLOCKED] {project.name}: path is not an independent Git repository")
        return False
    if not remote_matches(project):
        print(f"[BLOCKED] {project.name}: origin does not match the manifest")
        return False
    branch = current_branch(project)
    if branch != project.branch:
        print(f"[BLOCKED] {project.name}: branch is {branch or 'detached HEAD'}, expected {project.branch}")
        return False

    print(f"[FETCH]   {project.name}")
    fetch = subprocess.run(("git", "-C", str(project.path), "fetch", "--prune", "origin"), check=False)
    if fetch.returncode != 0:
        print(f"[FAILED]  {project.name}: fetch failed")
        return False

    remote_revision = f"refs/remotes/origin/{project.branch}"
    if not commit_exists(project, remote_revision):
        print(f"[BLOCKED] {project.name}: origin/{project.branch} does not exist")
        return False
    print(f"[OK]      {project.name}: refreshed origin/{project.branch}")
    return True


def command_refresh(projects: Sequence[Project]) -> int:
    failed = {project.name for project in projects if not fetch_project(project)}
    return 1 if failed else 0


def update_project(project: Project) -> bool:
    if not project.path.exists() and not project.path.is_symlink():
        return clone_project(project)
    if not fetch_project(project):
        return False
    if working_tree_dirty(project):
        print(f"[BLOCKED] {project.name}: local changes are present; remote state was refreshed")
        return False

    remote_revision = f"refs/remotes/origin/{project.branch}"
    if is_ancestor(project, "HEAD", remote_revision):
        if is_ancestor(project, remote_revision, "HEAD"):
            print(f"[OK]      {project.name}: already up to date")
            return True
        print(f"[UPDATE]  {project.name}: fast-forwarding {project.branch}")
        merge = subprocess.run(
            ("git", "-C", str(project.path), "merge", "--ff-only", remote_revision),
            check=False,
        )
        return merge.returncode == 0
    if is_ancestor(project, remote_revision, "HEAD"):
        print(f"[BLOCKED] {project.name}: local branch is ahead of origin/{project.branch}")
    else:
        print(f"[BLOCKED] {project.name}: local branch diverged from origin/{project.branch}")
    return False


def command_update(projects: Sequence[Project]) -> int:
    failed: set[str] = set()
    for project in projects:
        blocked_dependencies = sorted(set(project.depends_on).intersection(failed))
        if blocked_dependencies:
            print(f"[BLOCKED] {project.name}: failed dependencies: {', '.join(blocked_dependencies)}")
            failed.add(project.name)
            continue
        if not update_project(project):
            failed.add(project.name)
    return 1 if failed else 0


def publish_project(project: Project, message: str) -> bool:
    if not fetch_project(project):
        return False

    counts = cached_upstream_counts(project)
    if counts is None:
        print(f"[BLOCKED] {project.name}: upstream state is unavailable")
        return False
    ahead, behind = counts
    if behind:
        relation = "diverged" if ahead else "behind"
        print(f"[BLOCKED] {project.name}: local branch is {relation}; integrate remote changes first")
        return False

    dirty = working_tree_dirty(project)
    commit_message = message.strip()
    if dirty and not commit_message:
        print(f"[BLOCKED] {project.name}: a commit message is required for uncommitted changes")
        return False
    if len(commit_message) > 500 or "\x00" in commit_message:
        print(f"[BLOCKED] {project.name}: commit message must be at most 500 characters")
        return False

    if dirty:
        if project.check and not run_action(project, "check", project.check):
            print(f"[BLOCKED] {project.name}: project check failed; nothing was committed")
            return False
        print(f"[STAGE]   {project.name}: staging all visible working-tree changes")
        staged = subprocess.run(("git", "-C", str(project.path), "add", "--all"), check=False)
        if staged.returncode != 0:
            print(f"[FAILED]  {project.name}: staging changes failed")
            return False
        print(f"[COMMIT]  {project.name}: {commit_message.splitlines()[0]}")
        committed = subprocess.run(
            ("git", "-C", str(project.path), "commit", "-m", commit_message),
            check=False,
        )
        if committed.returncode != 0:
            print(f"[FAILED]  {project.name}: commit failed; staged files were preserved")
            return False

    counts = cached_upstream_counts(project)
    if counts == (0, 0):
        print(f"[OK]      {project.name}: already synchronized with origin/{project.branch}")
        return True
    if counts is None or counts[1] != 0:
        print(f"[BLOCKED] {project.name}: upstream changed before push")
        return False

    print(f"[PUSH]    {project.name}: publishing {counts[0]} commit(s) to origin/{project.branch}")
    pushed = subprocess.run(
        (
            "git",
            "-C",
            str(project.path),
            "push",
            "origin",
            f"HEAD:refs/heads/{project.branch}",
        ),
        check=False,
    )
    if pushed.returncode != 0:
        print(f"[FAILED]  {project.name}: push failed; local commits were preserved")
        return False
    if not fetch_project(project) or cached_upstream_counts(project) != (0, 0):
        print(f"[FAILED]  {project.name}: remote verification did not match local HEAD")
        return False
    print(f"[OK]      {project.name}: synchronized with origin/{project.branch}")
    return True


def command_publish(projects: Sequence[Project], message: str) -> int:
    if len(projects) != 1:
        print("[BLOCKED] publish requires exactly one project")
        return 1
    return 0 if publish_project(projects[0], message) else 1


def build_parser(default_manifest: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"AI Build Up {VERSION}")
    parser.add_argument("--manifest", type=Path, default=default_manifest, help="manifest path")
    parser.add_argument("--platform", choices=("auto", *SUPPORTED_PLATFORMS), default="auto",
                        help="target platform for project commands; skill maintenance uses the actual host")
    parser.add_argument("--profile", action="append", dest="profiles", help="select a profile; repeatable")
    parser.add_argument("--all-profiles", action="store_true", help="select all projects supported by this platform")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("doctor", "status", "plan", "apply", "refresh", "update", "verify"):
        subparser = subparsers.add_parser(name)
        subparser.add_argument("projects", nargs="*", help="optional project names")
    publish_parser = subparsers.add_parser("publish", help="commit all visible changes and safely push one project")
    publish_parser.add_argument("project", help="project name")
    publish_parser.add_argument("-m", "--message", default="", help="commit message; required when changes exist")
    web_parser = subparsers.add_parser("web", help="start the local Web control room")
    web_parser.add_argument("--port", type=int, default=4318, help="loopback port (default: 4318)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    default_manifest = Path(__file__).resolve().with_name("projects.toml")
    args = build_parser(default_manifest).parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        platform_name = detect_platform() if args.platform == "auto" else args.platform
        profiles = tuple(args.profiles) if args.profiles else manifest.default_profiles
        if args.command == "web":
            if not 1 <= args.port <= 65535:
                raise ConfigError("web port must be between 1 and 65535")
            from ai_build_up_web import serve_web

            return serve_web(manifest.path, platform_name, profiles, args.port)
        if args.command == "publish":
            by_name = {project.name: project for project in manifest.projects}
            if args.project not in by_name:
                raise ConfigError(f"unknown projects: {args.project}")
            project = by_name[args.project]
            if not project_supports(project, platform_name):
                raise ConfigError(f"projects do not support {platform_name}: {project.name}")
            projects = [project]
        else:
            projects = select_projects(manifest, platform_name, profiles, args.projects, args.all_profiles)
        if not projects:
            raise ConfigError("no projects selected")
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    commands = {
        "doctor": command_doctor,
        "status": lambda _manifest, _platform, selected: command_status(selected),
        "plan": lambda _manifest, _platform, selected: command_plan(selected),
        "apply": lambda _manifest, _platform, selected: command_apply(selected),
        "refresh": lambda _manifest, _platform, selected: command_refresh(selected),
        "update": lambda _manifest, _platform, selected: command_update(selected),
        "verify": lambda _manifest, _platform, selected: command_verify(selected),
        "publish": lambda _manifest, _platform, selected: command_publish(selected, args.message),
    }
    return commands[args.command](manifest, platform_name, projects)


if __name__ == "__main__":
    raise SystemExit(main())
