"""Public feed adapter for Cue. SPDX-License-Identifier: GPL-3.0-only

The five sibling modules and LICENSE are unmodified copies from sexyfeifan's
映屿 0.2.2 (personal-plugins fcee862, plugins/platform-discovery/platform_discovery).
This adapter deliberately omits the plugin entry point, host and account services.
"""

import asyncio
import os
import re
from urllib.parse import urlsplit

import httpx

from .sources import DiscoverySources

__all__ = ["SUPPORTED", "refresh_feed"]

_PUBLIC = frozenset({"iqiyi", "tencent", "youku", "mango", "bilibili", "netflix"})
_PROVIDERS = frozenset({"disney", "hbo"})
_TMDB_HOST = "api.themoviedb.org"


def _read_token():
    token = os.getenv("TMDB_READ_TOKEN", "").strip()
    return token if re.fullmatch(r"[A-Za-z0-9._~-]{1,8192}", token) else ""


# The scheduler only queues provider refreshes in configured deployments.
SUPPORTED = _PUBLIC | _PROVIDERS if _read_token() else _PUBLIC
_PUBLIC_HOSTS = frozenset({
    "www.iqiyi.com", "pbaccess.video.qq.com", "www.youku.com",
    "dc.bz.mgtv.com", "api.bilibili.com", "www.netflix.com",
})
_IMAGE_DOMAINS = (
    "iqiyipic.com", "qiyipic.com", "qpic.cn", "gtimg.cn", "gtimg.com",
    "ykimg.com", "alicdn.com", "hitv.com", "hdslb.com", "nflximg.net", "nflxso.net",
)


class _PublicTransport(httpx.AsyncHTTPTransport):
    """Only anonymous direct GETs, even when an upstream sets cookies."""

    async def handle_async_request(self, request):
        url = request.url
        if (
            request.method != "GET"
            or url.scheme != "https"
            or url.host not in _PUBLIC_HOSTS
            or url.port not in (None, 443)
            or url.userinfo
        ):
            raise ValueError("榜单来源无效")
        for key in ("authorization", "proxy-authorization", "cookie"):
            request.headers.pop(key, None)
        return await super().handle_async_request(request)


class _ProviderTransport(httpx.AsyncHTTPTransport):
    """Send credentials only on the first-page TMDB provider requests."""

    def __init__(self, token):
        super().__init__(proxy=None, trust_env=False, retries=0)
        self._token = token

    async def handle_async_request(self, request):
        url = request.url
        if (
            request.method != "GET"
            or url.scheme != "https"
            or url.host != _TMDB_HOST
            or url.port not in (None, 443)
            or url.userinfo or url.fragment
            or request.headers.get_list("host") != [_TMDB_HOST]
        ):
            raise ValueError("榜单来源无效")
        path, _, query = url.raw_path.partition(b"?")
        if path in (b"/3/watch/providers/movie", b"/3/watch/providers/tv"):
            valid = query == b"watch_region=US&language=en-US"
        elif path in (b"/3/discover/movie", b"/3/discover/tv"):
            # Only the provider ID depends on a previous response. No arbitrary
            # query keys, encoded extra parameters or forwarded URL fragments.
            valid = re.fullmatch(
                rb"watch_region=US&with_watch_providers=[1-9][0-9]{0,9}"
                rb"&with_watch_monetization_types=flatrate&sort_by=popularity\.desc"
                rb"&language=zh-CN&include_adult=false&page=1", query,
            )
        else:
            valid = False
        if not valid:
            raise ValueError("榜单请求无效")
        for key in ("authorization", "proxy-authorization", "cookie"):
            request.headers.pop(key, None)
        request.headers["Authorization"] = "Bearer " + self._token
        return await super().handle_async_request(request)


def _poster(value):
    # The adapter never downloads artwork. The Cue proxy validates URLs again.
    if (
        not isinstance(value, str)
        or len(value) > 2048
        or re.search(r"[\x00-\x20\x7f\\]", value)
    ):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if host == "image.tmdb.org":
            return value if re.fullmatch(
                r"https://image\.tmdb\.org/t/p/(?:w[0-9]{2,4}|original)/[A-Za-z0-9_-]{1,128}\.(?:jpg|jpeg|png|webp)",
                value,
            ) else None
        if (
            parts.scheme == "https"
            and parts.netloc.lower() == host
            and re.fullmatch(r"[a-z0-9.-]+", host)
            and any(host == d or host.endswith("." + d) for d in _IMAGE_DOMAINS)
            and not parts.path.lower().endswith(".svg")
            and not re.search(r"(?i)(?:^|&)(?:key|token|secret|password|cookie|auth)=", parts.query)
        ):
            return value
    except ValueError:
        pass
    return None


def _rows(items):
    rows = []
    seen = set()
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        media = item.get("media_type")
        if not isinstance(title, str) or media not in ("movie", "tv", "variety"):
            continue
        title = " ".join(title.split())[:200]
        if not title or re.search(r"(?i)magnet:|https?://|[\x00-\x1f\x7f]", title):
            continue
        kind = "movie" if media == "movie" else "tv"
        year = item.get("year")
        if type(year) is not int or not 1888 <= year <= 2100:
            year = None
        key = (title, kind, year)
        if key in seen:
            continue
        seen.add(key)
        # Keep the original rank within each chart. Mango is an editorial list.
        rank = item.get("rank") or (item.get("metadata") or {}).get("selection_order")
        rows.append({
            "title": title,
            "year": year,
            "kind": kind,
            "poster": _poster(item.get("poster_url")),
            "rank": rank if type(rank) is int and 1 <= rank <= 10000 else index,
        })
    return rows


async def refresh_feed(platform_id: str) -> list[dict]:
    """Fetch public first-page cards. An empty list means keep the last snapshot."""
    if not isinstance(platform_id, str) or platform_id not in _PUBLIC | _PROVIDERS:
        return []
    config = {
        "proxy_mode": "direct",
        "enabled_platforms": [platform_id],
        "request_timeout_seconds": 12,
    }
    if platform_id in _PROVIDERS:
        token = _read_token()
        if not token:
            return []
        # Enable DiscoverySources' provider branch without handing it the token.
        config["tmdb_token"] = "transport-managed"
        transport = _ProviderTransport(token)
    else:
        transport = _PublicTransport(proxy=None, trust_env=False, retries=0)
    async with transport:
        sources = DiscoverySources(config, transport=transport)
        try:
            async with asyncio.timeout(40):
                feed = await sources.refresh(platform_id, kind="all", page=1)
                if feed.get("status") != "ready":
                    return []
                items = list(feed.get("items") or [])
                # Netflix has four separate Top 10 lists, 20 cards per page.
                if platform_id == "netflix" and feed.get("has_more"):
                    rest = await sources.feed(platform_id, kind="all", page=2)
                    if rest.get("status") != "ready":
                        return []
                    items.extend(rest.get("items") or [])
                return _rows(items)
        except (TimeoutError, httpx.HTTPError, ValueError):
            return []
        finally:
            await sources.close()
