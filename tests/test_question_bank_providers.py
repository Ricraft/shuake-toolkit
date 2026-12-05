import json
from urllib.error import HTTPError
from unittest.mock import MagicMock, Mock

import pytest

from src import question_bank_providers as providers
from src import 题库服务器 as server


def _provider_examples():
    return (
        {
            "name": "ZE题库", "homepage": "https://tiku.zerror.cc/",
            "url": "https://api.zaizhexue.top/api/query",
            "headers": {"authorization": "  Bearer \t'ze_fake_1234'  "},
        },
        {
            "name": "言溪题库", "url": "https://tk.enncy.cn/query",
            "data": json.dumps({"token": '"tk_fake_5678"', "title": "含有 } 和 [ 的字符串"}),
        },
    )


def test_import_detects_each_provider_from_its_document_format():
    zerror, yanxi = _provider_examples()
    for item, name, token in (
        (zerror, "zerror_official", "ze_fake_1234"), (yanxi, "yanxi", "tk_fake_5678"),
    ):
        result = providers.parse_provider_config_text(json.dumps(item, ensure_ascii=False))
        assert result == {
            "providers": {name: {"token": token, "url": item["url"]}},
            "warnings": [], "ignored": 0,
        }


def test_import_accepts_headings_fenced_blocks_and_arrays():
    zerror, yanxi = _provider_examples()
    docs = (
        f"Zerror题库\n```json\n{json.dumps(zerror)}\n```\n\n"
        f"言溪题库\n{json.dumps(yanxi, ensure_ascii=False)}"
    )
    result = providers.parse_provider_config_text(docs)
    assert set(result["providers"]) == {"yanxi", "zerror_official"}
    assert providers.parse_provider_config_text(json.dumps([zerror, yanxi])) == result


@pytest.mark.parametrize("placeholder", ["Bearer \tTOKEN", "your_token", "xXx", "prefixTOKENsuffix", "****abcd"])
def test_import_skips_placeholders_and_masks(placeholder):
    zerror, _yanxi = _provider_examples()
    zerror["headers"]["authorization"] = placeholder
    result = providers.parse_provider_config_text(json.dumps(zerror))
    assert not result["providers"]
    assert "占位符" in result["warnings"][0]
    assert result["ignored"] == 0


def test_import_strips_url_credentials_and_keeps_last_valid_duplicate():
    _zerror, yanxi = _provider_examples()
    from_url = {"url": "https://tk.enncy.cn/query?mode=2&ToKeN=tk_query_0123"}
    placeholder = {"name": "言希", "data": {"token": "xxx"}}
    result = providers.parse_provider_config_text(json.dumps([yanxi, from_url, placeholder]))
    assert result["providers"]["yanxi"] == {
        "url": "https://tk.enncy.cn/query?mode=2", "token": "tk_query_0123",
    }
    assert len(result["warnings"]) == 2


def test_import_keeps_credentials_when_address_is_invalid():
    data = {"name": "言希", "url": "ftp://example.invalid", "data": {"token": "tk_fake_5678"}}
    result = providers.parse_provider_config_text(json.dumps(data, ensure_ascii=False))
    assert result["providers"]["yanxi"] == {"token": "tk_fake_5678", "url": ""}
    assert "保留当前地址" in result["warnings"][0]


def test_import_ignores_unrelated_json_and_limits_utf8_byte_size():
    assert providers.parse_provider_config_text('{"other":{},"name":["言希"]}') == {
        "providers": {}, "warnings": [], "ignored": 1,
    }
    with pytest.raises(ValueError, match="256 KB"):
        providers.parse_provider_config_text("字" * 90000)


def test_provider_settings_clean_pasted_tokens_on_load():
    settings = providers.load_provider_settings({
        "yanxi_token": '\t"tk_fake_5678"\t', "zerror_official_token": "Bearer \t'ze_fake_1234'",
    })
    assert settings["yanxi_token"] == "tk_fake_5678"
    assert settings["zerror_official_token"] == "ze_fake_1234"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("单选题", "single"), ("多选题", "multiple"), ("判断题", "judgement"),
        ("填空题", "completion"), ("MULTIPLE", "multiple"), ("unknown", "unknown"),
        (1, "single"), ("2", "multiple"), (3, "completion"), (14, "judgement"),
        (None, "unknown"),
    ],
)
def test_normalize_question_type(raw, expected):
    assert providers.normalize_question_type(raw) == expected


@pytest.mark.parametrize(
    ("raw", "qtype", "expected"),
    [
        ("A#B#C", "multiple", "A###B###C"),
        ("A\nB\n#", "多选题", "A###B"),
        (" a ### b \r\n", "completion", "a###b"),
        ("正确", 14, "对"), ("错误\n正确", "判断题", "错"),
        ("A\nB", 1, "A"), ("", "multiple", ""), (None, "single", ""),
    ],
)
def test_normalize_answer(raw, qtype, expected):
    assert providers.normalize_answer(raw, qtype) == expected


def test_yanxi_query_posts_token_and_normalizes_answer(monkeypatch):
    transport = Mock()
    opener = MagicMock()
    transport.return_value = opener
    response = opener.open.return_value.__enter__.return_value
    response.read.return_value = b'{"code":1,"data":{"answer":"A\\nB#","ai":null}}'
    monkeypatch.setattr(providers, "build_opener", transport)
    settings = {"token": 'Bearer \t"example"', "url": "https://example.invalid/query", "timeout": 6}
    assert providers.query_yanxi("问题", ["A", "B"], "多选题", **settings) == {
        "answer": "A###B", "is_ai": False,
    }
    request = opener.open.call_args.args[0]
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {
        "token": "example", "title": "问题", "options": "A\nB", "type": "multiple",
    }
    assert opener.open.call_args.kwargs == {"timeout": 6}
    response.read.return_value = b'{"code":0,"data":{"answer":"A"}}'
    assert providers.query_yanxi("问题", None, "判断题", **settings) is None
    assert opener.open.call_count == 2


def test_zerror_requires_both_success_fields_and_uses_bearer_header(monkeypatch):
    request_json = Mock(side_effect=[
        {"success": False, "data": {"code": 1, "data": "A#B"}},
        {"success": True, "data": {"code": 0, "data": "A#B"}},
        {"success": True, "data": {"code": 1, "data": "A#B", "ai": True}},
    ])
    monkeypatch.setattr(providers, "_request_json", request_json)
    settings = {"token": "Bearer \t'example'", "url": "https://example.invalid/query", "timeout": 6}
    for expected in (None, None, {"answer": "A###B", "is_ai": True}):
        assert providers.query_zerror_official("问题", "A\nB", 2, **settings) == expected
    assert request_json.call_args.kwargs == {
        "payload": {
            "v": "2", "title": "问题", "options": "A\nB", "type": "multiple",
            "images": [], "suggestion_title": "", "suggestion_options": "",
        },
        "headers": {"Authorization": "Bearer example"},
    }


def test_yanxi_info_uses_get_and_does_not_log_token(monkeypatch, caplog):
    opener = MagicMock()
    monkeypatch.setattr(providers, "build_opener", lambda *_handlers: opener)
    settings = providers.load_provider_settings({"yanxi_token": "example-secret"})
    response = opener.open.return_value.__enter__.return_value
    response.read.return_value = b'{"code":1,"data":{"times":27}}'
    assert providers.test_provider_connection("yanxi", settings)["times"] == 27
    request = opener.open.call_args.args[0]
    assert request.get_method() == "GET"
    assert request.full_url.endswith("/info?token=example-secret")
    opener.open.side_effect = HTTPError(request.full_url, 403, "example-secret", {}, None)
    assert not providers.test_provider_connection("yanxi", settings)["ok"]
    assert "HTTP 403" in caplog.text
    assert "example-secret" not in caplog.text


def test_query_providers_follow_local_checks_and_save_normalized_hit(monkeypatch):
    settings = providers.load_provider_settings({
        "third_party_enabled": True, "third_party_order": ["zerror_official", "yanxi"],
        "zerror_official_enabled": True, "zerror_official_token": "example-zerror",
        "yanxi_enabled": True, "yanxi_token": "example-yanxi",
    })
    monkeypatch.setattr(server, "_third_party_config", settings)
    yanxi = Mock(side_effect=lambda *_args, **_kwargs: {"answer": "A###B", "is_ai": False})
    zerror = Mock(side_effect=RuntimeError("example-zerror"))
    calls = Mock()
    calls.attach_mock(yanxi, "yanxi")
    calls.attach_mock(zerror, "zerror")
    monkeypatch.setattr(server, "QUERY_PROVIDERS", {"yanxi": yanxi, "zerror_official": zerror})
    monkeypatch.setattr(server, "_query_zerror_db", Mock(return_value=[]))
    monkeypatch.setattr(server, "query_local", Mock(return_value=[(7, "题干", "A", False, False)]))
    monkeypatch.setattr(server, "_auto_save", True)
    insert = Mock()
    fallback = Mock(return_value=("C", True))
    monkeypatch.setattr(server, "insert_answer", insert)
    monkeypatch.setattr(server, "_call_remote_zerror", fallback)
    handler = object.__new__(server.QuestionBankHandler)
    handler._send_json = Mock()
    payload = {"title": "题干", "options": "A\nB", "type": "多选题"}

    handler._handle_query(data=payload)
    assert not calls.mock_calls
    server.query_local.return_value = []
    handler._handle_query(data=payload)
    assert [call[0] for call in calls.mock_calls] == ["zerror", "yanxi"]
    body = handler._send_json.call_args.args[0]
    assert body["success"] is True and "code" not in body
    assert body["data"][0]["answer"] == "A###B"
    assert body["data"][0]["source"] == "yanxi"
    insert.assert_called_once_with("题干", "A###B", "A\nB", "多选题", is_ai=False)
    fallback.assert_not_called()

    yanxi.side_effect = None
    yanxi.return_value = None
    handler._handle_query(data=payload)
    assert handler._send_json.call_args.args[0]["data"][0]["source"] == "remote_zerror"
    fallback.assert_called_once()
