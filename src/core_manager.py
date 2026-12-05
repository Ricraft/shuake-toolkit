# -*- coding: utf-8 -*-
"""
核心管理模块 - 自动下载和更新 Yatori/Autovisor 核心
"""

import os
import json
import hashlib
import hmac
import urllib.request
import urllib.error
import zipfile
import shutil
import threading
import ssl
import re
import time
import glob
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

try:
    from .atomic_io import atomic_dump_json, capture_file_state, restore_file_state
except ImportError:  # pragma: no cover - direct maintenance execution
    from atomic_io import atomic_dump_json, capture_file_state, restore_file_state

try:
    from .source_probe import collect_probes
except ImportError:  # pragma: no cover - direct maintenance execution
    from source_probe import collect_probes

try:
    from .core_runtime_locator import managed_yatori_path
except ImportError:  # pragma: no cover - direct maintenance execution
    from core_runtime_locator import managed_yatori_path


class CoreManager:
    """核心管理器 - 支持 GitHub 加速代理"""

    YATORI_FALLBACK_LOCAL_VERSION = "v2.6.2-beta.8"
    AUTOVISOR_FALLBACK_LOCAL_VERSION = "2025/5/2"
    AUTOVISOR_ENTRY_FILES = (
        "Autovisor.exe",
        "AUto.exe",
        "Auto.exe",
        "Autovisor.py",
        "Autovisor_Multi.py",
        "main.py",
        "run.py",
    )
    YATORI_ENTRY_FILES = ("yatori-go-console.exe", "start.bat")
    AUTOVISOR_UPSTREAM_MARKER_FILES = ("README.md", "LICENSE", "requirements.txt")
    AUTOVISOR_PATCH_MARKER_FILES = (
        "Autovisor.py",
        "Autovisor_Multi.py",
        "modules/bootstrap.py",
        "modules/multi_account_runner.py",
        "modules/configs.py",
    )
    AUTOVISOR_PRESERVE_FILES = (
        "configs.ini",
        os.path.join("res", "cookies.json"),
        os.path.join("res", "QRcode.jpg"),
    )
    AUTOVISOR_PRESERVE_DIRS = (
        "logs",
        "runtime_deps",
    )
    
    # GitHub API 配置
    YATORI_REPO = "Yatori-Dev/yatori-go-console"
    YATORI_ROLLBACK_TARGET = "v2.6.2-beta.14"
    YATORI_ROLLBACK_PINS = {
        "asset_name": "yatori-go-console.v2.6.2-beta.14-windows-amd64-release.zip",
        "asset_size": 125912425,
        "sha256": "127e3b97fc092cd6d37ed5dd6dfe27e2471b32bc87b4b4e62be09d24b96bd90a",
    }
    YATORI_API_URL = f"https://api.github.com/repos/{YATORI_REPO}/releases/latest"
    YATORI_RELEASES_API_URL = (
        f"https://api.github.com/repos/{YATORI_REPO}/releases?per_page=20"
    )
    
    # Autovisor 仓库
    AUTOVISOR_REPO = "CXRunfree/Autovisor"
    AUTOVISOR_API_URL = f"https://api.github.com/repos/{AUTOVISOR_REPO}/releases/latest"

    # ZHS 仓库：上游是纯 Python 源码项目，发布只产出 tag 与源码归档，
    # 没有附带 SHA-256 摘要的 release 资产（详见 install_zhs 的安全说明）。
    ZHS_REPO = "pjm314159/zhs"
    ZHS_TAGS_API_URL = f"https://api.github.com/repos/{ZHS_REPO}/tags?per_page=30"
    ZHS_RELEASES_API_URL = f"https://api.github.com/repos/{ZHS_REPO}/releases?per_page=30"
    ZHS_RELEASES_PAGE = f"https://github.com/{ZHS_REPO}/releases/latest"
    ZHS_ARCHIVE_URL_TEMPLATE = "https://github.com/{repo}/archive/refs/tags/{tag}.zip"
    ZHS_SOURCE_ARCHIVE_NOTICE = (
        "ZHS 以上游源码归档分发，GitHub 未提供发布方 SHA-256 摘要；"
        "启动器会计算并记录归档哈希、安装前备份 zhs/，失败时自动回滚。"
    )
    
    # GitHub 加速源列表（顺序仅作探测失败时的兜底顺序，实际下载前会并发测速重排）
    GITHUB_MIRRORS = (
        ("GitHub 直连", ""),
        ("ghfast.top", "https://ghfast.top/"),
        ("gh-proxy.com", "https://gh-proxy.com/"),
        ("gh.h233.eu.org", "https://gh.h233.eu.org/"),
        ("ghproxy.net", "https://ghproxy.net/"),
        ("gh.llkk.cc", "https://gh.llkk.cc/"),
        ("github.moeyy.xyz", "https://github.moeyy.xyz/"),
        ("hub.gitmirror.com", "https://hub.gitmirror.com/"),
    )
    GITHUB_PROXIES = [prefix for _, prefix in GITHUB_MIRRORS if prefix]

    # GitHub API 中转：api.github.com 的匿名额度按 IP 计算，被限流后
    # 直连会一直返回 403。以下中转会把请求转发到自己的出口，额度独立。
    GITHUB_API_MIRRORS = (
        ("gh-proxy.com", "https://gh-proxy.com/"),
        ("gh.h233.eu.org", "https://gh.h233.eu.org/"),
    )
    GITHUB_API_TIMEOUT = 6.0
    GITHUB_PAGE_TIMEOUT = 8.0
    GITHUB_API_RATE_LIMIT_COOLDOWN = 600.0

    # 下载源并发测速：下载前先抢一小段数据，按实测吞吐排序，避免卡在慢速源上
    SOURCE_PROBE_TIMEOUT = 6.0
    SOURCE_PROBE_SECONDS = 2.5
    SOURCE_PROBE_BYTES = 768 * 1024
    SOURCE_PROBE_CACHE_SECONDS = 300.0
    SOURCE_PROBE_WORKERS = 6
    SOURCE_PROBE_DEADLINE = 5.0
    DOWNLOAD_SLOW_GRACE_SECONDS = 12.0
    DOWNLOAD_SLOW_WINDOW_SECONDS = 6.0
    DOWNLOAD_SLOW_MIN_SPEED = 300 * 1024
    
    def __init__(self, base_dir, log_callback=None):
        self.base_dir = base_dir
        self.log_callback = log_callback
        self.yatori_path = managed_yatori_path(base_dir)
        self.autovisor_path = os.path.join(base_dir, "Autovisor")
        
        # 创建目录
        os.makedirs(self.yatori_path, exist_ok=True)
        os.makedirs(self.autovisor_path, exist_ok=True)
        
        # 版本信息文件
        self.version_file = os.path.join(base_dir, ".core_versions.json")
        self.local_versions = self._load_local_versions()
        
        # Never disable certificate validation for executable/core downloads.
        self.ssl_context = ssl.create_default_context()
        self.allow_github_proxies = self._read_env_flag(
            "LAUNCHER_ALLOW_GITHUB_PROXIES", True
        )
        self.probe_github_sources = self._read_env_flag(
            "LAUNCHER_PROBE_GITHUB_SOURCES", True
        )
        self.allow_unverified_core_updates = self._read_env_flag(
            "LAUNCHER_ALLOW_UNVERIFIED_CORE_UPDATES", False
        )
        self._source_probe_cache = {}
        self._source_probe_lock = threading.Lock()
        # GitHub API 通道状态：记住可用的中转，限流后短时间内直接跳过直连
        self._api_preferred_source = None
        self._api_direct_blocked_until = 0.0
        self._api_rate_limit_notice = False
        self._api_last_logged_source = None

    @staticmethod
    def _read_env_flag(name, default=False):
        """Read a boolean environment flag, falling back to ``default``."""
        raw = os.environ.get(name)
        if raw is None or not str(raw).strip():
            return default
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    
    def _log(self, message):
        """记录日志"""
        if self.log_callback:
            self.log_callback(message)
        print(f"[CoreManager] {message}")

    def _format_version_date(self, timestamp):
        dt = datetime.fromtimestamp(timestamp)
        return f"{dt.year}/{dt.month}/{dt.day}"

    def _format_compact_date(self, timestamp):
        return datetime.fromtimestamp(timestamp).strftime("%Y%m%d")

    @staticmethod
    def _parse_yatori_version(value):
        text = str(value or "").strip()
        match = re.fullmatch(
            r"[vV]?(\d+(?:\.\d+)*)"
            r"(?:-([0-9A-Za-z.-]+))?"
            r"(?:\+[0-9A-Za-z.-]+)?",
            text,
        )
        if not match:
            return None

        core = tuple(int(part) for part in match.group(1).split("."))
        prerelease = match.group(2)
        if prerelease is None:
            return core, None

        identifiers = []
        for part in re.findall(r"[A-Za-z]+|\d+", prerelease):
            if part.isdigit():
                identifiers.append((0, int(part)))
            else:
                identifiers.append((1, part.lower()))
        if not identifiers:
            return None
        return core, tuple(identifiers)

    @classmethod
    def _compare_yatori_versions(cls, left, right):
        left_parsed = cls._parse_yatori_version(left)
        right_parsed = cls._parse_yatori_version(right)
        if left_parsed is None or right_parsed is None:
            return None

        left_core, left_pre = left_parsed
        right_core, right_pre = right_parsed
        core_length = max(len(left_core), len(right_core))
        left_core = left_core + (0,) * (core_length - len(left_core))
        right_core = right_core + (0,) * (core_length - len(right_core))
        if left_core != right_core:
            return 1 if left_core > right_core else -1

        if left_pre is None and right_pre is None:
            return 0
        if left_pre is None:
            return 1
        if right_pre is None:
            return -1

        for index in range(max(len(left_pre), len(right_pre))):
            if index >= len(left_pre):
                return -1
            if index >= len(right_pre):
                return 1
            left_part = left_pre[index]
            right_part = right_pre[index]
            if left_part == right_part:
                continue
            if left_part[0] != right_part[0]:
                return -1 if left_part[0] == 0 else 1
            return 1 if left_part[1] > right_part[1] else -1
        return 0

    def _collect_existing_mtimes(self, root_dir, relative_paths):
        mtimes = []
        for relative_path in relative_paths:
            full_path = os.path.join(root_dir, relative_path)
            if os.path.exists(full_path):
                mtimes.append(os.path.getmtime(full_path))
        return mtimes

    def get_autovisor_local_version_info(self):
        recorded_version = self.local_versions.get('autovisor')
        if recorded_version:
            return {
                'display': recorded_version,
                'compare': recorded_version,
                'source': 'local_versions',
            }

        upstream_mtimes = self._collect_existing_mtimes(
            self.autovisor_path,
            self.AUTOVISOR_UPSTREAM_MARKER_FILES,
        )
        patch_mtimes = self._collect_existing_mtimes(
            self.autovisor_path,
            self.AUTOVISOR_PATCH_MARKER_FILES,
        )

        compare_version = self.AUTOVISOR_FALLBACK_LOCAL_VERSION
        if upstream_mtimes:
            compare_version = self._format_version_date(max(upstream_mtimes))

        display_version = compare_version
        if patch_mtimes:
            patch_version = self._format_compact_date(max(patch_mtimes))
            base_compact = compare_version.replace("/", "")
            if patch_version != base_compact:
                display_version = f"{compare_version}（{patch_version}修复版）"

        return {
            'display': display_version,
            'compare': compare_version,
            'source': 'inferred',
        }

    def _build_github_candidate_urls(self, url):
        """Build direct and explicitly enabled proxy candidates for a GitHub URL."""
        candidates = [("GitHub 直连", url)]
        if self.allow_github_proxies:
            candidates.extend(
                (name, prefix + url)
                for name, prefix in self.GITHUB_MIRRORS
                if prefix
            )
        return candidates

    @staticmethod
    def _is_github_asset_url(url):
        """Only release assets are worth mirroring; API endpoints stay direct."""
        text = str(url or "")
        if "api.github.com" in text:
            return False
        return "github.com" in text or "githubusercontent.com" in text

    def _build_github_api_candidate_urls(self, url):
        """Build direct and explicitly enabled proxy candidates for an API URL."""
        candidates = [("GitHub 直连", url)]
        if self.allow_github_proxies:
            candidates.extend(
                (name, prefix + url) for name, prefix in self.GITHUB_API_MIRRORS
            )
        return candidates

    def _fetch_github_api_json(self, url):
        """Fetch GitHub API JSON, falling back to API-capable mirrors.

        ``api.github.com`` counts anonymous requests per IP and answers 403
        once the quota is gone, so a proxy with its own egress is the only
        way to recover without asking the user for a token.
        """
        candidates = self._build_github_api_candidate_urls(url)
        if self._api_preferred_source:
            candidates.sort(
                key=lambda item: 0 if item[0] == self._api_preferred_source else 1
            )
        if time.time() < self._api_direct_blocked_until:
            proxies_only = [item for item in candidates if item[0] != "GitHub 直连"]
            candidates = proxies_only or candidates
        last_error = None
        for source_name, try_url in candidates:
            try:
                request = urllib.request.Request(
                    try_url,
                    headers={
                        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                        'Accept': 'application/vnd.github.v3+json',
                    },
                )
                with urllib.request.urlopen(
                    request, timeout=self.GITHUB_API_TIMEOUT, context=self.ssl_context
                ) as response:
                    payload = response.read()
                if source_name != "GitHub 直连" and (
                    source_name != self._api_last_logged_source
                ):
                    self._api_last_logged_source = source_name
                    self._log(f"GitHub API 直连不可用，已通过 {source_name} 查询")
                self._api_preferred_source = source_name
                return json.loads(payload.decode('utf-8'))
            except Exception as exc:
                last_error = exc
                if source_name == "GitHub 直连" and self._is_rate_limited(exc):
                    self._api_direct_blocked_until = time.time() + self.GITHUB_API_RATE_LIMIT_COOLDOWN
                    if not self._api_rate_limit_notice:
                        self._api_rate_limit_notice = True
                        self._log(
                            "GitHub API 匿名请求已达上限 (403 rate limit)，"
                            "改走镜像查询..."
                        )
                elif source_name == self._api_preferred_source:
                    self._api_preferred_source = None
        if last_error is not None:
            raise last_error
        raise RuntimeError("没有可用的 GitHub API 查询通道")

    def get_yatori_release_by_tag(self, tag):
        if tag != self.YATORI_ROLLBACK_TARGET:
            return None
        pins = self.YATORI_ROLLBACK_PINS
        name = pins["asset_name"]
        digest = f"sha256:{pins['sha256']}"
        download_url = f"https://github.com/{self.YATORI_REPO}/releases/download/{tag}/{name}"
        try:
            raw = self._fetch_github_api_json(
                f"https://api.github.com/repos/{self.YATORI_REPO}/releases/tags/{tag}"
            )
        except Exception as exc:
            self._log(f"目标版本元数据暂不可用（{type(exc).__name__}），使用固定校验值")
            return {
                "version": tag, "asset_name": name, "asset_size": pins["asset_size"],
                "digest": digest, "download_url": download_url,
                "published_at": "2026-10-26T16:10:44Z", "body": "",
                "verification_source": "pinned-release-asset-digest",
            }
        release = self._parse_yatori_release(raw, log=False) if (
            isinstance(raw, dict) and isinstance(raw.get("assets"), list)
        ) else None
        if (
            not release or release["version"] != tag or release["asset_name"] != name
            or release["asset_size"] != pins["asset_size"]
            or self._normalize_sha256_digest(release["digest"]) != pins["sha256"]
        ):
            self._log("Yatori 回退资产元数据与固定校验值不符")
            return None
        return {**release, "digest": digest, "download_url": download_url}

    @staticmethod
    def _is_rate_limited(error):
        if not isinstance(error, urllib.error.HTTPError):
            return False
        if error.code not in (403, 429):
            return False
        headers = getattr(error, "headers", None) or {}
        if str(headers.get("x-ratelimit-remaining") or "").strip() == "0":
            return True
        return "rate limit" in str(getattr(error, "reason", "") or "").lower()

    @staticmethod
    def _prefer_known_proxies(candidates):
        """Put known-good API/page proxies right after the direct URL."""
        preferred_names = {"GitHub 直连", "gh-proxy.com"}
        head = [item for item in candidates if item[0] in preferred_names]
        tail = [item for item in candidates if item[0] not in preferred_names]
        return head + tail

    @staticmethod
    def _download_mode_name(source_name):
        if not source_name or source_name == "GitHub 直连":
            return "直接下载"
        return f"{source_name} 加速"

    @staticmethod
    def _response_total_size(response, fallback=None):
        """Read the full resource size from Content-Range or Content-Length."""
        content_range = response.headers.get("Content-Range") or ""
        if "/" in content_range:
            total = content_range.rsplit("/", 1)[1].strip()
            if total.isdigit():
                return int(total)
        content_length = response.headers.get("Content-Length") or ""
        if content_length.strip().isdigit():
            return int(content_length.strip())
        return fallback

    def _probe_download_source(self, name, url, expected_size=None):
        """Pull a short byte range from one source to estimate its real speed."""
        info = {
            "name": name,
            "url": url,
            "reachable": False,
            "speed": 0.0,
            "latency": None,
            "error": None,
        }
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Range': f'bytes=0-{self.SOURCE_PROBE_BYTES - 1}',
            'Accept': '*/*',
        }
        started = time.time()
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(
                request,
                timeout=self.SOURCE_PROBE_TIMEOUT,
                context=self.ssl_context,
            ) as response:
                status = getattr(response, "status", 200)
                if status not in (200, 206):
                    info["error"] = f"HTTP {status}"
                    return info
                content_type = (response.headers.get("Content-Type") or "").lower()
                total_size = self._response_total_size(response)
                if expected_size and total_size and total_size != expected_size:
                    info["error"] = f"文件大小不符（{total_size} 字节）"
                    return info
                if content_type.startswith("text/html") and not str(url).endswith(".html"):
                    info["error"] = "返回的不是文件（text/html）"
                    return info
                first_byte_at = time.time()
                info["latency"] = first_byte_at - started
                received = 0
                deadline = first_byte_at + self.SOURCE_PROBE_SECONDS
                while received < self.SOURCE_PROBE_BYTES and time.time() < deadline:
                    chunk = response.read(
                        min(64 * 1024, self.SOURCE_PROBE_BYTES - received)
                    )
                    if not chunk:
                        break
                    received += len(chunk)
                elapsed = max(time.time() - first_byte_at, 0.001)
                info["speed"] = received / elapsed
                info["reachable"] = received > 0
                if not info["reachable"]:
                    info["error"] = "未读到数据"
        except urllib.error.HTTPError as exc:
            info["latency"] = time.time() - started
            info["error"] = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001 - 探测失败只影响排序
            info["latency"] = time.time() - started if info["latency"] is None else info["latency"]
            info["error"] = f"{type(exc).__name__}: {exc}"
        return info

    @staticmethod
    def _source_probe_failure(name, url, error):
        return {
            "name": name,
            "url": url,
            "reachable": False,
            "speed": 0.0,
            "latency": None,
            "error": error,
        }

    def _ranked_download_sources(self, url, expected_size=None):
        """Probe every candidate concurrently and return them fastest-first."""
        candidates = self._build_github_candidate_urls(url)
        if len(candidates) <= 1 or not self.probe_github_sources:
            return candidates

        cache_key = (url, expected_size)
        now = time.time()
        with self._source_probe_lock:
            cached = self._source_probe_cache.get(cache_key)
            if cached and now - cached[0] < self.SOURCE_PROBE_CACHE_SECONDS:
                return list(cached[1])

        self._log(f"正在检测 {len(candidates)} 个下载源的连通性与速度...")
        results = collect_probes(
            candidates,
            self._probe_download_source,
            probe_kwargs={"expected_size": expected_size},
            deadline=self.SOURCE_PROBE_DEADLINE,
            workers=self.SOURCE_PROBE_WORKERS,
            failure_factory=self._source_probe_failure,
        )
        summary = []
        for item in results:
            if item["reachable"]:
                summary.append(f"{item['name']} {self._format_size(item['speed'])}/s")
            else:
                summary.append(f"{item['name']} 不可用")
        self._log("下载源检测结果: " + "；".join(summary))

        ranked = [(item["name"], item["url"]) for item in results]
        working = [item for item in results if item["reachable"]]
        if working:
            self._log(f"已选择 {self._download_mode_name(working[0]['name'])} 下载")
        else:
            self._log("所有下载源探测均失败，将按原始顺序逐个尝试")

        with self._source_probe_lock:
            self._source_probe_cache[cache_key] = (now, list(ranked))
        return ranked

    
    def _format_size(self, size_bytes):
        """格式化字节大小"""
        if size_bytes is None:
            return "未知"
        for unit in ['B', 'KB', 'MB', 'GB']:
            if size_bytes < 1024:
                return f"{size_bytes:.1f} {unit}"
            size_bytes /= 1024
        return f"{size_bytes:.1f} TB"
    
    def _format_duration(self, seconds):
        """格式化耗时"""
        seconds = int(seconds)
        if seconds < 60:
            return f"{seconds}秒"
        minutes, sec = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}分{sec}秒"
        hours, minutes = divmod(minutes, 60)
        return f"{hours}时{minutes}分{sec}秒"

    def _safe_name(self, value):
        return re.sub(r'[^A-Za-z0-9._-]+', '_', str(value or 'unknown')).strip('_') or 'unknown'

    @staticmethod
    def _safe_extract_zip(zip_ref, destination):
        """Extract a downloaded archive without allowing path traversal."""
        destination = os.path.abspath(destination)
        for member in zip_ref.infolist():
            target = os.path.abspath(os.path.join(destination, member.filename))
            if os.path.commonpath((destination, target)) != destination:
                raise ValueError(f"压缩包包含越界路径: {member.filename}")
        zip_ref.extractall(destination)
    
    def _load_local_versions(self):
        """加载本地版本信息"""
        defaults = {'yatori': None, 'autovisor': None, 'zhs': None, 'last_check': None}
        if os.path.exists(self.version_file):
            try:
                with open(self.version_file, 'r', encoding='utf-8') as f:
                    versions = json.load(f)
                if not isinstance(versions, dict):
                    self._log(
                        "版本文件顶层格式无效，期望 JSON 对象，使用默认版本信息"
                    )
                    return defaults
                return versions
            except Exception as e:
                self._log(f"加载版本文件失败: {e}")
        return defaults
    
    def _save_local_versions(self):
        """保存本地版本信息"""
        try:
            atomic_dump_json(self.version_file, self.local_versions)
            return True
        except Exception as e:
            self._log(f"保存版本文件失败: {e}")
            return False

    def _directory_has_any_file(self, directory, file_names):
        return os.path.isdir(directory) and any(
            os.path.exists(os.path.join(directory, name)) for name in file_names
        )

    def _find_existing_dir(self, candidates, required_files):
        seen = set()
        for candidate in candidates:
            matches = sorted(glob.glob(candidate)) if "*" in candidate else [candidate]
            for matched in matches:
                normalized = os.path.normpath(matched)
                normalized_case = os.path.normcase(normalized)
                if normalized_case in seen:
                    continue
                seen.add(normalized_case)
                if self._directory_has_any_file(normalized, required_files):
                    return normalized
        return None
    
    def check_yatori_installed(self):
        """检查 Yatori 是否已安装"""
        detected_path = self._find_existing_dir(
            [
                self.yatori_path,
                os.path.join(self.base_dir, "yatori-go-console*", "yatori-go-console*", "command"),
                os.path.join(self.base_dir, "yatori-go-console*", "command"),
                os.path.join(self.base_dir, "yatori-go-console*"),
            ],
            self.YATORI_ENTRY_FILES,
        )
        return bool(detected_path)
    
    def check_autovisor_installed(self):
        """检查 Autovisor 是否已安装 - 支持多个可能的入口文件"""
        return bool(self._find_existing_dir(
            [
                self.autovisor_path,
                os.path.join(self.base_dir, "AUto"),
                os.path.join(self.base_dir, "Auto"),
                os.path.join(self.base_dir, "Autovisor*", "Autovisor*"),
                os.path.join(self.base_dir, "Autovisor*"),
                os.path.join(self.base_dir, "AUto*", "AUto*"),
                os.path.join(self.base_dir, "AUto*"),
                os.path.join(self.base_dir, "Auto*", "Auto*"),
                os.path.join(self.base_dir, "Auto*"),
            ],
            self.AUTOVISOR_ENTRY_FILES,
        ))
    
    def get_autovisor_entry_file(self):
        """获取 Autovisor 入口文件路径 - 按优先级返回第一个存在的"""
        autovisor_dir = self._find_existing_dir(
            [
                self.autovisor_path,
                os.path.join(self.base_dir, "AUto"),
                os.path.join(self.base_dir, "Auto"),
                os.path.join(self.base_dir, "Autovisor*", "Autovisor*"),
                os.path.join(self.base_dir, "Autovisor*"),
                os.path.join(self.base_dir, "AUto*", "AUto*"),
                os.path.join(self.base_dir, "AUto*"),
                os.path.join(self.base_dir, "Auto*", "Auto*"),
                os.path.join(self.base_dir, "Auto*"),
            ],
            self.AUTOVISOR_ENTRY_FILES,
        )
        if not autovisor_dir:
            return None

        for entry in self.AUTOVISOR_ENTRY_FILES:
            entry_path = os.path.join(autovisor_dir, entry)
            if os.path.exists(entry_path):
                return entry_path

        return None
    
    def get_yatori_latest_release(self):
        """获取 Yatori 最新 release 信息 (增加代理支持)"""
        try:
            self._log("正在检查 Yatori 最新版本...")

            # 1. 并行请求 releases 列表与 latest：两者共享同一套镜像回退，
            # 串行等待在限流时会把「检查更新」拖到十几秒。列表结果优先，
            # 因为它能覆盖 beta/prerelease 通道。
            with ThreadPoolExecutor(max_workers=2) as pool:
                releases_future = pool.submit(
                    self._fetch_github_api_json, self.YATORI_RELEASES_API_URL
                )
                latest_future = pool.submit(
                    self._fetch_github_api_json, self.YATORI_API_URL
                )
                releases_data, releases_error = self._await_future(releases_future)
                latest_data, latest_error = self._await_future(latest_future)

            if releases_data is not None:
                release = self._select_yatori_release(releases_data)
                if release:
                    return release
                self._log("发布列表中未找到可安装的 Yatori Windows ZIP，尝试 latest API...")
            elif releases_error is not None:
                self._log(f"访问发布列表失败 ({releases_error})，尝试 latest API...")

            # 2. 兼容旧路径：当 releases 列表不可用或不含可安装资源时用 latest。
            if latest_data is not None:
                release = self._parse_yatori_release(latest_data)
                if release:
                    return release
                self._log("latest API 中没有可安装的 Yatori Windows ZIP，尝试备用方式...")
            elif latest_error is not None:
                self._log(f"访问 latest API 失败 ({latest_error})，尝试备用方式...")

            # 3. 尝试备用方式
            return self._get_yatori_latest_fallback()

        except Exception as e:
            self._log(f"获取版本信息完全失败: {e}")

        return None

    def _await_future(self, future):
        """Wait for an API future and turn failures into (None, error)."""
        try:
            return future.result(timeout=self.GITHUB_API_TIMEOUT * 2 + 2), None
        except Exception as exc:  # noqa: BLE001 - 交由调用方记录
            return None, exc

    @staticmethod
    def _github_release_time_key(release):
        value = str(
            release.get("published_at")
            or release.get("created_at")
            or ""
        )
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0

    def _select_yatori_release(self, releases):
        """Select newest installable Yatori release, including beta/prerelease."""
        if not isinstance(releases, list):
            return None

        candidates = []
        for release in releases:
            if not isinstance(release, dict) or release.get("draft"):
                continue
            parsed = self._parse_yatori_release(release, log=False)
            if parsed:
                parsed["prerelease"] = bool(release.get("prerelease"))
                candidates.append(
                    (
                        self._parse_yatori_version(parsed.get("version")),
                        self._github_release_time_key(release),
                        parsed,
                    )
                )

        if not candidates:
            return None

        # GitHub usually returns releases by publication time, but an older
        # tag can be edited or republished later. Prefer the highest semantic
        # version so that a recently touched beta cannot hide a newer build.
        known_versions = [item for item in candidates if item[0] is not None]
        pool = known_versions or candidates
        selected = pool[0]
        for candidate in pool[1:]:
            if known_versions:
                comparison = self._compare_yatori_versions(
                    candidate[2].get("version"),
                    selected[2].get("version"),
                )
                if comparison > 0 or (
                    comparison == 0 and candidate[1] > selected[1]
                ):
                    selected = candidate
            elif candidate[1] > selected[1]:
                selected = candidate
        chosen = selected[2]
        self._log(f"最新版本: {chosen.get('version')}")
        self._log(f"匹配到资源: {chosen.get('asset_name')}")
        return chosen

    @staticmethod
    def _is_yatori_windows_amd64_asset(name):
        """Return whether an asset name unambiguously targets Windows x64."""
        if not isinstance(name, str) or not name.lower().endswith(".zip"):
            return False

        tokens = {
            token
            for token in re.split(r"[-_.]+", name.lower())
            if token
        }
        if tokens & {"darwin", "linux", "macos", "osx", "arm64", "aarch64"}:
            return False

        windows = bool(tokens & {"windows", "win", "win64"})
        amd64 = bool(tokens & {"amd64", "x64", "win64"}) or {
            "x86",
            "64",
        }.issubset(tokens)
        return windows and amd64

    def _parse_yatori_release(self, data, *, log=True):
        """解析 Yatori release 数据"""
        if not isinstance(data, dict):
            return None
        version = data.get('tag_name', 'unknown')
        assets = data.get('assets', [])

        download_url = None
        asset_name = None
        selected_asset = None

        # 只接受明确标注 Windows x64/amd64 的 ZIP。旧的 ``'win' in
        # name`` 会把 ``darwin-amd64`` 误判成 Windows 包；任意 ZIP
        # 回退还可能选中 Linux/ARM 构建。
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = asset.get('name', '')
            if self._is_yatori_windows_amd64_asset(name):
                download_url = asset.get('browser_download_url')
                if not isinstance(download_url, str) or not download_url.strip():
                    continue
                asset_name = name
                selected_asset = asset
                break

        if not download_url:
            if log:
                self._log("未找到明确标注 Windows amd64/x64 的 ZIP 发行资源")
            return None

        if log:
            self._log(f"最新版本: {version}")
            self._log(f"匹配到资源: {asset_name}")

        return {
            'version': version,
            'download_url': download_url,
            'asset_name': asset_name,
            'digest': selected_asset.get('digest') if selected_asset else None,
            'asset_size': selected_asset.get('size') if selected_asset else None,
            'asset_id': selected_asset.get('id') if selected_asset else None,
            'verification_source': 'github-release-asset-digest',
            'published_at': data.get('published_at'),
            'body': data.get('body', '')
        }
    
    def _get_yatori_latest_fallback(self):
        """备用方式获取最新版本（爬取 releases 页面获取实际下载链接）"""
        latest_url = f"https://github.com/{self.YATORI_REPO}/releases/latest"
        last_error = None
        for source_name, try_url in self._prefer_known_proxies(
            self._build_github_candidate_urls(latest_url)
        ):
            try:
                self._log(f"探测 Yatori 版本 ({source_name})")
                req = urllib.request.Request(
                    try_url,
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'},
                    method='HEAD'
                )

                with urllib.request.urlopen(
                    req, timeout=self.GITHUB_PAGE_TIMEOUT, context=self.ssl_context
                ) as response:
                    final_url = response.geturl()
                    # 从 URL 中提取版本号，例如 /releases/tag/v1.2.3
                    if '/tag/' in final_url:
                        version = final_url.split('/tag/')[-1].split('?')[0]
                        # 爬取 releases/tag 页面获取实际的 Windows 资源下载链接
                        download_url = self._scrape_yatori_download_url(
                            f"https://github.com/{self.YATORI_REPO}/releases/tag/{version}"
                        )
                        if download_url:
                            self._log(f"获取到最新版本: {version} (通过探测)")
                            return {
                                'version': version,
                                'download_url': download_url,
                                'asset_name': '通过探测获取',
                                'digest': None,
                                'asset_size': None,
                                'verification_source': 'unavailable',
                                'published_at': None,
                                'body': '通过备用方式获取'
                            }
                        self._log(f"获取到版本 {version}，但无法解析下载链接，继续尝试...")
            except Exception as exc:
                last_error = exc
                continue
        if last_error:
            self._log(f"Yatori 备用版本探测失败: {last_error}")
        return None

    def _scrape_yatori_download_url(self, tag_url):
        """爬取 release tag 页面，解析出 Windows 实际 .zip 下载链接"""
        version = tag_url.rstrip('/').split('/tag/')[-1]
        expanded_url = (
            f"https://github.com/{self.YATORI_REPO}/releases/expanded_assets/"
            f"{version}"
        )
        page_urls = (expanded_url, tag_url)
        last_error = None

        for page_url in page_urls:
            for source_name, try_url in self._prefer_known_proxies(
                self._build_github_candidate_urls(page_url)
            ):
                try:
                    page_kind = "资源列表" if page_url == expanded_url else "发行页面"
                    self._log(f"解析 Yatori {page_kind} ({source_name})")
                    req = urllib.request.Request(
                        try_url,
                        headers={
                            'User-Agent': (
                                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                                'AppleWebKit/537.36'
                            )
                        }
                    )
                    with urllib.request.urlopen(
                        req,
                        timeout=self.GITHUB_PAGE_TIMEOUT,
                        context=self.ssl_context,
                    ) as response:
                        html = response.read().decode('utf-8', errors='replace')
                    asset = self._extract_yatori_asset_url(html)
                    if asset:
                        download_url, is_windows = asset
                        if is_windows:
                            self._log(
                                f"匹配到 Windows 资源: {download_url.split('/')[-1]}"
                            )
                        else:
                            self._log(
                                "未找到平台标识，使用唯一可用 ZIP: "
                                f"{download_url.split('/')[-1]}"
                            )
                        return download_url
                except Exception as exc:
                    last_error = exc
                    continue

        if last_error:
            self._log(f"Yatori 发行资源解析失败: {last_error}")
        else:
            self._log("Yatori 发行资源中未找到任何 .zip 下载链接")

        return None

    def _extract_yatori_asset_url(self, html):
        repo_path = re.escape(self.YATORI_REPO)
        base_pattern = rf'/{repo_path}/releases/download/[^"\']*'
        windows_match = re.search(
            rf'({base_pattern}(?:windows|win64|win-amd64)[^"\']*\.zip)',
            html,
            re.IGNORECASE,
        )
        if windows_match:
            return "https://github.com" + windows_match.group(1), True

        zip_matches = re.findall(
            rf'({base_pattern}\.zip)',
            html,
            re.IGNORECASE,
        )
        compatible = [
            path
            for path in zip_matches
            if not re.search(r'(linux|darwin|macos|aarch64|arm64)', path, re.I)
        ]
        if len(compatible) == 1:
            return "https://github.com" + compatible[0], False
        return None

    def get_autovisor_latest_release(self):
        """获取 Autovisor 最新信息 - 增强错误日志"""
        try:
            self._log("正在检查 Autovisor 最新版本...")
            try:
                data = self._fetch_github_api_json(self.AUTOVISOR_API_URL)
                version = data.get('tag_name', 'latest')

                # 优先使用 zipball_url，没有就报错
                zipball_url = data.get('zipball_url')
                if not zipball_url:
                    self._log("[错误] API 响应中未找到 zipball_url，无法获取下载链接")
                    return None

                self._log(f"Autovisor 最新版本: {version}")
                return {
                    'version': version,
                    'download_url': zipball_url,
                    'digest': None,
                    'asset_size': None,
                    'verification_source': 'unavailable',
                    'published_at': data.get('published_at'),
                    'source': 'zipball_url'
                }
            except urllib.error.HTTPError as e:
                self._log(f"[错误] Autovisor API 获取失败: HTTP {e.code} - {e.reason}")
            except urllib.error.URLError as e:
                self._log(f"[错误] Autovisor 网络连接失败: {e.reason}")
            except json.JSONDecodeError as e:
                self._log(f"[错误] Autovisor API 响应解析失败: {e}")

            fallback_label = "GitHub 页面与代理" if self.allow_github_proxies else "GitHub 页面"
            self._log(f"Autovisor API 直连失败，尝试通过{fallback_label}回退...")
            return self._get_autovisor_latest_fallback()
        except Exception as e:
            self._log(f"[错误] Autovisor 获取版本信息时发生未知错误: {type(e).__name__}: {e}")
            return None

    def _get_autovisor_latest_fallback(self):
        """通过 GitHub releases/latest 页面及代理回退探测 Autovisor 最新版本"""
        latest_url = f"https://github.com/{self.AUTOVISOR_REPO}/releases/latest"
        last_error = None
        for source_name, try_url in self._prefer_known_proxies(
            self._build_github_candidate_urls(latest_url)
        ):
            try:
                self._log(f"探测 Autovisor 版本 ({source_name})")
                req = urllib.request.Request(
                    try_url,
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'},
                    method='HEAD'
                )

                with urllib.request.urlopen(
                    req, timeout=self.GITHUB_PAGE_TIMEOUT, context=self.ssl_context
                ) as response:
                    final_url = response.geturl()
                    if '/tag/' in final_url:
                        version = final_url.split('/tag/')[-1].split('?')[0]
                        download_url = f"https://github.com/{self.AUTOVISOR_REPO}/archive/refs/tags/{version}.zip"
                        self._log(f"获取到 Autovisor 最新版本: {version} (通过探测)")
                        return {
                            'version': version,
                            'download_url': download_url,
                            'digest': None,
                            'asset_size': None,
                            'verification_source': 'unavailable',
                            'published_at': None,
                            'source': 'tag-archive'
                        }
            except Exception as e:
                last_error = e
                continue

        if last_error:
            self._log(f"Autovisor 版本探测失败: {last_error}")
        return None

    def download_file(self, url, target_path, progress_callback=None, expected_size=None):
        """下载文件 (自动测速选源、失败降级、速度/耗时/进度显示)"""
        if self.allow_github_proxies and self._is_github_asset_url(url):
            sources = self._ranked_download_sources(url, expected_size)
        else:
            sources = [(None, url)]

        last_error = None

        for source_index, (source_name, try_url) in enumerate(sources):
            mode = self._download_mode_name(source_name)
            has_fallback = source_index < len(sources) - 1

            try:
                self._log(f"正在尝试 {mode}: {try_url}")

                req = urllib.request.Request(
                    try_url,
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
                )

                with urllib.request.urlopen(req, timeout=30, context=self.ssl_context) as response:
                    total_size = int(response.headers.get('Content-Length', 0)) or None
                    downloaded = 0
                    chunk_size = 64 * 1024   # 64KB，比 16KB 更顺一点
                    start_time = time.time()
                    last_log_time = 0
                    last_ui_time = 0
                    slow_window_start = start_time
                    slow_window_bytes = 0

                    if total_size:
                        self._log(f"{mode} 已连接，文件大小: {self._format_size(total_size)}")
                    else:
                        self._log(f"{mode} 已连接，文件大小未知")

                    with open(target_path, 'wb') as f:
                        while True:
                            chunk = response.read(chunk_size)
                            if not chunk:
                                break

                            f.write(chunk)
                            downloaded += len(chunk)

                            now = time.time()
                            elapsed = max(now - start_time, 0.001)
                            speed = downloaded / elapsed  # B/s

                            progress = None
                            eta = None
                            if total_size:
                                progress = (downloaded / total_size) * 100
                                remain = max(total_size - downloaded, 0)
                                eta = remain / speed if speed > 1 else None

                            # UI 更新频率高一点
                            if progress_callback and (now - last_ui_time >= 0.2):
                                progress_callback({
                                    'progress': progress if progress is not None else 0,
                                    'downloaded': downloaded,
                                    'total': total_size,
                                    'speed': speed,
                                    'elapsed': elapsed,
                                    'eta': eta,
                                    'mode': mode,
                                    'url': try_url,
                                })
                                last_ui_time = now

                            # 自适应降级：探测很快但实际被限速的源，按窗口速度切换下一个
                            if has_fallback and elapsed >= self.DOWNLOAD_SLOW_GRACE_SECONDS:
                                window_elapsed = now - slow_window_start
                                if window_elapsed >= self.DOWNLOAD_SLOW_WINDOW_SECONDS:
                                    window_speed = (downloaded - slow_window_bytes) / max(window_elapsed, 0.001)
                                    if window_speed < self.DOWNLOAD_SLOW_MIN_SPEED:
                                        raise IOError(
                                            f"速度过慢（{self._format_size(window_speed)}/s），"
                                            "切换到下一个下载源"
                                        )
                                    slow_window_start = now
                                    slow_window_bytes = downloaded

                            # 日志更新频率低一点，避免刷屏
                            if now - last_log_time >= 1.0:
                                if total_size:
                                    self._log(
                                        f"{mode} 下载中: {progress:.1f}% | "
                                        f"{self._format_size(downloaded)}/{self._format_size(total_size)} | "
                                        f"速度 {self._format_size(speed)}/s | "
                                        f"已用 {self._format_duration(elapsed)} | "
                                        f"剩余 {self._format_duration(eta) if eta is not None else '未知'}"
                                    )
                                else:
                                    self._log(
                                        f"{mode} 下载中: "
                                        f"{self._format_size(downloaded)} | "
                                        f"速度 {self._format_size(speed)}/s | "
                                        f"已用 {self._format_duration(elapsed)}"
                                    )
                                last_log_time = now

                    if total_size is not None and downloaded != total_size:
                        raise IOError(
                            f"下载不完整: 期望 {total_size} 字节，实际 {downloaded} 字节"
                        )

                    # 最后一帧，确保 100%
                    total_elapsed = time.time() - start_time
                    avg_speed = downloaded / max(total_elapsed, 0.001)

                    if progress_callback:
                        progress_callback({
                            'progress': 100 if total_size else 0,
                            'downloaded': downloaded,
                            'total': total_size,
                            'speed': avg_speed,
                            'elapsed': total_elapsed,
                            'eta': 0,
                            'mode': mode,
                            'url': try_url,
                        })

                    self._log(
                        f"下载成功！耗时 {self._format_duration(total_elapsed)}，"
                        f"平均速度 {self._format_size(avg_speed)}/s"
                    )
                    return True

            except urllib.error.HTTPError as e:
                last_error = e
                if e.code == 404:
                    self._log(f"{mode} 失败: 资源不存在 (404)")
                else:
                    self._log(f"{mode} 失败: HTTP {e.code} - {e.reason}")

            except Exception as e:
                last_error = e
                self._log(f"{mode} 失败: {e}")

            if os.path.exists(target_path):
                try:
                    os.remove(target_path)
                except:
                    pass

        self._log(f"所有下载渠道均失败。最后错误: {last_error}")
        return False

    @staticmethod
    def _normalize_sha256_digest(value):
        """Normalize GitHub's ``sha256:<hex>`` asset digest."""
        if not isinstance(value, str):
            return None
        algorithm, separator, digest = value.strip().partition(":")
        if separator != ":" or algorithm.lower() != "sha256":
            return None
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            return None
        return digest.lower()

    def _verify_release_archive(self, archive_path, release_info):
        """Verify a downloaded core before extraction or replacement.

        GitHub exposes a SHA-256 digest for uploaded release assets. Source
        archives and HTML fallback discovery do not expose an equivalent
        publisher-bound digest, so automatic installation is refused by
        default. A developer can explicitly opt in with
        ``LAUNCHER_ALLOW_UNVERIFIED_CORE_UPDATES=1``.
        """
        raw_digest = release_info.get("digest")
        expected_digest = self._normalize_sha256_digest(raw_digest)
        if expected_digest is None:
            reason = "缺少 SHA-256 摘要" if not raw_digest else "SHA-256 摘要格式无效"
            if self.allow_unverified_core_updates:
                self._log(
                    f"[安全警告] 更新资源{reason}，已按显式环境变量允许未校验安装"
                )
                return True
            self._log(
                f"[安全拦截] 更新资源{reason}，拒绝自动安装；"
                "可等待发布方提供 GitHub 资源摘要或手动核验安装"
            )
            return False

        expected_size = release_info.get("asset_size")
        try:
            expected_size = int(expected_size) if expected_size is not None else None
        except (TypeError, ValueError):
            self._log("[安全拦截] GitHub 资源大小元数据无效，拒绝自动安装")
            return False
        if expected_size is not None and expected_size >= 0:
            actual_size = os.path.getsize(archive_path)
            if actual_size != expected_size:
                self._log(
                    "[安全拦截] 更新资源大小不匹配: "
                    f"期望 {expected_size} 字节，实际 {actual_size} 字节"
                )
                return False

        digest = hashlib.sha256()
        with open(archive_path, "rb") as archive:
            for chunk in iter(lambda: archive.read(1024 * 1024), b""):
                digest.update(chunk)
        actual_digest = digest.hexdigest()
        if not hmac.compare_digest(actual_digest, expected_digest):
            self._log(
                "[安全拦截] 更新资源 SHA-256 校验失败，下载内容可能损坏或被替换"
            )
            return False

        self._log(f"更新资源 SHA-256 校验通过: {actual_digest}")
        return True

    def _can_download_release(self, release_info):
        """Reject unverified automatic updates before spending bandwidth."""
        raw_digest = release_info.get("digest")
        if self._normalize_sha256_digest(raw_digest) is not None:
            return True
        if self.allow_unverified_core_updates:
            return True
        reason = "缺少 SHA-256 摘要" if not raw_digest else "SHA-256 摘要格式无效"
        self._log(
            f"[安全拦截] 更新资源{reason}，未开始下载；"
            "可等待发布方提供 GitHub 资源摘要或手动核验安装"
        )
        return False

    def _find_yatori_source_dir(self, extract_dir):
        """Locate the runnable Yatori directory inside a release archive."""
        candidates = []
        extract_dir = os.path.abspath(extract_dir)
        for root, _dirs, files in os.walk(extract_dir):
            names = set(files)
            if not any(entry in names for entry in self.YATORI_ENTRY_FILES):
                continue
            relative = os.path.relpath(root, extract_dir)
            depth = 0 if relative == "." else len(relative.split(os.sep))
            score = (
                1 if "yatori-go-console.exe" in names else 0,
                sum(entry in names for entry in self.YATORI_ENTRY_FILES),
                -depth,
            )
            candidates.append((score, root))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]
    
    def install_yatori(self, release_info, progress_callback=None):
        """Install Yatori through a validated, rollback-capable directory swap."""
        version = release_info['version']
        download_url = release_info['download_url']
        safe_version = self._safe_name(version)
        work_dir = tempfile.mkdtemp(
            prefix=f".yatori-update-{safe_version}-",
            dir=os.path.dirname(os.path.abspath(self.yatori_path)),
        )
        temp_zip = os.path.join(work_dir, "release.zip")
        temp_extract = os.path.join(work_dir, "extract")
        stage_dir = os.path.join(work_dir, "stage")
        backup_dir = os.path.join(work_dir, "previous")
        moved_old = False
        activated_new = False
        preserve_work_dir = False
        previous_versions = dict(self.local_versions)

        try:
            self._log(f"正在安装 Yatori {version}...")
            if not self._can_download_release(release_info):
                return False

            # Capture the current config only from the live core. A fixed
            # config.yaml.bak file can be stale and must never be reused.
            config_file = os.path.join(self.yatori_path, "config.yaml")
            config_bytes = None
            if os.path.isfile(config_file):
                with open(config_file, "rb") as handle:
                    config_bytes = handle.read()

            if not self.download_file(
                download_url,
                temp_zip,
                progress_callback,
                expected_size=release_info.get('asset_size'),
            ):
                return False
            if not self._verify_release_archive(temp_zip, release_info):
                return False

            self._log("正在解压...")
            os.makedirs(temp_extract, exist_ok=True)
            with zipfile.ZipFile(temp_zip, 'r') as zip_ref:
                self._safe_extract_zip(zip_ref, temp_extract)

            source_dir = self._find_yatori_source_dir(temp_extract)
            if not source_dir:
                raise ValueError("发行包中未找到可运行的 Yatori 入口文件")

            self._log("正在准备新版本...")
            shutil.copytree(source_dir, stage_dir)
            if not self._directory_has_any_file(stage_dir, self.YATORI_ENTRY_FILES):
                raise ValueError("Yatori 新版本暂存校验失败")

            if config_bytes is not None:
                with open(os.path.join(stage_dir, "config.yaml"), "wb") as handle:
                    handle.write(config_bytes)
                self._log("已恢复用户配置")

            # Both directories live under base_dir, so the final activation is
            # a same-volume rename. Keep the previous core until activation
            # and metadata updates have completed.
            if os.path.exists(self.yatori_path):
                self._log("正在切换到新版本...")
                os.replace(self.yatori_path, backup_dir)
                moved_old = True
            os.replace(stage_dir, self.yatori_path)
            activated_new = True

            self.local_versions['yatori'] = version
            self.local_versions['last_check'] = datetime.now().isoformat()
            if not self._save_local_versions():
                raise OSError("无法保存 Yatori 版本记录")

            if moved_old and os.path.exists(backup_dir):
                try:
                    shutil.rmtree(backup_dir)
                except Exception as cleanup_error:
                    preserve_work_dir = True
                    self._log(
                        "新版本已启用，但旧版本备份清理失败，"
                        f"已保留在 {backup_dir}: {cleanup_error}"
                    )

            self._log(f"Yatori {version} 安装完成！")
            return True

        except Exception as e:
            self.local_versions = previous_versions
            self._log(f"安装失败: {e}")
            if moved_old and os.path.exists(backup_dir):
                try:
                    if os.path.exists(self.yatori_path):
                        shutil.rmtree(self.yatori_path)
                    os.replace(backup_dir, self.yatori_path)
                    activated_new = False
                    self._log("已回滚到更新前的 Yatori")
                except Exception as rollback_error:
                    preserve_work_dir = True
                    self._log(
                        "回滚 Yatori 失败，旧版本备份已保留在 "
                        f"{backup_dir}: {rollback_error}"
                    )
            elif activated_new and os.path.exists(self.yatori_path):
                try:
                    shutil.rmtree(self.yatori_path)
                except Exception as cleanup_error:
                    self._log(f"清理未完成的 Yatori 安装失败: {cleanup_error}")
            return False
        finally:
            if not preserve_work_dir and os.path.exists(work_dir):
                try:
                    shutil.rmtree(work_dir)
                except Exception as cleanup_error:
                    self._log(f"清理 Yatori 更新临时目录失败: {cleanup_error}")

    def _find_autovisor_source_dir(self, extract_dir):
        candidates = [extract_dir]
        for root, dirs, files in os.walk(extract_dir):
            score = 0
            names = set(files) | set(dirs)
            if any(entry in names for entry in self.AUTOVISOR_ENTRY_FILES):
                score += 4
            if "requirements.txt" in names:
                score += 2
            if "modules" in names:
                score += 2
            if "res" in names:
                score += 1
            if score >= 4:
                return root
            candidates.append(root)

        items = os.listdir(extract_dir)
        if len(items) == 1 and os.path.isdir(os.path.join(extract_dir, items[0])):
            return os.path.join(extract_dir, items[0])

        return candidates[0]

    def _restore_path(self, source, target):
        if not os.path.exists(source):
            return
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.isdir(source):
            if os.path.exists(target):
                shutil.rmtree(target)
            shutil.copytree(source, target)
        else:
            shutil.copy2(source, target)

    def install_autovisor(self, release_info, progress_callback=None):
        """安装/更新 Autovisor，保留用户配置和运行日志。"""
        version = release_info['version']
        download_url = release_info['download_url']
        safe_version = self._safe_name(version)

        temp_zip = os.path.join(self.base_dir, f"autovisor-{safe_version}.zip")
        temp_extract = os.path.join(self.base_dir, f"autovisor-{safe_version}-temp")
        backup_dir = os.path.join(self.base_dir, f"Autovisor-backup-{datetime.now().strftime('%Y%m%d%H%M%S')}")
        preserve_dir = os.path.join(self.base_dir, f"autovisor-preserve-{datetime.now().strftime('%Y%m%d%H%M%S')}")
        moved_old = False

        try:
            self._log(f"正在安装 Autovisor {version}...")
            if not self._can_download_release(release_info):
                return False

            os.makedirs(preserve_dir, exist_ok=True)
            for relative_path in self.AUTOVISOR_PRESERVE_FILES:
                src = os.path.join(self.autovisor_path, relative_path)
                dst = os.path.join(preserve_dir, relative_path)
                if os.path.exists(src):
                    self._restore_path(src, dst)
            for relative_path in self.AUTOVISOR_PRESERVE_DIRS:
                src = os.path.join(self.autovisor_path, relative_path)
                dst = os.path.join(preserve_dir, relative_path)
                if os.path.exists(src):
                    self._restore_path(src, dst)
            self._log("已备份 Autovisor 用户配置和运行数据")

            if not self.download_file(
                download_url,
                temp_zip,
                progress_callback,
                expected_size=release_info.get('asset_size'),
            ):
                return False
            if not self._verify_release_archive(temp_zip, release_info):
                return False

            self._log("正在解压 Autovisor...")
            with zipfile.ZipFile(temp_zip, 'r') as zip_ref:
                self._safe_extract_zip(zip_ref, temp_extract)

            source_dir = self._find_autovisor_source_dir(temp_extract)
            if not source_dir or not os.path.isdir(source_dir):
                raise RuntimeError("未在压缩包中找到可用的 Autovisor 目录")

            if os.path.exists(self.autovisor_path):
                if os.path.exists(backup_dir):
                    shutil.rmtree(backup_dir)
                os.replace(self.autovisor_path, backup_dir)
                moved_old = True

            os.makedirs(self.autovisor_path, exist_ok=True)
            for item in os.listdir(source_dir):
                src = os.path.join(source_dir, item)
                dst = os.path.join(self.autovisor_path, item)
                if os.path.isdir(src):
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    shutil.copy2(src, dst)

            for relative_path in self.AUTOVISOR_PRESERVE_FILES:
                self._restore_path(
                    os.path.join(preserve_dir, relative_path),
                    os.path.join(self.autovisor_path, relative_path),
                )
            for relative_path in self.AUTOVISOR_PRESERVE_DIRS:
                self._restore_path(
                    os.path.join(preserve_dir, relative_path),
                    os.path.join(self.autovisor_path, relative_path),
                )

            self.local_versions['autovisor'] = version
            self.local_versions['last_check'] = datetime.now().isoformat()
            self._save_local_versions()

            if moved_old and os.path.exists(backup_dir):
                shutil.rmtree(backup_dir)

            self._log(f"Autovisor {version} 安装完成！")
            return True

        except Exception as e:
            self._log(f"Autovisor 安装失败: {e}")
            if moved_old and os.path.exists(backup_dir):
                try:
                    if os.path.exists(self.autovisor_path):
                        shutil.rmtree(self.autovisor_path)
                    os.replace(backup_dir, self.autovisor_path)
                    self._log("已回滚到旧版 Autovisor")
                except Exception as rollback_error:
                    self._log(f"回滚 Autovisor 失败: {rollback_error}")
            return False
        finally:
            for path in (temp_zip, temp_extract, preserve_dir):
                if os.path.exists(path):
                    try:
                        if os.path.isdir(path):
                            shutil.rmtree(path)
                        else:
                            os.remove(path)
                    except:
                        pass

    # ------------------------------------------------------------------ #
    # ZHS（智慧树新版核心）：源码归档更新
    #
    # 与 Yatori/Autovisor 不同，zhs 上游只发布 tag 与源码归档，GitHub 不为
    # 源码归档提供发布方 SHA-256 摘要，因此这里无法沿用 _can_download_release
    # 的“必须有摘要”策略。ZHS 的更新改为：
    #   1) 只从 GitHub 官方 tag 归档地址下载（必要时可走已配置的加速前缀）；
    #   2) 下载后计算 SHA-256 并写入 zhs/UPSTREAM.json，便于事后比对；
    #   3) 安装前完整备份 zhs/，同步或重装失败自动回滚；
    #   4) 安装后重装 editable 包并跑 zhs 冒烟命令。
    # 完整说明见 docs/更新指南.md。
    # ------------------------------------------------------------------ #
    def _zhs_vendor_module(self):
        """延迟导入 src/zhs_vendor.py，兼容以顶层模块方式运行的维护脚本。"""
        try:
            from . import zhs_vendor
        except ImportError:  # pragma: no cover - direct maintenance execution
            import zhs_vendor  # type: ignore
        return zhs_vendor

    def get_zhs_path(self):
        return os.path.join(self.base_dir, "zhs")

    def check_zhs_installed(self):
        """zhs/ 存在 pyproject.toml 与 src/zhs 时视为已安装。"""
        zhs_path = self.get_zhs_path()
        return (
            os.path.isfile(os.path.join(zhs_path, "pyproject.toml"))
            and os.path.isdir(os.path.join(zhs_path, "src", "zhs"))
        )

    def get_zhs_local_version_info(self):
        """返回本地 zhs 版本（优先 UPSTREAM.json，其次 pyproject.toml）。"""
        vendor = self._zhs_vendor_module()
        zhs_path = self.get_zhs_path()
        version = ""
        try:
            version = vendor.read_local_version(Path(zhs_path))
        except Exception as exc:
            self._log(f"读取本地 ZHS 版本失败: {exc}")
        return {
            "version": version,
            "display": version or "未记录",
            "path": zhs_path,
        }

    @staticmethod
    def _normalize_zhs_version(value):
        return str(value or "").strip().lstrip("vV") or ""

    def _collect_zhs_release_candidates(self):
        """合并 tags 与 releases，返回 {归一化版本: 候选信息}。"""
        candidates = {}
        errors = []

        def absorb(items, kind):
            if isinstance(items, dict):
                items = [items]
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                tag = str(item.get("tag_name") or item.get("name") or "").strip()
                version = self._normalize_zhs_version(tag)
                if not version or self._parse_yatori_version(version) is None:
                    continue
                entry = candidates.setdefault(
                    version,
                    {
                        "tag": tag,
                        "version": version,
                        "body": "",
                        "published_at": None,
                        "commit": "",
                    },
                )
                entry["tag"] = tag or entry["tag"]
                if kind == "release":
                    body = str(item.get("body") or "").strip()
                    if body:
                        entry["body"] = body
                    published = item.get("published_at") or item.get("created_at")
                    if published:
                        entry["published_at"] = published
                else:
                    commit = (item.get("commit") or {}).get("sha")
                    if commit:
                        entry["commit"] = commit

        try:
            absorb(self._fetch_github_api_json(self.ZHS_TAGS_API_URL), "tag")
        except Exception as exc:
            errors.append(exc)
        try:
            absorb(self._fetch_github_api_json(self.ZHS_RELEASES_API_URL), "release")
        except Exception as exc:
            errors.append(exc)

        if not candidates and errors:
            raise errors[-1]
        return candidates

    def get_zhs_latest_release(self):
        """获取 zhs 最新版本信息（tag 归档，无发布方摘要）。"""
        try:
            self._log("正在检查 ZHS 最新版本...")
            try:
                candidates = self._collect_zhs_release_candidates()
            except Exception as exc:
                self._log(f"[提示] ZHS API 查询失败（{exc}），尝试通过 GitHub 页面回退...")
                return self._get_zhs_latest_fallback()

            if not candidates:
                self._log("[提示] 未从 GitHub 获取到 ZHS 版本标签，尝试页面回退...")
                return self._get_zhs_latest_fallback()

            best_version = None
            for version in candidates:
                if best_version is None:
                    best_version = version
                    continue
                comparison = self._compare_yatori_versions(version, best_version)
                if comparison is not None and comparison > 0:
                    best_version = version
            info = candidates[best_version]
            tag = info["tag"]
            self._log(f"ZHS 最新版本: {tag}")
            return {
                "version": tag,
                "compare_version": best_version,
                "tag": tag,
                "download_url": self.ZHS_ARCHIVE_URL_TEMPLATE.format(
                    repo=self.ZHS_REPO, tag=tag
                ),
                "digest": None,
                "asset_size": None,
                "verification_source": "tag-archive",
                "published_at": info.get("published_at"),
                "body": info.get("body") or "",
                "commit": info.get("commit") or "",
                "source": "github-api",
            }
        except Exception as exc:
            self._log(f"[错误] 获取 ZHS 版本信息失败: {type(exc).__name__}: {exc}")
            return None

    def _get_zhs_latest_fallback(self):
        """通过 releases/latest 页面探测 tag，再拼出源码归档地址。"""
        last_error = None
        for source_name, try_url in self._prefer_known_proxies(
            self._build_github_candidate_urls(self.ZHS_RELEASES_PAGE)
        ):
            try:
                self._log(f"探测 ZHS 版本 ({source_name})")
                request = urllib.request.Request(
                    try_url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    },
                    method="HEAD",
                )
                with urllib.request.urlopen(
                    request, timeout=self.GITHUB_PAGE_TIMEOUT, context=self.ssl_context
                ) as response:
                    final_url = response.geturl()
                if "/tag/" not in final_url:
                    continue
                tag = final_url.split("/tag/")[-1].split("?")[0].strip("/")
                if not tag:
                    continue
                self._log(f"获取到 ZHS 最新版本: {tag}（通过页面探测）")
                return {
                    "version": tag,
                    "compare_version": self._normalize_zhs_version(tag),
                    "tag": tag,
                    "download_url": self.ZHS_ARCHIVE_URL_TEMPLATE.format(
                        repo=self.ZHS_REPO, tag=tag
                    ),
                    "digest": None,
                    "asset_size": None,
                    "verification_source": "tag-archive",
                    "published_at": None,
                    "body": "",
                    "commit": "",
                    "source": "tag-page",
                }
            except Exception as exc:
                last_error = exc
                continue

        if last_error:
            self._log(f"ZHS 版本探测失败: {last_error}")
        return None

    def check_zhs_update(self):
        """检查 ZHS 更新（源码归档按 tag 版本比较）。"""
        release_info = self.get_zhs_latest_release()
        if not release_info:
            return None

        latest_version = release_info.get("compare_version") or self._normalize_zhs_version(
            release_info.get("version")
        )
        installed = self.check_zhs_installed()
        local_info = self.get_zhs_local_version_info()
        local_version = self._normalize_zhs_version(local_info.get("version"))

        if not installed:
            return {"has_update": True, "installed": False, "info": release_info}

        if not local_version:
            self._log("已检测到本地 zhs 副本但未记录版本，按“可更新”处理。")
            return {
                "has_update": True,
                "installed": True,
                "version": local_info.get("display", "未记录"),
                "info": release_info,
            }

        comparison = self._compare_yatori_versions(latest_version, local_version)
        if comparison is None:
            has_update = latest_version != local_version
        else:
            has_update = comparison > 0

        if has_update:
            return {
                "has_update": True,
                "installed": True,
                "version": local_info.get("display", local_version),
                "info": release_info,
            }

        local_newer = comparison is not None and comparison < 0
        if local_newer:
            self._log(
                f"本地 ZHS 版本 {local_version} 高于远端 {latest_version}，跳过降级"
            )
        return {
            "has_update": False,
            "installed": True,
            "version": local_info.get("display", local_version),
            "info": release_info,
            "local_newer": local_newer,
        }

    @staticmethod
    def _sha256_of_file(path):
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _find_zhs_source_dir(self, extract_dir):
        """在解压目录中定位含 pyproject.toml 与 src/zhs 的源码根目录。"""
        for current_root, _dirs, files in os.walk(extract_dir):
            if "pyproject.toml" in files and os.path.isdir(
                os.path.join(current_root, "src", "zhs")
            ):
                return current_root
        return None

    def install_zhs(self, release_info, progress_callback=None):
        """安装/升级内置 zhs 源码副本，失败自动回滚。"""
        version = str(release_info.get("version") or "")
        tag = str(release_info.get("tag") or version or "latest")
        download_url = release_info.get("download_url")
        if not download_url:
            self._log("[错误] ZHS 更新缺少下载地址")
            return False

        vendor = self._zhs_vendor_module()
        zhs_path = self.get_zhs_path()
        safe_tag = self._safe_name(tag)
        timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
        work_dir = tempfile.mkdtemp(prefix="zhs-update-", dir=self.base_dir)
        temp_zip = os.path.join(work_dir, f"zhs-{safe_tag}.zip")
        extract_dir = os.path.join(work_dir, "extract")
        backup_dir = os.path.join(self.base_dir, f"zhs-backup-{timestamp}")
        backed_up = False
        metadata_snapshot = None
        old_versions = dict(self.local_versions)

        try:
            self._log(f"正在安装 ZHS {tag}...")
            self._log(f"[提示] {self.ZHS_SOURCE_ARCHIVE_NOTICE}")
            if not self.download_file(
                download_url,
                temp_zip,
                progress_callback,
                expected_size=release_info.get("asset_size"),
            ):
                return False

            archive_digest = self._sha256_of_file(temp_zip)
            self._log(f"ZHS 源码归档 SHA-256: {archive_digest}")

            self._log("正在解压 ZHS 源码归档...")
            with zipfile.ZipFile(temp_zip, "r") as zip_ref:
                self._safe_extract_zip(zip_ref, extract_dir)
            source_dir = self._find_zhs_source_dir(extract_dir)
            if not source_dir:
                raise RuntimeError("未在压缩包中找到 zhs 源码目录（缺少 src/zhs）")

            if not self.check_zhs_installed():
                raise RuntimeError("内置 zhs 副本不完整，无法执行就地升级")

            self._log("正在备份现有 zhs 核心...")
            if os.path.exists(backup_dir):
                shutil.rmtree(backup_dir)
            shutil.copytree(zhs_path, backup_dir)
            backed_up = True
            metadata_snapshot = capture_file_state([
                Path(self.base_dir) / "requirements-zhs.txt",
                Path(self.version_file),
            ])

            git_rev = f"tag:{tag}"
            if release_info.get("commit"):
                git_rev = f"{git_rev}@{str(release_info['commit'])[:7]}"
            vendor.sync_from_source(
                Path(source_dir),
                Path(zhs_path),
                force=True,
                git_rev=git_rev,
                source_url=download_url,
                archive_sha256=archive_digest,
                record_source_path=False,
                log=self._log,
            )

            venv_python = vendor.find_venv_python(Path(self.base_dir))
            if venv_python is None:
                self._log(
                    "[提示] 未找到 .runtime/venv-zhs，跳过重装与冒烟检查；"
                    "下次启动 bootstrap 时会自动准备 ZHS 环境。"
                )
            else:
                self._log("正在重装 zhs 包...")
                ok, message = vendor.reinstall_editable(
                    Path(self.base_dir), venv_python=venv_python, log=self._log
                )
                if not ok:
                    raise RuntimeError(message)
                self._log("正在同步 ZHS 运行依赖（requirements-zhs.txt）...")
                ok, message = vendor.ensure_requirements(
                    Path(self.base_dir), venv_python=venv_python, log=self._log
                )
                if not ok:
                    raise RuntimeError(message)
                self._log("正在检查新版 zhs 是否可以启动...")
                ok, message = vendor.smoke_check(
                    Path(self.base_dir), venv_python=venv_python, log=self._log
                )
                if not ok:
                    raise RuntimeError(message)

            self.local_versions["zhs"] = tag
            self.local_versions["last_check"] = datetime.now().isoformat()
            if not self._save_local_versions():
                raise RuntimeError("无法保存 ZHS 新版本记录")

            if os.path.exists(backup_dir):
                shutil.rmtree(backup_dir, ignore_errors=True)
            self._log(f"ZHS {tag} 更新完成！")
            return True

        except Exception as exc:
            self._log(f"ZHS 更新失败: {exc}")
            self.local_versions = old_versions
            if backed_up and os.path.exists(backup_dir):
                try:
                    if os.path.exists(zhs_path):
                        shutil.rmtree(zhs_path)
                    os.replace(backup_dir, zhs_path)
                    self._log("已回滚到旧版 zhs")
                except Exception as rollback_error:
                    self._log(f"回滚 zhs 失败: {rollback_error}")
            if metadata_snapshot is not None:
                try:
                    restore_file_state(metadata_snapshot)
                    self._log("已恢复 ZHS 依赖清单与版本记录；pip 已安装的依赖不自动降级")
                except Exception as rollback_error:
                    self._log(f"恢复 ZHS 依赖清单/版本记录失败: {rollback_error}")
            return False
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def check_yatori_update(self):
        """检查 Yatori 更新"""
        release_info = self.get_yatori_latest_release()
        if not release_info:
            return None
        
        latest_version = release_info['version']
        local_version = self.local_versions.get('yatori')
        installed = self.check_yatori_installed()

        if not installed:
            return {'has_update': True, 'installed': False, 'info': release_info}

        if local_version is None:
            local_version = self.YATORI_FALLBACK_LOCAL_VERSION
            self._log(
                "已检测到本地 Yatori 文件但暂无版本记录，"
                f"将按内置版本 {local_version} 比较"
            )

        comparison = self._compare_yatori_versions(
            latest_version,
            local_version,
        )
        if comparison is None:
            has_update = str(latest_version).strip() != str(local_version).strip()
        else:
            has_update = comparison > 0

        if has_update:
            return {
                'has_update': True,
                'installed': True,
                'version': local_version,
                'info': release_info,
            }

        local_newer = comparison is not None and comparison < 0
        if local_newer:
            self._log(
                f"本地 Yatori 版本 {local_version} 高于远端 {latest_version}，"
                "跳过降级"
            )
        
        return {
            'has_update': False,
            'installed': True,
            'version': local_version,
            'info': release_info,
            'local_newer': local_newer,
        }

    def check_autovisor_update(self):
        """检查 Autovisor 更新"""
        release_info = self.get_autovisor_latest_release()
        if not release_info:
            return None

        latest_version = release_info['version']
        installed = self.check_autovisor_installed()
        local_info = self.get_autovisor_local_version_info()
        local_version = local_info.get('compare')

        if not installed:
            return {'has_update': True, 'installed': False, 'info': release_info}

        if latest_version != local_version:
            return {
                'has_update': True,
                'installed': True,
                'version': local_info.get('display', local_version),
                'info': release_info,
            }

        return {
            'has_update': False,
            'installed': True,
            'version': local_info.get('display', local_version),
            'info': release_info,
        }
    
    def auto_check_and_prompt(self, callback=None):
        """自动检查更新并提示"""
        def check_thread():
            result = self.check_yatori_update()
            if callback:
                callback(result)
        
        thread = threading.Thread(target=check_thread, daemon=True)
        thread.start()
        return thread


if __name__ == "__main__":
    manager = CoreManager(os.path.dirname(os.path.abspath(__file__)))
    print("=== 核心管理器测试 (代理增强版) ===")
    print(f"Yatori 状态: {'已安装' if manager.check_yatori_installed() else '未安装'}")
    
    # 测试获取版本
    rel = manager.get_yatori_latest_release()
    if rel:
        print(f"检测到最新版本: {rel['version']}")
        print(f"下载链接: {rel['download_url']}")
