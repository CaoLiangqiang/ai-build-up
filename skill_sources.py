"""Discover local skill installations and run the repository-owned operations."""

import hashlib
import json
import os
import stat
import subprocess
import tomllib
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

import ai_build_up as core


AGENTS = (".agents", ".claude", ".cursor", ".codex")
ROOTS_CONFIG = Path(".config/ai-build-up/skill-roots.toml")


def children(directory):
    try:
        return sorted(directory.iterdir(), key=lambda p: p.name)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return []


def item(name, kind, path, source="", *, aliases=(), key="", action=None,
         status="managed", reason="", revision=""):
    identity = json.dumps([kind, str(path), key], ensure_ascii=False)
    return dict(id=hashlib.sha256(identity.encode()).hexdigest()[:24], name=name,
                kind=kind, path=str(path), source=source, sourceKey=key,
                aliases=sorted(map(str, aliases)), action=action, status=status,
                reason=reason, revision=revision)


def redact_url(value):
    if "://" in value:
        try:
            parsed = urlsplit(value)
            return f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}"
        except ValueError:
            return "远程仓库"
    return value


def git(path, *arguments, check=True, timeout=15):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=8"}
    try:
        proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(path), *arguments],
                              capture_output=True, text=True, errors="replace", env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git 操作超时，请检查网络后重试。") from exc
    if proc.returncode and check:
        raise ValueError(f"Git {arguments[0]} 失败（退出码 {proc.returncode}），请检查仓库状态或远端访问权限。")
    return proc.stdout.strip() if not proc.returncode else ""


def external_lock_path(home):
    """Return the lock location used by ``skills``, rejecting relative XDG state."""
    configured = os.environ.get("XDG_STATE_HOME")
    if configured:
        state_home = Path(configured).expanduser()
        if not state_home.is_absolute():
            raise ValueError("XDG_STATE_HOME must be an absolute path")
        return state_home / "skills" / ".skill-lock.json"
    return Path(home) / ".agents" / ".skill-lock.json"


def tracked_packages(home):
    try:
        lock = external_lock_path(home)
    except ValueError:
        return {}, "XDG_STATE_HOME 必须是绝对路径，无法读取全局安装记录。"
    if not lock.exists():
        return {}, ""
    try:
        info = lock.lstat()
        parents = (lock.parent.parent, lock.parent)
        if (
            stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or any(directory.is_symlink() or not directory.is_dir() or directory.stat().st_uid != os.getuid() for directory in parents)
        ):
            raise ValueError
        contents = json.loads(lock.read_text())
        if not isinstance(contents, dict) or not isinstance(contents.get("skills"), dict):
            raise ValueError
        entries = contents["skills"]
        if not all(isinstance(k, str) and isinstance(v, dict) for k, v in entries.items()):
            raise ValueError
        return entries, ""
    except (OSError, ValueError):
        return {}, f"全局安装记录无法安全读取，请检查 {lock}。"


def source_identity(record):
    fields = ("sourceType", "source", "sourceUrl", "sourceBaseUrl", "skillPath", "ref", "skillName")
    return hashlib.sha256(json.dumps([record.get(k) for k in fields]).encode()).hexdigest()


def user_entries(home):
    aliases = defaultdict(list)
    broken = []
    for agent in AGENTS:
        for entry in children(home / agent / "skills"):
            if entry.name.startswith("."):
                continue
            try:
                target = entry.resolve(strict=True)
            except (OSError, RuntimeError):
                broken.append(item(entry.name, "local", entry, aliases=[entry], status="broken",
                                   reason="入口指向不存在或无法访问的目标，请核对软链接。"))
                continue
            if (target / "SKILL.md").is_file():
                aliases[target].append(entry)
            elif entry.is_symlink() or entry.is_dir():
                broken.append(item(entry.name, "local", entry, aliases=[entry], status="broken",
                                   reason="目录中缺少 SKILL.md，请检查安装。"))
    return aliases, broken


def repo_item(project, target, aliases, status, reason):
    return item(project.name, "git", target, redact_url(project.url), aliases=aliases,
                key=f"{core.normalize_remote(project.url)}@{project.branch}",
                status=status, reason=reason, action="update" if status == "ready" else None,
                revision=git(target, "rev-parse", "--short", "HEAD", check=False) if target.is_dir() else "")


def project_entries(repositories):
    for repo in repositories:
        aliases = defaultdict(list)
        for agent in AGENTS:
            for path in children(repo / agent / "skills"):
                if not path.name.startswith(".") and (path / "SKILL.md").is_file():
                    aliases[path.resolve()].append(path)
        for target, entries in aliases.items():
            yield item(target.name, "project", target, repo.name, aliases=entries, key=str(repo),
                       reason="随项目提交维护，可在所属仓库中审阅和更新。")


def configured_roots(home):
    """Return explicitly configured project and research discovery roots.

    A present configuration intentionally controls both lists: an omitted list is
    empty, so developers can enable project or research discovery independently.
    """
    config_path = home / ROOTS_CONFIG
    if not config_path.exists():
        return (), (), ""
    try:
        if not config_path.is_file():
            raise ValueError("配置路径不是常规文件")
        with config_path.open("rb") as handle:
            data = tomllib.load(handle)
        if data.get("version") != 1:
            raise ValueError("version 必须为 1")
        discovery = data.get("discovery", {})
        if not isinstance(discovery, dict):
            raise ValueError("[discovery] 必须是表")

        def paths(field):
            values = discovery.get(field, [])
            if not isinstance(values, list) or any(not isinstance(value, str) or not value.strip()
                                                    for value in values):
                raise ValueError(f"discovery.{field} 必须是非空字符串数组")
            result = []
            for value in values:
                if "\x00" in value:
                    raise ValueError(f"discovery.{field} 不能包含 NUL")
                if value.startswith("~") and value not in ("~",) and not value.startswith("~/"):
                    raise ValueError(f"discovery.{field} 只接受 ~/ 路径，不接受其他用户目录")
                path = Path(value)
                if path.parts and path.parts[0] == "~":
                    path = home.joinpath(*path.parts[1:])
                if not path.is_absolute():
                    raise ValueError(f"discovery.{field} 只接受绝对路径或 ~/ 路径")
                result.append(path.resolve(strict=False))
            return tuple(result)

        return paths("project_roots"), paths("research_roots"), ""
    except (OSError, RuntimeError, ValueError) as exc:
        return (), (), f"技能发现配置无法读取（{exc}）；未扫描额外目录。"


def repositories(roots):
    """Discover Git worktrees within a deliberately shallow, deduplicated scope."""
    seen = set()

    def emit(candidate):
        if candidate.is_symlink() or not candidate.is_dir() or not (candidate / ".git").exists():
            return None
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return None
        if resolved in seen:
            return None
        seen.add(resolved)
        return resolved

    for root in roots:
        root = Path(root)
        direct = emit(root)
        if direct is not None:
            yield direct
        for group in children(root):
            if group.name.startswith(".") or group.name in {"node_modules", "__pycache__"}:
                continue
            direct = emit(group)
            if direct is not None:
                yield direct
                continue
            if not group.is_symlink() and group.is_dir():
                for repository in children(group):
                    resolved = emit(repository)
                    if resolved is not None:
                        yield resolved


def bundled_entries(home):
    system = home / ".codex/skills/.system"
    for path in children(system):
        if (path / "SKILL.md").is_file():
            yield item(path.name, "plugin", path, "Codex 系统", reason="由 Codex 管理版本。")
    for channel in children(home / ".codex/plugins/cache"):
        for plugin in children(channel):
            for version in children(plugin):
                for path in children(version / "skills"):
                    if (path / "SKILL.md").is_file():
                        yield item(path.name, "plugin", path, plugin.name, revision=version.name,
                                   reason="本机插件缓存；启用情况和升级由宿主管理。")


def inventory(manifest_path, home):
    manifest = core.load_manifest(manifest_path)
    package_root = home / ".agents/skills"
    packages, lock_error = tracked_packages(home)
    # Deliberately local: skill_packages imports source_identity from here.
    from skill_packages import supports_provider_entry

    aliases, rows = user_entries(home)
    installed = {target.name: target for target in aliases if target.parent == package_root}
    expected = {}
    projects = [p for p in manifest.projects if core.project_supports(p, core.detect_platform())]
    project_roots, research_roots, roots_error = configured_roots(home)
    for project in projects:
        target = project.path
        if not (target / "SKILL.md").is_file():
            continue
        expected[project.name] = target
        links = aliases.pop(target, [])
        entry = package_root / project.name
        if entry not in links and (entry.exists() or entry.is_symlink() or project.apply):
            rows.append(repo_item(project, target, links, "drift",
                                  "项目清单期望用户入口链接到此仓库。先比较副本，再从项目控制台应用该项目配置。"))
        elif not core.is_repository(project) or not core.remote_matches(project):
            rows.append(repo_item(project, target, links, "conflict", "远程地址或 Git 根目录与清单不符。"))
        else:
            rows.append(repo_item(project, target, links, "ready", f"跟踪 {project.branch}，更新前检查本地修改。" if links else "仅维护清单内的源码仓库，尚未登记用户安装入口。"))
    for target, entries in aliases.items():
        name = target.name
        canonical_entry = package_root / name
        record = packages.get(name) if target.parent == package_root and canonical_entry in entries else None
        if record is not None:
            source = redact_url(str(record.get("source", "")))
            supported = supports_provider_entry(name, record)
            conflict = name in expected
            status = "conflict" if conflict else ("ready" if supported else "unmanaged")
            reason = ("该安装副本也由 Git 项目清单管理，请先确定唯一维护方。" if conflict else
                      ("通过已登记的发布来源更新，首次更新前需确认接管当前副本。" if supported else
                       "当前安装来源尚无更新适配器。"))
            rows.append(item(name, "package", target, source, aliases=entries, key=source_identity(record),
                             status=status, reason=reason, action="update" if status == "ready" else None,
                             revision=str(record.get("skillFolderHash") or record.get("wellKnownDigest") or "").
                             removeprefix("sha256:")[:10]))
        else:
            rows.append(item(name, "local", target, aliases=entries, status="unmanaged",
                             reason=lock_error or "保留本地内容。确认发布来源后用原安装器登记，或将维护仓库加入项目清单。"))
    for name, record in packages.items():
        entry = package_root / name
        if name not in installed and not entry.exists() and not entry.is_symlink():
            rows.append(item(name, "package", entry, redact_url(str(record.get("source", ""))),
                             status="missing", reason="安装记录存在，用户目录中缺少同名入口。"))
    if lock_error:
        rows.append(item("全局安装记录", "local", home / ".agents/.skill-lock.json", status="broken", reason=lock_error))
    research = []
    for repo in repositories(research_roots):
        if repo in expected.values():
            continue
        research.append(repo)
        remote = git(repo, "remote", "get-url", "origin", check=False)
        branch = git(repo, "branch", "--show-current", check=False)
        upstream = git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
        remote_branch = upstream.removeprefix("origin/") if upstream.startswith("origin/") else branch
        supported = bool(remote and remote_branch)
        rows.append(item(repo.name, "research", repo, redact_url(remote), key=f"{redact_url(remote)}@{remote_branch}",
                         status="ready" if supported else "unmanaged", action="check" if supported else None,
                         reason=f"只读比较远端分支 {remote_branch} 与本地 HEAD。" if supported else "缺少 origin 或跟踪分支。",
                         revision=git(repo, "rev-parse", "--short", "HEAD", check=False)))
    repos = {manifest_path.parent, *(p.path for p in projects), *research, *repositories(project_roots)}
    rows.extend(project_entries(sorted(repos)))
    rows.extend(bundled_entries(home))
    if roots_error:
        rows.append(item("技能发现配置", "local", home / ROOTS_CONFIG, status="broken", reason=roots_error))
    return sorted(rows, key=lambda r: (r["name"].casefold(), r["kind"], r["path"]))


def operate(row, manifest_path, home):
    # Re-resolve identity and permission from disk after taking the runtime lock.
    current = next((r for r in inventory(manifest_path, home) if r["id"] == row["id"]), None)
    if not current or not current["action"] or current["aliases"] != row["aliases"]:
        raise ValueError("入口或来源发生变化，请刷新清单。")
    path = Path(current["path"])
    if current["kind"] == "research":
        branch = current["sourceKey"].rsplit("@", 1)[1]
        remote = git(path, "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}", timeout=45).split()
        local = git(path, "rev-parse", "HEAD")
        if not remote:
            raise ValueError("未找到远端分支。")
        return (f"与远端一致 · {local[:10]}" if remote[0] == local else
                f"本地 {local[:10]} 与远端 {remote[0][:10]} 不同；研究仓库已保留原状。")
    if current["kind"] != "git" or not path.is_relative_to(home.resolve()) or path.stat().st_uid != os.getuid():
        raise ValueError("此来源不在允许的 Git 更新范围内。")
    project = next(p for p in core.load_manifest(manifest_path).projects if p.path == path)
    if core.current_branch(project) != project.branch or core.working_tree_dirty(project):
        raise ValueError("分支与清单不符或有本地改动，本次未更新。")
    before = git(path, "rev-parse", "HEAD")
    git(path, "fetch", "--no-tags", "origin", f"refs/heads/{project.branch}", timeout=90)
    revision = git(path, "rev-parse", "FETCH_HEAD")
    if before != revision:
        if not core.is_ancestor(project, before, revision):
            raise ValueError("本地分支领先或已分叉，需要人工处理。")
        if git(path, "rev-parse", "HEAD") != before or core.working_tree_dirty(project) or core.current_branch(project) != project.branch:
            raise ValueError("更新期间工作区发生变化，本次已停止。")
        marker = git(path, "ls-tree", revision, "--", "SKILL.md")
        if not marker.startswith(("100644 blob ", "100755 blob ")):
            raise ValueError("候选版本缺少常规 SKILL.md 文件，已保留当前版本。")
        git(path, "merge", "--ff-only", revision)
    if (git(path, "rev-parse", "HEAD") != revision or not (path / "SKILL.md").is_file()
            or any(Path(alias).resolve() != path for alias in current["aliases"])):
        raise ValueError("Git 已执行，生效入口校验失败，请检查仓库。")
    return f"已核验{'生效入口' if current['aliases'] else '源码仓库'} · {before[:10]} → {revision[:10]}"
