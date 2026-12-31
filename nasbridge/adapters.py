"""Independent Docker Thunder / Motrix adapters for the local Cue bridge."""

import asyncio
import os
import re
from pathlib import PurePosixPath

import httpx

from ._download import (
    AdapterError,
    Conflict,
    Rejected,
    Uncertain,
    check,
    counter,
    magnet_ids,
    number,
    path_of,
)
from ._motrix import Motrix, _identity, _incomplete, _magnet_metadata_snapshot, _path_key, _peer_paths
from ._thunder import Thunder, _exclusive_path, _phase
from .config import enabled_engines

__all__ = [
    "AdapterError",
    "Conflict",
    "Rejected",
    "Uncertain",
    "poll",
    "pause_owned",
    "probe",
    "submit",
    "thunder_source",
]


async def _call(kind: str, operation: str, *args, directory=None, subdir=None):
    client = None
    try:
        impl = {"thunder": Thunder, "motrix": Motrix}.get(kind)
        if not impl or kind not in enabled_engines():
            raise AdapterError("不支持此下载器")
        async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as transport:
            client = impl(kind, transport)
            if operation == "submit":
                if subdir is not None:
                    if not isinstance(subdir, str) or not re.fullmatch(
                        r"retry-[0-9a-f]{32}", subdir
                    ):
                        raise Rejected("独立下载目录名称无效")
                    client.root = client.root / subdir
                (magnet,) = args
                if not magnet_ids(magnet):
                    raise Rejected("磁力链接无效或包含冲突的资源标识")
                # Distinguish a preflight timeout from a lost submission receipt.
                async with asyncio.timeout(42):
                    return await client.submit("magnet:?" + magnet[8:])
            if operation == "probe":
                return await client.probe()
            if directory is not None:
                # Only the server-side record may specify a former save directory.
                client.root = path_of(directory)
            if operation == "deletion_info":
                return await client.deletion_info(*args)
            if operation == "recovery_info":
                return await client.recovery_info(*args)
            if operation == "pause_owned":
                return await _pause_owned(client, *args)
            if operation == "delete_owned":
                return await client.delete_owned(*args)
            if operation == "check_claims":
                return await _check_claims(client, *args)
            if operation == "source":
                return await client.source(*args)
            return await client.poll(*args)
    except (Uncertain, Conflict, Rejected):
        raise
    except Exception as exc:  # noqa: BLE001 - any post-send failure is ambiguous
        # Unexpected errors after dispatch include timeout, truncated JSON,
        # unknown success receipts and connection close failures.
        if operation == "submit" and client is not None and client.sent:
            raise Uncertain("未能确认投递结果，请先在下载器核对，勿重复提交") from None
        message = str(exc) if isinstance(exc, AdapterError) else "下载器连接或响应异常"
        if operation == "submit":
            raise Rejected(message) from None
        raise AdapterError(message) from None


async def probe(kind: str) -> dict:
    """Check the configured destination without creating any task or directory."""
    return await _call(kind, "probe")


async def submit(kind: str, magnet: str, *, subdir: str | None = None) -> str:
    """Only Rejected is safe to fail over. The caller creates retry directories."""
    return await _call(kind, "submit", magnet, subdir=subdir)


async def thunder_source(
    remote_id: str, digest: str, *, directory: str | None = None
) -> str:
    """Read a verified magnet for internal handoff only. Never log or expose it."""
    return await _call("thunder", "source", remote_id, digest, directory=directory)


async def poll(kind: str, remote_id: str, *, directory: str | None = None) -> dict:
    """Return relative file paths only for confirmed, completed payloads."""
    return await _call(kind, "poll", remote_id, directory=directory)


async def deletion_info(kind, remote_id, digest, *, directory=None):
    return await _call(kind, "deletion_info", remote_id, digest, directory=directory)


async def recovery_info(kind, remote_id, digest, saved, total, *, directory=None):
    return await _call(
        kind, "recovery_info", remote_id, digest, saved, total, directory=directory
    )


async def pause_owned(kind, remote_id, digest, downloaded, total, *, directory=None):
    """Called only by the opt-in stall policy. Never delete, resume or retry."""
    return await _call(
        kind, "pause_owned", remote_id, digest, downloaded, total, directory=directory
    )


async def _pause_owned(client, task_id, digest, downloaded, total):
    check(
        isinstance(digest, str) and re.fullmatch("[a-f0-9]{40}", digest)
        and type(downloaded) is int and type(total) is int and 0 <= downloaded < total
    )
    if client.kind == "thunder":
        task, fields = await client._scoped_task(task_id)
        record = client._deletion_record(task, task_id, digest)
        check(
            _phase(task) in ("RUNNING", "DOWNLOADING")
            and record["total"] == total and counter(fields.get("checked_size")) == downloaded
            and number(fields.get("speed", task.get("speed"))) == 0
        )
        reply = await client._api(
            "POST", "/method/patch/drive/v1/task",
            body={"space": client.space, "id": task_id, "type": task["type"],
                  "set_params": {"spec": '{"phase":"pause"}'}},
        )
        check(reply.get("ok") is not False)
        after, fields = await client._scoped_task(task_id)
        check(
            client._deletion_record(after, task_id, digest) == {**record, "status": "paused"}
            and counter(fields.get("checked_size")) == downloaded
        )
        return
    task = await client._task_detail(task_id)
    instance = _identity(task, digest, client.root)
    if _magnet_metadata_snapshot(task):
        task = await client._followed_payload(task)
        instance = _identity(task, digest, client.root)
    check(
        _incomplete(task, instance) == "downloading"
        and counter(task.get("downloadedBytes")) == downloaded
        and counter(task.get("totalBytes")) == total
        and number(task.get("downloadSpeed")) == 0
    )
    reply = await client._rpc("command", "pauseTask", task["id"])
    check(isinstance(reply, dict) and reply.get("ok") is True)
    after = await client._task_detail(task["id"])
    updated = _identity(after, digest, client.root)
    check(
        _incomplete(after, updated) == "paused"
        and after["engineTaskId"] == task["engineTaskId"]
        and counter(after.get("downloadedBytes")) == downloaded
        and counter(after.get("totalBytes")) == total
    )


async def delete_owned(kind, remote_id, digest, expected, *, directory=None):
    return await _call(
        kind, "delete_owned", remote_id, digest, expected, directory=directory
    )


async def _check_claims(client, target):
    msg = "另一下载器正在使用相同位置，未清理"
    if client.kind == "thunder":
        await client._device()
        async for other in client._tasks():
            _exclusive_path(other, target)
            _exclusive_path(other, PurePosixPath(str(target) + ".aria2"))
    else:
        tasks = await client._rpc("query", "listTasks")
        check(isinstance(tasks, list))
        claims = [_path_key(target), _path_key(str(target) + ".xltd")]
        for other in tasks:
            if other.get("status") == "removed":
                continue
            check(
                other.get("saveDir")
                and not _path_key(other["saveDir"]).startswith(tuple(claims)),
                msg,
            )
            for path in _peer_paths(other):
                key = _path_key(path)
                check(
                    not any(key.startswith(c) or c.startswith(key) for c in claims), msg
                )


async def check_peer(kind, info, *, directory=None):
    """The two downloaders mount the same incoming folder at different roots."""
    roots = {
        "motrix": PurePosixPath("/downloads"),
        "thunder": PurePosixPath("/downloads/Movies"),
    }
    origin = roots[kind]
    configured = path_of(os.environ[kind.upper() + "_DIR"])
    check(configured == origin / "Cue", "下载目录已变更，无法安全清理")
    root = path_of(directory) if directory else configured
    check(root.is_relative_to(configured) or (kind == "motrix" and root == origin))
    dedicated = re.fullmatch("retry-[a-f0-9]{32}", root.name)
    if info["empty"] and not dedicated:
        return
    peer = "motrix" if kind == "thunder" else "thunder"
    if peer not in enabled_engines():
        return
    target = (
        roots[peer] / root.relative_to(origin) / path_of(info["name"], absolute=False)
    )
    if dedicated:
        target = target.parent
    await _call(peer, "check_claims", target)
