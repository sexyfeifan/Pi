"""Offline Motrix Server 2.5.2 ownership and single-task removal checks."""

import json
import os
import unittest
from unittest.mock import patch

import httpx

from nasbridge._download import AdapterError, Uncertain
from nasbridge._motrix import Motrix

ROOT = "/downloads/Cue"
DIGEST = "a" * 40
TASK = "job_1"
NAME = "Example (2006)"
OUTPUT = ROOT + "/" + NAME


def payload():
    return {
        "id": TASK, "kind": "bt", "type": "bt", "status": "downloading",
        "engineTaskId": "g1", "infoHash": DIGEST.upper(),
        "saveDir": ROOT, "diskPath": OUTPUT, "finalPath": OUTPUT, "finalName": NAME,
        "progress": 0.1, "downloadedBytes": 100, "totalBytes": 1000, "fileCount": 2,
        "transitionPhase": "idle",
        "instances": [{
            "gid": "g1", "motrixId": TASK, "instanceId": "primary:job_1",
            "phase": "bt_download", "status": "downloading", "transitionPhase": "idle",
            "diskPath": OUTPUT, "totalBytes": 1000, "downloadedBytes": 100,
            "payload": {"btStorageLayout": {
                "version": 2, "strategy": "direct", "torrentRootName": NAME,
                "multiFile": True, "finalized": False,
            }},
        }],
    }


def metadata():
    task = payload()
    task.update(type="magnet", status="fetching_metadata", name=DIGEST,
                filename=DIGEST, diskPath="", finalPath=ROOT, finalName="",
                fileCount=0, progress=0, totalBytes=0, downloadedBytes=0)
    task["instances"][0].update(status="queued", diskPath="", totalBytes=0,
                                  downloadedBytes=0, payload={})
    return task


def info():
    return {"key": TASK, "status": "downloading", "name": NAME,
            "is_dir": True, "empty": False, "files": ["Film.mkv", "Subs/Film.srt"]}


class DeleteMotrix(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"MOTRIX_DIR": ROOT,
                                                "MOTRIX_URL": "http://motrix:8888"}))
        self.enterContext(patch("nasbridge._motrix.token_file", return_value="fixture"))
        self.client = Motrix("motrix", httpx.MockTransport(self.handle))
        self.rows = {TASK: payload()}
        self.files = [{"path": "Subs/Film.srt", "size": 100, "selected": True},
                      {"path": "Film.mkv", "size": 900, "selected": True}]
        self.commands = []
        self.queries = []
        self.reply = {"ok": True}
        self.after = "missing"
        self.mutate_before_listing = None

    def handle(self, req):
        self.assertEqual(req.method, "POST")
        path = req.url.path
        args = json.loads(req.content)["args"]
        if path.startswith("/rpc/command/"):
            self.commands.append((path, args))
            self.assertEqual(path, "/rpc/command/command:removeTask")
            self.assertEqual(len(args), 1)
            self.assertIs(args[0].get("deleteWithFiles"), False)
            key = args[0]["taskId"]
            if isinstance(self.reply, Exception):
                raise self.reply
            if self.after == "missing":
                self.rows.pop(key)
            elif self.after == "removed":
                self.rows[key]["status"] = "removed"
            value = self.reply
        else:
            query = path.rsplit(":", 1)[-1]
            self.queries.append((query, args))
            if query == "getTaskDetail":
                value = self.rows.get(args[0])
            elif query == "listTasks":
                if self.mutate_before_listing:
                    self.mutate_before_listing()
                value = list(self.rows.values())
            elif query == "getTaskFiles":
                value = self.files
            else:
                self.fail("unexpected command")
        return httpx.Response(200, json=value) if value is not None else httpx.Response(200, content=b"null")

    async def preview(self):
        return await self.client.deletion_info(TASK, DIGEST)

    async def remove(self, expected=None):
        await self.client.delete_owned(TASK, DIGEST, info() if expected is None else expected)

    def assert_single(self, key=TASK):
        self.assertEqual(self.commands, [
            ("/rpc/command/command:removeTask", [{"taskId": key, "deleteWithFiles": False}])
        ])
        self.assertEqual(self.queries[-1], ("getTaskDetail", [key]))

    async def test_directory_preview_read_only_then_remove_one_without_remote_file_cleanup(self):
        expected = await self.preview()
        self.assertEqual(expected, info())
        self.assertEqual(self.commands, [])
        await self.remove(expected)
        self.assert_single()

    async def test_explicit_removed_tombstone_is_confirmation(self):
        self.after = "removed"
        await self.remove()
        self.assert_single()

    async def test_other_owner_appearing_after_remove_blocks_file_cleanup(self):
        def add_peer_after_command():
            if self.commands:
                self.rows["late"] = {"id": "late", "status": "paused", "diskPath": OUTPUT}

        self.mutate_before_listing = add_peer_after_command
        with self.assertRaises(Uncertain):
            await self.remove()
        self.assert_single()
        self.assertEqual(list(self.rows), ["late"])

    async def test_empty_metadata_rejects_a_shared_retry_root(self):
        self.client.root /= "retry-" + "a" * 32
        directory = str(self.client.root)
        task = self.rows[TASK] = metadata()
        task.update(saveDir=directory, finalPath=directory)
        self.assertTrue((await self.preview())["empty"])
        self.rows["other"] = {"id": "other", "status": "queued", "saveDir": directory}
        with self.assertRaises(AdapterError):
            await self.preview()
        self.assertFalse(self.commands)

    async def test_single_file_has_one_exact_basename(self):
        task = self.rows[TASK]
        name = "Example.mkv"
        path = ROOT + "/" + name
        task.update(finalName=name, diskPath=path, finalPath=path, fileCount=1)
        task["instances"][0]["diskPath"] = path
        task["instances"][0]["payload"]["btStorageLayout"]["multiFile"] = False
        self.files = [{"path": name, "size": 1000, "selected": True}]
        expected = await self.preview()
        self.assertEqual(expected, dict(info(), name=name, is_dir=False, files=[name]))
        await self.remove(expected)
        self.assert_single()

    async def test_empty_metadata_never_treats_root_as_a_directory_to_delete(self):
        self.rows[TASK] = metadata()
        expected = await self.preview()
        self.assertEqual(expected, dict(info(), status="queued", name="尚未生成文件",
                                        is_dir=False, empty=True, files=[]))
        await self.remove(expected)
        self.assertNotIn("getTaskFiles", [op for op, _ in self.queries])
        self.assert_single()

    async def test_metadata_placeholder_must_be_an_empty_magnet_for_the_same_hash(self):
        task = self.rows[TASK] = metadata()
        task.update(fileCount=1, uris=["magnet:?xt=urn:btih:" + DIGEST])
        expected = await self.preview()
        self.assertTrue(expected["empty"])
        self.assertEqual(expected["files"], [])
        for change in (
            {"fileCount": 2}, {"filename": "file.mkv"}, {"name": "other"},
            {"uris": ["magnet:?xt=urn:btih:" + "b" * 40]}, {"uris": []},
            {"totalBytes": 1}, {"downloadedBytes": 1}, {"progress": 0.1},
        ):
            with self.subTest(change=change), patch.dict(task, change), self.assertRaises(AdapterError):
                await self.remove(expected)
        self.assertFalse(self.commands)
        await self.remove(expected)
        self.assert_single()

    async def test_metadata_resolved_before_confirmation_cannot_be_removed_as_empty(self):
        self.rows[TASK] = metadata()
        expected = await self.preview()
        self.rows[TASK] = payload()
        with self.assertRaises(AdapterError):
            await self.remove(expected)
        self.assertEqual(self.commands, [])

    def adopt(self):
        parent = metadata()
        parent.update(status="completed", progress=1, totalBytes=2048, downloadedBytes=2048)
        child = payload()
        child.update(id="child", engineTaskId="g2")
        child["instances"][0].update(gid="g2", instanceId="adopted:g2", motrixId="",
                                       payload={})
        self.rows = {TASK: parent, "child": child}

    async def test_adopted_payload_is_the_only_removed_record(self):
        self.adopt()
        expected = await self.preview()
        self.assertEqual(expected, dict(info(), key="child"))
        await self.remove(expected)
        self.assert_single("child")
        self.assertEqual(list(self.rows), [TASK])

    async def test_recover_adopted_payload_does_not_remove_the_parent_or_another_child(self):
        self.adopt()
        saved = await self.preview()
        self.assertEqual(await self.client.recovery_info(TASK, DIGEST, saved, 1000), saved)
        original = self.rows.pop("child")
        self.assertEqual(
            await self.client.recovery_info(TASK, DIGEST, saved, 1000),
            dict(saved, status="absent"),
        )
        self.rows["new"] = dict(original, id="new")
        with self.assertRaises(AdapterError):
            await self.client.recovery_info(TASK, DIGEST, saved, 1000)
        self.rows["new"] = {"id": "new", "status": "paused", "diskPath": OUTPUT}
        with self.assertRaises(AdapterError):
            await self.client.recovery_info(TASK, DIGEST, saved, 1000)
        self.assertFalse(self.commands)

    async def test_recover_absent_record_cannot_claim_unverified_files(self):
        self.rows.clear()
        self.assertIsNone(await self.client.recovery_info(TASK, DIGEST, None, None))
        self.rows[TASK] = dict(payload(), status="removed")
        self.assertEqual(
            await self.client.recovery_info(TASK, DIGEST, info(), 1000),
            dict(info(), status="absent"),
        )
        self.assertFalse(self.commands)

    async def test_ambiguous_adoption_or_renamed_child_is_rejected(self):
        self.adopt()
        self.rows["other"] = dict(self.rows["child"], id="other")
        with self.assertRaises(AdapterError):
            await self.remove(dict(info(), key="child"))
        self.rows.pop("other")
        with self.assertRaises(AdapterError):
            await self.remove(dict(info(), key="previous-child"))
        self.assertEqual(self.commands, [])

    async def test_checks_save_root_hash_and_instance_binding(self):
        task = self.rows[TASK]
        instance = task["instances"][0]
        for obj, patch_data in (
            (task, {"id": "wrong"}), (task, {"kind": "direct"}),
            (task, {"saveDir": ROOT + "2"}), (task, {"infoHash": "b" * 40}),
            (task, {"diskPath": ROOT}), (task, {"diskPath": ROOT + "/../Outside"}),
            (task, {"diskPath": ROOT + "/Outside"}), (task, {"finalName": "Wrong"}),
            (task, {"finalPath": ROOT}), (task, {"instances": []}),
            (instance, {"motrixId": "other"}), (instance, {"gid": "other"}),
            (instance, {"diskPath": ROOT}), (instance, {"phase": "http_download"}),
            (instance, {"payload": {"btOutputReservations": [{"finalPath": "/other"}]}}),
            (instance, {"payload": {"legacyImport": {}}}),
        ):
            with self.subTest(keys=list(patch_data)), patch.dict(obj, patch_data):
                with self.assertRaises(AdapterError):
                    await self.remove()
        self.assertFalse(self.commands)

    async def test_completion_storage_change_and_active_movement_fail_closed(self):
        task = self.rows[TASK]
        for fields in (
            {"status": "completed"}, {"status": "seeding"}, {"status": "removed"},
            {"status": "finalizing"}, {"status": "unknown"}, {"progress": 1},
            {"transitionPhase": "renaming"}, {"storageOperation": True},
            {"downloadedBytes": 1000},
        ):
            with self.subTest(fields=fields), patch.dict(task, fields):
                with self.assertRaises(AdapterError):
                    await self.remove()
        self.assertFalse(self.commands)

    async def test_other_owner_paths_reservations_and_hash_are_protected(self):
        for fields in (
            {"diskPath": OUTPUT}, {"finalPath": OUTPUT.lower() + "/Film.mkv"},
            {"diskPath": OUTPUT + ".aria2"}, {"saveDir": OUTPUT + "/Sub"},
            {"infoHash": DIGEST.upper()}, {"engineTaskId": "g1"},
            {"instances": [{"gid": "g1"}]},
            {"instances": [{"diskPath": OUTPUT}]},
            {"instances": [{"payload": {"btOutputReservation": {"finalPath": OUTPUT}}}]},
            {"instances": [{"payload": {"btOutputReservations": [{"finalPath": OUTPUT}]}}]},
        ):
            self.rows["other"] = {"id": "other", "status": "paused", **fields}
            with self.subTest(keys=list(fields)), self.assertRaises(AdapterError):
                await self.remove()
        self.assertFalse(self.commands)
        self.rows["other"]["status"] = "removed"
        await self.remove()
        self.assert_single()

    async def test_truncated_duplicate_or_unsafe_manifest_never_removes(self):
        for path in ("/outside.mkv", "../Else.mkv", "sub//x", "sub\\x", "Film.mkv", "film.MKV"):
            with self.subTest(path=path), patch.dict(self.files[0], path=path):
                with self.assertRaises(AdapterError):
                    await self.preview()
        with patch.dict(self.files[0], selected=False), self.assertRaises(AdapterError):
            await self.preview()
        self.files.pop()
        with self.assertRaises(AdapterError):
            await self.remove()
        self.assertFalse(self.commands)

    async def test_change_after_preview_rejects_path_key_type_or_file_list(self):
        for changes in ({"name": "other"}, {"key": "wrong"}, {"is_dir": False},
                        {"files": ["other.mkv"]}, {"empty": True}):
            with self.subTest(changes=changes), self.assertRaises(AdapterError):
                await self.remove(dict(info(), **changes))
        self.assertFalse(self.commands)

    async def test_completion_in_final_peer_read_blocks_removal(self):
        self.mutate_before_listing = lambda: self.rows[TASK].update(status="completed")
        with self.assertRaises(AdapterError):
            await self.remove()
        self.assertFalse(self.commands)

    async def test_instance_moved_during_verification_blocks_removal(self):
        self.mutate_before_listing = lambda: self.rows[TASK]["instances"][0].update(diskPath=ROOT)
        with self.assertRaises(AdapterError):
            await self.remove()
        self.assertFalse(self.commands)

    async def test_unconfirmed_delete_is_not_retried_and_does_not_echo_details(self):
        self.after = "remaining"
        for reply in ({"ok": False, "raw": "private"}, httpx.ReadTimeout("private"),
                      {"ok": True}):
            self.commands.clear()
            self.reply = reply
            with self.assertRaises(Uncertain) as failure:
                await self.remove()
            self.assertNotIn("private", str(failure.exception))
            self.assertEqual(len(self.commands), 1)
