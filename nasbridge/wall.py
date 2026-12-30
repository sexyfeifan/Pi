"""Read-only Douban discovery. Personal data only lives in Cue's private volume."""

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

from cryptography.fernet import InvalidToken
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import wall_catalog, watched

NO_STORE = {"Cache-Control": "private, no-store"}


def namekey(title):
    return "".join(unicodedata.normalize("NFKC", title).casefold().split())


def imported(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"items"}
        or not isinstance(data["items"], list)
        or not 1 <= len(data["items"]) <= 10000
    ):
        raise ValueError
    clean = {}
    for item in data["items"]:
        if not isinstance(item, dict) or set(item) != {"id", "title", "rating", "year"}:
            raise ValueError
        no, title, stars, year = (
            item[key] for key in ("id", "title", "rating", "year")
        )
        if (
            not isinstance(no, str)
            or (no and not re.fullmatch("[1-9][0-9]{0,15}", no))
            or not isinstance(title, str)
            or not title.strip()
            or not re.fullmatch(r"[^<>\x00-\x1f\x7f\ud800-\udfff]{1,200}", title)
            or (stars is not None and (type(stars) is not int or not 1 <= stars <= 5))
            or (
                year is not None and (type(year) is not int or not 1888 <= year <= 2100)
            )
        ):
            raise ValueError
        clean[no or (namekey(title), year)] = item
    return list(clean.values())


def _features(row):
    for key in ("genres", "regions"):
        for tag in row.get(key, []):
            yield (key, tag)
    if row.get("year"):
        yield ("year", str(row["year"] // 10 * 10) + " 年代")


def suggest(catalog, public, manual):
    """Shrink infrequent preferences towards a neutral score. Unrated films only filter."""
    by_id = {it["id"]: it for it in catalog}
    by_name = defaultdict(list)
    for it in catalog:
        by_name[namekey(it["title"])].append(it)
    seen = set()
    watched_rows = {}
    for row in [*manual, *public]:
        no = row["id"]
        item = by_id.get(no)
        if not no:
            candidates = [
                x
                for x in by_name[namekey(row["title"])]
                if not row["year"] or row["year"] == x["year"]
            ]
            if len(candidates) == 1:
                item = candidates[0]
                no = item["id"]
        if no:
            seen.add(no)
        key = no or (namekey(row["title"]), row["year"])
        # Prefer live public stars; a missing star must not erase a manual rating.
        if key in watched_rows and not row["rating"]:
            continue
        watched_rows[key] = (row["rating"], item or row)
    rated = sum(1 for stars, _ in watched_rows.values() if stars)
    samples = [
        (stars, list(_features(row)))
        for stars, row in watched_rows.values()
        if stars and (row.get("genres") or row.get("regions"))
    ]
    affinity = defaultdict(list)
    if samples:
        baseline = sum(stars for stars, _ in samples) / len(samples)
        for stars, features in samples:
            for f in features:
                affinity[f].append((stars - baseline) * 0.90 + (stars - 3) * 0.10)
    means = {key: sum(values) / (len(values) + 5) for key, values in affinity.items()}
    importance = {"genres": 1.0, "regions": 0.75, "year": 0.45}
    effects = {f: val * importance[f[0]] for f, val in means.items()}
    prefs = [
        f[1]
        for f in sorted(effects, key=effects.get, reverse=True)
        if effects[f] > 0 and len(affinity[f]) >= min(3, len(samples))
    ][:5]
    result = []
    for it in catalog:
        if it["id"] in seen:
            continue
        score = None
        reason = ""
        if samples:
            features = list(_features(it))
            positive = [
                k
                for k in sorted(features, key=lambda f: effects.get(f, 0), reverse=True)
                if effects.get(k, 0) > 0
            ]
            scores = [effects[f] for f in features if f in effects]
            if scores:
                signal = sum(scores) / math.sqrt(len(scores))
                score = round(50 + 48 * math.tanh(1.8 * signal))
                reason = (
                    "偏好匹配 · " + "、".join(f[1] for f in positive[:2])
                    if signal > 0 and positive
                    else "探索不同题材"
                )
        result.append({**it, "score": score, "reason": reason})
    return {
        "items": result,
        "profile": {
            "watched": len(watched_rows),
            "rated": rated,
            "matched": len(samples),
            "preferences": prefs,
            "imported": len(manual),
        },
    }


def _load(store, owner):
    path = Path(store.directory) / (".yingyu-" + owner + ".bin")
    try:
        body = json.loads(store.cipher.decrypt(path.read_bytes()))
        if body["owner"] == owner:
            return body
    except FileNotFoundError:
        pass
    except (ValueError, KeyError, InvalidToken, TypeError, OSError):
        raise HTTPException(503, "本机口味档案暂时无法读取") from None
    return {
        "owner": owner,
        "manual": [],
        "public": [],
        "updated_at": 0,
        "partial": False,
    }


def _save(store, data):
    path = Path(store.directory) / (".yingyu-" + data["owner"] + ".bin")
    payload = store.cipher.encrypt(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    )
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


class Wall:
    def __init__(self, boards):
        self.boards = boards
        self.catalog = {}
        self.refresh = None
        self.next_feed = 0
        self.lock = asyncio.Lock()
        self.data = None
        self.pending = None
        self.partial = []
        self.next_sync = 0

    async def close(self):
        pending = [task for task in (self.pending, self.refresh) if task]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def newer(self):
        for kind, tag in (("movie", "电影"), ("tv", "电视剧")):
            try:
                items = await wall_catalog.fetch(kind, tag, "R")
                self.catalog.update({r["id"]: r for r in items})
            except Exception:  # noqa: BLE001 - optional public feed
                print("映屿暂用本地海报目录", flush=True)

    def posters(self):
        if not self.catalog:
            self.catalog = {
                r["id"]: r for r in json.loads(wall_catalog.SEED.read_text())
            }
        if time.monotonic() >= self.next_feed and (
            not self.refresh or self.refresh.done()
        ):
            self.next_feed = time.monotonic() + 86400
            self.refresh = asyncio.create_task(self.newer())
        catalog = []
        for item in list(self.catalog.values())[-2600:]:
            url = item["poster"]
            if not wall_catalog.DOUBAN_IMAGE.fullmatch(url):
                continue
            genres = [g for g in item["genres"] if g in watched._GENRES]
            regions = [g for g in item["regions"] if g in watched._REGIONS]
            if not genres or not regions:
                continue
            key = hashlib.sha256(url.encode()).hexdigest()[:32]
            self.boards.urls[key] = url
            self.boards.urls.move_to_end(key)
            catalog.append(
                {
                    **item,
                    "genres": genres,
                    "regions": regions,
                    "poster": "/api/yingyu/poster/" + key,
                }
            )
        while len(self.boards.urls) > 4096:
            self.boards.urls.popitem(last=False)
        return catalog

    async def account(self, store):
        subs = await asyncio.to_thread(store.subscriptions)
        uid = str(subs[0].get("user_id") or "") if subs else ""
        owner = hashlib.sha256(("cue-wall:" + uid).encode()).hexdigest()
        if not self.data or self.data["owner"] != owner:
            if self.pending:
                self.pending.cancel()
                self.pending = None
            self.data = await asyncio.to_thread(_load, store, owner)
            self.next_sync = 0
            self.partial = []
        return uid if subs and subs[0].get("enabled") else ""

    async def sync(self, store, uid, owner):
        def progress(rows):
            if self.data["owner"] == owner:
                self.partial = rows

        try:
            rows = await watched.collect(uid, progress)
            partial = False
        except Exception:  # noqa: BLE001 - never log upstream data
            if self.data["owner"] != owner:
                return
            partial = True
            rows = list(
                {x["id"]: x for x in [*self.data["public"], *self.partial]}.values()
            )
        async with self.lock:
            if self.data["owner"] != owner:
                return
            data = {
                **self.data,
                "public": rows,
                "declared": self.data.get("declared", 0)
                if partial
                else getattr(rows, "declared", len(rows)),
                "partial": partial,
                "updated_at": int(time.time())
                if not partial or self.partial
                else self.data["updated_at"],
            }
            try:
                await asyncio.to_thread(_save, store, data)
            except OSError:
                data["partial"] = True
            self.data = data
            self.partial = []
            self.next_sync = time.monotonic() + (900 if partial else 120)

    async def read(self, store, refresh):
        async with self.lock:
            uid = await self.account(store)
            data = self.data
            busy = bool(self.pending and not self.pending.done())
            if (
                uid
                and not busy
                and time.monotonic() >= self.next_sync
                and (
                    refresh
                    or time.time() - data["updated_at"] > 43200
                    or data["partial"]
                )
            ):
                self.pending = asyncio.create_task(self.sync(store, uid, data["owner"]))
                busy = True
            public = max((data["public"], self.partial), key=len) if uid else []
            manual = data["manual"]
            catalog = self.posters()
        result = await asyncio.to_thread(suggest, catalog, public, manual)
        state = (
            "ready"
            if manual or public
            else "unbound"
            if not uid
            else "loading"
            if busy
            else "unavailable"
            if data["partial"]
            else "empty"
        )
        result["profile"].update(
            status=state,
            bound=bool(uid),
            syncing=bool(uid) and busy,
            partial=bool(uid) and data["partial"],
            declared=data.get("declared", 0) if uid else 0,
            visible=len(public),
            updated_at=data["updated_at"] if uid else 0,
        )
        return result

    async def replace(self, store, rows):
        async with self.lock:
            await self.account(store)
            data = {**self.data, "manual": rows}
            await asyncio.to_thread(_save, store, data)
            self.data = data


def mount(router, wall, allowed):
    def authorize(request):
        if not allowed(request):
            raise HTTPException(403, "请从已授权的 Cue 页面操作")
        return request.app.state.store

    @router.get("/wall")
    async def get_wall(request: Request, refresh: int = 0):
        store = authorize(request)
        if refresh not in (0, 1):
            raise HTTPException(400, "刷新参数无效")
        return JSONResponse(await wall.read(store, bool(refresh)), headers=NO_STORE)

    async def receive(request, clear=False):
        store = authorize(request)
        if (
            request.headers.get("content-type", "").split(";")[0].strip()
            != "application/json"
        ):
            raise HTTPException(400, "仅支持 JSON")
        buf = bytearray()
        async for block in request.stream():
            buf.extend(block)
            if len(buf) > 4_000_000:
                raise HTTPException(413, "导入文件过大")
        try:
            data = json.loads(buf)
            if clear and data != {}:
                raise ValueError
            rows = [] if clear else imported(data)
        except (TypeError, ValueError, RecursionError):
            raise HTTPException(422, "请核对导入记录的片名、年份和个人星级") from None
        await wall.replace(store, rows)
        return JSONResponse(
            {"cleared": True} if clear else {"imported": len(rows)}, headers=NO_STORE
        )

    @router.post("/ratings")
    async def save_ratings(request: Request):
        return await receive(request)

    @router.post("/ratings/clear")
    async def clear_ratings(request: Request):
        return await receive(request, True)
