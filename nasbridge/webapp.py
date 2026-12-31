"""Keep Cue's normal middleware, storage, startup, search and Douban sync."""

import asyncio
import ipaddress
import json
import os
import re

import httpx
import uvicorn
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from cinebridge.app import create_app
from cinebridge.core import normalize_magnet

from . import auto_source, library_status
from .config import enabled_engines, private_networks

SOCKET = os.getenv("NAS_SOCKET", "/ipc/nas.sock")
SITE = os.getenv("NAS_HOST", "").strip().lower() or "localhost:8766"
LAN = private_networks(os.getenv("NAS_LAN", ""))


# Pin the host and the direct proxy peer before treating any forwarded
# information as authoritative. Authentication is always done by Pi.
EDGE_HOST = os.getenv("PI_PUBLIC_HOST", "").strip().lower()
EDGE_ORIGIN = "https://" + EDGE_HOST
EDGE_PEER = os.getenv("PI_PROXY_PEER", "").strip()
PROXY_MODE = os.getenv("PI_PROXY_MODE", "cloudflare").strip().lower()


def local_ok(request):
    if any(name in request.headers for name in (
        "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
        "x-real-ip", "true-client-ip", "cf-ray", "cf-connecting-ip",
    )):
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
    except (ValueError, AttributeError):
        return False
    host = request.headers.get("host", "").lower()
    if request.url.path == "/healthz" and request.method == "GET" and peer.is_loopback:
        return host in (SITE, "127.0.0.1:8766", "localhost:8766", "[::1]:8766")
    return host == SITE and any(peer in net for net in LAN)


def edge_ok(request):
    return (
        bool(EDGE_HOST and EDGE_PEER)
        and request.client is not None
        and request.client.host == EDGE_PEER
        and request.headers.get("host", "").lower() == EDGE_HOST
        and request.headers.getlist("x-forwarded-proto") == ["https"]
        and (
            PROXY_MODE == "lucky"
            or (
                PROXY_MODE == "cloudflare"
                and bool(request.headers.get("cf-ray"))
                and bool(request.headers.get("cf-connecting-ip"))
            )
        )
    )


def allowed(request):
    if EDGE_HOST and request.headers.get("host", "").lower() == EDGE_HOST:
        return (
            edge_ok(request)
            and request.headers.get("x-cue-request") == "1"
            and request.headers.get("sec-fetch-site", "same-origin") == "same-origin"
            and request.headers.get(
                "origin", "" if request.method == "POST" else EDGE_ORIGIN
            )
            == EDGE_ORIGIN
            and bool(request.cookies.get("cue_remote_session"))
            and request.app.state.store.verify_remote_session(
                request.cookies["cue_remote_session"]
            )
        )

    if (
        request.headers.get("host", "").lower() != SITE
        or request.headers.get("x-cue-request") != "1"
    ):
        return False
    if request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        return False
    if (
        request.headers.get(
            "origin", "" if request.method == "POST" else "http://" + SITE
        )
        != "http://" + SITE
    ):
        return False
    return local_ok(request)


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


async def command(request, fields, *, required=()):
    if not allowed(request):
        raise HTTPException(403, "请从已授权的页面操作")
    if not request.app.state.nas_engines:
        raise HTTPException(409, "独立模式未启用 NAS 下载")
    if (
        request.headers.get("content-type", "").split(";")[0].strip()
        != "application/json"
        or len(await request.body()) > 24000
    ):
        raise HTTPException(400, "下载请求无效")
    try:
        data = json.loads(await request.body(), object_pairs_hook=unique_fields)
        if (
            not isinstance(data, dict)
            or set(data) - fields
            or not set(required).issubset(data)
            or not all(isinstance(v, str) for k, v in data.items() if k != "auto_source")
            or ("id" in data and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", data["id"]))
            or ("rid" in data and not re.fullmatch(r"[\w:.-]{1,256}", data["rid"]))
        ):
            raise ValueError
        return data
    except (ValueError, RecursionError):
        raise HTTPException(422, "下载请求无效") from None


async def resolve_source(app, data):
    try:
        store = app.state.store
        if "rid" in data:
            item = await asyncio.to_thread(store.resource, data["rid"])
            if not item:
                raise ValueError
            magnet = await asyncio.to_thread(app.state.engine.resolve, data["rid"])
        else:
            item = next(
                (
                    w
                    for w in await asyncio.to_thread(store.watchlist)
                    if w.get("best_magnet") == data["magnet"]
                ),
                None,
            )
            if not item:
                raise ValueError
            magnet = item["best_magnet"]
        magnet, _ = normalize_magnet(magnet)
        title = (
            item.get("title") or data.get("title") or item.get("name") or "NAS 下载"
        )[:200]
        return {"magnet": magnet, "title": title}
    except Exception:  # noqa: BLE001 - keep upstream resolver details private
        raise HTTPException(422, "无法核对当前资源，请刷新片单或重新搜索") from None


async def forward(data=None, *, path="/download"):
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=SOCKET, retries=0),
            base_url="http://worker",
            trust_env=False,
            timeout=95,
        ) as client:
            r = await (
                client.post(path, json=data)
                if data is not None
                else client.get("/tasks")
            )
            if r.status_code not in (200, 409, 422, 429):
                raise ValueError
            payload = r.json()
            if data is None and r.status_code == 200 and isinstance(payload, dict):
                await asyncio.to_thread(library_status.annotate, payload.get("tasks"))
            return JSONResponse(
                payload,
                status_code=r.status_code,
                headers={"Cache-Control": "no-store"},
            )
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, "NAS 下载服务未响应，请先核对任务列表") from None


def attach(app):
    engines = enabled_engines()
    app.state.nas_engines = engines

    @app.middleware("http")
    async def public_gate(request: Request, call_next):
        h = request.headers
        # Never let a misconfigured tunnel turn into a LAN client.
        if len(h.getlist("host")) != 1:
            return JSONResponse({"detail": "域名不匹配"}, status_code=403)
        if not EDGE_HOST or h.get("host", "").lower() != EDGE_HOST:
            if not local_ok(request):
                return JSONResponse({"detail": "请从受信任的局域网入口访问"}, status_code=403)
            return await call_next(request)
        if not EDGE_PEER or not request.client or request.client.host != EDGE_PEER:
            return JSONResponse({"detail": "入口不匹配"}, status_code=403)
        if h.get("x-forwarded-proto") == "http" and request.method in ("GET", "HEAD"):
            return RedirectResponse(EDGE_ORIGIN + "/", status_code=308)
        if not edge_ok(request):
            return JSONResponse(
                {"detail": "请通过受信任的 HTTPS 入口访问"}, status_code=403
            )
        if len(h.getlist("origin")) > 1 or h.get("origin", EDGE_ORIGIN) != EDGE_ORIGIN or (
            request.method not in ("GET", "HEAD", "OPTIONS")
            and h.get("origin") != EDGE_ORIGIN
        ):
            return JSONResponse({"detail": "请从本站操作"}, status_code=403)
        # Keep token-bearing shortcuts and API exceptions internal. Only the
        # login form and its static resources are available before sign-in.
        path = request.url.path
        if path not in (
            "/",
            "/api/auth/login",
            "/static/auth.js",
            "/static/icon.svg",
        ) and not (
            request.cookies.get("cue_remote_session")
            and request.app.state.store.verify_remote_session(
                request.cookies["cue_remote_session"]
            )
        ):
            return JSONResponse(
                {"detail": "请先登录派", "auth_required": True},
                status_code=401,
                headers={"Cache-Control": "private, no-store"},
            )
        response = await call_next(request)
        response.headers["Cache-Control"] = (
            "private, max-age=1800"
            if request.method == "GET" and response.status_code == 200
            and re.fullmatch(r"/api/yingyu/poster/[a-f0-9]{32}", path)
            else "private, no-store"
        )
        response.headers["Strict-Transport-Security"] = "max-age=86400"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.get("/api/nas/tasks")
    async def tasks(request: Request):
        if not allowed(request):
            raise HTTPException(403, "请从已授权的页面操作")
        if not engines:
            return JSONResponse(
                {"engines": [], "ready": {}, "tasks": []}, headers={"Cache-Control": "no-store"}
            )
        return await forward()

    @app.post("/api/nas/download")
    async def download(request: Request):
        data = await command(request, {"rid", "title", "magnet", "kind", "downloader", "auto_source"})
        kind = data.get("kind", "movie")
        engine = data.get("downloader", "auto")
        if (
            ("rid" in data) == ("magnet" in data)
            or ("auto_source" in data and "rid" not in data)
            or kind not in ("movie", "tv")
            or engine not in ("auto", *engines)
        ):
            raise HTTPException(422, "下载请求无效")
        try:
            if "auto_source" in data:
                auto_source.preferences(data["auto_source"])
            source = await resolve_source(app, data)
            if "auto_source" in data:
                source["auto_candidates"] = await auto_source.freeze(
                    app.state, data["rid"], source["magnet"], kind, data["auto_source"]
                )
        except (TypeError, ValueError, KeyError):
            raise HTTPException(422, "无法核对自动换源条件，请重新搜索") from None
        if "rid" in data:
            source["rid"] = data["rid"]
        return await forward({**source, "kind": kind, "downloader": engine})

    @app.post("/api/nas/switch")
    async def switch(request: Request):
        data = await command(request, {"id"}, required=("id",))
        if len(engines) != 2:
            raise HTTPException(409, "当前模式未启用第二个下载器")
        return await forward(data, path="/switch")

    @app.post("/api/nas/replace")
    async def replace(request: Request):
        data = await command(
            request, {"id", "rid", "downloader"}, required=("id", "rid")
        )
        if "downloader" in data and data["downloader"] not in engines:
            raise HTTPException(422, "下载请求无效")
        source = await resolve_source(app, data)
        return await forward({**data, **source}, path="/replace")

    @app.post("/api/nas/delete-preview")
    async def delete_preview(request: Request):
        data = await command(request, {"id"}, required=("id",))
        return await forward(data, path="/delete-preview")

    @app.post("/api/nas/delete")
    async def delete(request: Request):
        data = await command(
            request, {"id", "confirmation"}, required=("id", "confirmation")
        )
        if not re.fullmatch(r"[a-f0-9]{64}", data["confirmation"]):
            raise HTTPException(422, "删除确认无效，请重新核对任务")
        return await forward(data, path="/delete")

    from . import yingyu

    yingyu.attach(app, allowed)
    return app


if __name__ == "__main__":
    uvicorn.run(
        attach(create_app()),
        host="0.0.0.0",
        port=8766,
        proxy_headers=False,
        access_log=False,
    )
