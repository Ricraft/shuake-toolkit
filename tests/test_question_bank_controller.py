import json
import os
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from src.question_bank_controller import QuestionBankController


class _FakeServer:
    instances = []

    def __init__(self, port):
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.started = False
        self.stopped = False
        self.__class__.instances.append(self)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def get_stats(self):
        return {"total": 3}


class QuestionBankControllerTests(unittest.TestCase):
    def setUp(self):
        _FakeServer.instances = []

    def make_controller(self, base_dir, **kwargs):
        logs = kwargs.pop("logs", [])
        port_checker = kwargs.pop("port_checker", lambda _port: True)
        configure_auto_save_setting = kwargs.pop(
            "configure_auto_save_setting", lambda **_kwargs: None
        )
        configure_models = kwargs.pop(
            "configure_models", lambda **_kwargs: None
        )
        controller = QuestionBankController(
            base_dir,
            log=logs.append,
            server_factory=_FakeServer,
            configure_models=configure_models,
            configure_auto_save_setting=configure_auto_save_setting,
            port_checker=port_checker,
            sleep=lambda _seconds: None,
            available=True,
            **kwargs,
        )
        return controller, logs

    def test_load_normalizes_port_and_uses_environment_api_key(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "data" / "qb_config.json"
            config_path.parent.mkdir()
            config_path.write_text(
                json.dumps({"port": "bad", "ai_enabled": True}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"QB_AI_API_KEY": "from-env"}):
                controller, _logs = self.make_controller(temp_dir)

            self.assertEqual(controller.port, 8083)
            self.assertEqual(controller.ai_api_key, "from-env")

    def test_saved_settings_persist_ai_config_for_next_launch(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(temp_dir)
            result = controller.update_settings(
                {
                    "port": 8090,
                    "auto_start": False,
                    "ai_enabled": True,
                    "ai_type": "OPENAI",
                    "ai_url": "https://example.invalid/v1",
                    "ai_model": "model",
                    "ai_api_key": "secret",
                    "auto_save": False,
                }
            )

            saved = json.loads(controller.config_path.read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertEqual(saved["ai_type"], "OPENAI")
            self.assertEqual(saved["ai_url"], "https://example.invalid/v1")
            self.assertEqual(saved["ai_model"], "model")
            self.assertEqual(saved["ai_api_key"], "secret")
            self.assertEqual(controller.ai_api_key, "secret")

            reloaded, _logs = self.make_controller(temp_dir)
            self.assertEqual(reloaded.ai_type, "OPENAI")
            self.assertEqual(reloaded.ai_url, "https://example.invalid/v1")
            self.assertEqual(reloaded.ai_model, "model")
            self.assertEqual(reloaded.ai_api_key, "secret")

    def test_invalid_port_is_rejected_without_mutating_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(temp_dir)
            original = controller.get_settings()

            result = controller.update_settings({"port": 80})

            self.assertFalse(result["ok"])
            self.assertEqual(controller.get_settings(), original)

    def test_provider_settings_load_and_mask_without_overwriting_tokens(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(temp_dir)
            self.assertFalse(controller.get_settings()["third_party_enabled"])
            self.assertEqual(controller.get_settings()["third_party_timeout"], 8)
            self.assertFalse(controller.update_settings({"yanxi_enabled": True})["ok"])

            settings = controller.get_settings()
            settings.update(
                third_party_enabled=True, yanxi_enabled=True, yanxi_token="tk_example_abcd",
                third_party_order=["zerror_official", "yanxi"],
            )
            result = controller.update_settings(settings)
            self.assertTrue(result["ok"])
            self.assertEqual(result["provider_token_masks"]["yanxi_token"], "tk_****abcd")
            self.assertTrue(controller.update_settings(controller.get_settings())["ok"])
            saved = json.loads(controller.config_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["yanxi_token"], "tk_example_abcd")
            saved["third_party_order"] = ["zerror_official", "invalid", "zerror_official", "yanxi"]
            controller.config_path.write_text(json.dumps(saved), encoding="utf-8")

            reloaded, _logs = self.make_controller(temp_dir)
            self.assertEqual(reloaded.get_settings()["yanxi_token"], "tk_****abcd")
            self.assertEqual(reloaded.get_settings()["third_party_order"], ["zerror_official", "yanxi"])
            self.assertFalse(reloaded.update_settings({"third_party_order": ["invalid"]})["ok"])

    def test_provider_apply_failure_restores_file_and_unmasked_runtime_config(self):
        runtime_settings = []

        def apply_provider_settings(settings):
            if settings["yanxi_token"] == "new-secret":
                raise RuntimeError(settings["yanxi_token"])
            runtime_settings.append(settings)

        with tempfile.TemporaryDirectory() as temp_dir:
            controller, logs = self.make_controller(temp_dir, configure_providers=apply_provider_settings)
            self.assertTrue(controller.update_settings({"yanxi_token": "old-secret"})["ok"])
            original_file = controller.config_path.read_bytes()
            original_settings = controller.get_settings()

            result = controller.update_settings({"yanxi_token": "new-secret"})

            self.assertFalse(result["ok"])
            self.assertNotIn("new-secret", str(result) + str(logs))
            self.assertEqual(controller.config_path.read_bytes(), original_file)
            self.assertEqual(controller.get_settings(), original_settings)
            self.assertEqual(runtime_settings[-1]["yanxi_token"], "old-secret")

    def test_import_updates_only_valid_provider_and_returns_masked_settings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, logs = self.make_controller(temp_dir)
            self.assertTrue(controller.update_settings({
                "port": 8091, "auto_start": False, "ai_enabled": True, "ai_model": "keep-me",
                "zerror_official_token": "ze_original_0101",
            })["ok"])
            original = controller.get_settings()
            data = [
                {"url": "https://tk.enncy.cn/query?token=tk_new_1234"},
                {"url": "https://api.zaizhexue.top/other", "headers": {"Authorization": "Bearer TOKEN"}},
            ]
            result = controller.import_provider_config({"text": json.dumps(data)})
            self.assertTrue(result["ok"])
            self.assertEqual(result["imported"], {
                "yanxi": {"token_mask": "tk_****1234", "url": "https://tk.enncy.cn/query"},
            })
            self.assertEqual(len(result["warnings"]), 1)
            self.assertNotIn("tk_new_1234", str(result) + str(logs))
            self.assertEqual(controller.get_settings(), {
                **original, "third_party_enabled": True,
                "yanxi_enabled": True, "yanxi_token": "tk_****1234",
            })
            disk = json.loads(controller.config_path.read_text(encoding="utf-8"))
            self.assertEqual(disk["yanxi_token"], "tk_new_1234")
            self.assertEqual(disk["zerror_official_token"], "ze_original_0101")

    def test_import_with_no_valid_provider_leaves_settings_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(temp_dir)
            initial = controller.get_settings()
            unrelated = controller.import_provider_config({"text": '{"foo":"bar"}'})
            self.assertFalse(unrelated["ok"])
            self.assertIn("没有识别到", unrelated["message"])
            placeholder = controller.import_provider_config({
                "text": '{"url":"https://tk.enncy.cn/query?token=xxx"}',
            })
            self.assertFalse(placeholder["ok"])
            self.assertIn("占位符", placeholder["warnings"][0])
            self.assertEqual(controller.get_settings(), initial)
            self.assertFalse(controller.config_path.exists())

    def test_import_rolls_back_memory_and_file_if_save_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(temp_dir)
            self.assertTrue(controller.update_settings({"yanxi_token": "tk_old_4567"})["ok"])
            original = controller.config_path.read_bytes()
            settings = controller.get_settings()

            def failed_save():
                controller.config_path.write_bytes(b"partial")
                return False

            with patch.object(controller, "_save_settings", side_effect=failed_save):
                result = controller.import_provider_config({
                    "text": '{"url":"https://tk.enncy.cn/query?token=tk_new_1234"}',
                })

            self.assertFalse(result["ok"])
            self.assertEqual(controller.config_path.read_bytes(), original)
            self.assertEqual(controller.get_settings(), settings)

    def test_import_rolls_back_if_apply_fails_and_restores_absent_file(self):
        applied = []

        def configure(settings):
            applied.append(settings["yanxi_token"])
            if settings["yanxi_token"]:
                raise RuntimeError(settings["yanxi_token"])

        with tempfile.TemporaryDirectory() as temp_dir:
            controller, logs = self.make_controller(temp_dir, configure_providers=configure)
            result = controller.import_provider_config({
                "text": '{"url":"https://tk.enncy.cn/query?token=tk_new_1234"}',
            })
            self.assertFalse(result["ok"])
            self.assertNotIn("tk_new_1234", str(result) + str(logs))
            self.assertFalse(controller.config_path.exists())
            self.assertFalse(controller.get_settings()["third_party_enabled"])
            self.assertEqual(applied, ["", "tk_new_1234", ""])

    def test_write_failure_rolls_back_in_memory_settings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(temp_dir)
            original = controller.get_settings()

            with patch(
                "src.question_bank_controller.atomic_dump_json",
                side_effect=OSError("disk full"),
            ):
                result = controller.update_settings({"port": 8091})

            self.assertFalse(result["ok"])
            self.assertEqual(controller.get_settings(), original)

    def test_running_server_restarts_when_port_changes(self):
        events = []
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(
                temp_dir,
                prepare_environment=lambda: events.append("prepare"),
                on_status_change=lambda: events.append("status"),
                sync_external_url=lambda: events.append("sync"),
            )
            self.assertTrue(controller.start())

            result = controller.update_settings({"port": 8092})

            self.assertTrue(result["ok"])
            self.assertTrue(controller.running)
            self.assertEqual(controller.port, 8092)
            self.assertEqual(len(_FakeServer.instances), 2)
            self.assertTrue(_FakeServer.instances[0].stopped)
            self.assertTrue(_FakeServer.instances[1].started)
            self.assertEqual(controller.get_query_url(), "http://127.0.0.1:8092/query")
            self.assertEqual(controller.get_stats(), {"total": 3})
            self.assertEqual(events.count("sync"), 2)

    def test_failed_port_restart_restores_old_file_state_and_server(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(
                temp_dir,
                port_checker=lambda port: port == 8083,
            )
            original = controller.get_settings()
            self.assertTrue(controller.start())

            result = controller.update_settings({"port": 8092})

            self.assertFalse(result["ok"])
            self.assertIn("已恢复旧设置", result["message"])
            self.assertEqual(controller.get_settings(), original)
            self.assertEqual(controller.port, 8083)
            self.assertTrue(controller.running)
            self.assertEqual(controller.server.port, 8083)
            self.assertFalse(controller.config_path.exists())
            self.assertEqual(len(_FakeServer.instances), 3)
            self.assertTrue(_FakeServer.instances[0].stopped)
            self.assertTrue(_FakeServer.instances[1].stopped)
            self.assertTrue(_FakeServer.instances[2].started)

    def test_failed_runtime_setting_callback_rolls_back_memory_and_file(self):
        calls = []

        def flaky_auto_save(**_kwargs):
            calls.append(True)
            if len(calls) == 1:
                raise RuntimeError("callback failed")

        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(
                temp_dir,
                configure_auto_save_setting=flaky_auto_save,
            )
            original = controller.get_settings()

            result = controller.update_settings(
                {"port": 8083, "auto_save": False, "ai_enabled": False}
            )

            self.assertFalse(result["ok"])
            self.assertIn("已恢复旧设置", result["message"])
            self.assertEqual(controller.get_settings(), original)
            self.assertFalse(controller.config_path.exists())
            self.assertEqual(len(calls), 2)

    def test_failed_ai_runtime_config_rolls_back_memory_and_file(self):
        calls = []

        def flaky_models(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("model callback failed")

        with tempfile.TemporaryDirectory() as temp_dir:
            controller, logs = self.make_controller(
                temp_dir,
                configure_models=flaky_models,
            )
            original = controller.get_settings()

            result = controller.update_settings(
                {
                    "port": 8083,
                    "ai_enabled": True,
                    "ai_model": "new-model",
                    "ai_api_key": "secret",
                }
            )

            self.assertFalse(result["ok"])
            self.assertIn("model callback failed", result["message"])
            self.assertEqual(controller.get_settings(), original)
            self.assertFalse(controller.config_path.exists())
            self.assertEqual(len(calls), 2)
            self.assertTrue(any("AI配置应用失败" in line for line in logs))

    def test_failed_update_cannot_roll_back_over_later_concurrent_save(self):
        first_callback_started = threading.Event()
        release_first_callback = threading.Event()
        second_done = threading.Event()
        armed = {"value": False}
        failed_once = {"value": False}
        results = {}

        def controlled_auto_save(*, enabled):
            if (
                armed["value"]
                and enabled is False
                and not failed_once["value"]
            ):
                failed_once["value"] = True
                first_callback_started.set()
                self.assertTrue(release_first_callback.wait(timeout=2))
                raise RuntimeError("first callback failed")

        with tempfile.TemporaryDirectory() as temp_dir:
            controller, _logs = self.make_controller(
                temp_dir,
                configure_auto_save_setting=controlled_auto_save,
            )
            armed["value"] = True

            def update_first():
                results["first"] = controller.update_settings(
                    {
                        "port": 8083,
                        "ai_enabled": False,
                        "ai_model": "first",
                        "auto_save": False,
                    }
                )

            def update_second():
                results["second"] = controller.update_settings(
                    {
                        "port": 8083,
                        "ai_enabled": False,
                        "ai_model": "second",
                        "auto_save": True,
                    }
                )
                second_done.set()

            first = threading.Thread(target=update_first)
            second = threading.Thread(target=update_second)
            first.start()
            self.assertTrue(first_callback_started.wait(timeout=2))
            second.start()
            self.assertFalse(second_done.wait(timeout=0.05))
            release_first_callback.set()
            first.join(timeout=2)
            second.join(timeout=2)

            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertFalse(results["first"]["ok"])
            self.assertTrue(results["second"]["ok"])
            self.assertEqual(controller.ai_model, "second")
            self.assertTrue(controller.auto_save)
            saved = json.loads(
                controller.config_path.read_text(encoding="utf-8")
            )
            self.assertEqual(saved["ai_model"], "second")
            self.assertTrue(saved["auto_save"])

    def test_unreachable_started_server_is_cleaned_up(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            controller = QuestionBankController(
                temp_dir,
                log=lambda _message: None,
                server_factory=_FakeServer,
                configure_models=lambda **_kwargs: None,
                configure_auto_save_setting=lambda **_kwargs: None,
                port_checker=lambda _port: False,
                sleep=lambda _seconds: None,
                available=True,
            )

            self.assertFalse(controller.start())
            self.assertFalse(controller.running)
            self.assertIsNone(controller.server)
            self.assertTrue(_FakeServer.instances[0].stopped)

    def test_unreachable_started_server_cleanup_error_is_logged(self):
        class StopFailingServer(_FakeServer):
            def stop(self):
                super().stop()
                raise OSError("stop failed")

        logs = []
        with tempfile.TemporaryDirectory() as temp_dir:
            controller = QuestionBankController(
                temp_dir,
                log=logs.append,
                server_factory=StopFailingServer,
                configure_models=lambda **_kwargs: None,
                configure_auto_save_setting=lambda **_kwargs: None,
                port_checker=lambda _port: False,
                sleep=lambda _seconds: None,
                available=True,
            )

            self.assertFalse(controller.start())

        self.assertFalse(controller.running)
        self.assertIsNone(controller.server)
        self.assertTrue(StopFailingServer.instances[0].stopped)
        self.assertTrue(any("清理失败的题库服务器实例" in line for line in logs))
        self.assertTrue(any("stop failed" in line for line in logs))

    def test_import_export_deduplicate_and_clear_round_trip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "questions.json"
            exported = root / "exported.json"
            source.write_text(
                json.dumps(
                    [
                        {
                            "question": "测试 题目？",
                            "answer": ["A"],
                            "options": ["A", "B"],
                            "type": "single",
                        },
                        {
                            "question": "测试题目",
                            "answer": "A",
                            "options": ["A", "B"],
                            "type": "single",
                        },
                        {"question": "缺少答案"},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            controller, _logs = self.make_controller(temp_dir)

            imported = controller.import_questions(source)
            deduplicated = controller.deduplicate_questions()
            exported_result = controller.export_questions(exported)
            cleared = controller.clear_questions()

            self.assertEqual(imported["count"], 2)
            self.assertEqual(deduplicated["count"], 1)
            self.assertEqual(exported_result["count"], 1)
            self.assertEqual(len(json.loads(exported.read_text(encoding="utf-8"))), 1)
            self.assertEqual(cleared["count"], 1)

    def test_import_rejects_non_array_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "bad.json"
            source.write_text('{"question": "not a list"}', encoding="utf-8")
            controller, _logs = self.make_controller(temp_dir)

            result = controller.import_questions(source)

            self.assertFalse(result["ok"])
            self.assertFalse(controller.database_path.exists())

    def test_zerror_environment_uses_configured_existing_database(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database = root / "airesponses.db"
            import sqlite3

            with closing(sqlite3.connect(database)) as connection:
                connection.execute("CREATE TABLE AIResponses (Id INTEGER)")
                connection.executemany(
                    "INSERT INTO AIResponses (Id) VALUES (?)",
                    [(1,), (2,)],
                )
                connection.commit()
            with patch.dict(os.environ, {"ZERROR_DB_PATH": str(database)}, clear=False):
                controller, logs = self.make_controller(temp_dir)
                controller.configure_zerror_environment()

                self.assertTrue(os.path.samefile(controller.detect_zerror_db_path(), database))
                self.assertIn("2 条记录", controller.get_zerror_db_info())
                self.assertTrue(any("ZError" in entry for entry in logs))


if __name__ == "__main__":
    unittest.main()
