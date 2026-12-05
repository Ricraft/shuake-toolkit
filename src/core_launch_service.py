"""Yatori and Autovisor launch preparation for the Web-only launcher."""

from __future__ import annotations

import locale
import os
import socket
import threading
import time

from src.config_service import ConfigService
from src.windows_integrity import yatori_integrity_error


class CoreLaunchService:
    """Validate one core, prepare its environment, and submit its process."""

    def __init__(self, launcher):
        self.launcher = launcher

    def batch_skip_reason(self, core: str) -> str:
        """Read saved configuration without launching a login or installing anything."""
        launcher = self.launcher
        if core == "yatori":
            config = launcher._load_yatori_config_data()
            error = launcher._validate_yatori_runtime(config.get("users") or [])
            if error:
                return error
            if not launcher._get_yatori_command()[0]:
                return "Yatori 核心尚未安装"
        elif core == "autovisor":
            config = launcher._load_autovisor_config_data()
            if not launcher._get_autovisor_entry_path(bool(config.get("multi_mode")))[0]:
                return "Autovisor 核心尚未安装完整"
            error = launcher._validate_autovisor_runtime(
                config.get("accounts") or [], bool(config.get("multi_mode")),
            )
            if error:
                return error
        elif core == "zhs":
            session = launcher._get_zhs_service().session_state(verify=False)
            if not session.get("logged_in"):
                return "ZHS 尚未登录或登录已失效，请先扫码登录"
        return ""

    def _sync_question_bank_settings(self, core):
        launcher = self.launcher
        label = "Yatori" if core == "yatori" else "ZHS"
        try:
            with launcher.__dict__.setdefault("_web_settings_transaction_lock", threading.RLock()):
                if core == "yatori":
                    launcher._sync_yatori_ai_settings()
                else:
                    launcher._sync_zhs_runtime_settings()
        except Exception as exc:
            launcher.log_system(f"同步 {label} 题库设置失败（{type(exc).__name__}）")
            return f"无法写入 {label} 题库设置"
        return None

    def start_yatori(self) -> bool:
        launcher = self.launcher
        if launcher.running.get("yatori") or launcher.starting.get("yatori"):
            self._sync_question_bank_settings("yatori")
            launcher.log_system("Yatori 已经在运行或启动中")
            return True
        if not launcher._get_runtime_coordinator().prepare_start("yatori"):
            return False

        launcher.yatori_path = launcher.find_yatori_path(launcher.get_base_dir())
        config_path = os.path.join(launcher.yatori_path, "config.yaml")
        if not os.path.exists(config_path):
            launcher.log_system(f"错误: 未找到配置文件 {config_path}")
            launcher._show_error(
                "启动失败",
                "未找到 config.yaml 配置文件\n请使用配置生成器创建配置",
            )
            return launcher._reject_runtime_start(
                "yatori",
                "未找到 Yatori 的 config.yaml，请先保存配置",
                failure_kind="configuration",
            )

        saved_config = launcher._load_yatori_config_data()
        runtime_validation_error = launcher._validate_yatori_runtime(
            saved_config.get("users") or [],
        )
        if runtime_validation_error:
            launcher.log_system(
                f"Yatori 启动已取消: {runtime_validation_error}"
            )
            return launcher._reject_runtime_start(
                "yatori",
                runtime_validation_error,
                failure_kind="configuration",
            )

        command, entry_path = launcher._get_yatori_command()
        if not command:
            launcher.log_system("错误: 未找到 Yatori 可执行文件")
            launcher._show_error("启动失败", "未找到 Yatori 可执行文件")
            return launcher._reject_runtime_start(
                "yatori",
                "未找到 Yatori 可执行文件，请检查核心是否安装完整",
            )

        integrity_error = yatori_integrity_error(entry_path)
        if integrity_error:
            launcher.log_system(integrity_error)
            return launcher._reject_runtime_start("yatori", integrity_error, failure_kind="configuration")

        launcher._sync_yatori_question_bank_url()
        sync_error = self._sync_question_bank_settings("yatori")
        if sync_error:
            return launcher._reject_runtime_start("yatori", sync_error, failure_kind="configuration")
        if not launcher._claim_runtime_start("yatori"):
            if launcher._last_start_failure_kind.get("yatori") == "system":
                return False
            launcher.log_system("Yatori 已经在运行或启动中")
            return True

        launcher.log_system("正在启动 Yatori...")
        launcher.log_system(f"Yatori 入口: {entry_path}")
        return launcher._get_runtime_process_service().start(
            core="yatori",
            label="Yatori",
            command=command,
            cwd=launcher.yatori_path,
            encodings=launcher._build_encoding_candidates(
                "utf-8-sig",
                "utf-8",
                "gb18030",
                "gbk",
                "cp936",
            ),
        )

    def prepare_autovisor_question_bank(self) -> None:
        launcher = self.launcher
        if not launcher.question_bank.running:
            launcher.log_system("[Autovisor] 正在启动题库服务器...")
            launcher.start_question_bank(silent=True)
            for _ in range(30):
                if launcher.stop_requested.get("autovisor"):
                    return
                time.sleep(0.1)
        else:
            launcher.log_system("[Autovisor] 题库服务器已在运行")

        port = launcher.question_bank.port
        result = None
        for attempt in range(3):
            if launcher.stop_requested.get("autovisor"):
                return
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(2)
                result = sock.connect_ex(("127.0.0.1", port))
            if result == 0:
                launcher.log_system(
                    f"[Autovisor] 题库服务器验证成功 (尝试 {attempt + 1})"
                )
                return
            launcher.log_system(
                f"[Autovisor] 端口验证失败 (尝试 {attempt + 1}/3)，等待2秒..."
            )
            for _ in range(20):
                if launcher.stop_requested.get("autovisor"):
                    return
                time.sleep(0.1)
        launcher.log_system(
            f"[Autovisor] 警告: 题库服务器验证失败，错误码 {result}，继续启动..."
        )

    def build_autovisor_runtime_env(self):
        launcher = self.launcher
        environment = os.environ.copy()
        question_bank_url = launcher.get_question_bank_url()
        if question_bank_url:
            environment["QB_URL"] = question_bank_url
            launcher.log_system(
                f"[Autovisor] 设置题库URL: {question_bank_url}"
            )
        else:
            launcher.log_system(
                "[Autovisor] 警告: 题库服务器未启动，使用默认URL"
            )
        return environment

    def _prepare_autovisor_python_runtime(self, *, runtime_state):
        """Return ``(status, executable)`` after preparing script mode."""
        launcher = self.launcher
        python_executable = launcher.get_python_executable()
        if not python_executable:
            launcher.log_system("错误: 未找到 Python 解释器")
            launcher._show_error(
                "启动失败",
                "未找到 Python 解释器\n请确保已安装 Python 并添加到环境变量",
            )
            launcher._reject_runtime_start(
                "autovisor",
                "未找到可用的 Python 解释器",
            )
            return "failed", None

        captcha_ready, captcha_error = launcher._ensure_autovisor_captcha_runtime(
            python_executable
        )
        if not captcha_ready:
            launcher.log_system(
                f"警告: Autovisor 人机验证依赖不可用（{captcha_error or '未知原因'}）"
            )
            launcher.log_system(
                "登录时如遇滑块验证，请在浏览器窗口中手动拖动完成，或改用扫码登录。"
            )

        missing_dependencies = launcher._check_autovisor_dependencies(
            python_executable
        )
        needs_browser = bool(runtime_state["needs_playwright_browser"])
        if not missing_dependencies and not needs_browser:
            return "ready", python_executable

        if missing_dependencies:
            package_names = ", ".join(
                sorted({item[1] for item in missing_dependencies})
            )
            launcher.log_system(
                "检测到当前 Python 环境缺少 Autovisor 依赖: "
                f"{package_names}"
            )
            for module_name, package_name, error in missing_dependencies:
                if error:
                    launcher.log_system(
                        f"依赖检查失败 [{module_name}/{package_name}]: {error}"
                    )
        if needs_browser:
            launcher.log_system(
                "未检测到可用 Chrome/Edge，将自动安装 Playwright Chromium "
                "作为浏览器回退。"
            )

        accepted = launcher._install_autovisor_dependencies_async(
            python_executable,
            missing_dependencies,
            ensure_playwright_browser=needs_browser,
        )
        if accepted or launcher.autovisor_installing:
            return "installing", python_executable
        launcher._reject_runtime_start(
            "autovisor",
            "Autovisor 依赖安装任务未能启动",
        )
        return "failed", None

    def start_autovisor(self) -> bool:
        launcher = self.launcher
        if not launcher._get_runtime_coordinator().prepare_start("autovisor"):
            return False
        if launcher.autovisor_installing:
            launcher.log_system(
                "Autovisor 依赖安装中，请等待安装完成后自动启动。"
            )
            return True
        if launcher.running.get("autovisor") or launcher.starting.get(
            "autovisor"
        ):
            launcher.log_system("Autovisor 已经在运行或启动中")
            return True

        launcher.autovisor_path = launcher.find_autovisor_path(
            launcher.get_base_dir()
        )
        multi_mode = launcher._get_autovisor_multi_mode()
        (
            script_path,
            script_name,
            exact_match,
            is_executable,
        ) = launcher._get_autovisor_entry_path(multi_mode)
        if not script_path:
            launcher.log_system(
                "错误: 未找到 Autovisor 入口文件，目录: "
                f"{launcher.autovisor_path}"
            )
            launcher._show_error(
                "启动失败",
                "Autovisor 目录中未找到可用入口文件\n"
                "请检查 Autovisor 包是否完整",
            )
            return launcher._reject_runtime_start(
                "autovisor",
                "未找到 Autovisor 入口文件，请检查核心是否安装完整",
            )

        config_path = os.path.join(launcher.autovisor_path, "configs.ini")
        if not os.path.exists(config_path):
            launcher.log_system(f"错误: 未找到配置文件 {config_path}")
            launcher._show_error(
                "启动失败",
                "未找到 configs.ini 配置文件\n请使用配置生成器创建配置",
            )
            return launcher._reject_runtime_start(
                "autovisor",
                "未找到 Autovisor 的 configs.ini，请先保存配置",
                failure_kind="configuration",
            )

        saved_config = launcher._load_autovisor_config_data()
        runtime_validation_error = launcher._validate_autovisor_runtime(
            saved_config.get("accounts") or [],
            multi_mode,
        )
        if runtime_validation_error:
            launcher.log_system(
                f"Autovisor 启动已取消: {runtime_validation_error}"
            )
            return launcher._reject_runtime_start(
                "autovisor",
                runtime_validation_error,
                failure_kind="configuration",
            )

        runtime_state = launcher._prepare_autovisor_config(
            config_path,
            multi_mode,
        )
        for summary in runtime_state["browser_summaries"]:
            launcher.log_system(summary)

        python_executable = None
        if is_executable:
            launcher.log_system(
                "检测到 Autovisor 可执行版，将直接启动 EXE。"
            )
        else:
            runtime_status, python_executable = (
                self._prepare_autovisor_python_runtime(
                    runtime_state=runtime_state,
                )
            )
            if runtime_status != "ready":
                return runtime_status == "installing"

        if not launcher._claim_runtime_start("autovisor"):
            if launcher._last_start_failure_kind.get("autovisor") == "system":
                return False
            launcher.log_system("Autovisor 已经在运行或启动中")
            return True

        launcher.log_system("正在启动 Autovisor...")
        launcher.log("autovisor", "正在启动任务...")
        launcher.log_system(f"Autovisor 目录: {launcher.autovisor_path}")
        launcher.log_system(f"Autovisor 入口: {script_name}")
        if is_executable:
            launcher.log_system("启动方式: 直接运行 EXE")
            launcher.log_system(
                "提示: 当前 Autovisor 为可执行版，已跳过 Python 依赖检查。"
            )
        else:
            launcher.log_system(f"Python 解释器: {python_executable}")
            if not exact_match:
                expected_name = (
                    "Autovisor_Multi.py" if multi_mode else "Autovisor.py"
                )
                launcher.log_system(
                    f"警告: 未找到请求入口 {expected_name}，"
                    f"已回落到 {script_name}"
                )

        command = (
            [script_path]
            if is_executable
            else [python_executable, script_path]
        )
        return launcher._get_runtime_process_service().start(
            core="autovisor",
            label="Autovisor",
            command=command,
            cwd=launcher.autovisor_path,
            encodings=launcher._build_encoding_candidates(
                locale.getpreferredencoding(False),
                "utf-8",
                "gb18030",
                "gbk",
            ),
            before_launch=self.prepare_autovisor_question_bank,
            env_factory=self.build_autovisor_runtime_env,
        )


    def start_autovisor_course(
        self,
        *,
        course_url: str,
        account_id: int,
        max_minutes=None,
    ) -> bool:
        """用 --course-url 启动 Autovisor，只跑单一课程不改配置。"""
        launcher = self.launcher
        if launcher.running.get("autovisor") or launcher.starting.get(
            "autovisor"
        ):
            launcher.log_system("Autovisor 已经在运行或启动中")
            return True
        if not launcher._get_runtime_coordinator().prepare_start("autovisor"):
            return False
        if launcher.autovisor_installing:
            launcher.log_system(
                "Autovisor 依赖安装中，请等待安装完成后自动启动。"
            )
            return True
        if not ConfigService.is_zhihuishu_course_url(course_url):
            return launcher._reject_runtime_start(
                "autovisor",
                "课程链接无效，必须是智慧树官方 HTTPS 地址",
                failure_kind="configuration",
            )

        launcher.autovisor_path = launcher.find_autovisor_path(
            launcher.get_base_dir()
        )
        (
            script_path,
            _script_name,
            _exact_match,
            is_executable,
        ) = launcher._get_autovisor_entry_path(False)
        if not script_path:
            return launcher._reject_runtime_start(
                "autovisor",
                "未找到 Autovisor 单账号入口文件，请检查核心是否安装完整",
            )
        if is_executable:
            return launcher._reject_runtime_start(
                "autovisor",
                "当前 Autovisor 是 EXE 版本，不支持单课程覆盖启动",
                failure_kind="configuration",
            )

        config_path = os.path.join(launcher.autovisor_path, "configs.ini")
        if not os.path.exists(config_path):
            return launcher._reject_runtime_start(
                "autovisor",
                "未找到 Autovisor 的 configs.ini，请先保存配置",
                failure_kind="configuration",
            )

        accounts = launcher._load_autovisor_config_data().get("accounts") or []
        target = None
        for account in accounts:
            if not isinstance(account, dict):
                continue
            try:
                if int(account.get("account_id") or 0) == int(account_id):
                    target = account
                    break
            except (TypeError, ValueError):
                continue
        if target is None:
            return launcher._reject_runtime_start(
                "autovisor",
                f"Autovisor 账号 {account_id} 不存在",
                failure_kind="configuration",
            )
        if not str(target.get("username") or "").strip() or not str(
            target.get("password") or ""
        ):
            return launcher._reject_runtime_start(
                "autovisor",
                f"Autovisor 账号 {account_id} 尚未完整填写账号和密码",
                failure_kind="configuration",
            )

        runtime_state = launcher._prepare_autovisor_config(config_path, False)
        for summary in runtime_state["browser_summaries"]:
            launcher.log_system(summary)

        runtime_status, python_executable = (
            self._prepare_autovisor_python_runtime(
                runtime_state=runtime_state,
            )
        )
        if runtime_status != "ready":
            return runtime_status == "installing"

        if not launcher._claim_runtime_start("autovisor"):
            if launcher._last_start_failure_kind.get("autovisor") == "system":
                return False
            launcher.log_system("Autovisor 已经在运行或启动中")
            return True

        if max_minutes is not None and str(max_minutes).strip():
            try:
                launcher._apply_course_limit_overlay(max_minutes)
            except Exception as exc:
                launcher._release_course_run_overlay("autovisor")
                launcher.log_system(f"应用单课程时长上限失败: {exc}")

        launcher.log_system("正在启动 Autovisor 单课程任务...")
        launcher.log("autovisor", "正在启动单课程任务...")
        launcher.log_system(f"仅运行课程: {course_url}")
        command = [
            python_executable,
            script_path,
            "--config",
            config_path,
            "--account-id",
            str(int(account_id)),
            "--course-url",
            course_url,
        ]

    @staticmethod
    def _describe_zhs_courses(courses) -> str:
        """把勾选的课程拼成一行可读说明，写进控制台日志。"""
        names = []
        for item in courses or ():
            if isinstance(item, dict):
                name = item.get("label") or item.get("name") or item.get("key") or ""
            else:
                name = item
            name = str(name or "").strip()
            if name:
                names.append(name)
        if not names:
            return ""
        if len(names) == 1:
            return names[0]
        return "共 %d 门（按勾选顺序逐门串行）：%s" % (len(names), "、".join(names))

    def start_zhs(
        self,
        *,
        action: str = "play",
        courses=None,
        submit_exam: bool = False,
        url: str | None = None,
    ) -> bool:
        """启动 ZHS 任务（刷课 / 作业 / 考试）。

        url 用于「验证码救援」：直接用课程学习页地址重跑那一门课。
        """
        launcher = self.launcher
        if launcher.running.get("zhs") or launcher.starting.get("zhs"):
            self._sync_question_bank_settings("zhs")
            launcher.log_system("ZHS 已经在运行或启动中")
            return True

        service = launcher._get_zhs_service()
        env = service.environment_state(refresh=True)
        if not env.get("ready"):
            message = env.get("message") or "ZHS 运行环境不可用"
            prepare = getattr(launcher, "_request_zhs_runtime_prepare", None)
            started = False
            if callable(prepare):
                try:
                    started = bool(prepare(force=True))
                except Exception:
                    started = False
            if started:
                message = (
                    "ZHS 运行环境缺失，正在后台准备（首次可能需要几分钟）；"
                    "完成后请重新点击启动核心。"
                )
            elif getattr(launcher, "_zhs_runtime_prepare_running", False):
                message = "ZHS 运行环境正在后台准备中，完成后请重新点击启动核心。"
            return launcher._reject_runtime_start(
                "zhs", message, failure_kind="dependency",
            )

        session = service.session_state(verify=True)
        if not session.get("logged_in"):
            message = (
                session.get("message")
                or "ZHS 账号尚未登录，请先在 ZHS 页面扫码登录"
            )
            return launcher._reject_runtime_start(
                "zhs", message, failure_kind="configuration",
            )

        sync_error = self._sync_question_bank_settings("zhs")
        if sync_error:
            return launcher._reject_runtime_start("zhs", sync_error, failure_kind="configuration")
        try:
            args = service.build_command(
                action, courses, submit_exam=submit_exam, url=url,
            )
        except ValueError as exc:
            return launcher._reject_runtime_start(
                "zhs", str(exc), failure_kind="configuration",
            )

        service.ensure_account_dirs()
        if not launcher._claim_runtime_start("zhs"):
            if launcher._last_start_failure_kind.get("zhs") == "system":
                return False
            launcher.log_system("ZHS 已经在运行或启动中")
            return True

        if url:
            # 新的重跑会重新观察验证码日志，先把上一次的提示清掉
            launcher._zhs_captcha_hint = None
        # 新一轮任务：清掉上一轮的失败标记和课程名缓存
        launcher._zhs_run_had_failure = False
        formatter = getattr(launcher, "_zhs_log_formatter", None)
        if formatter is not None:
            formatter.reset()

        labels = {"play": "开始刷课", "homework": "开始写作业", "exam": "开始考试"}
        label = labels.get(action, action)
        if url:
            label = "重新刷这一门"
        launcher.log_system("正在启动 ZHS（" + label + "）...")
        launcher.log("zhs", "正在启动 ZHS（" + label + "）...")
        summary = self._describe_zhs_courses(courses)
        if summary:
            launcher.log_system("本次课程：" + summary)
            launcher.log("zhs", "本次课程：" + summary)
        elif url:
            launcher.log_system("按课程链接重跑：" + str(url))
            launcher.log("zhs", "按课程链接重跑：" + str(url))
        command = [str(service.venv_python())] + list(args)
        launcher.log_system("执行命令: " + " ".join(command))
        return launcher._get_runtime_process_service().start(
            core="zhs",
            label="ZHS",
            command=command,
            cwd=str(service.account_dir()),
            encodings=launcher._build_encoding_candidates(
                "utf-8", "gb18030", "gbk", "cp936",
            ),
        )
