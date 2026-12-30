"""Isolated public page fixtures. No live account, cookies or network."""

import unittest
from importlib.util import find_spec
from unittest.mock import AsyncMock, call, patch

import httpx

if not find_spec("bs4"):
    raise unittest.SkipTest("Run in Cue 2.1.0 with --network none")

from nasbridge import watched

UID = "fixture-01.name"
URL = f"https://movie.douban.com/people/{UID}/collect"


def row(number):
    return f"""
        <div class="item">
          <div class="pic"><img src="https://img.example/private" /></div>
          <div class="info">
            <li class="title"><a href="https://movie.douban.com/subject/{number}/">
            <em> 样片 {number} / Sample </em></a></li>
            <li class="intro">2006-05-18(首映) / 2010 / 导演甲 / 中国香港 / 美国 /
            科幻 / 家庭 / 科幻 / 美国 / 台词 / 私人标签</li>
            <li><span class="rating4-t extra"></span><span class="date">2025-03-03</span></li>
            <li class="comment">私人评论</li>
          </div>
        </div>"""


def page(total=16, number=1):
    pages = max(1, (total + 14) // 15)
    rows = "".join(row(i + 1) for i in range((number - 1) * 15, min(total, number * 15)))
    pager = (f'<span class="thispage" data-total-page="{pages}">{number}</span>'
             if pages > 1 else "")
    if number < pages:
        pager += (f'<span class="next"><a rel="next" href="{URL}?start={number * 15}'
                  '&amp;tag=secret&amp;sort=time">下一页</a></span>')
    return (f'<html><h1>用户昵称看过的电影 ({total})</h1><div class="grid-view">{rows}</div>'
            f'<div class="paginator">{pager}</div></html>')


class WatchedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.replies = []
        self.batches = []
        self.sleep = self.enterContext(patch.object(watched.asyncio, "sleep", new_callable=AsyncMock))
        self.transport = self.enterContext(patch.object(
            watched.httpx, "AsyncHTTPTransport",
            side_effect=lambda **_: httpx.MockTransport(self.handle),
        ))

    def handle(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, text=reply, headers={"Set-Cookie": "secret=login; Path=/"})

    async def collect(self, *responses):
        self.replies = list(responses)
        return await watched.collect(UID, self.batches.append)

    async def test_accumulates_public_fields_without_cookies_or_user_metadata(self):
        rows = await self.collect(page(), page(number=2))
        self.assertEqual([len(batch) for batch in self.batches], [15, 16])
        self.assertEqual(self.batches[-1], rows)
        self.assertEqual(rows[0], {
            "id": "1", "title": "样片 1", "year": 2006, "rating": 4,
            "regions": ["中国香港", "美国"], "genres": ["科幻", "家庭"],
        })
        self.assertNotIn("私人", str(rows))
        self.assertNotIn("昵称", str(rows))
        self.assertNotIn("secret", str(rows))
        self.assertEqual(len(self.requests), 2)
        self.transport.assert_called_once_with(trust_env=False, retries=0)
        for offset, request in zip((0, 15), self.requests):
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url).split("?")[0], URL)
            self.assertEqual(dict(request.url.params), dict(
                start=str(offset), sort="time", rating="all", filter="all", mode="grid"))
            for header in ("cookie", "authorization", "proxy-authorization"):
                self.assertNotIn(header, request.headers)
        self.sleep.assert_awaited_once_with(3)

    async def test_optional_year_rating_and_known_labels_only(self):
        html = page(1).replace("rating4-t", "rating4-total").replace(
            "2006-05-18(首映) / 2010", "无日期").replace("中国香港", "香港")
        rows = await self.collect(html)
        self.assertEqual(rows[0]["regions"], ["中国香港", "美国"])
        self.assertIsNone(rows[0]["rating"])
        self.assertIsNone(rows[0]["year"])
        self.sleep.assert_not_awaited()

    async def test_explicit_empty_list_and_deleted_subject(self):
        self.assertEqual(await self.collect(page(0)), [])
        html = page(2).replace(row(1), '<div class="item">该条目已不存在</div>')
        self.assertEqual([r["id"] for r in await self.collect(html)], ["2"])
        self.assertEqual([len(batch) for batch in self.batches], [0, 1])

    async def test_invalid_uid_never_reaches_transport(self):
        for uid in (None, 1, "", ".name", "x.", "x..y", "x/y", "x%2Fy", "//example",
                    "x@host", "x?y", "x#z", "x\n", "x" * 81, "https://example"):
            with self.subTest(uid=uid), self.assertRaises(ValueError):
                await watched.collect(uid, self.batches.append)
        self.transport.assert_not_called()

    async def test_next_page_must_be_same_origin_uid_path_and_position(self):
        for target in (
            "//example.org/other", "https://movie.douban.com.evil.invalid/collect",
            URL.replace(UID, "other"), URL.replace("https:", "http:"),
            URL + "/other", URL.replace("collect", "wish"), URL + "?start=0&start=15",
            URL.replace("movie.douban.com", "login@movie.douban.com"),
        ):
            with self.subTest(target=target), self.assertRaises(ValueError):
                await self.collect(page().replace(URL, target))
        self.assertFalse(self.batches)
        self.sleep.assert_not_awaited()

    async def test_hidden_subject_consumes_slot_without_breaking_offsets(self):
        rows=await self.collect(page(32),page(32,2).replace(row(21),""),page(32,3))
        self.assertEqual(rows.declared,32)
        self.assertEqual(len(rows),31)
        self.assertEqual([r.url.params["start"] for r in self.requests],["0","15","30"])
        self.assertNotIn("21",[r["id"] for r in rows])

    async def test_reject_incomplete_or_inconsistent_paging(self):
        for html in (
            page().replace('class="thispage"', 'class="broken"'),
            page().replace('data-total-page="2"', 'data-total-page="3"'),
            page().replace('>1</span>', '>2</span>'),
            page().replace('start=15', 'start=0'),
            page().replace('class="next"', '').replace('rel="next"', ''),
            page().replace(row(4), row(4)+row(5)),
            page(2).replace('/subject/2/', '/subject/1/'),
            page(1).replace('/subject/1/', '/subject/not-an-id/'),
            page(1).replace("看过", "想看"),
            page(1).replace("rating4-t", "rating1-t rating2-t"),
            page(1).replace("样片 1 / Sample", ""),
        ):
            with self.assertRaises(ValueError):
                await self.collect(html)
        self.assertFalse(self.batches)
        self.sleep.assert_not_awaited()

    async def test_partial_progress_kept_if_later_page_changes_or_disappears(self):
        for html in (page(17, 2), page(16, 2).replace('/subject/16/', '/subject/1/'),
                     page(16, 2).replace(row(16), ""), "安全验证", "异常请求"):
            self.batches.clear()
            with self.assertRaises(ValueError):
                await self.collect(page(), html)
            self.assertEqual([len(batch) for batch in self.batches], [15])

    async def test_no_retry_redirect_or_error_detail_disclosure(self):
        for reply in (
            httpx.Response(302, headers={"Location": URL + "?secret"}),
            httpx.Response(403), httpx.Response(418), httpx.Response(429),
            httpx.Response(500), httpx.ConnectError("secret"),
            httpx.ReadTimeout("secret"), httpx.Response(200, content=b"\xff"),
            "captcha secret", "<html>请登录</html>", page(1) + "安全验证",
        ):
            self.requests.clear()
            with self.assertRaises(ValueError) as failure:
                await self.collect(reply)
            self.assertNotIn("secret", str(failure.exception))
            self.assertNotIn(UID, str(failure.exception))
            self.assertEqual(len(self.requests), 1)
        self.assertFalse(self.batches)
        self.sleep.assert_not_awaited()

    async def test_bounded_response(self):
        with patch.object(watched, "_MAX_BYTES", 20), self.assertRaises(ValueError):
            await self.collect(page(1))
        self.assertFalse(self.batches)

    async def test_page_limit_never_requests_an_extra_page(self):
        self.assertEqual(watched._MAX_PAGES, 100)
        with patch.object(watched, "_MAX_PAGES", 3), self.assertRaises(ValueError):
            await self.collect(page(46), page(46, 2), page(46, 3))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual([len(batch) for batch in self.batches], [15, 30, 45])
        self.assertEqual(self.sleep.await_args_list, [call(3), call(3)])
