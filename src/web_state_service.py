"""Consistent, fault-isolated state snapshots for the WebView frontend."""

from __future__ import annotations

import os
import threading
import time
from contextlib import nullcontext
from typing import Any, Callable

from src.runtime_activity import summarize_autovisor_activity


EMPTY_QB_STATS = {
    "total": 0,
    "local": 0,
    "ai_cached": 0,
}


def _empty_autovisor_activity() -> dict[str, Any]:
    return {
        "phase": "idle",
        "label": "等待启动",
        "progress_percent": None,
        "course": None,
        "course_index": None,
        "course_total": None,
        "last_error": None,
    }


def _empty_zhs_state() -> dict[str, Any]:
    return {
        "ok": False,
        "accountIndex": 1,
        "environment": {"ready": False, "message": "ZHS 环境尚未检测"},
        "settings": {},
        "login": {"status": "idle", "message": ""},
        "session": {"logged_in": False, "cookie_count": 0},
        "courses": [],
        "coursesMessage": "",
        "captcha": None,
    }


def _empty_core_update() -> dict[str, Any]:
    return {
        "core": None,
        "phase": "idle",
        "percent": 0.0,
        "downloaded": 0,
        "total": 0,
        "speed": 0.0,
        "eta": None,
        "mode": "",
        "message": "",
        "version": "",
        "updated_at": 0.0,
    }


class WebStateService:
    """Build JSON-friendly launcher state without one optional probe taking it down."""

    def __init__(
        self,
        launcher,
        *,
        clock: Callable[[], float] = time.monotonic,
        error_log_interval: float = 30.0,
    ):
        self.launcher = launcher
        self.clock = clock
        self.error_log_interval = max(float(error_log_interval), 0.0)
        self._last_error_log: dict[str, float] = {}
        self._error_log_lock = threading.Lock()

    @staticmethod
    def _fallback(value):
        return value() if callable(value) else value

    def _core_environment_snapshot(self, zhs_state, running, installed, dependency_installing):
        launcher = self.launcher
        environment = zhs_state.get('environment') or {}
        zhs = dict(getattr(launcher, '_zhs_environment_status', {}) or {})
        if getattr(launcher, '_zhs_runtime_prepare_running', False):
            zhs = {'phase': 'preparing', 'message': '正在准备 ZHS 环境，完成后再点击启动核心'}
        elif environment.get('ready'):
            zhs = {'phase': 'ready', 'message': 'ZHS 环境已就绪'}
        elif not zhs:
            zhs = {'phase': 'missing', 'message': environment.get('message') or 'ZHS 独立环境尚未准备'}
        manager = getattr(launcher, 'autovisor_dependencies', None)
        snapshot = getattr(manager, 'environment_snapshot', None)
        autovisor = snapshot() if callable(snapshot) else {'phase': 'unchecked', 'message': '首次启动时检查运行环境'}
        if dependency_installing:
            autovisor = {'phase': 'preparing', 'message': '正在安装依赖，完成后将继续启动任务'}
        elif running.get('autovisor'):
            autovisor = {'phase': 'ready', 'message': '运行环境已就绪'}
        return {'zhs': zhs, 'autovisor': autovisor}

    def _report_issue(self, component: str, exc: Exception) -> None:
        now = self.clock()
        with self._error_log_lock:
            last = self._last_error_log.get(component)
            if last is not None and now - last < self.error_log_interval:
                return
            self._last_error_log[component] = now
        message = f"{type(exc).__name__}: {str(exc)[:160]}"
        try:
            self.launcher.log_system(
                f"[状态快照] {component}读取失败，已使用安全默认值: {message}"
            )
        except Exception:
            pass

    def _safe(
        self,
        component: str,
        callback: Callable[[], Any],
        fallback,
        issues: list[str],
        *,
        validator: Callable[[Any], bool] | None = None,
    ):
        try:
            value = callback()
            if validator is not None and not validator(value):
                raise TypeError(f"返回类型无效: {type(value).__name__}")
            return value
        except Exception as exc:
            issues.append(f"{component}: {type(exc).__name__}: {str(exc)[:120]}")
            self._report_issue(component, exc)
            return self._fallback(fallback)

    def _runtime_flags(self, issues: list[str]) -> tuple[dict, dict]:
        launcher = self.launcher
        lock = getattr(launcher, "_runtime_lock", None)

        def capture():
            context = lock if hasattr(lock, "__enter__") else nullcontext()
            with context:
                running = dict(getattr(launcher, "running", {}) or {})
                starting = dict(getattr(launcher, "starting", {}) or {})
            return (
                {str(key): bool(value) for key, value in running.items()},
                {str(key): bool(value) for key, value in starting.items()},
            )

        return self._safe(
            "核心运行标记",
            capture,
            lambda: ({}, {}),
            issues,
            validator=lambda value: (
                isinstance(value, tuple)
                and len(value) == 2
                and all(isinstance(item, dict) for item in value)
            ),
        )

    def _logs(self, issues: list[str]) -> dict[str, list[str]]:
        def capture():
            history = getattr(self.launcher, "log_history", {}) or {}
            if not isinstance(history, dict):
                raise TypeError("日志历史不是对象")
            result = {}
            for name, raw_lines in list(history.items()):
                if isinstance(raw_lines, str):
                    lines = raw_lines.splitlines()
                elif raw_lines is None:
                    lines = []
                else:
                    try:
                        lines = list(raw_lines)
                    except TypeError:
                        lines = [raw_lines]
                result[str(name)] = [str(line) for line in lines]
            for name in ("yatori", "autovisor", "zhs", "system"):
                result.setdefault(name, [])
            return result

        return self._safe(
            "运行日志",
            capture,
            lambda: {"yatori": [], "autovisor": [], "zhs": [], "system": []},
            issues,
            validator=lambda value: isinstance(value, dict),
        )

    def runtime_state(self) -> dict[str, Any]:
        launcher = self.launcher
        issues: list[str] = []
        running, starting = self._runtime_flags(issues)

        yatori_version = self._safe(
            "Yatori 版本",
            launcher._get_yatori_display_version,
            getattr(launcher, "YATORI_DISPLAY_VERSION", "未知"),
            issues,
        )
        autovisor_version = self._safe(
            "Autovisor 版本",
            launcher._get_autovisor_display_version,
            getattr(launcher, "AUTOVISOR_DISPLAY_VERSION", "未知"),
            issues,
        )
        yatori_version = str(yatori_version or "未知")
        autovisor_version = str(autovisor_version or "未知")

        yatori_path = str(getattr(launcher, "yatori_path", "") or "")
        autovisor_path = str(getattr(launcher, "autovisor_path", "") or "")
        logs = self._logs(issues)
        autovisor_activity = self._safe(
            "Autovisor 活动摘要",
            lambda: summarize_autovisor_activity(
                logs.get("autovisor"),
                running=bool(running.get("autovisor")),
                starting=bool(starting.get("autovisor")),
            ),
            _empty_autovisor_activity,
            issues,
            validator=lambda value: isinstance(value, dict),
        )

        zhs_state = self._safe(
            "ZHS 状态",
            lambda: launcher.get_zhs_state_from_web(1),
            _empty_zhs_state,
            issues,
            validator=lambda value: isinstance(value, dict),
        )

        installed = {
            "yatori": bool(
                self._safe(
                    "Yatori 安装状态",
                    lambda: launcher._directory_has_any_file(
                        yatori_path,
                        launcher.YATORI_ENTRY_FILES,
                    ),
                    False,
                    issues,
                )
            ),
            "autovisor": bool(
                self._safe(
                    "Autovisor 安装状态",
                    lambda: launcher._directory_has_any_file(
                        autovisor_path,
                        launcher.AUTOVISOR_ENTRY_FILES,
                    ),
                    False,
                    issues,
                )
            ),
            "zhs": bool(
                self._safe(
                    "ZHS 安装状态",
                    lambda: os.path.isfile(
                        os.path.join(launcher.get_base_dir(), "zhs", "pyproject.toml")
                    ),
                    False,
                    issues,
                )
            ),
        }

        question_bank = getattr(launcher, "question_bank", None)
        qb_running = bool(
            self._safe(
                "题库运行状态",
                lambda: getattr(question_bank, "running", False),
                False,
                issues,
            )
        )
        qb_port = self._safe(
            "题库端口",
            lambda: getattr(question_bank, "port", 8083) or 8083,
            8083,
            issues,
        )
        qb_stats = self._safe(
            "题库统计",
            lambda: dict(question_bank.get_stats()),
            lambda: dict(EMPTY_QB_STATS),
            issues,
            validator=lambda value: isinstance(value, dict),
        )

        dependency_installing = bool(
            self._safe(
                "Autovisor 依赖状态",
                lambda: launcher.autovisor_installing,
                False,
                issues,
            )
        )
        multi_mode = bool(
            self._safe(
                "Autovisor 多账号状态",
                launcher._get_autovisor_multi_mode,
                False,
                issues,
            )
        )
        runtime_event = getattr(launcher, "_last_runtime_event", None)
        runtime_event = dict(runtime_event) if isinstance(runtime_event, dict) else None

        core_update = _empty_core_update()
        update_controller = getattr(launcher, "update_controller", None)
        snapshot = getattr(update_controller, "install_progress_snapshot", None)
        if callable(snapshot):
            core_update = self._safe(
                "核心更新进度",
                snapshot,
                _empty_core_update,
                issues,
                validator=lambda value: isinstance(value, dict)
                and isinstance(value.get("phase"), str),
            )

        core_paths = "\n".join(
            [
                f"Yatori: {yatori_path}",
                f"Autovisor: {autovisor_path}",
            ]
        )
        return {
            "backend_ready": True,
            "core_environment": self._safe(
                "核心环境状态", lambda: self._core_environment_snapshot(zhs_state, running, installed, dependency_installing),
                dict, issues, validator=lambda value: isinstance(value, dict),
            ),
            "last_launcher_update": self._safe(
                "启动器更新结果", lambda: launcher._launcher_update_service.last_result_snapshot(),
                dict, issues, validator=lambda value: isinstance(value, dict),
            ) if callable(getattr(getattr(launcher, "_launcher_update_service", None), "last_result_snapshot", None)) else {},
            "launcher_update": self._safe(
                "启动器更新进度", lambda: launcher._launcher_update_service.install_progress_snapshot(),
                dict, issues, validator=lambda value: isinstance(value, dict),
            ) if callable(getattr(getattr(launcher, "_launcher_update_service", None), "install_progress_snapshot", None)) else {},
            "available_updates": self._safe(
                "核心可用更新", lambda: update_controller.available_updates_snapshot(),
                dict, issues, validator=lambda value: isinstance(value, dict),
            ) if callable(getattr(update_controller, "available_updates_snapshot", None)) else {},
            "startup_launcher_update": self._safe(
                "启动器启动更新", lambda: launcher._launcher_update_service.startup_update_snapshot(),
                dict, issues, validator=lambda value: isinstance(value, dict),
            ) if getattr(launcher, "_launcher_update_service", None) is not None else {},
            "yatori_running": bool(running.get("yatori")),
            "autovisor_running": bool(running.get("autovisor")),
            "zhs_running": bool(running.get("zhs")),
            "yatori_version": yatori_version,
            "autovisor_version": autovisor_version,
            "launcher_version": str(launcher.LAUNCHER_VERSION),
            "about_version": (
                f"统一启动器 {launcher.LAUNCHER_VERSION} | "
                f"Yatori {yatori_version} | Autovisor {autovisor_version}"
            ),
            "core_paths": core_paths,
            "versions": {
                "yatori": yatori_version,
                "autovisor": autovisor_version,
            },
            "paths": {
                "yatori": yatori_path,
                "autovisor": autovisor_path,
            },
            "installed": installed,
            "running": running,
            "starting": starting,
            "dependency_installing": {
                "autovisor": dependency_installing,
            },
            "practice_account_id": getattr(launcher, "practice_account_id", None),
            "qb_running": qb_running,
            "qb_port": qb_port,
            "qb_stats": qb_stats,
            "logs": logs,
            "autovisor_activity": autovisor_activity,
            "zhs_state": zhs_state,
            "core_update": core_update,
            "shutdown_pending": bool(
                getattr(launcher, "_shutdown_pending", False)
            ),
            "autovisor_multi_mode": multi_mode,
            "runtime_event": runtime_event,
            "state_issues": issues,
        }

    def initial_state(self) -> dict[str, Any]:
        launcher = self.launcher
        runtime = self.runtime_state()
        return {
            "runtime": runtime,
            "preferences": launcher.get_web_preferences(),
            "settings": {
                "yatori": launcher._load_yatori_config_data(),
                "autovisor": launcher._load_autovisor_config_data(),
                "questionbank": launcher.get_qb_settings_from_web(),
                "zhs": (runtime.get("zhs_state") or {}).get("settings") or {},
            },
        }
