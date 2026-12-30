import tempfile
import unittest
from pathlib import Path, PurePosixPath

from nasbridge._download import AdapterError
from nasbridge._motrix import _retired_receipt
from nasbridge.inventory import publication_candidates, recovered_files
from nasbridge.publish import PublishError, _select


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.digest = "a" * 40
        self.parent = PurePosixPath("/downloads/Cue")
        path = str(self.parent / "Film")
        self.task = dict(
            status="completed",
            infoHash=self.digest,
            finalPath=path,
            diskPath=path,
            finalName="Film",
            progress=1,
            totalBytes=10,
            sizeWhenDone=10,
            downloadedBytes=10,
            fileCount=2,
        )
        self.receipt = _retired_receipt(self.task, self.parent)
        self.dir = self.root / "Film"
        self.dir.mkdir()
        (self.dir / "Film.mkv").write_bytes(b"abcdef")
        (self.dir / "Film.srt").write_bytes(b"text")

    def test_exact(self):
        self.assertEqual(
            recovered_files(self.root, self.receipt, self.digest),
            ["Film/Film.mkv", "Film/Film.srt"],
        )
        self.assertEqual(
            recovered_files(
                self.dir,
                dict(self.receipt, name="Film.mkv", size=6, count=1),
                self.digest,
            ),
            ["Film.mkv"],
        )

    def test_incomplete_receipt(self):
        for patch in [
            dict(status="downloading"),
            dict(progress=0),
            dict(infoHash=None),
            dict(diskPath="/elsewhere"),
            dict(fileCount=0),
            dict(sizeWhenDone=0),
        ]:
            with self.assertRaises(AdapterError):
                _retired_receipt(self.task | patch, self.parent)

    def test_mismatch(self):
        for patch in [
            dict(digest="b" * 40),
            dict(count=1),
            dict(size=11),
            dict(name=".."),
        ]:
            with self.assertRaises(ValueError):
                recovered_files(self.root, self.receipt | patch, self.digest)
        (self.dir / "Film.srt").unlink()
        (self.dir / "Film.srt").symlink_to(self.dir / "Film.mkv")
        with self.assertRaises(ValueError):
            recovered_files(self.root, self.receipt, self.digest)

    def test_tiny_extras(self):
        rows = [
            ("Movie.mkv", 1, 2, 13687346474, 1),
            ("extra.MP4", 1, 3, 296080, 1),
            ("ad.MKV", 1, 4, 636976, 1),
            ("Movie.zh.srt", 1, 5, 12, 1),
        ]
        self.assertEqual(publication_candidates(rows), ["Movie.mkv", "Movie.zh.srt"])
        with self.assertRaises(PublishError):
            _select(publication_candidates(rows + [("second.mp4", 1, 6, 109000000, 1)]))
