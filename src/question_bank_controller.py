"""Question-bank settings and local HTTP service lifecycle.

The controller deliberately has no WebView dependency. The launcher supplies
small callbacks for logging, ZError discovery, status changes, and syncing the
running server URL into Yatori configuration.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import time
import traceback
import urllib.request
from urllib.parse import urlsplit, urlunsplit
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from threading import RLock

from src.atomic_io import atomic_dump_json, capture_file_state, restore_file_state
from src.question_bank_providers import (
    PROVIDERS,
    PROVIDER_NAMES,
    TOKEN_KEYS,
    clean_token,
    load_provider_settings,
    mask_provider_settings,
    parse_provider_config_text,
    test_provider_connection,
    validate_provider_settings,
)

try:
    from src.题库服务器 import (
        QuestionBankServer,
        configure_ai_models,
        configure_auto_save,
        configure_third_party,
    )

    QUESTION_BANK_AVAILABLE = True
except ImportError:  # pragma: no cover - packaging/runtime dependency failure
    QuestionBankServer = None
    configure_ai_models = lambda **_kwargs: None
    configure_auto_save = lambda **_kwargs: None
    configure_third_party = lambda _config: None
    QUESTION_BANK_AVAILABLE = False


class QuestionBankController:
    """Own question-bank settings and server state."""

    DEFAULT_PORT = 8083

    def __init__(
        self,
        base_dir: str | os.PathLike[str],
        *,
        log: Callable[[str], None],
        server_factory=None,
        configure_models: Callable[..., None] = configure_ai_models,
        configure_auto_save_setting: Callable[..., None] = configure_auto_save,
        configure_providers: Callable[[dict], None] = configure_third_party,
        prepare_environment: Callable[[], None] | None = None,
        get_external_db_info: Callable[[], str] | None = None,
        on_status_change: Callable[[], None] | None = None,
        sync_external_url: Callable[[], None] | None = None,
        port_checker: Callable[[int], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        available: bool | None = None,
    ):
        self.base_dir = Path(base_dir)
        self.log = log
        self.server_factory = server_factory if server_factory is not None else QuestionBankServer
        self.configure_models = configure_models
        self.configure_auto_save_setting = configure_auto_save_setting
        self.configure_providers = configure_providers
        self.on_status_change = on_status_change or (lambda: None)
        self.sync_external_url = sync_external_url or (lambda: None)
        self.port_checker = port_checker or self._is_port_listening
        self.sleep = sleep
        self.available = bool(
            QUESTION_BANK_AVAILABLE if available is None else available
        ) and self.server_factory is not None
        self._lock = RLock()

        self.server = None
        self.running = False
        self.port = self.DEFAULT_PORT
        self.auto_start = True
        self.ai_enabled = True
        self.ai_url = ""
        self.ai_model = ""
        self.ai_api_key = ""
        self.ai_type = "OPENAI"
        self.ai_concurrent = True
        self.auto_save = True
        self._provider_settings = load_provider_settings({})
        self._zerror_db_logged = False
        self.prepare_environment = (
            prepare_environment or self.configure_zerror_environment
        )
        self.get_external_db_info = (
            get_external_db_info or self.get_zerror_db_info
        )

        self.load_settings()

    @property
    def config_path(self) -> Path:
        return self.base_dir / "data" / "qb_config.json"

    @property
    def server(self):
        with self._lock:
            return self._server

    @server.setter
    def server(self, value) -> None:
        with self._lock:
            self._server = value

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    @running.setter
    def running(self, value) -> None:
        with self._lock:
            self._running = bool(value)

    @property
    def port(self) -> int:
        with self._lock:
            return self._port

    @port.setter
    def port(self, value) -> None:
        with self._lock:
            self._port = int(value)

    def load_settings(self) -> None:
        with self._lock:
            self._load_settings()

    def _load_settings(self) -> None:
        """Load persisted settings without overwriting a damaged file."""
        try:
            if not self.config_path.exists():
                self._apply_third_party_config()
                return
            saved = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return

            self._provider_settings = load_provider_settings(saved)
            self._apply_third_party_config()
            self.auto_start = bool(saved.get("auto_start", True))
            self.ai_enabled = bool(saved.get("ai_enabled", True))
            self.ai_type = str(saved.get("ai_type", "OPENAI"))
            self.ai_url = str(saved.get("ai_url", ""))
            self.ai_model = str(saved.get("ai_model", ""))
            self.ai_api_key = str(saved.get("ai_api_key", "")) or os.environ.get(
                "QB_AI_API_KEY", ""
            )
            self.auto_save = bool(saved.get("auto_save", True))
            try:
                saved_port = int(saved.get("port", self.DEFAULT_PORT))
            except (TypeError, ValueError):
                saved_port = self.DEFAULT_PORT
            self.port = (
                saved_port if 1024 <= saved_port <= 65535 else self.DEFAULT_PORT
            )
            self.log("[QB] 已从本地加载题库设置")
            self.apply_ai_config()
            if self.available:
                self.configure_auto_save_setting(enabled=self.auto_save)
        except Exception as exc:
            self.log(f"[QB] 加载题库设置失败: {exc}")

    def apply_ai_config(self, *, strict: bool = False) -> None:
        with self._lock:
            self._apply_ai_config(strict=strict)

    def _apply_ai_config(self, *, strict: bool = False) -> None:
        if not self.available:
            return
        try:
            models = []
            if self.ai_enabled and self.ai_api_key:
                models.append(
                    {
                        "type": self.ai_type or "OPENAI",
                        "url": self.ai_url or "",
                        "model": self.ai_model or "",
                        "api_key": self.ai_api_key or "",
                    }
                )
            self.configure_models(
                models=models,
                enabled=self.ai_enabled,
                concurrent=self.ai_concurrent,
            )
            self.log(
                f"[QB] AI配置已应用 (enabled={self.ai_enabled}, models={len(models)})"
            )
        except Exception as exc:
            self.log(f"[QB] AI配置应用失败: {exc}")
            if strict:
                raise

    def _apply_third_party_config(self, *, strict: bool = False) -> None:
        if not self.available:
            return
        try:
            self.configure_providers(load_provider_settings(self._provider_settings))
        except Exception as exc:
            self.log(f"[QB] 第三方题库配置应用失败（{type(exc).__name__}）")
            if strict:
                raise RuntimeError("第三方题库运行配置应用失败") from None

    def save_settings(self) -> bool:
        with self._lock:
            return self._save_settings()

    def _save_settings(self) -> bool:
        try:
            atomic_dump_json(
                self.config_path,
                {
                    "auto_start": self.auto_start,
                    "ai_enabled": self.ai_enabled,
                    "ai_type": self.ai_type,
                    "ai_url": self.ai_url,
                    "ai_model": self.ai_model,
                    "ai_api_key": self.ai_api_key,
                    "auto_save": self.auto_save,
                    "port": self.port,
                    **self._provider_settings,
                },
            )
            self.log("[QB] 题库设置已保存到本地")
            return True
        except Exception as exc:
            self.log(f"[QB] 保存题库设置失败（{type(exc).__name__}）")
            return False

    def get_settings(self) -> dict:
        with self._lock:
            return {
                "auto_start": self.auto_start,
                "ai_enabled": self.ai_enabled,
                "ai_type": self.ai_type,
                "ai_url": self.ai_url,
                "ai_model": self.ai_model,
                "ai_api_key": self.ai_api_key,
                "auto_save": self.auto_save,
                "port": self.port,
                **mask_provider_settings(self._provider_settings),
            }

    def get_provider_runtime_config(self) -> dict:
        with self._lock:
            return load_provider_settings(self._provider_settings)

    def get_ai_runtime_config(self) -> dict | None:
        with self._lock:
            fields = {
                "type": self.ai_type.strip(), "url": self.ai_url.strip(),
                "model": self.ai_model.strip(), "api_key": self.ai_api_key.strip(),
            }
            if self.ai_enabled and all(fields[key] for key in ("url", "model", "api_key")):
                return fields
            return None

    def update_settings(self, payload) -> dict:
        with self._lock:
            return self._update_settings(payload)

    def _update_settings(self, payload) -> dict:
        if not isinstance(payload, dict):
            return {"ok": False, "message": "题库设置格式错误"}
        try:
            port = int(payload.get("port", self.DEFAULT_PORT))
        except (TypeError, ValueError):
            return {"ok": False, "message": "题库端口必须是整数"}
        if not 1024 <= port <= 65535:
            return {"ok": False, "message": "题库端口必须在 1024 到 65535 之间"}

        provider_updates = {
            key: payload[key] for key in self._provider_settings if key in payload
        }
        try:
            validate_provider_settings(provider_updates)
            for key in TOKEN_KEYS:
                if key in provider_updates and "*" in provider_updates[key]:
                    del provider_updates[key]
            provider_settings = load_provider_settings({**self._provider_settings, **provider_updates})
            for provider in PROVIDERS:
                if provider_settings[f"{provider}_enabled"] and not provider_settings[f"{provider}_token"]:
                    raise ValueError(f"启用{PROVIDER_NAMES[provider]}前请填写 Token")
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

        previous = {**self.get_settings(), **self._provider_settings}
        try:
            file_snapshot = capture_file_state([self.config_path])
        except OSError as exc:
            return {"ok": False, "message": f"题库旧设置无法读取: {exc}"}
        was_running = self.running
        self.auto_start = bool(payload.get("auto_start", True))
        self.ai_enabled = bool(payload.get("ai_enabled", False))
        self.ai_type = str(payload.get("ai_type", "OPENAI"))
        self.ai_url = str(payload.get("ai_url", ""))
        self.ai_model = str(payload.get("ai_model", ""))
        self.ai_api_key = str(payload.get("ai_api_key", ""))
        self.auto_save = bool(payload.get("auto_save", True))
        self.port = port
        self._provider_settings = provider_settings

        if not self.save_settings():
            self._restore_settings(previous)
            return {"ok": False, "message": "题库设置写入失败"}

        restart_attempted = False
        try:
            self.apply_ai_config(strict=True)
            self._apply_third_party_config(strict=True)
            if self.available:
                self.configure_auto_save_setting(enabled=self.auto_save)
            if was_running and port != previous["port"]:
                self.log(
                    f"[QB] 端口由 {previous['port']} 改为 {port}，正在重启题库服务器"
                )
                restart_attempted = True
                self.stop()
                if not self.start(silent=True):
                    return self._rollback_settings_update(
                        previous,
                        file_snapshot,
                        was_running=was_running,
                        restart_server=True,
                        failure_message=f"题库服务器未能在新端口 {port} 启动",
                    )
        except Exception as exc:
            return self._rollback_settings_update(
                previous,
                file_snapshot,
                was_running=was_running,
                restart_server=restart_attempted,
                failure_message=f"题库设置应用失败: {exc}",
            )
        masked = mask_provider_settings(self._provider_settings)
        return {
            "ok": True,
            "message": "题库设置已保存",
            "provider_token_masks": {key: masked[key] for key in TOKEN_KEYS},
        }

    def test_provider(self, payload, *, zhs_bank=None) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        provider = payload.get("provider")
        if provider not in PROVIDERS:
            return {"ok": False, "message": "未知的第三方题库"}
        settings = self.get_provider_runtime_config()
        if provider == "yanxi" and zhs_bank is not None:
            settings["yanxi_token"] = clean_token(zhs_bank.get("token"))
            settings["yanxi_url"] = zhs_bank.get("query_url") or settings["yanxi_url"]
            settings["yanxi_info_url"] = zhs_bank.get("info_url") or settings["yanxi_info_url"]

        token_key, query_key = f"{provider}_token", f"{provider}_url"
        token = clean_token(payload.get("token"))
        temporary_token = bool(token and "*" not in token)
        overrides = {token_key: token} if temporary_token else {}
        if payload.get("url"):
            overrides[query_key] = payload["url"]
        if provider == "yanxi" and payload.get("info_url"):
            overrides["yanxi_info_url"] = payload["info_url"]
        try:
            validate_provider_settings(overrides)
            if provider == "yanxi" and "yanxi_info_url" not in overrides and (
                query_key in overrides and overrides[query_key] != settings[query_key]
            ):
                query = urlsplit(overrides[query_key])
                path = query.path.rstrip("/")
                if not path.endswith("/query"):
                    raise ValueError("言希查询地址须以 /query 结尾，或填写额度查询地址")
                overrides["yanxi_info_url"] = urlunsplit(
                    query._replace(path=path.removesuffix("/query") + "/info", query="")
                )
            test_key = "yanxi_info_url" if provider == "yanxi" else query_key
            validate_provider_settings({test_key: overrides.get(test_key, settings[test_key])})
            if not temporary_token and test_key in overrides:
                old, new = urlsplit(settings[test_key]), urlsplit(overrides[test_key])
                if (old.scheme, old.netloc.lower()) != (new.scheme, new.netloc.lower()):
                    raise ValueError("测试不同站点时，请输入完整 Token")
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        settings.update(overrides)
        return test_provider_connection(provider, settings)

    def import_provider_config(self, payload) -> dict:
        text = payload.get("text") if isinstance(payload, dict) else None
        try:
            parsed = parse_provider_config_text(text)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        providers = parsed["providers"]
        warnings = parsed["warnings"]
        if not providers:
            message = "识别到了配置，但没有有效 Token" if warnings else (
                "没有识别到言希或 Zerror 官方的配置，请确认复制的是完整 JSON"
            )
            return {"ok": False, "message": message, "warnings": warnings}

        with self._lock:
            previous = self._provider_settings
            merged = {**previous, "third_party_enabled": True}
            for provider, info in providers.items():
                merged[f"{provider}_token"] = info["token"]
                merged[f"{provider}_enabled"] = True
                if info["url"]:
                    merged[f"{provider}_url"] = info["url"]
            try:
                validate_provider_settings(merged)
                file_snapshot = capture_file_state([self.config_path])
            except ValueError as exc:
                return {"ok": False, "message": str(exc), "warnings": warnings}
            except OSError as exc:
                self.log(f"[QB] 导入前读取题库设置失败（{type(exc).__name__}）")
                return {"ok": False, "message": "无法读取旧题库设置，请检查文件权限"}

            self._provider_settings = merged
            saved = False
            try:
                saved = self._save_settings()
                if saved:
                    self._apply_third_party_config(strict=True)
            except Exception as exc:
                self.log(f"[QB] 导入第三方题库设置失败（{type(exc).__name__}）")
            else:
                if saved:
                    masked = mask_provider_settings(merged)
                    return {
                        "ok": True,
                        "imported": {
                            provider: {
                                "token_mask": masked[f"{provider}_token"],
                                "url": masked[f"{provider}_url"],
                            }
                            for provider in providers
                        },
                        "warnings": warnings,
                        "message": "已导入 " + "、".join(PROVIDER_NAMES[p] for p in providers),
                    }

            self._provider_settings = previous
            details = []
            try:
                restore_file_state(file_snapshot)
            except OSError as exc:
                self.log(f"[QB] 恢复题库设置文件失败（{type(exc).__name__}）")
                details.append("旧设置文件恢复失败")
            if saved:
                try:
                    self._apply_third_party_config(strict=True)
                except RuntimeError:
                    details.append("旧运行配置恢复失败")
            message = "第三方题库设置应用失败" if saved else "第三方题库设置写入失败"
            return {"ok": False, "message": "，".join([message, *details]), "warnings": warnings}

    def _restore_settings(self, settings: dict) -> None:
        self.auto_start = settings["auto_start"]
        self.ai_enabled = settings["ai_enabled"]
        self.ai_type = settings["ai_type"]
        self.ai_url = settings["ai_url"]
        self.ai_model = settings["ai_model"]
        self.ai_api_key = settings["ai_api_key"]
        self.auto_save = settings["auto_save"]
        self.port = settings["port"]
        self._provider_settings = load_provider_settings(settings)

    def _rollback_settings_update(
        self,
        previous: dict,
        file_snapshot,
        *,
        was_running: bool,
        restart_server: bool,
        failure_message: str,
    ) -> dict:
        self._restore_settings(previous)
        details = []
        try:
            restore_file_state(file_snapshot)
        except OSError as exc:
            details.append(f"旧设置文件恢复失败: {exc}")

        try:
            self.apply_ai_config(strict=True)
        except Exception as exc:
            details.append(f"旧运行配置恢复失败: {exc}")
        try:
            self._apply_third_party_config(strict=True)
        except RuntimeError as exc:
            details.append(f"第三方题库配置恢复失败: {exc}")
        if self.available:
            try:
                self.configure_auto_save_setting(enabled=self.auto_save)
            except Exception as exc:
                details.append(f"旧自动保存配置恢复失败: {exc}")

        if restart_server and was_running:
            try:
                if self.running or self.server:
                    self.stop()
                if not self.start(silent=True):
                    details.append(f"旧端口 {previous['port']} 的服务恢复失败")
            except Exception as exc:
                details.append(f"旧端口 {previous['port']} 的服务恢复失败: {exc}")

        suffix = f"；{'；'.join(details)}" if details else "，已恢复旧设置"
        return {"ok": False, "message": f"{failure_message}{suffix}"}

    def auto_start_if_enabled(self) -> bool:
        with self._lock:
            return self._auto_start_if_enabled()

    def _auto_start_if_enabled(self) -> bool:
        if not self.available:
            return False
        self.prepare_environment()
        self.on_status_change()
        return not self.auto_start or self.start(silent=True)

    def toggle(self) -> bool:
        with self._lock:
            if self.running:
                self.stop()
                return False
            return self.start()

    def start(self, silent: bool = False) -> bool:
        with self._lock:
            return self._start(silent=silent)

    def _start(self, silent: bool = False) -> bool:
        if not self.available:
            if not silent:
                self.log("题库服务器模块未找到，请确保 题库服务器.py 在 src 目录下")
            return False
        if self.running:
            return True

        try:
            self.prepare_environment()
            if self.server:
                self.server.stop()
            self._apply_third_party_config(strict=True)
            self.server = self.server_factory(port=self.port)
            self.log(f"[QB] 创建题库服务器实例，端口={self.port}")
            self.server.start()
            self.sleep(0.5)

            for attempt in range(1, 6):
                if self.port_checker(self.port):
                    self.log(f"[QB] 端口 {self.port} 验证成功")
                    break
                self.log(f"[QB] 端口验证失败 (尝试 {attempt}/5)")
                if attempt < 5:
                    self.sleep(0.3)
            else:
                raise OSError(f"题库服务器启动后端口 {self.port} 未监听")

            self.running = True
            self.apply_ai_config()
            self.on_status_change()
            if silent:
                self.log(f"题库服务器已自动启动 → {self.server.url}")
            else:
                self.log(f"题库服务器已启动 → {self.server.url}")
                external_info = self.get_external_db_info()
                if external_info:
                    self.log(f"📦 ZError题库已内置: {external_info}")
            self.sync_external_url()
            return True
        except OSError as exc:
            self.log(f"题库服务器启动失败(端口{self.port}不可用): {exc}")
            self.log(f"[QB] 详细错误: {traceback.format_exc()[:500]}")
        except Exception as exc:
            self.log(f"题库服务器启动异常: {exc}")
            self.log(f"[QB] 详细错误: {traceback.format_exc()[:500]}")

        failed_server = self.server
        self.running = False
        self.server = None
        if failed_server:
            try:
                failed_server.stop()
            except Exception as cleanup_exc:
                self.log(f"[QB] 清理失败的题库服务器实例时出现异常: {cleanup_exc}")
        self.on_status_change()
        return False

    def stop(self) -> None:
        with self._lock:
            self._stop()

    def _stop(self) -> None:
        if self.server and self.running:
            try:
                self.server.stop()
            except Exception as exc:
                self.log(f"[QB] 停止题库服务器时出现异常: {exc}")
        self.running = False
        self.server = None
        self.on_status_change()
        self.log("题库服务器已停止")

    def get_stats(self):
        with self._lock:
            if self.running and self.server:
                return self.server.get_stats()
            return None

    def get_query_url(self) -> str | None:
        with self._lock:
            if self.running and self.server:
                return f"{self.server.url}/query"
            return None

    @property
    def database_path(self) -> Path:
        return self.base_dir / "data" / "题库缓存.db"

    def import_questions(self, file_path: str | os.PathLike[str]) -> dict:
        if not self.available:
            return {"ok": False, "message": "题库服务器不可用"}
        try:
            data = json.loads(Path(file_path).read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return {"ok": False, "message": "文件格式错误：需要JSON数组"}
            self._ensure_database()
            imported = 0
            with closing(sqlite3.connect(self.database_path)) as connection:
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    question = item.get("question")
                    answer = item.get("answer")
                    if not question or not answer:
                        continue
                    if isinstance(answer, (list, dict)):
                        answer = json.dumps(answer, ensure_ascii=False)
                    options = item.get("options")
                    if isinstance(options, (list, dict)):
                        options = json.dumps(options, ensure_ascii=False)
                    connection.execute(
                        "INSERT INTO AIResponses "
                        "(Question, Answer, Options, QuestionType, IsAi) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            question,
                            answer,
                            options,
                            item.get("type"),
                            int(bool(item.get("is_ai", False))),
                        ),
                    )
                    imported += 1
                connection.commit()
            self.log(f"[QB] 成功导入 {imported} 条题目")
            return {"ok": True, "count": imported, "message": f"已导入 {imported} 条题目"}
        except Exception as exc:
            self.log(f"[QB] 导入失败: {exc}")
            return {"ok": False, "message": str(exc)}

    def export_questions(self, file_path: str | os.PathLike[str]) -> dict:
        try:
            rows = []
            if self.database_path.exists():
                self._ensure_database()
                with closing(sqlite3.connect(self.database_path)) as connection:
                    rows = connection.execute(
                        "SELECT Question, Answer, Options, QuestionType, IsAi "
                        "FROM AIResponses"
                    ).fetchall()
            data = [
                {
                    "question": row[0],
                    "answer": row[1],
                    "options": row[2],
                    "type": row[3],
                    "is_ai": bool(row[4]),
                }
                for row in rows
            ]
            Path(file_path).write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.log(f"[QB] 成功导出 {len(data)} 条题目到 {file_path}")
            return {"ok": True, "count": len(data), "message": f"已导出 {len(data)} 条题目"}
        except Exception as exc:
            self.log(f"[QB] 导出失败: {exc}")
            return {"ok": False, "message": str(exc)}

    def clear_questions(self) -> dict:
        if not self.database_path.exists():
            return {"ok": True, "count": 0, "message": "题库缓存为空，无需清空"}
        try:
            self._ensure_database()
            with closing(sqlite3.connect(self.database_path)) as connection:
                cursor = connection.execute("DELETE FROM AIResponses")
                count = max(cursor.rowcount, 0)
                connection.commit()
            self.log(f"[QB] 已清空题库缓存，共删除 {count} 条记录")
            return {"ok": True, "count": count, "message": f"已清空题库缓存，共删除 {count} 条记录"}
        except Exception as exc:
            self.log(f"[QB] 清空题库缓存失败: {exc}")
            return {"ok": False, "message": str(exc)}

    def deduplicate_questions(self) -> dict:
        if self.running and self.server:
            try:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{getattr(self.server, 'port', self.port)}/api/deduplicate",
                    method="POST",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(request, timeout=30) as response:
                    result = json.loads(response.read().decode("utf-8"))
                if result.get("success"):
                    deleted = int(result.get("deleted", 0) or 0)
                    message = f"去重完成，已清理 {deleted} 条重复记录"
                    self.log(f"[QB] {message}")
                    return {"ok": True, "count": deleted, "message": message}
                return {
                    "ok": False,
                    "message": result.get("message", "去重失败"),
                }
            except Exception:
                self.log("[QB] HTTP 去重失败，回退到直接操作数据库...")

        try:
            deleted = self._deduplicate_database()
            message = (
                f"去重完成，已清理 {deleted} 条重复记录"
                if deleted
                else "未发现重复记录"
            )
            self.log(f"[QB] {message}")
            return {"ok": True, "count": deleted, "message": message}
        except Exception as exc:
            self.log(f"[QB] 去重失败: {exc}")
            return {"ok": False, "message": str(exc)}

    def _ensure_database(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS AIResponses (
                    Id INTEGER PRIMARY KEY AUTOINCREMENT,
                    Question TEXT NOT NULL,
                    Options TEXT,
                    QuestionType TEXT,
                    Answer TEXT NOT NULL,
                    CreateTime DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FolderId INTEGER DEFAULT 0,
                    FolderName TEXT DEFAULT '默认文件夹',
                    IsAi BOOLEAN DEFAULT 1,
                    IsPendingCorrection BOOLEAN DEFAULT 0
                )
                """
            )
            connection.commit()

    def _deduplicate_database(self) -> int:
        if not self.database_path.exists():
            return 0
        self._ensure_database()

        def normalize(text) -> str:
            value = str(text or "").strip().lower()
            value = re.sub(r"\s+", "", value)
            value = value.replace("&nbsp;", " ")
            return re.sub(r"[，、；：。！？【】《》\"\"''（）…—·]+", "", value)

        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                "SELECT Id, Question, COALESCE(Options, '') "
                "FROM AIResponses ORDER BY CreateTime ASC, Id ASC"
            ).fetchall()
            seen = set()
            duplicate_ids = []
            for row_id, question, options in rows:
                key = (normalize(question), normalize(options))
                if key in seen:
                    duplicate_ids.append(row_id)
                else:
                    seen.add(key)
            connection.executemany(
                "DELETE FROM AIResponses WHERE Id = ?",
                [(row_id,) for row_id in duplicate_ids],
            )
            connection.commit()
        return len(duplicate_ids)

    def detect_zerror_db_path(self) -> str:
        candidates = []
        configured = os.environ.get("ZERROR_DB_PATH", "").strip()
        if configured:
            candidates.append(configured)
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            candidates.append(os.path.join(local_appdata, "ZError", "airesponses.db"))
        user_profile = os.environ.get("USERPROFILE", "").strip()
        if user_profile:
            candidates.append(
                os.path.join(user_profile, "AppData", "Local", "ZError", "airesponses.db")
            )
        candidates.append(str(self.base_dir / "airesponses.db"))
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                return os.path.abspath(candidate)
        return ""

    def get_zerror_db_info(self) -> str:
        path = self.detect_zerror_db_path()
        if not path:
            return ""
        try:
            with closing(sqlite3.connect(path)) as connection:
                count = connection.execute("SELECT COUNT(*) FROM AIResponses").fetchone()[0]
            return f"{count} 条记录 ({path})"
        except Exception:
            return f"已检测 ({path})"

    def configure_zerror_environment(self) -> None:
        path = self.detect_zerror_db_path()
        if path:
            os.environ["ZERROR_DB_PATH"] = path
            if not self._zerror_db_logged:
                self.log(f"📦 检测到 ZError 题库数据库: {self.get_zerror_db_info()}")
        elif not self._zerror_db_logged:
            self.log("⚠️ 未检测到 ZError 题库数据库，将使用本地缓存")
        self._zerror_db_logged = True

    @staticmethod
    def _is_port_listening(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            return sock.connect_ex(("127.0.0.1", port)) == 0
