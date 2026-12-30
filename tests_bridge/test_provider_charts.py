"""Exercise the bundled discovery parser and both transports entirely offline."""

import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from nasbridge import yingyu_sources as charts

TOKEN = "fixture.offline-only"
BASE = "https://api.themoviedb.org/3"
PROVIDERS = BASE + "/watch/providers/movie?watch_region=US&language=en-US"


class ProviderCharts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"TMDB_READ_TOKEN": TOKEN}))
        self.remote = self.enterContext(
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", new_callable=AsyncMock)
        )

    async def test_unconfigured_sources_keep_snapshot(self):
        for bad in ("", "  ", "line\nbreak", "bad?key=value"):
            os.environ["TMDB_READ_TOKEN"] = bad
            for name in ("disney", "hbo"):
                self.assertEqual(await charts.refresh_feed(name), [])
        self.remote.assert_not_awaited()

    async def test_disney_and_hbo_use_first_page_for_both_media_types(self):
        for platform, provider, identity in (("disney", "Disney Plus", 337), ("hbo", "Max", 1899)):
            def reply(request):
                self.assertEqual(request.headers["authorization"], "Bearer " + TOKEN)
                self.assertNotIn(TOKEN, str(request.url))
                self.assertNotIn("cookie", request.headers)
                self.assertEqual(request.url.host, "api.themoviedb.org")
                if "/watch/providers/" in request.url.path:
                    rows = [{"provider_id": identity, "provider_name": provider}]
                else:
                    self.assertEqual(request.url.params["with_watch_providers"], str(identity))
                    self.assertEqual(request.url.params["page"], "1")
                    movie = request.url.path.endswith("/movie")
                    rows = [{
                        "id": 123, "name": "Film" if movie else "Series",
                        "popularity": 10 if movie else 20, "poster_path": "/test.jpg",
                        "release_date": "2024-04-10",
                    }]
                return httpx.Response(200, json={"results": rows}, headers={"set-cookie": "id=ignored"})

            self.remote.side_effect = reply
            rows = await charts.refresh_feed(platform)
            self.assertEqual([(it["kind"], it["rank"]) for it in rows], [("tv", 1), ("movie", 2)])
            self.assertEqual(rows[0]["poster"], "https://image.tmdb.org/t/p/w500/test.jpg")
            self.assertNotIn(TOKEN, repr(rows))
            self.assertEqual(self.remote.await_count, 4)
            self.remote.reset_mock()

    async def test_provider_does_not_follow_redirect_or_inject_parameters(self):
        for response in (
            httpx.Response(302, headers={"location": "https://www.netflix.com/?x=1"}),
            httpx.Response(200, json={"results": [{"provider_name": "Max", "provider_id": "1&api_key=x"}]}),
        ):
            self.remote.return_value = response
            self.assertEqual(await charts.refresh_feed("hbo"), [])
            for call in self.remote.await_args_list:
                request = call.args[0]
                self.assertEqual(request.url.host, "api.themoviedb.org")
                self.assertTrue(request.url.path.startswith("/3/watch/providers/"))
            self.remote.reset_mock()

    async def test_transport_rejects_other_hosts_paths_queries_and_untrusted_headers(self):
        async with charts._ProviderTransport(TOKEN) as transport:
            for bad in (
                PROVIDERS.replace("api.themoviedb.org", "www.netflix.com"),
                PROVIDERS.replace("https:", "http:"),
                PROVIDERS.replace("/watch/providers/", "/search/"),
                PROVIDERS.replace("/movie?", "/%6dovie?"),
                PROVIDERS + "&language=en-US",
                PROVIDERS + "&api_key=bad",
                PROVIDERS.replace("api.", "user@api."),
                PROVIDERS.replace(".org/", ".org:8443/"),
            ):
                with self.assertRaises(ValueError):
                    await transport.handle_async_request(httpx.Request("GET", bad))
            with self.assertRaises(ValueError):
                await transport.handle_async_request(httpx.Request("GET", PROVIDERS, headers={"host": "wrong"}))
            with self.assertRaises(ValueError):
                await transport.handle_async_request(httpx.Request("POST", PROVIDERS))
        self.remote.assert_not_awaited()
        async with charts._PublicTransport(trust_env=False) as transport:
            req = httpx.Request("GET", "https://www.netflix.com/", headers={
                "authorization": "Bearer " + TOKEN, "cookie": "id=ignored", "proxy-authorization": TOKEN,
            })
            await transport.handle_async_request(req)
            self.assertNotIn(TOKEN, repr(self.remote.await_args.args[0].headers))
            self.assertNotIn("authorization", req.headers)
            self.assertNotIn("proxy-authorization", req.headers)
            self.assertNotIn("cookie", req.headers)
