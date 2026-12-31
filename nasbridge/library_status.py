"""Optional read-only MovieClaw status snapshot and exact hard-link checks."""

import json
import os
import re
import stat
import time
from pathlib import Path, PurePosixPath

from .inventory import publication_candidates
from .publish import _VIDEO, _select

SNAPSHOT = Path(os.environ.get("PI_LIBRARY_STATUS_FILE") or Path(__file__).with_name("library-status.json"))
_LIMIT = 96 * 1024
_MESSAGES = {
    "imported": "已核实 MovieClaw 库内文件与交接文件一致",
    "pending": "MovieClaw 正在等待处理",
    "partial": "仅部分文件已核实入库，请检查 MovieClaw",
    "failed": "MovieClaw 未完成入库，请检查监听记录",
    "unknown": "尚未核实 MovieClaw 入库结果",
}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _snapshot(path, now):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fp:
        st = os.fstat(fp.fileno())
        if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= _LIMIT:
            raise ValueError
        raw = fp.read(_LIMIT + 1)
        if len(raw) != st.st_size:
            raise ValueError
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict) or set(obj) != {"version", "checked_at", "jobs"}:
        raise ValueError
    stamp, jobs = obj["checked_at"], obj["jobs"]
    if (
        type(obj["version"]) is not int or obj["version"] != 1
        or type(stamp) is not int or not 0 < stamp <= now + 60
        or not isinstance(jobs, dict) or len(jobs) > 512
        or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
               or not isinstance(value, str) or value not in _MESSAGES for key, value in jobs.items())
    ):
        raise ValueError
    return stamp, jobs


def annotate(tasks, path=None, *, now=None):
    """Decorate only published movies. Never disclose raw watch messages or paths."""
    if not isinstance(tasks, list):
        return tasks
    current = int(time.time()) if now is None else now
    try:
        stamp, jobs = _snapshot(SNAPSHOT if path is None else path, current)
    except FileNotFoundError:
        return tasks
    except (OSError, ValueError, RecursionError):
        stamp, jobs = 0, {}
    for task in tasks:
        if not isinstance(task, dict) or task.get("status") != "published" or task.get("kind") != "movie":
            continue
        jid = task.get("id")
        created = task.get("created_at", 0)
        matched = isinstance(jid, str) and jid in jobs and type(created) is int and created <= stamp
        status = jobs[jid] if matched else "unknown"
        message = _MESSAGES[status]
        if matched and current - stamp > 900:
            message = "上次核验结果待刷新。" + message
        task.update(library_status=status, library_message=message)
        if matched:
            task["library_checked_at"] = stamp
        else:
            task.pop("library_checked_at", None)
    return tasks


def file_identity(root, relative):
    """Reject symlinks and traversal. SMB link counts can stay at one for hard links."""
    path = PurePosixPath(relative)
    if path.is_absolute() or not path.parts or any(
        part.startswith(".") or "\\" in part or "\x00" in part for part in path.parts
    ):
        raise ValueError
    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        st = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode) or st.st_ino <= 0 or st.st_size <= 0:
            raise ValueError
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
    finally:
        os.close(fd)


def publication(incoming, ready, files):
    """Reconstruct precisely the same media selection from a verified downloader receipt."""
    if not files or len(files) > 2048 or len(set(files)) != len(files):
        raise ValueError
    manifest = [(name, *file_identity(incoming, name)) for name in files]
    folder, chosen = _select(publication_candidates(manifest))
    expected = {p.name for p in chosen}
    fd = os.open(ready, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        sub = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            if set(os.listdir(sub)) != expected:
                raise ValueError
        finally:
            os.close(sub)
    finally:
        os.close(fd)
    videos = []
    for path in chosen:
        identity = file_identity(incoming, path)
        if identity != file_identity(ready, PurePosixPath(folder) / path.name):
            raise ValueError
        if path.suffix.lower() in _VIDEO:
            videos.append(identity)
    if not videos or len(videos) != len(set(videos)):
        raise ValueError
    return folder, set(videos)


def classify(entry, videos, inventory):
    """Only a clean ledger plus every corresponding in-place inode proves import."""
    if not videos or not isinstance(entry, dict):
        return "unknown"
    state = entry.get("status")
    count = entry.get("imported_count")
    unmatched = entry.get("unresolved_files")
    hits = len(videos.intersection(inventory))
    if type(count) is not int or count < 0 or count > len(videos) or not isinstance(unmatched, list):
        return "unknown"
    if state == "imported" and count == hits == len(videos) and not unmatched:
        return "imported"
    if state in ("imported", "failed", "pending", "skipped", "ignored") and hits and count:
        return "partial"
    if state == "pending" and not count:
        return "pending"
    if state in ("failed", "ignored", "skipped") and not count:
        return "failed"
    return "unknown"
