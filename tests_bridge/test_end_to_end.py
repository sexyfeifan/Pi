"""Exercise the public contract through Cue, UDS, SQLite and two mock RPCs."""

import json
import os
import tempfile
import time
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

import httpx

if not find_spec("cinebridge"):
    raise unittest.SkipTest("Requires the offline Cue image")

from nasbridge import webapp, worker
from nasbridge._thunder import DOCKER_CGI
from nasbridge.jobs import Jobs


class IsolatedHandoff(unittest.IsolatedAsyncioTestCase):
    async def test_new_source_after_engine_handoff_one_ready_file(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        base = root / "fixture"
        incoming = base / "incoming/Cue"
        incoming.mkdir(parents=True)
        (base / "ready").mkdir()
        state = root / "state"
        state.mkdir()
        token_path = root / "operator"
        token_path.write_text("test-only")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "PI_MODE": "both",
                    "MOTRIX_URL": "http://motrix",
                    "MOTRIX_DIR": "/downloads/Cue",
                    "THUNDER_URL": "http://thunder",
                    "THUNDER_DIR": "/downloads/Movies/Cue",
                    "THUNDER_TOKEN_FILE": "",
                    "MOTRIX_TOKEN_FILE": str(token_path),
                },
            )
        )
        src = "magnet:?xt=urn:btih:" + "a" * 40
        other = "magnet:?xt=urn:btih:" + "b" * 40
        old_out = incoming / "Feature.mkv.xltd"
        old_out.write_bytes(b"original partial")
        jobs = Jobs(state, base)
        self.addCleanup(jobs.db.close)
        uid = "a" * 32
        jobs.db.execute(
            """INSERT INTO jobs(id,digest,title,kind,downloader,status,remote,created_at)
                         VALUES(?,?,'Film','movie','thunder','downloading','t1',?)""",
            (uid, "a" * 40, int(time.time()) - 400),
        )
        api = worker.build(jobs)
        engine = {}
        calls = []

        def fake(req):
            if req.url.host == "thunder":
                op = req.url.path.removeprefix(DOCKER_CGI)
                self.assertEqual(req.method, "GET")
                if op == "/":
                    return httpx.Response(
                        200, text='function uiauth(s) {return "session-test"}'
                    )
                if op == "/drive/v1/tasks":
                    return httpx.Response(
                        200, json={"tasks": [{"params": {"target": "device"}}]}
                    )
                self.assertEqual(op, "/drive/v1/tasks/t1")
                return httpx.Response(
                    200,
                    json={
                        "task": {
                            "id": "t1",
                            "space": "device",
                            "phase": "PHASE_TYPE_RUNNING",
                            "file_size": "1000",
                            "type": "user#download-url",
                            "params": {
                                "target": "device",
                                "parent_folder_path": "/downloads/Movies/Cue/",
                                "checked_size": "0",
                                "speed": "0",
                                "url": src,
                            },
                        }
                    },
                )
            self.assertEqual(req.url.host, "motrix")
            method = req.url.path.rsplit(":", 1)[-1]
            args = json.loads(req.content)["args"]
            if method == "listAllowedSaveDirs":
                out = {"paths": [{"path": "/downloads/Cue"}], "allowCustom": False}
            elif method == "listTasks":
                out = list(engine.values())
            elif method == "addMagnetTask":
                cmd = args[0]
                calls.append(cmd)
                name = "m" + str(len(calls))
                self.assertRegex(cmd["saveDir"], r"^/downloads/Cue/retry-[0-9a-f]{32}$")
                path = incoming / Path(cmd["saveDir"]).name
                self.assertTrue(path.is_dir())
                engine[name] = {
                    "id": name,
                    "type": "bt",
                    "kind": "bt",
                    "saveDir": cmd["saveDir"],
                    "finalPath": cmd["saveDir"] + "/Feature.mkv",
                    "infoHash": cmd["uri"].split(":")[-1],
                    "status": "downloading",
                    "progress": 0,
                    "totalBytes": 256,
                    "downloadedBytes": 0,
                    "downloadSpeed": 0,
                    "bt": {"seeds": 2, "peers": 3},
                }
                out = {"outcome": "created", "taskId": name}
            elif method == "getTaskDetail":
                out = engine[args[0]]
            elif method == "getTaskFiles":
                out = [{"path": "Feature.mkv", "size": "256", "selected": True}]
            else:
                self.fail("unexpected RPC " + method)
            return httpx.Response(200, json=out)

        app = webapp.attach(
            webapp.create_app(
                directory=root / "cue",
                worker=False,
                use_default_source=False,
                demo_mode=False,
            )
        )
        await self.enterAsyncContext(app.router.lifespan_context(app))
        rid = app.state.store.cache_resource(
            {"title": "Alternate", "magnet": other}, "fixture"
        )["id"]

        def transport(**kw):
            return (
                httpx.ASGITransport(app=api)
                if kw.get("uds")
                else httpx.MockTransport(fake)
            )

        self.enterContext(
            patch.object(httpx, "AsyncHTTPTransport", side_effect=transport)
        )
        ip = "http://" + webapp.SITE
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1034)),
            base_url=ip,
            headers={
                "Origin": ip,
                "X-Cue-Request": "1",
                "Sec-Fetch-Site": "same-origin",
            },
        ) as client:
            await jobs.follow(jobs._row(uid))
            resp = await client.post("/api/nas/switch", json={"id": uid})
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertNotIn("magnet:", resp.text)
            nxt = resp.json()["task"]["id"]
            self.assertEqual(
                (await client.post("/api/nas/switch", json={"id": uid})).status_code,
                409,
            )
            await jobs.follow(jobs._row(nxt))
            a = jobs.public(nxt)
            self.assertEqual((a["seeds"], a["peers"], a["speed"]), (2, 3, 0))
            r = await client.post("/api/nas/replace", json={"id": nxt, "rid": rid})
            self.assertEqual(r.status_code, 200, r.text)
            new = r.json()["task"]["id"]
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(calls[0]["saveDir"], calls[1]["saveDir"])
            self.assertIn("b" * 40, calls[1]["uri"])
            self.assertEqual(jobs.public(nxt)["status"], "replaced")
            self.assertEqual(jobs.public(uid)["status"], "replaced")
            self.assertEqual(jobs.public(new)["downloader"], "motrix")
            written = incoming / Path(calls[-1]["saveDir"]).name / "Feature.mkv"
            written.write_bytes(b"t" * 256)
            engine["m2"].update(status="completed", downloadedBytes=256, progress=1)
            await jobs.follow(jobs._row(new))
            self.assertEqual(jobs.public(new)["status"], "complete")
            jobs.set(new, seen_at=int(time.time()) - 20)
            await jobs.follow(jobs._row(new))
            self.assertEqual(jobs.public(new)["status"], "published", jobs.public(new))
            self.assertTrue(written.samefile(base / "ready/Feature/Feature.mkv"))
            self.assertEqual(old_out.read_bytes(), b"original partial")
            t = await client.get("/api/nas/tasks")
            self.assertNotIn("magnet:", t.text)
            self.assertEqual(
                [r["status"] for r in t.json()["tasks"]],
                ["published", "replaced", "replaced"],
            )
