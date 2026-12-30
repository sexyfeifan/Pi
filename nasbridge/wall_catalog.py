"""Bounded public movie and TV metadata for the poster wall. No account data."""

import asyncio
import json
import re
from pathlib import Path

import httpx

SEED = Path(__file__).with_name("wall_seed.json")
DOUBAN_IMAGE = re.compile(
    r"https://img[0-9]{1,2}\.doubanio\.com/view/photo/[sm]_ratio_poster/public/p[0-9]{4,16}\.(?:jpg|webp)"
)
HEADER = {
    "Referer": "https://movie.douban.com/",
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}


def labels(value):
    return list(
        dict.fromkeys(
            w for w in value.split()[:8] if re.fullmatch(r"[\u4e00-\u9fff·]{2,12}", w)
        )
    )


def card(it, kind):
    try:
        title = it["title"].strip()
        img = it["pic"]["large"]
        no = str(it["id"])
        year = int(it["year"])
        if not (
            1888 <= year <= 2100
            and re.fullmatch(r"[0-9]{3,12}", no)
            and DOUBAN_IMAGE.fullmatch(img)
            and re.fullmatch(r"[^<>\x00-\x1f]{1,130}", title)
            and it.get("type") == kind
        ):
            return
        bits = [p.strip() for p in it["card_subtitle"].split("/")]
        if len(bits) < 3 or str(year) not in bits[0]:
            return
        regions, genres = labels(bits[1]), labels(bits[2])
        if not (regions and genres):
            return
        value = (it.get("rating") or {}).get("value")
        return {
            "id": no,
            "title": title,
            "poster": img,
            "kind": kind,
            "year": year,
            "regions": regions,
            "genres": genres,
            "rating": value
            if type(value) in (float, int) and 0 < value <= 10
            else None,
        }
    except (TypeError, ValueError, KeyError, AttributeError):
        return


async def fetch(kind, tag, sort, offset=0):
    if kind not in ("movie", "tv"):
        raise ValueError
    async with (
        httpx.AsyncClient(
            trust_env=False, headers=HEADER, timeout=14, follow_redirects=False
        ) as c,
        c.stream(
            "GET",
            f"https://m.douban.com/rexxar/api/v2/{kind}/recommend",
            params={"start": offset, "count": 100, "tags": tag, "sort": sort},
        ) as r,
    ):
        r.raise_for_status()
        buf = bytearray()
        async for b in r.aiter_bytes(65536):
            buf.extend(b)
            if len(buf) > 4_000_000:
                raise ValueError
        rows = json.loads(buf)["items"]
        return [item for row in rows[:100] if (item := card(row, kind))]


async def expand():
    """Top charts underrepresent nonfiction and family titles. Keep a broad seed."""
    rows = {item["id"]: item for item in json.loads(SEED.read_text())}
    for kind, tag in (
        ("movie", "纪录片"),
        ("tv", "纪录片"),
        ("movie", "儿童"),
        ("movie", "短片"),
    ):
        part = await fetch(kind, tag, "T")
        for it in part:
            if tag in it["genres"]:
                rows[it["id"]] = it
        print(kind, tag, len(rows), flush=True)
        await asyncio.sleep(2.5)
    SEED.write_text(
        json.dumps(list(rows.values()), ensure_ascii=False, separators=(",", ":"))
    )


async def generate():
    rows = {}
    for kind, tag in (("movie", "电影"), ("tv", "电视剧")):
        for sort, n in (("T", 5), ("S", 4), ("U", 1)):
            for page in range(n):
                part = await fetch(kind, tag, sort, page * 100)
                for it in part:
                    rows.setdefault(it["id"], it)
                print(kind, sort, page, len(part), len(rows), flush=True)
                if len(rows) > 50:
                    SEED.write_text(
                        json.dumps(
                            list(rows.values()),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                    )
                await asyncio.sleep(2.5)

    await expand()


if __name__ == "__main__":
    asyncio.run(generate())
