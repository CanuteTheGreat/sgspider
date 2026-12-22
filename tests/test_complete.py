"""Completeness regressions (2026-12-22).

Albums were marked done after reading an album page that could still be filling in, and nothing compared the
count with the site's own photo list (/api/get_album_info/ID/). These tests pin, with fixtures only (no network,
no browser, no real site):
  - a slow page: the grid is re-read until it has all photos,
  - missing photos: the album is not done, it is queued again and retried later with growing gaps,
  - retry rounds: parked after 3 attempts, then retried after a day, then weekly; never given up,
  - same title: the second album gets its own folder, the first one is untouched,
  - photos the site lists with one shared image file, video entries, removed photos: recorded reasons,
  - the audit of older 'done' albums (gentle pacing, back-off) and requeueing of short ones,
  - model-by-model ordering and the queue counts in the health file.
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sgbackfill  # noqa: E402
import sgspider  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20000 + b"\xff\xd9"
CFG = dict(sgbackfill.DEFAULTS)


def album_url(model, aid, slug):
    return f"https://www.suicidegirls.com/girls/{model}/album/{aid}/{slug}/"


def api_info(aid, n, same_file=False, videos=0):
    photos = []
    for i in range(n):
        h = "same" if same_file else f"p{aid}x{i}"
        photos.append({"album_photo_id": 1000 + i, "number": i,
                       "urls": {"original": f"https://cdn.example/photos/{h}.jpg?k=1", "460x460": f"https://cdn.example/c/{h}.jpg"}})
    for j in range(videos):
        photos.append({"album_photo_id": 5000 + j, "number": n + j, "urls": {}})
    return {"id": aid, "name": "x", "photos": photos}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        s = sgspider.SGSpider()
        s.download_dir = self.root / "dl"
        s.backfill_db_file = self.root / "b.db"
        s.album_index_file = self.root / "albums.json"
        s.health_file = self.root / "health.json"
        s.placeholder_hash = "x" * 64
        s.sleep = lambda *a, **k: None
        s.load_album_index()
        self.s = s
        self.db = s.backfill_db
        self.api = {}          # album id -> (status, info)
        self.api_calls = []
        self.broken = {}       # file name -> HTTP status (download fails)
        s.fetch_album_api = self.fake_api
        s.download_image = self.fake_download
        s.queue_cfg = CFG

    def tearDown(self):
        self.tmp.cleanup()

    def fake_api(self, album_id, min_interval=None):
        self.api_calls.append((str(album_id), min_interval))
        return self.api.get(str(album_id))

    def fake_download(self, url, path):
        name = path.name
        if name in self.broken:
            self.s._download_status[name] = self.broken[name]
            return (False, False)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(JPEG)
        return (True, False)

    def add(self, model, aid, slug, n=3, **kw):
        url = album_url(model, aid, slug)
        key = self.s.album_key(url)
        self.db.add_feed_page("sg", [(key, aid, url)], 1, False)
        self.api[str(aid)] = (200, api_info(aid, n, **kw))
        return url, key


class SlowPage(Base):
    def test_grid_is_read_until_all_photos_are_there(self):
        self.s.album_wait_timeout = 5000
        grids = iter([["a"], ["a"], ["a", "b"], ["a", "b", "c"], ["a", "b", "c", "d"]] + [["a", "b", "c", "d"]] * 10)
        last = [["a"]]

        def read():
            last[0] = next(grids)
            return last[0]
        got = self.s.settle_hrefs(read, ["a"], expected=4)
        self.assertEqual(got, ["a", "b", "c", "d"])

    def test_page_that_really_has_fewer_is_not_waited_on_forever(self):
        self.s.album_wait_timeout = 100
        real_sleep = time.sleep
        self.s.sleep = lambda secs, *a: real_sleep(0.03)
        got = self.s.settle_hrefs(lambda: ["a", "b"], ["a", "b"], expected=5)
        self.assertEqual(got, ["a", "b"])

    def test_without_a_known_count_it_waits_until_growth_stops(self):
        seq = iter([["a", "b"], ["a", "b", "c"]] + [["a", "b", "c"]] * 10)
        self.assertEqual(self.s.settle_hrefs(lambda: next(seq), ["a"], None), ["a", "b", "c"])

    def test_album_is_complete_even_when_the_page_is_never_opened(self):
        # the site's list is the source: the album page is not needed (and a half-loaded one cannot shorten the album)
        url, key = self.add("coolicio", 4401179, "something-special", n=40)
        self.s.extract_image_urls = mock.Mock(side_effect=AssertionError("page must not be needed"))
        n, auth, opened = self.s.process_album(url)
        self.assertEqual(self.db.state_of(key), "done")
        self.assertEqual(len(list((self.s.download_dir / "coolicio/something-special").iterdir())), 40)
        self.assertEqual(self.s.last_outcome["have"], 40)
        self.assertEqual(self.s.last_outcome["expected"], 40)


class Completeness(Base):
    def test_missing_photos_keep_the_album_out_of_done_and_queue_it_again(self):
        url, key = self.add("babilina", 6043866, "day-off", n=49)
        self.broken = {"p6043866x5.jpg": 500, "p6043866x6.jpg": 500}
        self.s.process_album(url)
        self.assertEqual(self.s.last_outcome["status"], "short")
        self.assertEqual(self.db.state_of(key), "short")
        self.assertEqual(self.db.attempts_of(key), 1)
        self.assertNotIn(key, self.s.album_index)
        self.assertIn("2 of 49", self.s.last_outcome["error"])
        # due again after the first gap, then it is filled in: only the missing files are fetched
        self.broken = {}
        fetched = []
        orig = self.s.download_image
        self.s.download_image = lambda u, p: (fetched.append(p.name), orig(u, p))[1]
        self.db.db.execute("UPDATE albums SET next_try=0")
        self.s.process_album(url)
        self.assertEqual(sorted(fetched), ["p6043866x5.jpg", "p6043866x6.jpg"])
        self.assertEqual(self.db.state_of(key), "done")
        self.assertEqual(self.db.db.execute("SELECT expected FROM albums WHERE key=?", (key,)).fetchone()[0], 49)

    def test_album_is_never_done_when_the_site_lists_more_than_is_on_disk(self):
        url, key = self.add("x", 1, "a", n=10)
        self.broken = {f"p1x{i}.jpg": 503 for i in range(10)}
        self.s.process_album(url)
        self.assertEqual(self.s.last_outcome["status"], "failed")
        self.assertNotEqual(self.db.state_of(key), "done")

    def test_listed_photos_that_share_one_image_file_are_all_saved(self):
        # the real coolicio album: 40 listed photos, one identical image file
        url, key = self.add("coolicio", 4401179, "something-special", n=40, same_file=True)
        self.s.process_album(url)
        files = sorted(p.name for p in (self.s.download_dir / "coolicio/something-special").iterdir())
        self.assertEqual(len(files), 40)
        self.assertEqual(len(set(files)), 40)
        self.assertEqual(self.db.state_of(key), "done")

    def test_video_entries_are_a_recorded_reason(self):
        url, key = self.add("x", 2, "vid", n=5, videos=2)
        self.s.process_album(url)
        self.assertEqual(self.db.state_of(key), "done")
        reason, expected = self.db.db.execute("SELECT reason, expected FROM albums WHERE key=?", (key,)).fetchone()
        self.assertEqual(expected, 7)
        self.assertIn("2 listed entries have no image file", reason)

    def test_photo_gone_from_the_image_server_needs_repeated_404_then_gets_a_reason(self):
        url, key = self.add("x", 3, "gone", n=4)
        self.broken = {"p3x1.jpg": 404}
        self.s.process_album(url)
        self.assertEqual(self.db.state_of(key), "short")      # first attempt: not accepted
        self.db.db.execute("UPDATE albums SET next_try=0, attempts=2")
        self.s.process_album(url)
        self.assertEqual(self.db.state_of(key), "done")
        reason = self.db.db.execute("SELECT reason FROM albums WHERE key=?", (key,)).fetchone()[0]
        self.assertIn("no longer on the image server", reason)

    def test_server_errors_are_never_accepted_as_removed(self):
        url, key = self.add("x", 4, "err", n=3)
        self.broken = {"p4x1.jpg": 500}
        self.db.ensure_album(key, url)
        self.db.db.execute("UPDATE albums SET attempts=2")
        self.s.process_album(url)
        self.assertNotEqual(self.db.state_of(key), "done")

    def test_removed_album_and_empty_album_are_not_failures(self):
        url, key = self.add("x", 5, "gone")
        self.api["5"] = (404, None)
        self.s.process_album(url)
        self.assertEqual(self.s.last_outcome["status"], "empty")
        self.api["5"] = (200, {"id": 5, "photos": []})
        self.s.process_album(url)
        self.assertEqual(self.s.last_outcome["status"], "empty")

    def test_old_done_record_without_a_count_is_not_trusted(self):
        url, key = self.add("x", 6, "old", n=3)
        self.s.process_album(url)
        self.db.db.execute("UPDATE albums SET expected=NULL")
        self.assertFalse(self.s.album_already_complete(url, self.s.download_dir / "x/old"))
        self.db.db.execute("UPDATE albums SET expected=3")
        self.assertTrue(self.s.album_already_complete(url, self.s.download_dir / "x/old"))


class SameTitle(Base):
    def test_second_album_with_the_same_title_gets_its_own_folder(self):
        u1, k1 = self.add("soulful", 100, "flora", n=3)
        u2, k2 = self.add("soulful", 200, "flora", n=4)
        self.s.process_album(u1)
        before = sorted(p.name for p in (self.s.download_dir / "soulful/flora").iterdir())
        self.s.process_album(u2)
        self.assertEqual(self.db.dir_of(k1), "soulful/flora")
        self.assertEqual(self.db.dir_of(k2), "soulful/flora-200")
        self.assertEqual(sorted(p.name for p in (self.s.download_dir / "soulful/flora").iterdir()), before)
        self.assertEqual(len(list((self.s.download_dir / "soulful/flora-200").iterdir())), 4)
        # the choice is stable
        self.assertEqual(self.db.claim_dir(k2, u2), "soulful/flora-200")

    def test_albums_already_done_in_one_folder_are_separated_by_moving_files(self):
        d = self.s.download_dir / "aprilreign/wakey-wakey"
        d.mkdir(parents=True)
        for name in ("a1.jpg", "a2.jpg", "b1.jpg"):
            (d / name).write_bytes(JPEG)
        for aid, files in ((10, ["a1.jpg", "a2.jpg"]), (20, ["b1.jpg"])):
            url = album_url("aprilreign", aid, "wakey-wakey")
            key = self.s.album_key(url)
            self.db.add_feed_page("sg", [(key, aid, url)], 1, False)
            self.db.mark_done(key, url, files, 1, rel_dir="aprilreign/wakey-wakey")
        bf = sgbackfill.Backfill(self.s)
        bf.load_config()
        moved = bf.fix_shared_folders()
        self.assertEqual([m[0] for m in moved], [self.s.album_key(album_url("aprilreign", 20, "wakey-wakey"))])
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["a1.jpg", "a2.jpg"])
        self.assertEqual(sorted(p.name for p in (d.parent / "wakey-wakey-20").iterdir()), ["b1.jpg"])


class RetryRounds(Base):
    def test_gaps_grow_then_the_album_is_parked_and_comes_back_daily_then_weekly(self):
        url, key = self.add("x", 7, "r")
        t0 = 1_000_000
        gaps = []
        for i in range(3):
            self.db.mark_failure(key, "boom", CFG, "failed", now=t0)
            gaps.append(self.db.db.execute("SELECT next_try FROM albums WHERE key=?", (key,)).fetchone()[0] - t0)
        self.assertEqual(gaps, [600, 3600, 86400])
        self.assertEqual(self.db.state_of(key), "failed")          # parked, not given up
        self.assertIsNone(self.db.next_album(now=t0 + 86399))
        self.assertEqual(self.db.next_album(now=t0 + 86400)[0], key)  # retried in the next round
        for i in range(3):
            self.db.mark_failure(key, "boom", CFG, "failed", now=t0 + 86400)
        nxt = self.db.db.execute("SELECT next_try FROM albums WHERE key=?", (key,)).fetchone()[0]
        self.assertEqual(nxt - (t0 + 86400), 7 * 86400)            # later rounds: weekly
        self.assertEqual(self.db.waiting(), 1)

    def test_retry_comes_after_fresh_albums_of_the_current_model_but_before_the_next_model(self):
        _, ka = self.add("alice", 10, "a")
        _, kb = self.add("alice", 9, "b")
        _, kc = self.add("zed", 50, "z")
        self.db.mark_failure(kb, "boom", CFG, "failed", now=0)       # b failed once, due after 600 s
        now = 1000
        # current model alice: the fresh album a first, then the retry b, then the other model
        self.assertEqual(self.db.next_album(now=now, model="alice")[0], ka)
        self.db.mark_done(ka, album_url("alice", 10, "a"), ["f.jpg"], 1)
        self.assertEqual(self.db.next_album(now=now, model="alice")[0], kb)
        self.db.mark_done(kb, album_url("alice", 9, "b"), ["f.jpg"], 1)
        self.assertEqual(self.db.next_album(now=now, model="alice")[0], kc)

    def test_one_models_albums_are_finished_before_the_next_model_starts(self):
        order = [("a", 90), ("b", 80), ("a", 70), ("b", 60), ("a", 50)]
        for m, aid in order:
            self.add(m, aid, f"s{aid}")
        seen, model = [], None
        while True:
            row = self.db.next_album(now=10, model=model)
            if not row:
                break
            key = row[0]
            model = self.db.model_of(key)
            seen.append((model, sgbackfill.album_id_of(key)))
            self.db.mark_done(key, row[1], ["f.jpg"], 1)
        self.assertEqual(seen, [("a", 90), ("a", 70), ("a", 50), ("b", 80), ("b", 60)])  # newest album's model first

    def test_backfill_is_not_complete_while_anything_waits(self):
        url, key = self.add("x", 8, "w")
        bf = sgbackfill.Backfill(self.s)
        for i in range(3):
            self.db.mark_failure(key, "boom", CFG, "failed")
        self.assertEqual(bf.exit_when_idle(), sgbackfill.EXIT_WAIT)
        self.db.mark_done(key, url, ["f.jpg"], 1, expected=1)
        self.assertEqual(bf.exit_when_idle(), sgbackfill.EXIT_DONE)

    def test_health_file_shows_short_failed_and_parked(self):
        _, k1 = self.add("x", 21, "s1")
        _, k2 = self.add("x", 22, "s2")
        _, k3 = self.add("x", 23, "s3")
        self.db.mark_short(k1, "audit: 2 missing")
        self.db.mark_failure(k2, "boom", CFG, "failed")
        for _ in range(3):
            self.db.mark_failure(k3, "boom", CFG, "failed")
        self.s.update_health_queue(self.db.queue_counts())
        q = json.loads(self.s.health_file.read_text())["queue"]
        self.assertEqual((q["short"], q["failed"], q["parked"]), (1, 2, 1))


class Audit(Base):
    def bf(self):
        bf = sgbackfill.Backfill(self.s)
        bf.load_config()
        bf.marker_dir = self.root
        return bf

    def done_album(self, model, aid, slug, listed, on_disk):
        url, key = self.add(model, aid, slug, n=listed)
        d = self.s.download_dir / f"{model}/{slug}"
        d.mkdir(parents=True, exist_ok=True)
        names = [f"p{aid}x{i}.jpg" for i in range(on_disk)]
        for n in names:
            (d / n).write_bytes(JPEG)
        self.db.mark_done(key, url, names, 1)               # an older record: no expected count
        self.db.db.execute("UPDATE albums SET expected=NULL, checked=NULL WHERE key=?", (key,))
        return url, key

    def test_audit_requeues_a_short_album_and_passes_a_complete_one(self):
        _, ks = self.done_album("a", 1, "short", listed=40, on_disk=1)
        _, ko = self.done_album("a", 2, "ok", listed=5, on_disk=5)
        bf, skip = self.bf(), set()
        results = {bf.audit_step(skip), bf.audit_step(skip)}
        self.assertEqual(results, {"short", "ok"})
        self.assertIsNone(bf.audit_step(skip))
        self.assertEqual(self.db.state_of(ks), "short")
        self.assertEqual(self.db.state_of(ko), "done")
        self.assertEqual(self.db.db.execute("SELECT expected FROM albums WHERE key=?", (ko,)).fetchone()[0], 5)
        # the audit asks at most every 1.5 s
        self.assertTrue(all(mi == 1.5 for _, mi in self.api_calls))

    def test_short_album_found_by_the_audit_is_filled_in(self):
        url, key = self.done_album("coolicio", 3, "special", listed=40, on_disk=1)
        bf = self.bf()
        bf.audit_step(set())
        self.assertEqual(self.db.next_short()[0], key)
        self.s.process_album(url)
        self.assertEqual(self.db.state_of(key), "done")
        self.assertEqual(len(list((self.s.download_dir / "coolicio/special").iterdir())), 40)

    def test_audit_keeps_files_when_the_site_no_longer_lists_photos(self):
        url, key = self.done_album("a", 4, "gone", listed=3, on_disk=3)
        self.api["4"] = (404, None)
        self.assertEqual(self.bf().audit_step(set()), "reason")
        self.assertEqual(self.db.state_of(key), "done")
        self.assertIn("removed", self.db.db.execute("SELECT reason FROM albums WHERE key=?", (key,)).fetchone()[0])

    def test_audit_backs_off_when_the_site_refuses(self):
        self.done_album("a", 5, "x", listed=3, on_disk=3)
        self.api["5"] = None                                  # retries exhausted (429/5xx)
        self.assertEqual(self.bf().audit_step(set()), "transient")
        self.assertEqual(self.db.unchecked_count(), 1)        # nothing was changed

    def test_audit_never_touches_images(self):
        url, key = self.done_album("a", 6, "keep", listed=3, on_disk=2)
        before = sorted(p.name for p in (self.s.download_dir / "a/keep").iterdir())
        self.bf().audit_step(set())
        self.assertEqual(sorted(p.name for p in (self.s.download_dir / "a/keep").iterdir()), before)


if __name__ == "__main__":
    unittest.main()
