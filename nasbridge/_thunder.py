"""Docker Thunder CGI. Use the normal UI session or a provided app token."""

import json
import re
import unicodedata
from urllib.parse import quote

import httpx

from ._download import (
    AdapterError,
    Conflict,
    Downloader,
    Uncertain,
    below,
    check,
    magnet_ids,
    number,
    path_of,
    token_file,
)
from ._download import mapping as _mapping

DOCKER_CGI = "/webman/3rdparty/pan-xunlei-com/index.cgi"
TASK_TYPES = {"type": {"in": "user#download-url,user#download"}}
DOWNLOAD_TASK_TYPES = frozenset(TASK_TYPES["type"]["in"].split(","))
APP_AUTH = re.compile(r'\buiauth\s*\([^()]*\)\s*\{\s*return\s*["\']([^"\'\s]+)["\']')
TOKEN = re.compile(r"[a-zA-Z0-9_.~+%/=-]{1,4096}\Z")
TASK_ID = re.compile(r"[a-zA-Z0-9._:#@-]{1,256}\Z")

MAX_COMPLETED_FOLDER_ENTRIES = 200
MAX_COMPLETED_FOLDER_LISTINGS = 8
MEDIA_SUFFIXES = {
    ".mkv",
    ".mp4",
    ".avi",
    ".mov",
    ".ts",
    ".m2ts",
    ".wmv",
    ".webm",
    ".mpg",
    ".mpeg",
    ".m4v",
    ".flv",
    ".iso",
    ".vob",
    ".strm",
    ".ass",
    ".ssa",
    ".srt",
    ".sub",
    ".idx",
    ".vtt",
}
PHASES = {
    "PENDING": "queued",
    "QUEUED": "queued",
    "WAITING": "queued",
    "RUNNING": "downloading",
    "DOWNLOADING": "downloading",
    "VERIFYING": "downloading",
    "STOPPED": "paused",
    "PAUSED": "paused",
    "PAUSE": "paused",
    "ERROR": "error",
    "FAILED": "error",
    "FAILURE": "error",
    "COMPLETE": "complete",
    "COMPLETED": "complete",
    "SUCCESS": "complete",
    "DONE": "complete",
}


def _phase(task):
    fields = _mapping(task.get("params"))
    detail = fields.get("spec")
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except ValueError:
            detail = {}
    phase = task.get("phase") or _mapping(detail).get("phase") or fields.get("phase")
    return str(phase or "").upper().removeprefix("PHASE_TYPE_")


def _count(value):
    return int(value) if re.fullmatch(r"[0-9]{1,19}", str(value)) else None


def _path(value):
    return None if value in (None, "") else path_of(value)


def _fields(row):
    params = _mapping(row.get("params"))
    paths = {
        path_of(data[key])
        for data in (row, params)
        for key in ("RealPath", "realPath", "real_path")
        if data.get(key)
    }
    check(len(paths) <= 1, "迅雷回报了互相矛盾的文件路径")
    identifier = row.get("Id") or row.get("id") or params.get("Id") or params.get("id")
    return next(iter(paths), None), str(identifier) if identifier else ""


def _valid_id(value):
    return (
        isinstance(value, (str, int))
        and not isinstance(value, bool)
        and str(value) not in (".", "..")
        and TASK_ID.fullmatch(str(value))
    )


_OWNERSHIP = "迅雷任务的来源、设备或文件归属无法确认，未移除"
_BUSY = "迅雷中另有任务使用该路径，请先核对"


def _path_key(path):
    return unicodedata.normalize("NFC", str(path)).casefold().rstrip("/") + "/"


def _verified_digest(task, digest):
    evidence = []
    for data in (task, _mapping(task.get("params"))):
        if value := data.get("info_hash"):
            check(isinstance(value, str) and value.lower() == digest, _OWNERSHIP)
            evidence.append(value)
        if url := data.get("url"):
            check(isinstance(url, str), _OWNERSHIP)
            if url.lower().startswith("magnet:"):
                check(digest in magnet_ids(url), _OWNERSHIP)
                evidence.append(url)
    return bool(evidence)


def _deletion_files(task, disk, count, total):
    """Use only a task's own file list. Directory listings do not prove ownership."""
    own = task.get("files")
    nested = task["params"].get("files")
    check(all(v is None or isinstance(v, list) for v in (own, nested)), _OWNERSHIP)
    check(not own or not nested or own == nested, _OWNERSHIP)
    rows = own or nested
    if not rows:
        return count > 1, []
    check(len(rows) == count, "迅雷未返回完整的任务文件清单")
    paths = []
    sizes = []
    for row in rows:
        if isinstance(row, str):
            row = {"path": row}
        check(
            isinstance(row, dict)
            and not row.get("is_dir")
            and row.get("selected", True) is True,
            _OWNERSHIP,
        )
        candidates = set()
        for field in ("real_path", "realPath", "path"):
            raw = row.get(field)
            if not raw:
                continue
            check(isinstance(raw, str) and ":" not in raw, _OWNERSHIP)
            path = path_of(raw, absolute=raw.startswith("/"))
            check(str(path) == raw, _OWNERSHIP)
            if not path.is_absolute():
                path = disk.parent / path if path.parts[0] == disk.name else disk / path
            check(path.is_relative_to(disk), _OWNERSHIP)
            candidates.add(path)
        check(len(candidates) == 1, _OWNERSHIP)
        paths.append(candidates.pop())
        if row.get("size") is not None:
            size = _count(row["size"])
            check(size is not None, _OWNERSHIP)
            sizes.append(size)
    check(not sizes or (len(sizes) == count and sum(sizes) == total), _OWNERSHIP)
    if paths == [disk]:
        return False, [disk.name]
    keys = {_path_key(p) for p in paths}
    check(
        disk not in paths
        and len(keys) == count
        and all(
            _path_key(parent) not in keys for path in paths for parent in path.parents
        ),
        _OWNERSHIP,
    )
    return True, sorted(str(p.relative_to(disk)) for p in paths)


def _resource_files(payload, record, digest, *, sizes=None):
    """Resolve BT metadata, never infer membership from a disk directory."""
    listing = _mapping(payload.get("list"))
    roots = listing.get("resources")
    check(
        isinstance(roots, list)
        and len(roots) == 1
        and not listing.get("next_page_token")
        and not listing.get("nextPageToken"),
        "迅雷暂未提供唯一的任务文件清单",
    )
    root = _mapping(roots[0])
    btih = _mapping(root.get("meta")).get("bt_infohash")
    check(
        isinstance(btih, str)
        and btih.lower() == digest
        and root.get("name") == record["name"]
        and _count(root.get("file_count")) == record["count"]
        and _count(root.get("file_size")) == record["total"],
        _OWNERSHIP,
    )
    paths, seen = [], set()

    def visit(node, parents):
        check(
            isinstance(node, dict) and len(parents) <= 32 and len(seen) < 4096,
            _OWNERSHIP,
        )
        name = node.get("name")
        check(
            isinstance(name, str)
            and name.rstrip(". ") == name
            and ":" not in name
            and len(name.encode()) <= 255
            and path_of(name, absolute=False).name == name,
            _OWNERSHIP,
        )
        parts = (*parents, name)
        key = _path_key("/".join(parts))
        check(key not in seen and len(key) <= 4096, _OWNERSHIP)
        seen.add(key)
        size = _count(node.get("file_size"))
        check(size is not None and type(node.get("is_dir", False)) is bool, _OWNERSHIP)
        directory = node.get("dir") or {}
        check(
            isinstance(directory, dict)
            and not directory.get("next_page_token")
            and not directory.get("nextPageToken"),
            _OWNERSHIP,
        )
        children = directory.get("resources")
        if not node.get("is_dir"):
            check(not children and _count(node.get("file_count", 1)) == 1, _OWNERSHIP)
            paths.append("/".join(parts[1:]) if parents else name)
            if sizes is not None:
                sizes[paths[-1]] = size
            return 1, size
        check(isinstance(children, list) and children, _OWNERSHIP)
        files = total = 0
        for child in children:
            count, length = visit(child, parts)
            files += count
            total += length
        check(
            files == _count(node.get("file_count", files)) and total == size,
            "迅雷资源的文件数量或总大小不一致",
        )
        return files, total

    check(visit(root, ()) == (record["count"], record["total"]), _OWNERSHIP)
    return bool(root.get("is_dir")), sorted(paths)


def _exclusive_path(peer, disk):
    """Reject conflicting roots, nested downloads and temporary-file aliases."""
    fields = _mapping(peer.get("params"))
    real, _ = _fields(peer)
    parent = _path(fields.get("parent_folder_path"))
    paths = {real} if real else set()
    if parent:
        for name in (peer.get("file_name"), peer.get("name")):
            if name:
                paths.add(parent / path_of(name, absolute=False))
        if _path_key(parent).startswith(_path_key(disk)):
            raise Conflict(_BUSY)
    check(paths, "迅雷中另有任务的下载位置无法核对")
    target = _path_key(disk)
    for path in paths:
        key = _path_key(path)
        if (
            key.startswith(target)
            or target.startswith(key)
            or any(
                key == target[:-1] + ext + "/" or target == key[:-1] + ext + "/"
                for ext in (".xltd", ".xltd.cfg", ".td", ".td.cfg")
            )
        ):
            raise Conflict(_BUSY)


class Thunder(Downloader):
    def __init__(self, kind, transport):
        super().__init__(kind, transport)
        self.base += DOCKER_CGI
        self.headers = {"Referer": self.base + "/"}
        self.token = token_file(kind, optional=True)
        self.space = None

    async def _api(self, method, endpoint, *, params=None, body=None, missing_ok=False):
        if not self.token:
            page = await self.request("GET", "/", headers=self.headers, html=True)
            tokens = set(APP_AUTH.findall(page))
            check(len(tokens) == 1, "迅雷面板没有签发可用的应用会话，请检查授权")
            self.token = tokens.pop()
        check(TOKEN.fullmatch(self.token), "迅雷应用凭据格式无效")
        create = endpoint == "/drive/v1/task" and method == "POST"
        result = await self.request(
            method,
            endpoint,
            params=params,
            body=body,
            headers={**self.headers, "pan-auth": self.token, "device-space": ""},
            missing_ok=missing_ok,
            create=create,
        )
        if result is None and missing_ok:
            return {}
        check(isinstance(result, dict))
        codes = (result.get("HttpStatus"), result.get("error_code"))
        if missing_ok and any(code in (404, "404") for code in codes):
            return {}
        if create and (
            any(code in (409, "409") for code in codes)
            or result.get("error")
            in ("already_exists", "task_already_exists", "duplicate")
            or result.get("outcome") in ("reused", "rechecked", "conflict", "duplicate")
        ):
            raise Conflict("迅雷中已有相同或冲突的任务")
        check(
            all(code in (None, "", 0, "0") for code in codes)
            and not result.get("error")
            and result.get("success") is not False,
            "迅雷未接受请求，请检查应用登录状态和目录授权",
        )
        return result

    async def _device(self):
        if self.space is None:
            payload = await self._api(
                "GET",
                "/drive/v1/tasks",
                params={"type": "user#runner", "device_space": ""},
            )
            devices = {
                _mapping(_mapping(row).get("params")).get("target")
                for row in payload.get("tasks") or []
            }
            devices.discard(None)
            devices.discard("")
            check(
                len(devices) == 1 and not self._next(payload),
                "迅雷没有返回唯一的远程下载设备",
            )
            self.space = devices.pop()
            check(isinstance(self.space, str))
        return self.space

    @staticmethod
    def _next(data):
        return data.get("next_page_token") or data.get("nextPageToken")

    async def _folders(self, parent="", *, extended=False):
        params = {
            "space": self.space,
            "parent_id": parent,
            "limit": "200",
            "device_space": "",
            "filters": '{"kind":{"eq":"drive#folder"}}',
        }
        if extended:
            params["with"] = ["withCategoryDiskMountPath", "withCategoryDownloadPath"]
        rows = []
        for _ in range(8):
            payload = await self._api("GET", "/drive/v1/files", params=params)
            entries = payload.get("files")
            check(isinstance(entries, list))
            rows.extend(
                row
                for row in entries
                if isinstance(row, dict)
                and not row.get("trashed")
                and row.get("kind") in (None, "", "drive#folder")
                and row.get("parent_id") in (None, "", parent)
            )
            more = self._next(payload)
            if not more:
                return rows
            check(isinstance(more, str) and more != params.get("page_token"))
            params["page_token"] = more
        raise AdapterError("迅雷目录列表不完整")

    async def _destination(self):
        await self._device()
        try:
            roots = list(map(_fields, await self._folders(extended=True)))
        except AdapterError:
            roots = []
        if not any(path for path, _ in roots):
            roots = list(map(_fields, await self._folders()))
        candidates = {p for p, i in roots if i and p and self.root.is_relative_to(p)}
        check(candidates, "派的目标目录不在迅雷已授权的下载目录内")
        current = max(candidates, key=lambda p: len(p.parts))
        ids = {i for p, i in roots if p == current}
        check(len(ids) == 1 and "" not in ids, "迅雷下载根目录不唯一")
        folder_id = ids.pop()
        for part in self.root.relative_to(current).parts:
            current /= part
            matches = set()
            for row in await self._folders(folder_id):
                reported, identifier = _fields(row)
                if reported == current or (
                    reported is None and row.get("name") == part
                ):
                    matches.add(identifier)
            check(
                len(matches) == 1 and "" not in matches, "迅雷无法唯一确认派的下载目录"
            )
            folder_id = matches.pop()
        return folder_id, sorted({str(p) for p, i in roots if p and i})

    async def probe(self):
        _, allowed = await self._destination()
        return {"kind": self.kind, "directory": str(self.root), "allowed_dirs": allowed}

    async def _tasks(self):
        params = {
            "space": self.space,
            "filters": json.dumps(TASK_TYPES),
            "limit": "200",
            "device_space": "",
        }
        for _ in range(8):
            result = await self._api("GET", "/drive/v1/tasks", params=params)
            rows = result.get("tasks")
            check(isinstance(rows, list) and all(isinstance(r, dict) for r in rows))
            for row in rows:
                yield row
            more = self._next(result)
            if not more:
                return
            check(isinstance(more, str) and more != params.get("page_token"))
            params["page_token"] = more
        raise AdapterError("迅雷任务列表不完整")

    async def submit(self, magnet):
        folder_id, _ = await self._destination()
        hashes = magnet_ids(magnet)
        known_ids = set()
        async for row in self._tasks():
            if _valid_id(row.get("id")):
                known_ids.add(str(row["id"]))
            params = _mapping(row.get("params"))
            for source in (row, params):
                if (
                    hashes & magnet_ids(source.get("url"))
                    or str(source.get("info_hash", "")).lower() in hashes
                ):
                    raise Conflict("迅雷中已有此资源的下载任务")
        parsed = await self._api(
            "POST", "/drive/v1/resource/list", body={"page_size": 2000, "urls": magnet}
        )
        resources = _mapping(parsed.get("list")).get("resources")
        check(
            isinstance(resources, list) and len(resources) == 1,
            "迅雷未解析出唯一的下载资源",
        )
        first = _mapping(resources[0])
        name = first.get("name")
        check(
            isinstance(name, str)
            and name.strip()
            and "/" not in name
            and path_of(name, absolute=False).name == name,
            "迅雷未解析出有效的下载文件名",
        )
        body = {
            "type": "user#download-url",
            "name": name,
            "file_name": name,
            "file_size": str(first.get("file_size") or 0),
            "space": self.space,
            "params": {
                "target": self.space,
                "url": magnet,
                "total_file_count": str(first.get("file_count") or 1),
                "parent_folder_id": folder_id,
                "parent_folder_path": str(self.root) + "/",
                "sub_file_index": "--1,",
                "mime_type": first.get("mime_type") or "",
                "file_id": first.get("file_id") or "",
            },
        }
        created = await self._api("POST", "/drive/v1/task", body=body)
        task_id = _mapping(created.get("task") or created).get("id")
        check(_valid_id(task_id))
        if str(task_id) in known_ids:
            raise Conflict("迅雷返回了已存在的任务编号")
        return str(task_id)

    async def _task(self, task_id):
        check(isinstance(task_id, str) and _valid_id(task_id), "迅雷任务编号无效")
        await self._device()
        payload = await self._api(
            "GET",
            "/drive/v1/tasks/" + quote(task_id, safe=""),
            params={"space": self.space},
            missing_ok=True,
        )
        task = _mapping(payload.get("task") or payload)
        if task.get("id") is not None:
            check(str(task["id"]) == task_id, "迅雷返回的任务编号不一致")
            return task
        async for row in self._tasks():
            if row.get("id") is not None and str(row["id"]) == task_id:
                return row
        raise AdapterError("迅雷中暂时找不到此任务")

    async def _folder_manifest(self, task, fields, folder, folder_id):
        """Docker may report only a directory. Prove its identity and exact contents."""
        count = _count(fields.get("total_file_count"))
        size = _count(task.get("file_size"))
        check(
            task.get("type") in DOWNLOAD_TASK_TYPES
            and (task.get("space") or fields.get("target")) == self.space
            and fields.get("parent_folder_id") == folder_id
            and folder.parent == self.root
            and count
            and count <= MAX_COMPLETED_FOLDER_ENTRIES
            and size
            and _count(fields.get("checked_size")) == size,
            "迅雷文件夹的归属、文件数或总大小尚未确认",
        )
        ids = [
            i for p, i in map(_fields, await self._folders(folder_id)) if p == folder
        ]
        check(len(ids) == 1 and ids[0], "迅雷任务的完成目录不唯一")
        pending = [(folder, ids[0])]
        seen_paths, seen_ids = {folder}, {folder_id, ids[0]}
        paths = []
        total = 0
        for _ in range(MAX_COMPLETED_FOLDER_LISTINGS):
            parent, parent_id = pending.pop()
            data = await self._api(
                "GET",
                "/drive/v1/files",
                params={
                    "space": self.space,
                    "parent_id": parent_id,
                    "limit": str(MAX_COMPLETED_FOLDER_ENTRIES),
                    "device_space": "",
                },
            )
            rows = data.get("files")
            check(
                isinstance(rows, list)
                and not self._next(data)
                and len(seen_paths) + len(rows) - 1 <= MAX_COMPLETED_FOLDER_ENTRIES,
                "迅雷任务文件夹清单不完整",
            )
            for row in rows:
                check(isinstance(row, dict))
                path, identifier = _fields(row)
                check(
                    path
                    and path.parent == parent
                    and path not in seen_paths
                    and not row.get("trashed")
                    and row.get("parent_id") in (None, "", parent_id),
                    "迅雷文件夹包含无效或越界的条目",
                )
                seen_paths.add(path)
                if row.get("kind") == "drive#folder":
                    check(identifier and identifier not in seen_ids)
                    seen_ids.add(identifier)
                    pending.append((path, identifier))
                else:
                    length = _count(row.get("size"))
                    check(row.get("kind") == "drive#file" and length is not None)
                    paths.append(path)
                    total += length
            if not pending:
                check(
                    len(paths) == count and total == size,
                    "迅雷文件夹的数量或字节数与任务不符",
                )
                return paths
        raise AdapterError("迅雷任务的目录层级过多，未取得完整清单")

    async def _complete(self, task, fields):
        folder_id, _ = await self._destination()
        if fields.get("parent_folder_id"):
            check(fields["parent_folder_id"] == folder_id, "迅雷任务目录编号已改变")
        folder = _path(fields.get("real_path"))
        if folder:
            below(folder, self.root)
        own, nested = task.get("files"), fields.get("files")
        check(all(value is None or isinstance(value, list) for value in (own, nested)))
        check(not own or not nested or own == nested, "迅雷回报了互相矛盾的文件清单")
        rows = own or nested
        if not rows:
            check(folder, "迅雷尚未确认完成文件的实际路径")
            if folder.suffix.lower() in MEDIA_SUFFIXES and _count(
                fields.get("total_file_count")
            ) in (None, 1):
                return [folder]
            return await self._folder_manifest(task, fields, folder, folder_id)
        paths = []
        for row in rows:
            if isinstance(row, str):
                row = {"path": row}
            check(isinstance(row, dict))
            if row.get("is_dir") or row.get("selected") is False:
                continue
            raw = row.get("real_path") or row.get("realPath") or row.get("path")
            check(isinstance(raw, str))
            if raw.startswith("/"):
                file = path_of(raw)
            else:
                check(folder)
                file = folder / path_of(raw, absolute=False)
            if folder:
                check(file.is_relative_to(folder), "迅雷文件不属于当前任务")
            paths.append(below(file, self.root))
        return paths

    async def _scoped_task(self, task_id):
        task = await self._task(task_id)
        fields = _mapping(task.get("params"))
        check(
            task.get("type") in (None, *DOWNLOAD_TASK_TYPES)
            and all(
                not value or value == self.space
                for value in (task.get("space"), fields.get("target"))
            )
            and _path(fields.get("parent_folder_path")) == self.root,
            "迅雷任务的设备或下载目录与原记录不一致",
        )
        return task, fields

    async def source(self, task_id, digest):
        """Recover only the original task's magnet, never an arbitrary URL."""
        check(
            isinstance(digest, str) and re.fullmatch(r"[0-9a-fA-F]{40}", digest),
            "迅雷任务资源标识无效",
        )
        digest = digest.lower()
        task, fields = await self._scoped_task(task_id)
        for url in (fields.get("url"), task.get("url")):
            if digest in magnet_ids(url):
                return url
        info_hash = fields.get("info_hash")
        check(
            isinstance(info_hash, str) and info_hash.lower() == digest,
            "无法核实迅雷任务的原始磁力来源",
        )
        return "magnet:?xt=urn:btih:" + digest

    def _deletion_record(self, task, task_id, digest):
        fields = _mapping(task.get("params"))
        devices = (task.get("space"), fields.get("target"))
        disk, _ = _fields(task)
        check(
            _valid_id(task.get("id"))
            and str(task["id"]) == task_id
            and task.get("type") in DOWNLOAD_TASK_TYPES
            and self.space in devices
            and all(not device or device == self.space for device in devices)
            and _path(fields.get("parent_folder_path")) == self.root
            and disk
            and disk.parent == self.root
            and not disk.name.startswith(".")
            and ":" not in disk.name
            and task.get("file_name") == disk.name
            and task.get("name") in (None, "", disk.name)
            and _verified_digest(task, digest),
            _OWNERSHIP,
        )
        count = _count(fields.get("total_file_count"))
        total = _count(task.get("file_size"))
        check(count and count <= 2048 and total and total < 2**63, _OWNERSHIP)
        status = PHASES.get(_phase(task))
        check(
            status in ("queued", "downloading", "paused", "error"),
            "仅可移除尚未完成的迅雷任务",
        )
        for value, limit in (
            (fields.get("checked_size"), total),
            (task.get("progress"), 100),
            (fields.get("progress"), 100),
        ):
            if value not in (None, ""):
                n = number(value)
                check(n is not None and n < limit, "任务可能已完成，未移除")
        multi, files = _deletion_files(task, disk, count, total)
        return {
            "name": disk.name,
            "key": task_id,
            "status": status,
            "is_dir": multi,
            "files": files,
            "empty": False,
            "count": count,
            "total": total,
        }

    async def _check_listing(self, record, digest, *, removed=False):
        disk = self.root / record["name"]
        if re.fullmatch(r"retry-[a-f0-9]{32}", self.root.name):
            disk = self.root
        found = False
        async for row in self._tasks():
            check(_valid_id(row.get("id")), _OWNERSHIP)
            if str(row["id"]) != record["key"]:
                _exclusive_path(row, disk)
                continue
            check(not removed and not found, _OWNERSHIP)
            found = True
            listed = self._deletion_record(row, record["key"], digest)
            if not listed["files"]:
                # The list projection may omit the detail endpoint's manifest.
                listed["files"] = record["files"]
                listed["is_dir"] = record["is_dir"]
            check(listed == record, "迅雷任务详情与当前列表不一致，未移除")
        check(found != removed, "迅雷任务列表与当前状态不一致")

    async def deletion_info(self, task_id, digest):
        """Require a unique, unfinished, matching payload and a complete task list."""
        try:
            check(
                isinstance(digest, str) and re.fullmatch(r"[a-fA-F0-9]{40}", digest),
                _OWNERSHIP,
            )
            digest = digest.lower()
            task = await self._task(task_id)
            record = self._deletion_record(task, task_id, digest)
            if not record["files"]:
                urls = (task["params"].get("url"), task.get("url"))
                magnet = next(
                    (url for url in urls if digest in magnet_ids(url)),
                    "magnet:?xt=urn:btih:" + digest,
                )
                parsed = await self._api(
                    "POST",
                    "/drive/v1/resource/list",
                    body={"page_size": 2000, "urls": magnet},
                )
                record["is_dir"], record["files"] = _resource_files(
                    parsed, record, digest
                )
            await self._check_listing(record, digest)
            return record
        except AdapterError:
            raise
        except Exception:  # noqa: BLE001 - redact adapter errors and never replay writes
            raise AdapterError("未能核对迅雷任务，未移除") from None

    async def _assert_absent(self, task_id):
        remaining = await self._api(
            "GET",
            "/drive/v1/tasks/" + quote(task_id, safe=""),
            params={"space": self.space},
            missing_ok=True,
        )
        check(remaining == {} or remaining == {"task": None}, _OWNERSHIP)

    async def recovery_info(self, task_id, digest, saved, total):
        """Read-only. An absent ID must not turn a retry into a second delete."""
        check(_valid_id(task_id) and re.fullmatch("[a-f0-9]{40}", digest), _OWNERSHIP)
        await self._device()
        tasks = [task async for task in self._tasks()]
        check(all(_valid_id(t.get("id")) for t in tasks), _OWNERSHIP)
        if any(str(t["id"]) == task_id for t in tasks):
            return await self.deletion_info(task_id, digest)
        await self._assert_absent(task_id)
        for other in tasks:
            for fields in (other, _mapping(other.get("params"))):
                check(
                    str(fields.get("info_hash", "")).lower() != digest
                    and digest not in magnet_ids(fields.get("url")),
                    _BUSY,
                )
        if saved:
            check(saved["key"] == task_id, _OWNERSHIP)
            record = dict(saved)
        else:
            # Historical delete_check rows did not store a manifest. Resolve
            # the exact BT info hash without creating or controlling a task.
            if type(total) is not int or not 0 < total < 2**63:
                return None
            try:
                parsed = await self._api(
                    "POST",
                    "/drive/v1/resource/list",
                    body={"page_size": 2000, "urls": "magnet:?xt=urn:btih:" + digest},
                )
            except (AdapterError, httpx.HTTPError):
                # Both the ID and listing are absent. The user can hide
                # the stale record, but no files can be attributed to it.
                return None
            roots = _mapping(parsed.get("list")).get("resources")
            if not roots:
                return None
            check(isinstance(roots, list) and len(roots) == 1, _OWNERSHIP)
            root = _mapping(roots[0])
            count = _count(root.get("file_count"))
            check(count and count <= 2048, _OWNERSHIP)
            record = {
                "name": root.get("name"),
                "key": task_id,
                "count": count,
                "total": total,
                "empty": False,
                "sizes": {},
            }
            record["is_dir"], record["files"] = _resource_files(parsed, record, digest, sizes=record["sizes"])
        disk = self.root / record["name"]
        if re.fullmatch(r"retry-[a-f0-9]{32}", self.root.name):
            disk = self.root
        for other in tasks:
            _exclusive_path(other, disk)
        return {**record, "status": "absent"}

    async def delete_owned(self, task_id, digest, expected):
        """Remove the single record only. Never ask Thunder to delete its files."""
        record = await self.deletion_info(task_id, digest)
        check(
            isinstance(expected, dict)
            and all(
                type(expected.get(k)) is type(v) and expected[k] == v
                for k, v in record.items()
            ),
            "迅雷任务或文件清单已变化，请重新确认",
        )
        try:
            reply = await self._api(
                "POST",
                "/method/delete/drive/v1/tasks",
                params={"space": self.space, "task_ids": task_id},
                body={},
            )
            check(reply.get("ok") is not False)
            await self._assert_absent(task_id)
            await self._check_listing(record, digest, removed=True)
        except Exception:  # noqa: BLE001 - redact adapter errors and never replay writes
            raise Uncertain(
                "迅雷未确认该任务已移除，保留下载文件，请到面板核对"
            ) from None

    async def poll(self, task_id):
        task, fields = await self._scoped_task(task_id)
        status = PHASES.get(_phase(task))
        check(status, "正在等待迅雷返回有效的任务状态")
        speed = number(fields.get("speed"))
        # This CGI has no reliable swarm counts. Leave them unknown.
        metrics = {
            "speed": speed if speed is not None else number(task.get("speed")),
            "downloaded": fields.get("checked_size"),
            "total": task.get("file_size"),
        }
        if status == "complete":
            return self.report(
                status, files=await self._complete(task, fields), **metrics
            )
        progress = number(task.get("progress"))
        if progress is None:
            progress = number(fields.get("progress"))
        checked = number(fields.get("checked_size"))
        size = number(fields.get("download_size")) or number(task.get("file_size"))
        if checked is not None and size and (checked or progress is None):
            progress = checked * 100 / size
        return self.report(
            status,
            progress,
            message="迅雷报告下载失败，请查看迅雷任务详情"
            if status == "error"
            else None,
            **metrics,
        )
