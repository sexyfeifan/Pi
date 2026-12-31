"""Shared, bounded downloader transport. No retries, redirects or URL logging."""

import base64
import ipaddress
import json
import math
import os
import re
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlsplit

import httpx


class AdapterError(RuntimeError):
    """Safe message for the UI. Never include a request, its URL or remote text."""


class Rejected(AdapterError):
    """The create operation was not sent, or was explicitly refused."""


class Uncertain(AdapterError):
    """The create operation may have succeeded. Do not retry or fail over."""


class Conflict(AdapterError):
    """An existing download must not be adopted or resubmitted."""


def check(condition, message="下载器返回的数据不完整或有歧义"):
    if not condition:
        raise AdapterError(message)


def path_of(raw, *, absolute=True):
    check(
        isinstance(raw, str)
        and 0 < len(raw) <= 4096
        and not re.search(r"[\x00-\x1f\x7f\\]", raw)
        and not any(part in (".", "..") for part in raw.split("/")),
        "下载器返回的路径无效",
    )
    path = PurePosixPath(raw)
    check(
        path.parts
        and path.is_absolute() == absolute
        and path.anchor != "//"
        and path != PurePosixPath("/"),
        "下载器返回的路径无效",
    )
    return path


def below(path, root):
    check(path != root and path.is_relative_to(root), "文件不在本任务的下载目录内")
    return path


def number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        result = float(value)
    except (OverflowError, ValueError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def counter(value):
    """Keep explicit zeroes and integer precision. Missing or invalid is not zero."""
    if (
        isinstance(value, str)
        and re.fullmatch(r"[0-9]{1,19}", value)
        or isinstance(value, float)
        and value.is_integer()
    ):
        value = int(value)
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    return None


def mapping(value):
    return value if isinstance(value, dict) else {}


def magnet_ids(magnet):
    """Canonical info hashes, including v1 base32 and hybrid magnets."""
    if not (
        isinstance(magnet, str)
        and len(magnet) <= 16384
        and magnet[:8].lower() == "magnet:?"
        and not re.search(r"[\x00-\x1f\x7f]", magnet)
    ):
        return set()
    ids = {}
    for value in parse_qs(urlsplit(magnet).query).get("xt", ()):
        value = value.lower()
        if re.fullmatch(r"urn:btih:[a-f0-9]{40}", value):
            digest = value[9:]
        elif re.fullmatch(r"urn:btih:[a-z2-7]{32}", value):
            digest = base64.b32decode(value[9:].upper()).hex()
        elif re.fullmatch(r"urn:btmh:1220[a-f0-9]{64}", value):
            digest = value[13:]
        else:
            return set()
        if ids.setdefault(len(digest), digest) != digest:
            return set()
    return set(ids.values())


def token_file(kind, *, optional=False):
    filename = os.getenv(kind.upper() + "_TOKEN_FILE")
    if not filename and optional:
        return ""
    check(filename, "尚未配置下载器授权文件")
    try:
        with Path(filename).open("rb") as stream:
            data = stream.read(8194)
        token = data.decode("utf-8").strip()
    except (OSError, UnicodeError, ValueError):
        raise AdapterError("下载器授权文件不可用") from None
    check(
        0 < len(token) <= 8192
        and len(data) < 8194
        and not re.search(r"[\x00-\x1f\x7f]", token),
        "下载器授权文件无效",
    )
    return token


def _origin(raw):
    url = urlsplit(raw)
    host = url.hostname or ""
    check(
        url.scheme in {"http", "https"}
        and host
        and url.username is None
        and not url.query
        and not url.fragment
        and url.path in ("", "/")
        and url.port != 0
        and "\\" not in raw,
        "下载器管理地址无效",
    )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Docker service names or private DNS supplied by the operator.
        check(
            re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,252}", host)
            and not host.replace(".", "").isdigit(),
            "下载器主机名无效",
        )
    else:
        check(
            ip.is_private
            and not ip.is_unspecified
            and not ip.is_link_local
            and not ip.is_multicast,
            "下载器需要使用内网地址",
        )
    return raw.rstrip("/")


class Downloader:
    """Use the low-level transport so that task IDs and folder IDs are not logged."""

    def __init__(self, kind, transport):
        self.kind = kind
        self.transport = transport
        self.root = path_of(os.getenv(kind.upper() + "_DIR"))
        self.base = _origin(os.getenv(kind.upper() + "_URL", ""))
        self.sent = False

    async def request(
        self,
        method,
        endpoint,
        *,
        headers,
        params=None,
        body=None,
        html=False,
        missing_ok=False,
        create=False,
    ):
        request = httpx.Request(
            method,
            self.base + endpoint,
            params=params,
            json=body,
            headers={"Accept": "text/html" if html else "application/json", **headers},
            extensions={"timeout": httpx.Timeout(18, connect=4).as_dict()},
        )
        if create:
            self.sent = True
        try:
            response = await self.transport.handle_async_request(request)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            if create:
                raise Rejected("连接下载器失败，尚未发出任务") from None
            raise AdapterError("无法连接下载器管理接口") from None
        try:
            code = response.status_code
            if code == 404 and missing_ok:
                return None
            if create and code == 409:
                raise Conflict("下载器已存在相同或冲突的任务")
            if create and code in (401, 403, 404, 405, 413, 415, 429):
                raise Rejected(f"下载器明确拒绝投递（HTTP {code}）")
            # Docker Thunder wraps a missing task's JSON 404 in HTTP 402.
            # Authentication and all other 402 failures must still fail closed.
            missing_detail = (
                code == 402
                and missing_ok
                and self.kind == "thunder"
                and method == "GET"
                and re.fullmatch(r"/drive/v1/tasks/[^/]+", endpoint)
            )
            check(response.is_success or missing_detail, f"下载器管理接口返回 HTTP {code}")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                check(len(raw) <= 8 * 1024 * 1024, "下载器响应过大")
        finally:
            await response.aclose()
        if html:
            return raw.decode("utf-8", errors="replace")
        try:
            result = json.loads(raw)
        except (ValueError, RecursionError):
            raise AdapterError("下载器未返回有效的 JSON") from None
        if missing_detail:
            check(
                isinstance(result, dict)
                and type(result.get("HttpStatus")) is int
                and result["HttpStatus"] == 404
                and type(result.get("error_code")) is int
                and result["error_code"] == 5
                and result.get("error") == "task_not_found"
                and result.get("task") is None
                and "id" not in result,
                "下载器管理接口返回 HTTP 402",
            )
            return None
        return result

    def report(
        self,
        status,
        progress=None,
        files=(),
        *,
        speed=None,
        downloaded=None,
        total=None,
        seeds=None,
        peers=None,
        message=None,
    ):
        relative = [
            str(below(path, self.root).relative_to(self.root)) for path in files
        ]
        check(len(relative) == len(set(relative)), "文件清单中存在重复的路径")
        if status == "complete":
            check(relative, "下载已完成，尚未能核实文件清单")
            progress = 100
        return {
            "status": status,
            "progress": min(progress, 100) if progress is not None else None,
            "files": sorted(relative),
            "speed": counter(int(speed)) if speed is not None else None,
            "downloaded": counter(downloaded),
            "total": counter(total),
            "seeds": counter(seeds),
            "peers": counter(peers),
            "message": message,
        }
