"""Transactional updates for globally installed ``skills`` packages.

This provider deliberately does not run ``skills update`` against the user's
HOME: that command can update every entry in its lock.  It fetches one trusted
source into a disposable HOME, validates the result, then replaces only the
enrolled canonical directory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from skill_sources import external_lock_path, source_identity


_TRANSACTION_DIR = "skill-package-transactions"
_CLI_VERSION = "1.9.0"
_TIMEOUT_SECONDS = 90
_NODE_MINIMUM = (22, 20, 0)
_PORTABLE_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")


def enroll(item: Mapping[str, Any], home: Path) -> dict[str, Any]:
    """Capture a managed package's exact on-disk and lock-file baseline.

    Enrollment is intentionally the only operation that can discard a
    committed transaction backup.  It is the explicit confirmation path for a
    replacement which committed before the caller persisted its new baseline.
    """
    home = _normal_home(home)
    canonical, aliases = _validate_item(item, home)
    lock_entry = _trusted_lock_entry(item, home)
    baseline = _baseline(item, canonical, aliases, lock_entry)
    return baseline


def update(
    item: Mapping[str, Any], home: Path, private_dir: Path, baseline: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Fetch, validate, and atomically replace a single enrolled package.

    The caller must persist the returned baseline.  A durable committed
    transaction is retained until a later call presents that returned baseline;
    an old baseline is blocked rather than silently overwriting an update whose
    persistence outcome is unknown.
    """
    home = _normal_home(home)
    private_dir = Path(private_dir).expanduser().resolve()
    private_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if private_dir.is_symlink() or not private_dir.is_dir() or private_dir.stat().st_uid != os.geteuid():
        raise ValueError("private package state directory must be a directory")
    _recover_one(home, private_dir, item["id"], preserve_committed=True)
    canonical, aliases = _validate_item(item, home)
    _validate_baseline(item, canonical, aliases, baseline)
    transaction = _transaction_path(private_dir, item["id"])
    committed = _read_json(transaction)
    evidence_note = ""
    if committed and committed.get("state") == "committed":
        expected = committed.get("newBaseline")
        acknowledged = isinstance(expected, dict) and _json_hash(expected) == _json_hash(dict(baseline))
        reenrolled = not baseline.get("transaction") and baseline.get("contentHash") == _directory_hash(canonical)
        if not acknowledged and not reenrolled:
            raise ValueError("上一次包替换已提交但新基线未确认，请重新纳管后再更新。")
        if acknowledged:
            _finish_committed(transaction, committed)
        else:
            evidence_note = f"；已保留旧事务证据：{_archive_journal(transaction)}"
    elif committed and committed.get("state") == "reconciliation-required":
        reenrolled = not baseline.get("transaction") and baseline.get("contentHash") == _directory_hash(canonical)
        if not reenrolled:
            raise ValueError(f"该包有待人工核对的事务：{transaction}；{committed.get('reason', '请重新纳管后重试。')}")
        evidence_note = f"；已保留旧事务证据：{_archive_journal(transaction)}"

    # Re-read the trusted entry before network activity and once more before
    # the swap.  Other lock entries may change; the selected entry may not.
    lock_entry = _trusted_lock_entry(item, home)
    if _json_hash(lock_entry) != baseline.get("lockEntryHash"):
        raise ValueError("该包的安装记录已变化，请重新纳管后再更新。")
    if _directory_hash(canonical) != baseline.get("contentHash"):
        raise ValueError("该包内容已变化，请重新纳管后再更新。")
    if _alias_snapshot(aliases, canonical) != baseline.get("aliases"):
        raise ValueError("该包入口链接已变化，请重新纳管后再更新。")

    stage_root = Path(tempfile.mkdtemp(prefix="ai-build-up-skill-", dir=str(private_dir)))
    try:
        staged, staged_entry = _acquire_to_staging(item, lock_entry, stage_root)
        _validate_staged_package(staged)
        # The interval after the initial drift check matters: an updater must
        # never replace a directory another process changed while downloading.
        if _directory_hash(canonical) != baseline.get("contentHash"):
            raise ValueError("下载期间该包内容已变化，未替换，请重新纳管后重试。")
        if _alias_snapshot(aliases, canonical) != baseline.get("aliases"):
            raise ValueError("下载期间入口链接已变化，未替换，请重新纳管后重试。")
        if _json_hash(_trusted_lock_entry(item, home)) != baseline.get("lockEntryHash"):
            raise ValueError("下载期间安装记录已变化，未替换，请重新纳管后重试。")

        if _directory_hash(staged) == baseline["contentHash"]:
            if _json_hash(_trusted_lock_entry(item, home)) != baseline["lockEntryHash"]:
                raise ValueError("发布后安装记录已变化，未替换技能目录。")
            no_change = _baseline(item, canonical, aliases, lock_entry, staged_entry)
            return (f"{item['name']} 已是最新版本{evidence_note}", no_change)
        replacement = _copy_next_to_target(staged, canonical)
        new_baseline = _baseline_for_hash(item, canonical, baseline["aliases"], lock_entry, staged_entry, _directory_hash(replacement))
        transaction_id = uuid.uuid4().hex
        new_baseline["transaction"] = transaction_id
        backup = canonical.parent / f".{canonical.name}.ai-build-up-old-{transaction_id}"
        quarantine = canonical.parent / f".{canonical.name}.ai-build-up-quarantine-{transaction_id}"
        journal = {
            "version": 1,
            "id": transaction_id,
            "state": "prepared",
            "path": str(canonical),
            "backup": str(backup),
            "replacement": str(replacement),
            "quarantine": str(quarantine),
            "home": str(home),
            "lockPath": str(_lock_path(home)),
            "oldHash": baseline["contentHash"],
            "newHash": new_baseline["contentHash"],
            "newBaseline": new_baseline,
        }
        _write_json(_transaction_path(private_dir, item["id"]), journal)
        try:
            os.replace(canonical, backup)
            journal["state"] = "old-moved"
            _write_json(_transaction_path(private_dir, item["id"]), journal)
            if not _path_has_hash(backup, journal["oldHash"]):
                if not os.path.lexists(canonical):
                    os.replace(backup, canonical)
                    journal["reason"] = f"切换时旧版内容发生变化，已原样恢复到 {canonical}"
                    preserved_path = canonical
                else:
                    journal["reason"] = f"切换时旧版内容发生变化，已保留在 {backup}"
                    preserved_path = backup
                journal["state"] = "reconciliation-required"
                _write_json(_transaction_path(private_dir, item["id"]), journal)
                raise ValueError(f"切换时检测到外部修改，未发布新版本；请核对保留路径：{preserved_path}")
            os.replace(replacement, canonical)
            journal["state"] = "published"
            _write_json(_transaction_path(private_dir, item["id"]), journal)
            if _json_hash(_trusted_lock_entry(item, home)) != baseline["lockEntryHash"]:
                raise ValueError("发布后安装记录已变化，更新未完成，请核对当前目录和保留的事务记录。")
            journal["state"] = "committed"
            _write_json(_transaction_path(private_dir, item["id"]), journal)
        except BaseException:
            _recover_one(home, private_dir, item["id"], preserve_committed=True)
            raise
        return (f"已更新并验证 {item['name']}{evidence_note}", new_baseline)
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def recover(home: Path, private_dir: Path, identifier: str | None = None) -> None:
    """Restore incomplete directory swaps left by a crash or interruption."""
    home = _normal_home(home)
    root = Path(private_dir).expanduser().resolve() / _TRANSACTION_DIR
    if not root.exists():
        return
    paths = [_transaction_path(root.parent, identifier)] if identifier is not None else list(root.glob("*.json"))
    for journal_path in paths:
        journal = _read_json(journal_path)
        if not journal:
            continue
        _recover_journal(home, journal_path, journal, preserve_committed=True)


def has_pending_transaction(private_dir: Path, identifier: str) -> bool:
    """Report whether this provider has retained recovery evidence for one id."""
    try:
        path = _transaction_path(Path(private_dir).expanduser().resolve(), identifier)
        return path.is_file() and not path.is_symlink()
    except (OSError, ValueError):
        return False


def _normal_home(home: Path) -> Path:
    raw = Path(home).expanduser()
    candidate = raw.resolve()
    if raw.is_symlink() or not candidate.is_dir() or candidate.stat().st_uid != os.geteuid():
        raise ValueError("home must be an existing directory owned by the current user")
    return candidate


def _validate_item(item: Mapping[str, Any], home: Path) -> tuple[Path, list[Path]]:
    required = ("id", "name", "path", "aliases", "source", "sourceKey", "kind", "status", "action")
    if any(not item.get(key) for key in required):
        raise ValueError("package item is missing required fields")
    if item["kind"] != "package" or item["action"] != "update":
        raise ValueError("item is not an updatable package")
    name = item["name"]
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError("package name is not a safe directory name")
    raw_path = Path(str(item["path"]))
    expected = home / ".agents" / "skills" / name
    _validate_package_root(home)
    if raw_path != expected:
        raise ValueError("package path is not the expected global package directory")
    if not raw_path.is_absolute() or raw_path.is_symlink() or not raw_path.is_dir():
        raise ValueError("package path must be an existing, non-symlink absolute directory")
    canonical = raw_path.resolve()
    if canonical != raw_path:
        raise ValueError("package path must already be canonical")
    if canonical.parent.is_symlink() or canonical.parent.stat().st_uid != os.geteuid():
        raise ValueError("package path has an unsafe owner or parent directory")
    raw_aliases = item["aliases"]
    if not isinstance(raw_aliases, list) or not raw_aliases:
        raise ValueError("package aliases must be a non-empty list")
    aliases = [Path(str(alias)) for alias in raw_aliases]
    if any(not alias.is_absolute() for alias in aliases) or len(set(aliases)) != len(aliases):
        raise ValueError("package aliases must be unique absolute paths")
    if canonical not in aliases:
        raise ValueError("package aliases must include the canonical package path")
    for alias in aliases:
        if not os.path.lexists(alias):
            raise ValueError(f"package alias is missing: {alias}")
        if alias == canonical:
            continue
        if not alias.is_symlink() or alias.resolve() != canonical:
            raise ValueError(f"package alias does not point to the canonical package: {alias}")
    return canonical, aliases


def _validate_package_root(home: Path) -> None:
    agents = home / ".agents"
    skills = agents / "skills"
    for path in (agents, skills):
        if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.geteuid():
            raise ValueError("global package directory is unsafe")
    _validate_lock_path(home)


def _validate_lock_path(home: Path) -> Path:
    try:
        path = external_lock_path(home)
    except ValueError as exc:
        raise ValueError("global skills lock path is unsafe") from exc
    parents = (path.parent.parent, path.parent)
    if (
        path.is_symlink() or not path.is_file() or path.stat().st_uid != os.geteuid()
        or any(parent.is_symlink() or not parent.is_dir() or parent.stat().st_uid != os.geteuid() for parent in parents)
    ):
        raise ValueError("global skills lock path is unsafe")
    return path


def _lock_path(home: Path) -> Path:
    """Return the selected read-only skills lock path for transaction evidence."""
    try:
        return external_lock_path(home)
    except ValueError as exc:
        raise ValueError("global skills lock path is unsafe") from exc


def _validate_baseline(item: Mapping[str, Any], canonical: Path, aliases: list[Path], baseline: Mapping[str, Any]) -> None:
    if not isinstance(baseline, Mapping) or baseline.get("version") != 1:
        raise ValueError("包纳管基线无效，请重新纳管。")
    expected = {
        "id": item["id"], "path": str(canonical), "sourceKey": item["sourceKey"],
        "aliases": _alias_snapshot(aliases, canonical),
    }
    if any(baseline.get(key) != value for key, value in expected.items()):
        raise ValueError("纳管基线与当前发现的包不一致，请重新纳管。")


def _baseline(item: Mapping[str, Any], canonical: Path, aliases: list[Path], lock_entry: Mapping[str, Any], provider_entry: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return _baseline_for_hash(item, canonical, _alias_snapshot(aliases, canonical), lock_entry, provider_entry or lock_entry, _directory_hash(canonical))


def _baseline_for_hash(item: Mapping[str, Any], canonical: Path, aliases: list[dict[str, str]], lock_entry: Mapping[str, Any], provider_entry: Mapping[str, Any], content_hash: str) -> dict[str, Any]:
    provider = {key: provider_entry.get(key) for key in ("sourceType", "source", "sourceUrl", "sourceBaseUrl", "skillPath", "ref", "skillName", "commit", "skillFolderHash", "wellKnownDigest", "updatedAt") if key in provider_entry}
    revision = str(provider.get("commit") or provider.get("skillFolderHash") or provider.get("wellKnownDigest") or "")
    return {
        "version": 1,
        "id": item["id"],
        "path": str(canonical),
        "sourceKey": item["sourceKey"],
        "contentHash": content_hash,
        "aliases": aliases,
        "lockEntryHash": _json_hash(lock_entry),
        "provider": provider,
        "providerRevision": revision,
    }


def _trusted_lock_entry(item: Mapping[str, Any], home: Path) -> dict[str, Any]:
    lock = _read_json(_validate_lock_path(home))
    if not isinstance(lock, dict) or lock.get("version") != 3 or not isinstance(lock.get("skills"), dict):
        raise ValueError("global skills lock is missing or unsupported")
    entry = lock["skills"].get(item["name"])
    if not isinstance(entry, dict):
        raise ValueError("package is not present in the global skills lock")
    if not supports_provider_entry(str(item["name"]), entry):
        if entry.get("sourceType") == "well-known":
            raise ValueError("well-known package lock entry is not official Feishu metadata")
        if entry.get("sourceType") == "github":
            raise ValueError("GitHub package lock entry is not trusted")
        raise ValueError("only trusted GitHub and official Feishu well-known packages can be updated")
    if item.get("sourceKey") != source_identity(entry):
        raise ValueError("package source identity does not match the global lock")
    return entry


def supports_provider_entry(installed_name: str, entry: Mapping[str, Any]) -> bool:
    """Whether discovery may offer this lock record to the updater.

    Keep this metadata-only so discovery and the updater have the same provider
    gate before either reads a package directory or starts network activity.
    """
    if not _skill_name(installed_name) or not isinstance(entry, Mapping):
        return False
    declared_name = entry.get("skillName")
    if declared_name is not None and not _skill_name(declared_name):
        return False
    source_type = entry.get("sourceType")
    if source_type == "github":
        source = entry.get("source")
        url = entry.get("sourceUrl")
        skill_path = entry.get("skillPath")
        ref = entry.get("ref")
        if not isinstance(source, str) or not isinstance(url, str) or not isinstance(skill_path, str):
            return False
        if (
            not _github_source(source)
            or not _exact_https_url(url, "github.com", f"/{source}.git")
            or not _skill_path(skill_path)
            or (ref is not None and (not isinstance(ref, str) or not _git_ref(ref)))
        ):
            return False
    elif source_type == "well-known":
        source = entry.get("source")
        base = entry.get("sourceBaseUrl")
        url = entry.get("sourceUrl")
        digest = entry.get("wellKnownDigest")
        source_name = str(entry.get("skillName") or installed_name)
        if (
            source != "open.feishu.cn" or not isinstance(base, str) or not isinstance(url, str)
            or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or not _exact_https_url(base, "open.feishu.cn", "/lark-cli/skills/regular")
            or not _exact_https_url(url, "open.feishu.cn", f"/lark-cli/skills/regular/.well-known/agent-skills/{source_name}.tar.gz")
        ):
            return False
    else:
        return False
    return True


def _acquire_to_staging(item: Mapping[str, Any], entry: Mapping[str, Any], stage_root: Path) -> tuple[Path, dict[str, Any]]:
    stage_home = stage_root / "home"
    stage_home.mkdir(mode=0o700)
    source, source_name, extra = _source_for(entry, str(item["name"]))
    environment = _staging_environment(stage_home)
    command = [*_skills_command(environment), "add", source, "-g", "-a", "codex", "-s", source_name, "-y", "--copy", *extra]
    try:
        result = subprocess.run(command, cwd=stage_root, env=environment, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("技能源下载超时，请检查网络后重试。") from exc
    except OSError as exc:
        raise RuntimeError("无法启动受管的 skills 下载器，请检查 Node.js 和 npm 安装。") from exc
    if result.returncode != 0:
        # The installer can include transport or proxy diagnostics.  Do not
        # surface that untrusted output through the web API where it might
        # disclose a credential-bearing URL.
        raise RuntimeError("技能源下载失败，请检查网络和公开来源后重试。")
    staged = stage_home / ".agents" / "skills" / str(item["name"])
    stage_lock = _read_json(stage_home / ".state" / "skills" / ".skill-lock.json")
    installed = stage_lock.get("skills", {}).get(item["name"]) if isinstance(stage_lock, dict) else None
    if not isinstance(installed, dict) or not staged.is_dir() or staged.is_symlink():
        raise RuntimeError("skills reported success but did not install the expected isolated package")
    _validate_staged_lock(entry, installed)
    return staged, installed


def _staging_environment(stage_home: Path) -> dict[str, str]:
    environment = os.environ.copy()
    path_parts = [part for part in environment.get("PATH", "").split(os.pathsep) if part]
    for directory in _PORTABLE_BIN_DIRS:
        if directory not in path_parts:
            path_parts.append(directory)
    environment.update({
        "HOME": str(stage_home), "XDG_CONFIG_HOME": str(stage_home / ".config"),
        "XDG_STATE_HOME": str(stage_home / ".state"), "XDG_CACHE_HOME": str(stage_home / ".cache"),
        "NPM_CONFIG_CACHE": str(stage_home / ".npm"), "NPM_CONFIG_USERCONFIG": str(stage_home / ".npmrc"),
        "NPM_CONFIG_UPDATE_NOTIFIER": "false", "NO_UPDATE_NOTIFIER": "1", "GIT_TERMINAL_PROMPT": "0",
        "PATH": os.pathsep.join(path_parts),
    })
    return environment


def _source_for(entry: Mapping[str, Any], installed_name: str) -> tuple[str, str, list[str]]:
    source_name = str(entry.get("skillName") or installed_name)
    extra: list[str] = []
    if source_name != installed_name:
        extra.extend(["--rename", installed_name])
    if entry["sourceType"] == "well-known":
        return str(entry["sourceBaseUrl"]), source_name, extra
    skill_path = str(entry["skillPath"])
    folder = "" if skill_path == "SKILL.md" else skill_path[:-9].rstrip("/") if skill_path.endswith("/SKILL.md") else skill_path
    source = str(entry["source"]).rstrip("/") + ("/" + folder if folder else "")
    if entry.get("ref"):
        source += "#" + str(entry["ref"])
    return source, source_name, extra


def _skills_command(environment: Mapping[str, str]) -> list[str]:
    """Return a pinned CLI command without trusting a previous npx extraction."""
    path = environment.get("PATH", "")
    node = shutil.which("node", path=path)
    npx = shutil.which("npx", path=path)
    if not node or not npx:
        raise RuntimeError("需要 Node.js >= 22.20.0 和 npm/npx 才能更新发布技能。")
    try:
        result = subprocess.run([node, "--version"], env=dict(environment), text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("无法检测 Node.js；需要 Node.js >= 22.20.0 和 npm/npx。") from exc
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)\s*", result.stdout)
    version = tuple(int(value) for value in match.groups()) if result.returncode == 0 and match else None
    if version is None or version < _NODE_MINIMUM:
        raise RuntimeError("Node.js 版本不受支持；skills@1.9.0 需要 Node.js >= 22.20.0。")
    return [npx, "--yes", f"skills@{_CLI_VERSION}"]


def _validate_staged_lock(expected: Mapping[str, Any], installed: Mapping[str, Any]) -> None:
    if installed.get("sourceType") != expected.get("sourceType"):
        raise RuntimeError("isolated install returned a different source type")
    if expected["sourceType"] == "github":
        if (
            installed.get("source") != expected.get("source")
            or installed.get("sourceUrl") != expected.get("sourceUrl")
            or installed.get("skillPath") != expected.get("skillPath")
            or installed.get("ref") != expected.get("ref")
        ):
            raise RuntimeError("isolated install returned a different GitHub source")
    elif (
        installed.get("source") != expected.get("source")
        or installed.get("sourceBaseUrl") != expected.get("sourceBaseUrl")
        or installed.get("sourceUrl") != expected.get("sourceUrl")
    ):
        raise RuntimeError("isolated install returned a different well-known source")


def _exact_https_url(value: str, hostname: str, path: str) -> bool:
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https" and parsed.hostname == hostname and port is None
        and parsed.username is None and parsed.password is None and not parsed.params
        and not parsed.query and not parsed.fragment and parsed.path == path
    )


def _github_source(value: str) -> bool:
    parts = value.split("/")
    return len(parts) == 2 and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part) for part in parts)


def _skill_path(value: str) -> bool:
    parts = value.split("/")
    return parts[-1:] == ["SKILL.md"] and all(part not in {"", ".", ".."} and "\\" not in part for part in parts)


def _skill_name(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value))


def _git_ref(value: str) -> bool:
    return bool(
        value and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value)
        and ".." not in value and "//" not in value and not value.endswith("/")
    )


def _validate_staged_package(path: Path) -> None:
    if not (path / "SKILL.md").is_file() or path.is_symlink():
        raise RuntimeError("isolated package is not a valid skill directory")
    for candidate in path.rglob("*"):
        if candidate.is_symlink() or not (candidate.is_file() or candidate.is_dir()):
            raise RuntimeError("isolated package contains unsupported filesystem entries")


def _copy_next_to_target(staged: Path, canonical: Path) -> Path:
    replacement = canonical.parent / f".{canonical.name}.ai-build-up-new-{uuid.uuid4().hex}"
    if replacement.exists() or os.path.lexists(replacement):
        raise RuntimeError("transaction replacement path already exists")
    shutil.copytree(staged, replacement, symlinks=False)
    _validate_staged_package(replacement)
    if _directory_hash(staged) != _directory_hash(replacement):
        _remove_path(replacement)
        raise RuntimeError("staged package copy verification failed")
    return replacement


def _alias_snapshot(aliases: Sequence[Path], canonical: Path) -> list[dict[str, str]]:
    snapshot: list[dict[str, str]] = []
    for alias in aliases:
        if alias == canonical:
            if alias.is_symlink() or not alias.is_dir():
                raise ValueError("canonical package path changed type")
            snapshot.append({"path": str(alias), "type": "directory"})
        else:
            if not alias.is_symlink() or alias.resolve() != canonical:
                raise ValueError(f"package alias changed: {alias}")
            snapshot.append({"path": str(alias), "type": "symlink", "target": os.readlink(alias)})
    return snapshot


def _directory_hash(path: Path) -> str:
    if path.is_symlink() or not path.is_dir():
        raise ValueError("package path changed type")
    digest = hashlib.sha256()
    for candidate in sorted(path.rglob("*"), key=lambda value: value.relative_to(path).as_posix()):
        relative = candidate.relative_to(path).as_posix().encode()
        if candidate.is_symlink():
            raise ValueError("package contains a symbolic link")
        mode = stat.S_IMODE(candidate.stat().st_mode)
        if candidate.is_dir():
            digest.update(b"D\0" + relative + b"\0" + str(mode).encode() + b"\0")
        elif candidate.is_file():
            digest.update(b"F\0" + relative + b"\0" + str(mode).encode() + b"\0")
            with candidate.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        else:
            raise ValueError("package contains an unsupported filesystem entry")
    return digest.hexdigest()


def _transaction_path(private_dir: Path, item_id: str) -> Path:
    safe = hashlib.sha256(str(item_id).encode()).hexdigest()
    return private_dir / _TRANSACTION_DIR / f"{safe}.json"


def _recover_one(home: Path, private_dir: Path, item_id: str, *, preserve_committed: bool) -> None:
    path = _transaction_path(private_dir, item_id)
    journal = _read_json(path)
    if journal:
        _recover_journal(home, path, journal, preserve_committed=preserve_committed)


def _finish_committed(path: Path, journal: Mapping[str, Any]) -> None:
    backup = journal.get("backup")
    if not isinstance(backup, str):
        raise RuntimeError("invalid committed package transaction journal")
    backup_path = Path(backup)
    if backup_path.exists() and not _path_has_hash(backup_path, journal.get("oldHash")):
        raise RuntimeError("旧版备份已变化，保留在原处等待人工核对")
    _remove_path(backup_path)
    path.unlink(missing_ok=True)


def _archive_journal(path: Path) -> Path:
    archived = path.with_name(path.stem + ".re-enrolled-" + uuid.uuid4().hex + ".json")
    os.replace(path, archived)
    return archived


def _recover_journal(home: Path, path: Path, journal: Mapping[str, Any], *, preserve_committed: bool) -> None:
    try:
        target = Path(str(journal["path"]))
        backup = Path(str(journal["backup"]))
        replacement = Path(str(journal["replacement"]))
        quarantine = Path(str(journal["quarantine"]))
        state = journal["state"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError(f"invalid package transaction journal: {path}") from exc
    _validate_journal_paths(home, target, backup, replacement, quarantine, journal)
    if state == "committed" and preserve_committed:
        return
    if state == "reconciliation-required":
        return
    if state not in {"prepared", "old-moved", "published"}:
        raise RuntimeError(f"invalid package transaction state: {state}")
    if state == "prepared":
        # A crash can follow canonical -> backup before the state write.  The
        # backup is stronger evidence than the stale journal state.
        if backup.exists():
            _rollback_published(path, journal, target, backup, replacement)
            return
        if replacement.exists() and _path_has_hash(replacement, journal.get("newHash")):
            _remove_path(replacement)
            path.unlink(missing_ok=True)
        else:
            _mark_reconciliation(path, journal, "暂存目录内容已变化，未自动清理")
        return
    if state == "old-moved":
        # A crash can follow replacement -> canonical before the state write.
        # Let the verified layout decide whether it is safe to roll back.
        if backup.exists():
            _rollback_published(path, journal, target, backup, replacement)
        else:
            _mark_reconciliation(path, journal, "发布前旧版备份已变化，未自动覆盖")
        return
    _rollback_published(path, journal, target, backup, replacement)


def _validate_journal_paths(home: Path, target: Path, backup: Path, replacement: Path, quarantine: Path, journal: Mapping[str, Any]) -> None:
    expected_parent = home / ".agents" / "skills"
    lock_path = _lock_path(home)
    if journal.get("home") != str(home) or target.parent != expected_parent or not target.name or journal.get("lockPath") != str(lock_path):
        raise RuntimeError("package transaction journal targets an unexpected location")
    prefix = "." + target.name + ".ai-build-up-"
    if (backup.parent != target.parent or replacement.parent != target.parent or quarantine.parent != target.parent
            or not backup.name.startswith(prefix + "old-") or not replacement.name.startswith(prefix + "new-")
            or not quarantine.name.startswith(prefix + "quarantine-")):
        raise RuntimeError("package transaction journal has unsafe backup paths")
    if target.parent.is_symlink() or not target.parent.is_dir() or target.parent.stat().st_uid != os.geteuid():
        raise RuntimeError("package transaction directory is unsafe")
    for candidate in (target, backup, replacement, quarantine):
        if os.path.lexists(candidate) and (candidate.is_symlink() or not candidate.is_dir() or candidate.stat().st_uid != os.geteuid()):
            raise RuntimeError("package transaction contains an unsafe package path")
    try:
        _validate_lock_path(home)
    except ValueError as exc:
        raise RuntimeError("package transaction lock path is unsafe") from exc


def _rollback_published(path: Path, journal: Mapping[str, Any], target: Path, backup: Path, replacement: Path) -> None:
    quarantine = Path(str(journal["quarantine"]))
    if not backup.exists() or not _path_has_hash(backup, journal.get("oldHash")):
        _mark_reconciliation(path, journal, "旧版备份缺失或已变化，未自动覆盖当前技能")
        return
    if not os.path.lexists(target):
        if quarantine.exists():
            if not _path_has_hash(quarantine, journal.get("newHash")):
                os.replace(quarantine, target)
                _mark_reconciliation(path, journal, "隔离目录不是本次发布内容，已保留")
                return
            _remove_path(quarantine)
        os.replace(backup, target)
        _remove_own_replacement(replacement, journal)
        path.unlink(missing_ok=True)
        return
    if quarantine.exists() or os.path.lexists(quarantine):
        _mark_reconciliation(path, journal, "隔离目录已存在，未自动覆盖当前技能")
        return
    os.replace(target, quarantine)
    if not _path_has_hash(quarantine, journal.get("newHash")):
        os.replace(quarantine, target)
        _mark_reconciliation(path, journal, "当前技能已被外部修改，未自动覆盖")
        return
    os.replace(backup, target)
    _remove_path(quarantine)
    _remove_own_replacement(replacement, journal)
    path.unlink(missing_ok=True)


def _remove_own_replacement(replacement: Path, journal: Mapping[str, Any]) -> None:
    if replacement.exists() and _path_has_hash(replacement, journal.get("newHash")):
        _remove_path(replacement)


def _mark_reconciliation(path: Path, journal: Mapping[str, Any], reason: str) -> None:
    updated = dict(journal)
    updated["state"] = "reconciliation-required"
    updated["reason"] = reason
    _write_json(path, updated)


def _path_has_hash(path: Path, expected: object) -> bool:
    if not isinstance(expected, str):
        return False
    try:
        return _directory_hash(path) == expected
    except (OSError, ValueError):
        return False


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read JSON file: {path}") from exc
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
            json.dump(data, handle, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _json_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
