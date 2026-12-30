"""Opt-in replacement contract. No real downloaders, credentials or network."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import httpx

from nasbridge import adapters, auto_source
from nasbridge._thunder import DOCKER_CGI
from nasbridge.jobs import Declined, Jobs


def magnet(letter="a"):
    return "magnet:?xt=urn:btih:" + letter * 40


def card(letter, *, title="样片", year=2024, release="1080p.简中", **kw):
    return dict(id="rid-" + letter, title=title, name=f"{title}.{year}.{release}",
                year=year, magnet=magnet(letter), **kw)


def options(keys="bcd"):
    return {"languages": ["zh"], "candidates": ["rid-" + c for c in keys]}


def candidates(keys="bcd"):
    return [dict(rid="rid-" + c, digest=c * 40, title="样片") for c in keys]


class Matching(unittest.IsolatedAsyncioTestCase):
    def test_exact_identity_language_quality_and_episodes(self):
        def match(other, kind="movie", langs=None, base=None):
            return auto_source.matches(base or card("a"), other, kind, langs or set(), {1080, 2160})

        self.assertTrue(match(card("b", release="2160p.简中")))
        self.assertTrue(match(card("b", release="4K.国语"), langs={"zh-audio"}))
        self.assertTrue(match(card("b", release="国语.1080p"), langs={"zh"}))
        self.assertFalse(match(card("b", release="1080p.中字"), langs={"zh-audio"}))
        self.assertFalse(match(card("b", release="1080p.繁中")))
        self.assertFalse(match(card("b", release="1080p.英语"), langs={"zh"}))
        self.assertFalse(match(card("b", resolution=2160)))
        self.assertFalse(match(card("b", release="1080p.简中"), langs={"ja"}))
        self.assertFalse(match(card("b", tmdb_id="2"), base=card("a", tmdb_id=1)))
        for other in (
            card("b", year=2021), card("b", title="样片2"), card("b", release="720p.简中"),
            card("b", release="1080p"), card("b", release="S02E03.1080p.简中"),
            {"title": "样片", "name": "样片.1080p.简中"},
        ):
            self.assertFalse(match(other))
        series = card("a", release="S01E03.1080p.中字")
        self.assertTrue(match(card("b", release="S01E03.2160p.中字"), "tv", base=series))
        for mark in ("S02E03", "S01E02", "S01", "S01E03-E06", "第2季第3集"):
            self.assertFalse(match(card("b", release=mark + ".1080p.中字"), "tv", base=series))

    async def test_freeze_magnet_and_rid_dedup_and_order(self):
        items = {"rid-" + key: card(key) for key in "abcdef"}
        items["rid-e"]["magnet"] = magnet("a")
        items["rid-f"]["magnet"] = magnet("d")
        source = Mock(side_effect=lambda key: items[key]["magnet"])
        state = SimpleNamespace(store=SimpleNamespace(resource=items.get),
                                engine=SimpleNamespace(resolve=source))
        plan = await auto_source.freeze(state, "rid-a", magnet(), "movie", options("aexddfbc"))
        self.assertEqual(plan, candidates("dbc"))
        self.assertNotIn("magnet", str(plan))

    def test_nested_input_bounds(self):
        for invalid in (
            None, True, [], {}, {"candidates": ["a"] * 21},
            {**options(), "languages": ["unsupported"]},
            {**options(), "qualities": ["1080"]},
            {**options(), "qualities": []},
            {**options(), "qualities": [4320]},
            {**options(), "magnet": magnet()}, {"candidates": ["../x"]},
        ):
            with self.assertRaises(ValueError):
                auto_source.preferences(invalid)


ZERO = {"status": "downloading", "speed": 0, "downloaded": 4, "total": 100,
        "progress": 4, "files": []}


class PauseProof(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PI_MODE": "both"}))
        self.enterContext(patch.dict(os.environ, {
            "THUNDER_DIR": "/fixtures/cue", "MOTRIX_DIR": "/fixtures/cue",
            "THUNDER_URL": "http://thunder", "MOTRIX_URL": "http://motrix",
        }))
        for module in ("_motrix", "_thunder"):
            self.enterContext(patch(f"nasbridge.{module}.token_file", return_value="dummy"))
        self.enterContext(patch.object(
            httpx, "AsyncHTTPTransport", side_effect=lambda **kw: httpx.MockTransport(self.route)
        ))
        self.commands = []
        self.speed = 0
        self.digest = "a" * 40
        self.paused = True

    def route(self, request):
        path = request.url.path.removeprefix(DOCKER_CGI)
        paused = bool(self.commands and self.paused)
        if request.url.host == "thunder":
            if path == "/drive/v1/tasks":
                return httpx.Response(200, json={"tasks": [{"params": {"target": "d"}}]})
            if path == "/drive/v1/tasks/one":
                return httpx.Response(200, json={
                    "id": "one", "type": "user#download-url", "space": "d",
                    "file_size": 100, "file_name": "Film.mkv",
                    "phase": "PAUSED" if paused else "RUNNING",
                    "params": {"real_path": "/fixtures/cue/Film.mkv",
                               "parent_folder_path": "/fixtures/cue/", "checked_size": 4,
                               "total_file_count": 1, "info_hash": self.digest, "speed": self.speed},
                })
        if path.endswith(":getTaskDetail"):
            return httpx.Response(200, json={
                "kind": "bt", "id": "one", "type": "bt", "infoHash": self.digest,
                "engineTaskId": "g", "saveDir": "/fixtures/cue", "progress": 0.04,
                "downloadedBytes": 4, "totalBytes": 100, "downloadSpeed": self.speed,
                "status": "paused" if paused else "downloading",
                "instances": [{"gid": "g", "motrixId": "one", "phase": "bt_download",
                               "status": "paused" if paused else "downloading"}],
            })
        self.commands.append((request.method, path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    async def pause(self, kind):
        await adapters.pause_owned(kind, "one", "a" * 40, 4, 100)

    async def test_thunder_uses_single_task_phase_only(self):
        await self.pause("thunder")
        self.assertEqual(self.commands, [("POST", "/method/patch/drive/v1/task", {
            "space": "d", "id": "one", "type": "user#download-url",
            "set_params": {"spec": '{"phase":"pause"}'},
        })])

    async def test_motrix_uses_single_task_pause_only(self):
        await self.pause("motrix")
        self.assertEqual(self.commands, [("POST", "/rpc/command/command:pauseTask",
                                         {"args": ["one"]})])

    async def test_ownership_recovery_and_missing_pause_confirmation(self):
        for engine in ("motrix", "thunder"):
            self.commands.clear()
            for digest, speed in (("b" * 40, 0), ("a" * 40, 15), ("a" * 40, None)):
                self.digest, self.speed = digest, speed
                with self.assertRaises(adapters.AdapterError):
                    await self.pause(engine)
                self.assertFalse(self.commands)
            self.speed = 0
            self.paused = False
            with self.assertRaises(adapters.AdapterError):
                await self.pause(engine)
            self.assertEqual(len(self.commands), 1)


class AutoQueue(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PI_MODE": "both"}))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = root / "state"
        self.base = root / "movies"
        self.incoming = self.base / "incoming/Cue"
        self.incoming.mkdir(parents=True)
        (self.base / "ready").mkdir()
        self.state.mkdir()
        self.original = self.incoming / "protected.part"
        self.original.write_bytes(b"never delete")
        self.jobs = Jobs(self.state, self.base)
        self.addCleanup(lambda: self.jobs.db.close())
        self.enterContext(patch.dict(os.environ, {"THUNDER_DIR": "/thunder/cue", "MOTRIX_DIR": "/motrix/cue"}))
        self.send = AsyncMock(side_effect=["r1", "r2", "r3", "r4"])
        self.pause = AsyncMock(return_value=None)
        self.poll = AsyncMock(return_value=ZERO)
        self.enterContext(patch.multiple(
            adapters, submit=self.send, pause_owned=self.pause, poll=self.poll,
            _call=AsyncMock(side_effect=AssertionError("external RPC forbidden")),
        ))
        self.clock = self.enterContext(patch("nasbridge.jobs.time.time", return_value=10000))

    def tearDown(self):
        self.assertEqual(self.original.read_bytes(), b"never delete")

    async def submit(self, choice="thunder", keys="bcd"):
        plan = candidates(keys) if keys is not None else None
        result = await self.jobs.submit(magnet(), "样片", choice, "movie",
                                        source_rid="rid-a", auto_candidates=plan)
        return result["task"]["id"]

    def restart(self):
        self.jobs.db.close()
        self.jobs = Jobs(self.state, self.base)

    async def tick(self, jid, delta=60):
        self.clock.return_value += delta
        await self.jobs.follow(self.jobs._row(jid))

    async def prepare(self, jid):
        for _ in range(10):
            await self.tick(jid)
        self.assertFalse(self.jobs.public(jid)["stalled"])

    def child(self, jid):
        return self.jobs.db.execute(
            "SELECT * FROM jobs WHERE parent_id=? AND status!='rejected'", (jid,)
        ).fetchone()

    async def test_no_implicit_enable_on_duplicate_or_old_jobs(self):
        jid = await self.submit(keys=None)
        self.assertEqual(jid, await self.submit())
        self.restart()
        await self.prepare(jid)
        await self.tick(jid)
        self.assertTrue(self.jobs.public(jid)["stalled"])
        self.assertFalse(self.jobs.public(jid)["auto_source"])
        self.pause.assert_not_awaited()
        self.send.assert_awaited_once()

    async def test_ten_minute_ownership_pause_and_ordered_bounded_chain(self):
        jid = await self.submit("motrix")
        self.restart()
        for i, key in enumerate("bcd"):
            await self.prepare(jid)
            self.assertEqual(self.pause.await_count, i)
            await self.tick(jid)
            old = self.jobs.public(jid)
            self.assertEqual((old["status"], old["auto_status"]), ("replaced", "switched"))
            row = self.child(jid)
            self.assertEqual(row["downloader"], "motrix")
            self.assertEqual(row["source_rid"], "rid-" + key)
            self.assertEqual(row["digest"], key * 40)
            self.assertEqual(self.send.await_args, call("motrix", magnet(key), subdir="retry-" + row["id"]))
            self.assertEqual(self.jobs.public(row["id"])["auto_remaining"], 2 - i)
            await self.tick(jid)
            self.assertEqual(self.pause.await_count, i + 1)
            self.restart()
            jid = row["id"]
        await self.prepare(jid)
        await self.tick(jid)
        self.assertEqual(self.jobs.public(jid)["auto_status"], "exhausted")
        self.assertEqual((self.send.await_count, self.pause.await_count), (4, 3))
        self.assertNotIn("magnet:", str(self.jobs.tasks()))
        self.assertNotIn("a" * 40, str(self.jobs.tasks()))

    async def test_recheck_catches_resume_completed_missing_speed_and_progress(self):
        jid = await self.submit()
        for changed in (
            {"speed": 1}, {"downloaded": 6}, {"progress": 7}, {"status": "complete"},
            {"status": "paused"}, {"speed": None}, {"total": None},
        ):
            self.poll.side_effect = None
            await self.prepare(jid)
            self.poll.side_effect = [ZERO, {**ZERO, **changed}]
            await self.tick(jid)
            self.assertFalse(self.jobs.public(jid)["stalled"])
        self.pause.assert_not_awaited()
        self.send.assert_awaited_once()

    async def test_confirmation_pending_and_restart_reset_observation(self):
        jid = await self.submit()
        await self.prepare(jid)
        self.jobs.tickets[jid] = (float("inf"), "", ())
        await self.tick(jid)
        self.pause.assert_not_awaited()
        self.restart()
        await self.tick(jid)
        self.pause.assert_not_awaited()
        self.assertFalse(self.jobs.public(jid)["stalled"])

    async def test_missing_or_duplicate_candidates_never_pause(self):
        jid = await self.submit(keys="aa")
        await self.prepare(jid)
        await self.tick(jid)
        self.assertEqual(self.jobs.public(jid)["auto_status"], "exhausted")
        self.pause.assert_not_awaited()

    async def test_uncertain_pause_terminal_without_submitting_or_replay(self):
        jid = await self.submit()
        self.pause.side_effect = adapters.Uncertain("private details")
        await self.prepare(jid)
        await self.tick(jid)
        self.restart()
        await self.tick(jid)
        self.pause.assert_awaited_once_with("thunder", "r1", "a" * 40, 4, 100, directory=None)
        self.send.assert_awaited_once()
        self.assertEqual(self.jobs.public(jid)["auto_status"], "failed")
        self.assertNotIn("private details", str(self.jobs.tasks()))

    async def test_unknown_submit_after_pause_never_retried(self):
        jid = await self.submit()
        self.send.side_effect = adapters.Uncertain("internal")
        await self.prepare(jid)
        await self.tick(jid)
        self.assertEqual(self.child(jid)["status"], "unknown")
        self.restart()
        self.assertIn("暂停", self.jobs.public(jid)["auto_message"])
        self.assertEqual(self.jobs.public(jid)["status"], "paused")
        await self.prepare(jid)
        await self.tick(jid)
        self.pause.assert_awaited_once()
        self.assertEqual(self.send.await_count, 2)

    async def test_rejected_submit_after_pause_alerts_and_does_not_retry(self):
        jid = await self.submit()
        self.send.side_effect = adapters.Rejected("rejected")
        await self.prepare(jid)
        await self.tick(jid)
        self.assertEqual(self.jobs.public(jid)["auto_status"], "failed")
        self.assertIn("暂停", self.jobs.public(jid)["auto_message"])
        self.restart()
        await self.tick(jid)
        self.pause.assert_awaited_once()
        self.assertEqual(self.send.await_count, 2)

    async def test_manual_replacement_does_not_inherit_automatic_policy(self):
        jid = await self.submit()
        child = (await self.jobs.replace(jid, "rid-b", magnet("b"), "样片"))["task"]
        self.assertFalse(child["auto_source"])
        await self.tick(jid)
        await self.prepare(child["id"])
        await self.tick(child["id"])
        self.pause.assert_not_awaited()

    async def test_concurrent_followers_create_one_child(self):
        jid = await self.submit()
        await self.prepare(jid)
        self.clock.return_value += 60
        await asyncio.gather(*(self.jobs.follow(self.jobs._row(jid)) for _ in range(3)))
        self.pause.assert_awaited_once()
        self.assertEqual(self.send.await_count, 2)

    async def test_reject_internal_candidates_without_opt_in_identity(self):
        with self.assertRaises(Declined):
            await self.jobs.submit(magnet(), "film", "thunder", "movie", auto_candidates=[])
        with self.assertRaises(Declined):
            await self.submit(keys="bcde")
        self.send.assert_not_awaited()
