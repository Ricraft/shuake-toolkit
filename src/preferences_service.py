"""Persistent Web preferences with transactional side-effect rollback."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from threading import RLock

from src.atomic_io import atomic_dump_json


DEFAULT_PREFERENCES = {
    "theme": "dark",
    "autoStart": False,
    "autoShutdown": False,
    "closeLauncherOnComplete": False,
    "autoRun": False,
    "batchTargets": ["yatori", "autovisor"],
    "yatoriMaxRuntimeMinutes": 0,
    "minimizeToTray": False,
    "startMinimized": False,
    "alwaysOnTop": False,
    "notifyOnComplete": True,
    "notifyOnError": True,
    "soundEnabled": True,
    "rememberGeometry": False,
    "autoCleanLogs": False,
    "qb_external_url": "",
    "tianyiThemeUnlocked": False,
    "tianyiAchievementShown": False,
    "tianyiChatHistory": [],
    "tianyiPersona": "",
    "achievements": {},
    "achievementResetToken": 0,
    "onboardingState": {
        "completedVersion": "", "dismissedVersion": "", "startedVersion": "",
        "skippedSteps": [], "step": 0, "core": "", "existingInstall": False,
    },
    "zhsSelectedCourses": None,
}


def normalize_onboarding_state(value):
    if not isinstance(value, dict):
        return deepcopy(DEFAULT_PREFERENCES["onboardingState"])
    result = deepcopy(DEFAULT_PREFERENCES["onboardingState"])
    for key in ("completedVersion", "dismissedVersion", "startedVersion"):
        version = value.get(key)
        if isinstance(version, str) and len(version) <= 64 and all(
            char.isascii() and (char.isalnum() or char in ".+-") for char in version
        ):
            result[key] = version
    steps = value.get("skippedSteps")
    if isinstance(steps, list):
        result["skippedSteps"] = sorted({step for step in steps if type(step) is int and 1 <= step <= 4})
    step = value.get("step")
    if type(step) is int and 0 <= step <= 4:
        result["step"] = step
    if value.get("core") in ("yatori", "autovisor", "zhs"):
        result["core"] = value["core"]
    result["existingInstall"] = value.get("existingInstall") is True
    return result


def normalize_zhs_course_keys(value):
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("ZHS 课程选项必须是课程 ID 列表")
    return list(dict.fromkeys(
        item for item in value if isinstance(item, str) and re.fullmatch(r"[\w-]+:[\w-]+:[\w-]*", item)
    ))


def normalize_batch_targets(value):
    if not isinstance(value, list) or any(
        not isinstance(core, str) or core not in ("yatori", "autovisor", "zhs")
        for core in value
    ):
        raise ValueError("启动目标须为 yatori/autovisor/zhs 的列表")
    return list(dict.fromkeys(value))


def normalize_yatori_max_runtime(value):
    """0 disables the limit; cap it to one week to avoid runaway timers."""
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise ValueError("Yatori 最长运行时间须为 0 到 10080 分钟的数字")
    try:
        minutes = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Yatori 最长运行时间须为 0 到 10080 分钟的数字") from exc
    if not math.isfinite(minutes) or not 0 <= minutes <= 10080:
        raise ValueError("Yatori 最长运行时间须为 0 到 10080 分钟的数字")
    return int(minutes) if minutes.is_integer() else minutes


class PreferencesService:
    """Load, save and update launcher preferences as one recoverable action."""

    def __init__(
        self,
        path: str | Path,
        *,
        log: Callable[[str], None] | None = None,
        apply_side_effects: Callable[[dict], list[str] | None] | None = None,
        rollback_side_effects: Callable[[dict, dict], list[str] | None] | None = None,
        writer: Callable[..., None] = atomic_dump_json,
    ):
        self.path = Path(path)
        self.log = log or (lambda _message: None)
        self.apply_side_effects = apply_side_effects or (lambda _payload: [])
        self.rollback_side_effects = rollback_side_effects or (
            lambda _previous, _payload: []
        )
        self.writer = writer
        self._lock = RLock()
        self.values = self._load()

    def _load(self) -> dict:
        values = deepcopy(DEFAULT_PREFERENCES)
        try:
            if self.path.exists():
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(stored, dict):
                    values.update(deepcopy(stored))
                    values["onboardingState"] = normalize_onboarding_state(values["onboardingState"])
                    if stored and "onboardingState" not in stored:
                        values["onboardingState"]["existingInstall"] = True
                    try:
                        values["zhsSelectedCourses"] = normalize_zhs_course_keys(values["zhsSelectedCourses"])
                    except ValueError:
                        values["zhsSelectedCourses"] = None
                    try:
                        values["batchTargets"] = normalize_batch_targets(values["batchTargets"])
                    except ValueError:
                        values["batchTargets"] = deepcopy(DEFAULT_PREFERENCES["batchTargets"])
                    try:
                        values["yatoriMaxRuntimeMinutes"] = normalize_yatori_max_runtime(
                            values["yatoriMaxRuntimeMinutes"]
                        )
                    except ValueError:
                        values["yatoriMaxRuntimeMinutes"] = 0
        except Exception as exc:
            self.log(f"加载启动器偏好失败: {exc}")
        return values

    def _replace_values(self, values: dict) -> None:
        self.values.clear()
        self.values.update(deepcopy(values))

    def save(self) -> bool:
        with self._lock:
            try:
                self.writer(self.path, deepcopy(self.values))
                return True
            except Exception as exc:
                self.log(f"保存启动器偏好失败: {exc}")
                return False

    def get(self) -> dict:
        with self._lock:
            return deepcopy(self.values)

    def enabled(self, key: str, default: bool = False) -> bool:
        with self._lock:
            return bool(self.values.get(key, default))

    @staticmethod
    def _failure_list(value) -> list[str]:
        if not value:
            return []
        if isinstance(value, str):
            return [value]
        return [str(item) for item in value if str(item)]

    def update(self, payload) -> dict:
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "message": "偏好设置格式错误",
                "preferences": self.get(),
            }

        try:
            normalized_payload = deepcopy(payload)
            if "onboardingState" in normalized_payload:
                normalized_payload["onboardingState"] = normalize_onboarding_state(normalized_payload["onboardingState"])
            if "zhsSelectedCourses" in normalized_payload:
                normalized_payload["zhsSelectedCourses"] = normalize_zhs_course_keys(normalized_payload["zhsSelectedCourses"])
            if "batchTargets" in normalized_payload:
                normalized_payload["batchTargets"] = normalize_batch_targets(normalized_payload["batchTargets"])
            if "yatoriMaxRuntimeMinutes" in normalized_payload:
                normalized_payload["yatoriMaxRuntimeMinutes"] = normalize_yatori_max_runtime(
                    normalized_payload["yatoriMaxRuntimeMinutes"]
                )
        except Exception as exc:
            return {
                "ok": False,
                "message": f"偏好设置内容无效: {exc}",
                "preferences": self.get(),
            }

        with self._lock:
            previous = self.get()
            self.values.update(normalized_payload)
            if not self.save():
                self._replace_values(previous)
                return {
                    "ok": False,
                    "message": "偏好设置写入失败，已恢复原值",
                    "preferences": self.get(),
                }

            try:
                failures = self._failure_list(
                    self.apply_side_effects(deepcopy(normalized_payload))
                )
            except Exception as exc:
                failures = [f"偏好设置应用失败: {exc}"]

            if not failures:
                return {"ok": True, "preferences": self.get()}

            self._replace_values(previous)
            if not self.save():
                failures.append("偏好文件恢复失败")
            try:
                failures.extend(
                    self._failure_list(
                        self.rollback_side_effects(
                            deepcopy(previous),
                            deepcopy(normalized_payload),
                        )
                    )
                )
            except Exception as exc:
                failures.append(f"偏好运行状态恢复失败: {exc}")
            return {
                "ok": False,
                "message": "；".join(failures),
                "preferences": self.get(),
            }
