"""Only locally created media placeholders, status records and hard links."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from nasbridge.library_status import annotate, classify, file_identity, publication
from nasbridge.publish import PublishError, publish


class StatusSnapshot(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "library-status.json"
        self.payload = {"version": 1, "checked_at": 1000, "jobs": {"old-job_0": "imported"}}
        self.job = {"id": "old-job_0", "status": "published", "kind": "movie", "created_at": 900}

    def read(self, now=1010):
        self.path.write_text(json.dumps(self.payload))
        return annotate([dict(self.job)], self.path, now=now)[0]

    def test_only_known_published_movie_ids_are_annotated(self):
        self.assertEqual(annotate([dict(self.job)], self.path), [self.job])
        got = self.read()
        self.assertEqual(got["library_status"], "imported")
        self.assertEqual(got["library_checked_at"], 1000)
        self.assertEqual(got["status"], "published")
        for edit in ({"status": "queued"}, {"status": "replaced"}, {"kind": "tv"}):
            other = {**self.job, **edit}
            self.assertNotIn("library_status", annotate([other], self.path, now=1100)[0])
        for edit in ({"id": "different"}, {"created_at": 1001}):
            unknown = annotate([{**self.job, **edit}], self.path, now=1100)[0]
            self.assertEqual(unknown["library_status"], "unknown")
            self.assertNotIn("library_checked_at", unknown)

    def test_offline_sync_preserves_last_verification_with_age_notice(self):
        stale = self.read(3000)
        self.assertEqual((stale["library_status"], stale["library_checked_at"]), ("imported", 1000))
        self.assertIn("待刷新", stale["library_message"])
        self.assertNotIn("待刷新", self.read()["library_message"])
        self.assertEqual(self.read(900)["library_status"], "unknown")

    def test_invalid_records_never_echo_untrusted_data(self):
        for raw in (
            '{"version":1,"checked_at":1000,"jobs":{"old-job_0":"imported","old-job_0":"failed"}}',
            '{"version":1,"checked_at":1000,"jobs":{"old-job_0":"private-detail"}}',
            '{"version":1,"checked_at":1000,"jobs":{"old-job_0":"imported"},"path":"private-detail"}',
            '{"version":1,"checked_at":1000,"jobs":[]}', "not json", "x" * 100000,
        ):
            self.path.write_text(raw)
            actual = annotate([dict(self.job)], self.path, now=1010)[0]
            self.assertEqual(actual["library_status"], "unknown")
            self.assertNotIn("private-detail", str(actual))
        other = self.root / "target"
        other.write_text(json.dumps(self.payload))
        self.path.unlink()
        self.path.symlink_to(other)
        self.assertEqual(annotate([dict(self.job)], self.path, now=1010)[0]["library_status"], "unknown")

    def test_all_ledger_outcomes_have_safe_messages(self):
        for status in ("imported", "pending", "failed", "unknown", "partial"):
            self.payload["jobs"]["old-job_0"] = status
            job = self.read()
            self.assertEqual(job["library_status"], status)
            self.assertTrue(job["library_message"])


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.incoming = self.root / "incoming/Cue"
        self.ready = self.root / "ready"
        self.destination = self.root / "catalog"
        self.incoming.mkdir(parents=True)
        self.ready.mkdir()
        self.destination.mkdir()
        self.entry = {"status": "imported", "imported_count": 1, "unresolved_files": []}

    def test_multifile_task_uses_the_original_publication_selection(self):
        paths = ["Film/Film.mkv", "Film/Subs/Film.en.srt", "Film/sample.mkv", "Film/info.txt"]
        for path in paths:
            p = self.incoming / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"fixture")
        self.assertEqual(publish(self.root, "job", paths), 2)
        folder, videos = publication(self.incoming, self.ready, paths)
        self.assertEqual((folder, len(videos)), ("Film", 1))
        target = self.destination / "renamed.mkv"
        target.write_bytes(b"fixture")
        self.assertEqual(classify(self.entry, videos, {file_identity(self.destination, target.name)}), "unknown")
        target.unlink()
        os.link(self.ready / folder / "Film.mkv", target)
        self.assertEqual(classify(self.entry, videos, {file_identity(self.destination, target.name)}), "imported")
        target.unlink()
        target.symlink_to(self.incoming / paths[0])
        with self.assertRaises(ValueError):
            file_identity(self.destination, target.name)
        (self.ready / folder / "other.mkv").write_bytes(b"fixture")
        with self.assertRaises(ValueError):
            publication(self.incoming, self.ready, paths)

    def test_ambiguous_sources_misleading_paths_and_replaced_links(self):
        for name in ("movie-a.mkv", "movie-b.mkv"):
            (self.incoming / name).write_bytes(b"same")
        with self.assertRaises(PublishError):
            publication(self.incoming, self.ready, ["movie-a.mkv", "movie-b.mkv"])
        folder = self.ready / "movie-a"
        folder.mkdir()
        os.link(self.incoming / "movie-b.mkv", folder / "movie-a.mkv")
        with self.assertRaises(ValueError):
            publication(self.incoming, self.ready, ["movie-a.mkv"])
        (self.destination / "link").symlink_to(self.incoming)
        for path in ("../ready/movie-a/movie-a.mkv", "/film.mkv", "link/movie-b.mkv"):
            with self.assertRaises((ValueError, OSError)):
                file_identity(self.destination, path)

    def test_exact_in_place_files_and_successful_clean_ledger_are_both_required(self):
        videos = {"video-one", "video-two"}
        full = {**self.entry, "imported_count": 2}
        self.assertEqual(classify(full, videos, videos), "imported")
        self.assertEqual(classify(full, videos, {"video-one"}), "partial")
        self.assertEqual(classify(self.entry, videos, videos), "partial")
        self.assertEqual(classify({**full, "unresolved_files": ["x"]}, videos, videos), "partial")
        self.assertEqual(classify(full, videos, set()), "unknown")
        self.assertEqual(classify(None, videos, videos), "unknown")
        for state in ("failed", "ignored", "skipped", "pending", "other"):
            entry = dict(self.entry, status=state, imported_count=0)
            expected = {"pending": "pending", "other": "unknown"}.get(state, "failed")
            self.assertEqual(classify(entry, videos, set()), expected)
