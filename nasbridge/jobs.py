"""Persist ownership before a create request and never replay an ambiguous write."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from pathlib import Path

from . import adapters, cleanup
from ._download import magnet_ids
from .auto_source import MAX_CANDIDATES
from .config import enabled_engines
from .inventory import publication_candidates, recovered_files
from .publish import PublishError, publish

PUBLIC = (
    "id",
    "title",
    "downloader",
    "status",
    "progress",
    "message",
    "created_at",
    "kind",
    "source_rid",
    "speed",
    "downloaded",
    "total",
    "seeds",
    "peers",
    "sampled_at",
    "zero_since",
)
CHANGEABLE = {"queued", "downloading", "paused", "error"}
MAX_GAP = 75
ZERO_LIMIT = 10 * 60
METRICS = ("speed", "downloaded", "total", "seeds", "peers")
AUTO_MESSAGES = {
    "watching": "连续 10 分钟零速且无进度，将暂停原任务并自动换源",
    "switching": "正在核对并暂停原任务，请勿重复操作",
    "switched": "已自动换源，原任务已暂停，文件保留",
    "exhausted": "已无符合条件的其他片源，请手动换源",
    "failed": "自动换源未确认，原任务可能已暂停，请手动核对下载器",
    "paused": "新片源未确认接收，原任务已暂停，请手动核对下载器",
}


def sample(row, report, now):
    """Missing information or a polling gap is never evidence of a continuous stall."""
    values = {
        k: v if type(v) is int and 0 <= v < 2**63 else None
        for k in METRICS
        for v in [report.get(k)]
    }
    values.update(sampled_at=now, zero_since=None)
    if report.get("status") != "downloading":
        values["speed"] = None
        return values
    if values["speed"] != 0:
        return values
    gap = now - (row["sampled_at"] or 0)
    moved = any(
        a is not None and b is not None and a != b
        for a, b in (
            (values["downloaded"], row["downloaded"]),
            (report.get("progress"), row["progress"]),
        )
    )
    continued = (
        0 <= gap <= MAX_GAP
        and row["status"] == "downloading"
        and row["speed"] == 0
        and row["zero_since"] is not None
        and not moved
    )
    values["zero_since"] = row["zero_since"] if continued else now
    return values


def safe_rid(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.:-]{1,256}", value):
        return None
    if re.search(r"(?i)(?:magnet:|btih|[a-f0-9]{40}|token:|password:)", value):
        return None
    return value


class Declined(Exception):
    """Safe to return to the browser. No task was created."""


def clean_title(value):
    if re.search(
        r"(?i)magnet:|btih|https?://|[a-f0-9]{40}|(?:token|secret|password|cookie|authorization)\s*[:=]",
        value,
    ):
        return "NAS 下载"
    return (
        re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]+", " ", value).strip()[:200]
        or "NAS 下载"
    )


class Jobs:
    def __init__(self, state: Path, base: Path):
        self.base = base
        self.engines = enabled_engines()
        self.ready = dict.fromkeys(self.engines, False)
        self.init_time = time.monotonic()
        self.last_tick = self.init_time
        self.guard = asyncio.Semaphore(4)
        self.locks = {}
        self.tickets = {}
        self.delete_lock = asyncio.Lock()
        self.db = sqlite3.connect(
            state / "jobs.sqlite", isolation_level=None, timeout=8
        )
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL,
                downloader TEXT NOT NULL, status TEXT NOT NULL, remote TEXT, progress REAL,
                message TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, legacy INTEGER DEFAULT 0,
                failover INTEGER DEFAULT 0, snapshot TEXT, seen_at INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS retired(id TEXT PRIMARY KEY);
            UPDATE jobs SET status='delete_check',message='删除被中断，请核对下载器和原文件，未自动重试' WHERE status='deleting';
            CREATE UNIQUE INDEX IF NOT EXISTS remote ON jobs(downloader,remote) WHERE remote IS NOT NULL;
            UPDATE jobs SET status='unknown',message='上次提交被中断，请先到下载器核对' WHERE status='submitting';
        """)
        # Migrate in place. A confirmed, explicit Thunder -> Motrix handoff
        # is the only case in which two engines can own the same digest.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(jobs)")}
            if "delete_proof" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN delete_proof TEXT")
                self.db.execute("DROP INDEX IF EXISTS owned")
                self.db.execute("DROP INDEX IF EXISTS one_child")
            # Both columns start out NULL for existing and legacy records.
            for name in ("auto_state", "auto_queue"):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE jobs ADD COLUMN {name} TEXT")
            self.db.execute(
                "UPDATE jobs SET auto_state='failed',auto_queue=NULL WHERE auto_state='switching'"
            )
            if "parent_id" not in columns:
                for name in (
                    *METRICS,
                    "sampled_at",
                    "zero_since",
                    "parent_id",
                    "subdir",
                    "source_rid",
                ):
                    type_name = (
                        "TEXT"
                        if name in ("parent_id", "subdir", "source_rid")
                        else "INTEGER"
                    )
                    self.db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {type_name}")
                self.db.execute("DROP INDEX IF EXISTS owned")
            self.db.execute(
                "UPDATE jobs SET zero_since=NULL WHERE auto_state='watching'"
            )
            self.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS owned ON jobs(digest,downloader) WHERE status NOT IN ('rejected','archived')"
            )
            self.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS one_child ON jobs(parent_id) WHERE parent_id IS NOT NULL AND status NOT IN ('rejected','archived')"
            )
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        # Import only an explicitly verified earlier job. No downloader is contacted here.
        seed = state / "carry-over.json"
        if "motrix" in self.engines and seed.exists():
            v = json.loads(seed.read_text())
            if self.db.execute(
                "SELECT 1 FROM retired WHERE id=?", (v["id"],)
            ).fetchone():
                return
            if not re.fullmatch("[0-9a-f]{40}", v["digest"]) or not re.fullmatch(
                "[A-Za-z0-9_-]{1,128}", v["remote"]
            ):
                raise RuntimeError("历史下载记录格式不正确")
            self.db.execute(
                """INSERT OR IGNORE INTO jobs(id,digest,title,kind,downloader,status,remote,created_at,legacy)
                VALUES(?,?,?,'movie','motrix','queued',?,?,1)""",
                (
                    v["id"],
                    v["digest"],
                    clean_title(v["title"]),
                    v["remote"],
                    v["created_at"],
                ),
            )

    def _row(self, jid):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row or row["status"] == "archived":
            raise Declined("未找到派中的这条任务")
        return row

    def _view(self, row):
        data = {k: row[k] for k in PUBLIC}
        at = row["sampled_at"]
        fresh = at is not None and 0 <= time.time() - at <= MAX_GAP
        if not fresh:
            data.update(speed=None, seeds=None, peers=None, zero_since=None)
        data["stalled"] = bool(
            fresh
            and row["status"] == "downloading"
            and row["speed"] == 0
            and row["zero_since"] is not None
            and at - row["zero_since"] >= ZERO_LIMIT
        )
        eligible = bool(
            row["status"] in CHANGEABLE
            and row["downloader"] in self.engines
            and row["remote"]
            and re.fullmatch("[a-f0-9]{40}", row["digest"])
            and not self.db.execute(
                "SELECT 1 FROM jobs WHERE parent_id=? AND status NOT IN ('rejected','archived')",
                (row["id"],),
            ).fetchone()
        )
        data["can_delete"] = bool(
            (eligible or row["status"] in ("replaced", "delete_check"))
            and row["remote"]
            and row["downloader"] in self.engines
            and re.fullmatch("[a-f0-9]{40}", row["digest"])
            and not row["snapshot"]
            and (row["progress"] or 0) < 100
            and not self.db.execute(
                "SELECT 1 FROM jobs WHERE parent_id=? AND status IN ('submitting','unknown','deleting','delete_check')",
                (row["id"],),
            ).fetchone()
        )
        data["can_replace"] = eligible
        data["can_switch"] = eligible and row["downloader"] == "thunder" and "motrix" in self.engines
        state = row["auto_state"]
        data.update(
            auto_source=bool(state), auto_status="failed" if state == "paused" else state,
            auto_remaining=len(json.loads(row["auto_queue"] or "[]")),
            auto_message=AUTO_MESSAGES.get(state, ""),
        )
        return data

    def public(self, jid):
        return self._view(self._row(jid))

    def tasks(self):
        return [
            self._view(r)
            for r in self.db.execute(
                "SELECT * FROM jobs WHERE status NOT IN ('rejected','archived') AND downloader IN (?,?) "
                "ORDER BY created_at DESC,rowid DESC LIMIT 160",
                (*self.engines, None, None)[:2],
            )
        ]

    def set(self, jid, **kw):
        self.db.execute(
            "UPDATE jobs SET " + ",".join(k + "=?" for k in kw) + " WHERE id=?",
            (*kw.values(), jid),
        )

    def storage(self):
        for directory in (
            self.base,
            self.base / "incoming",
            self.base / "incoming/Cue",
            self.base / "ready",
        ):
            if (
                directory.is_symlink()
                or not directory.is_dir()
                or not os.access(directory, os.R_OK | os.X_OK)
            ):
                raise Declined("共享目录不可用，未投递")
        if not os.access(self.base / "ready", os.W_OK) or not os.access(
            self.base, os.W_OK
        ):
            raise Declined("入库目录不可写，未投递")

    async def probe(self, engine):
        if engine not in self.engines:
            return
        try:
            self.storage()
            async with asyncio.timeout(24):
                await adapters.probe(engine)
            self.ready[engine] = True
        except Exception:  # noqa: BLE001 - an unavailable service must not block its peer
            self.ready[engine] = False

    async def submit(self, magnet, title, downloader, kind, *, source_rid=None, auto_candidates=None):
        hashes = magnet_ids(magnet)
        digests = [s for s in hashes if len(s) == 40]
        if (
            len(digests) != 1
            or not self.engines
            or downloader not in ("auto", *self.engines)
            or kind not in ("movie", "tv")
        ):
            raise Declined("资源或下载选项无效")
        digest = digests[0]
        policy = {}
        if auto_candidates is not None:
            if (
                not safe_rid(source_rid) or not isinstance(auto_candidates, list)
                or len(auto_candidates) > MAX_CANDIDATES
            ):
                raise Declined("自动换源参数无效")
            known = {digest}
            frozen = []
            for candidate in auto_candidates:
                if (
                    not isinstance(candidate, dict) or not safe_rid(candidate.get("rid"))
                    or not isinstance(candidate.get("digest"), str)
                    or not re.fullmatch("[a-f0-9]{40}", candidate["digest"])
                    or not isinstance(candidate.get("title"), str)
                    or not candidate["title"].strip()
                ):
                    raise Declined("候选片源无法核验")
                if candidate["digest"] in known or candidate["rid"] == source_rid:
                    continue
                known.add(candidate["digest"])
                frozen.append({
                    "rid": candidate["rid"], "digest": candidate["digest"],
                    "title": clean_title(candidate["title"]),
                })
            policy = {
                "auto_state": "watching" if frozen else "exhausted",
                "auto_queue": json.dumps(frozen),
            }
        self.storage()
        rid = uuid.uuid4().hex
        order = self.engines if downloader == "auto" else (downloader,)
        async with self.guard:
            if self.delete_lock.locked():
                raise Declined("正在清理下载文件，请稍后再提交")
            same = self.db.execute(
                "SELECT id,downloader FROM jobs WHERE digest=? AND status NOT IN ('rejected','archived') ORDER BY (status='replaced'),rowid DESC",
                (digest,),
            ).fetchone()
            if same:
                if same["downloader"] not in self.engines:
                    raise Declined("该资源已有任务，请先在原下载器核对")
                return {"task": self.public(same["id"]), "duplicate": True}
            if (
                self.db.execute(
                    "SELECT COUNT(*) FROM jobs WHERE created_at>? AND legacy=0",
                    (int(time.time()) - 60,),
                ).fetchone()[0]
                >= 20
            ):
                raise Declined("提交太频繁，请稍后再试")
            self.db.execute(
                """INSERT INTO jobs(id,digest,title,kind,downloader,status,created_at,source_rid)
                                VALUES(?,?,?,?,?,'submitting',?,?)""",
                (
                    rid,
                    digest,
                    clean_title(title),
                    kind,
                    order[0],
                    int(time.time()),
                    safe_rid(source_rid),
                ),
            )
            for i, engine in enumerate(order):
                self.set(
                    rid,
                    downloader=engine,
                    failover=i,
                    message="迅雷未能接单，正在转交 Motrix" if i else "",
                )
                try:
                    async with asyncio.timeout(45):
                        remote = await adapters.submit(engine, magnet)
                    self.set(
                        rid,
                        remote=remote,
                        status="queued",
                        message="迅雷未接单，已由 Motrix 接收" if i else "",
                        **policy,
                    )
                except adapters.Rejected as exc:
                    if i + 1 < len(order):
                        continue
                    self.set(rid, status="rejected", message=str(exc))
                    raise Declined(
                        ("迅雷和 Motrix 均未接单。" if i else "") + str(exc)
                    ) from None
                except adapters.Conflict as exc:
                    self.set(rid, status="rejected", message=str(exc))
                    raise Declined(str(exc)) from None
                except (Exception, asyncio.CancelledError) as exc:
                    self.set(
                        rid,
                        status="unknown",
                        message="提交结果未知，请先核对下载器。为避免重复下载，未重新投递",
                    )
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                break
            return {"task": self.public(rid), "duplicate": False}

    @staticmethod
    def _directory(row):
        if row["legacy"]:
            return "/downloads"
        if not row["subdir"]:
            return None
        if row["subdir"] != "retry-" + row["id"] or not re.fullmatch(
            "[a-f0-9]{32}", row["id"]
        ):
            raise Declined("任务目录标识无效")
        return (
            os.environ[row["downloader"].upper() + "_DIR"].rstrip("/")
            + "/"
            + row["subdir"]
        )

    async def switch(self, jid):
        return await self._change(jid)

    async def replace(self, jid, rid, magnet, title, *, downloader=None):
        if downloader is not None and downloader not in self.engines:
            raise Declined("请选择已启用的下载器")
        if not rid or not magnet:
            raise Declined("请在换源列表选择一个资源")
        return await self._change(jid, rid, magnet, title, downloader=downloader)

    def _next_source(self, row):
        queue = json.loads(row["auto_queue"] or "[]")
        while queue:
            choice = queue.pop(0)
            if not self.db.execute(
                "SELECT 1 FROM jobs WHERE digest=? AND status NOT IN ('rejected','archived')",
                (choice["digest"],),
            ).fetchone():
                return choice, queue
        self.set(row["id"], auto_state="exhausted", auto_queue=None)
        return None, []

    @staticmethod
    def _stuck(row, current):
        return (
            current.get("status") == "downloading"
            and type(current.get("speed")) is int and current["speed"] == 0
            and type(current.get("downloaded")) is int
            and type(current.get("total")) is int
            and 0 <= current["downloaded"] == row["downloaded"] < current["total"] == row["total"]
            and current.get("progress") == row["progress"]
            and (row["progress"] or 0) < 100
            and not row["snapshot"]
        )

    async def _change(self, jid, rid=None, magnet=None, title=None, *, downloader=None, automatic=False):
        """New files never share a writable destination with the prior engine."""
        self._row(jid)
        async with self.guard, self.locks.setdefault(jid, asyncio.Lock()):
            old = self._row(jid)
            if automatic:
                preview = self._view(old)
                if (
                    old["auto_state"] != "watching" or old["legacy"]
                    or not preview["can_replace"] or not preview["stalled"]
                    or self.tickets.get(jid, (0,))[0] > time.monotonic()
                ):
                    return
                choice, remaining = self._next_source(old)
                if not choice:
                    return
                rid, title = choice["rid"], choice["title"]
                magnet = "magnet:?xt=urn:btih:" + choice["digest"]
            switching = rid is None
            if not self._view(old)["can_switch" if switching else "can_replace"]:
                raise Declined("原任务已完成、已经切换或等待核对，请刷新任务列表")
            self.storage()
            dest = "motrix" if switching else (downloader or old["downloader"])
            if dest not in self.engines:
                raise Declined("此下载器未启用")
            try:
                async with asyncio.timeout(32):
                    directory = self._directory(old)
                    current = await adapters.poll(
                        old["downloader"], old["remote"], directory=directory
                    )
                    if automatic and (
                        not self._stuck(old, current) or not self._view(old)["stalled"]
                    ):
                        self.set(jid, zero_since=None, speed=None, sampled_at=None)
                        return
                    if current["status"] not in CHANGEABLE:
                        raise Declined("原任务已完成或正在交接，请刷新任务列表")
                    if switching:
                        magnet = await adapters.thunder_source(
                            old["remote"], old["digest"], directory=directory
                        )
                        title = old["title"]
            except (adapters.AdapterError, TimeoutError, KeyError):
                raise Declined("无法核对原任务和下载目录，未切换") from None
            hashes = [d for d in magnet_ids(magnet) if len(d) == 40]
            if len(hashes) != 1 or (switching and hashes[0] != old["digest"]):
                raise Declined("未能确认资源身份，未切换")
            digest = hashes[0]
            if not switching and digest == old["digest"]:
                raise Declined("这是原来的下载源，请选择另一个版本")
            if self.db.execute(
                "SELECT 1 FROM jobs WHERE digest=? AND id!=? AND status NOT IN ('rejected','archived')",
                (digest, jid),
            ).fetchone():
                raise Declined("所选资源已有任务，请核对任务列表")
            if (
                self.db.execute(
                    "SELECT COUNT(*) FROM jobs WHERE created_at>? AND legacy=0",
                    (int(time.time()) - 60,),
                ).fetchone()[0]
                >= 20
            ):
                raise Declined("提交太频繁，请稍后再试")
            if self.delete_lock.locked():
                raise Declined("正在清理下载文件，请稍后再试")
            child = uuid.uuid4().hex
            directory = "retry-" + child
            parent = self.base / "incoming/Cue"
            try:
                if parent.resolve(strict=True) != parent:
                    raise OSError
                fd = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
                try:
                    os.mkdir(directory, mode=0o700, dir_fd=fd)
                finally:
                    os.close(fd)
            except OSError:
                raise Declined("无法建立独立下载目录，原任务保持不变") from None
            self.db.execute(
                """INSERT INTO jobs(id,digest,title,kind,downloader,status,created_at,parent_id,subdir,source_rid)
                VALUES(?,?,?,?,?,'submitting',?,?,?,?)""",
                (
                    child,
                    digest,
                    clean_title(title or old["title"]),
                    old["kind"],
                    dest,
                    int(time.time()),
                    jid,
                    directory,
                    old["source_rid"] if switching else safe_rid(rid),
                ),
            )
            if automatic:
                # Persist the one-way transition before the first external write.
                # Recovery never replays an unconfirmed pause or submission.
                self.set(jid, auto_state="switching", auto_queue=None)
                try:
                    async with asyncio.timeout(22):
                        await adapters.pause_owned(
                            old["downloader"], old["remote"], old["digest"],
                            old["downloaded"], old["total"], directory=self._directory(old),
                        )
                except (Exception, asyncio.CancelledError) as exc:
                    self.set(child, status="rejected", message="未获得原任务的暂停确认")
                    self.set(jid, auto_state="failed", speed=None, zero_since=None)
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    return
                self.set(jid, status="paused", speed=None, zero_since=None, auto_state="paused")
            try:
                async with asyncio.timeout(46):
                    remote = await adapters.submit(dest, magnet, subdir=directory)
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self.set(
                        child,
                        remote=remote,
                        status="queued",
                        message="已自动换源，原任务已暂停" if automatic else "新任务已接收，原下载保留",
                        auto_state="watching" if automatic else None,
                        auto_queue=json.dumps(remaining) if automatic else None,
                    )
                    self.set(
                        jid,
                        status="replaced",
                        message=AUTO_MESSAGES["switched"] if automatic else (
                            ("已切到 Motrix" if switching else "已换源")
                            + "，原任务仍保留在下载器，仅跟踪新任务入库"
                        ),
                        auto_state="switched" if automatic else None,
                        auto_queue=None,
                        speed=None,
                        zero_since=None,
                        seeds=None,
                        peers=None,
                    )
                    self.db.execute("COMMIT")
                except BaseException:
                    self.db.execute("ROLLBACK")
                    raise
            except (adapters.Rejected, adapters.Conflict) as exc:
                self.set(child, status="rejected", message=str(exc))
                # Never remove, truncate, rename or pause any download.
                raise Declined(str(exc) + "，未切换，原任务保留") from None
            except (Exception, asyncio.CancelledError) as exc:
                self.set(
                    child,
                    status="unknown",
                    message="新任务回执未确认，暂不切换，请在下载器核对",
                )
                if not automatic and old["auto_state"]:
                    self.set(jid, auto_state="failed", auto_queue=None)
                if isinstance(exc, asyncio.CancelledError):
                    raise
            return {"task": self.public(child), "duplicate": False}

    async def _delete_plan(self, row):
        if not self._view(row)["can_delete"]:
            raise Declined("只能删除由派创建、仍在下载器中且尚未完成的任务")
        self.storage()
        kind = row["downloader"]
        directory = self._directory(row)
        try:
            async with asyncio.timeout(30):
                saved = cleanup.restore(row)
                if row["status"] == "delete_check":
                    info = await adapters.recovery_info(
                        kind,
                        row["remote"],
                        row["digest"],
                        saved["info"] if saved else None,
                        row["total"],
                        directory=directory,
                    )
                else:
                    try:
                        info = await adapters.deletion_info(
                            kind, row["remote"], row["digest"], directory=directory
                        )
                    except adapters.AdapterError:
                        if row["status"] != "replaced":
                            raise
                        # No prior deletion evidence: only an absent record may
                        # be archived here. Never rebuild a replaced task by title.
                        info = await adapters.recovery_info(
                            kind,
                            row["remote"],
                            row["digest"],
                            None,
                            None,
                            directory=directory,
                        )
                if info is None:
                    info = {
                        "status": "absent",
                        "name": "未确认可清理的文件",
                        "is_dir": False,
                        "files": [],
                        "empty": True,
                    }
                if info["status"] not in CHANGEABLE | {"absent"} or clean_title(info["name"]) != info["name"]:
                    raise ValueError
                action = "delete"
                plan = None
                if info["status"] == "absent":
                    action = "forget" if info["empty"] else "cleanup"
                if action != "forget":
                    await adapters.check_peer(kind, info, directory=directory)
                    plan = await asyncio.to_thread(cleanup.inventory, self.base, row, info)
                    if plan is not None:
                        cleanup.verify_saved(saved, info, plan)
                    if action == "cleanup" and (plan is None or not plan[1] and not row["subdir"]):
                        action = "forget"
                binding = tuple(
                    row[k]
                    for k in (
                        "id",
                        "downloader",
                        "remote",
                        "digest",
                        "legacy",
                        "subdir",
                        "status",
                    )
                )
                return binding, info, plan, action
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            TimeoutError,
            adapters.AdapterError,
        ):
            raise Declined("无法核实任务归属或文件清单，已保护文件。请检查下载器、共享文件或硬链接") from None

    async def delete_preview(self, jid):
        self._row(jid)
        async with self.guard, self.locks.setdefault(jid, asyncio.Lock()):
            row = self._row(jid)
            evidence = await self._delete_plan(row)
            info = evidence[1]
            ticket = secrets.token_hex(32)
            self.tickets = {k: v for k, v in self.tickets.items() if v[0] > time.monotonic() and k != jid}
            if len(self.tickets) >= 64:
                raise Declined("待确认的任务过多，请稍后再试")
            self.tickets[jid] = (time.monotonic() + 120, ticket, evidence)
            return {
                "id": jid,
                "title": row["title"],
                "downloader": row["downloader"],
                "action": evidence[3],
                "file_count": sum(not ident[2] for ident in evidence[2][1].values()) if evidence[2] else 0,
                "name": info["name"],
                "is_dir": info["is_dir"],
                "empty": info["empty"],
                "downloaded": row["downloaded"],
                "total": row["total"],
                "confirmation": ticket,
                "expires_at": int(time.time()) + 120,
            }

    async def delete(self, jid, confirmation):
        self._row(jid)
        async with (
            self.guard,
            self.locks.setdefault(jid, asyncio.Lock()),
            self.delete_lock,
        ):
            row = self._row(jid)
            saved = self.tickets.get(jid)
            if (
                not saved
                or time.monotonic() >= saved[0]
                or not isinstance(confirmation, str)
                or not re.fullmatch(r"[a-f0-9]{64}", confirmation)
                or not secrets.compare_digest(saved[1], confirmation)
            ):
                raise Declined("确认已失效，请重新核对任务")
            del self.tickets[jid]
            if self.db.execute("SELECT 1 FROM jobs WHERE status='submitting'").fetchone():
                raise Declined("请等待新下载提交完成后再确认")
            evidence = await self._delete_plan(row)
            if evidence != saved[2] or time.monotonic() >= saved[0]:
                raise Declined("任务或文件已变化，请重新核对")
            _, info, plan, action = evidence
            kind = row["downloader"]
            directory = self._directory(row)
            self.set(
                jid,
                status="deleting",
                delete_proof=cleanup.proof(row, info, plan) if plan is not None else row["delete_proof"],
                auto_state=None,
                auto_queue=None,
                speed=None,
                zero_since=None,
                message="正在核对下载器移除回执",
            )
            try:
                async with asyncio.timeout(40):
                    if action == "delete":
                        await adapters.delete_owned(
                            kind, row["remote"], row["digest"], info, directory=directory
                        )
                    if action != "forget":
                        await adapters.check_peer(kind, info, directory=directory)
                if action != "forget":
                    await asyncio.to_thread(cleanup.clean, self.base, row, info, plan)
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    if row["legacy"]:
                        self.db.execute("INSERT OR IGNORE INTO retired(id) VALUES(?)", (jid,))
                    # Retain the original owner for replacement chains, even
                    # when its child has already been handed off to the library.
                    if (
                        action == "forget"
                        or self.db.execute("SELECT 1 FROM jobs WHERE parent_id=?", (jid,)).fetchone()
                    ):
                        self.set(
                            jid,
                            status="archived",
                            delete_proof=None,
                            message="仅归档记录" if action == "forget" else "已删除",
                        )
                    else:
                        self.db.execute("DELETE FROM jobs WHERE id=?", (jid,))
                    self.db.execute("COMMIT")
                except BaseException:
                    self.db.execute("ROLLBACK")
                    raise
            except (Exception, asyncio.CancelledError) as exc:
                msg = "清理未完成，未自动重试。请重新核对任务和残留文件"
                self.set(jid, status="delete_check", message=msg)
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise Declined(msg) from None
            return {"deleted": True, "id": jid, "action": action}

    def manifest(self, row, files):
        if not files or len(files) > 2048:
            raise ValueError
        root = self.base / ("incoming" if row["legacy"] else "incoming/Cue")
        result = []
        for rel in sorted(files):
            p = root / rel
            if (
                not p.is_relative_to(root)
                or p.resolve(strict=True) != p
                or not p.is_file()
            ):
                raise ValueError
            s = p.stat()
            result.append((rel, s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns))
        return json.dumps(result, separators=(",", ":"))

    async def follow(self, row):
        jid = row["id"]
        async with self.locks.setdefault(jid, asyncio.Lock()):
            try:
                row = self._row(jid)
            except Declined:
                return
            if row["downloader"] not in self.engines:
                return
            if row["status"] in CHANGEABLE or row["status"] == "complete":
                await self._poll(row)
            latest = self._row(jid)
            if latest["auto_state"] != "watching":
                return
            if latest["status"] not in CHANGEABLE:
                self.set(jid, auto_state=None, auto_queue=None)
                return
            if not self._view(latest)["stalled"]:
                return
        # _change takes the same lock as manual actions, then verifies again.
        # Never hold the per-task lock across this call.
        try:
            await self._change(jid, automatic=True)
        except (Declined, OSError, ValueError, KeyError):
            self.db.execute(
                "UPDATE jobs SET auto_state='failed',auto_queue=NULL "
                "WHERE id=? AND auto_state='watching'",
                (jid,),
            )

    async def _poll(self, row):
        jid = row["id"]
        try:
            async with asyncio.timeout(55):
                r = await adapters.poll(
                    row["downloader"],
                    row["remote"],
                    directory=self._directory(row),
                )
            metrics = sample(row, r, int(time.time()))
            status = r["status"]
            if status in ("complete", "verifying"):
                self.set(jid, auto_state=None, auto_queue=None, **metrics)
            msg = r.get("message") or ""
            if row["failover"] and not msg:
                msg = "迅雷未接单，已改用 Motrix"
            if row["legacy"] and not msg:
                msg = "原有任务，保留原下载位置"
            if status == "verifying":
                root = self.base / ("incoming" if row["legacy"] else "incoming/Cue")
                try:
                    r["files"] = await asyncio.to_thread(
                        recovered_files,
                        root / (row["subdir"] or ""),
                        r["receipt"],
                        row["digest"],
                    )
                except (OSError, ValueError):
                    self.set(
                        jid,
                        status="complete",
                        progress=100,
                        snapshot=None,
                        seen_at=0,
                        message="已下载，文件数、大小或目录仍需核实，暂未交接",
                    )
                    return
                status = "complete"
            if status != "complete":
                self.set(
                    jid,
                    status=status,
                    progress=r["progress"],
                    **metrics,
                    message=msg,
                    snapshot=None,
                    seen_at=0,
                )
                return
            if row["kind"] == "tv":
                self.set(
                    jid,
                    status="complete",
                    progress=100,
                    message="剧集仅下载，未交给电影库",
                )
                return
            files = r["files"]
            if row["subdir"]:
                if any(
                    not x or any(p in ("", ".", "..") for p in x.split("/"))
                    for x in files
                ):
                    raise ValueError
                files = [row["subdir"] + "/" + x for x in files]
            try:
                manifest = await asyncio.to_thread(self.manifest, row, files)
            except (ValueError, OSError):
                self.set(
                    jid,
                    status="complete",
                    progress=100,
                    snapshot=None,
                    seen_at=0,
                    message="下载器已完成，等待核对磁盘文件",
                )
                return
            if row["snapshot"] != manifest or not row["seen_at"]:
                self.set(
                    jid,
                    status="complete",
                    progress=100,
                    snapshot=manifest,
                    seen_at=int(time.time()),
                    message="正在确认文件写入完成",
                )
                return
            if time.time() - row["seen_at"] < 10:
                return
            try:
                n = await asyncio.to_thread(
                    publish,
                    self.base,
                    jid,
                    publication_candidates(json.loads(manifest)),
                    legacy=bool(row["legacy"]),
                )
            except PublishError as exc:
                self.set(
                    jid, status="complete", progress=100, message="未交接：" + str(exc)
                )
                return
            self.set(
                jid,
                status="published",
                progress=100,
                message=f"已交接 {n} 个文件，识别结果请在 MovieClaw 查看",
                snapshot=None,
            )
        except adapters.AdapterError as exc:
            self.set(
                jid,
                message=str(exc),
                snapshot=None,
                seen_at=0,
                sampled_at=None,
                zero_since=None,
                speed=None,
            )
        except Exception:  # noqa: BLE001 - keep the queue running and suppress remote data
            self.set(
                jid,
                message="核对进度或发布时遇到异常，保留原文件，稍后重试",
                sampled_at=None,
                zero_since=None,
                speed=None,
                snapshot=None,
                seen_at=0,
            )

    async def run(self):
        last_probe = 0
        while True:
            try:
                self.last_tick = time.monotonic()
                if self.last_tick - last_probe >= 60:
                    await asyncio.gather(*(self.probe(engine) for engine in self.engines))
                    last_probe = time.monotonic()
                rows = self.db.execute(
                    """SELECT * FROM jobs WHERE remote IS NOT NULL AND downloader IN (?,?) AND
                    (status IN ('queued','downloading','paused','error') OR (status='complete' AND kind='movie'))""",
                    (*self.engines, None, None)[:2],
                ).fetchall()
                for i in range(0, len(rows), 4):
                    self.last_tick = time.monotonic()
                    await asyncio.gather(*(self.follow(row) for row in rows[i : i + 4]))
            except Exception:  # noqa: BLE001 - preserve the polling loop after a failed cycle
                print("任务巡检异常，稍后重试", flush=True)
            await asyncio.sleep(15)
