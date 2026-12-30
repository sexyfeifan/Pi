"""Cue's read-only 映屿 charts. No connection to MovieClaw or its user accounts."""

import asyncio
import hashlib
import json
import os
import re
import stat
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from . import details, wall, wall_catalog
from .yingyu_sources import SUPPORTED, _poster, refresh_feed

PLATFORMS = {
    "iqiyi": "爱奇艺",
    "tencent": "腾讯视频",
    "youku": "优酷",
    "mango": "芒果 TV",
    "bilibili": "哔哩哔哩",
    "netflix": "Netflix",
    "hbo": "HBO Max",
    "disney": "Disney+",
}
SEED = Path(__file__).with_name("yingyu_seed.json")
LATEST = Path(__file__).with_name("yingyu_latest.json")
SNAPSHOT_LIMIT = 2 * 1024 * 1024
IMAGE_LIMIT = 2 * 1024 * 1024
CACHE_LIMIT = 12 * 1024 * 1024
CACHE_DIR = "pi-poster-cache-v1"
DISK_LIMIT = 96 * 1024 * 1024
DISK_TTL = 30 * 86400
MAX_AGE = 90 * 60
NO_STORE = {"Cache-Control": "private, no-store"}


def _read(path, previous=None):
    """Read only a bounded, regular local file. Atomic replacement changes the inode."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
            if (
                previous == stamp
                or not stat.S_ISREG(info.st_mode)
                or not 0 < info.st_size <= SNAPSHOT_LIMIT
            ):
                return previous, {}
            raw = f.read(SNAPSHOT_LIMIT + 1)
            if len(raw) != info.st_size:
                return previous, {}
        data = json.loads(raw)
        return stamp, data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return previous, {}


def _image_url(value):
    if isinstance(value, str) and wall_catalog.DOUBAN_IMAGE.fullmatch(value):
        return value
    url = _poster(value)
    if not url or not url.isascii() or "#" in url:
        return None
    return url


def _cards(items):
    if not isinstance(items, list):
        return []
    cards = []
    for raw in items[:80]:
        if not isinstance(raw, dict) or raw.get("kind") not in ("movie", "tv"):
            continue
        title = raw.get("title")
        if not isinstance(title, str) or len(title) > 300:
            continue
        title = " ".join(title.split())
        if not title or re.search(
            r"(?i)magnet:|https?://|[\x00-\x1f\x7f\ud800-\udfff<>]|"
            r"(?:token|secret|password|cookie|authorization)\s*=|"
            r"^(?:cookie|authorization|password|token|secret)\s*:",
            title,
        ):
            continue
        rank = raw.get("rank")
        year = raw.get("year")
        if isinstance(year, str) and re.fullmatch(r"[0-9]{4}", year):
            year = int(year)
        cards.append(
            {
                "title": title[:200],
                "kind": raw["kind"],
                "year": year if type(year) is int and 1888 <= year <= 2100 else None,
                "rank": rank
                if type(rank) is int and 1 <= rank <= 10000
                else len(cards) + 1,
                "poster": _image_url(raw.get("poster")),
            }
        )
    return cards


def _matches(mime, data):
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    return mime == "image/webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


@contextmanager
def _cache_dir(root, create):
    """Anchor every operation to an open directory, never to a media path."""
    path = Path(root)
    if path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts:
        raise ValueError("invalid cache root")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if os.fstat(fd).st_mode & stat.S_IWOTH:
            raise ValueError("unsafe data directory")
        if create:
            try:
                os.mkdir(CACHE_DIR, mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
        child = os.open(CACHE_DIR, flags, dir_fd=fd)
        os.close(fd)
        fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("unsafe poster directory")
        yield fd
    finally:
        os.close(fd)


def _owned_file(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o077
        and info.st_nlink == 1
        and 0 < info.st_size <= IMAGE_LIMIT
    )


def _disk_image(root, key):
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        return None
    try:
        with _cache_dir(root, False) as folder:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(key + ".poster", flags, dir_fd=folder)
            try:
                info = os.fstat(fd)
                if not _owned_file(info) or not 0 <= time.time() - info.st_mtime < DISK_TTL:
                    return None
                data = os.read(fd, IMAGE_LIMIT + 1)
                if len(data) == info.st_size:
                    for mime in ("image/jpeg", "image/png", "image/webp"):
                        if _matches(mime, data):
                            return mime, data
            finally:
                os.close(fd)
    except (OSError, ValueError, NotImplementedError):
        pass
    return None


def _trim_posters(folder, incoming):
    # Only our flat, private, single-link poster files are eviction candidates.
    now = time.time()
    total = incoming
    files = []
    with os.scandir(folder) as entries:
        for entry in entries:
            if not re.fullmatch(r"[a-f0-9]{32}\.poster", entry.name):
                continue
            info = entry.stat(follow_symlinks=False)
            if _owned_file(info):
                files.append((info.st_mtime, entry.name, info.st_size))
                total += info.st_size
    for stamp, name, size in sorted(files):
        if total <= DISK_LIMIT and now - stamp < DISK_TTL:
            break
        os.unlink(name, dir_fd=folder)
        total -= size


def _save_image(root, key, image):
    if not re.fullmatch(r"[a-f0-9]{32}", key):
        return
    mime, data = image
    if not 0 < len(data) <= min(IMAGE_LIMIT, DISK_LIMIT) or not _matches(mime, data):
        return
    try:
        with _cache_dir(root, True) as folder:
            _trim_posters(folder, len(data))
            name = key + ".poster"
            tmp = "." + os.urandom(16).hex() + ".part"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp, flags, 0o600, dir_fd=folder)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                # Atomic publish without replacing an existing file or link.
                os.link(
                    tmp, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False
                )
            finally:
                os.unlink(tmp, dir_fd=folder)
    except (OSError, ValueError, NotImplementedError):
        pass


async def _fetch_image(url):
    if not url or _image_url(url) != url:
        return None
    headers = {
        "Accept": "image/jpeg,image/png,image/webp",
        "Accept-Encoding": "identity",
    }
    if wall_catalog.DOUBAN_IMAGE.fullmatch(url):
        headers.update(wall_catalog.HEADER)
    async with (
        httpx.AsyncClient(
            timeout=5, trust_env=False, follow_redirects=False, headers=headers
        ) as client,
        client.stream("GET", url) as r,
    ):
        if r.status_code in (502, 503, 504):
            raise httpx.ReadError("temporary poster failure")
        mime = r.headers.get("content-type", "").partition(";")[0].strip().lower()
        if (
            r.status_code != 200
            or mime not in ("image/jpeg", "image/png", "image/webp")
            or r.headers.get("content-encoding", "identity").lower() != "identity"
            or int(r.headers.get("content-length", "0")) > IMAGE_LIMIT
        ):
            return None
        buf = bytearray()
        async for block in r.aiter_bytes(65536):
            if len(buf) + len(block) > IMAGE_LIMIT:
                return None
            buf.extend(block)
        return (mime, bytes(buf)) if _matches(mime, buf) else None


class Boards:
    def __init__(self):
        self.files = {}
        self.data = {}
        self.urls = OrderedDict()
        self.load_lock = asyncio.Lock()
        self.refresh_slots = asyncio.Semaphore(2)
        self.retry_at = {}
        self.refreshes = {}
        self.image_slots = asyncio.Semaphore(4)
        self.fetches = {}
        self.requests = deque()
        self.cache = OrderedDict()
        self.cache_bytes = 0
        self.disk = os.environ.get("CINEBRIDGE_DATA") if os.name == "posix" else None
        self.disk_writer = asyncio.Lock()

    def merge(self, platform, entry):
        if not isinstance(entry, dict):
            return
        updated = entry.get("updated_at")
        if type(updated) not in (int, float) or not 0 < updated <= time.time() + 300:
            return
        if int(updated) <= self.data.get(platform, {}).get("updated_at", 0):
            return
        cards = _cards(entry.get("items"))
        if not cards:
            return
        for card in cards:
            url = card["poster"]
            if url:
                key = hashlib.sha256(url.encode()).hexdigest()[:32]
                self.urls[key] = url
                self.urls.move_to_end(key)
                card["poster"] = "/api/yingyu/poster/" + key
        while len(self.urls) > 4096:
            self.urls.popitem(last=False)
        self.data[platform] = {"updated_at": int(updated), "items": cards}

    async def load(self):
        async with self.load_lock:
            for path in (SEED, LATEST):
                if path == SEED and self.files.get(path):
                    continue
                stamp, data = await asyncio.to_thread(_read, path, self.files.get(path))
                self.files[path] = stamp
                for platform in PLATFORMS:
                    self.merge(platform, data.get(platform))

    async def refresh(self, platform):
        try:
            async with self.refresh_slots:
                if (
                    time.time() - self.data.get(platform, {}).get("updated_at", 0)
                    < MAX_AGE
                ):
                    return
                async with asyncio.timeout(45):
                    items = await refresh_feed(platform)
                self.merge(platform, {"items": items, "updated_at": int(time.time())})
        except Exception:  # noqa: BLE001 - isolate upstream parsers
            # Fail closed. Source diagnostics and URLs stay out of the HTTP response.
            print("映屿榜单更新失败，保留上轮数据", flush=True)
        finally:
            self.retry_at[platform] = time.monotonic() + 600
            self.refreshes.pop(platform, None)

    def feed(self, platform):
        entry = self.data.get(platform, {"items": [], "updated_at": 0})
        if (
            platform in SUPPORTED
            and time.time() - entry["updated_at"] >= MAX_AGE
            and platform not in self.refreshes
            and time.monotonic() >= self.retry_at.get(platform, 0)
        ):
            self.refreshes[platform] = asyncio.create_task(self.refresh(platform))
        return entry

    async def download(self, key, url):
        image = None
        try:
            if self.disk and self.urls.get(key) == url:
                image = await asyncio.to_thread(_disk_image, self.disk, key)
            if image is None:
                now = time.monotonic()
                while self.requests and self.requests[0] < now - 60:
                    self.requests.popleft()
                if len(self.requests) >= 120:
                    raise HTTPException(429, "海报请求过多", headers={"Retry-After": "15"})
                self.requests.append(now)
                async with self.image_slots:
                    for attempt in range(2):
                        try:
                            async with asyncio.timeout(6):
                                image = await _fetch_image(url)
                            break
                        except (TimeoutError, httpx.TransportError):
                            if not attempt:
                                await asyncio.sleep(0.1)
                if image and self.disk and self.urls.get(key) == url:
                    async with self.disk_writer:
                        await asyncio.to_thread(_save_image, self.disk, key, image)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
            pass
        finally:
            self.fetches.pop(key, None)
        self.cache[key] = (time.monotonic() + (1800 if image else 10), image)
        self.cache_bytes += len(image[1]) if image else 0
        while self.cache_bytes > CACHE_LIMIT or len(self.cache) > 160:
            _, (_, evicted) = self.cache.popitem(last=False)
            self.cache_bytes -= len(evicted[1]) if evicted else 0
        return image

    async def image(self, key):
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            return None
        if not self.files:
            await self.load()
        url = self.urls.get(key)
        if (
            not url
            or _image_url(url) != url
            or hashlib.sha256(url.encode()).hexdigest()[:32] != key
        ):
            return None
        now = time.monotonic()
        if key in self.cache:
            expires, image = self.cache.pop(key)
            if now < expires:
                self.cache[key] = (expires, image)
                return image
            self.cache_bytes -= len(image[1]) if image else 0
        if key not in self.fetches:
            if len(self.fetches) >= 40:
                raise HTTPException(429, "海报请求过多", headers={"Retry-After": "15"})
            self.fetches[key] = asyncio.create_task(self.download(key, url))
        return await asyncio.shield(self.fetches[key])


def attach(app, allowed=None):
    boards = Boards()
    personal = wall.Wall(boards)
    films = details.Details(personal)

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            await films.close()
            await personal.close()
            pending = [*boards.refreshes.values(), *boards.fetches.values()]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    router = APIRouter(prefix="/api/yingyu", lifespan=lifespan)

    @router.get("/catalog")
    async def catalog():
        await boards.load()
        # Only include previously sanitized snapshots. Calling feed() here
        # would start a background refresh for every stale platform at once.
        feeds = {
            platform: entry
            for platform in PLATFORMS
            if (entry := boards.data.get(platform)) and entry["items"]
        }
        return JSONResponse(
            {
                "platforms": [{"id": k, "name": v} for k, v in PLATFORMS.items()],
                "feeds": feeds,
                "updated_at": max(
                    (v["updated_at"] for v in boards.data.values()), default=0
                ),
            },
            headers=NO_STORE,
        )

    @router.get("/feed")
    async def feed(platform: str):
        if platform not in PLATFORMS:
            raise HTTPException(404, "榜单不存在")
        await boards.load()
        return JSONResponse(boards.feed(platform), headers=NO_STORE)

    @router.get("/poster/{key}")
    async def poster(key: str):
        image = await boards.image(key)
        if not image:
            raise HTTPException(404, "海报不可用")
        return Response(
            image[1],
            media_type=image[0],
            headers={
                "Cache-Control": "private, max-age=1800",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )

    if allowed:

        @router.get("/detail")
        async def detail(request: Request):
            if not allowed(request):
                raise HTTPException(403, "请从已授权的 Cue 页面操作")
            try:
                key = details.query(request.query_params.multi_items())
            except ValueError:
                raise HTTPException(422, "影片参数无效") from None
            try:
                return JSONResponse(await films.get(key), headers=NO_STORE)
            except details.NoMatch:
                raise HTTPException(404, "无法确认唯一匹配的电影或剧集") from None
            except details.Busy:
                raise HTTPException(
                    429, "详情请求过多，请稍后重试", headers={"Retry-After": "15"}
                ) from None
            except ValueError:
                raise HTTPException(503, "暂时无法获取影片详情，请稍后再试") from None

        wall.mount(router, personal, allowed)
    app.include_router(router)
    return app
