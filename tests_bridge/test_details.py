"""Sealed public metadata fixtures. Neither the browser nor an account is used."""

import asyncio
import os
import time
import unittest
from importlib.util import find_spec
from unittest.mock import patch

if not find_spec("fastapi"):
    raise unittest.SkipTest("Use Cue 2.1.0 with --network none")

import httpx
from fastapi import FastAPI

from nasbridge import details, wall, yingyu

BASE = "/api/yingyu/detail"
ID = "1234567"
IMDB = "tt1234567"
TITLE = "样片"
MOVIE = f"https://m.douban.com/rexxar/api/v2/movie/{ID}"
TV = f"https://m.douban.com/rexxar/api/v2/tv/{ID}"
SEARCH = "https://m.douban.com/rexxar/api/v2/search/subjects"
DESCRIPTION = f"https://www.douban.com/doubanapp//h5/movie/{ID}/desc"
META = f"https://v3-cinemeta.strem.io/meta/movie/{IMDB}.json"
TMDB = f"https://api.themoviedb.org/3/find/{IMDB}"
POSTER = "https://img9.doubanio.com/view/photo/m_ratio_poster/public/p1234567.jpg"


def subject():
    return {
        "id": ID,
        "title": TITLE,
        "type": "movie",
        "year": "2022",
        "original_title": "Sample",
        "intro": "一段剧情简介",
        "genres": ["家庭", "剧情", "家庭"],
        "countries": ["中国大陆"],
        "actors": [{"name": "演员甲"}, {"name": "演员乙"}],
        "directors": [{"name": "导演甲"}],
        "rating": {"value": 8.1, "count": 500, "max": 10},
        "pic": {"large": POSTER},
        "private_field": "secret-value",
        "interest": {"rating": 1},
    }


def candidate(no=ID, title=TITLE, kind="movie", year="2022"):
    return {
        "target_type": kind,
        "target_id": no,
        "target": {"id": no, "title": title, "year": year},
    }


class DetailsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, {"TMDB_READ_TOKEN": ""}))
        app = yingyu.attach(
            FastAPI(), lambda request: request.headers.get("x-cue-request") == "1"
        )
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://cue",
                headers={
                    "X-Cue-Request": "1",
                    "Cookie": "secret-value",
                    "Authorization": "secret-value",
                },
            )
        )
        self.film = subject()
        self.meta = {
            "id": IMDB,
            "imdb_id": IMDB,
            "type": "movie",
            "moviedb_id": 123,
            "imdbRating": "7.1",
            "year": "2022",
        }
        self.tmdb = {
            "id": 123,
            "media_type": "movie",
            "release_date": "2022-01-01",
            "vote_average": 7.847,
            "vote_count": 260,
        }
        self.rows = [candidate()]
        self.table = f"<title>{TITLE}</title><td>IMDb</td><td>{IMDB}</td>"
        self.replies = {
            MOVIE: self.film,
            DESCRIPTION: self.table,
            SEARCH: {"subjects": {"items": self.rows}},
            META: {"meta": self.meta},
            TMDB: {"movie_results": [self.tmdb]},
        }
        self.requested = []
        self.remote = self.enterContext(
            patch.object(
                httpx,
                "AsyncHTTPTransport",
                side_effect=lambda **_: httpx.MockTransport(self.handle),
            )
        )

    async def handle(self, request):
        url = str(request.url).split("?")[0]
        self.requested.append(request)
        self.assertEqual(request.method, "GET")
        self.assertNotIn("cookie", request.headers)
        self.assertNotIn("secret-value", str(request.url))
        if url != TMDB:
            self.assertNotIn("authorization", request.headers)
        self.assertIn(url, self.replies)
        answer = self.replies[url]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, str):
            return httpx.Response(200, text=answer)
        await asyncio.sleep(0)
        return httpx.Response(200, json=answer, headers={"Set-Cookie": "secret-value"})

    async def get(self, params=None, status=200):
        response = await self.client.get(
            BASE, params=params if params is not None else {"id": ID}
        )
        self.assertEqual(response.status_code, status)
        self.assertNotIn("secret-value", response.text)
        if status != 200:
            self.assertEqual(set(response.json()), {"detail"})
        else:
            self.assertEqual(response.headers["cache-control"], "private, no-store")
        return response.json()

    async def test_enrichment_by_id_exposes_only_verified_fields_and_local_poster(self):
        info = await self.get()
        self.assertEqual(info["id"], ID)
        self.assertEqual(info["kind"], "movie")
        self.assertEqual(info["title"], TITLE)
        self.assertEqual(info["original_title"], "Sample")
        self.assertEqual(info["year"], 2022)
        self.assertEqual(info["overview"], self.film["intro"])
        self.assertEqual(info["cast"], ["演员甲", "演员乙"])
        self.assertEqual(info["directors"], ["导演甲"])
        self.assertEqual(info["genres"], ["家庭", "剧情"])
        self.assertEqual(info["regions"], ["中国大陆"])
        self.assertNotIn("interest", info)
        self.assertRegex(info["poster"], r"^/api/yingyu/poster/[0-9a-f]{32}$")
        self.assertEqual(
            info["ratings"],
            [
                {"source": "豆瓣", "value": 8.1, "votes": 500, "via": "豆瓣"},
                {"source": "IMDb", "value": 7.1, "votes": None, "via": "Cinemeta"},
            ],
        )
        self.assertEqual(
            info["links"],
            [
                {"source": "豆瓣", "url": f"https://movie.douban.com/subject/{ID}/"},
                {"source": "IMDb", "url": f"https://www.imdb.com/title/{IMDB}/"},
                {"source": "TMDB", "url": "https://www.themoviedb.org/movie/123"},
            ],
        )
        self.assertEqual(
            [str(r.url) for r in self.requested], [MOVIE, DESCRIPTION, META]
        )
        self.remote.assert_called_once_with(trust_env=False, retries=0)

    async def test_authentication_precedes_query_and_remote_requests(self):
        r = await self.client.get(BASE, headers={"X-Cue-Request": ""})
        self.assertEqual(r.status_code, 403)
        r = await self.client.post(BASE, json={"id": ID})
        self.assertEqual(r.status_code, 405)
        for params in (
            {},
            {"id": "123/../456"},
            {"id": "0"},
            {"id": "1234567890123"},
            {"id": "１"},
            {"id": ID, "url": "https://localhost"},
            {"id": ID, "kind": "other"},
            [("id", ID), ("id", "777")],
            {"title": "X"},
            {"kind": "movie"},
            {"year": "2022"},
            {"kind": "tv", "title": "https://evil.invalid"},
            {"title": "X", "kind": "tv", "year": "1800"},
            {"title": "X", "kind": "movie", "year": "2022-01"},
            {"title": "X" * 201, "kind": "tv"},
        ):
            with self.subTest(params=params):
                await self.get(params, status=422)
        self.remote.assert_not_called()

    async def test_heat_chart_search_uses_exact_title_kind_and_year(self):
        self.rows.extend(
            [
                candidate("11", year="2019"),
                candidate("12", title="样片 第二季"),
                candidate("13", kind="tv"),
            ]
        )
        data = await self.get({"title": TITLE, "kind": "movie", "year": "2022"})
        self.assertEqual(data["id"], ID)
        self.assertEqual(
            dict(self.requested[0].url.params), {"type": "movie", "q": TITLE}
        )
        await self.get({"title": TITLE, "kind": "movie"}, status=404)
        await self.get({"title": "样片纪录", "kind": "movie"}, status=404)
        await self.get({"title": TITLE, "kind": "movie", "year": "1980"}, status=404)
        self.assertEqual(len(self.requested), 7)

    async def test_wrong_subject_never_inherits_metadata(self):
        for fields in (
            {"id": "123"},
            {"title": "错误"},
            {"kind": "tv"},
            {"year": "2021"},
        ):
            params = {"id": ID, "kind": "movie", **fields}
            self.replies[MOVIE.replace(ID, params["id"])] = self.film
            self.replies[TV] = self.film
            await self.get(params, status=404)
        self.assertFalse(any(str(r.url) == DESCRIPTION for r in self.requested))

    async def test_exact_same_id_kind_hint_only(self):
        self.film["type"] = "tv"
        self.replies[MOVIE] = httpx.Response(301, headers={"Location": TV})
        self.replies[TV] = self.film
        self.replies[META.replace("/movie/", "/series/")] = {
            "meta": {**self.meta, "type": "series", "year": "2022–2024"}
        }
        info = await self.get()
        self.assertEqual(info["kind"], "tv")
        self.assertEqual(info["links"][-1]["url"], "https://www.themoviedb.org/tv/123")
        self.assertEqual(len(info["ratings"]), 2)

    async def test_untrusted_redirects_oversize_and_network_errors_stay_private(self):
        for i, answer in enumerate(
            (
                httpx.Response(301, headers={"Location": "https://evil.invalid"}),
                httpx.Response(301, headers={"Location": TV}),
                httpx.Response(302, headers={"Location": "https://sec.douban.com/c"}),
                httpx.Response(200, content=b"x" * (details._LIMIT + 1)),
                httpx.Response(200, text="<html>secret-value</html>"),
                httpx.Response(429, text="secret-value"),
                httpx.ReadTimeout("secret-value"),
            ),
            1,
        ):
            no = str(i)
            self.replies[MOVIE.replace(ID, no)] = answer
            await self.get({"id": no}, status=503)
            self.assertEqual(len(self.requested), i)

    async def test_public_title_page_must_match_before_following_an_imdb_id(self):
        for index, doc in enumerate(
            (
                self.table.replace(TITLE, "另一部"),
                self.table + self.table,
                self.table.replace(IMDB, "tt123"),
                f"<title>{TITLE}</title>captcha",
                httpx.Response(302, headers={"Location": META}),
            ),
            1,
        ):
            no = str(index)
            self.replies[MOVIE.replace(ID, no)] = {**self.film, "id": no}
            self.replies[DESCRIPTION.replace(ID, no)] = doc
            info = await self.get({"id": no})
            self.assertEqual([r["source"] for r in info["links"]], ["豆瓣"])
            self.assertEqual(len(info["ratings"]), 1)
        self.assertEqual(len(self.requested), 10)

    async def test_untrusted_poster_markup_and_non_ten_point_rating_omitted(self):
        self.film.update(
            pic={"large": "https://localhost/x"},
            intro="<script>secret-value</script>",
            rating={"max": 5, "value": 4, "count": 9},
            actors=[{"name": "token=secret-value"}],
        )
        self.meta.update(imdbRating="11.2", moviedb_id="123?token=secret-value")
        info = await self.get()
        self.assertEqual(info["overview"], "")
        self.assertFalse(info["cast"])
        self.assertIsNone(info["poster"])
        self.assertFalse(info["ratings"])
        self.assertEqual(len(info["links"]), 2)

    async def test_external_id_kind_or_release_year_mismatch_omits_foreign_rating(self):
        for index, fields in enumerate(
            (
                {"id": "tt0000000"},
                {"imdb_id": "tt2222222"},
                {"type": "series"},
                {"year": "1999"},
            ),
            1,
        ):
            no = str(index)
            self.replies[MOVIE.replace(ID, no)] = {**self.film, "id": no}
            self.replies[DESCRIPTION.replace(ID, no)] = self.table
            self.replies[META] = {"meta": {**self.meta, **fields}}
            info = await self.get({"id": no})
            self.assertEqual([r["source"] for r in info["ratings"]], ["豆瓣"])
            self.assertEqual([r["source"] for r in info["links"]], ["豆瓣", "IMDb"])

    async def test_optional_tmdb_token_is_used_only_for_verified_id_lookup(self):
        with patch.dict(os.environ, {"TMDB_READ_TOKEN": "secret-value"}):
            info = await self.get()
        self.assertEqual(
            info["ratings"][-1],
            {"source": "TMDB", "value": 7.8, "votes": 260, "via": "TMDB"},
        )
        tmdb = next(r for r in self.requested if r.url.host == "api.themoviedb.org")
        self.assertEqual(tmdb.headers["authorization"], "Bearer secret-value")
        self.assertEqual(dict(tmdb.url.params), {"external_source": "imdb_id"})

    async def test_conflicting_tmdb_ids_are_not_published(self):
        self.tmdb["id"] = 456
        with patch.dict(os.environ, {"TMDB_READ_TOKEN": "secret-value"}):
            info = await self.get()
        self.assertNotIn("TMDB", [r["source"] for r in info["ratings"] + info["links"]])

    async def test_request_coalescing_and_bounded_cache(self):
        data = await asyncio.gather(*(self.get() for _ in range(8)))
        self.assertEqual(len(self.requested), 3)
        self.assertEqual(data[0], await self.get())
        self.assertEqual(len(self.requested), 3)
        self.remote.assert_called_once()

    async def test_local_snapshot_when_unavailable_and_limits_cover_only_uncached_requests(
        self,
    ):
        personal = wall.Wall(yingyu.Boards())
        service = details.Details(personal)
        personal.catalog[ID] = {
            **self.film,
            "kind": "movie",
            "regions": ["中国大陆"],
            "poster": POSTER,
            "rating": 8.1,
        }
        key = (None, TITLE, "movie", 2022)
        self.replies[MOVIE] = httpx.ReadTimeout("secret-value")
        result = await service.get(key)
        self.assertEqual(result["ratings"][0]["via"], "豆瓣快照")
        self.assertEqual(len(self.requested), 1)
        service.requests.extend([time.monotonic()] * 30)
        self.assertEqual(result, await service.get(key))
        with self.assertRaises(details.Busy):
            await service.get(("2", None, None, None))
        self.assertEqual(len(self.requested), 1)
