"""Recover only the exact, completed payload when Motrix retires a file list."""

import os
import stat
from pathlib import PurePosixPath

from .publish import _VIDEO


def recovered_files(root, receipt, digest):
    count = receipt["count"]
    name = receipt["name"]
    if not (
        0 < count <= 512
        and receipt["size"] > 0
        and digest == receipt["digest"]
        and name not in ("", ".", "..")
        and not name.startswith(".")
        and "/" not in name
        and "\\" not in name
    ):
        raise ValueError
    total = 0
    entries = 0
    files = []

    def visit(parent, leaf, rel):
        nonlocal total, entries
        entries += 1
        if (
            entries > count + 32
            or len(rel.parts) > 16
            or leaf.startswith(".")
            or "\\" in leaf
        ):
            raise ValueError
        s = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISREG(s.st_mode):
            total += s.st_size
            files.append(str(rel))
            if total > receipt["size"] or len(files) > count:
                raise ValueError
        elif stat.S_ISDIR(s.st_mode):
            child = os.open(
                leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            try:
                with os.scandir(child) as it:
                    for entry in it:
                        visit(child, entry.name, rel / entry.name)
            finally:
                os.close(child)
        else:
            raise ValueError

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        visit(fd, name, PurePosixPath(name))
    finally:
        os.close(fd)
    if len(files) != count or total != receipt["size"]:
        raise ValueError
    return sorted(files)


def publication_candidates(snapshot):
    """Tiny video-labelled extras often accompany a full feature. Keep the originals."""
    sizes = {name: size for name, dev, ino, size, mtime in snapshot}
    clips = {name for name in sizes if PurePosixPath(name).suffix.lower() in _VIDEO}
    if sum(sizes[x] >= 128 * 1024**2 for x in clips) == 1:
        return [x for x in sizes if x not in clips or sizes[x] >= 2 * 1024**2]
    return list(sizes)
