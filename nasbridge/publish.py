"""Publish one verified, completed movie to a MovieClaw watch directory.

Mount the *parent* of incoming and ready once. The service owns .cue-staging;
downloaders may write inside incoming only. No copy, replacement or source cleanup.
"""

import ctypes
import errno
import fcntl
import hashlib
import os
import re
import stat
import sys
import unicodedata
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath

_VIDEO = {
    ".mkv",
    ".mp4",
    ".m4v",
    ".mov",
    ".avi",
    ".webm",
    ".wmv",
    ".ts",
    ".m2ts",
    ".mpg",
    ".mpeg",
    ".flv",
}
_SUB = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}
_EPISODE = re.compile(
    r"(?<![a-z0-9])(?:s\d{1,3}(?:[. _-]*e\d{1,4})?|(?:season|episode|ep|e)[. _-]*\d{1,4}"
    r"|\d{1,2}x\d{1,3})(?![a-z0-9])|s\d{1,3}[. _-]*e\d{1,4}"
    r"|(?:第|全)\s*[零〇一二两三四五六七八九十百\d]+\s*[季集話话回]"
    r"|\d{1,4}\s*集(?:全|完)",
    re.IGNORECASE,
)
_EXTRA = re.compile(
    r"^(?:samples?|trailers?|extras?|featurettes?|预告片|花絮)$|[ ._-](?:sample|trailer)$",
    re.IGNORECASE,
)
_DIR_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_FILE_FLAGS = getattr(os, "O_PATH", os.O_RDONLY | os.O_NONBLOCK) | os.O_NOFOLLOW
_CONFLICT = "已有同名目录，文件不完全一致。已保留原文件，请人工核对"
_CHANGED = "下载文件、挂载或硬链接发生变化，已暂停交接"


class PublishError(RuntimeError):
    """Safe to display without leaking local paths or downloader credentials."""


def _require(ok, message=_CHANGED):
    if not ok:
        raise PublishError(message)


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _select(files):
    _require(
        isinstance(files, list) and 0 < len(files) <= 5000, "下载文件清单为空或过大"
    )
    videos, subs = [], []
    for raw in files:
        _require(
            isinstance(raw, str)
            and 0 < len(raw) <= 4096
            and not re.search(r"[\x00-\x1f\x7f\\:]", raw)
            and all(p not in ("", ".", "..") for p in raw.split("/")),
            "下载文件路径无效，已暂停交接",
        )
        p = PurePosixPath(raw)
        ext = p.suffix.lower()
        if ext not in _VIDEO | _SUB or any(part.startswith(".") for part in p.parts):
            continue
        _require(
            len(p.parts) <= 32 and all(len(s.encode()) <= 255 for s in p.parts),
            "媒体文件路径过长，已暂停交接",
        )
        if ext in _SUB:
            subs.append(p)
            continue
        if any(_EXTRA.search(s) for s in (*p.parts[:-1], p.stem)):
            continue
        _require(not _EPISODE.search(raw), "发现季集标记，请按剧集处理，未发布到电影库")
        _require(
            not any(s.lower() in {"bdmv", "video_ts"} for s in p.parts),
            "暂不自动发布原盘目录",
        )
        videos.append(p)
    _require(len(videos) == 1, "未找到唯一的电影正片，请人工核对文件清单")
    movie = videos[0]
    name = movie.stem
    if movie.parent.name and re.fullmatch(
        r"(?:movie|video|film|main|正片|电影|\d{1,3})", name, re.IGNORECASE
    ):
        name = movie.parent.name
    _require(name and name == name.strip(" ."), "电影文件名无法安全识别")
    chosen = [movie]
    names = {_key(movie.name)}
    for sub in subs:
        # Include only same-title sidecars; flatten a conventional Subs/ directory.
        if sub.parent != movie.parent and not (
            sub.parent.parent == movie.parent
            and sub.parent.name.lower() in {"subs", "sub", "subtitles", "字幕"}
        ):
            continue
        if _key(sub.stem) != _key(movie.stem) and not _key(sub.stem).startswith(
            _key(movie.stem) + "."
        ):
            continue
        if _EPISODE.search(sub.name):
            continue
        _require(_key(sub.name) not in names, "同名字幕有冲突，请人工核对")
        names.add(_key(sub.name))
        chosen.append(sub)
    _require(len(chosen) <= 64, "配套字幕文件过多，请人工核对")
    return name, chosen


@contextmanager
def _directory(parent, relative):
    with ExitStack() as stack:
        fd = parent
        for part in relative.parts:
            fd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def _stat(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _identity(st):
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns


def _source(fd, name):
    st = _stat(fd, name)
    _require(stat.S_ISREG(st.st_mode) and st.st_size > 0, "下载文件为空或不是普通文件")
    return st


def _verify_tree(root, folder, expected, *, final):
    # Reopen the directory, since a previous scan can leave the shared
    # directory stream at EOF even when new links have been created.
    fresh = os.open(".", _DIR_FLAGS, dir_fd=folder)
    try:
        entries = os.listdir(fresh)
    finally:
        os.close(fresh)
    _require(len(entries) == len(expected), _CONFLICT)
    for p, original in expected.items():
        with _directory(root, p.parent) as parent:
            now = _source(parent, p.name)
        linked = _stat(folder, p.name)
        _require(_identity(linked) == _identity(original), _CONFLICT)
        _require(_identity(now) == _identity(original))
        # A published file may already have another link in the media library.
        _require(now.st_nlink >= 2 if final else now.st_nlink == 2)


def _rename_exclusive(parent, temp, ready, dest):
    # os.rename silently overwrites an empty directory on Unix. Fail closed if
    # the platform/filesystem does not support no-replace directory exchange.
    libc = ctypes.CDLL(None, use_errno=True)
    fn, flag = ("renameatx_np", 4) if sys.platform == "darwin" else ("renameat2", 1)
    rename = getattr(libc, fn, None)
    _require(rename is not None, "当前系统不支持防覆盖原子发布")
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(temp), ready, os.fsencode(dest), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _stage(incoming, work, ready, temp, name, expected):
    try:
        os.mkdir(temp, mode=0o700, dir_fd=work)
    except FileExistsError:
        pass  # Reuse only our own matching links after a crash.
    with _directory(work, PurePosixPath(temp)) as stage:
        st = os.fstat(stage)
        _require(st.st_uid == os.geteuid() and not st.st_mode & 0o022)
        previous = set(os.listdir(stage))
        _require(previous <= {p.name for p in expected}, _CONFLICT)
        created = []
        try:
            for p, original in expected.items():
                if p.name in previous:
                    _require(
                        _identity(_stat(stage, p.name)) == _identity(original),
                        _CONFLICT,
                    )
                    continue
                with _directory(incoming, p.parent) as parent:
                    current = _source(parent, p.name)
                    _require(_identity(current) == _identity(original))
                    _require(
                        current.st_nlink == 1, "下载文件已有其他硬链接，请核对后再发布"
                    )
                    os.link(
                        p.name,
                        p.name,
                        src_dir_fd=parent,
                        dst_dir_fd=stage,
                        follow_symlinks=False,
                    )
                    linked = _stat(stage, p.name)
                    created.append((p.name, linked))
                    _require(
                        _identity(linked) == _identity(original)
                        and linked.st_nlink == 2
                    )
            _verify_tree(incoming, stage, expected, final=False)
            os.fchmod(stage, 0o755)
            _require(os.path.samestat(st, _stat(work, temp)))
            _rename_exclusive(work, temp, ready, name)
        except Exception:
            # Only our freshly created private staging links may be rolled back.
            # Never remove source files, existing ready entries or foreign data.
            if os.path.samestat(st, _stat(work, temp)):
                for leaf, linked in created:
                    if os.path.samestat(linked, _stat(stage, leaf)):
                        os.unlink(leaf, dir_fd=stage)
            raise


def publish(base: Path, job_id: str, files: list[str], *, legacy: bool = False) -> int:
    """Atomically expose one complete movie and its sidecars. Return link count."""
    try:
        _require(isinstance(job_id, str) and 0 < len(job_id) <= 256, "任务编号无效")
        _require(isinstance(legacy, bool), "任务目录类型无效")
        name, chosen = _select(files)
        temp = hashlib.sha256(job_id.encode()).hexdigest()
        with ExitStack() as stack:
            root = os.open(base, _DIR_FLAGS)
            stack.callback(os.close, root)

            def folder(path):
                return stack.enter_context(_directory(root, PurePosixPath(path)))

            incoming = folder("incoming" if legacy else "incoming/Cue")
            ready = folder("ready")
            try:
                os.mkdir(".cue-staging", mode=0o700, dir_fd=root)
            except FileExistsError:
                pass
            work = folder(".cue-staging")
            st = os.fstat(work)
            _require(
                st.st_uid == os.geteuid() and not st.st_mode & 0o077, "暂存目录权限异常"
            )
            _require(
                st.st_dev == os.fstat(ready).st_dev == os.fstat(incoming).st_dev,
                "下载、暂存和交接目录必须位于同一文件系统",
            )
            fcntl.flock(work, fcntl.LOCK_EX)
            expected = {}
            for p in chosen:
                with _directory(incoming, p.parent) as parent:
                    expected[p] = _source(parent, p.name)
                    # Pin the inode so a concurrent replacement cannot recycle its number.
                    fd = os.open(p.name, _FILE_FLAGS, dir_fd=parent)
                    stack.callback(os.close, fd)
                    _require(_identity(os.fstat(fd)) == _identity(expected[p]))
                _require(
                    expected[p].st_dev == st.st_dev,
                    "下载文件与交接目录不在同一文件系统",
                )
            try:
                _stat(ready, name)
            except FileNotFoundError:
                _stage(incoming, work, ready, temp, name, expected)
            else:
                with _directory(ready, PurePosixPath(name)) as existing:
                    _verify_tree(incoming, existing, expected, final=True)
            return len(chosen)
    except OSError as exc:
        message = {
            errno.EXDEV: "无法跨挂载硬链接，请检查目录映射",
            errno.EEXIST: _CONFLICT,
            errno.ENOTEMPTY: _CONFLICT,
            errno.ENOENT: "未找到完整下载文件或交接目录，请核对挂载",
            errno.EACCES: "无权创建硬链接，请核对目录权限",
            errno.EPERM: "系统拒绝创建硬链接，请核对文件权限",
            errno.ELOOP: "路径存在符号链接，已暂停交接",
            errno.ENOTDIR: "路径存在非目录或符号链接，已暂停交接",
            errno.ENOSPC: "交接目录空间不足",
        }.get(exc.errno, "未能完成硬链接交接，请核对文件系统和目录权限")
        raise PublishError(message) from None
    except (UnicodeError, ValueError):
        raise PublishError("任务编号或文件名编码无效") from None
