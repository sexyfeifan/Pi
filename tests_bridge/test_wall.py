"""Offline personal wall tests. Synthetic ratings and local temp store only."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI

from nasbridge import wall, yingyu


def movie(i, genre):
    return {
        "id": str(i),
        "title": "样片" + str(i),
        "year": 2000,
        "genres": [genre],
        "regions": ["中国大陆"],
        "kind": "movie",
        "poster": "https://img3.doubanio.com/view/photo/m_ratio_poster/public/p1234567.jpg",
        "rating": 7.5,
    }


CAT = [movie(i, "剧情" if i % 2 else "科幻") for i in range(1, 10)]


def rec(i, stars):
    return {"title": "样片" + str(i), "id": str(i), "rating": stars, "year": 2000}


class Score(unittest.TestCase):
    def test_rank(self):
        x = wall.suggest(
            CAT, [], [rec(1, 1), rec(3, 2), rec(2, 5), rec(4, 5), rec(5, None)]
        )
        a, b = x["items"][:2]
        self.assertEqual(x["profile"]["watched"], 5)
        self.assertEqual(x["profile"]["matched"], 4)
        self.assertEqual(a["id"], "6")
        self.assertGreater(a["score"], b["score"])
        self.assertIn("科幻", a["reason"])
        self.assertNotIn("剧情", x["profile"]["preferences"])

    def test_no_ratings(self):
        x = wall.suggest(CAT, [rec(1, None)], [])
        self.assertTrue(all(c["score"] is None for c in x["items"]))
        self.assertEqual(len(x["items"]), 8)

    def test_aliases(self):
        r = rec(2, 2)
        r["id"] = ""
        x = wall.suggest(CAT, [rec(2, 5)], [r, rec(7, None)])
        self.assertEqual(x["profile"]["watched"], 2)
        self.assertEqual(x["profile"]["rated"], 1)
        self.assertNotIn("2", {c["id"] for c in x["items"]})

    def test_no_untrusted_artwork(self):
        for h in [
            "img9.doubanio.com.example.com",
            "localhost",
            "img2.doubanio.com@localhost",
        ]:
            self.assertIsNone(
                yingyu._image_url(CAT[0]["poster"].replace("img3.doubanio.com", h))
            )
        self.assertEqual(yingyu._image_url(CAT[0]["poster"]), CAT[0]["poster"])


class Account(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = []
        self.store = SimpleNamespace(
            directory=Path(self.enterContext(tempfile.TemporaryDirectory())),
            cipher=Fernet(Fernet.generate_key()),
            subscriptions=lambda: self.owner,
        )
        self.enterContext(
            patch.object(wall.wall_catalog, "fetch", AsyncMock(return_value=[]))
        )
        self.remote = self.enterContext(
            patch.object(wall.watched, "collect", AsyncMock(return_value=[]))
        )
        self.app = yingyu.attach(
            FastAPI(), lambda request: request.headers.get("X-Cue-Request") == "1"
        )
        self.app.state.store = self.store
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))
        self.c = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://test/api/yingyu/",
            )
        )
        self.headers = {"X-Cue-Request": "1"}

    async def read(self):
        r = await self.c.get("wall", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["cache-control"], "private, no-store")
        self.assertNotIn("doubanio.com", r.text)
        self.assertNotIn("PrivateUser", r.text)
        return r.json()

    async def test_no_auth(self):
        self.assertEqual((await self.c.get("wall")).status_code, 403)
        self.assertEqual((await self.c.post("ratings", json={})).status_code, 403)
        self.assertEqual((await self.c.post("ratings/clear", json={})).status_code, 403)

    async def test_seed(self):
        r = await self.read()
        self.assertGreater(len(r["items"]), 1500)
        self.assertEqual(r["profile"]["status"], "unbound")
        self.remote.assert_not_awaited()

    async def test_rating_import_and_clear(self):
        r = (await self.read())["items"][0]
        row = {k: r[k] for k in ("title", "id", "year")}
        row["rating"] = 5
        resp = await self.c.post("ratings", headers=self.headers, json={"items": [row]})
        self.assertEqual(resp.json(), {"imported": 1})
        new = await self.read()
        self.assertEqual(new["profile"]["matched"], 1)
        self.assertNotIn(r["id"], {x["id"] for x in new["items"]})
        storefile = next(self.store.directory.glob("*.bin"))
        self.assertNotIn(row["title"].encode(), storefile.read_bytes())
        self.assertEqual(
            (await self.c.post("ratings/clear", headers=self.headers, json={})).json(),
            {"cleared": True},
        )
        self.assertEqual((await self.read())["profile"]["imported"], 0)

    async def test_invalid(self):
        for row in [
            rec(1, True),
            rec(1, 0),
            rec(1, 10),
            {**rec(1, 3), "title": "<bad>"},
            {**rec(1, 3), "url": "https://example.org/"},
        ]:
            self.assertEqual(
                (
                    await self.c.post(
                        "ratings", headers=self.headers, json={"items": [row]}
                    )
                ).status_code,
                422,
            )

    async def test_partial_and_rebind(self):
        self.owner = [{"user_id": "PrivateUser", "enabled": True}]

        def limited(uid, progress):
            self.assertEqual(uid, "PrivateUser")
            progress([{**movie(33, "喜剧"), "rating": 5}])
            raise ValueError

        self.remote.side_effect = limited
        self.assertTrue((await self.read())["profile"]["syncing"])
        for _ in range(12):
            await asyncio.sleep(0.015)
            p = (await self.read())["profile"]
            if not p["syncing"]:
                break
        self.assertEqual(p["watched"], 1)
        self.assertTrue(p["partial"])
        self.remote.assert_awaited_once()
        self.owner = []
        self.assertEqual((await self.read())["profile"]["watched"], 0)
