"""Third-party question bank settings and protocol adapters."""

import json
import logging
import re
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


logger = logging.getLogger(__name__)
PROVIDERS = ("yanxi", "zerror_official")
PROVIDER_NAMES = {"yanxi": "言希", "zerror_official": "Zerror 官方"}
TOKEN_KEYS = tuple(f"{provider}_token" for provider in PROVIDERS)
DEFAULT_SETTINGS = {
    "third_party_enabled": False,
    "third_party_order": PROVIDERS,
    "third_party_timeout": 8,
    "yanxi_enabled": False,
    "yanxi_token": "",
    "yanxi_url": "https://tk.enncy.cn/query",
    "yanxi_info_url": "https://tk.enncy.cn/info",
    "zerror_official_enabled": False,
    "zerror_official_token": "",
    "zerror_official_url": "https://api.zaizhexue.top/api/query",
}
MAX_PROVIDER_CONFIG_BYTES = 256 * 1024
_PROVIDER_DOMAINS = {
    "yanxi": ("tk.enncy.cn",),
    "zerror_official": ("zerror.cc", "zaizhexue.top"),
}


def clean_token(value):
    """Unwrap a pasted credential or Bearer header without changing its contents."""
    if not isinstance(value, str):
        return ""
    token = value.strip().strip("\"'").strip()
    token = re.sub(r"(?i)^bearer(?:\s+|$)", "", token, count=1)
    return token.strip().strip("\"'").strip()


def _valid_url(value):
    if not isinstance(value, str) or any(char.isspace() or ord(char) < 32 for char in value):
        return False
    try:
        parsed = urlsplit(value)
        parsed.port  # Validate the port, if present.
        return parsed.scheme in ("http", "https") and bool(parsed.hostname) and not (
            parsed.username or parsed.password or parsed.fragment
        )
    except ValueError:
        return False


def validate_provider_settings(settings):
    """Validate fields present in a settings update, without resolving masked tokens."""
    for key, default in DEFAULT_SETTINGS.items():
        if key not in settings:
            continue
        value = settings[key]
        if isinstance(default, bool) and type(value) is not bool:
            raise ValueError("第三方题库开关必须是布尔值")
        if key == "third_party_timeout" and (type(value) is not int or not 1 <= value <= 60):
            raise ValueError("第三方题库超时必须是 1 到 60 秒的整数")
        if key == "third_party_order" and (
            not isinstance(value, list)
            or any(item not in PROVIDERS for item in value)
            or len(value) != len(set(value))
        ):
            raise ValueError("第三方题库优先级只能包含言希和 Zerror 官方，且不能重复")
        if key.endswith("_url") and not _valid_url(value):
            raise ValueError(f"第三方题库地址 {key} 必须是有效的 HTTP 或 HTTPS URL")
        if key in TOKEN_KEYS:
            token = clean_token(value)
            if (
                not isinstance(value, str) or len(token) > 256 or re.search(r"[\r\n]", value)
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in token)
            ):
                raise ValueError("第三方题库 Token 最长 256 个字符，且不能包含空白或控制字符")


def load_provider_settings(saved):
    """Read legacy or partial settings and recover individual invalid fields."""
    settings = dict(DEFAULT_SETTINGS, third_party_order=list(PROVIDERS))
    for key in DEFAULT_SETTINGS.keys() & saved.keys():
        value = saved[key]
        if key == "third_party_order" and isinstance(value, list):
            settings[key] = list(dict.fromkeys(item for item in value if item in PROVIDERS))
            continue
        try:
            validate_provider_settings({key: value})
        except ValueError:
            continue
        settings[key] = clean_token(value) if key in TOKEN_KEYS else value
    return settings


def mask_provider_settings(settings):
    masked = dict(settings, third_party_order=list(settings["third_party_order"]))
    for key in TOKEN_KEYS:
        token = settings[key]
        if token:
            prefix = "tk_" if token.startswith("tk_") else ""
            masked[key] = f"{prefix}****{token[-4:]}" if len(token) > len(prefix) + 4 else "****"
    return masked


def _iter_json_values(text):
    decoder = json.JSONDecoder()
    start = depth = 0
    quoted = escaped = False
    for index, char in enumerate(text):
        if not depth:
            if char in "{[":
                start, depth = index, 1
        elif quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if not depth:
                try:
                    yield decoder.decode(text[start:index + 1])
                except (ValueError, RecursionError):
                    continue


def _iter_config_items(text):
    for value in _iter_json_values(text):
        stack = [value]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(reversed(item))
            else:
                yield item


def _provider_for_url(value):
    if not _valid_url(value):
        return None
    host = urlsplit(value).hostname.lower().rstrip(".")
    for provider, domains in _PROVIDER_DOMAINS.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return provider
    return None


def _detect_provider(item):
    provider = _provider_for_url(item.get("homepage")) or _provider_for_url(item.get("url"))
    if provider:
        return provider
    raw_name = item.get("name")
    name = "".join(raw_name.lower().split()) if isinstance(raw_name, str) else ""
    if "zerror" in name or "ze题库" in name:
        return "zerror_official"
    if any(part in name for part in ("言溪", "言希", "enncy")):
        return "yanxi"
    return None


def _extract_import_fields(item, provider):
    headers = item.get("headers")
    authorization = ""
    if isinstance(headers, dict):
        authorization = next((value for key, value in headers.items()
                              if key.lower() == "authorization"), "")
    data = item.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, RecursionError):
            data = None
    body_token = data.get("token") if isinstance(data, dict) else ""
    raw_url = item.get("url")
    url = ""
    url_token = ""
    if _valid_url(raw_url):
        url_provider = _provider_for_url(raw_url)
        if not url_provider or url_provider == provider:
            parts = urlsplit(raw_url)
            query = parse_qsl(parts.query, keep_blank_values=True)
            credentials = [value for key, value in query if key.lower() == "token"]
            url_token = next((value for value in credentials if clean_token(value)), "")
            url = raw_url
            if credentials:
                query = [(key, value) for key, value in query if key.lower() != "token"]
                url = urlunsplit(parts._replace(query=urlencode(query)))
    candidates = (authorization, body_token) if provider == "zerror_official" else (body_token, authorization)
    token = next((cleaned for value in (*candidates, url_token)
                  if (cleaned := clean_token(value))), "")
    return token, url


def parse_provider_config_text(text):
    """Extract usable entries from embedded JSON without exposing raw input in errors."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("请先粘贴配置文本")
    if len(text) > MAX_PROVIDER_CONFIG_BYTES or len(text.encode("utf-8", errors="replace")) > MAX_PROVIDER_CONFIG_BYTES:
        raise ValueError("配置文本不能超过 256 KB")

    imported = {}
    warnings = []
    ignored = 0
    for item in _iter_config_items(text):
        provider = _detect_provider(item) if isinstance(item, dict) else None
        if not provider:
            ignored += 1
            continue
        token, url = _extract_import_fields(item, provider)
        label = PROVIDER_NAMES[provider]
        if not token or "*" in token or token.lower() == "xxx" or "token" in token.lower():
            warnings.append(f"{label}缺少有效 Token，请先把配置中的占位符换成自己的 Token")
            continue
        try:
            validate_provider_settings({f"{provider}_token": token})
        except ValueError:
            warnings.append(f"{label}的 Token 格式无效，已跳过")
            continue
        if provider in imported:
            warnings.append(f"检测到多份{label}配置，采用最后一份有效配置")
        if "url" in item and not url:
            warnings.append(f"{label}的查询地址无效或与题库不符，保留当前地址")
        imported[provider] = {"token": token, "url": url}
    return {"providers": imported, "warnings": list(dict.fromkeys(warnings)), "ignored": ignored}


_QUESTION_TYPES = {
    "1": "single", "2": "multiple", "3": "completion", "14": "judgement",
    "单选": "single", "单选题": "single", "多选": "multiple", "多选题": "multiple",
    "判断": "judgement", "判断题": "judgement", "填空": "completion", "填空题": "completion",
    "single": "single", "multiple": "multiple", "judgement": "judgement",
    "judgment": "judgement", "completion": "completion",
}


def normalize_question_type(raw):
    return _QUESTION_TYPES.get(str(raw).strip().lower(), "unknown")


def normalize_answer(raw, qtype):
    if not isinstance(raw, str):
        return ""
    parts = [part.strip() for part in re.split(r"[\r\n#]+", raw) if part.strip()]
    if not parts:
        return ""
    qtype = normalize_question_type(qtype)
    if qtype == "judgement":
        return {"正确": "对", "错误": "错"}.get(parts[0], parts[0])
    if qtype == "single":
        return parts[0]
    return "###".join(parts)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request_json(provider, url, timeout, *, payload=None, headers=None):
    try:
        request_headers = {"Accept": "application/json", **(headers or {})}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(url, data=body, headers=request_headers)
        with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            result = json.loads(response.read(1024 * 1024))
        if isinstance(result, dict):
            return result
        logger.warning("第三方题库 %s 返回了无效的响应", provider)
    except HTTPError as exc:
        with exc:
            logger.warning("第三方题库 %s 请求失败，HTTP %s", provider, exc.code)
    except Exception as exc:
        # URLs, authorization headers and upstream messages can contain tokens.
        logger.warning("第三方题库 %s 请求失败（%s）", provider, type(exc).__name__)
    return {}


def _query_fields(title, options, qtype):
    if isinstance(options, (list, tuple)):
        options = "\n".join(str(option) for option in options)
    return {"title": title, "options": str(options or ""), "type": normalize_question_type(qtype)}


def _answer_result(raw, is_ai, qtype):
    answer = normalize_answer(raw, qtype)
    if answer:
        return {"answer": answer, "is_ai": is_ai is True or is_ai == 1}
    return None


def query_yanxi(title, options, qtype, *, token, url, timeout):
    payload = {**_query_fields(title, options, qtype), "token": clean_token(token)}
    response = _request_json("yanxi", url, timeout, payload=payload)
    data = response.get("data")
    if response.get("code") == 1 and isinstance(data, dict):
        return _answer_result(data.get("answer"), data.get("ai"), qtype)
    return None


def query_zerror_official(title, options, qtype, *, token, url, timeout):
    payload = {
        **_query_fields(title, options, qtype),
        "v": "2",
        "images": [],
        "suggestion_title": "",
        "suggestion_options": "",
    }
    response = _request_json(
        "zerror_official", url, timeout, payload=payload,
        headers={"Authorization": f"Bearer {clean_token(token)}"},
    )
    data = response.get("data")
    if response.get("success") is True and isinstance(data, dict) and data.get("code") == 1:
        return _answer_result(data.get("data"), data.get("ai"), qtype)
    return None


QUERY_PROVIDERS = {"yanxi": query_yanxi, "zerror_official": query_zerror_official}


def test_provider_connection(provider, settings):
    """Check a saved credential. Zerror requires one real query."""
    if provider not in PROVIDERS:
        return {"ok": False, "message": "未知的第三方题库"}
    token = settings[f"{provider}_token"]
    if not token:
        return {"ok": False, "message": f"请先保存{PROVIDER_NAMES[provider]} Token"}

    timeout = min(settings["third_party_timeout"], 15)
    if provider == "yanxi":
        url = urlsplit(settings["yanxi_info_url"])
        query = "&".join(filter(None, (url.query, urlencode({"token": token}))))
        response = _request_json(provider, urlunsplit(url._replace(query=query)), timeout)
        data = response.get("data")
        if response.get("code") == 1 and isinstance(data, dict):
            times = data.get("times")
            return {
                "ok": True,
                "message": "连接成功",
                "times": times if type(times) is int else None,
            }
    else:
        result = query_zerror_official(
            "中华人民共和国的首都是哪里？", "北京\n上海\n广州\n深圳", "single",
            token=token, url=settings["zerror_official_url"], timeout=timeout,
        )
        if result:
            return {"ok": True, "message": "测试查询成功"}
    return {"ok": False, "message": "未取得有效结果，请检查接口地址、Token 和额度"}
