"""End-to-end local queue, SQLite restart and hard-link checks. No live RPC."""

import asyncio
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from nasbridge import adapters
from nasbridge.jobs import Declined, Jobs

DIGEST = "0123456789abcdef" * 2 + "01234567"
MAGNET = "magnet:?xt=urn:btih:" + DIGEST
SECOND = "magnet:?xt=urn:btih:" + "b" * 40


class JobsIntegration(unittest.IsolatedAsyncioTestCase):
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
        self.create = self.enterContext(patch.object(adapters, "submit", new_callable=AsyncMock))
        self.create.return_value = "downloader-id"
        self.poll = self.enterContext(patch.object(adapters, "poll", new_callable=AsyncMock))
        self.enterContext(patch.object(adapters, "probe", new_callable=AsyncMock))
        self.jobs = Jobs(self.state, self.base)
        self.addCleanup(lambda: self.jobs.db.close())

    def restart(self):
        self.jobs.db.close()
        self.jobs = Jobs(self.state, self.base)

    def row(self, jid):
        return self.jobs.db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()

    async def follow(self, jid, now):
        with patch("nasbridge.jobs.time.time", return_value=now):
            await self.jobs.follow(self.row(jid))
        return self.jobs.public(jid)

    async def submit(self, choice="auto", kind="movie", magnet=MAGNET):
        return await self.jobs.submit(magnet, "Test Movie (2026)", choice, kind)

    async def test_auto_rejected_transfers_once_and_follows_only_the_winner(self):
        self.create.side_effect = [adapters.Rejected("未发出"), "m_new"]
        task = (await self.submit())["task"]
        self.assertEqual(self.create.await_args_list, [call("thunder", MAGNET), call("motrix", MAGNET)])
        self.assertEqual((task["status"], task["downloader"]), ("queued", "motrix"))
        self.poll.return_value = {"status": "downloading", "progress": 18, "files": []}
        current = await self.follow(task["id"], 100)
        self.poll.assert_awaited_once_with("motrix", "m_new", directory=None)
        self.assertEqual((current["status"], current["progress"]), ("downloading", 18))
        self.assertNotIn("m_new", str(self.jobs.tasks()))
        self.assertNotIn(DIGEST, str(self.jobs.tasks()))

    async def test_unknown_submission_stays_blocked_even_after_restart(self):
        self.create.side_effect = adapters.Uncertain("untrusted-detail")
        task = (await self.submit())["task"]
        self.assertEqual(task["status"], "unknown")
        self.assertNotIn("untrusted-detail", str(task))
        self.restart()
        again = await self.submit("motrix")
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["task"]["id"], task["id"])
        self.create.assert_awaited_once_with("thunder", MAGNET)

    async def test_remote_conflict_does_not_fall_back(self):
        self.create.side_effect = adapters.Conflict("下载器已有该任务")
        with self.assertRaises(Declined):
            await self.submit()
        self.create.assert_awaited_once_with("thunder", MAGNET)
        self.poll.assert_not_awaited()
        self.assertFalse(self.jobs.tasks())

    async def test_manual_rejection_does_not_switch_and_allows_deliberate_retry(self):
        self.create.side_effect = [adapters.Rejected("未发出"), "m_retry"]
        with self.assertRaises(Declined):
            await self.submit("thunder")
        self.create.assert_awaited_once_with("thunder", MAGNET)
        result = await self.submit("motrix")
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["task"]["downloader"], "motrix")
        self.assertEqual(self.create.await_args_list[-1], call("motrix", MAGNET))
        self.assertEqual(len(self.jobs.tasks()), 1)

    async def test_concurrent_base32_and_hex_are_one_owned_task(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            entered.set()
            await release.wait()
            return "one"

        self.create.side_effect = delayed
        first = asyncio.create_task(self.submit())
        encoded = base64.b32encode(bytes.fromhex(DIGEST)).decode("ascii")
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            duplicate = await self.submit("motrix", magnet="magnet:?dn=x&xt=urn:btih:" + encoded)
        finally:
            release.set()
        result = await first
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(duplicate["task"]["id"], result["task"]["id"])
        self.create.assert_awaited_once_with("thunder", MAGNET)
        self.assertEqual(len(self.jobs.tasks()), 1)

    async def test_interrupted_write_is_unknown_on_startup_and_not_replayed(self):
        task = (await self.submit())["task"]
        # Reproduce the durable boundary between sending the RPC and saving its receipt.
        self.jobs.set(task["id"], status="submitting", remote=None)
        self.restart()
        result = await self.submit()
        self.assertTrue(result["duplicate"])
        self.assertEqual(result["task"]["status"], "unknown")
        self.create.assert_awaited_once()
        self.poll.assert_not_awaited()

    async def test_stable_movie_and_subtitle_survive_restart_and_publish_as_links(self):
        task = (await self.submit())["task"]
        jid = task["id"]
        files = ["Example.2026.mkv", "Example.2026.zh.srt", "Info.txt"]
        for filename in files:
            (self.incoming / filename).write_bytes(b"fixture")
        self.poll.return_value = {"status": "complete", "progress": 100, "files": files}
        self.assertEqual((await self.follow(jid, 100))["status"], "complete")
        self.restart()
        await self.follow(jid, 104)
        self.assertFalse(list(self.ready.iterdir()))
        (self.incoming / files[0]).write_bytes(b"an updated fixture")
        await self.follow(jid, 116)
        self.assertFalse(list(self.ready.iterdir()))
        current = await self.follow(jid, 130)
        self.assertEqual(current["status"], "published", current["message"])
        dest = self.ready / "Example.2026"
        self.assertEqual({p.name for p in dest.iterdir()}, set(files[:2]))
        for name in files[:2]:
            self.assertTrue((self.incoming / name).samefile(dest / name))
            self.assertEqual((self.incoming / name).stat().st_nlink, 2)
        self.assertEqual((self.incoming / files[2]).stat().st_nlink, 1)
        self.restart()
        self.assertTrue((await self.submit())["duplicate"])
        self.create.assert_awaited_once()

    async def test_legacy_job_keeps_original_directory_and_is_seeded_only_once(self):
        seed = dict(id="prior", title="Example", created_at=10, digest=DIGEST, remote="old_1")
        (self.state / "carry-over.json").write_text(json.dumps(seed))
        self.restart()
        source = self.incoming.parent / "Prior.mkv"
        source.write_bytes(b"old content")
        (self.incoming / source.name).write_bytes(b"unrelated content")
        self.poll.return_value = {"status": "complete", "files": [source.name], "progress": 100}
        await self.follow("prior", 100)
        self.assertEqual((await self.follow("prior", 120))["status"], "published")
        self.poll.assert_awaited_with("motrix", "old_1", directory="/downloads")
        self.assertTrue(source.samefile(self.ready / "Prior" / source.name))
        self.restart()
        self.assertEqual(len(self.jobs.tasks()), 1)
        self.assertEqual(self.jobs.public("prior")["status"], "published")
        self.assertTrue((await self.submit())["duplicate"])
        self.create.assert_not_awaited()

    async def test_tv_and_episode_like_movies_never_reach_movie_watch_folder(self):
        self.create.side_effect = ["tv-one", "movie-two"]
        series = (await self.submit(kind="tv"))["task"]
        movie = (await self.submit(magnet=SECOND))["task"]
        for task, name in ((series, "Unlabelled.mkv"), (movie, "Example.S01E04.mkv")):
            (self.incoming / name).write_bytes(b"fixture")
            self.poll.return_value = {"status": "complete", "progress": 100, "files": [name]}
            await self.follow(task["id"], 100)
            current = await self.follow(task["id"], 120)
            self.assertEqual(current["status"], "complete")
            self.assertFalse(list(self.ready.iterdir()))
            self.assertEqual((self.incoming / name).stat().st_nlink, 1)

    async def test_symlink_and_existing_destination_never_replace_another_file(self):
        jid = (await self.submit())["task"]["id"]
        folder = self.ready / "Keep"
        folder.mkdir()
        protected = folder / "Keep.mkv"
        protected.write_bytes(b"unrelated")
        source = self.incoming / protected.name
        source.symlink_to(protected)
        self.poll.return_value = {"status": "complete", "progress": 100, "files": [source.name]}
        await self.follow(jid, 100)
        self.assertIsNone(self.row(jid)["snapshot"])
        source.unlink()
        source.write_bytes(b"fixture")
        await self.follow(jid, 120)
        result = await self.follow(jid, 140)
        self.assertEqual(result["status"], "complete")
        self.assertFalse(source.samefile(protected))
        self.assertEqual(protected.read_bytes(), b"unrelated")
        self.assertEqual(source.read_bytes(), b"fixture")
