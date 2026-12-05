import inspect
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import 统一启动器 as launcher_module
from src.config_service import ConfigService
from src.dependencies import CORE_DEPENDENCIES, OPTIONAL_DEPENDENCIES
from src.launcher_api import WebLauncherAPI
from 统一启动器 import UnifiedLauncher


class _Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self


class _Events:
    def __init__(self):
        self.closing = _Event()


class _Window:
    def __init__(self, selection=None, evaluate_result=True, evaluate_error=None):
        self.events = _Events()
        self.selection = selection
        self.evaluate_result = evaluate_result
        self.evaluate_error = evaluate_error
        self.evaluate_calls = []
        self.destroyed = False

    def create_file_dialog(self, *_args, **_kwargs):
        return self.selection

    def evaluate_js(self, script):
        self.evaluate_calls.append(script)
        if self.evaluate_error:
            raise self.evaluate_error
        return self.evaluate_result

    def destroy(self):
        self.destroyed = True


class WebOnlyLauncherTests(unittest.TestCase):
    def test_launcher_has_no_tk_runtime_contract(self):
        source = Path(launcher_module.__file__).read_text(encoding="utf-8")
        forbidden = (
            "import tkinter",
            "from tkinter",
            "tk.Tk(",
            "ui_mode",
            "messagebox",
            "filedialog",
            "_init_apple_ui",
        )
        for token in forbidden:
            with self.subTest(token=token):
                self.assertNotIn(token, source)

        self.assertEqual(
            list(inspect.signature(UnifiedLauncher.__init__).parameters),
            ["self"],
        )

    def test_pywebview_is_a_required_launcher_dependency(self):
        core_modules = {dependency.module for dependency in CORE_DEPENDENCIES}
        self.assertIn("webview", core_modules)
        self.assertEqual(OPTIONAL_DEPENDENCIES, ())

    def test_frontend_api_calls_exist_on_web_bridge(self):
        project_root = Path(launcher_module.__file__).resolve().parent
        frontend = (project_root / "web" / "app.js").read_text(encoding="utf-8")
        frontend += (project_root / "web" / "onboarding.js").read_text(encoding="utf-8")
        called_methods = set(re.findall(r"apiCall\(['\"]([a-z_]+)['\"]", frontend))
        called_methods.update(re.findall(r"\bapi\.([a-z_]+)\(", frontend))
        bridge_methods = {
            name
            for name, member in inspect.getmembers(WebLauncherAPI, inspect.isfunction)
            if not name.startswith("_")
        }

        self.assertTrue(called_methods)
        self.assertEqual(called_methods - bridge_methods, set())

    def test_attach_web_window_registers_close_handler_and_applies_preferences(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        window = _Window()
        calls = []
        launcher._apply_window_preferences = lambda initial=False: calls.append(initial)

        launcher.attach_web_window(window)

        self.assertIs(launcher.web_window, window)
        self.assertEqual(window.events.closing.handlers, [launcher._handle_web_window_closing])
        self.assertEqual(calls, [True])

    def test_feedback_sound_failure_is_logged_once(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher._preference_enabled = lambda *_args, **_kwargs: True
        logs = []
        launcher.log_system = logs.append

        def fail_message_beep(_value):
            raise OSError("audio unavailable")

        with patch.object(
            launcher_module,
            "winsound",
            SimpleNamespace(MB_ICONHAND=1, MB_OK=2, MessageBeep=fail_message_beep),
        ):
            launcher._play_feedback_sound()
            launcher._play_feedback_sound(error=True)

        self.assertEqual(len(logs), 1)
        self.assertIn("播放提示音失败", logs[0])
        self.assertIn("audio unavailable", logs[0])

    def test_exit_confirmation_requests_are_coalesced_until_modal_runs(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = _Window(evaluate_result=True)
        launcher._exit_confirmation_pending = False
        scheduled = []
        launcher._after = lambda delay, callback: scheduled.append((delay, callback))
        launcher.log_system = lambda _message: None
        launcher.on_closing = lambda **_kwargs: self.fail(
            "available modal must not trigger fallback exit"
        )

        self.assertTrue(launcher._request_web_exit_confirmation())
        self.assertTrue(launcher._request_web_exit_confirmation())
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 100)
        self.assertTrue(launcher._exit_confirmation_pending)

        self.assertTrue(scheduled[0][1]())
        self.assertFalse(launcher._exit_confirmation_pending)
        self.assertEqual(len(launcher.web_window.evaluate_calls), 1)

    def test_missing_exit_modal_falls_back_to_confirmed_safe_exit(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = _Window(evaluate_result=False)
        launcher._exit_confirmation_pending = True
        logs = []
        exits = []
        launcher.log_system = logs.append
        launcher.on_closing = lambda confirmed=False: exits.append(confirmed)

        self.assertFalse(launcher._show_web_exit_confirmation())

        self.assertEqual(exits, [True])
        self.assertFalse(launcher._exit_confirmation_pending)
        self.assertTrue(any("安全关闭" in message for message in logs))

    def test_exit_modal_script_failure_is_visible_and_safely_exits(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = _Window(
            evaluate_error=RuntimeError("web renderer unavailable")
        )
        launcher._exit_confirmation_pending = True
        logs = []
        exits = []
        launcher.log_system = logs.append
        launcher.on_closing = lambda confirmed=False: exits.append(confirmed)

        self.assertFalse(launcher._show_web_exit_confirmation())

        self.assertEqual(exits, [True])
        self.assertTrue(
            any("RuntimeError('web renderer unavailable')" in message for message in logs)
        )

    def test_exit_confirmation_schedule_failure_does_not_trap_window(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = _Window()
        launcher._exit_confirmation_pending = False
        logs = []
        launcher.log_system = logs.append

        def reject_schedule(_delay, _callback):
            raise RuntimeError("timer unavailable")

        launcher._after = reject_schedule

        self.assertFalse(launcher._request_web_exit_confirmation())
        self.assertFalse(launcher._exit_confirmation_pending)
        self.assertTrue(any("timer unavailable" in message for message in logs))

    def test_window_close_cleans_up_when_confirmation_cannot_be_scheduled(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher._allow_webview_close = False
        launcher._preference_enabled = lambda *_args, **_kwargs: False
        launcher._request_web_exit_confirmation = lambda: False
        exits = []
        launcher.on_closing = lambda confirmed=False: exits.append(confirmed)

        result = launcher._handle_web_window_closing()

        self.assertFalse(result)
        self.assertEqual(exits, [True])

    def test_frontend_confirm_exit_waits_for_backend_and_restores_failure_ui(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        source = frontend.split("async function confirmExit()", 1)[1].split(
            "function showBgModal", 1
        )[0]

        self.assertIn("await api.perform_action('exit_app')", source)
        self.assertIn("if (result?.ok === false)", source)
        self.assertIn("showToast(error?.message || '退出失败，请重试', 'error')", source)
        self.assertIn("showExitModal()", source)
        self.assertLess(
            source.index("await api.perform_action('exit_app')"),
            source.index("try { window.close(); }"),
        )

    def test_browser_path_dialog_uses_webview_window(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = _Window(selection=[r"C:\Program Files\Browser\browser.exe"])

        with patch.object(launcher_module, "webview", object()):
            result = launcher.browse_browser_path_for_web()

        self.assertEqual(
            result,
            {"ok": True, "path": r"C:\Program Files\Browser\browser.exe"},
        )

    def test_unconfirmed_headless_exit_does_not_stop_running_core(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = None
        launcher.running = {"yatori": True, "autovisor": False, "practice": False}
        events = []
        launcher._preference_enabled = lambda *_args, **_kwargs: False
        launcher.log_system = events.append
        launcher._cancel_scheduled_callbacks = lambda: events.append(
            "cancel_timers"
        )
        launcher.stop_all = lambda: events.append("stop_all")
        launcher.stop_question_bank = lambda: events.append("stop_question_bank")
        launcher._close_main_window = lambda: events.append("close")

        launcher.on_closing(confirmed=False)

        self.assertNotIn("stop_all", events)
        self.assertNotIn("close", events)
        self.assertNotIn("cancel_timers", events)
        self.assertTrue(any("取消未确认" in entry for entry in events))

    def test_confirmed_exit_stops_active_course_fetch_without_core_task(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = None
        launcher.running = {"yatori": False, "autovisor": False, "practice": False}
        events = []
        launcher._course_api_service = SimpleNamespace(
            stop_active_fetch=lambda: events.append("stop_course_fetch")
        )
        launcher._preference_enabled = lambda *_args, **_kwargs: False
        launcher._cancel_scheduled_callbacks = lambda: events.append(
            "cancel_timers"
        )
        launcher.stop_question_bank = lambda: events.append("stop_question_bank")
        launcher._close_main_window = lambda: events.append("close")

        launcher.on_closing(confirmed=True)

        self.assertEqual(
            events,
            [
                "cancel_timers",
                "stop_course_fetch",
                "stop_question_bank",
                "close",
            ],
        )

    def test_stop_all_also_stops_active_course_fetch(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        events = []
        launcher._course_api_service = SimpleNamespace(
            stop_active_fetch=lambda: events.append("stop_course_fetch")
        )
        launcher.log_system = lambda _message: None
        launcher.stop_yatori = lambda: events.append("stop_yatori")
        launcher.stop_autovisor = lambda: events.append("stop_autovisor")
        launcher.stop_practice_mode = lambda: events.append("stop_practice")
        launcher.stop_zhs = lambda: events.append("stop_zhs")

        result = launcher.stop_all()

        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            events,
            [
                "stop_course_fetch",
                "stop_yatori",
                "stop_autovisor",
                "stop_practice",
                "stop_zhs",
            ],
        )

    def test_web_start_action_returns_the_actual_launch_rejection(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher._last_start_error = {}
        launcher.start_yatori = lambda: launcher._reject_runtime_start(
            "yatori",
            "缺少 Yatori 配置",
        )
        launcher.get_web_initial_state = lambda: {"runtime": {}}

        result = launcher.perform_web_action("start", "yatori")

        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "缺少 Yatori 配置")
        self.assertIn("state", result)

    def test_start_yatori_rejects_missing_config_immediately(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.running = {"yatori": False}
        launcher.starting = {"yatori": False}
        launcher._last_start_error = {}
        launcher.log_system = lambda _message: None
        launcher._show_error = lambda _title, _message: None

        with tempfile.TemporaryDirectory() as temp_dir:
            launcher.get_base_dir = lambda: temp_dir
            launcher.find_yatori_path = lambda _base_dir: temp_dir

            accepted = launcher.start_yatori()

        self.assertFalse(accepted)
        self.assertIn("config.yaml", launcher._last_start_error["yatori"])

    def test_start_yatori_rejects_blank_account_as_configuration_failure(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.running = {"yatori": False}
        launcher.starting = {"yatori": False}
        launcher._last_start_error = {}
        launcher._last_start_failure_kind = {}
        launcher.log_system = lambda _message: None
        launcher._show_error = lambda _title, _message: None
        launcher._load_yatori_config_data = lambda: {
            "users": [{"account": "", "password": ""}]
        }
        launcher._validate_yatori_runtime = ConfigService.validate_yatori_runtime

        with tempfile.TemporaryDirectory() as temp_dir:
            config = Path(temp_dir, "config.yaml")
            config.write_text("users: []\n", encoding="utf-8")
            launcher.get_base_dir = lambda: temp_dir
            launcher.find_yatori_path = lambda _base_dir: temp_dir

            accepted = launcher.start_yatori()

        self.assertFalse(accepted)
        self.assertIn("尚未配置", launcher._last_start_error["yatori"])
        self.assertEqual(
            launcher._last_start_failure_kind["yatori"],
            "configuration",
        )

    def test_start_autovisor_rejects_empty_courses_before_runtime_preparation(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher._get_autovisor_dependency_manager = lambda: SimpleNamespace(
            installing=False
        )
        launcher.running = {"autovisor": False}
        launcher.starting = {"autovisor": False}
        launcher._last_start_error = {}
        launcher.log_system = lambda _message: None
        launcher._show_error = lambda _title, _message: None
        launcher._get_autovisor_multi_mode = lambda: False
        launcher._load_autovisor_config_data = lambda: {
            "accounts": [{"username": "alice", "course_urls": []}]
        }
        launcher._validate_autovisor_runtime = (
            ConfigService.validate_autovisor_runtime
        )
        prepared = []
        launcher._prepare_autovisor_config = lambda *_args: prepared.append(True)

        with tempfile.TemporaryDirectory() as temp_dir:
            entry = Path(temp_dir, "Autovisor.py")
            config = Path(temp_dir, "configs.ini")
            entry.write_text("# fixture", encoding="utf-8")
            config.write_text("[course-url]\nURL1 =\n", encoding="utf-8")
            launcher.get_base_dir = lambda: temp_dir
            launcher.find_autovisor_path = lambda _base_dir: temp_dir
            launcher._get_autovisor_entry_path = lambda _multi: (
                str(entry),
                entry.name,
                True,
                False,
            )

            accepted = launcher.start_autovisor()

        self.assertFalse(accepted)
        self.assertIn("尚未配置课程链接", launcher._last_start_error["autovisor"])
        self.assertEqual(prepared, [])

    def test_practice_mode_uses_shared_monitor_and_tracks_runtime_state(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.processes = {"yatori": None, "autovisor": None, "practice": None}
        launcher.running = {"yatori": False, "autovisor": False, "practice": False}
        launcher.starting = {"yatori": False, "autovisor": False, "practice": False}
        launcher.stop_requested = {"yatori": False, "autovisor": False, "practice": False}
        launcher.question_bank = SimpleNamespace(running=True)
        launcher.log_system = lambda _message: None
        launcher.get_python_executable = lambda: "python.exe"
        launcher._load_autovisor_config_data = lambda: {
            "accounts": [{"account_id": 7}]
        }
        launcher._as_int = lambda value, default=0: int(value or default)
        launcher._get_subprocess_window_kwargs = lambda: (0, None)
        launcher._build_encoding_candidates = lambda *_values: ("utf-8",)
        monitor_calls = []
        launcher._get_runtime_process_service = lambda: SimpleNamespace(
            monitor=lambda **kwargs: monitor_calls.append(kwargs) or True
        )
        process = SimpleNamespace(poll=lambda: None)

        with tempfile.TemporaryDirectory() as temp_dir:
            launcher.autovisor_path = temp_dir
            Path(temp_dir, "Practice_Mode.py").write_text(
                "# fixture",
                encoding="utf-8",
            )
            with patch.object(
                launcher_module.subprocess,
                "Popen",
                return_value=process,
            ) as popen:
                result = launcher.start_practice_mode_from_web(0)

        self.assertTrue(result["ok"])
        self.assertTrue(launcher.running["practice"])
        self.assertIs(launcher.processes["practice"], process)
        self.assertEqual(launcher.practice_account_id, 7)
        self.assertEqual(monitor_calls[0]["core"], "practice")
        self.assertEqual(monitor_calls[0]["output_source"], "autovisor")
        self.assertEqual(
            popen.call_args.args[0][-2:],
            ["--account-id", "7"],
        )

    def test_practice_mode_process_failure_releases_atomic_start_claim(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.processes = {"yatori": None, "autovisor": None, "practice": None}
        launcher.running = {"yatori": False, "autovisor": False, "practice": False}
        launcher.starting = {"yatori": False, "autovisor": False, "practice": False}
        launcher.stop_requested = {"yatori": False, "autovisor": False, "practice": False}
        launcher.question_bank = SimpleNamespace(running=True)
        launcher.log_system = lambda _message: None
        launcher.get_python_executable = lambda: "python.exe"
        launcher._load_autovisor_config_data = lambda: {
            "accounts": [{"account_id": 1}]
        }
        launcher._as_int = lambda value, default=0: int(value or default)
        launcher._get_subprocess_window_kwargs = lambda: (0, None)

        with tempfile.TemporaryDirectory() as temp_dir:
            launcher.autovisor_path = temp_dir
            Path(temp_dir, "Practice_Mode.py").write_text(
                "# fixture",
                encoding="utf-8",
            )
            with patch.object(
                launcher_module.subprocess,
                "Popen",
                side_effect=OSError("cannot spawn"),
            ):
                result = launcher.start_practice_mode_from_web()

        self.assertFalse(result["ok"])
        self.assertIn("cannot spawn", result["message"])
        self.assertFalse(launcher.starting["practice"])
        self.assertFalse(launcher.running["practice"])
        self.assertIsNone(launcher.processes["practice"])
        self.assertIsNone(launcher.practice_account_id)

    def test_practice_mode_question_bank_failure_releases_start_claim(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.processes = {"yatori": None, "autovisor": None, "practice": None}
        launcher.running = {"yatori": False, "autovisor": False, "practice": False}
        launcher.starting = {"yatori": False, "autovisor": False, "practice": False}
        launcher.stop_requested = {"yatori": False, "autovisor": False, "practice": False}
        launcher.question_bank = SimpleNamespace(running=False)
        launcher.log_system = lambda _message: None
        launcher.get_python_executable = lambda: "python.exe"
        launcher._load_autovisor_config_data = lambda: {
            "accounts": [{"account_id": 1}]
        }
        launcher._as_int = lambda value, default=0: int(value or default)
        launcher.start_question_bank = lambda **_kwargs: (_ for _ in ()).throw(
            OSError("question bank failed")
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            launcher.autovisor_path = temp_dir
            Path(temp_dir, "Practice_Mode.py").write_text(
                "# fixture",
                encoding="utf-8",
            )
            result = launcher.start_practice_mode_from_web()

        self.assertFalse(result["ok"])
        self.assertIn("question bank failed", result["message"])
        self.assertFalse(launcher.starting["practice"])
        self.assertFalse(launcher.running["practice"])
        self.assertIsNone(launcher.practice_account_id)

    def test_practice_mode_rejects_unsuccessful_question_bank_start(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.processes = {"practice": None}
        launcher.running = {"practice": False}
        launcher.starting = {"practice": False}
        launcher.stop_requested = {"practice": False}
        launcher.question_bank = SimpleNamespace(running=False)
        launcher.log_system = lambda _message: None
        launcher.get_python_executable = lambda: "python.exe"
        launcher._load_autovisor_config_data = lambda: {
            "accounts": [{"account_id": 1}]
        }
        launcher._as_int = lambda value, default=0: int(value or default)
        launcher.start_question_bank = lambda **_kwargs: False

        with tempfile.TemporaryDirectory() as temp_dir:
            launcher.autovisor_path = temp_dir
            Path(temp_dir, "Practice_Mode.py").write_text(
                "# fixture",
                encoding="utf-8",
            )
            with patch.object(launcher_module.subprocess, "Popen") as popen:
                result = launcher.start_practice_mode_from_web()

        self.assertFalse(result["ok"])
        self.assertIn("题库服务器启动失败", result["message"])
        popen.assert_not_called()
        self.assertFalse(launcher.starting["practice"])
        self.assertFalse(launcher.running["practice"])
        self.assertIsNone(launcher.practice_account_id)

    def test_practice_mode_rejects_stale_account_index_before_claiming_start(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.processes = {"practice": None}
        launcher.running = {"practice": False}
        launcher.starting = {"practice": False}
        launcher.stop_requested = {"practice": False}
        launcher.autovisor_path = str(Path(launcher_module.__file__).parent / "Autovisor")
        launcher.log_system = lambda _message: None
        launcher.get_python_executable = lambda: "python.exe"
        launcher._load_autovisor_config_data = lambda: {
            "accounts": [{"account_id": 3}]
        }

        result = launcher.start_practice_mode_from_web(9)

        self.assertFalse(result["ok"])
        self.assertIn("账号不存在", result["message"])
        self.assertFalse(launcher.starting["practice"])

    def test_practice_mode_bridge_forwards_selected_account(self):
        calls = []
        bridge = WebLauncherAPI(
            SimpleNamespace(
                start_practice_mode_from_web=lambda index: calls.append(index)
                or {"ok": True}
            )
        )

        result = bridge.start_practice_mode(4)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls, [4])

    def test_course_fetch_bridge_forces_user_requested_refresh(self):
        calls = []
        launcher = SimpleNamespace(
            get_autovisor_courses_from_web=lambda index, force_refresh=False: (
                calls.append(("zhs", index, force_refresh)) or {"ok": True}
            ),
            get_xuexitong_courses_from_web=lambda index, force_refresh=False: (
                calls.append(("xxt", index, force_refresh)) or {"ok": True}
            ),
        )
        bridge = WebLauncherAPI(launcher)

        self.assertTrue(bridge.get_autovisor_courses(2)["ok"])
        self.assertTrue(bridge.get_xuexitong_courses(3)["ok"])
        self.assertEqual(calls, [("zhs", 2, True), ("xxt", 3, True)])

    def test_practice_mode_stop_bridge_returns_backend_result(self):
        bridge = WebLauncherAPI(
            SimpleNamespace(
                stop_practice_mode_from_web=lambda: {
                    "ok": True,
                    "message": "stopped",
                }
            )
        )

        self.assertEqual(
            bridge.stop_practice_mode(),
            {"ok": True, "message": "stopped"},
        )

    def test_practice_mode_stop_action_clears_account_state(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        process = SimpleNamespace(poll=lambda: None)
        launcher.processes = {"practice": process}
        launcher.running = {"practice": True}
        launcher.starting = {"practice": False}
        launcher.stop_requested = {"practice": False}
        launcher.practice_account_id = 8
        launcher.log_system = lambda _message: None
        terminated = []
        launcher._terminate_process_tree = lambda item, label: terminated.append(
            (item, label)
        )

        result = launcher.stop_practice_mode_from_web()

        self.assertTrue(result["ok"])
        self.assertEqual(terminated, [(process, "刷题模式")])
        self.assertFalse(launcher.running["practice"])
        self.assertIsNone(launcher.practice_account_id)

    def test_practice_mode_frontend_passes_account_index(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        function_source = frontend.split("function getPracticeRuntimeState", 1)[1].split(
            "function extractCourseKey", 1
        )[0]

        self.assertIn(
            "apiCall('start_practice_mode', accountIndex)",
            function_source,
        )
        self.assertIn("apiCall('stop_practice_mode')", function_source)
        self.assertIn("runtime.running?.practice", function_source)
        self.assertIn("runtime.practice_account_id", function_source)
        self.assertNotIn("practiceModeRunning", function_source)
        self.assertNotIn("setTimeout(() =>", function_source)

    def test_zhihuishu_course_fetch_treats_empty_success_as_normal_state(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        function_source = frontend.split(
            "async function getAutovisorCourses", 1
        )[1].split("function clearCourseUrls", 1)[0]

        self.assertIn("Array.isArray(result.courses)", function_source)
        self.assertIn("当前账号暂无可刷课程", function_source)
        self.assertIn("showToast('当前账号暂无可刷课程', 'info')", function_source)
        self.assertNotIn("未获取到课程数据", function_source)

    def test_xuexitong_course_fetch_treats_empty_success_as_normal_state(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        function_source = frontend.split(
            "async function getXuexitongCourses", 1
        )[1].split("function showXuexitongCourseDialog", 1)[0]

        self.assertIn("Array.isArray(result.courses)", function_source)
        self.assertIn("当前账号暂无可刷课程", function_source)
        self.assertIn("showToast('当前账号暂无可刷课程', 'info')", function_source)
        self.assertNotIn("未获取到课程数据", function_source)

    def test_course_fetch_result_timers_cannot_override_new_buttons(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        zhs_source = frontend.split(
            "async function getAutovisorCourses", 1
        )[1].split("function clearCourseUrls", 1)[0]
        xxt_source = frontend.split(
            "async function getXuexitongCourses", 1
        )[1].split("function showXuexitongCourseDialog", 1)[0]

        self.assertIn("let keepResultState = false", zhs_source)
        self.assertIn("keepResultState = true", zhs_source)
        self.assertIn("if (btn && !keepResultState)", zhs_source)
        self.assertIn("const resultBtn = btn", zhs_source)
        self.assertIn("if (resultBtn.isConnected)", zhs_source)
        self.assertNotIn("const btn2 = document.getElementById", zhs_source)

        self.assertIn("const resultBtn = btn", xxt_source)
        self.assertIn("if (resultBtn.isConnected)", xxt_source)
        self.assertNotIn("const btn2 = document.getElementById", xxt_source)

    def test_zhihuishu_course_selection_dialog_preserves_existing_urls(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        zhs_source = frontend.split(
            "function showCourseSelectionDialog", 1
        )[1].split("let xxtCourseFetchRunning", 1)[0]

        self.assertIn("window._courseSelectExistingUrls = existingUrls", zhs_source)
        self.assertIn("mergeCourseUrls(existingUrls, selected)", zhs_source)
        self.assertIn("textarea.value = merged.join('\\n')", zhs_source)
        self.assertIn("course_urls = merged", zhs_source)
        self.assertIn("const saveResult = await saveSettings(false)", zhs_source)
        self.assertIn("if (!saveResult?.ok)", zhs_source)
        self.assertIn("课程已添加到当前页面，但尚未保存，请重试", zhs_source)
        self.assertNotIn("textarea.value = selected.join('\\n')", zhs_source)

    def test_xuexitong_course_selection_replaces_include_courses(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        xxt_source = frontend.split(
            "function showXuexitongCourseDialog", 1
        )[1].split("function syncYatoriPlatformCard", 1)[0]

        # 勾选结果直接覆盖 includeCourses，不再与旧配置合并
        self.assertIn("ta.value = selected.join('\\n')", xxt_source)
        self.assertNotIn("mergeCourseNames(", xxt_source)
        self.assertNotIn("window._xxtExistingCourseNames", xxt_source)
        self.assertIn("const saveResult = await saveSettings(false)", xxt_source)
        self.assertIn("if (!saveResult?.ok)", xxt_source)
        self.assertIn("课程已更新到当前页面，但尚未保存，请重试", xxt_source)

        # 已结束课程变暗、禁用勾选，并排到列表末尾
        self.assertIn("course-select-item-ended", xxt_source)
        self.assertIn('disabled data-ended="true"', xxt_source)
        self.assertIn(
            "Number(Boolean(a.course.ended)) - Number(Boolean(b.course.ended))",
            xxt_source,
        )
        self.assertIn("cb.disabled", xxt_source)
        self.assertNotIn("xxtSelectNewCoursesOnly", xxt_source)

        # 打开时回显当前已配置的课程
        self.assertIn("isSelected: !c.ended && (existingNames.has(c.name)", xxt_source)
        self.assertIn("xxtUpdateCourseSelectSummary", xxt_source)

    def test_web_save_rejects_non_zhihuishu_course_urls(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        validation_source = frontend.split(
            "function isZhihuishuCourseUrl", 1
        )[1].split("async function saveSettings", 1)[0]

        self.assertIn("parsed.protocol === 'https:'", validation_source)
        self.assertIn("hostname.endsWith('.zhihuishu.com')", validation_source)
        self.assertIn("if (!isZhihuishuCourseUrl", validation_source)
        self.assertIn("必须是智慧树官方 HTTPS 地址", validation_source)

    def test_backend_save_rejects_non_zhihuishu_course_urls_before_writing(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher._normalize_autovisor_speed = lambda value, _default: value
        launcher._validate_autovisor_accounts = (
            ConfigService.validate_autovisor_accounts
        )
        launcher.get_web_initial_state = lambda: {"unchanged": True}

        result = launcher.save_settings_from_web(
            {
                "yatori": {},
                "autovisor": {
                    "accounts": [
                        {
                            "account_id": 1,
                            "limit_speed": "1.0",
                            "course_urls": ["https://example.com/course"],
                        }
                    ]
                },
            }
        )

        self.assertFalse(result["ok"])
        self.assertIn("第 1 个课程链接无效", result["message"])
        self.assertEqual(result["state"], {"unchanged": True})

    def test_practice_mode_cancel_during_question_bank_start_skips_process(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.processes = {"practice": None}
        launcher.running = {"practice": False}
        launcher.starting = {"practice": False}
        launcher.stop_requested = {"practice": False}
        launcher.question_bank = SimpleNamespace(running=False)
        launcher.log_system = lambda _message: None
        launcher.get_python_executable = lambda: "python.exe"
        launcher._load_autovisor_config_data = lambda: {
            "accounts": [{"account_id": 5}]
        }
        launcher._as_int = lambda value, default=0: int(value or default)
        launcher.start_question_bank = lambda **_kwargs: launcher.stop_requested.update(
            practice=True
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            launcher.autovisor_path = temp_dir
            Path(temp_dir, "Practice_Mode.py").write_text(
                "# fixture",
                encoding="utf-8",
            )
            with patch.object(launcher_module.subprocess, "Popen") as popen:
                result = launcher.start_practice_mode_from_web(0)

        self.assertFalse(result["ok"])
        self.assertIn("取消", result["message"])
        popen.assert_not_called()
        self.assertFalse(launcher.starting["practice"])
        self.assertIsNone(launcher.practice_account_id)

    def test_question_bank_start_failure_is_visible_to_web(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.question_bank = SimpleNamespace(running=False)
        launcher.start_question_bank = lambda: False
        launcher.get_web_initial_state = lambda: {"runtime": {}}

        result = launcher.perform_web_action("start_question_bank")

        self.assertFalse(result["ok"])
        self.assertIn("启动失败", result["message"])

    def test_question_bank_toggle_stop_is_treated_as_success(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.question_bank = SimpleNamespace(running=True)
        launcher.toggle_question_bank = lambda: False
        launcher.get_web_initial_state = lambda: {"runtime": {}}

        result = launcher.perform_web_action("toggle_question_bank")

        self.assertTrue(result["ok"])

    def test_question_bank_runtime_updates_server_description(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        status_function = frontend.split("function setQbStatus", 1)[1].split(
            "function renderSettingsTabContent", 1
        )[0]

        self.assertIn("e('qb-server-desc')", status_function)
        self.assertIn("服务运行正常，可供 Yatori 与 AutoVisor 查询", status_function)
        self.assertIn("服务已停止，点击右上角按钮启动", status_function)

    def test_automatic_update_check_only_logs_once_through_controller(self):
        source = Path(launcher_module.__file__).read_text(encoding="utf-8")
        method = source.split("def auto_check_cores", 1)[1].split(
            "def __init__", 1
        )[0]

        self.assertIn("self.check_yatori_update_async()", method)
        self.assertNotIn('self.log_system("正在检查 Yatori 更新...")', method)

    def test_autovisor_upstream_install_is_guarded_in_backend_and_web(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        logs = []
        warnings = []
        launcher.log_system = logs.append
        launcher._show_warning = (
            lambda title, message: warnings.append((title, message))
        )
        launcher.update_controller = SimpleNamespace(
            install_autovisor_async=lambda *_args: self.fail(
                "本地适配版不应调用上游安装器"
            )
        )

        self.assertFalse(launcher.install_autovisor_update_async())
        self.assertIn("已禁用上游覆盖安装", logs[0])
        self.assertIn("本地适配保护", warnings[0][0])

        project_root = Path(launcher_module.__file__).resolve().parent
        html = (
            project_root / "web" / "现代启动器_UI_预览.html"
        ).read_text(encoding="utf-8")
        self.assertNotIn(
            "performAction('install_autovisor_update')",
            html,
        )
        self.assertGreaterEqual(html.count("Autovisor 本地适配版"), 1)
        self.assertGreaterEqual(html.count("disabled title="), 2)
        self.assertIn(
            "fa-magnifying-glass\"></i> 检查版本",
            html,
        )

    def test_frontend_stops_after_save_failure_and_displays_action_errors(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")

        self.assertGreaterEqual(frontend.count("if (!sr?.ok)"), 2)
        self.assertIn("function handleWebActionResult", frontend)
        self.assertIn("showToast(result?.message || fallbackMessage, 'error')", frontend)

        core_action = frontend.split("async function handleCoreAction", 1)[1].split(
            "async function toggleQuestionBank", 1
        )[0]
        self.assertIn("if (action === 'start')", core_action)
        self.assertIn("state.runtime?.starting?.[core]", core_action)
        self.assertIn("(running || starting) ? 'stop' : 'start'", core_action)
        self.assertLess(core_action.index("const action"), core_action.index("saveSettings"))

        core_status = frontend.split("function setCoreStatus", 1)[1].split(
            "function setQbStatus", 1
        )[0]
        self.assertIn("dependencyInstalling", core_status)
        self.assertIn("安装依赖中", core_status)
        self.assertIn("取消启动", core_status)

    def test_frontend_keeps_save_success_when_state_refresh_is_unavailable(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")
        save_source = frontend.split(
            "async function saveSettings", 1
        )[1].split("async function cancelShutdown", 1)[0]

        self.assertIn("if (result?.ok)", save_source)
        self.assertIn("if (result.state)", save_source)
        self.assertNotIn(
            "if (result?.ok && result.state)",
            save_source,
        )
        self.assertIn(
            "showToast(result?.message || '配置已保存', 'success')",
            save_source,
        )

    def test_start_all_reports_partial_failure_to_web(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.get_web_preferences = lambda: {"batchTargets": ["yatori", "autovisor"]}
        launcher._batch_start_skip_reason = lambda core: ""
        launcher.question_bank = SimpleNamespace(running=True, available=True)
        launcher.running = {"yatori": False, "autovisor": False}
        launcher.starting = {"yatori": False, "autovisor": False}
        launcher._last_start_error = {}
        launcher.log_system = lambda _message: None
        launcher.start_yatori = lambda: launcher._reject_runtime_start(
            "yatori", "Yatori 配置缺失"
        )
        launcher.start_autovisor = lambda: (
            launcher.starting.update(autovisor=True) or True
        )
        launcher.get_web_initial_state = lambda: {"runtime": {}}

        result = launcher.perform_web_action("start_all")

        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "Yatori 配置缺失")
        self.assertTrue(launcher._runtime_failure_since_batch)
        self.assertIn("state", result)

    def test_save_all_rolls_back_yatori_when_autovisor_write_fails(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.autovisor_multi_mode = False
        launcher.log_system = lambda _message: None
        launcher.get_web_initial_state = lambda: {"runtime": {}}
        launcher._normalize_autovisor_speed = lambda value, _default: str(value)
        launcher._validate_autovisor_accounts = lambda _accounts: None
        launcher._default_yatori_user = lambda _index: {}
        launcher._default_autovisor_account = lambda _index: {}
        launcher._load_yatori_config_data = lambda: {
            "setting": {},
            "users": [{"username": "old", "coursesCustom": {}}],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            yatori_path = root / "config.yaml"
            autovisor_path = root / "configs.ini"
            yatori_path.write_text("old-yatori", encoding="utf-8")
            autovisor_path.write_text("old-autovisor", encoding="utf-8")
            launcher._get_yatori_config_path = lambda: str(yatori_path)
            launcher._get_autovisor_config_path = lambda: str(autovisor_path)
            launcher._save_yatori_config_data = lambda _data: yatori_path.write_text(
                "new-yatori", encoding="utf-8"
            )

            def fail_autovisor_write(_data):
                autovisor_path.write_text("partial-autovisor", encoding="utf-8")
                raise OSError("disk full")

            launcher._save_autovisor_config_data = fail_autovisor_write
            result = launcher.save_settings_from_web(
                {
                    "yatori": {"setting": {}, "users": [{"username": "new"}]},
                    "autovisor": {
                        "multi_mode": True,
                        "accounts": [{"username": "user", "limit_speed": "1.0"}],
                    },
                }
            )

            self.assertFalse(result["ok"])
            self.assertIn("未保留任何部分改动", result["message"])
            self.assertEqual(yatori_path.read_text(encoding="utf-8"), "old-yatori")
            self.assertEqual(autovisor_path.read_text(encoding="utf-8"), "old-autovisor")
            self.assertFalse(launcher.autovisor_multi_mode)

    def test_save_all_rolls_back_every_file_when_question_bank_fails(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.autovisor_multi_mode = False
        launcher.log_system = lambda _message: None
        launcher.get_web_initial_state = lambda: {"runtime": {}}
        launcher._normalize_autovisor_speed = lambda value, _default: str(value)
        launcher._validate_autovisor_accounts = lambda _accounts: None
        launcher._default_yatori_user = lambda _index: {}
        launcher._default_autovisor_account = lambda _index: {}
        launcher._load_yatori_config_data = lambda: {
            "setting": {},
            "users": [{"username": "old", "coursesCustom": {}}],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            yatori_path = root / "config.yaml"
            autovisor_path = root / "configs.ini"
            qb_path = root / "qb_config.json"
            yatori_path.write_text("old-yatori", encoding="utf-8")
            autovisor_path.write_text("old-autovisor", encoding="utf-8")
            qb_path.write_text("old-qb", encoding="utf-8")
            launcher.question_bank = SimpleNamespace(config_path=qb_path)
            launcher._get_yatori_config_path = lambda: str(yatori_path)
            launcher._get_autovisor_config_path = lambda: str(autovisor_path)
            launcher._save_yatori_config_data = lambda _data: yatori_path.write_text(
                "new-yatori", encoding="utf-8"
            )
            launcher._save_autovisor_config_data = lambda _data: autovisor_path.write_text(
                "new-autovisor", encoding="utf-8"
            )

            def fail_qb_write(_data):
                qb_path.write_text("partial-qb", encoding="utf-8")
                return {"ok": False, "message": "题库写入失败"}

            launcher.save_qb_settings_from_web = fail_qb_write
            result = launcher.save_settings_from_web(
                {
                    "yatori": {"setting": {}, "users": [{"username": "new"}]},
                    "autovisor": {
                        "multi_mode": True,
                        "accounts": [{"username": "user", "limit_speed": "1.0"}],
                    },
                    "questionbank": {"port": 8084},
                }
            )

            self.assertFalse(result["ok"])
            self.assertEqual(yatori_path.read_text(encoding="utf-8"), "old-yatori")
            self.assertEqual(autovisor_path.read_text(encoding="utf-8"), "old-autovisor")
            self.assertEqual(qb_path.read_text(encoding="utf-8"), "old-qb")
            self.assertFalse(launcher.autovisor_multi_mode)

    def test_cancelled_question_bank_import_is_not_reported_as_failure(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.question_bank = SimpleNamespace(available=True)
        launcher.web_window = _Window(selection=None)
        launcher.get_web_initial_state = lambda: {"runtime": {}}

        with patch.object(launcher_module, "webview", object()):
            result = launcher.perform_web_action("import_question_bank")

        self.assertTrue(result["ok"])
        self.assertTrue(result["cancelled"])

    def test_unknown_config_directory_target_is_rejected(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.get_web_initial_state = lambda: {"runtime": {}}

        result = launcher.perform_web_action("open_config_dir", "unknown")

        self.assertFalse(result["ok"])
        self.assertIn("未知核心类型", result["message"])

    def test_question_bank_deduplicate_failure_is_not_reported_as_success(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher._deduplicate_question_bank = lambda: (False, "题库文件被占用")
        launcher.get_web_initial_state = lambda: {"runtime": {}}

        result = launcher.perform_web_action("deduplicate_question_bank")

        self.assertFalse(result["ok"])
        self.assertEqual(result["message"], "题库文件被占用")
        self.assertNotIn("toast", result)

    def test_question_bank_clear_requires_frontend_confirmation(self):
        project_root = Path(launcher_module.__file__).resolve().parent
        frontend = (project_root / "web" / "app.js").read_text(encoding="utf-8")
        page = (project_root / "web" / "现代启动器_UI_预览.html").read_text(
            encoding="utf-8"
        )

        self.assertIn("async function confirmAndPerform", frontend)
        self.assertIn("confirmAndPerform('clear_question_bank'", page)
        self.assertIn("此操作无法撤销", page)
        self.assertIn("清空题库", page)
        self.assertIn("删除所有本地题目数据", page)

    def test_yatori_update_requires_frontend_confirmation(self):
        project_root = Path(launcher_module.__file__).resolve().parent
        frontend = (project_root / "web" / "app.js").read_text(encoding="utf-8")
        page = (project_root / "web" / "现代启动器_UI_预览.html").read_text(
            encoding="utf-8"
        )

        self.assertIn("async function openYatoriUpdateDialog", frontend)
        self.assertIn("function showYatoriUpdateModal", frontend)
        self.assertIn("async function confirmYatoriUpdate", frontend)
        self.assertIn("'install_yatori_update'", frontend)
        self.assertIn('id="yatori-update-modal"', page)
        self.assertIn("最新版本介绍", page)
        self.assertIn("确认更新", page)
        self.assertIn("openYatoriUpdateDialog()", page)
        self.assertNotIn("performAction('show_update_dialog')", page)

    def test_frontend_connection_lifecycle_retries_without_stale_runtime(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")

        self.assertIn("if (initialized || initInFlight) return;", frontend)
        self.assertIn("scheduleInitRetry(error?.silent ? 200 : 1000)", frontend)
        self.assertIn(
            "DOMContentLoaded', () => { renderConsole(); loadPreferences(); init(); }",
            frontend,
        )
        self.assertIn("if (runtimeRefreshInFlight || document.hidden) return;", frontend)
        self.assertIn("if (effectiveId < runtimeAppliedSequence) return false;", frontend)
        self.assertIn("applyRuntimeState(runtime, requestId)", frontend)
        self.assertIn("document.addEventListener('visibilitychange'", frontend)

    def test_autovisor_activity_has_backend_and_dashboard_contract(self):
        project_root = Path(launcher_module.__file__).resolve().parent
        frontend = (project_root / "web" / "app.js").read_text(encoding="utf-8")
        page = (project_root / "web" / "现代启动器_UI_预览.html").read_text(
            encoding="utf-8"
        )
        state_service_source = (project_root / "src" / "web_state_service.py").read_text(
            encoding="utf-8"
        )

        self.assertIn('"autovisor_activity": autovisor_activity', state_service_source)
        self.assertIn("function renderAutovisorActivity(activity)", frontend)
        self.assertIn("renderAutovisorActivity(n.autovisor_activity)", frontend)
        for element_id in (
            "autovisor-activity",
            "autovisor-activity-label",
            "autovisor-activity-detail",
            "autovisor-activity-percent",
            "autovisor-progress-track",
            "autovisor-progress-bar",
        ):
            self.assertIn(f'id="{element_id}"', page)

    def test_log_history_replaces_in_place_progress_frames(self):
        from src.process_supervisor import is_progress_log

        class _LogHistoryLauncher:
            _append_log_history = UnifiedLauncher._append_log_history
            _is_progress_log = staticmethod(is_progress_log)

            def __init__(self):
                self.log_history = {"zhs": []}

        launcher = _LogHistoryLauncher()
        launcher._append_log_history(
            "zhs", "[19:00:01] playing 1 [###    ] 32.7%", replace_last=True
        )
        launcher._append_log_history(
            "zhs", "[19:00:02] playing 1 [####   ] 33.2%", replace_last=True
        )
        launcher._append_log_history("zhs", "[19:00:03] 登录状态有效")
        launcher._append_log_history(
            "zhs", "[19:00:04] playing 1 [#####  ] 33.9%", replace_last=True
        )

        history = launcher.log_history["zhs"]
        self.assertEqual(len(history), 3)
        self.assertIn("33.2%", history[0])
        self.assertEqual(history[1], "[19:00:03] 登录状态有效")
        self.assertIn("33.9%", history[2])

    def test_ai_helpers_do_not_report_transport_failures_as_ok(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.log_system = lambda _message: None

        with patch(
            "scripts.ai_connectivity_test.AIConnectivityTester.test_connectivity",
            return_value=(False, "认证失败", {}),
        ), patch(
            "scripts.ai_connectivity_test.AIConnectivityTester.fetch_model_list",
            return_value=(False, "模型接口不可用", []),
        ):
            connectivity = launcher.test_ai_connectivity_from_web(
                {
                    "provider": "OTHER",
                    "api_url": "https://example.invalid/v1",
                    "api_key": "secret",
                    "model": "model",
                }
            )
            models = launcher.fetch_model_list_from_web(
                {
                    "provider": "OTHER",
                    "api_url": "https://example.invalid/v1",
                    "api_key": "secret",
                }
            )

        self.assertFalse(connectivity["ok"])
        self.assertFalse(connectivity["success"])
        self.assertFalse(models["ok"])
        self.assertFalse(models["success"])

    def test_empty_model_warning_is_only_used_for_successful_empty_response(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")

        self.assertIn(
            "result?.success && Array.isArray(result.models) && result.models.length === 0",
            frontend,
        )

    def test_preference_web_api_delegates_to_preferences_service(self):
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        calls = []

        class FakePreferences:
            values = {"autoStart": False}

            def update(self, payload):
                calls.append(payload)
                return {"ok": False, "preferences": dict(self.values)}

        launcher._preferences_service = FakePreferences()
        launcher.web_preferences = launcher._preferences_service.values

        result = launcher.save_web_preference({"autoStart": True})

        self.assertFalse(result["ok"])
        self.assertEqual(calls, [{"autoStart": True}])
        self.assertFalse(launcher.web_preferences["autoStart"])

    def test_frontend_preference_failure_keeps_latest_local_value_in_queue(self):
        frontend = (
            Path(launcher_module.__file__).resolve().parent / "web" / "app.js"
        ).read_text(encoding="utf-8")

        self.assertIn("savePreferencesInBackground({ [key]: value })", frontend)
        self.assertIn("if (result?.ok === false)", frontend)
        self.assertNotIn("state.preferences[key] = previous", frontend)
        self.assertNotIn("input.checked = !!previous", frontend)
        self.assertIn("当前页面设置已保留", frontend)
        self.assertIn("偏好已保存在当前页面", frontend)


if __name__ == "__main__":
    unittest.main()


def test_confirmed_exit_stops_zhs_and_inflight_tasks_before_pending_update():
    for core, phase in [('zhs', 'running'), ('zhs', 'starting'), ('autovisor', 'starting')]:
        launcher = UnifiedLauncher.__new__(UnifiedLauncher)
        launcher.web_window = None
        launcher.running = {core: phase == 'running'}
        launcher.starting = {core: phase == 'starting'}
        launcher._preference_enabled = lambda *a, **kw: False
        events = []
        launcher.log_system = events.append
        launcher._get_yatori_runtime_limit = lambda: SimpleNamespace(cancel=lambda: None)
        launcher._cancel_scheduled_callbacks = lambda: None
        launcher.stop_all = lambda: events.append('stop_all')
        launcher.stop_question_bank = lambda: None
        launcher._pending_launcher_update = {'scriptPath': 'fake'}
        launcher._spawn_pending_launcher_update = lambda: events.append('apply_update')
        launcher._close_main_window = lambda: events.append('close')
        launcher._zhs_service = SimpleNamespace(shutdown=lambda: events.append('stop_login'))
        launcher.on_closing(confirmed=True)
        assert events == ['stop_all', 'stop_login', 'apply_update', 'close'], (core, phase, events)
