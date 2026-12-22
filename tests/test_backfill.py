"""Tests for the full-archive backfill index (sgbackfill.py): resumable sqlite queue, newest-first order,
file verification, and the quota stop. No network, no browser."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from sgbackfill import BackfillDB, verify_album_files, album_id_of  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 3000


def k(n):
    return f"/girls/x/album/{n}/t"


class BackfillDBTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = BackfillDB(Path(self.tmp.name) / "b.db")

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, ids, feed="sg", nxt=0, done=False):
        self.db.add_feed_page(feed, [(k(i), i, f"https://x{k(i)}/") for i in ids], nxt, done)

    def test_album_id(self):
        self.assertEqual(album_id_of(k(5896001)), 5896001)

    def test_newest_first_and_done_skipped_after_restart(self):
        self.add([100, 300, 200])
        self.assertEqual(self.db.next_album(3)[0], k(300))
        self.db.mark_done(k(300), "u", ["a.jpg"], 3000)
        self.db.db.close()
        db2 = BackfillDB(self.db.path)  # "restart"
        self.assertEqual(db2.next_album(3)[0], k(200))
        self.assertTrue(db2.is_done(k(300)))
        self.assertEqual(db2.files_of(k(300)), ["a.jpg"])

    def test_index_walk_resumes_at_stored_offset(self):
        self.assertEqual(self.db.feed_state("sg"), (0, 0))
        self.add([1, 2], nxt=24)
        self.assertEqual(self.db.feed_state("sg"), (24, 0))
        self.add([2, 3], nxt=48, done=True)  # duplicate album ids are ignored
        self.assertEqual(self.db.feed_state("sg"), (48, 1))
        self.assertEqual(self.db.total_albums(), 3)

    def test_failed_album_waits_its_gap_and_is_parked_not_dropped(self):
        cfg = dict(__import__("sgbackfill").DEFAULTS, max_album_attempts=2)
        self.add([10, 20])
        self.db.mark_failure(k(20), "boom", cfg, "failed", now=0)
        self.assertEqual(self.db.next_album(now=1)[0], k(10))  # 20 waits out its gap, the other goes first
        self.db.mark_done(k(10), "u", ["a.jpg"], 1)
        self.assertIsNone(self.db.next_album(now=1))            # still waiting, but not forgotten
        self.assertEqual(self.db.waiting(), 1)
        self.assertEqual(self.db.next_album(now=700)[0], k(20))  # due after the 10 min gap
        self.db.mark_failure(k(20), "boom", cfg, "failed", now=700)
        self.assertEqual(self.db.state_of(k(20)), "failed")      # parked after max attempts ...
        self.assertEqual(self.db.waiting(), 1)                   # ... and still counted as waiting
        self.assertEqual(self.db.next_album(now=700 + 86400)[0], k(20))  # back in the next round

    def test_verify_album_files(self):
        d = Path(self.tmp.name) / "album"
        d.mkdir()
        (d / "a.jpg").write_bytes(JPEG)
        (d / "bad.jpg").write_bytes(b"x" * 3000)
        (d / "tiny.jpg").write_bytes(b"\xff\xd8\xff")
        ok, nbytes, _ = verify_album_files(d, ["a.jpg"])
        self.assertTrue(ok)
        self.assertEqual(nbytes, len(JPEG))
        self.assertFalse(verify_album_files(d, ["a.jpg", "bad.jpg"])[0])
        self.assertFalse(verify_album_files(d, ["tiny.jpg"])[0])
        self.assertFalse(verify_album_files(d, ["missing.jpg"])[0])


if __name__ == "__main__":
    unittest.main()
