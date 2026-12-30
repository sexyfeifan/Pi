"""Freeze a short ordered list of identified public BT sources at opt-in time."""

import asyncio
import re
import unicodedata

from ._download import magnet_ids

MAX_CANDIDATES = 3
_QUALITY = {2160, 1080, 720}
_LANGUAGE = {
    "zh-Hans": r"简中|简体|簡中|簡體|简繁|簡繁|(?:chs|zh[-_]hans)\b",
    "zh-Hant": r"繁中|繁体|繁體|简繁|簡繁|(?:cht|zh[-_]hant)\b",
    "zh-audio": r"国语|國語|普通话|普通話|国配|國配|国粤|國粵|国英|國英|\bmandarin\b",
    "zh-yue": r"粤语|粵語|国粤|國粵|\b(?:cantonese|yue)\b",
    "zh": r"中字|中文字幕|中文|中英|双字|雙字|\b(?:chinese|chi|zho|zh)\b",
    "en": r"英语|英語|英文|英字|中英|国英|國英|\b(?:english|eng)\b",
    "ja": r"日语|日語|日文|\b(?:japanese|jpn)\b",
    "ko": r"韩语|韓語|韩文|韓文|\b(?:korean|kor)\b",
    "de": r"德语|德語|\b(?:german|deu|ger)\b",
    "fr": r"法语|法語|\b(?:french|fra|fre)\b",
    "es": r"西班牙语|西班牙語|\b(?:spanish|spa)\b",
}
_SEASON = re.compile(r"(?<![a-z0-9])(?:s(?:eason)?[ ._-]*)(\d{1,3})(?!\d)|第\s*(\d{1,3})\s*季", re.I)
_EPISODE = re.compile(r"(?<![a-z])(?:ep?(?:isode)?)[ ._-]*(\d{1,4})(?!\d)|第\s*(\d{1,4})\s*[集话話]", re.I)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_RES = re.compile(r"(?<![a-z0-9])(?:(2160|1080|720)[pi]?|4k|uhd)(?![a-z0-9])", re.I)
_RID = re.compile(r"[\w:.-]{1,256}")


def _require(condition):
    if not condition:
        raise ValueError("自动换源条件无效")


def preferences(data):
    _require(isinstance(data, dict) and not data.keys() - {"languages", "qualities", "candidates"})
    langs = data.get("languages", [])
    qualities = data.get("qualities", [2160, 1080])
    rids = data.get("candidates")
    _require(isinstance(langs, list) and len(langs) <= len(_LANGUAGE)
             and all(isinstance(v, str) and v in _LANGUAGE for v in langs))
    _require(isinstance(qualities, list) and 1 <= len(qualities) <= 3
             and all(type(v) is int and v in _QUALITY for v in qualities))
    _require(isinstance(rids, list) and len(rids) <= 20
             and all(isinstance(v, str) and _RID.fullmatch(v) for v in rids))
    return set(langs), set(qualities), list(dict.fromkeys(rids))


def _identity(item, kind):
    title = item.get("title")
    name = item.get("name") or title
    if not all(isinstance(v, str) and 0 < len(v) <= 1024 for v in (title, name)):
        return None
    title, name = (unicodedata.normalize("NFKC", v).casefold() for v in (title, name))
    text = (title + " " + name).replace("_", " ")
    seasons = {int(a or b) for a, b in _SEASON.findall(text)}
    episodes = {int(a or b) for a, b in _EPISODE.findall(text)}
    if len(seasons) > 1 or len(episodes) > 1:
        return None
    if re.search(r"(?:s|e|ep)\d+\s*[-~至]\s*(?:s|e|ep)?\d+|第[零一二三四五六七八九十]+[季集]", text):
        return None
    if (kind == "tv" and not seasons) or (kind == "movie" and (seasons or episodes)):
        return None
    years = {int(y) for y in _YEAR.findall(text)}
    if item.get("year"):
        if not _YEAR.fullmatch(str(item["year"])):
            return None
        years.add(int(item["year"]))
    if len(years) != 1:
        return None
    stem = _YEAR.sub(" ", _EPISODE.sub(" ", _SEASON.sub(" ", title)))
    stem = _RES.split(stem, maxsplit=1)[0]
    stem = re.sub(r"[\[【(](?:中字|国语|粤语|简中|繁中|中英|英文|普通话|chs|cht|eng)[^】\])]*[】\])]", " ", stem)
    stem = re.sub(r"[\W_]+", "", stem)
    if not stem or stem in ("unknown", "未命名", "nas下载"):
        return None
    langs = {code for code, pattern in _LANGUAGE.items() if re.search(pattern, text)}
    if any(code.startswith("zh-") for code in langs):
        langs.add("zh")
    resolutions = {int(m.group(1) or 2160) for m in _RES.finditer(text)}
    if item.get("resolution"):
        if str(item["resolution"]) not in ("2160", "1080", "720"):
            return None
        resolutions.add(int(item["resolution"]))
    quality = next(iter(resolutions)) if len(resolutions) == 1 else None
    return (stem, years, seasons, episodes), langs, quality


def matches(original, candidate, kind, languages, qualities):
    first = _identity(original, kind)
    other = _identity(candidate, kind)
    if not first or not other or first[0] != other[0] or other[2] not in qualities:
        return False
    for key in ("tmdb_id", "douban_id", "imdb_id"):
        if original.get(key) and candidate.get(key) and str(original[key]) != str(candidate[key]):
            return False
    if languages:
        return bool(other[1] & languages)
    return bool(first[1]) and first[1] == other[1]


def digest_of(magnet):
    hashes = [v for v in magnet_ids(magnet) if len(v) == 40]
    return hashes[0] if len(hashes) == 1 else None


async def freeze(state, rid, magnet, kind, options):
    """Resolve before Cue's resource cache expires. Persist no URLs or credentials."""
    languages, qualities, candidates = preferences(options)
    original = await asyncio.to_thread(state.store.resource, rid)
    digest = digest_of(magnet)
    _require(original and digest and original.get("id") == rid)
    known = {digest}
    result = []
    try:
        async with asyncio.timeout(14):
            for key in candidates:
                if key == rid:
                    continue
                row = await asyncio.to_thread(state.store.resource, key)
                if not row or row.get("id") != key or not matches(
                    original, row, kind, languages, qualities
                ):
                    continue
                try:
                    source = await asyncio.to_thread(state.engine.resolve, key)
                    identity = digest_of(source)
                except Exception:  # noqa: BLE001 - a stale search result is not a source
                    continue
                if not identity or identity in known:
                    continue
                if row.get("info_hash") and str(row["info_hash"]).lower() != identity:
                    continue
                known.add(identity)
                result.append({"rid": key, "digest": identity, "title": row["title"][:200]})
                if len(result) == MAX_CANDIDATES:
                    break
    except TimeoutError:
        pass
    return result
