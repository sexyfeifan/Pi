"""No network, NAS access, real tokens or files are used by these tests."""

import json
import os
import unittest
from unittest.mock import mock_open, patch

import httpx

from nasbridge import adapters as api
from nasbridge._thunder import DOCKER_CGI

ROOT = "/downloads/Cue"
MAGNET = "magnet:?xt=urn:btih:" + "a" * 40
DEVICE = "nas1"


def row(path, uid, size=None):
    out = {"id": uid, "params": {"RealPath": path},
           "kind": "drive#folder" if size is None else "drive#file"}
    if size is not None:
        out["size"] = str(size)
    return out


class Adapters(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PI_MODE": "both"}))
        self.enterContext(patch.dict(os.environ, {
            "MOTRIX_URL": "http://motrix:8080",
            "THUNDER_URL": "http://thunder:2345",
            "MOTRIX_DIR": ROOT, "THUNDER_DIR": ROOT,
            "MOTRIX_TOKEN_FILE": "/fixture/token", "THUNDER_TOKEN_FILE": "",
        }))
        self.enterContext(patch("pathlib.Path.open", mock_open(read_data=b"test-secret\n")))
        self.enterContext(patch.object(
            httpx, "AsyncHTTPTransport",
            side_effect=lambda **kwargs: httpx.MockTransport(self.route),
        ))
        self.pages = 0
        self.requests = []
        self.commands = []
        self.task = {
            "id": "t#12", "type": "user#download-url", "space": DEVICE,
            "phase": "PHASE_TYPE_COMPLETE", "file_size": "1000",
            "params": {
                "parent_folder_path": ROOT + "/", "parent_folder_id": "cue",
                "real_path": ROOT + "/Film", "checked_size": "1000",
                "total_file_count": "2", "target": DEVICE,
            },
        }
        self.tree = {
            "": [row("/downloads", "root")],
            "root": [row(ROOT, "cue")],
            "cue": [row(ROOT + "/Film", "film"), row(ROOT + "/Else", "other")],
            "film": [row(ROOT + "/Film/a.mkv", "file", 900), row(ROOT + "/Film/Subs", "subs")],
            "subs": [row(ROOT + "/Film/Subs/b.srt", "sub", 100)],
        }
        self.devices = [{"params": {"target": DEVICE}}]
        self.existing = []
        self.resources = [{"name": "Film", "file_count": 2, "file_size": "1000"}]
        self.t_reply = {"task": {"id": "t#12"}}
        self.m_reply = {"outcome": "created", "taskId": "m_1"}
        self.allowed = {"defaultPath": "/downloads", "paths": [{"path": "/downloads"}]}
        self.m_tasks = {
            "m_1": {"id": "m_1", "saveDir": ROOT, "type": "magnet", "kind": "bt",
                    "status": "seeding", "finalPath": ROOT + "/Film.mkv"},
        }
        self.m_files = [{"path": "Film.mkv", "selected": True, "size": "900"}]

    def route(self, request):
        url = request.url
        self.requests.append(url.path)
        if url.host == "motrix":
            self.assertEqual(request.headers["authorization"], "Bearer test-secret")
            args = json.loads(request.content)["args"]
            op = url.path.rsplit(":", 1)[1]
            if op == "addMagnetTask":
                self.commands.append(args[0])
                result = self.m_reply
            elif op == "getTaskDetail":
                result = self.m_tasks.get(args[0])
            elif op == "listAllowedSaveDirs":
                result = self.allowed
            elif op == "getTaskFiles":
                result = self.m_files
            elif op == "listTasks":
                result = list(self.m_tasks.values())
            else:
                self.fail("unknown RPC")
        else:
            op = url.path.removeprefix(DOCKER_CGI)
            if op == "/":
                self.pages += 1
                return httpx.Response(200, text='function uiauth(s) {return "session-%s"}' % self.pages)
            if self.pages:
                self.assertEqual(request.headers["pan-auth"], f"session-{self.pages}")
            else:
                self.assertEqual(request.headers["pan-auth"], "test-secret")
            if op == "/drive/v1/tasks":
                result = {"tasks": self.devices if "type" in url.params else self.existing}
            elif op == "/drive/v1/files":
                result = {"files": self.tree[url.params["parent_id"]]}
            elif op == "/drive/v1/resource/list":
                result = {"list": {"resources": self.resources}}
            elif op == "/drive/v1/task":
                self.commands.append(json.loads(request.content))
                result = self.t_reply
            elif op == "/drive/v1/tasks/t#12":
                result = {"task": self.task}
            else:
                self.fail("unknown CGI")
        if isinstance(result, Exception):
            raise result
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json=result) if result is not None else httpx.Response(200, content=b"null")

    async def test_read_only_probe_and_session_rotation(self):
        for kind in ("motrix", "thunder", "thunder"):
            result = await api.probe(kind)
            self.assertEqual(result["directory"], ROOT)
            self.assertEqual(result["allowed_dirs"], ["/downloads"])
            self.assertNotIn("test-secret", str(result))
        self.assertEqual(self.pages, 2)
        self.assertFalse(self.commands)

    async def test_explicit_thunder_credential_does_not_fetch_ui(self):
        os.environ["THUNDER_TOKEN_FILE"] = "/fake/test"
        await api.probe("thunder")
        self.assertEqual(self.pages, 0)

    async def test_submit_uses_only_scoped_directory(self):
        self.assertEqual(await api.submit("thunder", MAGNET), "t#12")
        self.assertEqual(await api.submit("motrix", MAGNET), "m_1")
        self.assertEqual(self.commands[0]["params"]["parent_folder_id"], "cue")
        self.assertEqual(self.commands[0]["params"]["parent_folder_path"], ROOT + "/")
        self.assertEqual(self.commands[1], {"uri": MAGNET, "saveDir": ROOT, "selectedFiles": []})

    async def test_invalid_magnet_does_not_reach_nas(self):
        for uri in ("", "https://example.invalid", MAGNET + "&xt=urn:btih:" + "b"*40):
            with self.assertRaises(api.Rejected):
                await api.submit("thunder", uri)
        self.assertFalse(self.requests)

    async def test_disallowed_paths(self):
        self.allowed = {"paths": [{"path": "/downloads/Cue2"}]}
        with self.assertRaises(api.Rejected):
            await api.submit("motrix", MAGNET)
        self.tree["root"].append(row(ROOT, "second"))
        with self.assertRaises(api.Rejected):
            await api.submit("thunder", MAGNET)
        self.assertFalse(self.commands)

    async def test_ambiguous_device(self):
        self.devices.append({"params": {"target": "another"}})
        with self.assertRaises(api.Rejected):
            await api.submit("thunder", MAGNET)
        self.assertFalse(self.commands)

    async def test_multiple_resources_rejected_before_commit(self):
        self.resources.append({"name": "different"})
        with self.assertRaises(api.Rejected):
            await api.submit("thunder", MAGNET)
        self.assertFalse(self.commands)

    async def test_duplicate_not_failover(self):
        self.existing = [{"params": {"url": MAGNET + "&dn=other"}}]
        with self.assertRaises(api.Conflict):
            await api.submit("thunder", MAGNET)
        self.assertFalse(self.commands)
        for outcome in ("conflict", "rechecked", "reused"):
            self.m_reply = {"outcome": outcome, "taskId": "existing"}
            with self.assertRaises(api.Conflict):
                await api.submit("motrix", MAGNET)

    async def test_thunder_never_adopts_a_reused_id(self):
        self.existing = [{"id": "t#12", "params": {}}]
        with self.assertRaises(api.Conflict):
            await api.submit("thunder", MAGNET)

    async def test_definitive_rejection(self):
        self.m_reply = {"outcome": "invalid-source"}
        with self.assertRaises(api.Rejected):
            await api.submit("motrix", MAGNET)
        self.t_reply = httpx.Response(401)
        with self.assertRaises(api.Rejected):
            await api.submit("thunder", MAGNET)

    async def test_timeout_unknown_body_and_untrusted_error(self):
        for kind in ("thunder", "motrix"):
            for result in (httpx.ReadTimeout("test-secret"), {}, httpx.Response(500, text="test-secret"),
                           httpx.Response(200, text="test-secret")):
                self.m_reply = self.t_reply = result
                with self.assertRaises(api.Uncertain) as failure:
                    await api.submit(kind, MAGNET)
                self.assertNotIn("test-secret", str(failure.exception))
        self.assertEqual(len(self.commands), 8)

    async def test_thunder_sole_folder(self):
        result = await api.poll("thunder", "t#12")
        self.assertEqual(result["files"], ["Film/Subs/b.srt", "Film/a.mkv"])
        self.assertEqual((result["status"], result["progress"]), ("complete", 100))
        self.assertFalse(self.commands)

    async def test_thunder_folder_rejects_mismatched_totals(self):
        for key, bad in (("parent_folder_id", "wrong"), ("parent_folder_path", "/outside"),
                         ("target", "different"), ("checked_size", 999), ("total_file_count", 3)):
            with patch.dict(self.task["params"], {key: bad}), self.assertRaises(api.AdapterError):
                await api.poll("thunder", "t#12")
        self.tree["subs"][0]["size"] = 99
        with self.assertRaises(api.AdapterError):
            await api.poll("thunder", "t#12")

    async def test_thunder_no_recovery_from_invalid_manifest(self):
        for raw in ("../other.mov", "/outside/a.mkv", ROOT + "/Else/a.mkv", "bad\\file"):
            self.task["files"] = [{"path": raw}]
            with self.assertRaises(api.AdapterError):
                await api.poll("thunder", "t#12")

    async def test_thunder_single_file_and_progress(self):
        self.task["params"].update(real_path=ROOT + "/test.mkv", total_file_count="1")
        self.assertEqual((await api.poll("thunder", "t#12"))["files"], ["test.mkv"])
        self.task["phase"] = "PHASE_TYPE_RUNNING"
        self.task["params"]["checked_size"] = "250"
        result = await api.poll("thunder", "t#12")
        self.assertEqual((result["status"], result["progress"], result["files"]), ("downloading", 25, []))

    async def test_motrix_seeding_is_complete(self):
        report = await api.poll("motrix", "m_1")
        self.assertEqual((report["status"], report["files"]), ("complete", ["Film.mkv"]))
        self.assertFalse(self.commands)

    async def test_motrix_metadata_and_finalizing_are_not_completed_files(self):
        for state in ("fetching_metadata", "metadata_ready", "paused", "finalizing"):
            self.m_tasks["m_1"]["status"] = state
            self.assertEqual((await api.poll("motrix", "m_1"))["files"], [])

    async def test_motrix_legacy_task_requires_server_override(self):
        self.m_tasks["m_1"].update(saveDir="/downloads", finalPath="/downloads/Film.mkv")
        with self.assertRaises(api.AdapterError):
            await api.poll("motrix", "m_1")
        result = await api.poll("motrix", "m_1", directory="/downloads")
        self.assertEqual(result["files"], ["Film.mkv"])

    async def test_motrix_payload_adoption(self):
        task = self.m_tasks["m_1"]
        task.update(status="completed", progress=1, totalBytes=4000, downloadedBytes=4000,
                    infoHash="a"*40, engineTaskId="gid1",
                    instances=[dict(phase="bt_download", status="queued", motrixId="m_1",
                                    totalBytes=0, downloadedBytes=0, gid="gid1")])
        result = await api.poll("motrix", "m_1")
        self.assertEqual((result["status"], result["files"]), ("queued", []))
        self.m_tasks["child"] = dict(task, id="child", engineTaskId="gid2", type="bt",
                                     instances=[dict(phase="bt_download", gid="gid2",
                                                     instanceId="adopted:gid2", motrixId="")])
        result = await api.poll("motrix", "m_1")
        self.assertEqual((result["status"], result["files"]), ("complete", ["Film.mkv"]))

    async def test_motrix_unsafe_or_duplicate_file(self):
        for files in (["../file"], ["/downloads/Cue2/file"], ["sub", "sub"], ["C:\\file"]):
            self.m_files = [{"path": path} for path in files]
            with self.assertRaises(api.AdapterError):
                await api.poll("motrix", "m_1")

    def assert_metrics(self, report, *, downloaded=None, total=None, speed=None,
                       seeds=None, peers=None):
        expected = {"downloaded": downloaded, "total": total, "speed": speed,
                    "seeds": seeds, "peers": peers}
        for key, value in expected.items():
            self.assertIs(type(report[key]), type(value), key)
            self.assertEqual(report[key], value, key)

    async def test_thunder_transfer_counters_and_zero_speed(self):
        self.task.update(phase="PHASE_TYPE_RUNNING", speed=1024)
        fields = self.task["params"]
        fields.update(checked_size="0", speed="0")
        report = await api.poll("thunder", "t#12")
        self.assert_metrics(report, downloaded=0, total=1000, speed=0)
        self.assertEqual(report["progress"], 0)
        fields.update(checked_size="534", speed="256")
        report = await api.poll("thunder", "t#12")
        self.assert_metrics(report, downloaded=534, total=1000, speed=256)
        self.assertEqual(report["progress"], 53.4)
        self.assertFalse(self.commands)

    async def test_thunder_complete_and_unknown_swarm(self):
        report = await api.poll("thunder", "t#12")
        self.assert_metrics(report, downloaded=1000, total=1000)
        self.assertEqual(report["status"], "complete")
        self.task.update(phase="PHASE_TYPE_STOPPED", file_size=None)
        self.task["params"].update(checked_size="NaN", speed="-1")
        report = await api.poll("thunder", "t#12")
        self.assert_metrics(report)
        self.assertEqual(report["status"], "paused")

    async def test_motrix_transfer_counters_and_counts(self):
        task = self.m_tasks["m_1"]
        task.update(status="downloading", downloadedBytes=0, totalBytes=1024,
                    downloadSpeed=0, bt={"seeds": 0, "peers": "0"})
        report = await api.poll("motrix", "m_1")
        self.assert_metrics(report, downloaded=0, total=1024, speed=0, seeds=0, peers=0)
        task.update(downloadedBytes=512, downloadSpeed=128.5, bt={"seeds": 2, "peers": 3})
        report = await api.poll("motrix", "m_1")
        self.assert_metrics(report, downloaded=512, total=1024, speed=128, seeds=2, peers=3)
        task.update(status="seeding", downloadedBytes=1024, downloadSpeed=0)
        report = await api.poll("motrix", "m_1")
        self.assert_metrics(report, downloaded=1024, total=1024, speed=0, seeds=2, peers=3)
        self.assertEqual(report["status"], "complete")
        self.assertFalse(self.commands)

    async def test_motrix_receipt_recovery_retains_metrics(self):
        self.m_tasks["m_1"].update(
            status="completed", downloadedBytes=900, totalBytes=900, downloadSpeed=0,
            sizeWhenDone=900, fileCount=1, progress=1, infoHash="a"*40,
            diskPath=ROOT + "/Film.mkv", finalName="Film.mkv",
        )
        self.m_files = []
        report = await api.poll("motrix", "m_1")
        self.assert_metrics(report, downloaded=900, total=900, speed=0)
        self.assertEqual(report["status"], "verifying")

    async def test_motrix_metadata_does_not_claim_payload_bytes(self):
        self.m_tasks["m_1"].update(
            status="fetching_metadata", downloadedBytes=100, totalBytes=100,
            downloadSpeed=128, bt={"peers": 5},
        )
        report = await api.poll("motrix", "m_1")
        self.assertEqual(report["status"], "queued")
        self.assertIsNone(report["progress"])
        self.assert_metrics(report, peers=5)

    async def test_motrix_invalid_counts_are_unknown_not_zero(self):
        task = self.m_tasks["m_1"]
        for invalid in (False, True, -1, 1.5, "n/a", "1e30", 2**63, "", {}, []):
            with self.subTest(value=invalid):
                task.update(status="paused", downloadedBytes=invalid, totalBytes=invalid,
                            bt={"seeds": invalid, "peers": invalid})
                self.assert_metrics(await api.poll("motrix", "m_1"))
        task.update(status="error", downloadedBytes=0, totalBytes=0, bt=None)
        self.assert_metrics(await api.poll("motrix", "m_1"), downloaded=0, total=0)
        self.assert_metrics(await api.poll("motrix", "removed"))

    async def test_retry_subdir_scoped_to_one_submission(self):
        name = "retry-" + "ab01" * 8
        path = ROOT + "/" + name
        self.tree["cue"].append(row(path, "attempt"))
        await api.submit("thunder", MAGNET, subdir=name)
        await api.submit("motrix", MAGNET, subdir=name)
        self.assertEqual(self.commands[0]["params"]["parent_folder_id"], "attempt")
        self.assertEqual(self.commands[0]["params"]["parent_folder_path"], path + "/")
        self.assertEqual(self.commands[1]["saveDir"], path)
        for kind in ("thunder", "motrix"):
            self.assertEqual((await api.probe(kind))["directory"], ROOT)

    async def test_retry_poll_requires_exact_task_directory(self):
        path = ROOT + "/retry-" + "a"*32
        self.tree["cue"].append(row(path, "attempt"))
        self.task["params"].update(parent_folder_path=path + "/", parent_folder_id="attempt",
                                   real_path=path + "/Film.mkv", total_file_count="1")
        self.m_tasks["m_1"].update(saveDir=path, finalPath=path + "/Film.mkv")
        for kind, task_id in (("motrix", "m_1"), ("thunder", "t#12")):
            with self.assertRaises(api.AdapterError):
                await api.poll(kind, task_id)
            result = await api.poll(kind, task_id, directory=path)
            self.assertEqual(result["files"], ["Film.mkv"])

    async def test_retry_missing_or_ambiguous_folder_never_uses_original(self):
        name = "retry-" + "f"*32
        with self.assertRaises(api.Rejected):
            await api.submit("thunder", MAGNET, subdir=name)
        self.tree["cue"].extend(row(ROOT + "/" + name, uid) for uid in ("one", "two"))
        with self.assertRaises(api.Rejected):
            await api.submit("thunder", MAGNET, subdir=name)
        self.assertFalse(self.commands)

    async def test_retry_invalid_name_rejected_before_rpc(self):
        name = "retry-" + "1a"*16
        for bad in ("", False, 3, [], name[:-1], name + "0", name.upper(),
                    name + "\n", "../" + name, "/" + name, name + "/x",
                    "retry-" + "A"*32, "retry-" + "０"*32, "retry-" + "g"*32):
            for kind in ("thunder", "motrix"):
                with self.subTest(value=bad, kind=kind), self.assertRaises(api.Rejected):
                    await api.submit(kind, MAGNET, subdir=bad)
        self.assertFalse(self.requests)

    async def test_motrix_preflight_rejects_hash_across_directories(self):
        self.m_tasks["m_1"].update(saveDir="/downloads/other", infoHash="A" * 40)
        for state in ("paused", "completed", "seeding", "error", "downloading", None):
            self.m_tasks["m_1"]["status"] = state
            with self.subTest(state=state), self.assertRaises(api.Conflict):
                await api.submit("motrix", MAGNET, subdir="retry-" + "a"*32)
        self.assertFalse(self.commands)
        self.assertTrue(any(path.endswith("listTasks") for path in self.requests))

    async def test_motrix_preflight_allows_removed_and_different_identity(self):
        self.m_tasks["m_1"].update(infoHash="b"*40)
        self.m_tasks["old"] = {"id": "old", "status": "removed", "infoHash": "a"*40}
        self.assertEqual(await api.submit("motrix", MAGNET), "m_1")
        self.assertEqual(len(self.commands), 1)
        self.assertEqual([path.rsplit(":", 1)[-1] for path in self.requests],
                         ["listAllowedSaveDirs", "listTasks", "addMagnetTask"])

    async def test_motrix_preflight_invalid_listing_never_submits(self):
        self.m_tasks["corrupt"] = None
        with self.assertRaises(api.Rejected):
            await api.submit("motrix", MAGNET)
        self.assertFalse(self.commands)

    async def test_thunder_source_original_url_and_read_only(self):
        url = MAGNET + "&dn=Fixture&tr=https%3A%2F%2Fexample.invalid"
        with patch.dict(self.task["params"], {"url": url}):
            self.assertEqual(await api.thunder_source("t#12", "a"*40), url)
        self.task["url"] = url
        self.assertEqual(await api.thunder_source("t#12", "A"*40), url)
        self.assertFalse(self.commands)
        self.assertTrue(all(path.removeprefix(DOCKER_CGI) in (
            "/", "/drive/v1/tasks", "/drive/v1/tasks/t#12") for path in self.requests))

    async def test_thunder_source_uses_only_matching_params_hash_as_fallback(self):
        fields = self.task["params"]
        fields.update(url="https://example.invalid/elsewhere", info_hash="A"*40)
        self.assertEqual(await api.thunder_source("t#12", "a"*40), MAGNET)
        fields.pop("url")
        self.assertEqual(await api.thunder_source("t#12", "a"*40), MAGNET)
        fields.pop("info_hash")
        self.task["info_hash"] = "a"*40
        with self.assertRaises(api.AdapterError):
            await api.thunder_source("t#12", "a"*40)
        self.assertFalse(self.commands)

    async def test_thunder_source_rejects_mismatch_without_leaking_link(self):
        self.task["params"].update(url=MAGNET + "&dn=sensitive", info_hash="a"*40)
        with self.assertRaises(api.AdapterError) as failure:
            await api.thunder_source("t#12", "b"*40)
        self.assertNotIn("sensitive", str(failure.exception))
        self.assertNotIn("magnet", str(failure.exception))
        self.assertFalse(self.commands)

    async def test_thunder_source_scopes_device_id_and_directory(self):
        self.task["params"]["url"] = MAGNET
        for where, updates in (
            (self.task, {"id": "wrong"}),
            (self.task, {"space": "different"}),
            (self.task, {"type": "user#runner"}),
            (self.task["params"], {"target": "another"}),
            (self.task["params"], {"parent_folder_path": ROOT + "/other"}),
        ):
            with patch.dict(where, updates), self.assertRaises(api.AdapterError):
                await api.thunder_source("t#12", "a"*40)
        self.task["params"]["parent_folder_path"] = "/downloads/"
        self.assertEqual(await api.thunder_source("t#12", "a"*40, directory="/downloads"),
                         MAGNET)
        self.assertFalse(self.commands)

    async def test_thunder_source_rejects_invalid_btih_before_read(self):
        for bad in ("", None, "b"*39, "A"*64, "0"*40 + "&dn=test", "g"*40):
            with self.subTest(digest=bad), self.assertRaises(api.AdapterError):
                await api.thunder_source("t#12", bad)
        self.assertFalse(self.requests)
