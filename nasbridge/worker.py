"""Local downloader API on a Unix socket. No listening TCP port."""

import asyncio
import contextlib
import os
import socket
import tempfile
import time
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auto_source import MAX_CANDIDATES
from .config import enabled_engines
from .jobs import Declined, Jobs
from .publish import publish


def storage_check(base):
    # Verify hard links and atomic publication outside the watched tree.
    if (
        len({(base / path).stat().st_dev for path in ("", "incoming/Cue", "ready")})
        != 1
    ):
        raise RuntimeError("下载与交接目录不在同一文件系统")
    with tempfile.TemporaryDirectory(prefix=".cue-check-", dir=base) as d:
        root = Path(d)
        (root / "incoming/Cue").mkdir(parents=True)
        (root / "ready").mkdir()
        sample = root / "incoming/Cue/StorageCheck.mkv"
        sample.write_bytes(b"cue-storage-check")
        if publish(root, "preflight", [sample.name]) != 1 or not sample.samefile(
            root / "ready/StorageCheck" / sample.name
        ):
            raise RuntimeError("硬链接自检失败")
    print("本地硬链接与原子交接自检通过", flush=True)


ResourceId = Annotated[str, Field(max_length=256, pattern=r"^[\w:.-]+$")]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Source(Command):
    magnet: str = Field(max_length=16384)
    title: str = Field(max_length=200)


class FrozenCandidate(Command):
    rid: ResourceId
    digest: str = Field(pattern=r"^[a-f0-9]{40}$")
    title: str = Field(min_length=1, max_length=200)


class Order(Source):
    rid: ResourceId | None = None
    downloader: str
    kind: str
    auto_candidates: list[FrozenCandidate] | None = Field(default=None, max_length=MAX_CANDIDATES)


class Switch(Command):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")


class Replacement(Switch, Source):
    rid: ResourceId
    downloader: Literal["thunder", "motrix"] | None = None

    @field_validator("downloader")
    @classmethod
    def explicit_downloader(cls, value):
        if value is None:
            raise ValueError("下载器名称无效")
        return value


class Deletion(Switch):
    confirmation: str = Field(pattern=r"^[a-f0-9]{64}$")


def build(jobs):
    engines = enabled_engines()

    @contextlib.asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(jobs.run())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            jobs.db.close()

    api = FastAPI(lifespan=lifespan, docs_url=None, openapi_url=None, redoc_url=None)

    @api.middleware("http")
    async def require_downloaders(request, call_next):
        if request.method == "POST" and not engines:
            return JSONResponse({"detail": "独立模式未启用 NAS 下载"}, status_code=409)
        return await call_next(request)

    @api.exception_handler(RequestValidationError)
    async def invalid_request(_, exc):
        # FastAPI's default response includes raw rejected inputs, including magnets.
        return JSONResponse({"detail": "下载请求无效"}, status_code=422)

    @api.exception_handler(Declined)
    async def declined(_, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @api.get("/healthz")
    async def health():
        if time.monotonic() - jobs.last_tick > 125:
            raise HTTPException(503, "巡检延迟")
        jobs.storage()
        return {"ok": True}

    @api.get("/tasks")
    async def tasks():
        return {"engines": list(engines), "ready": jobs.ready, "tasks": jobs.tasks()}

    @api.post("/download")
    async def download(data: Order):
        if data.downloader not in ("auto", *engines):
            raise HTTPException(422, "此下载器未启用")
        args = (data.magnet, data.title, data.downloader, data.kind)
        if data.auto_candidates is not None:
            if not data.rid:
                raise HTTPException(422, "自动换源缺少原始资源")
            return await jobs.submit(
                *args, source_rid=data.rid,
                auto_candidates=[row.model_dump() for row in data.auto_candidates],
            )
        if data.rid is not None:
            return await jobs.submit(*args, source_rid=data.rid)
        return await jobs.submit(*args)

    @api.post("/switch")
    async def switch(data: Switch):
        if len(engines) != 2:
            raise HTTPException(409, "当前模式未启用第二个下载器")
        return await jobs.switch(data.id)

    @api.post("/replace")
    async def replace(data: Replacement):
        args = (data.id, data.rid, data.magnet, data.title)
        if data.downloader is not None:
            if data.downloader not in engines:
                raise HTTPException(422, "此下载器未启用")
            return await jobs.replace(*args, downloader=data.downloader)
        return await jobs.replace(*args)

    @api.post("/delete-preview")
    async def delete_preview(data: Switch):
        return await jobs.delete_preview(data.id)

    @api.post("/delete")
    async def delete(data: Deletion):
        return await jobs.delete(data.id, data.confirmation)

    return api


def main():
    if not enabled_engines():
        raise SystemExit("独立模式无需下载服务")
    os.umask(0o077)
    jobs = Jobs(Path("/state"), Path("/movies"))
    jobs.storage()
    storage_check(jobs.base)
    path = Path(os.getenv("NAS_SOCKET", "/ipc/nas.sock"))
    if path.is_socket():
        path.unlink()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(str(path))
        os.chown(path, -1, os.getgid())
        path.chmod(0o660)
        sock.listen(128)
        config = uvicorn.Config(
            build(jobs),
            proxy_headers=False,
            access_log=False,
            timeout_graceful_shutdown=65,
        )
        uvicorn.Server(config).run(sockets=[sock])


if __name__ == "__main__":
    main()
