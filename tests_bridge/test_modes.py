"""All deployment variants use in-process ASGI and temporary files only."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from nasbridge import adapters, webapp, worker
from nasbridge.config import enabled_engines, private_networks
from nasbridge.jobs import Declined, Jobs

MAGNET = "magnet:?xt=urn:btih:" + "d" * 40
HOST = "localhost:8766"
ORIGIN = "http://" + HOST
HEADERS = {"X-Cue-Request": "1", "Origin": ORIGIN}


class ModeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "THUNDER_DIR": "/downloads/Movies/Cue",
            "MOTRIX_DIR": "/downloads/Cue",
        }))
        os.environ.pop("PI_MODE", None)
        self.enterContext(patch.multiple(
            webapp, SITE=HOST, LAN=private_networks(""), EDGE_HOST="", EDGE_PEER="",
        ))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "incoming/Cue").mkdir(parents=True)
        (self.root / "ready").mkdir()

    def jobs(self, mode):
        os.environ["PI_MODE"] = mode
        state = self.root / mode
        state.mkdir(exist_ok=True)
        jobs = Jobs(state, self.root)
        self.addCleanup(jobs.db.close)
        return jobs

    async def client(self, app, addr="127.0.0.1"):
        return await self.enterAsyncContext(httpx.AsyncClient(
            base_url=ORIGIN, trust_env=False, headers=HEADERS,
            transport=httpx.ASGITransport(app=app, client=(addr, 1000)),
        ))

    def test_invalid_deployments_fail_closed(self):
        self.assertEqual(enabled_engines(), ())
        for mode, expected in (
            ("", ()), ("standalone", ()), ("both", ("thunder", "motrix")),
            ("motrix", ("motrix",)), ("thunder", ("thunder",)),
        ):
            os.environ["PI_MODE"] = mode
            self.assertEqual(enabled_engines(), expected)
        os.environ["PI_MODE"] = "all"
        with self.assertRaises(ValueError):
            webapp.attach(FastAPI())
        self.assertEqual(len(private_networks("10.0.0.0/24, ::1/128")), 2)
        for value in ("0.0.0.0/0", "::/0", "192.0.2.8", "10.0.0.0/8,203.0.113.9"):
            with self.assertRaises(ValueError):
                private_networks(value)

    async def test_standalone_requires_no_socket_or_downloader(self):
        client = await self.client(webapp.attach(FastAPI()))
        with patch.object(webapp, "forward", new_callable=AsyncMock) as ipc:
            listed = await client.get("/api/nas/tasks")
            self.assertEqual(listed.json(), {"ready": {}, "tasks": [], "engines": []})
            self.assertEqual(listed.headers["cache-control"], "no-store")
            for action in ("download", "switch", "replace", "delete-preview", "delete"):
                reply = await client.post("/api/nas/" + action, json={"id": "opaque"})
                self.assertEqual(reply.status_code, 409)
            ipc.assert_not_awaited()
        with patch.object(worker, "Jobs") as constructor, self.assertRaises(SystemExit):
            worker.main()
        constructor.assert_not_called()
        jobs = self.jobs("standalone")
        with self.assertRaises(Declined):
            await jobs.submit(MAGNET, "Fixture", "auto", "movie")
        internal = await self.client(worker.build(jobs))
        self.assertEqual((await internal.post("/switch", json={"id": "job"})).status_code, 409)

    async def test_lan_host_origin_and_proxy_are_restricted(self):
        app = webapp.attach(FastAPI())
        local = await self.client(app)
        outside = await self.client(app, "203.0.113.10")
        path = "/api/nas/tasks"
        self.assertEqual((await outside.get(path)).status_code, 403)
        for headers in (
            {"Host": "pi.example.org"}, {"Origin": "https://wrong.example.org"},
            {"X-Forwarded-Proto": "https"}, {"CF-Ray": "fixture"}, {"CF-Connecting-IP": "127.0.0.1"},
        ):
            self.assertEqual((await local.get(path, headers=headers)).status_code, 403)
        with patch.object(webapp, "EDGE_HOST", "pi.example.org"):
            self.assertEqual((await local.get(path, headers={
                "Host": "pi.example.org", "CF-Ray": "fixture",
                "CF-Connecting-IP": "127.0.0.1", "X-Forwarded-Proto": "https",
            })).status_code, 403)

    async def test_single_mode_never_contacts_peer_or_falls_back(self):
        for active, disabled in (("thunder", "motrix"), ("motrix", "thunder")):
            jobs = self.jobs(active)
            with patch.object(adapters, "probe", AsyncMock()) as probe:
                await jobs.probe(active)
                await jobs.probe(disabled)
                self.assertEqual(jobs.ready, {active: True})
                probe.assert_awaited_once_with(active)
            with patch.object(adapters, "_call", AsyncMock()) as call:
                await adapters.check_peer(active, {"name": "fixture.mkv", "empty": False})
                call.assert_not_awaited()
            with patch.object(httpx, "AsyncHTTPTransport") as transport:
                with self.assertRaises(adapters.AdapterError):
                    await adapters.probe(disabled)
                transport.assert_not_called()
            with patch.object(adapters, "submit", AsyncMock(return_value="ok")) as submit:
                with self.assertRaises(Declined):
                    await jobs.submit(MAGNET, "Film", disabled, "movie")
                task = (await jobs.submit(MAGNET, "Film", "auto", "movie"))["task"]
                self.assertFalse(task["can_switch"])
                self.assertEqual(task["downloader"], active)
                submit.assert_awaited_once_with(active, MAGNET)
                submit.reset_mock()
                submit.side_effect = adapters.Rejected("offline")
                with self.assertRaises(Declined):
                    await jobs.submit(MAGNET.replace("d" * 40, "c" * 40), "Other", "auto", "movie")
                submit.assert_awaited_once()
                self.assertEqual(submit.await_args.args[0], active)
            with patch.object(adapters, "poll", AsyncMock()) as poll:
                with self.assertRaises(Declined):
                    await jobs.switch(task["id"])
                with self.assertRaises(Declined):
                    await jobs.replace(task["id"], "other", MAGNET, "Other", downloader=disabled)
                poll.assert_not_awaited()
            client = await self.client(webapp.attach(FastAPI()))
            with patch.object(webapp, "forward", new_callable=AsyncMock) as ipc:
                for action in ("replace", "download", "switch"):
                    data = {"id": task["id"]} if action != "download" else {}
                    if action != "switch":
                        data.update(rid="resource", downloader=disabled)
                    reply = await client.post("/api/nas/" + action, json=data)
                    self.assertIn(reply.status_code, (409, 422))
                ipc.assert_not_awaited()
            internal = await self.client(worker.build(jobs))
            listing = (await internal.get("/tasks")).json()
            self.assertEqual(listing["engines"], [active])
            self.assertEqual(listing["ready"], {active: True})
            self.assertEqual(len(listing["tasks"]), 1)

    async def test_mode_change_leaves_old_jobs_untouched(self):
        original = self.jobs("both")
        with patch.object(adapters, "submit", AsyncMock(return_value="old-id")):
            row = (await original.submit(MAGNET, "Movie", "motrix", "movie"))["task"]
        os.environ["PI_MODE"] = "thunder"
        jobs = Jobs(self.root / "both", self.root)
        self.addCleanup(jobs.db.close)
        self.assertEqual(jobs.tasks(), [])
        with patch.object(adapters, "poll", AsyncMock()) as poll:
            await jobs.follow(jobs._row(row["id"]))
            poll.assert_not_awaited()
        with self.assertRaises(Declined):
            await jobs.delete_preview(row["id"])
        with patch.object(adapters, "submit", AsyncMock()) as submit:
            with self.assertRaises(Declined):
                await jobs.submit(MAGNET, "Movie", "auto", "movie")
            submit.assert_not_awaited()
        self.assertEqual(original.public(row["id"])["status"], "queued")
