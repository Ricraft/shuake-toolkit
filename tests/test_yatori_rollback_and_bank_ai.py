from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.core_manager import CoreManager
from src.question_bank_controller import QuestionBankController
from src.zhs_service import ZhsService
from 统一启动器 import UnifiedLauncher


@pytest.mark.parametrize("changed", [None, "name", "size", "digest", "unavailable"])
def test_rollback_metadata_requires_pins_and_can_fall_back_offline(changed):
    manager = CoreManager.__new__(CoreManager)
    manager._log = Mock()
    tag = manager.YATORI_ROLLBACK_TARGET
    pins = manager.YATORI_ROLLBACK_PINS
    asset = {
        "name": pins["asset_name"], "size": pins["asset_size"],
        "digest": f"sha256:{pins['sha256']}", "browser_download_url": "https://example.invalid/zip",
    }
    if changed in asset:
        asset[changed] = "other-windows-amd64.zip"
    manager._fetch_github_api_json = Mock(
        return_value={"tag_name": tag, "assets": [asset]},
        side_effect=OSError if changed == "unavailable" else None,
    )
    release = manager.get_yatori_release_by_tag(tag)
    manager._fetch_github_api_json.assert_called_once_with(
        f"https://api.github.com/repos/{manager.YATORI_REPO}/releases/tags/{tag}"
    )
    if changed in {"name", "size", "digest"}:
        assert release is None
    else:
        assert release["digest"] == f"sha256:{pins['sha256']}"
        assert release["asset_size"] == pins["asset_size"]
        assert release["download_url"].startswith("https://github.com/")


@pytest.mark.parametrize("missing", ["ai_api_key", "ai_url", "ai_model"])
def test_incomplete_question_bank_ai_is_inactive(tmp_path, missing):
    bank = QuestionBankController(tmp_path, log=Mock(), available=False)
    bank.ai_enabled = True
    bank.ai_api_key, bank.ai_url, bank.ai_model = "secret", "https://example.invalid/v1", "example"
    assert bank.get_ai_runtime_config()
    setattr(bank, missing, " ")
    assert bank.get_ai_runtime_config() is None


@pytest.mark.parametrize(("provider", "expected"), [
    ("OPENAI", "OPENAI"), ("DEEPSEEK", "DEEPSEEK"), ("CUSTOM", "OTHER"), ("unknown", "OPENAI"),
])
def test_yatori_sync_preserves_other_settings_and_avoids_redundant_writes(provider, expected):
    config = {"setting": {"aiSetting": {"keep": True}, "apiQueSetting": {"url": "local"}}}
    launcher = SimpleNamespace(
        get_question_bank_ai_config=lambda: {
            "type": provider, "url": "https://example.invalid/v1", "model": "example", "api_key": "secret",
        },
        _load_yatori_config_data=lambda: config,
        _save_yatori_config_data=Mock(),
        log_system=Mock(),
    )
    UnifiedLauncher._sync_yatori_ai_settings(launcher)
    UnifiedLauncher._sync_yatori_ai_settings(launcher)
    launcher._save_yatori_config_data.assert_called_once_with(config)
    assert config["setting"]["aiSetting"] == {
        "aiType": expected, "aiUrl": "https://example.invalid/v1/chat/completions",
        "model": "example", "API_KEY": "secret", "keep": True,
    }
    assert config["setting"]["apiQueSetting"]["url"] == "local"
    assert "secret" not in str(launcher.log_system.call_args)


def test_save_immediately_syncs_yatori_and_default_zhs_account(tmp_path):
    launcher = UnifiedLauncher.__new__(UnifiedLauncher)
    launcher.question_bank = QuestionBankController(tmp_path, log=Mock(), available=False)
    launcher.get_base_dir = lambda: str(tmp_path)
    launcher.log_system = Mock()
    service = ZhsService(launcher)
    launcher._get_zhs_service = lambda: service
    config = {"setting": {}}
    launcher._load_yatori_config_data = lambda: config
    launcher._save_yatori_config_data = Mock()
    result = launcher.save_qb_settings_from_web({
        "ai_enabled": True, "ai_type": "DEEPSEEK", "ai_url": "https://example.invalid/v1",
        "ai_model": "model", "ai_api_key": "example-secret",
        "yanxi_enabled": True, "yanxi_token": "yanxi-secret",
        "yanxi_url": "https://bank.invalid/query", "yanxi_info_url": "https://bank.invalid/info",
    })
    assert result["ok"] and result["yatori_ai_synced"]
    launcher._save_yatori_config_data.assert_called_once()
    assert config["setting"]["aiSetting"]["API_KEY"] == "example-secret"
    settings = service.load_settings()
    assert settings["ai"]["api_key"] == "example-secret"
    assert settings["question_bank"]["token"] == "yanxi-secret"
    assert settings["question_bank"]["query_url"] == "https://bank.invalid/query"
    assert settings["question_bank"]["info_url"] == "https://bank.invalid/info"


def test_a_sync_failure_does_not_turn_a_successful_save_into_failure(tmp_path):
    launcher = UnifiedLauncher.__new__(UnifiedLauncher)
    launcher.question_bank = QuestionBankController(tmp_path, log=Mock(), available=False)
    launcher.log_system = Mock()
    launcher._sync_yatori_ai_settings = Mock(side_effect=OSError("private-value"))
    launcher._sync_zhs_runtime_settings = Mock()
    assert launcher.save_qb_settings_from_web({})["ok"]
    launcher._sync_zhs_runtime_settings.assert_called_once()
    assert "private-value" not in str(launcher.log_system.call_args)


def test_zhs_quota_test_uses_unsaved_token_or_account_token_without_writing(tmp_path, monkeypatch):
    launcher = UnifiedLauncher.__new__(UnifiedLauncher)
    launcher.question_bank = QuestionBankController(tmp_path, log=Mock(), available=False)
    launcher.get_base_dir = lambda: str(tmp_path)
    launcher.log_system = Mock()
    service = ZhsService(launcher)
    launcher._get_zhs_service = lambda: service
    launcher.question_bank.update_settings({"yanxi_token": "global-secret"})
    service.save_settings({"question_bank": {
        "token": "account-secret", "query_url": "https://bank.invalid/query",
        "info_url": "https://bank.invalid/custom-info",
    }})
    config = service.load_settings()
    connection = Mock(return_value={"ok": True, "times": 27})
    monkeypatch.setattr("src.question_bank_controller.test_provider_connection", connection)
    base = {"provider": "yanxi", "source": "zhs", "accountIndex": 1}

    result = launcher.test_question_bank_provider_from_web({
        **base, "token": "Bearer \t'new-credential'", "url": "https://new.invalid/v2/query",
    })
    assert result["times"] == 27
    temporary = connection.call_args.args[1]
    assert temporary["yanxi_token"] == "new-credential"
    assert temporary["yanxi_info_url"] == "https://new.invalid/v2/info"

    assert launcher.test_question_bank_provider_from_web({
        **base, "token": "****cret", "url": "https://bank.invalid/query",
    })["ok"]
    saved = connection.call_args.args[1]
    assert saved["yanxi_token"] == "account-secret"
    assert saved["yanxi_info_url"] == "https://bank.invalid/custom-info"
    assert not launcher.test_question_bank_provider_from_web({
        **base, "token": "****cret", "url": "https://new.invalid/query",
    })["ok"]
    assert connection.call_count == 2
    assert service.load_settings() == config
    assert launcher.question_bank.get_provider_runtime_config()["yanxi_token"] == "global-secret"
