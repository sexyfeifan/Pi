"""A deletion plan is an inventory of owned inodes, never an arbitrary path."""

import hashlib
import json
import os
import re
import stat
import unicodedata
from contextlib import contextmanager

_FLAGS = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


def require(ok):
    if not ok:
        raise ValueError("文件清单或位置已变化")


def _part(name):
    require(
        isinstance(name, str)
        and name.strip() == name
        and name
        and not name.startswith(".")
        and not re.search(r"[/\\:\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", name)
    )
    return name


def _identity(s):
    require(stat.S_ISDIR(s.st_mode) or (stat.S_ISREG(s.st_mode) and s.st_nlink == 1))
    return (s.st_dev, s.st_ino, stat.S_ISDIR(s.st_mode))


def _entry(s, info):
    # In-progress downloads may grow. Orphaned files must stay unchanged
    # from the fresh preview through confirmation and unlink.
    ident = _identity(s)
    if info.get("status") == "absent" and not ident[2]:
        ident += (s.st_size, s.st_ctime_ns)
    return ident


def _torrent(fd, name, digest, checked):
    """Only aria2's single-info metadata wrapper, inside a dedicated retry root."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        st = os.fstat(stream.fileno())
        require(_identity(st) == checked[:3] and 10 <= st.st_size <= 4 * 1024 * 1024)
        raw = stream.read(st.st_size + 1)
    require(len(raw) == st.st_size and raw.startswith(b"d4:infod") and raw.endswith(b"ee"))
    # BitTorrent v1 identifies the raw bencoded info dictionary by its SHA-1.
    require(hashlib.sha1(raw[7:-1], usedforsecurity=False).hexdigest() == digest)


@contextmanager
def _directory(parent, name):
    fd = os.open(name, _FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _stat(fd, name):
    return os.stat(name, dir_fd=fd, follow_symlinks=False)


def _scope(row):
    if row["legacy"]:
        require(row["downloader"] == "motrix" and not row["subdir"])
        return ["incoming"]
    parts = ["incoming", "Cue"]
    if row["subdir"]:
        require(re.fullmatch(r"[a-f0-9]{32}", row["id"]) and row["subdir"] == "retry-" + row["id"])
        parts.append(row["subdir"])
    return parts


def _inventory(fd, row, info, device):
    """Allow only explicit file names or their downloader-specific aliases."""
    motrix = row["downloader"] == "motrix"
    name = _part(info["name"])
    require(
        name.casefold() not in {"cue", "downloads", "ready", "incoming"}
        and not name.casefold().startswith("retry-")
    )
    if info["empty"]:
        require(motrix and not info["files"] and not info["is_dir"])
        if row["subdir"]:
            require(not os.listdir(fd))
        return {}
    require(0 < len(info["files"]) <= 2048)
    explicit = set()
    dirs = set()
    for f in info["files"]:
        components = tuple(_part(x) for x in f.split("/"))
        require(len(components) < 24)
        if info["is_dir"]:
            components = (name, *components)
        else:
            require(components == (name,))
        require(components not in explicit)
        explicit.add(components)
        dirs.update(components[:i] for i in range(1, len(components)))
    require(not dirs.intersection(explicit))
    require(len({unicodedata.normalize("NFC", "/".join(x)).casefold() for x in explicit}) == len(explicit))
    require(motrix or info.get("count") == len(explicit))
    paths = {}
    seen = set()
    controls = set()
    if motrix and row["subdir"] and re.fullmatch("[a-f0-9]{40}", row["digest"]):
        controls = {row["digest"] + ".torrent", row["digest"].upper() + ".torrent"}
        require(name not in controls)

    def visit(parent, path):
        require(len(paths) < 4096)
        s = _stat(parent, path[-1])
        ident = _entry(s, info)
        require(ident[0] == device)
        paths[path] = ident
        if ident[2]:
            require(path in dirs)
            with _directory(parent, path[-1]) as d:
                require(_identity(os.fstat(d)) == ident)
                for part in os.listdir(d):
                    visit(d, (*path, _part(part)))
        elif len(path) == 1 and path[0] in controls:
            _torrent(parent, path[0], row["digest"], ident)
        elif motrix and path == (name + ".aria2",):
            require(path not in explicit)
        else:
            target = path
            if not motrix:
                if path[-1].endswith(".xltd"):
                    target = (*path[:-1], path[-1][:-5])
                    require(path not in explicit)
                else:
                    require(info["is_dir"])
            require(target in explicit and target not in seen)
            if "sizes" in info:
                rel = "/".join(target[1:] if info["is_dir"] else target)
                size = info["sizes"][rel]
                require(s.st_size <= size if path != target else s.st_size == size)
            seen.add(target)

    names = {name, name + (".aria2" if motrix else ".xltd")}
    if row["subdir"]:
        actual = set(os.listdir(fd))
        require(len(controls & actual) <= 1)
        names.update(controls & actual)
        require(actual <= names)
    for entry in names:
        try:
            _stat(fd, entry)
        except FileNotFoundError:
            continue
        visit(fd, (entry,))
    if not motrix and paths:
        # A failed unlink can leave just a subtitle or an empty folder. Only
        # a saved inode inventory may prove that surviving subset belongs here.
        resuming = info.get("status") == "absent" and row["delete_proof"]
        if not resuming:
            require(any(p[-1].endswith(".xltd") and not x[2] for p, x in paths.items()))
            if "sizes" in info:
                require(info["total"] == row["total"])
                if seen != explicit:
                    # Thunder may not have created all placeholder files when
                    # a transfer was stopped before the first byte arrived.
                    require(
                        info.get("status") == "absent"
                        and row["downloaded"] == 0
                        and seen < explicit
                        and all(
                            path[-1].endswith(".xltd") and identity[3] == 0
                            for path, identity in paths.items() if not identity[2]
                        )
                    )
    return paths


def inventory(base, row, info):
    """Check every ancestor using directory handles, including the mount itself."""
    parts = _scope(row)
    ancestors = []

    def walk(fd, components):
        ident = _identity(os.fstat(fd))
        require(not ancestors or ident[0] == ancestors[0][0])
        ancestors.append(ident)
        if components:
            if components == [row["subdir"]] and info.get("status") == "absent":
                try:
                    _stat(fd, components[0])
                except FileNotFoundError:
                    # Only the exclusive job folder may be missing. Never
                    # interpret missing storage or a missing mount as success.
                    return None
            with _directory(fd, components[0]) as child:
                return walk(child, components[1:])
        return tuple(ancestors), _inventory(fd, row, info, ident[0])

    with _directory(None, base) as fd:
        return walk(fd, parts)


def clean(base, row, info, plan):
    """Called only after positive remote removal. No creation, writes or recursion on unknown names."""
    ancestors, expected = plan
    roots, remaining = inventory(base, row, info)
    require(ancestors == roots)
    # The downloader can discard its own progress file when stopped.
    require(all(expected.get(k) == v for k, v in remaining.items()))
    removable = {(info["name"] + ".aria2",)}
    if row["downloader"] == "motrix" and row["subdir"]:
        removable.update((s + ".torrent",) for s in (row["digest"], row["digest"].upper()))
    require((expected.keys() - remaining.keys()) <= removable)
    parts = _scope(row)

    def prune(fd, prefix):
        for path, ident in remaining.items():
            if path[:-1] != prefix:
                continue
            name = path[-1]
            require(_entry(_stat(fd, name), info) == ident)
            if ident[2]:
                with _directory(fd, name) as child:
                    require(_identity(os.fstat(child)) == ident)
                    prune(child, path)
                require(_identity(_stat(fd, name)) == ident)
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)

    def descend(fd, i):
        require(_identity(os.fstat(fd)) == ancestors[i])
        if i == len(parts):
            prune(fd, ())
            require(not _inventory(fd, row, info, ancestors[0][0]))
            return
        name = parts[i]
        with _directory(fd, name) as child:
            descend(child, i + 1)
        if row["subdir"] and i == len(parts) - 1:
            require(_identity(_stat(fd, name)) == ancestors[-1])
            os.rmdir(name, dir_fd=fd)

    with _directory(None, base) as fd:
        descend(fd, 0)


def proof(row, info, plan):
    """Persist file identities before the external operation, never a confirmation."""
    ancestors, paths = plan
    return json.dumps(
        {
            "owner": [row[k] for k in ("id", "remote", "digest", "downloader", "subdir", "legacy")],
            "info": info,
            "parents": ancestors,
            "entries": [[parts, identity] for parts, identity in paths.items()],
        },
        separators=(",", ":"),
    )


def restore(row):
    if not row["delete_proof"]:
        return None
    saved = json.loads(row["delete_proof"])
    require(saved["owner"] == [row[k] for k in ("id", "remote", "digest", "downloader", "subdir", "legacy")])
    require(isinstance(saved["info"], dict) and _part(saved["info"]["name"]))
    return saved


def verify_saved(saved, info, plan):
    """A retry can only narrow an earlier verified manifest, never expand it."""
    if not saved:
        return
    ancestors, paths = plan
    before = saved["info"]
    require(
        all(
            info.get(k) == before.get(k)
            for k in (
                "name",
                "files",
                "key",
                "is_dir",
                "empty",
                "count",
                "total",
            )
        )
    )
    require(tuple(tuple(p) for p in saved["parents"]) == ancestors)
    recorded = {tuple(parts): tuple(identity) for parts, identity in saved["entries"]}
    for parts, identity in paths.items():
        previous = recorded.get(parts)
        require(previous and identity[: len(previous)] == previous)
