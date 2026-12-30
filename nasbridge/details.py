"""Public film metadata. Match by Douban ID, then by its explicit IMDb ID."""

import asyncio
import hashlib
import html
import json
import os
import re
import time
import unicodedata
from collections import OrderedDict, deque

import httpx

from . import wall_catalog

_DOUBAN = "https://m.douban.com/rexxar/api/v2"
_DESC = "https://www.douban.com/doubanapp//h5/movie/{}/desc"
_CINEMETA = "https://v3-cinemeta.strem.io/meta"
_FIND = "https://api.themoviedb.org/3/find"
_NUMBER = re.compile(r"[1-9][0-9]{0,11}")
_IMDB = re.compile(r"tt[0-9]{7,12}")
_LIMIT = 2 * 1024 * 1024


class NoMatch(Exception):
    """No single film matches the requested identity."""


class Busy(Exception):
    """Limit the number of distinct public lookups."""


def _text(value, length=200):
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split())
    if re.search(
        r"(?i)[<>\x00-\x1f\x7f\ud800-\udfff\u202a-\u202e\u2066-\u2069]|"
        r"https?:|magnet\s*:|(?:cookie|authorization|password|token|secret)\s*[:=]",
        value,
    ):
        return ""
    return value[:length]


def _name(title):
    return "".join(unicodedata.normalize("NFKC", title).casefold().split())


def _year(value):
    if re.fullmatch(r"[0-9]{4}", str(value)) and 1888 <= int(value) <= 2100:
        return int(value)
    return None


def query(params):
    data = dict(params)
    if len(params) != len(data) or data.keys() - {"id", "title", "kind", "year"}:
        raise ValueError
    no, title, kind, year = (data.get(k) for k in ("id", "title", "kind", "year"))
    if (
        ("id" in data and not _NUMBER.fullmatch(no))
        or (
            "title" in data
            and (not _text(title) or len(title) > 200 or title != _text(title))
        )
        or ("kind" in data and kind not in ("movie", "tv"))
        or ("year" in data and _year(year) is None)
        or (not no and not (title and kind))
    ):
        raise ValueError
    return no, title, kind, _year(year)


def _names(items, *, people=False):
    if not isinstance(items, list):
        return []
    names = []
    for item in items[:24]:
        if people:
            item = item.get("name") if isinstance(item, dict) else None
        label = _text(item, 64)
        if label and label not in names:
            names.append(label)
    return names[:12]


def _rating(info, source, value, votes, via):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]+)?", value):
        value = float(value)
    if type(value) not in (float, int) or not 0 < value <= 10 or votes == 0:
        return
    if type(votes) is not int or not 0 < votes <= 10**10:
        votes = None
    info["ratings"].append(
        {"source": source, "value": round(value, 1), "votes": votes, "via": via}
    )


def _link(info, source, url):
    info["links"].append({"source": source, "url": url})


def _matches(row, title, year):
    return (not title or _name(_text(row.get("title"))) == _name(title)) and (
        not year or _year(row.get("year")) == year
    )


def _unique(rows, title, kind, year):
    ids = {
        str(row.get("id"))
        for row in rows
        if isinstance(row, dict)
        and row.get("kind") == kind
        and _NUMBER.fullmatch(str(row.get("id")))
        and _matches(row, title, year)
    }
    if len(ids) > 1:
        raise NoMatch
    return next(iter(ids), None)


def _subject(row, no, title, kind, year, *, cached=False):
    medium = row.get("kind" if cached else "type")
    name = _text(row.get("title"))
    if (
        str(row.get("id")) != no
        or medium not in ("movie", "tv")
        or (kind and kind != medium)
        or not name
        or not _matches(row, title, year)
    ):
        raise NoMatch
    pic = row.get("pic")
    poster = (
        row.get("poster")
        if cached
        else pic.get("large")
        if isinstance(pic, dict)
        else None
    )
    if not isinstance(poster, str) or not wall_catalog.DOUBAN_IMAGE.fullmatch(poster):
        poster = None
    info = {
        "id": no,
        "title": name,
        "original_title": _text(row.get("original_title")),
        "kind": medium,
        "year": _year(row.get("year")),
        "poster": poster,
        "genres": _names(row.get("genres")),
        "regions": _names(row.get("regions" if cached else "countries")),
        "overview": _text(row.get("intro"), 1600),
        "directors": _names(row.get("directors"), people=True),
        "cast": _names(row.get("actors"), people=True),
        "ratings": [],
        "links": [],
    }
    _link(info, "豆瓣", f"https://movie.douban.com/subject/{no}/")
    rating = row.get("rating")
    if cached:
        _rating(info, "豆瓣", rating, None, "豆瓣快照")
    elif isinstance(rating, dict) and rating.get("max") == 10:
        _rating(info, "豆瓣", rating.get("value"), rating.get("count"), "豆瓣")
    return info


def _imdb_id(doc, title):
    head = re.search(r"<title>\s*([^<>]+?)\s*</title>", doc, re.IGNORECASE)
    if not head or _name(html.unescape(head[1])) != _name(title):
        return None
    values = re.findall(
        r"<td>\s*IMDb\s*</td>\s*<td>\s*(tt[0-9]+)\s*</td>", doc, re.IGNORECASE
    )
    return values[0] if len(values) == 1 and _IMDB.fullmatch(values[0]) else None


async def _read(
    transport, url, *, params=None, token=None, document=False, tv_url=None
):
    # Callers construct every URL from constants and validated identifiers.
    # No cookie jar, proxy discovery, automatic redirects, or HTTP request logs.
    headers = {
        "Accept-Encoding": "identity",
        "Accept": "text/html" if document else "application/json",
    }
    if url.startswith((_DOUBAN + "/", "https://www.douban.com/")):
        headers.update(wall_catalog.HEADER)
    if token:
        if not url.startswith(_FIND + "/"):
            raise ValueError
        headers["Authorization"] = "Bearer " + token
    request = httpx.Request(
        "GET",
        url,
        params=params,
        headers=headers,
        extensions={"timeout": httpx.Timeout(5, connect=3).as_dict()},
    )
    response = await transport.handle_async_request(request)
    try:
        # Douban signals the correct kind for a bare TV subject ID via 301.
        # The only alternative is the preconstructed same-ID TV endpoint.
        if (
            tv_url
            and response.status_code == 301
            and response.headers.get("location") == tv_url
        ):
            return None
        if response.status_code == 404:
            raise NoMatch
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise ValueError
        buf = bytearray()
        async for block in response.aiter_bytes(65536):
            buf.extend(block)
            if len(buf) > _LIMIT:
                raise ValueError
    finally:
        await response.aclose()
    if document:
        return buf.decode("utf-8")
    result = json.loads(buf)
    if not isinstance(result, dict) or result.get("code") or result.get("banned"):
        raise ValueError
    return result


async def _search(transport, title, kind, year):
    result = await _read(
        transport, _DOUBAN + "/search/subjects", params={"type": "movie", "q": title}
    )
    subjects = result.get("subjects")
    if not isinstance(subjects, dict) or not isinstance(subjects.get("items"), list):
        raise TypeError
    rows = []
    for item in subjects["items"][:50]:
        if not isinstance(item, dict) or not isinstance(item.get("target"), dict):
            continue
        target = item["target"]
        if str(item.get("target_id", target.get("id"))) == str(target.get("id")):
            rows.append({**target, "kind": item.get("target_type")})
    no = _unique(rows, title, kind, year)
    if not no:
        raise NoMatch
    return no


async def _other_ratings(transport, info):
    doc = await _read(transport, _DESC.format(info["id"]), document=True)
    imdb = _imdb_id(doc, info["title"])
    if not imdb:
        return
    _link(info, "IMDb", f"https://www.imdb.com/title/{imdb}/")
    kind = info["kind"]
    medium = "series" if kind == "tv" else "movie"
    token = os.getenv("TMDB_READ_TOKEN", "").strip()
    calls = [_read(transport, f"{_CINEMETA}/{medium}/{imdb}.json")]
    if token:
        calls.append(
            _read(
                transport,
                f"{_FIND}/{imdb}",
                token=token,
                params={"external_source": "imdb_id"},
            )
        )
    results = await asyncio.gather(*calls, return_exceptions=True)
    payload = results[0]
    meta = payload.get("meta") if isinstance(payload, dict) else None
    tmdb = None
    if (
        isinstance(meta, dict)
        and meta.get("id") == imdb == meta.get("imdb_id")
        and meta.get("type") == medium
        and (not info["year"] or _year(str(meta.get("year"))[:4]) == info["year"])
    ):
        _rating(info, "IMDb", meta.get("imdbRating"), None, "Cinemeta")
        candidate = str(meta.get("moviedb_id"))
        if _NUMBER.fullmatch(candidate):
            tmdb = candidate
    if len(results) > 1 and isinstance(results[1], dict):
        matches = results[1].get(kind + "_results")
        if (
            isinstance(matches, list)
            and len(matches) == 1
            and isinstance(matches[0], dict)
        ):
            row = matches[0]
            candidate = str(row.get("id"))
            date = row.get("release_date" if kind == "movie" else "first_air_date")
            if (
                _NUMBER.fullmatch(candidate)
                and row.get("media_type", kind) == kind
                and (not info["year"] or _year(str(date)[:4]) == info["year"])
                and (not tmdb or tmdb == candidate)
            ):
                tmdb = candidate
                _rating(
                    info, "TMDB", row.get("vote_average"), row.get("vote_count"), "TMDB"
                )
            elif tmdb != candidate:
                tmdb = None
    if tmdb:
        _link(info, "TMDB", f"https://www.themoviedb.org/{kind}/{tmdb}")


async def lookup(transport, key, catalog):
    no, title, kind, year = key
    if not no:
        no = _unique(catalog.values(), title, kind, year)
        if not no:
            no = await _search(transport, title, kind, year)
    known = catalog.get(no)
    if not kind and known:
        kind = known.get("kind")
    tv = f"{_DOUBAN}/tv/{no}"
    movie = f"{_DOUBAN}/movie/{no}"
    try:
        if kind == "tv":
            row = await _read(transport, tv)
        else:
            row = await _read(transport, movie, tv_url=tv if not kind else None)
            if row is None:
                row = await _read(transport, tv)
        info = _subject(row, no, title, kind, year)
    except NoMatch:
        raise
    except (httpx.HTTPError, ValueError, RecursionError):
        if not known:
            raise
        return _subject(known, no, title, kind, year, cached=True)
    try:
        async with asyncio.timeout(7):
            await _other_ratings(transport, info)
    except (NoMatch, TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        pass
    return info


class Details:
    def __init__(self, personal):
        self.personal = personal
        self.cache = OrderedDict()
        self.pending = {}
        self.requests = deque()

    async def close(self):
        pending = list(self.pending.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def _resolve(self, key):
        try:
            async with (
                asyncio.timeout(16),
                httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport,
            ):
                info = await lookup(transport, key, self.personal.catalog)
            ttl = 3600 if len(info["ratings"]) > 1 else 300
        except NoMatch:
            info, ttl = None, 60
        except Exception:  # noqa: BLE001 - never expose upstream URLs or credentials
            info, ttl = False, 15
        finally:
            self.pending.pop(key, None)
        self.cache[key] = time.monotonic() + ttl, info
        while len(self.cache) > 192:
            self.cache.popitem(last=False)
        return info

    async def get(self, key):
        now = time.monotonic()
        expires, info = self.cache.get(key, (0, None))
        if expires > now:
            self.cache.move_to_end(key)
        else:
            if key not in self.pending:
                while self.requests and self.requests[0] <= now - 60:
                    self.requests.popleft()
                if len(self.requests) >= 30 or len(self.pending) >= 5:
                    raise Busy
                self.requests.append(now)
                self.pending[key] = asyncio.create_task(self._resolve(key))
            info = await asyncio.shield(self.pending[key])
        if info is None:
            raise NoMatch
        if info is False:
            raise ValueError
        poster = info["poster"]
        if poster:
            key = hashlib.sha256(poster.encode()).hexdigest()[:32]
            urls = self.personal.boards.urls
            urls[key] = poster
            urls.move_to_end(key)
            while len(urls) > 4096:
                urls.popitem(last=False)
            return {**info, "poster": "/api/yingyu/poster/" + key}
        return info
