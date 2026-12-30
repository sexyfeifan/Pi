"""Use a simulated clock, temporary storage and mock payloads only."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from nasbridge import adapters
from nasbridge.jobs import Jobs


class NoSpeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PI_MODE": "both"}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = root
        (root / "incoming/Cue").mkdir(parents=True)
        (root / "ready").mkdir()
        self.jobs = Jobs(root, root)
        self.addCleanup(lambda: self.jobs.db.close())
        self.jobs.db.execute(
            "INSERT INTO jobs(id,digest,title,downloader,remote,kind,status,created_at) VALUES ('j',?,'test','thunder','r','movie','queued',1)",
            ("d" * 40,),
        )
        self.poll = self.enterContext(
            patch.object(adapters, "poll", new_callable=AsyncMock)
        )
        self.sender = self.enterContext(
            patch.object(adapters, "submit", new_callable=AsyncMock)
        )

    async def tick(self, t, **metrics):
        self.poll.return_value = dict(
            {
                "status": "downloading",
                "speed": 0,
                "progress": 0.1234,
                "total": 1234567,
                "downloaded": 2,
                "seeds": 0,
                "peers": 1,
            },
            **metrics,
        )
        with patch("nasbridge.jobs.time.time", return_value=t):
            await self.jobs.follow(self.jobs._row("j"))
            return self.jobs.public("j")

    async def test_threshold_survives_restart_and_never_retries(self):
        for t in range(1, 601, 15):
            r = await self.tick(t)
            self.assertFalse(r["stalled"])
            self.assertEqual(r["zero_since"], 1)
            if t == 301:
                self.jobs.db.close()
                self.jobs = Jobs(self.root, self.root)
        self.assertFalse((await self.tick(600))["stalled"])
        hit = await self.tick(601)
        self.assertTrue(hit["stalled"])
        self.assertEqual(hit["seeds"], 0)
        self.assertEqual(hit["speed"], 0)
        self.assertEqual(hit["downloaded"], 2)
        self.assertEqual(hit["total"], 1234567)
        self.assertTrue(hit["can_switch"])
        self.assertTrue((await self.tick(616))["stalled"])
        self.sender.assert_not_awaited()
        self.assertFalse((await self.tick(631, speed=2))["stalled"])
        self.assertEqual((await self.tick(646))["zero_since"], 646)

    async def test_pauses_sample_gaps_and_byte_changes(self):
        await self.tick(1)
        for i, state in enumerate(("paused", "queued", "error")):
            now = 2 + i * 40
            self.assertIsNone((await self.tick(now, status=state))["zero_since"])
            self.assertEqual((await self.tick(now + 15))["zero_since"], now + 15)
        self.assertEqual((await self.tick(135, downloaded=3))["zero_since"], 135)
        self.assertEqual((await self.tick(146, progress=3))["zero_since"], 146)
        for k in [None, -1, True, 2**80]:
            self.assertIsNone((await self.tick(158, speed=k))["zero_since"])
        await self.tick(160)
        self.assertEqual((await self.tick(390))["zero_since"], 390)
        with patch("nasbridge.jobs.time.time", return_value=500):
            self.assertIsNone(self.jobs.public("j")["speed"])
        self.poll.side_effect = adapters.AdapterError("读取失败")
        j = await self.tick(400)
        self.assertIsNone(j["zero_since"])
        self.assertIsNone(j["seeds"])
        self.assertEqual(j["message"], "读取失败")
        self.assertNotIn("d" * 40, str(j))
        self.sender.assert_not_awaited()
