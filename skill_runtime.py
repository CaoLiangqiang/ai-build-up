"""Persistent local runtime for the Skill Center.

The runtime intentionally owns no discovery or provider behaviour.  It keeps the
small amount of local state needed to make those providers safe to expose from
both the web process and an unattended launchd job.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
import plistlib
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any


STATE_VERSION = 1
HISTORY_LIMIT = 200
LAUNCH_LABEL = "com.ai-build-up.skill-center"
LAUNCH_PATH = "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class SkillRuntimeError(RuntimeError):
    """An operation could not be safely completed."""


class SkillRuntimeBusy(SkillRuntimeError):
    """Another web request or scheduled tick owns the runtime lock."""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _empty_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "schedule": {"enabled": False, "time": "10:00", "ids": [], "loaded": False},
        "enrolled": {},
        "history": [],
    }


class SkillCenter:
    """Coordinates discovered skill objects, persistent state, and launchd.

    ``home`` and ``system_executor`` are deliberate dependency-injection seams
    for isolated tests.  Production callers should use the defaults: the home
    directory is read from the current account record, not from ``$HOME``.
    """

    def __init__(
        self,
        manifest_path: Path,
        *,
        home: Path | None = None,
        system_executor: Callable[[list[str]], object] | None = None,
        inventory: Callable[[Path, Path], list[dict[str, Any]]] | None = None,
        operate: Callable[[dict[str, Any], Path, Path], str] | None = None,
        enroll_package: Callable[[dict[str, Any], Path], dict[str, Any]] | None = None,
        update_package: Callable[[dict[str, Any], Path, Path, object], tuple[str, object]] | None = None,
        recover_packages: Callable[[Path, Path, str], object] | None = None,
    ) -> None:
        self.manifest_path = Path(manifest_path).resolve()
        self._injected_home = home is not None
        if home is not None:
            injected_home = Path(home).expanduser()
            if injected_home.is_symlink():
                raise SkillRuntimeError("测试 Home 目录不能是符号链接")
            self.home = injected_home.resolve()
        else:
            self.home = self._production_home()
        self.uid = os.getuid()
        self._system_executor = system_executor
        self._inventory_provider = inventory
        self._operate_provider = operate
        self._enroll_package_provider = enroll_package
        self._update_package_provider = update_package
        self._recover_packages_provider = recover_packages
        self.state_dir = self.home / ".local" / "state" / "ai-build-up" / "skill-center"
        self.state_path = self.state_dir / "state.json"
        self.lock_path = self.state_dir / "runtime.lock"
        self.private_dir = self.state_dir / "packages"
        self.launch_path = self.home / "Library" / "LaunchAgents" / f"{LAUNCH_LABEL}.plist"

    @staticmethod
    def _production_home() -> Path:
        uid = os.getuid()
        if uid == 0 or os.geteuid() != uid:
            raise SkillRuntimeError("Skill Center 只能由当前的非 root 登录用户运行")
        try:
            account = pwd.getpwuid(uid)
        except KeyError as exc:
            raise SkillRuntimeError("无法取得当前登录用户的系统账户记录") from exc
        configured_home = Path(account.pw_dir).expanduser()
        if configured_home.is_symlink():
            raise SkillRuntimeError("当前用户的 Home 目录不能是符号链接")
        home = configured_home.resolve()
        if not home.is_dir() or home.stat().st_uid != uid:
            raise SkillRuntimeError("当前用户的 Home 目录无效或不归当前用户所有")
        supplied_home = os.environ.get("HOME")
        if supplied_home and Path(supplied_home).expanduser().resolve() != home:
            raise SkillRuntimeError("HOME 与当前系统账户记录不一致，拒绝使用可能被冒用的目录")
        return home

    def _check_owned_directory(self, path: Path, *, create: bool) -> None:
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise SkillRuntimeError(f"不安全的状态目录：{path}")
            if info.st_uid != self.uid:
                raise SkillRuntimeError(f"状态目录不归当前用户所有：{path}")
            if info.st_mode & 0o022:
                raise SkillRuntimeError(f"状态目录对其他用户可写：{path}")
            return
        if not create:
            return
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
        path.chmod(0o700)

    def _ensure_state_directory(self) -> None:
        # Validate each existing parent that we control; creating the final
        # directory is enough for a normal per-user home layout.
        root = self.home / ".local"
        if root.exists():
            self._check_owned_directory(root, create=False)
        state = root / "state"
        if state.exists():
            self._check_owned_directory(state, create=False)
        app = state / "ai-build-up"
        if app.exists():
            self._check_owned_directory(app, create=False)
        for directory in (root, state, app, self.state_dir):
            self._check_owned_directory(directory, create=True)

    def _read_disk_state(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return _empty_state()
        info = self.state_path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise SkillRuntimeError("状态文件不是普通文件")
        if info.st_uid != self.uid or info.st_mode & 0o077:
            raise SkillRuntimeError("状态文件权限不安全")
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SkillRuntimeError("无法读取 Skill Center 状态文件") from exc
        if not isinstance(loaded, dict):
            raise SkillRuntimeError("Skill Center 状态文件格式无效")
        state = _empty_state()
        if isinstance(loaded.get("schedule"), dict):
            state["schedule"].update(loaded["schedule"])
        if isinstance(loaded.get("enrolled"), dict):
            state["enrolled"] = loaded["enrolled"]
        if isinstance(loaded.get("history"), list):
            state["history"] = loaded["history"][-HISTORY_LIMIT:]
        return state

    def _write_disk_state(self, state: dict[str, Any]) -> None:
        self._ensure_state_directory()
        payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        descriptor, temporary_name = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=self.state_dir)
        temporary_path = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self.state_path)
            self.state_path.chmod(0o600)
        finally:
            if descriptor != -1:
                os.close(descriptor)
            temporary_path.unlink(missing_ok=True)

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self._ensure_state_directory()
        descriptor = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SkillRuntimeBusy("已有技能操作正在运行，请稍后重试") from exc
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _inventory(self) -> list[dict[str, Any]]:
        if self._inventory_provider is not None:
            items = self._inventory_provider(self.manifest_path, self.home)
        else:
            import skill_sources

            items = skill_sources.inventory(self.manifest_path, self.home)
        if not isinstance(items, list):
            raise SkillRuntimeError("技能盘点返回了无效结果")
        return [copy.deepcopy(item) for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)]

    def _operate(self, item: dict[str, Any]) -> str:
        if self._operate_provider is not None:
            return self._operate_provider(item, self.manifest_path, self.home)
        import skill_sources

        return skill_sources.operate(item, self.manifest_path, self.home)

    def _enroll_package(self, item: dict[str, Any]) -> dict[str, Any]:
        if self._enroll_package_provider is not None:
            return self._enroll_package_provider(item, self.home)
        import skill_packages

        return skill_packages.enroll(item, self.home)

    def _update_package(self, item: dict[str, Any], baseline: object) -> tuple[str, object]:
        self._check_owned_directory(self.private_dir, create=True)
        if self._update_package_provider is not None:
            return self._update_package_provider(item, self.home, self.private_dir, baseline)
        import skill_packages

        return skill_packages.update(item, self.home, self.private_dir, baseline)

    def _recover_packages(self, identifier: str) -> None:
        if self._recover_packages_provider is not None:
            self._recover_packages_provider(self.home, self.private_dir, identifier)
            return
        try:
            import skill_packages
        except ModuleNotFoundError:
            return
        skill_packages.recover(self.home, self.private_dir, identifier)

    def _item_payload(self, item: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        payload = copy.deepcopy(item)
        enrollment = state["enrolled"].get(item["id"])
        payload["enrolled"] = isinstance(enrollment, dict)
        if isinstance(enrollment, dict):
            baseline = enrollment.get("baseline", {})
            if isinstance(baseline.get("providerRevision"), str) and baseline["providerRevision"]:
                payload["revision"] = baseline["providerRevision"]
        action = payload.get("action")
        payload["schedulable"] = action in {"update", "check"} and (
            payload.get("kind") != "package"
            or (isinstance(enrollment, dict) and enrollment.get("manualValidated") is True)
        )
        return payload

    def _schedule_payload(self, state: dict[str, Any]) -> dict[str, Any]:
        schedule = copy.deepcopy(state["schedule"])
        schedule["supported"] = sys.platform == "darwin" or self._system_executor is not None
        schedule["label"] = LAUNCH_LABEL
        if not schedule["enabled"] or not schedule["supported"]:
            schedule["loaded"] = False
        else:
            try:
                schedule["loaded"] = self._launch_loaded()[0]
            except SkillRuntimeError as exc:
                schedule["loaded"] = False
                schedule["loadError"] = str(exc)
        return schedule

    def state(self) -> dict[str, Any]:
        """Return a fresh, read-only inventory and the saved local runtime data."""
        # Reads may query launchd. File creation and transaction recovery happen on writes.
        state = self._read_disk_state()
        items = self._inventory()
        # A crash between the two directory moves temporarily hides the installed
        # object. Keep its original identifier addressable by the normal retry action.
        missing = {item["path"]: item for item in items
                   if item.get("kind") == "package" and item.get("status") == "missing"}
        if missing and state["enrolled"]:
            from skill_packages import has_pending_transaction

            for identifier, enrollment in state["enrolled"].items():
                baseline = enrollment.get("baseline", {}) if isinstance(enrollment, dict) else {}
                item = missing.get(baseline.get("path"))
                if item and has_pending_transaction(self.private_dir, identifier):
                    item.update(id=identifier, status="drift", action="update",
                                reason="上次替换尚未完成。重试更新会先恢复已保存的安装事务。")
        return {
            "items": [self._item_payload(item, state) for item in items],
            "schedule": self._schedule_payload(state),
            "history": list(reversed(copy.deepcopy(state["history"]))),
        }

    @staticmethod
    def _history_entry(item: dict[str, Any], trigger: str, status: str, message: str) -> dict[str, str]:
        return {
            "when": _now(),
            "name": str(item.get("name") or item.get("id")),
            "id": str(item.get("id", "")),
            "trigger": trigger,
            "status": status,
            "message": message,
        }

    def _append_history(self, state: dict[str, Any], entry: dict[str, str]) -> None:
        state["history"] = [*state["history"], entry][-HISTORY_LIMIT:]

    @staticmethod
    def _reported_failure(message: object) -> bool:
        if not isinstance(message, str):
            return True
        return message.strip().lower().startswith(("error", "failed", "failure"))

    def enroll(self, identifier: str) -> dict[str, Any]:
        if not isinstance(identifier, str) or not identifier:
            raise SkillRuntimeError("技能 ID 无效")
        with self._lock():
            state = self._read_disk_state()
            item = next((candidate for candidate in self._inventory() if candidate["id"] == identifier), None)
            if item is None:
                raise SkillRuntimeError("找不到指定技能；请刷新后重试")
            if item.get("kind") != "package":
                raise SkillRuntimeError("只有安装器管理的技能可以纳管")
            try:
                enrollment = self._enroll_package(item)
                if not isinstance(enrollment, dict):
                    raise SkillRuntimeError("纳管器返回了无效结果")
                # Keep the provider's baseline verbatim and retain its manual
                # validation separately.  History is bounded, so it cannot be
                # the source of schedule eligibility.
                state["enrolled"][identifier] = {"baseline": enrollment, "manualValidated": False}
                message = str(enrollment.get("message") or "已纳管当前内容基线")
                result = {"ok": True, "message": message, "item": self._item_payload(item, state)}
                self._append_history(state, self._history_entry(item, "enroll", "success", message))
            except Exception as exc:
                message = str(exc) or exc.__class__.__name__
                result = {"ok": False, "message": message, "item": self._item_payload(item, state)}
                self._append_history(state, self._history_entry(item, "enroll", "failed", message))
            self._write_disk_state(state)
            return result

    def _run_locked(self, identifier: str, trigger: str) -> dict[str, Any]:
        state = self._read_disk_state()
        try:
            if identifier in state["enrolled"]:
                self._recover_packages(identifier)
        except Exception as exc:
            message = f"恢复未完成的包事务失败：{exc}"
            item = {"id": identifier, "name": identifier}
            self._append_history(state, self._history_entry(item, trigger, "failed", message))
            self._write_disk_state(state)
            return {"ok": False, "message": message, "id": identifier, "trigger": trigger}
        item = next((candidate for candidate in self._inventory() if candidate["id"] == identifier), None)
        if item is None:
            message = "找不到指定技能；计划没有执行"
            placeholder = {"id": identifier, "name": identifier}
            self._append_history(state, self._history_entry(placeholder, trigger, "failed", message))
            self._write_disk_state(state)
            return {"ok": False, "message": message, "id": identifier, "trigger": trigger}
        if trigger == "scheduled" and not self._item_payload(item, state)["schedulable"]:
            message = "计划目标已变化或不再允许自动运行"
            self._append_history(state, self._history_entry(item, trigger, "failed", message))
            self._write_disk_state(state)
            return {"ok": False, "message": message, "id": identifier, "trigger": trigger}
        try:
            if item.get("kind") == "package":
                enrollment = state["enrolled"].get(identifier)
                if not isinstance(enrollment, dict):
                    raise SkillRuntimeError("此技能尚未纳管，无法更新")
                baseline = enrollment.get("baseline", enrollment)
                message, new_baseline = self._update_package(item, baseline)
                if self._reported_failure(message):
                    raise SkillRuntimeError(str(message))
                updated_enrollment = copy.deepcopy(enrollment)
                updated_enrollment["baseline"] = new_baseline
                if trigger == "manual":
                    updated_enrollment["manualValidated"] = True
                state["enrolled"][identifier] = updated_enrollment
            else:
                message = self._operate(item)
                if self._reported_failure(message):
                    raise SkillRuntimeError(str(message))
            message = str(message)
            status = "success"
            result = {"ok": True, "message": message, "id": identifier, "trigger": trigger}
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            status = "failed"
            result = {"ok": False, "message": message, "id": identifier, "trigger": trigger}
        self._append_history(state, self._history_entry(item, trigger, status, message))
        self._write_disk_state(state)
        result["item"] = self._item_payload(item, state)
        return result

    def run(self, identifier: str, trigger: str = "manual") -> dict[str, Any]:
        if not isinstance(identifier, str) or not identifier:
            raise SkillRuntimeError("技能 ID 无效")
        if trigger not in {"manual", "scheduled"}:
            raise SkillRuntimeError("无效的运行触发来源")
        try:
            with self._lock():
                return self._run_locked(identifier, trigger)
        except SkillRuntimeBusy as exc:
            return {"ok": False, "message": str(exc), "id": identifier, "trigger": trigger, "busy": True}

    @staticmethod
    def _validate_time(value: object) -> str:
        if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
            raise SkillRuntimeError("计划时间必须是 HH:MM")
        try:
            hour, minute = (int(part) for part in value.split(":"))
        except ValueError as exc:
            raise SkillRuntimeError("计划时间必须是 HH:MM") from exc
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise SkillRuntimeError("计划时间必须是 HH:MM")
        return f"{hour:02d}:{minute:02d}"

    def _plist(self, schedule: dict[str, Any]) -> bytes:
        hour, minute = (int(part) for part in schedule["time"].split(":"))
        # launchd does not run a login shell. Keep the invoking user's tool locations
        # so installations using nvm, Volta or a custom Git prefix work unattended.
        tool_dirs = []
        for tool in ("node", "npx", "git"):
            executable = shutil.which(tool)
            if executable and Path(executable).is_absolute():
                tool_dirs.append(str(Path(executable).parent))
        search_path = os.pathsep.join(dict.fromkeys([*tool_dirs, *LAUNCH_PATH.split(os.pathsep)]))
        environment = {"PATH": search_path}
        if os.environ.get("XDG_STATE_HOME"):
            environment["XDG_STATE_HOME"] = os.environ["XDG_STATE_HOME"]
        document = {
            "Label": LAUNCH_LABEL,
            "ProgramArguments": self._program_arguments(),
            "StartCalendarInterval": {"Hour": hour, "Minute": minute},
            "EnvironmentVariables": environment,
            "ProcessType": "Background",
            "RunAtLoad": False,
            "StandardOutPath": str(self.state_dir / "launchd.out.log"),
            "StandardErrorPath": str(self.state_dir / "launchd.err.log"),
        }
        return plistlib.dumps(document, fmt=plistlib.FMT_XML, sort_keys=True)

    def _program_arguments(self) -> list[str]:
        return [
            # Do not resolve Homebrew's stable /opt/homebrew/bin/python* link
            # into a versioned Cellar path: launchd must survive a brew upgrade.
            str(Path(sys.executable).absolute()),
            str(Path(__file__).resolve()),
            "--scheduled",
            "--manifest",
            str(self.manifest_path),
        ]

    def _verify_launch_file(self) -> bytes | None:
        if not self.launch_path.exists():
            return None
        info = self.launch_path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != self.uid:
            raise SkillRuntimeError("LaunchAgent 文件不安全")
        try:
            content = self.launch_path.read_bytes()
            document = plistlib.loads(content)
        except (OSError, ValueError) as exc:
            raise SkillRuntimeError("无法读取现有 LaunchAgent 文件") from exc
        arguments = document.get("ProgramArguments") if isinstance(document, dict) else None
        expected = self._program_arguments()
        interpreter_ok = (
            isinstance(arguments, list)
            and bool(arguments)
            and isinstance(arguments[0], str)
            and Path(arguments[0]).is_absolute()
            and Path(arguments[0]).name.startswith("python")
        )
        if not isinstance(document, dict) or document.get("Label") != LAUNCH_LABEL or not interpreter_ok or arguments[1:] != expected[1:]:
            raise SkillRuntimeError("不会覆盖其他 LaunchAgent 作业")
        return content

    def _write_launch_file(self, content: bytes) -> None:
        self._ensure_launch_directory()
        descriptor, temporary_name = tempfile.mkstemp(prefix=".skill-center-", suffix=".plist", dir=self.launch_path.parent)
        temporary_path = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, self.launch_path)
            self.launch_path.chmod(0o600)
        finally:
            if descriptor != -1:
                os.close(descriptor)
            temporary_path.unlink(missing_ok=True)

    def _ensure_launch_directory(self) -> None:
        library = self.home / "Library"
        self._check_owned_directory(library, create=True)
        self._check_owned_directory(self.launch_path.parent, create=True)

    def _system(self, command: list[str]) -> tuple[int, str]:
        result = (
            self._system_executor(command)
            if self._system_executor is not None
            else subprocess.run(command, text=True, capture_output=True, check=False)
        )
        if isinstance(result, int):
            return result, ""
        if isinstance(result, str):
            return 0, result
        if isinstance(result, tuple) and result and isinstance(result[0], int):
            return result[0], "\n".join(str(part) for part in result[1:])
        code = getattr(result, "returncode", None)
        if isinstance(code, int):
            return code, "\n".join(
                str(value) for value in (getattr(result, "stdout", ""), getattr(result, "stderr", "")) if value
            )
        raise SkillRuntimeError("系统执行器返回了无效结果")

    def _launchctl(self, action: str) -> None:
        domain = f"gui/{self.uid}"
        command = ["launchctl", "bootstrap", domain, str(self.launch_path)] if action == "bootstrap" else [
            "launchctl", "bootout", domain, str(self.launch_path)
        ]
        code, output = self._system(command)
        # bootout is idempotent when no old job is loaded.
        if code != 0 and not (action == "bootout" and "No such process" in output):
            raise SkillRuntimeError(f"launchctl {action} 失败：{output.strip() or code}")

    def _launch_loaded(self) -> tuple[bool, str]:
        """Read launchd's current view without changing it."""
        if sys.platform != "darwin" and self._system_executor is None:
            return False, "launchd is unavailable on this platform"
        code, output = self._system(["launchctl", "print", f"gui/{self.uid}/{LAUNCH_LABEL}"])
        if code == 0:
            return True, output
        return False, output

    def _assert_loaded_job_is_ours(self, previous_file: bytes | None) -> None:
        loaded, output = self._launch_loaded()
        if not loaded:
            return
        # A registered service with our label but no matching owned plist is a
        # foreign job.  Do not boot it out merely because it picked our label.
        if previous_file is None:
            raise SkillRuntimeError("同名 LaunchAgent 已加载，拒绝覆盖未知作业")
        # macOS print output includes program arguments.  An empty output is
        # accepted only for injected test executors; a real non-empty response
        # must identify the exact program and manifest before replacement.
        if output and any(argument not in output for argument in self._program_arguments()[1:]):
            raise SkillRuntimeError("同名 LaunchAgent 不是当前 Skill Center 作业")

    def _set_launch_schedule(self, previous: dict[str, Any], candidate: dict[str, Any]) -> None:
        old_file = self._verify_launch_file()
        self._assert_loaded_job_is_ours(old_file)
        # launchd, not stale JSON, is authoritative for whether an existing
        # service needs booting out before its plist can be replaced.
        old_enabled = self._launch_loaded()[0]
        if candidate["enabled"]:
            self._write_launch_file(self._plist(candidate))
            try:
                if old_enabled:
                    self._launchctl("bootout")
                self._launchctl("bootstrap")
            except Exception:
                if old_file is None:
                    self.launch_path.unlink(missing_ok=True)
                else:
                    self._write_launch_file(old_file)
                    if old_enabled:
                        try:
                            self._launchctl("bootstrap")
                        except Exception:
                            pass
                raise
            loaded, _ = self._launch_loaded()
            if not loaded:
                # A successful bootstrap return alone is not evidence that the
                # agent registered in the requested user domain.
                if old_file is None:
                    self.launch_path.unlink(missing_ok=True)
                else:
                    self._write_launch_file(old_file)
                    if old_enabled:
                        self._launchctl("bootstrap")
                raise SkillRuntimeError("launchd 未确认加载新的计划任务")
            candidate["loaded"] = True
            return
        if old_enabled:
            self._launchctl("bootout")
        if old_file is not None:
            self.launch_path.unlink()
        candidate["loaded"] = False

    def _restore_launch_schedule(self, previous: dict[str, Any], old_file: bytes | None) -> None:
        """Best-effort compensation when state persistence fails after launchd."""
        try:
            loaded, _ = self._launch_loaded()
            if loaded:
                self._launchctl("bootout")
            if previous.get("enabled") and previous.get("loaded") and old_file is not None:
                self._write_launch_file(old_file)
                self._launchctl("bootstrap")
            elif self.launch_path.exists() and (old_file is None or self.launch_path.read_bytes() != old_file):
                self.launch_path.unlink()
        except Exception:
            # The primary persistence error is the actionable failure.  launchd
            # stderr remains in the configured log for unattended diagnosis.
            pass

    def save_schedule(self, enabled: bool, time: str, ids: list[str]) -> dict[str, Any]:
        if sys.platform != "darwin" and self._system_executor is None:
            raise SkillRuntimeError("计划任务仅支持 macOS launchd")
        if not isinstance(enabled, bool):
            raise SkillRuntimeError("enabled 必须是布尔值")
        normalized_time = self._validate_time(time)
        if not isinstance(ids, list) or any(not isinstance(identifier, str) or not identifier for identifier in ids):
            raise SkillRuntimeError("计划技能 ID 格式无效")
        if len(set(ids)) != len(ids):
            raise SkillRuntimeError("计划中不能重复选择同一技能")
        with self._lock():
            state = self._read_disk_state()
            items = {item["id"]: item for item in self._inventory()}
            unknown = [identifier for identifier in ids if identifier not in items]
            if enabled and unknown:
                raise SkillRuntimeError("计划包含不存在的技能；请刷新后重试")
            for identifier in ids if enabled else []:
                if not self._item_payload(items[identifier], state)["schedulable"]:
                    raise SkillRuntimeError(f"技能暂不能加入计划：{items[identifier].get('name', identifier)}")
            if enabled and not ids:
                raise SkillRuntimeError("启用计划前请至少选择一个技能")
            previous = copy.deepcopy(state["schedule"])
            # A disable is still a write: validate the complete destination
            # before reading or unlinking a plist through any parent path.
            self._ensure_launch_directory()
            old_file = self._verify_launch_file()
            previous["loaded"] = self._launch_loaded()[0]
            self._assert_loaded_job_is_ours(old_file)
            candidate = {"enabled": enabled, "time": normalized_time, "ids": list(ids), "loaded": False}
            self._set_launch_schedule(previous, candidate)
            state["schedule"] = candidate
            try:
                self._write_disk_state(state)
            except Exception:
                self._restore_launch_schedule(previous, old_file)
                raise
            return self._schedule_payload(state)

    def scheduled(self) -> dict[str, Any]:
        """Run the entire saved tick under one lock, never between individual IDs."""
        try:
            with self._lock():
                state = self._read_disk_state()
                schedule = state["schedule"]
                if not schedule.get("enabled") or not schedule.get("loaded") or not self._launch_loaded()[0]:
                    return {"ok": False, "message": "计划未启用或未成功加载", "results": []}
                # Each run re-reads the latest persisted baseline and appends its own
                # outcome; a later missing target cannot roll back earlier results.
                results = [self._run_locked(identifier, "scheduled") for identifier in schedule.get("ids", [])]
                return {
                    "ok": all(result["ok"] for result in results),
                    "message": "计划运行完成",
                    "results": results,
                }
        except SkillRuntimeBusy as exc:
            return {"ok": False, "message": str(exc), "results": [], "busy": True}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the AI Build Up Skill Center scheduler")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--scheduled", action="store_true")
    arguments = parser.parse_args(argv)
    if not arguments.scheduled:
        parser.error("only --scheduled is supported")
    try:
        result = SkillCenter(arguments.manifest).scheduled()
    except SkillRuntimeError as exc:
        print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":  # pragma: no cover - covered through main().
    raise SystemExit(main())
