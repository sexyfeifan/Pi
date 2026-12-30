"""Isolated switch / replacement tests with a real legacy DB and real hard links."""

import asyncio
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from nasbridge import adapters
from nasbridge.jobs import Declined, Jobs

OLD = "0" * 32
DIGEST = "a" * 40
ORIGINAL = "magnet:?xt=urn:btih:" + DIGEST + "&dn=Original"
ALTERNATE = "magnet:?xt=urn:btih:" + "b" * 40
THUNDER = "/downloads/Cue"
MOTRIX = "/other/Cue"
OLD_REMOTE = "old-thunder-receipt"
NEW_REMOTE = "new-receipt"

# Schema shipped before the switch feature. The prior 'owned' index forbade
# the same digest on a second downloader even for an explicit handoff.
OLD_SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL,
    downloader TEXT NOT NULL, status TEXT NOT NULL, remote TEXT, progress REAL,
    message TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, legacy INTEGER DEFAULT 0,
    failover INTEGER DEFAULT 0, snapshot TEXT, seen_at INTEGER DEFAULT 0
);
CREATE UNIQUE INDEX owned ON jobs(digest) WHERE status!='rejected';
CREATE UNIQUE INDEX remote ON jobs(downloader,remote) WHERE remote IS NOT NULL;
"""


class SwitchIntegration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PI_MODE": "both"}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = root / "state"
        self.state.mkdir()
        self.base = root / "media"
        self.incoming = self.base / "incoming" / "Cue"
        self.ready = self.base / "ready"
        self.incoming.mkdir(parents=True)
        self.ready.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "THUNDER_DIR": THUNDER + "/", "MOTRIX_DIR": MOTRIX + "/",
        }))
        with closing(sqlite3.connect(self.state / "jobs.sqlite")) as db:
            db.executescript(OLD_SCHEMA)
            db.execute(
                """INSERT INTO jobs
                    (id,digest,title,kind,downloader,status,remote,progress,message,created_at)
                    VALUES (?,?,?,'movie','thunder','downloading',?,23.5,'original',10)""",
                (OLD, DIGEST, "Example (2026)", OLD_REMOTE),
            )
            db.commit()
        # Allow only the read APIs and the explicit create operation. Do not
        # pass through any RPC or task control even if a new method is added.
        self.backend = self.enterContext(patch("nasbridge.jobs.adapters", spec_set=[
            "AdapterError", "Conflict", "Rejected", "Uncertain", "poll",
            "thunder_source", "submit",
        ]))
        for name in ("AdapterError", "Conflict", "Rejected", "Uncertain"):
            setattr(self.backend, name, getattr(adapters, name))
        self.backend.poll = AsyncMock(return_value={"status": "downloading", "progress": 23.5})
        self.backend.thunder_source = AsyncMock(return_value=ORIGINAL)
        self.backend.submit = AsyncMock(return_value=NEW_REMOTE)
        self.jobs = Jobs(self.state, self.base)
        self.addCleanup(lambda: self.jobs.db.close())

    def restart(self):
        self.jobs.db.close()
        self.jobs = Jobs(self.state, self.base)

    def row(self, jid=OLD):
        return self.jobs.db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()

    async def replace(self, jid=OLD, magnet=ALTERNATE):
        return await self.jobs.replace(jid, "alt-rid", magnet, "Example (2026) HD")

    async def test_migrate_and_reopen_legacy_schema_without_losing_records(self):
        for _ in range(2):
            record = self.row()
            self.assertEqual(
                tuple(record[k] for k in ("digest", "remote", "progress", "message")),
                (DIGEST, OLD_REMOTE, 23.5, "original"),
            )
            for field in ("parent_id", "subdir", "source_rid", "downloaded", "seeds"):
                self.assertIsNone(record[field])
            self.assertEqual(len(self.jobs.tasks()), 1)
            self.assertTrue(self.jobs.public(OLD)["can_switch"])
            self.assertTrue(self.jobs.public(OLD)["can_replace"])
            self.assertEqual(
                [r[2] for r in self.jobs.db.execute("PRAGMA index_info(owned)")],
                ["digest", "downloader"],
            )
            self.restart()
        self.assertEqual(self.backend.mock_calls, [])

    async def test_switch_keeps_original_and_only_uses_read_read_create(self):
        self.jobs.set(OLD, source_rid="cue-rid")
        result = await self.jobs.switch(OLD)
        new = self.row(result["task"]["id"])
        folder = "retry-" + new["id"]
        self.assertEqual(self.backend.mock_calls, [
            call.poll("thunder", OLD_REMOTE, directory=None),
            call.thunder_source(OLD_REMOTE, DIGEST, directory=None),
            call.submit("motrix", ORIGINAL, subdir=folder),
        ])
        self.assertTrue((self.incoming / folder).is_dir())
        self.assertEqual(new["parent_id"], OLD)
        self.assertEqual((new["digest"], new["source_rid"]), (DIGEST, "cue-rid"))
        self.assertEqual((new["downloader"], new["remote"], new["status"]),
                         ("motrix", NEW_REMOTE, "queued"))
        self.assertFalse(result["task"]["can_switch"])
        self.assertTrue(result["task"]["can_replace"])
        self.assertEqual((self.row()["remote"], self.row()["status"]), (OLD_REMOTE, "replaced"))
        self.assertFalse(self.jobs.public(OLD)["can_replace"])
        for private in (DIGEST, OLD_REMOTE, NEW_REMOTE, ORIGINAL, folder):
            self.assertNotIn(private, str(self.jobs.tasks()))
        self.restart()
        with self.assertRaises(Declined):
            await self.jobs.switch(OLD)
        with self.assertRaises(Declined):
            await self.replace()
        duplicate = await self.jobs.submit(ORIGINAL, "X", "auto", "movie")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["task"]["id"], new["id"])
        self.backend.submit.assert_awaited_once()

    async def test_replace_keeps_engine_kind_and_requires_distinct_available_digest(self):
        self.jobs.set(OLD, kind="tv")
        with self.assertRaises(Declined):
            await self.replace(magnet=ORIGINAL + "&tr=example")
        with self.assertRaises(Declined):
            await self.replace(magnet="https://example.invalid/not-a-magnet")
        self.backend.submit.assert_not_awaited()
        result = await self.replace()
        new = self.row(result["task"]["id"])
        self.assertEqual((new["downloader"], new["kind"], new["digest"]),
                         ("thunder", "tv", "b" * 40))
        self.assertEqual((new["source_rid"], new["parent_id"]), ("alt-rid", OLD))
        self.backend.submit.assert_awaited_once_with("thunder", ALTERNATE, subdir=new["subdir"])
        self.backend.thunder_source.assert_not_awaited()
        with self.assertRaises(Declined):
            await self.replace(new["id"], ORIGINAL)
        with self.assertRaises(Declined):
            await self.replace(OLD)
        self.assertEqual(self.backend.submit.await_count, 1)

    async def test_rejected_or_conflicted_new_source_never_replaces_parent(self):
        before = dict(self.row())
        for error in (adapters.Rejected("未创建"), adapters.Conflict("任务已存在")):
            self.backend.submit.side_effect = error
            with self.assertRaises(Declined):
                await self.replace()
            self.assertEqual(dict(self.row()), before)
            self.assertEqual(len(self.jobs.tasks()), 1)
            self.assertTrue(self.jobs.public(OLD)["can_replace"])
        self.backend.submit.side_effect = None
        self.assertEqual((await self.replace())["task"]["status"], "queued")
        self.assertEqual(len(self.jobs.tasks()), 2)

    async def test_uncertain_receipt_preserves_tracking_and_blocks_replay_on_restart(self):
        self.backend.submit.side_effect = adapters.Uncertain("opaque-detail")
        before = dict(self.row())
        result = await self.jobs.switch(OLD)
        self.assertEqual(result["task"]["status"], "unknown")
        self.assertEqual(dict(self.row()), before)
        self.restart()
        self.assertNotIn("opaque-detail", str(self.jobs.tasks()))
        self.assertFalse(self.jobs.public(OLD)["can_switch"])
        self.assertFalse(self.jobs.public(OLD)["can_replace"])
        with self.assertRaises(Declined):
            await self.jobs.switch(OLD)
        self.backend.poll.return_value = {"status": "downloading", "progress": 71}
        await self.jobs.follow(self.row())
        self.assertEqual(self.row()["progress"], 71)
        self.backend.submit.assert_awaited_once()

    async def test_crash_between_send_and_receipt_keeps_the_old_owner(self):
        self.backend.submit.side_effect = adapters.Uncertain("unknown")
        new = (await self.replace())["task"]["id"]
        self.jobs.set(new, status="submitting", message="")
        self.restart()
        self.assertEqual(self.row(new)["status"], "unknown")
        self.assertEqual(self.row()["status"], "downloading")
        self.assertIsNone(self.row(new)["remote"])
        with self.assertRaises(Declined):
            await self.replace()
        duplicate = await self.jobs.submit(ALTERNATE, "X", "motrix", "movie")
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["task"]["status"], "unknown")
        self.backend.submit.assert_awaited_once()

    async def test_rejected_before_send_when_source_or_ownership_changes(self):
        self.backend.thunder_source.return_value = ALTERNATE
        with self.assertRaises(Declined):
            await self.jobs.switch(OLD)
        self.backend.thunder_source.side_effect = adapters.AdapterError("无法核实")
        with self.assertRaises(Declined):
            await self.jobs.switch(OLD)
        self.backend.poll.return_value = {"status": "complete", "progress": 100}
        with self.assertRaises(Declined):
            await self.replace()
        self.assertEqual(self.row()["status"], "downloading")
        self.assertFalse(list(self.incoming.iterdir()))
        self.backend.submit.assert_not_awaited()

    async def test_completed_retry_links_only_the_nested_payload_after_restart(self):
        name = "Example.2026.mkv"
        old_file = self.incoming / name
        old_file.write_bytes(b"old payload")
        new = (await self.jobs.switch(OLD))["task"]["id"]
        retry = self.row(new)["subdir"]
        new_file = self.incoming / retry / name
        new_file.write_bytes(b"new payload")
        self.backend.poll.return_value = {"status": "complete", "files": [name], "progress": 100}
        with patch("nasbridge.jobs.time.time", return_value=200):
            await self.jobs.follow(self.row(new))
        self.assertFalse(list(self.ready.iterdir()))
        self.restart()
        with patch("nasbridge.jobs.time.time", return_value=220):
            await self.jobs.follow(self.row(new))
        self.backend.poll.assert_awaited_with("motrix", NEW_REMOTE, directory=MOTRIX + "/" + retry)
        self.assertEqual(self.row(new)["status"], "published", self.row(new)["message"])
        output = self.ready / "Example.2026" / name
        self.assertTrue(output.samefile(new_file))
        self.assertEqual(output.stat().st_nlink, 2)
        self.assertFalse(old_file.samefile(output))
        self.assertEqual(old_file.stat().st_nlink, 1)
        self.assertEqual(old_file.read_bytes(), b"old payload")

    async def test_retry_cannot_claim_a_file_in_the_parent_directory(self):
        original = self.incoming / "Outside.mkv"
        original.write_bytes(b"original")
        new = (await self.replace())["task"]["id"]
        for path in ("../Outside.mkv", "/Outside.mkv", "Outside.mkv"):
            self.backend.poll.return_value = {"status": "complete", "files": [path]}
            for now in (100, 200):
                with patch("nasbridge.jobs.time.time", return_value=now):
                    await self.jobs.follow(self.row(new))
            self.assertIsNone(self.row(new)["snapshot"])
        self.assertFalse(list(self.ready.iterdir()))
        self.assertEqual(original.stat().st_nlink, 1)

    async def test_stale_follow_and_second_switch_cannot_reclaim_a_replaced_parent(self):
        stale = self.row()
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait_for_receipt(*args, **kwargs):
            entered.set()
            await release.wait()
            return NEW_REMOTE

        self.backend.submit.side_effect = wait_for_receipt
        first = asyncio.create_task(self.jobs.switch(OLD))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            update = asyncio.create_task(self.jobs.follow(stale))
            again = asyncio.create_task(self.jobs.switch(OLD))
            await asyncio.sleep(0)
            self.assertFalse(update.done())
            self.assertFalse(again.done())
        finally:
            release.set()
        result, _, duplicate = await asyncio.gather(first, update, again, return_exceptions=True)
        self.assertIsInstance(duplicate, Declined)
        self.assertEqual(result["task"]["status"], "queued")
        self.assertEqual(self.row()["status"], "replaced")
        self.backend.poll.assert_awaited_once()
        self.backend.submit.assert_awaited_once()

    async def test_inflight_poll_observes_completion_before_replacement(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def poll(*args, **kwargs):
            entered.set()
            await release.wait()
            return {"status": "complete", "files": ["Waiting.mkv"], "progress": 100}

        self.backend.poll.side_effect = poll
        update = asyncio.create_task(self.jobs.follow(self.row()))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            switch = asyncio.create_task(self.jobs.switch(OLD))
            await asyncio.sleep(0)
            self.assertFalse(switch.done())
        finally:
            release.set()
        await update
        with self.assertRaises(Declined):
            await switch
        self.assertEqual(self.row()["status"], "complete")
        self.backend.submit.assert_not_awaited()
        self.backend.thunder_source.assert_not_awaited()
