"""Read the public 看过 list for the UID supplied by Cue's subscription store."""

import asyncio
import re
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

_ORIGIN = "https://movie.douban.com"
_PAGE_SIZE = 15
_MAX_PAGES = 100
_MAX_BYTES = 3 * 1024 * 1024
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": _ORIGIN + "/",
}
_INVALID = "豆瓣看过页面无法完整读取，请稍后再试"
_BLOCKED = "豆瓣限制访问或要求验证，已停止读取，请稍后再试"
_PAGINATION = "豆瓣看过分页不完整或已变化，已停止读取"

_REGIONS = frozenset(
    [
        "中国大陆",
        "中国香港",
        "中国台湾",
        "中国澳门",
        "美国",
        "英国",
        "日本",
        "韩国",
        "法国",
        "德国",
        "意大利",
        "西班牙",
        "俄罗斯",
        "澳大利亚",
        "印度",
        "加拿大",
        "泰国",
        "新加坡",
        "瑞典",
        "瑞士",
        "挪威",
        "丹麦",
        "冰岛",
        "芬兰",
        "荷兰",
        "比利时",
        "奥地利",
        "波兰",
        "捷克",
        "爱尔兰",
        "葡萄牙",
        "希腊",
        "匈牙利",
        "乌克兰",
        "罗马尼亚",
        "保加利亚",
        "塞尔维亚",
        "克罗地亚",
        "斯洛伐克",
        "斯洛文尼亚",
        "爱沙尼亚",
        "拉脱维亚",
        "立陶宛",
        "卢森堡",
        "塞浦路斯",
        "新西兰",
        "墨西哥",
        "巴西",
        "阿根廷",
        "秘鲁",
        "智利",
        "哥伦比亚",
        "乌拉圭",
        "古巴",
        "委内瑞拉",
        "玻利维亚",
        "厄瓜多尔",
        "以色列",
        "伊朗",
        "伊拉克",
        "土耳其",
        "巴勒斯坦",
        "黎巴嫩",
        "约旦",
        "卡塔尔",
        "阿联酋",
        "沙特阿拉伯",
        "阿富汗",
        "巴基斯坦",
        "尼泊尔",
        "不丹",
        "孟加拉国",
        "斯里兰卡",
        "哈萨克斯坦",
        "菲律宾",
        "印度尼西亚",
        "马来西亚",
        "越南",
        "老挝",
        "柬埔寨",
        "缅甸",
        "蒙古",
        "朝鲜",
        "南非",
        "埃及",
        "摩洛哥",
        "突尼斯",
        "阿尔及利亚",
        "尼日利亚",
        "肯尼亚",
        "塞内加尔",
        "苏联",
        "西德",
        "东德",
        "捷克斯洛伐克",
        "南斯拉夫",
    ]
)
_ALIASES = {
    "大陆": "中国大陆",
    "香港": "中国香港",
    "澳门": "中国澳门",
    "台湾": "中国台湾",
}
_GENRES = frozenset(
    [
        "剧情",
        "喜剧",
        "动作",
        "爱情",
        "科幻",
        "动画",
        "悬疑",
        "惊悚",
        "恐怖",
        "犯罪",
        "同性",
        "音乐",
        "歌舞",
        "传记",
        "历史",
        "战争",
        "西部",
        "奇幻",
        "冒险",
        "灾难",
        "武侠",
        "古装",
        "运动",
        "黑色电影",
        "纪录片",
        "短片",
        "家庭",
        "儿童",
        "戏曲",
        "真人秀",
        "脱口秀",
        "情色",
    ]
)


def _labels(intro):
    year, regions, genres = None, [], []
    for part in intro.split("/"):
        value = part.strip()
        if year is None:
            date = re.match(r"^([0-9]{4})(?:$|[-.年(（\s])", value)
            if date and 1888 <= int(date[1]) <= 2100:
                year = int(date[1])
        region = _ALIASES.get(value, value)
        if region in _REGIONS and region not in regions:
            regions.append(region)
        if value in _GENRES and value not in genres:
            genres.append(value)
    return year, regions, genres


def _record(item):
    anchor = item.select_one('.title a[href*="/subject/"]')
    if not anchor:
        # Count an explicit unavailable subject as a page slot, never as a movie.
        if re.search(
            r"条目不存在|条目已删除|该条目已不存在|条目不可见",
            item.get_text(strip=True),
        ):
            return None
        raise ValueError(_INVALID)
    match = re.fullmatch(
        r"(?:https://movie\.douban\.com)?/subject/([1-9][0-9]{0,15})/?(?:[?#].*)?",
        anchor["href"],
    )
    title = (
        " ".join(anchor.get_text(" ", strip=True).split()).split(" / ", 1)[0].strip()
    )
    if (
        not match
        or not title
        or len(title) > 200
        or re.search(r"[<>\x00-\x1f\x7f]", title)
    ):
        raise ValueError(_INVALID)
    intro = item.select_one(".intro")
    year, regions, genres = _labels(intro.get_text(" ", strip=True) if intro else "")
    ratings = [n for n in range(1, 6) if item.select_one(f".rating{n}-t")]
    if len(ratings) > 1:
        raise ValueError(_INVALID)
    return {
        "id": match[1],
        "title": title,
        "year": year,
        "rating": ratings[0] if ratings else None,
        "regions": regions,
        "genres": genres,
    }


def _check_next(href, url, offset):
    # Treat next as a consistency check only. Never send a request to a URL
    # supplied by the page, including extra filters or tracking parameters.
    try:
        link = urlsplit(urljoin(url, href))
        starts = parse_qs(link.query, keep_blank_values=True, max_num_fields=24).get(
            "start"
        )
    except ValueError:
        raise ValueError(_PAGINATION) from None
    if (
        link.scheme != "https"
        or link.netloc != "movie.douban.com"
        or link.path != urlsplit(url).path
        or starts != [str(offset)]
    ):
        raise ValueError(_PAGINATION)


def _page(html, url, page, total):
    if re.search(
        r"captcha|安全验证|异常请求|访问豆瓣的方式有点像机器人", html, re.IGNORECASE
    ):
        raise ValueError(_BLOCKED)
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find("h1") or soup.find("title")
    count = re.search(
        r"看过.*?[（(]\s*([0-9]{1,8})\s*[)）]",
        heading.get_text(" ", strip=True) if heading else "",
    )
    if not count:
        raise ValueError(_INVALID)
    declared = int(count[1])
    if total is not None and declared != total:
        raise ValueError(_PAGINATION)
    pages = max(1, (declared + _PAGE_SIZE - 1) // _PAGE_SIZE)
    current = soup.select_one(".paginator .thispage")
    if current is not None:
        if current.get_text(strip=True) != str(page) or current.get(
            "data-total-page"
        ) != str(pages):
            raise ValueError(_PAGINATION)
    elif pages > 1:
        raise ValueError(_PAGINATION)
    links = soup.select('.next a[href], a[rel="next"][href]')
    if len(links) != int(page < pages):
        raise ValueError(_PAGINATION)
    if links:
        _check_next(links[0]["href"], url, page * _PAGE_SIZE)
    items = soup.select(".grid-view .item, .list-view .item") or soup.select(".item")
    expected = min(_PAGE_SIZE, declared - (page - 1) * _PAGE_SIZE)
    # Hidden entries still consume a slot. A verified "next" offset is
    # independent of how many entries on this particular page are public.
    if len(items) > expected or (expected > 0 and not items):
        raise ValueError(_PAGINATION)
    return (
        [record for item in items if (record := _record(item))],
        declared,
        bool(links),
    )


async def _read(transport, url, offset):
    # Direct transport has no cookie jar, proxy discovery, redirects or URL logging.
    request = httpx.Request(
        "GET",
        url,
        params={
            "start": offset,
            "sort": "time",
            "rating": "all",
            "filter": "all",
            "mode": "grid",
        },
        headers=_HEADERS,
        extensions={"timeout": httpx.Timeout(15, connect=6).as_dict()},
    )
    try:
        async with asyncio.timeout(25):
            response = await transport.handle_async_request(request)
            try:
                if response.status_code in (403, 418, 429):
                    raise ValueError(_BLOCKED)
                if response.status_code != 200:
                    raise ValueError(_INVALID)
                body = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    body.extend(chunk)
                    if len(body) > _MAX_BYTES:
                        raise ValueError(_INVALID)
                return body.decode("utf-8")
            finally:
                await response.aclose()
    except (httpx.HTTPError, UnicodeError, TimeoutError):
        raise ValueError(_INVALID) from None


class PublicRows(list):
    """Return the visible rows and the separate header count, without hidden entries."""

    def __init__(self, rows, declared):
        super().__init__(rows)
        self.declared = declared


async def collect(uid, progress) -> list[dict]:
    """The caller resolves the bound user ID. Report only complete pages."""
    if (
        not isinstance(uid, str)
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", uid)
        or uid.startswith(".")
        or uid.endswith(".")
        or ".." in uid
    ):
        raise ValueError("豆瓣用户 ID 格式不正确")
    url = f"{_ORIGIN}/people/{uid}/collect"
    records, seen, total = [], set(), None
    async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport:
        for page in range(1, _MAX_PAGES + 1):
            if page > 1:
                await asyncio.sleep(3)
            html = await _read(transport, url, (page - 1) * _PAGE_SIZE)
            batch, total, more = _page(html, url, page, total)
            for record in batch:
                if record["id"] in seen:
                    raise ValueError(_PAGINATION)
                seen.add(record["id"])
            records.extend(batch)
            progress(list(records))
            if not more:
                return PublicRows(records, total)
    raise ValueError("豆瓣看过超过 100 页，未读取完整")
