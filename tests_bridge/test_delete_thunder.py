"""Offline Thunder deletion contract. No real credentials, downloads or files."""

import copy
import json
import os
import unittest
from unittest.mock import patch

import httpx

from nasbridge._download import AdapterError, Uncertain
from nasbridge._thunder import DOCKER_CGI, TASK_TYPES, Thunder

ROOT = "/downloads/Movies/Cue"
SPACE = "device-one"
KEY = "task#123"
DIGEST = "a" * 40
MAGNET = "magnet:?xt=urn:btih:" + DIGEST + "&dn=private-name"


def task():
    return {
        "id": KEY, "type": "user#download-url", "space": SPACE,
        "name": "Film", "file_name": "Film", "phase": "PHASE_TYPE_RUNNING",
        "file_size": "1000", "progress": 20,
        "params": {
            "target": SPACE, "parent_folder_path": ROOT + "/",
            "real_path": ROOT + "/Film", "total_file_count": "2",
            "checked_size": "200", "url": MAGNET, "info_hash": DIGEST,
        },
    }


def peer(path):
    return {"id": "other", "params": {"real_path": path}}


class ThunderDeletion(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "THUNDER_URL": "http://mock-thunder:2345",
            "THUNDER_DIR": ROOT,
            "THUNDER_TOKEN_FILE": "",
        }))
        self.row = task()
        self.listed = self.row
        self.resources = []
        self.resource_error = None
        self.missing_detail = httpx.Response(402, json={
            "HttpStatus": 404, "error_code": 5, "error": "task_not_found",
            "error_details": [], "error_description": "sensitive",
        })
        self.root = {
            "name": "Film", "file_size": 1000, "file_count": 2, "is_dir": True,
            "meta": {"bt_infohash": DIGEST.upper()},
            "dir": {"resources": [
                {"name": "movie.mkv", "file_count": 1, "file_size": 900},
                {"name": "Subs", "is_dir": True, "file_count": 1, "file_size": 100,
                 "dir": {"resources": [{"name": "a.srt", "file_size": 100}]}},
            ]},
        }
        self.others = [peer("/downloads/OtherApp/Film")]
        self.after = []
        self.after_detail = httpx.Response(404)
        self.writes = []
        self.checks = []
        self.receipt = httpx.Response(200, json={})
        self.client = Thunder("thunder", httpx.MockTransport(self.route))
        self.client.token = "offline-only"

    def route(self, request):
        path = request.url.path.removeprefix(DOCKER_CGI)
        query = request.url.params
        if path == "/drive/v1/resource/list" and request.method == "POST":
            self.resources.append(json.loads(request.content))
            if self.resource_error:
                return self.resource_error
            return httpx.Response(200, json={"list": {"resources": [self.root]}})
        if request.method != "GET":
            self.writes.append((request.method, path, list(query.multi_items()), request.content))
            if isinstance(self.receipt, Exception):
                raise self.receipt
            return self.receipt
        if path == "/drive/v1/tasks/" + KEY:
            self.assertEqual(query["space"], SPACE)
            if self.writes:
                self.checks.append("detail")
                return self.after_detail
            if self.row is None:
                return self.missing_detail
            return httpx.Response(200, json={"task": self.row})
        self.assertEqual(path, "/drive/v1/tasks")
        if "type" in query:
            self.assertEqual(query["type"], "user#runner")
            return httpx.Response(200, json={"tasks": [{"params": {"target": SPACE}}]})
        self.assertEqual(query["space"], SPACE)
        self.assertEqual(json.loads(query["filters"]), TASK_TYPES)
        if self.writes:
            self.checks.append("list")
            return httpx.Response(200, json={"tasks": self.after})
        if query.get("page_token") == "next":
            return httpx.Response(200, json={"tasks": self.others})
        return httpx.Response(200, json={
            "tasks": [] if self.listed is None else [self.listed], "next_page_token": "next",
        })

    async def info(self):
        return await self.client.deletion_info(KEY, DIGEST)

    async def test_recovery_of_legacy_orphan_uses_only_hash_and_exact_metadata(self):
        self.listed = self.row = None
        preview = await self.client.recovery_info(KEY, DIGEST, None, 1000)
        self.assertEqual(
            preview,
            {
                "key": KEY,
                "status": "absent",
                "empty": False,
                "name": "Film",
                "is_dir": True,
                "files": ["Subs/a.srt", "movie.mkv"],
                "count": 2,
                "total": 1000,
                "sizes": {"movie.mkv": 900, "Subs/a.srt": 100},
            },
        )
        self.assertEqual(self.resources, [{"page_size": 2000, "urls": "magnet:?xt=urn:btih:" + DIGEST}])
        self.assertIsNone(await self.client.recovery_info(KEY, DIGEST, None, None))
        self.assertEqual(len(self.resources), 1)
        with self.assertRaises(AdapterError):
            await self.client.recovery_info(KEY, DIGEST, None, 999)
        with patch.dict(self.root["meta"], bt_infohash="b" * 40), self.assertRaises(AdapterError):
            await self.client.recovery_info(KEY, DIGEST, None, 1000)
        self.assertFalse(self.writes)

    async def test_recovery_distinguishes_current_task_saved_manifest_and_new_claims(self):
        expected = await self.info()
        self.assertEqual(await self.client.recovery_info(KEY, DIGEST, expected, 1000), expected)
        self.listed = self.row = None
        self.resources.clear()
        self.assertEqual(
            await self.client.recovery_info(KEY, DIGEST, expected, 1000),
            dict(expected, status="absent"),
        )
        for other in (
            peer(ROOT + "/Film"),
            peer(ROOT + "/film/movie.mkv"),
            dict(peer(ROOT + "/Other"), info_hash=DIGEST),
            dict(peer(ROOT + "/Other"), url=MAGNET),
            {"id": "unknown"},
        ):
            self.others = [other]
            with self.assertRaises(AdapterError):
                await self.client.recovery_info(KEY, DIGEST, expected, 1000)
        self.assertFalse(self.resources)
        self.assertFalse(self.writes)

    async def test_missing_list_alone_or_generic_402_does_not_prove_absence(self):
        self.listed = None
        with self.assertRaises(AdapterError):
            await self.client.recovery_info(KEY, DIGEST, None, 1000)
        self.row = None
        original = self.missing_detail.json()
        for change in (
            {"HttpStatus": 402},
            {"error": "invalid_token"},
            {"error_code": 6},
            {"error_code": "5"},
            {"error_code": 5.0},
            {"task": task()},
        ):
            self.missing_detail = httpx.Response(402, json={**original, **change})
            with self.subTest(change=list(change)), self.assertRaises(AdapterError):
                await self.client.recovery_info(KEY, DIGEST, None, 1000)
        self.assertFalse(self.resources)
        self.assertFalse(self.writes)

    async def test_exact_missing_receipt_and_unavailable_metadata_fall_back_to_archive_only(self):
        before = await self.info()
        self.after_detail = self.missing_detail
        await self.client.delete_owned(KEY, DIGEST, before)
        self.assertEqual(self.checks, ["detail", "list"])
        self.assertEqual(len(self.writes), 1)
        self.writes.clear()
        self.listed = self.row = None
        self.resource_error = httpx.Response(500)
        self.assertIsNone(await self.client.recovery_info(KEY, DIGEST, None, 1000))
        self.assertFalse(self.writes)

    async def test_exact_record_only_once_and_read_both_afterwards(self):
        before = await self.info()
        self.assertFalse(self.writes)
        self.assertEqual(before, {
            "key": KEY, "status": "downloading", "empty": False, "name": "Film",
            "is_dir": True, "files": ["Subs/a.srt", "movie.mkv"], "count": 2, "total": 1000,
        })
        self.row["progress"] = 45
        self.row["params"].update(checked_size="450", speed="240000")
        await self.client.delete_owned(KEY, DIGEST, before)
        self.assertEqual(self.resources, [{"page_size": 2000, "urls": MAGNET}] * 2)
        self.assertEqual(self.writes, [(
            "POST", "/method/delete/drive/v1/tasks",
            [("space", SPACE), ("task_ids", KEY)], b"{}",
        )])
        self.assertEqual(self.checks, ["detail", "list"])

    async def test_single_file_paused_and_verified_digest_without_url(self):
        self.row.update(phase="PAUSED", name="Film.mkv", file_name="Film.mkv")
        fields = self.row["params"]
        fields.pop("url")
        fields.update(total_file_count="1", real_path=ROOT + "/Film.mkv")
        self.root = {"name": "Film.mkv", "meta": {"bt_infohash": DIGEST},
                     "file_count": 1, "file_size": 1000}
        info = await self.info()
        self.assertEqual(info["files"], ["Film.mkv"])
        self.assertEqual(self.resources[0]["urls"], "magnet:?xt=urn:btih:" + DIGEST)
        self.assertFalse(info["is_dir"])
        self.assertEqual(info["name"], "Film.mkv")
        self.assertEqual(info["status"], "paused")
        self.assertFalse(self.writes)

    async def test_file_manifest_absolute_and_relative(self):
        self.row.update(files=[
            {"real_path": ROOT + "/Film/Subs/a.srt", "size": "60"},
            {"path": "Film/movie.mkv", "size": "940"},
        ])
        self.assertEqual((await self.info())["files"], ["Subs/a.srt", "movie.mkv"])
        self.assertEqual(self.resources, [])
        for rows in (
            ["a", "../x"], ["a", "/downloads/outside"], ["a", "A"], ["a", "a/b"],
            ["a"], [{"path": "a", "selected": False}, "b"],
            [{"path": "a", "size": 9}, {"path": "b", "size": 4}],
        ):
            with self.subTest(rows=rows), patch.dict(self.row, {"files": rows}):
                with self.assertRaises(AdapterError):
                    await self.info()
        self.assertFalse(self.writes)

    async def test_resource_metadata_must_match_tree_and_confirmation(self):
        before = await self.info()
        movie, subs = self.root["dir"]["resources"]
        for part, changes in (
            (self.root, {"meta": {"bt_infohash": "b" * 40}}),
            (self.root, {"name": "Foreign"}),
            (self.root, {"file_count": 4}),
            (self.root, {"file_size": 999}),
            (self.root["dir"], {"next_page_token": "more"}),
            (movie, {"name": "other.mkv"}),
            (movie, {"name": "../escape"}),
            (movie, {"name": "nested/path"}),
            (movie, {"name": "SUBS"}),
            (movie, {"file_size": 899}),
            (subs, {"file_count": 3}),
            (subs["dir"]["resources"][0], {"file_size": 90}),
            (subs["dir"]["resources"][0], {"name": "/outside"}),
        ):
            with self.subTest(fields=list(changes)), patch.dict(part, changes):
                with self.assertRaises(AdapterError):
                    await self.client.delete_owned(KEY, DIGEST, before)
        self.assertFalse(self.writes)

    async def test_bad_or_changed_identity_never_writes(self):
        expected = await self.info()
        fields = self.row["params"]
        for target, changes in (
            (self.row, {"type": "user#runner"}), (self.row, {"id": "foreign"}),
            (self.row, {"space": "another"}), (self.row, {"name": "new"}),
            (self.row, {"file_name": "../Film"}), (self.row, {"phase": "PHASE_TYPE_COMPLETE"}),
            (self.row, {"phase": "unknown"}), (self.row, {"progress": 100}),
            (self.row, {"file_size": "0"}), (self.row, {"file_size": "1200"}),
            (fields, {"real_path": ROOT + "/../Film"}), (fields, {"real_path": ROOT + "/Other"}),
            (fields, {"total_file_count": "3"}), (fields, {"checked_size": "1000"}),
            (fields, {"parent_folder_path": "/downloads/OtherApp"}),
            (fields, {"target": "another"}), (fields, {"info_hash": "b" * 40}),
            (fields, {"url": MAGNET.replace(DIGEST, "c" * 40)}),
            (fields, {"url": "", "info_hash": ""}),
        ):
            with self.subTest(fields=list(changes)), patch.dict(target, changes):
                with self.assertRaises(AdapterError) as error:
                    await self.client.delete_owned(KEY, DIGEST, expected)
                self.assertNotIn("private-name", str(error.exception))
        for key, digest in [("multiple,ids", DIGEST), ("../x", DIGEST), (KEY, "invalid")]:
            with self.assertRaises(AdapterError):
                await self.client.delete_owned(key, digest, expected)
        self.assertFalse(self.writes)

    async def test_conflicting_or_incomplete_list_rejected_across_pages(self):
        expected = await self.info()
        for other in (
            peer(ROOT + "/Film"), peer(ROOT + "/film"), peer(ROOT + "/Film/a"),
            peer(ROOT + "/Film.xltd"), peer(ROOT), task(), {}, {"id": "nopath"},
            {"id": "2", "params": {"parent_folder_path": ROOT}, "name": "Film"},
        ):
            self.others = [other]
            with self.assertRaises(AdapterError):
                await self.client.delete_owned(KEY, DIGEST, expected)
        self.others = []
        self.listed = None
        with self.assertRaises(AdapterError):
            await self.client.delete_owned(KEY, DIGEST, expected)
        self.listed = copy.deepcopy(self.row)
        self.listed["phase"] = "DONE"
        with self.assertRaises(AdapterError):
            await self.client.delete_owned(KEY, DIGEST, expected)
        self.assertFalse(self.writes)

    async def test_lost_receipt_and_conflicting_readbacks_are_uncertain(self):
        expected = await self.info()
        missing = httpx.Response(404)
        for reply, detail, remaining in (
            (httpx.ReadTimeout("sensitive"), missing, []),
            (httpx.Response(500), missing, []),
            (httpx.Response(200, json={"success": False}), missing, []),
            (httpx.Response(200, json={}), httpx.Response(200, json=task()), []),
            (httpx.Response(200, json={}), missing, [self.row]),
            (httpx.Response(200, json={}), missing, [peer(ROOT + "/Film")]),
            (httpx.Response(200, json={}), missing, None),
        ):
            self.writes.clear()
            self.receipt, self.after_detail, self.after = reply, detail, remaining
            with self.assertRaises(Uncertain) as error:
                await self.client.delete_owned(KEY, DIGEST, expected)
            self.assertNotIn("sensitive", str(error.exception))
            self.assertEqual(len(self.writes), 1)
