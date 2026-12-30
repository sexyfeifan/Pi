"""Offline queue deletion tests with real temporary inodes and SQLite state."""

import asyncio
import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from nasbridge import adapters
from nasbridge.jobs import Declined, Jobs

DIGEST = "a" * 40
MAGNET = "magnet:?xt=urn:btih:" + DIGEST
OTHER = "magnet:?xt=urn:btih:" + "b" * 40
REMOTE = "private-remote-id"


class QueueDeletion(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PI_MODE": "both"}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = root / "state"
        self.base = root / "movies"
        self.cue = self.base / "incoming/Cue"
        self.ready = self.base / "ready"
        self.state.mkdir()
        self.cue.mkdir(parents=True)
        self.ready.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "THUNDER_DIR": "/downloads/Movies/Cue", "MOTRIX_DIR": "/downloads/Cue",
        }))
        self.create = AsyncMock(return_value=REMOTE)
        self.poll = AsyncMock(return_value={"status": "downloading", "progress": 15})
        self.lookup = AsyncMock(side_effect=lambda *a, **kw: copy.deepcopy(self.info))
        self.peer = AsyncMock(return_value=None)
        self.remove = AsyncMock(return_value=None)
        self.enterContext(patch.multiple(
            adapters, submit=self.create, poll=self.poll, check_peer=self.peer,
            deletion_info=self.lookup, delete_owned=self.remove,
            thunder_source=AsyncMock(return_value=MAGNET), probe=AsyncMock(),
            _call=AsyncMock(side_effect=AssertionError("unexpected real adapter call")),
        ))
        self.info = dict(
            name="Film.mkv", is_dir=False, files=["Film.mkv"], key=REMOTE,
            status="downloading", empty=False, count=1, total=64,
        )
        self.jobs = Jobs(self.state, self.base)
        self.addCleanup(lambda: self.jobs.db.close())
        self.sibling = self.put(self.cue / "Elsewhere/protected.mkv")
        self.published = self.put(self.ready / "Published/library.mkv")

    def tearDown(self):
        self.assertEqual(self.sibling.read_bytes(), b"fixture")
        self.assertEqual(self.published.read_bytes(), b"fixture")

    @staticmethod
    def put(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
        return path

    def restart(self):
        self.jobs.db.close()
        self.jobs = Jobs(self.state, self.base)

    async def submit(self, engine="thunder"):
        if engine == "motrix":
            self.info.pop("count", None)
            self.info.pop("total", None)
        result = await self.jobs.submit(MAGNET, "Film", engine, "movie")
        jid = result["task"]["id"]
        await self.jobs.follow(self.jobs._row(jid))
        self.assertTrue(self.jobs.public(jid)["can_delete"])
        return jid

    async def ticket(self, jid):
        preview = await self.jobs.delete_preview(jid)
        self.assertEqual(preview["id"], jid)
        self.assertRegex(preview["confirmation"], r"^[a-f0-9]{64}$")
        self.assertNotIn(REMOTE, str(preview))
        self.assertNotIn(DIGEST, str(preview))
        self.assertNotIn(str(self.base), str(preview))
        return preview["confirmation"]

    async def confirmed(self, jid):
        result = await self.jobs.delete(jid, await self.ticket(jid))
        self.assertEqual(result, {"deleted": True, "id": jid})
        with self.assertRaises(Declined):
            self.jobs.public(jid)

    async def test_confirmation_replaced_invalid_expired_and_restarted(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        first = await self.ticket(jid)
        second = await self.ticket(jid)
        for bad in (first, "", None, "x" * 64, "f" * 64):
            with self.assertRaises(Declined):
                await self.jobs.delete(jid, bad)
        _, key, evidence = self.jobs.tickets[jid]
        self.jobs.tickets[jid] = time.monotonic() - 1, key, evidence
        with self.assertRaises(Declined):
            await self.jobs.delete(jid, second)
        third = await self.ticket(jid)
        self.restart()
        with self.assertRaises(Declined):
            await self.jobs.delete(jid, third)
        self.remove.assert_not_awaited()
        self.assertTrue(target.exists())

    async def test_single_thunder_concurrent_confirm_removes_once(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        ticket = await self.ticket(jid)
        self.remove.assert_not_awaited()
        self.assertTrue(target.exists())
        target.write_bytes(b"growing download")
        results = await asyncio.gather(
            self.jobs.delete(jid, ticket), self.jobs.delete(jid, ticket), return_exceptions=True
        )
        self.assertIn({"id": jid, "deleted": True}, results)
        self.assertEqual(sum(isinstance(r, Declined) for r in results), 1)
        self.remove.assert_awaited_once_with("thunder", REMOTE, DIGEST, self.info, directory=None)
        self.assertEqual(self.peer.await_count, 3)
        self.assertEqual(self.lookup.await_count, 2)
        self.assertFalse(target.exists())
        self.assertEqual(self.jobs.tasks(), [])

    async def test_thunder_nested_partial_files_preserve_neighboring_paths(self):
        jid = await self.submit()
        self.info.update(name="Film", is_dir=True, files=["video.mkv", "Subs/en.srt"], count=2)
        movie = self.put(self.cue / "Film/video.mkv.xltd")
        self.put(self.cue / "Film/Subs/en.srt")
        extra = self.put(self.cue / "Film/user.notes")
        with self.assertRaises(Declined):
            await self.jobs.delete_preview(jid)
        extra.unlink()
        collision = self.put(self.cue / "Film/video.mkv")
        with self.assertRaises(Declined):
            await self.jobs.delete_preview(jid)
        self.assertTrue(movie.exists())
        self.remove.assert_not_awaited()
        collision.unlink()
        neighbor = self.put(self.cue / "Film-backup/video.mkv.xltd")
        await self.confirmed(jid)
        self.assertFalse((self.cue / "Film").exists())
        self.assertTrue(neighbor.exists())

    async def test_linked_files_and_symlink_ancestors_are_refused(self):
        jid = await self.submit()
        target = self.cue / "Film.mkv.xltd"
        for link in (os.link, os.symlink):
            link(self.published, target)
            with self.assertRaises(Declined):
                await self.jobs.delete_preview(jid)
            self.assertTrue(target.samefile(self.published))
            target.unlink()
        self.info.update(is_dir=True, name="Film", files=["library.mkv"])
        (self.cue / "Film").symlink_to(self.published.parent, target_is_directory=True)
        with self.assertRaises(Declined):
            await self.jobs.delete_preview(jid)
        self.remove.assert_not_awaited()

    async def test_changed_manifest_remote_task_and_inode_need_new_preview(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        for change in ({"status": "complete"}, {"status": "paused"},
                       {"files": []}, {"key": "different"}, {"total": 123}):
            ticket = await self.ticket(jid)
            with patch.dict(self.info, change), self.assertRaises(Declined):
                await self.jobs.delete(jid, ticket)
            with self.assertRaises(Declined):
                await self.jobs.delete(jid, ticket)
        ticket = await self.ticket(jid)
        target.rename(self.cue / "saved.xltd")
        self.put(target)
        with self.assertRaises(Declined):
            await self.jobs.delete(jid, ticket)
        ticket = await self.ticket(jid)
        self.jobs.set(jid, remote="changed")
        with self.assertRaises(Declined):
            await self.jobs.delete(jid, ticket)
        self.assertTrue(target.exists())
        self.remove.assert_not_awaited()

    async def test_complete_published_unknown_and_invalid_ids_do_not_reach_adapter(self):
        jid = await self.submit()
        for status in ("complete", "published", "unknown", "submitting", "deleting",
                       "delete_check", "rejected"):
            self.jobs.set(jid, status=status)
            self.assertFalse(self.jobs.public(jid)["can_delete"])
            with self.assertRaises(Declined):
                await self.jobs.delete_preview(jid)
        self.jobs.set(jid, status="downloading", progress=100)
        with self.assertRaises(Declined):
            await self.jobs.delete_preview(jid)
        self.jobs.set(jid, progress=30, snapshot="previous-publication")
        with self.assertRaises(Declined):
            await self.jobs.delete_preview(jid)
        with self.assertRaises(Declined):
            await self.jobs.delete_preview("unknown-id")
        self.lookup.assert_not_awaited()
        self.remove.assert_not_awaited()

    async def test_missing_receipt_retains_files_and_prevents_retry_after_restart(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        ticket = await self.ticket(jid)
        self.remove.side_effect = adapters.Uncertain("private receipt")
        with self.assertRaises(Declined) as failure:
            await self.jobs.delete(jid, ticket)
        self.assertNotIn("private receipt", str(failure.exception))
        self.restart()
        self.assertEqual(self.jobs.public(jid)["status"], "delete_check")
        self.assertFalse(self.jobs.public(jid)["can_delete"])
        with self.assertRaises(Declined):
            await self.jobs.delete(jid, ticket)
        self.assertTrue(target.exists())
        self.remove.assert_awaited_once()

    async def test_restart_during_removal_does_not_replay(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        self.jobs.set(jid, status="deleting")
        self.restart()
        self.assertEqual(self.jobs.public(jid)["status"], "delete_check")
        self.assertTrue(target.exists())
        self.remove.assert_not_awaited()

    async def test_cross_engine_conflict_before_and_after_receipt(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        self.peer.side_effect = adapters.Conflict("other downloader")
        with self.assertRaises(Declined):
            await self.jobs.delete_preview(jid)
        self.remove.assert_not_awaited()
        self.peer.side_effect = [None, None, adapters.Conflict("late owner")]
        with self.assertRaises(Declined):
            await self.confirmed(jid)
        self.remove.assert_awaited_once()
        self.assertTrue(target.exists())
        self.assertEqual(self.jobs.public(jid)["status"], "delete_check")

    async def test_replaced_inode_during_remote_operation_is_not_deleted(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")

        async def replace_inode(*a, **kw):
            target.rename(self.cue / "original.xltd")
            self.put(target)

        self.remove.side_effect = replace_inode
        with self.assertRaises(Declined):
            await self.confirmed(jid)
        self.assertEqual(self.jobs.public(jid)["status"], "delete_check")
        self.assertTrue(target.exists() and (self.cue / "original.xltd").exists())

    async def test_motrix_single_file_and_disappearing_control_file(self):
        jid = await self.submit("motrix")
        target = self.put(self.cue / "Film.mkv")
        progress = self.put(self.cue / "Film.mkv.aria2")
        unrelated = self.put(self.cue / "Film.mkv.old")
        self.remove.side_effect = lambda *a, **kw: progress.unlink()
        await self.confirmed(jid)
        self.assertFalse(target.exists() or progress.exists())
        self.assertTrue(unrelated.exists())

    async def test_motrix_payload_folder_and_control_file(self):
        jid = await self.submit("motrix")
        self.info.update(name="Film", is_dir=True, files=["video.mp4", "Extras/song.srt"])
        self.put(self.cue / "Film/video.mp4")
        self.put(self.cue / "Film/Extras/song.srt")
        progress = self.put(self.cue / "Film.aria2")
        await self.confirmed(jid)
        self.assertFalse((self.cue / "Film").exists() or progress.exists())

    async def test_motrix_metadata_has_no_path_to_remove(self):
        jid = await self.submit("motrix")
        self.info.update(name="尚未生成文件", empty=True, files=[], status="queued")
        unrelated = self.put(self.cue / self.info["name"])
        await self.confirmed(jid)
        self.assertTrue(unrelated.exists())

    async def test_legacy_retired_record_never_reimports_or_touches_cue(self):
        seed = dict(id="old", digest=DIGEST, remote="legacy-1", title="old", created_at=1)
        (self.state / "carry-over.json").write_text(json.dumps(seed))
        self.restart()
        self.info.update(key="legacy-1")
        legacy = self.put(self.cue.parent / "Film.mkv")
        original = self.put(self.cue / "Film.mkv")
        await self.confirmed("old")
        self.remove.assert_awaited_once_with(
            "motrix", "legacy-1", DIGEST, self.info, directory="/downloads"
        )
        self.assertFalse(legacy.exists())
        self.assertTrue(original.exists())
        self.restart()
        self.assertEqual(self.jobs.tasks(), [])

    async def replace(self, jid, destination):
        self.create.return_value = "other-remote"
        result = await self.jobs.replace(jid, "rid:2", OTHER, "Other", downloader=destination)
        child = result["task"]["id"]
        self.assertEqual(result["task"]["downloader"], destination)
        self.assertEqual(self.jobs.public(jid)["status"], "replaced")
        self.assertEqual(self.create.await_args, call(destination, OTHER, subdir="retry-" + child))
        self.remove.assert_not_awaited()
        return child, self.cue / ("retry-" + child)

    async def test_explicit_motrix_replace_then_delete_old_preserves_active_child(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        child, directory = await self.replace(jid, "motrix")
        self.assertTrue(target.exists())
        self.assertEqual(self.jobs._row(jid)["remote"], REMOTE)
        new = self.put(directory / "Film.mkv")
        self.jobs.set(child, status="unknown")
        self.assertFalse(self.jobs.public(jid)["can_delete"])
        self.jobs.set(child, status="queued")
        await self.confirmed(jid)
        self.assertFalse(target.exists())
        self.assertTrue(new.exists())
        self.assertEqual(self.jobs.public(child)["status"], "queued")

    async def test_explicit_thunder_replace_then_delete_retry_preserves_original(self):
        jid = await self.submit("motrix")
        original = self.put(self.cue / "Film.mkv")
        child, directory = await self.replace(jid, "thunder")
        self.info.update(key="other-remote", count=1, total=64)
        self.put(directory / "Film.mkv.xltd")
        unexpected = self.put(directory / "keep.txt")
        with self.assertRaises(Declined):
            await self.jobs.delete_preview(child)
        self.remove.assert_not_awaited()
        unexpected.unlink()
        await self.confirmed(child)
        self.assertFalse(directory.exists())
        self.assertTrue(original.exists())
        self.assertEqual(self.jobs.public(jid)["status"], "replaced")
        self.remove.assert_awaited_once_with(
            "thunder", "other-remote", "b" * 40, self.info,
            directory="/downloads/Movies/Cue/retry-" + child,
        )

    async def test_invalid_or_rejected_replace_keeps_original(self):
        jid = await self.submit()
        target = self.put(self.cue / "Film.mkv.xltd")
        for engine in ("auto", "invalid"):
            with self.assertRaises(Declined):
                await self.jobs.replace(jid, "rid:2", OTHER, "Other", downloader=engine)
        self.create.side_effect = adapters.Rejected("offline")
        with self.assertRaises(Declined):
            await self.jobs.replace(jid, "rid:2", OTHER, "Other", downloader="motrix")
        self.assertEqual(self.jobs.public(jid)["status"], "downloading")
        self.assertEqual(self.jobs._row(jid)["remote"], REMOTE)
        self.assertTrue(target.exists())
        self.remove.assert_not_awaited()
