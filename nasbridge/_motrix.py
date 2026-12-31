"""Motrix Server operator RPC and magnet metadata handoff."""

import base64
import re
import unicodedata
from urllib.parse import quote

from ._download import (
    AdapterError,
    Conflict,
    Downloader,
    Rejected,
    Uncertain,
    below,
    check,
    magnet_ids,
    mapping,
    path_of,
    token_file,
)
from ._download import number as _number

_PENDING = {
    "queued": "queued",
    "fetching_metadata": "queued",
    "metadata_ready": "paused",
    "downloading": "downloading",
    "finalizing": "downloading",
    "paused": "paused",
}
_TASK_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_BT_HASH = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE)


def _bt_info_hash(task: dict) -> str | None:
    value = task.get("infoHash")
    return (
        value.lower() if isinstance(value, str) and _BT_HASH.fullmatch(value) else None
    )


def _single_bt_instance(task: dict) -> dict:
    rows = task.get("instances")
    if not isinstance(rows, list) or len(rows) != 1:
        return {}
    instance = rows[0]
    if isinstance(instance, dict) and instance.get("phase") == "bt_download":
        return instance
    return {}


def _magnet_metadata_snapshot(task: dict) -> bool:
    """Identify the direct magnet's metadata snapshot, including after restart."""
    instance = _single_bt_instance(task)
    total = _number(task.get("totalBytes"))
    engine_id = task.get("engineTaskId")
    pending_payload = (
        task.get("status") in {"downloading", "finalizing", "completed"}
        and instance.get("status") == "queued"
    )
    retired_metadata = (
        task.get("status") == "error"
        and instance.get("status") == "error"
        and "errorCode" in task
        and task["errorCode"] is None
        and _number(task.get("metadataProgress")) == 0
        and isinstance(engine_id, str)
        and bool(engine_id)
        and instance.get("gid") == engine_id
    )
    return (
        task.get("kind") == "bt"
        and task.get("type") == "magnet"
        and (pending_payload or retired_metadata)
        and _number(task.get("progress")) == 1
        and total is not None
        and total > 0
        and total == _number(task.get("downloadedBytes"))
        and instance.get("motrixId") == task["id"]
        and _number(instance.get("totalBytes")) == 0
        and _number(instance.get("downloadedBytes")) == 0
    )


def _same_bt_payload(candidate: dict, parent: dict, info_hash: str) -> bool:
    return (
        candidate.get("id") != parent["id"]
        and candidate.get("kind") == "bt"
        and candidate.get("type") == "bt"
        and _bt_info_hash(candidate) == info_hash
        and candidate.get("saveDir") == parent["saveDir"]
    )


def _is_adopted_payload(candidate: dict, parent: dict) -> bool:
    instance = _single_bt_instance(candidate)
    engine_id = candidate.get("engineTaskId")
    return (
        isinstance(engine_id, str)
        and bool(engine_id)
        and engine_id != parent.get("engineTaskId")
        and instance.get("gid") == engine_id
        and instance.get("instanceId") == f"adopted:{engine_id}"
        and instance.get("motrixId") in ("", candidate.get("id"))
        and (_number(candidate.get("totalBytes")) or 0) > 0
    )


def _metadata_in_progress(task: dict) -> bool:
    if task.get("status") in {"fetching_metadata", "metadata_ready"}:
        return True
    if any(
        isinstance(row, dict) and row.get("phase") == "magnet_metadata_resolution"
        for row in (task.get("instances") or [])
    ):
        return True
    if task.get("kind") != "bt" or task.get("type") != "magnet":
        return False
    name = task.get("name")
    if isinstance(name, str) and name.lstrip().lower().startswith("[metadata]"):
        return True
    return (
        bool(_single_bt_instance(task))
        and not task.get("finalName")
        and task.get("diskPath") in (None, "", task.get("saveDir"))
        and task.get("finalPath") in (None, "", task.get("saveDir"))
    )


def _control_in_progress(task: dict) -> bool:
    return (
        bool(task.get("storageOperation"))
        or task.get("status") == "finalizing"
        or task.get("transitionPhase") not in (None, "idle")
    )


def _files(data, task, root):
    check(
        isinstance(data, list) and data and all(isinstance(row, dict) for row in data),
        "Motrix 未返回完整的文件列表",
    )
    final = path_of(task.get("finalPath") or str(root))
    check(final.is_relative_to(root), "Motrix 最终路径超出下载目录")
    disk = task.get("diskPath")
    if disk:
        check(path_of(disk).is_relative_to(root), "Motrix 下载位置与投递目录不一致")
    layouts = [
        mapping(mapping(row.get("payload")).get("btStorageLayout"))
        for row in (task.get("instances") or [])
        if isinstance(row, dict)
    ]
    flags = {layout["multiFile"] for layout in layouts if "multiFile" in layout}
    check(len(flags) <= 1 and all(isinstance(flag, bool) for flag in flags))
    multi = next(iter(flags), None)
    selected = [
        row
        for row in data
        if row.get("selected") is not False and _number(row.get("size")) != 0
    ]
    check(multi is not False or len(selected) == 1)
    paths = []
    for row in selected:
        raw = row.get("path")
        check(isinstance(raw, str))
        if raw.startswith("/"):
            output = path_of(raw)
            check(output.is_relative_to(final), "Motrix 文件不属于本任务")
        else:
            relative = path_of(raw, absolute=False)
            if final == root:
                output = root / relative
            elif len(selected) == 1 and (
                multi is False or (multi is None and relative.name == final.name)
            ):
                output = final
            else:
                output = final / relative
        if multi is False and final != root:
            check(output == final)
        if multi is True and final != root:
            check(output != final)
        paths.append(below(output, root))
    return paths


def _retired_receipt(task, root):
    # After a restart Motrix can retain the task totals but discard its per-file list.
    path = path_of(task.get("finalPath"))
    count = task.get("fileCount")
    size = task.get("totalBytes")
    digest = _bt_info_hash(task)
    check(
        task.get("status") == "completed"
        and digest
        and path.parent == root
        and path == path_of(task.get("diskPath"))
        and path.name == task.get("finalName")
        and task.get("progress") == 1
        and type(count) is int
        and 0 < count <= 512
        and type(size) is int
        and size > 0
        and task.get("sizeWhenDone") == task.get("downloadedBytes") == size,
        "Motrix 完成记录缺少可验证的文件清单",
    )
    return {"name": path.name, "count": count, "size": size, "digest": digest}


_REMOVABLE = {
    "queued": "queued",
    "fetching_metadata": "queued",
    "paused": "paused",
    "downloading": "downloading",
    "error": "error",
}
_OWNERSHIP = "Motrix 任务身份、目录或文件归属无法确认，未移除"
_BUSY = "Motrix 任务已完成、正在整理或状态变化，未移除"


def _identity(task, digest, root):
    """Validate one owned BT engine, never a shared root or a migration record."""
    check(
        isinstance(task, dict)
        and task.get("kind") == "bt"
        and task.get("type") in ("bt", "magnet")
        and path_of(task.get("saveDir")) == root
        and _bt_info_hash(task) == digest,
        _OWNERSHIP,
    )
    instance = _single_bt_instance(task)
    gid = task.get("engineTaskId")
    payload = instance.get("payload", {})
    check(
        isinstance(gid, str)
        and gid
        and instance.get("gid") == gid
        and (
            instance.get("motrixId") == task["id"]
            or (
                instance.get("motrixId") == ""
                and instance.get("instanceId") == f"adopted:{gid}"
            )
        )
        and isinstance(payload, dict)
        and not any(k in payload for k in ("legacyImport", "legacyBtActivation"))
        and not payload.get("btOutputReservation")
        and not payload.get("btOutputReservations"),
        _OWNERSHIP,
    )
    check(not _control_in_progress(task) and not _control_in_progress(instance), _BUSY)
    return instance


def _incomplete(task, instance):
    state = _REMOVABLE.get(task.get("status"))
    check(state and instance.get("status") in _REMOVABLE, _BUSY)
    progress = _number(task.get("progress"))
    check(progress is not None and progress < 1, _BUSY)
    for record in (task, instance):
        done = _number(record.get("downloadedBytes"))
        for field in ("totalBytes", "sizeWhenDone"):
            total = _number(record.get(field))
            if total and done is not None:
                check(done < total, _BUSY)
    return state


def _empty_metadata(task, instance, root, digest):
    """A direct magnet may temporarily report its own hash as a single file."""
    count = task.get("fileCount")
    check(
        task.get("type") == "magnet"
        and task.get("status") == "fetching_metadata"
        and not task.get("diskPath")
        and not task.get("finalName")
        and not instance.get("diskPath")
        and path_of(task.get("finalPath")) == root
        and type(count) is int
        and count in (0, 1)
        and _number(task.get("progress")) == 0
        and all(
            _number(record.get(key)) == 0
            for record in (task, instance)
            for key in ("downloadedBytes", "totalBytes")
        ),
        _OWNERSHIP,
    )
    if count == 1:
        uris = task.get("uris")
        check(
            all(
                isinstance(task.get(k), str) and task[k].lower() == digest
                for k in ("name", "filename")
            )
            and isinstance(uris, list)
            and len(uris) == 1
            and digest in magnet_ids(uris[0]),
            _OWNERSHIP,
        )


def _manifest(task, instance, root, rows):
    """Motrix returns container-relative paths for BT and a basename for one file."""
    disk = path_of(task.get("diskPath"))
    check(
        disk.parent == root
        and disk.name == task.get("finalName")
        and not disk.name.startswith(".")
        and disk == path_of(task.get("finalPath")) == path_of(instance.get("diskPath")),
        _OWNERSHIP,
    )
    check(
        isinstance(rows, list)
        and 0 < len(rows) <= 2048
        and type(task.get("fileCount")) is int
        and len(rows) == task["fileCount"],
        "Motrix 未返回可核对的完整文件清单",
    )
    layout = mapping(instance.get("payload")).get("btStorageLayout")
    multi = None
    if layout is not None:
        check(
            isinstance(layout, dict)
            and layout.get("strategy") == "direct"
            and layout.get("version") == 2
            and layout.get("finalized") is False,
            _OWNERSHIP,
        )
        multi = layout.get("multiFile")
        check(multi is None or isinstance(multi, bool), _OWNERSHIP)
    paths = []
    for row in rows:
        check(isinstance(row, dict) and row.get("selected") is True, _OWNERSHIP)
        raw = row.get("path")
        rel = path_of(raw, absolute=False)
        check(str(rel) == raw and ":" not in raw, _OWNERSHIP)
        paths.append(raw)
    if multi is None:
        # Direct magnets may have no BT layout until the metadata is resolved.
        multi = len(paths) > 1 or "/" in paths[0]
        check(multi or paths == [disk.name], _OWNERSHIP)
    if not multi:
        check(paths == [disk.name], _OWNERSHIP)
    identities = {unicodedata.normalize("NFC", value).casefold() for value in paths}
    check(len(identities) == len(paths), _OWNERSHIP)
    for value in identities:
        check(
            not any(
                str(p) in identities for p in path_of(value, absolute=False).parents
            ),
            _OWNERSHIP,
        )
    return disk, multi, sorted(paths)


def _peer_paths(peer):
    """Check ordinary files, instance paths and reserved outputs of other jobs."""
    for raw in (peer.get("finalPath"), peer.get("diskPath")):
        if raw and raw != peer.get("saveDir"):
            yield path_of(raw)
    instances = peer.get("instances", [])
    check(isinstance(instances, list), _OWNERSHIP)
    for instance in instances:
        check(isinstance(instance, dict), _OWNERSHIP)
        raw = instance.get("diskPath")
        if raw and raw != peer.get("saveDir"):
            yield path_of(raw)
        payload = mapping(instance.get("payload"))
        items = payload.get("btOutputReservations") or []
        check(isinstance(items, list), _OWNERSHIP)
        for item in [payload.get("btOutputReservation"), *items]:
            if item is not None:
                yield path_of(mapping(item).get("finalPath"))


def _path_key(path):
    return unicodedata.normalize("NFC", str(path)).casefold().rstrip("/") + "/"


def _exclusive(tasks, owners, digest, disk, *, directory=None):
    check(isinstance(tasks, list), _OWNERSHIP)
    seen = set()
    gids = {task["engineTaskId"] for task in owners.values()}
    targets = [] if disk is None else [_path_key(disk), _path_key(str(disk) + ".aria2")]
    if directory and re.fullmatch(r"retry-[a-f0-9]{32}", directory.name):
        # A dedicated root is removed even for an empty metadata task.
        targets.append(_path_key(directory))
    for peer in tasks:
        check(isinstance(peer, dict), _OWNERSHIP)
        key = peer.get("id")
        check(isinstance(key, str) and key and key not in seen, _OWNERSHIP)
        seen.add(key)
        if key in owners:
            # ListTasks is a slim projection. The transfer speed and byte
            # counters may change, but its identity and disk binding may not.
            current = owners[key]
            check(
                all(
                    peer.get(k) == current.get(k)
                    for k in (
                        "kind",
                        "type",
                        "engineTaskId",
                        "saveDir",
                        "status",
                        "diskPath",
                        "finalPath",
                        "finalName",
                        "infoHash",
                    )
                ),
                _BUSY,
            )
            inst = _identity(peer, digest, path_of(current["saveDir"]))
            check(
                inst.get("diskPath") == _single_bt_instance(current).get("diskPath"),
                _BUSY,
            )
            if not _magnet_metadata_snapshot(current):
                _incomplete(peer, inst)
                if disk is None:
                    _empty_metadata(peer, inst, path_of(current["saveDir"]), digest)
            continue
        if peer.get("status") == "removed":
            continue
        instances = peer.get("instances", [])
        check(
            isinstance(instances, list)
            and all(isinstance(i, dict) and i.get("gid") not in gids for i in instances)
            and _bt_info_hash(peer) != digest
            and peer.get("engineTaskId") not in gids,
            "Motrix 中存在同一资源的其他任务，未移除",
        )
        if not targets:
            continue
        save = peer.get("saveDir")
        if save:
            check(not _path_key(save).startswith(tuple(targets)), _OWNERSHIP)
        for claim in _peer_paths(peer):
            name = _path_key(claim)
            check(
                not any(name.startswith(t) or t.startswith(name) for t in targets),
                "Motrix 中有其他任务占用同一文件或目录，未移除",
            )
    check(set(owners) <= seen, _OWNERSHIP)


class Motrix(Downloader):
    def __init__(self, kind, transport):
        super().__init__(kind, transport)
        token = token_file(kind)
        if token.isascii() and not any(char.isspace() for char in token):
            auth = f"Bearer {token}"
        else:
            auth = "Basic " + base64.b64encode(f":{token}".encode()).decode("ascii")
        self.headers = {"Authorization": auth}

    async def _rpc(self, kind, name, *args):
        method = quote(f"{kind}:{name}", safe="")
        return await self.request(
            "POST",
            f"/rpc/{kind}/{method}",
            headers=self.headers,
            body={"args": args},
            create=kind == "command",
        )

    async def probe(self):
        paths = await self._rpc("query", "listAllowedSaveDirs")
        check(
            isinstance(paths, dict) and isinstance(paths.get("paths"), list),
            "Motrix 未返回有效的保存目录授权",
        )
        roots = {
            path_of(item["path"])
            for item in paths["paths"]
            if isinstance(item, dict) and item.get("path")
        }
        if paths.get("defaultPath"):
            roots.add(path_of(paths["defaultPath"]))
        custom = paths.get("allowCustom") is True
        check(
            custom or any(self.root.is_relative_to(root) for root in roots),
            "派的目标目录未获 Motrix 授权",
        )
        return {
            "kind": self.kind,
            "directory": str(self.root),
            "allowed_dirs": sorted(map(str, roots)),
            "allow_custom": custom,
        }

    async def submit(self, magnet):
        await self.probe()
        # A "rechecked" receipt may already have restarted an existing job.
        # Inspect ownership first, even if the requested save directory differs.
        hashes = magnet_ids(magnet)
        tasks = await self._rpc("query", "listTasks")
        check(
            isinstance(tasks, list) and all(isinstance(task, dict) for task in tasks),
            "Motrix 未返回可核对的任务列表",
        )
        if any(
            task.get("status") != "removed" and _bt_info_hash(task) in hashes
            for task in tasks
        ):
            raise Conflict("Motrix 中已有此资源的下载任务")
        result = mapping(
            await self._rpc(
                "command",
                "addMagnetTask",
                {"uri": magnet, "saveDir": str(self.root), "selectedFiles": []},
            )
        )
        outcome = result.get("outcome")
        if outcome in ("reused", "rechecked", "conflict", "duplicate"):
            raise Conflict("Motrix 中已有相同或冲突的下载任务")
        task_id = result.get("taskId")
        if outcome == "invalid-source" and not task_id:
            raise Rejected("Motrix 明确拒绝了无效的下载来源")
        check(
            outcome == "created"
            and isinstance(task_id, str)
            and _TASK_ID.fullmatch(task_id)
        )
        return task_id

    async def _task_detail(self, task_id: str) -> dict | None:
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise AdapterError("Motrix 任务编号无效。")
        task = await self._rpc("query", "getTaskDetail", task_id)
        if task is not None and (
            not isinstance(task, dict) or task.get("id") != task_id
        ):
            raise AdapterError("Motrix 返回了无法确认的任务信息。")
        return task

    async def _followed_payload(self, parent: dict) -> dict | None:
        info_hash = _bt_info_hash(parent)
        if info_hash is None or not parent.get("saveDir"):
            return None

        # Motrix v2.5.2 keeps aria2's followedBy GIDs internal. When the next
        # GID was already adopted, the old task can be left on its metadata GID.
        tasks = await self._rpc("query", "listTasks")
        if not isinstance(tasks, list):
            return None
        peers = [
            item
            for item in tasks
            if isinstance(item, dict) and _same_bt_payload(item, parent, info_hash)
        ]
        if len(peers) != 1 or not _is_adopted_payload(peers[0], parent):
            return None
        child_id = peers[0].get("id")
        if not isinstance(child_id, str) or not _TASK_ID.fullmatch(child_id):
            return None
        child = await self._task_detail(child_id)
        if child is None or not _same_bt_payload(child, parent, info_hash):
            return None
        return child if _is_adopted_payload(child, parent) else None

    async def deletion_info(self, task_id, digest):
        """Scope deletion to one unfinished, owned payload without mutating it."""
        try:
            return await self._deletion_info(task_id, digest)
        except AdapterError:
            raise
        except Exception:  # noqa: BLE001 - redact adapter errors and never replay writes
            raise AdapterError("未能核对 Motrix 任务，未移除") from None

    async def _deletion_info(self, task_id, digest):
        check(
            isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{40}", digest),
            _OWNERSHIP,
        )
        task = await self._task_detail(task_id)
        instance = _identity(task, digest, self.root)
        owners = {task_id: task}
        if _magnet_metadata_snapshot(task):
            # A completed metadata record is not the payload. Its adopted
            # sibling must be unique and match the same digest and directory.
            task = await self._followed_payload(task)
            instance = _identity(task, digest, self.root)
            owners[task["id"]] = task
        status = _incomplete(task, instance)
        empty = _metadata_in_progress(task)
        if empty:
            _empty_metadata(task, instance, self.root, digest)
            disk, multi, files = None, False, []
        else:
            rows = await self._rpc("query", "getTaskFiles", task["id"])
            disk, multi, files = _manifest(task, instance, self.root, rows)
        _exclusive(await self._rpc("query", "listTasks"), owners, digest, disk, directory=self.root)
        return {
            "name": disk.name if disk else "尚未生成文件",
            "is_dir": multi,
            "status": status,
            "key": task["id"],
            "files": files,
            "empty": empty,
        }

    async def recovery_info(self, task_id, digest, saved, total):
        """Never reissue removeTask when the confirmed payload has disappeared."""
        check(_TASK_ID.fullmatch(task_id) and re.fullmatch("[a-f0-9]{40}", digest), _OWNERSHIP)
        tasks = await self._rpc("query", "listTasks")
        check(isinstance(tasks, list) and all(isinstance(t, dict) for t in tasks), _OWNERSHIP)
        key = saved["key"] if saved else task_id
        active = [t for t in tasks if t.get("status") != "removed"]
        if any(t.get("id") == key for t in active):
            return await self.deletion_info(task_id, digest)
        current = await self._task_detail(key)
        check(current is None or current.get("status") == "removed", _OWNERSHIP)
        owners = {}
        for task in active:
            if task.get("id") == task_id:
                check(saved and key != task_id and _magnet_metadata_snapshot(task), _OWNERSHIP)
                _identity(task, digest, self.root)
                owners[task_id] = task
            else:
                check(_bt_info_hash(task) != digest, _OWNERSHIP)
        disk = self.root / saved["name"] if saved and not saved["empty"] else None
        _exclusive(tasks, owners, digest, disk, directory=self.root)
        return {**saved, "status": "absent"} if saved else None

    async def delete_owned(self, task_id, digest, expected):
        """Remove one engine record only. Jobs owns the separately verified files."""
        current = await self.deletion_info(task_id, digest)
        check(
            isinstance(expected, dict)
            and all(expected.get(k) == current[k] for k in ("name", "key", "files"))
            and all(expected.get(k) is current[k] for k in ("is_dir", "empty")),
            "Motrix 任务或文件清单已变化，请重新确认",
        )
        key = current["key"]
        try:
            result = await self._rpc(
                "command", "removeTask", {"taskId": key, "deleteWithFiles": False}
            )
            check(mapping(result).get("ok") is True)
            # The task must be gone from both endpoints and no new owner
            # may have claimed its location while the command was pending.
            remaining = await self.recovery_info(task_id, digest, current, None)
            check(remaining and remaining["status"] == "absent")
        except Exception:  # noqa: BLE001 - redact adapter errors and never replay writes
            raise Uncertain(
                "Motrix 未确认该任务已移除，保留下载文件，请到面板核对"
            ) from None

    async def poll(self, task_id):
        task = await self._task_detail(task_id)
        if task is None:
            return self.report("error", message="Motrix 中已找不到此任务")
        check(
            task.get("kind") == "bt"
            and task.get("type") in ("bt", "magnet")
            and path_of(task.get("saveDir")) == self.root,
            "Motrix 任务身份或下载目录与原记录不一致",
        )
        if _magnet_metadata_snapshot(task):
            task = await self._followed_payload(task)
            if task is None:
                return self.report("queued", message="正在核对磁力元数据对应的文件任务")
        state = task.get("status")
        bt = mapping(task.get("bt"))
        metrics = {"seeds": bt.get("seeds"), "peers": bt.get("peers")}
        metadata = _metadata_in_progress(task)
        if not metadata:
            # Only payload bytes count. A completed magnet metadata transfer
            # may precede the actual download or a separate adopted BT job.
            metrics.update(
                downloaded=task.get("downloadedBytes"),
                total=task.get("totalBytes"),
                speed=_number(task.get("downloadSpeed")),
            )
        if state in ("error", "removed", "failed"):
            return self.report("error", message="Motrix 任务已失败或移除", **metrics)
        if metadata:
            if state in ("paused", "metadata_ready"):
                return self.report(
                    "paused", message="请在 Motrix 面板检查下载选择", **metrics
                )
            return self.report("queued", message="正在获取磁力元数据", **metrics)
        if _control_in_progress(task):
            return self.report(
                "downloading", message="Motrix 正在整理下载文件", **metrics
            )
        if state in ("completed", "seeding"):
            rows = await self._rpc("query", "getTaskFiles", task["id"])
            if rows == [] and state == "completed":
                return {
                    **self.report("verifying", **metrics),
                    "receipt": _retired_receipt(task, self.root),
                }
            files = _files(rows, task, self.root)
            return self.report(
                "complete",
                files=files,
                message="Motrix 正在做种" if state == "seeding" else None,
                **metrics,
            )
        progress = _number(task.get("progress"))
        check(state in _PENDING, "正在等待 Motrix 返回有效的任务状态")
        return self.report(
            _PENDING[state],
            progress * 100 if progress is not None else None,
            **metrics,
        )
