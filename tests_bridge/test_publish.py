"""Only disposable local directories. No downloader or host API is contacted."""

import errno
import hashlib
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from nasbridge import publish as publisher

PublishError = publisher.PublishError


class PublishTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name) / "movies"
        self.src = self.base / "incoming/Cue"
        self.dst = self.base / "ready"
        self.src.mkdir(parents=True)
        self.dst.mkdir()
        self.movie = "电影 (2024).1080p"
        self.main = self.movie + ".mkv"
        self.sub = self.movie + ".zh-CN.srt"

    def put(self, rel, payload=b"payload", *, root=None):
        path = (root or self.src) / rel
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(payload)
        return path

    def run_job(self, *files, job="j1", legacy=False):
        return publisher.publish(self.base, job, list(files), legacy=legacy)

    def test_one_atomic_publication_and_retry(self):
        video = self.put("sample-film/" + self.main)
        sub = self.put("sample-film/Subs/" + self.sub)
        ignored = [self.put("sample-film/" + n) for n in (
            "Other.srt", "sample.avi", "Movie.torrent", "poster.jpg", "command.sh",
            "trailer.mp4", "p.strm", "evil.nfo",
        )]
        paths = [str(p.relative_to(self.src)) for p in (video, sub, *ignored)]
        real = publisher._rename_exclusive

        def before(*args):
            self.assertEqual([], list(self.dst.iterdir()))
            stg = self.base / ".cue-staging" / args[1]
            self.assertTrue((stg / self.main).samefile(video))
            self.assertTrue((stg / self.sub).samefile(sub))
            real(*args)

        with mock.patch.object(publisher, "_rename_exclusive", side_effect=before) as rename:
            self.assertEqual(2, self.run_job(*paths))
            rename.assert_called_once()
        target = self.dst / self.movie
        self.assertEqual(sorted([self.main, self.sub]), sorted(p.name for p in target.iterdir()))
        self.assertTrue(video.samefile(target / self.main))
        self.assertTrue(sub.samefile(target / self.sub))
        self.assertTrue(all(p.stat().st_nlink == 1 for p in ignored))
        self.assertEqual(2, video.stat().st_nlink)
        (self.base / "library-film.mkv").hardlink_to(video)
        self.assertEqual(2, self.run_job(*reversed(paths)))
        self.assertEqual(3, video.stat().st_nlink)
        self.assertEqual(2, sub.stat().st_nlink)

    def test_legacy_is_explicit(self):
        f = self.put(self.main, root=self.src.parent)
        with self.assertRaises(PublishError):
            self.run_job(self.main)
        self.assertEqual(1, self.run_job(self.main, legacy=True))
        self.assertTrue((self.dst / self.movie / self.main).samefile(f))

    def test_generic_file_uses_movie_folder(self):
        v = self.put("Title (2007)/video.mp4")
        self.assertEqual(1, self.run_job("Title (2007)/video.mp4"))
        self.assertTrue(v.samefile(self.dst / "Title (2007)/video.mp4"))

    def test_untrusted_paths(self):
        for f in ["", " ", "../file.mkv", "Dir/../../bad.mp4", "/outside.mkv", "A/./B.avi",
                  "A//B.mkv", "a\\b.mkv", "x\x00.mkv", "m\np.mkv", "A/../a.txt",
                  "dir/.secret.mp4", ".dir/x.mp4", "C:/movie.mkv", None, 123]:
            with self.subTest(file=f), self.assertRaises(PublishError):
                self.run_job(f)
        self.assertEqual([], list(self.dst.iterdir()))

    def test_episodes_and_discs_not_sent_to_movies(self):
        for f in ["Test.S01E01.mkv", "Test s1e1.mp4", "Show.S1/Show.1.mkv",
                  "S02/E03.mkv", "Show Season 3/test.mp4", "电视剧第十二集.mp4",
                  "剧名.全10集.720p.mp4", "Test 1x01.mkv", "Show.S02E03E04.avi",
                  "Title.EP01.mkv", "BDMV/STREAM/00000.m2ts", "abc.iso", "video.strm"]:
            self.put(f)
            with self.subTest(file=f), self.assertRaises(PublishError):
                self.run_job(f)
        self.assertEqual([], list(self.dst.iterdir()))

    def test_ambiguous_and_empty(self):
        self.put("a.mkv")
        self.put("b.mkv")
        self.put("empty.mov", b"")
        for files in [[], ["a.mkv", "b.mkv"], ["empty.mov"], ["a.mkv", "a.mkv"],
                      ["a.srt"], ["a.mkv", "a.srt", "Subs/a.srt"]]:
            with self.subTest(files=files), self.assertRaises(PublishError):
                self.run_job(*files)
        self.assertEqual([], list(self.dst.iterdir()))

    def test_symlink_directory_and_file(self):
        foreign = self.put("other/movie.mkv", root=self.base.parent)
        (self.src / "evil").symlink_to(foreign.parent)
        (self.src / "film.mkv").symlink_to(foreign)
        for rel in ("evil/movie.mkv", "film.mkv"):
            with self.assertRaises(PublishError):
                self.run_job(rel)
        self.assertEqual(1, foreign.stat().st_nlink)
        self.assertEqual([], list(self.dst.iterdir()))

    def test_prelinked_source_not_adopted(self):
        original = self.put("original", root=self.base.parent)
        (self.src / "film.mp4").hardlink_to(original)
        with self.assertRaises(PublishError):
            self.run_job("film.mp4")
        self.assertEqual(2, original.stat().st_nlink)
        self.assertEqual([], list(self.dst.iterdir()))

    def test_destination_symlink_untouched(self):
        v = self.put(self.main)
        outside = self.base.parent / "foreign"
        outside.mkdir()
        (self.dst / self.movie).symlink_to(outside)
        with self.assertRaises(PublishError):
            self.run_job(self.main)
        self.assertTrue((self.dst / self.movie).is_symlink())
        self.assertEqual([], list(outside.iterdir()))
        self.assertEqual(1, v.stat().st_nlink)

    def test_renamed_source_between_check_and_link(self):
        video = self.put(self.main)
        foreign = self.put("outside", root=self.base.parent)
        link = os.link

        def swap(*args, **kwargs):
            video.rename(self.src / "saved")
            video.symlink_to(foreign)
            link(*args, **kwargs)

        with mock.patch.object(publisher.os, "link", side_effect=swap):
            with self.assertRaises(PublishError):
                self.run_job(self.main)
        self.assertEqual([], list(self.dst.iterdir()))
        self.assertEqual(1, foreign.stat().st_nlink)
        self.assertTrue(video.is_symlink())
        self.assertEqual(1, (self.src / "saved").stat().st_nlink)

    def test_update_during_link(self):
        video = self.put(self.main)
        link = os.link

        def mutate(*args, **kwargs):
            link(*args, **kwargs)
            video.write_bytes(b"updated while checking")

        with mock.patch.object(publisher.os, "link", side_effect=mutate):
            with self.assertRaises(PublishError):
                self.run_job(self.main)
        self.assertEqual([], list(self.dst.iterdir()))
        self.assertEqual(1, video.stat().st_nlink)
        self.assertEqual(b"updated while checking", video.read_bytes())

    def test_rollback_new_links_only_when_cross_device(self):
        video = self.put(self.main)
        sub = self.put(self.sub)
        link = os.link

        def fail_second(src, *args, **kwargs):
            if src == self.sub:
                raise OSError(errno.EXDEV, "non-public path")
            link(src, *args, **kwargs)

        with mock.patch.object(publisher.os, "link", side_effect=fail_second):
            with self.assertRaisesRegex(PublishError, "跨挂载"):
                self.run_job(self.main, self.sub)
        self.assertEqual([], list(self.dst.iterdir()))
        self.assertEqual(1, video.stat().st_nlink)
        self.assertEqual(1, sub.stat().st_nlink)
        self.assertEqual(2, self.run_job(self.main, self.sub))

    def test_existing_different_item_never_overwritten(self):
        old = self.put("Old/" + self.main)
        new = self.put("New/" + self.main)
        self.run_job("Old/" + self.main)
        with self.assertRaises(PublishError):
            self.run_job("New/" + self.main, job="j2")
        self.assertTrue((self.dst / self.movie / self.main).samefile(old))
        self.assertEqual(1, new.stat().st_nlink)

    def test_destination_created_immediately_before_rename(self):
        video = self.put(self.main)
        target = self.dst / self.movie
        real = publisher._rename_exclusive
        seen = []

        def collide(*args):
            target.mkdir()
            seen.append(target.stat().st_ino)
            real(*args)

        with mock.patch.object(publisher, "_rename_exclusive", side_effect=collide):
            with self.assertRaises(PublishError):
                self.run_job(self.main)
        self.assertEqual(seen, [target.stat().st_ino])
        self.assertEqual([], list(target.iterdir()))
        self.assertEqual(1, video.stat().st_nlink)

    def test_staging_after_crash(self):
        temp = self.base / ".cue-staging"
        temp.mkdir(mode=0o700)
        task = temp / hashlib.sha256(b"j1").hexdigest()
        task.mkdir(mode=0o700)
        video = self.put(self.main)
        (task / self.main).hardlink_to(video)
        self.put(self.sub)
        self.assertEqual(2, self.run_job(self.main, self.sub))
        self.assertTrue((self.dst / self.movie / self.main).samefile(video))

    def test_concurrent_retry(self):
        v = self.put(self.main)
        with ThreadPoolExecutor(max_workers=4) as pool:
            answers = list(pool.map(lambda _: self.run_job(self.main), range(8)))
        self.assertEqual([1] * 8, answers)
        self.assertEqual(2, v.stat().st_nlink)


if __name__ == "__main__":
    unittest.main()
