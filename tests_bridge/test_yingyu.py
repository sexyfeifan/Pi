"""Offline snapshots, background refresh, and bounded artwork requests."""

import asyncio
import json
import os
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

if not find_spec("fastapi"):
    raise unittest.SkipTest("Use Cue 2.1.0 with --network none")

import httpx
from fastapi import FastAPI

from nasbridge import yingyu

BASE = "/api/yingyu"
ART = "https://image.tmdb.org/t/p/w500/abc-123.jpg"
JPEG = b"\xff\xd8\xffoffline"


def snapshot(title, stamp, poster=ART):
    return {
        "updated_at": stamp,
        "items": [
            {
                "title": title,
                "kind": "movie",
                "year": 2022,
                "rank": 7,
                "poster": poster,
                "secret": "ignore-this",
            },
        ],
    }


class OfflineCharts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("CINEBRIDGE_DATA", None)
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.seed = folder / "yingyu_seed.json"
        self.latest = folder / "yingyu_latest.json"
        self.now = int(time.time()) - 30
        self.old = self.now - 5500
        self.seed.write_text(
            json.dumps(
                {
                    "hbo": snapshot("静态", self.old),
                    "iqiyi": snapshot("旧片", self.old),
                    "tencent": snapshot("新片", self.now),
                }
            )
        )
        self.refresh = AsyncMock(return_value=[])
        self.enterContext(
            patch.multiple(
                yingyu, SEED=self.seed, LATEST=self.latest, refresh_feed=self.refresh
            )
        )
        app = yingyu.attach(FastAPI())
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://cue"
            )
        )
        self.remote = self.enterContext(
            patch.object(
                httpx.AsyncHTTPTransport, "handle_async_request", new_callable=AsyncMock
            )
        )
        self.remote.side_effect = AssertionError("unexpected external request")

    async def feed(self, name="hbo"):
        result = await self.client.get(BASE + "/feed", params={"platform": name})
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("https://", result.text)
        self.assertNotIn("ignore-this", result.text)
        return result.json()["items"]

    async def test_catalog_and_hot_swappable_snapshot(self):
        catalog = (await self.client.get(BASE + "/catalog")).json()
        self.assertEqual(len(catalog["platforms"]), 8)
        self.assertEqual(catalog["updated_at"], self.now)
        self.assertEqual(set(catalog["feeds"]), {"hbo", "iqiyi", "tencent"})
        self.assertEqual(catalog["feeds"]["iqiyi"]["updated_at"], self.old)
        self.assertEqual(
            (await self.client.get(BASE + "/feed?platform=bad")).status_code, 404
        )
        self.assertEqual((await self.feed())[0]["title"], "静态")
        self.latest.write_text(
            json.dumps(
                {
                    "hbo": snapshot("Million Dollar Secret: Mexico", self.now),
                    "tencent": snapshot("过时", self.old),
                }
            )
        )
        item = (await self.feed())[0]
        self.assertEqual(item["title"], "Million Dollar Secret: Mexico")
        self.assertEqual(set(item), {"title", "kind", "year", "poster", "rank"})
        self.assertRegex(item["poster"], r"^/api/yingyu/poster/[a-f0-9]{32}$")
        self.assertEqual((await self.feed("tencent"))[0]["title"], "新片")
        self.latest.write_text("{")
        self.assertEqual((await self.feed())[0], item)
        self.latest.write_text(
            json.dumps({"hbo": {"updated_at": self.now + 1, "items": []}})
        )
        self.assertEqual((await self.feed())[0], item)
        self.refresh.assert_not_called()

    async def test_catalog_bundles_only_sanitized_local_snapshots_without_refresh(self):
        entries = {p: snapshot(p, self.old) for p in yingyu.PLATFORMS}
        entries["unlisted"] = snapshot("private-title", self.now)
        entries["disney"]["items"].extend(
            [
                {"title": "magnet:?xt=private-title", "kind": "movie"},
                {"title": "password=private-title", "kind": "tv"},
                {"title": "不安全海报", "kind": "tv", "poster": "http://localhost/p"},
            ]
        )
        self.seed.write_text(json.dumps(entries))
        r = await self.client.get(BASE + "/catalog")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["cache-control"], "private, no-store")
        for field in (
            "https://",
            "http://",
            "ignore-this",
            "private-title",
            "unlisted",
        ):
            self.assertNotIn(field, r.text)
        data = r.json()
        self.assertEqual(data["updated_at"], self.old)
        self.assertEqual(set(data["feeds"]), set(yingyu.PLATFORMS))
        for platform, entry in data["feeds"].items():
            self.assertEqual(set(entry), {"items", "updated_at"})
            self.assertEqual(entry["updated_at"], self.old)
            item = entry["items"][0]
            self.assertEqual(item["title"], platform)
            self.assertEqual(set(item), {"title", "kind", "year", "poster", "rank"})
            self.assertRegex(item["poster"], r"^/api/yingyu/poster/[a-f0-9]{32}$")
        disney = data["feeds"]["disney"]["items"]
        self.assertEqual(len(disney), 2)
        self.assertIsNone(disney[1]["poster"])
        self.assertEqual(disney, await self.feed("disney"))
        self.refresh.assert_not_called()
        self.remote.assert_not_called()

    async def test_catalog_omits_empty_and_invalid_feeds_but_keeps_platform_list(self):
        self.seed.write_text(
            json.dumps(
                {
                    "disney": {"items": [], "updated_at": self.now},
                    "hbo": snapshot("https://private.example", self.old),
                }
            )
        )
        catalog = (await self.client.get(BASE + "/catalog")).json()
        self.assertEqual(catalog["feeds"], {})
        self.assertEqual(catalog["updated_at"], 0)
        self.assertEqual(len(catalog["platforms"]), 8)
        self.refresh.assert_not_called()
        self.remote.assert_not_called()

    async def test_untrusted_files_and_fields(self):
        bad = self.latest.with_name("untrusted")
        bad.write_text(json.dumps({"hbo": snapshot("替换", self.now)}))
        self.latest.symlink_to(bad)
        self.assertEqual((await self.feed())[0]["title"], "静态")
        self.latest.unlink()
        self.latest.write_bytes(b" " * (yingyu.SNAPSHOT_LIMIT + 1))
        self.assertEqual((await self.feed())[0]["title"], "静态")
        for value in (
            "http://image.tmdb.org/t/p/w500/1.jpg",
            "https://127.0.0.1/a",
            ART + "?token=123",
            ART.replace("/t/p/", "/private/"),
            "https://image.tmdb.org@localhost/t/p/w500/a.jpg",
            "https://x.hdslb.com.evil.example/a.jpg",
            "https://x.hdslb.com/\ud800",
        ):
            self.assertIsNone(yingyu._image_url(value))
        self.latest.write_text(
            json.dumps({"hbo": snapshot("新", self.now, "http://127.0.0.1")})
        )
        self.assertIsNone((await self.feed())[0]["poster"])
        for key in ("x", "f" * 32, "A" * 32):
            r = await self.client.get(BASE + "/poster/" + key, params={"url": ART})
            self.assertEqual(r.status_code, 404)
        self.remote.assert_not_called()

    async def test_stale_while_refreshing_and_deduplicated(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_refresh(platform):
            started.set()
            await release.wait()
            return snapshot("新榜", self.now)["items"]

        self.refresh.side_effect = slow_refresh
        for _ in range(3):
            rows = await asyncio.wait_for(self.feed("iqiyi"), timeout=1)
            self.assertEqual(rows[0]["title"], "旧片")
        await asyncio.wait_for(started.wait(), timeout=1)
        self.refresh.assert_awaited_once_with("iqiyi")
        release.set()
        await asyncio.sleep(0)
        self.assertEqual((await self.feed("iqiyi"))[0]["title"], "新榜")
        catalog = (await self.client.get(BASE + "/catalog")).json()
        self.assertEqual(catalog["feeds"]["iqiyi"]["items"][0]["title"], "新榜")
        self.refresh.assert_awaited_once()

    async def test_failure_keeps_data_and_backs_off(self):
        self.refresh.side_effect = TimeoutError()
        self.assertEqual((await self.feed("iqiyi"))[0]["title"], "旧片")
        await asyncio.sleep(0)
        self.assertEqual((await self.feed("iqiyi"))[0]["title"], "旧片")
        self.refresh.assert_awaited_once()

    async def test_poster_single_flight_cache_and_private_headers(self):
        path = (await self.feed())[0]["poster"]

        async def upstream(request):
            self.assertEqual(str(request.url), ART)
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn("authorization", request.headers)
            await asyncio.sleep(0)
            return httpx.Response(
                200, content=JPEG, headers={"Content-Type": "image/jpeg"}
            )

        self.remote.side_effect = upstream
        responses = await asyncio.gather(
            *(
                self.client.get(
                    path, headers={"Authorization": "mock", "Cookie": "test=only"}
                )
                for _ in range(4)
            )
        )
        responses.append(await self.client.get(path))
        for r in responses:
            self.assertEqual((r.status_code, r.content), (200, JPEG))
            self.assertIn("private", r.headers["cache-control"])
            self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.remote.assert_awaited_once()

    async def test_reject_redirects_content_spoofing_and_oversize(self):
        examples = [
            (302, {"Location": "https://127.0.0.1/"}, JPEG),
            (200, {"Content-Type": "image/svg+xml"}, JPEG),
            (200, {"Content-Type": "image/png"}, b"<script>"),
            (200, {"Content-Type": "image/jpeg"}, JPEG + b"x" * yingyu.IMAGE_LIMIT),
        ]
        for index, (status, headers, content) in enumerate(examples):
            self.latest.write_text(
                json.dumps(
                    {
                        "hbo": snapshot(
                            "新", self.now + index, ART.replace("123", str(index))
                        )
                    }
                )
            )
            path = (await self.feed())[0]["poster"]
            self.remote.side_effect = None
            self.remote.return_value = httpx.Response(
                status, headers=headers, content=content
            )
            self.assertEqual((await self.client.get(path)).status_code, 404)
        self.assertEqual(self.remote.await_count, len(examples))

    async def test_request_budget(self):
        boards = yingyu.Boards()
        await boards.load()
        boards.requests.extend([time.monotonic()] * 120)
        with self.assertRaises(yingyu.HTTPException) as caught:
            await boards.image(next(iter(boards.urls)))
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.headers["Retry-After"], "15")
        boards.requests.clear()
        boards.fetches.update({str(i): None for i in range(40)})
        with self.assertRaises(yingyu.HTTPException) as caught:
            await boards.image(next(iter(boards.urls)))
        self.assertEqual(caught.exception.status_code, 429)
        self.assertFalse(boards.requests)
        self.remote.assert_not_called()

    async def test_timeout_starts_only_after_a_poster_slot_opens(self):
        boards = yingyu.Boards()
        release = asyncio.Event()

        async def blocked(url):
            await release.wait()
            return "image/jpeg", JPEG

        with (
            patch.object(yingyu, "_fetch_image", side_effect=blocked) as fetch,
            patch.object(yingyu.asyncio, "timeout", wraps=asyncio.timeout) as timeout,
        ):
            jobs = [asyncio.create_task(boards.download(str(i), ART)) for i in range(5)]
            try:
                await asyncio.sleep(0)
                self.assertEqual(fetch.await_count, 4)
                self.assertEqual(timeout.call_count, 4)
                timeout.assert_called_with(6)
            finally:
                release.set()
                results = await asyncio.gather(*jobs)
            self.assertEqual(fetch.await_count, 5)
            self.assertEqual(timeout.call_count, 5)
            self.assertEqual(results, [("image/jpeg", JPEG)] * 5)

    async def test_transient_failure_expires_quickly_success_keeps_normal_ttl(self):
        boards = yingyu.Boards()
        await boards.load()
        key = next(iter(boards.urls))
        image = ("image/jpeg", JPEG)
        with (
            patch.object(yingyu, "time", wraps=time) as clock,
            patch.object(
                yingyu,
                "_fetch_image",
                side_effect=[httpx.ReadTimeout("offline"), TimeoutError(), image],
            ) as fetch,
        ):
            clock.monotonic.return_value = 100
            self.assertIsNone(await boards.image(key))
            clock.monotonic.return_value = 109
            self.assertIsNone(await boards.image(key))
            self.assertEqual(fetch.await_count, 2)
            clock.monotonic.return_value = 110
            self.assertEqual(await boards.image(key), image)
            clock.monotonic.return_value = 1909
            self.assertEqual(await boards.image(key), image)
            self.assertEqual(fetch.await_count, 3)
            self.assertEqual(boards.cache_bytes, len(JPEG))

    async def test_disk_reuse_after_restart_and_approved_hash_only(self):
        root = self.seed.parent.resolve()
        image = ("image/jpeg", JPEG)
        with (
            patch.dict(os.environ, CINEBRIDGE_DATA=str(root)),
            patch.object(
                yingyu, "_fetch_image", side_effect=[TimeoutError(), image]
            ) as fetch,
        ):
            first = yingyu.Boards()
            await first.load()
            key = next(iter(first.urls))
            self.assertEqual(await first.image(key), image)
            self.assertEqual(fetch.await_count, 2)
            cache = root / yingyu.CACHE_DIR
            self.assertEqual((cache / (key + ".poster")).read_bytes(), JPEG)
            second = yingyu.Boards()
            second.requests.extend([time.monotonic()] * 120)
            self.assertEqual(await second.image(key), image)
            self.assertEqual(fetch.await_count, 2)
            second.urls.pop(key)
            self.assertIsNone(await second.image(key))
            second.urls[key] = ART.replace("123", "456")
            self.assertIsNone(await second.image(key))
            self.assertEqual(fetch.await_count, 2)

    async def test_disk_cache_disabled_unless_explicit_and_safe(self):
        root = self.seed.parent.resolve()
        folder = root / yingyu.CACHE_DIR
        media = root / "media"
        media.mkdir(mode=0o700)
        image = ("image/jpeg", JPEG)
        with (
            patch.dict(os.environ),
            patch.object(yingyu, "_fetch_image", return_value=image) as fetch,
        ):
            os.environ.pop("CINEBRIDGE_DATA", None)
            first = yingyu.Boards()
            self.assertIsNone(first.disk)
            await first.load()
            key = next(iter(first.urls))
            self.assertEqual(await first.image(key), image)
            self.assertFalse(folder.exists())
            os.environ["CINEBRIDGE_DATA"] = str(root)
            folder.symlink_to(media, target_is_directory=True)
            self.assertEqual(await yingyu.Boards().image(key), image)
            self.assertEqual(list(media.iterdir()), [])
            folder.unlink()
            folder.mkdir(mode=0o700)
            folder.chmod(0o777)
            self.assertEqual(await yingyu.Boards().image(key), image)
            self.assertEqual(list(folder.iterdir()), [])
            self.assertEqual(fetch.await_count, 3)
            folder.chmod(0o700)
            with patch.object(yingyu.os, "link", side_effect=OSError("read only")):
                self.assertEqual(await yingyu.Boards().image(key), image)
            self.assertEqual(list(folder.iterdir()), [])
            self.assertEqual(fetch.await_count, 4)

    async def test_disk_ignores_links_oversize_spoof_and_foreign_files(self):
        root = self.seed.parent.resolve()
        folder = root / yingyu.CACHE_DIR
        folder.mkdir(mode=0o700)
        original = root / "film.mkv"
        original.write_bytes(JPEG)
        original.chmod(0o600)
        with (
            patch.dict(os.environ, CINEBRIDGE_DATA=str(root)),
            patch.object(yingyu, "_fetch_image", return_value=None) as fetch,
        ):
            first = yingyu.Boards()
            await first.load()
            key = next(iter(first.urls))
            target = folder / (key + ".poster")
            target.symlink_to(original)
            self.assertIsNone(await first.image(key))
            target.unlink()
            os.link(original, target)
            self.assertIsNone(await yingyu.Boards().image(key))
            yingyu._save_image(root, key, ("image/jpeg", JPEG + b"changed"))
            self.assertTrue(target.samefile(original))
            self.assertEqual(original.read_bytes(), JPEG)
            target.unlink()
            for bad in (b"not a poster", JPEG + bytes(yingyu.IMAGE_LIMIT)):
                target.write_bytes(bad)
                target.chmod(0o600)
                self.assertIsNone(await yingyu.Boards().image(key))
            self.assertEqual(fetch.await_count, 4)

    async def test_cache_quota_and_expiration_are_confined_to_posters(self):
        root = self.seed.parent.resolve()
        image = ("image/jpeg", JPEG)
        a, b, c = (letter * 32 for letter in "abc")
        yingyu._save_image(root, a, image)
        folder = root / yingyu.CACHE_DIR
        media = folder / "unrelated.mkv"
        media.write_bytes(b"private")
        old = time.time() - yingyu.DISK_TTL - 1
        os.utime(folder / (a + ".poster"), (old, old))
        self.assertIsNone(yingyu._disk_image(root, a))
        yingyu._save_image(root, b, image)
        self.assertFalse((folder / (a + ".poster")).exists())
        with patch.object(yingyu, "DISK_LIMIT", len(JPEG)):
            yingyu._save_image(root, c, image)
        self.assertFalse((folder / (b + ".poster")).exists())
        self.assertEqual(yingyu._disk_image(root, c), image)
        self.assertEqual(media.read_bytes(), b"private")
