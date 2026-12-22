"""Feed collection regressions (2026-11-27).

The scraper read only /photos/sg/recent/30/, which lists "SG Set" albums only; the
daily "Photoset of the Day" is in /photos/girls/recent/<period>/ and was never seen,
so a new album every day was silently skipped. These tests pin:
  - which links count as albums (share links, other hosts, hopeful /members/ albums),
  - parsing of the site's feed markup (real structure, trimmed),
  - complete paging of every configured feed through ?partial=true&offset=N,
  - the browser "Load more" fallback,
  - the silent-rot health guard.
Everything runs against a local fixture server; nothing talks to the real site.
"""

import configparser
import http.server
import re
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playwright.sync_api import sync_playwright  # noqa: E402

import sgspider  # noqa: E402


def article(path, set_type="Photoset of the Day", last="False"):
    """One feed tile, trimmed from the real markup (share links included)."""
    return f"""
<article id="" class="content-box type-album single-album" data-url="" data-number="4"
         data-last-page="{last}" data-page-count="24">
 <header post_id="1" posttype="album" class="header clearfix">
  <div class="top-bar"><h2 class="title"><a href="/girls/x/">x</a></h2>
   <div class="sub-title"><span class="set-type">{set_type}</span>
    <span class="photographer"> by <a href="https://www.suicidegirls.com/members/p/photography/">p</a></span></div></div>
  <div id="share_1" class="admin-bar share-links share-menu"><ul>
   <li><a class="facebook-share" href="http://www.suicidegirls.com{path}">Facebook</a></li>
   <li><a class="twitter-share" href="http://twitter.com/share?url=http://www.suicidegirls.com{path}">Tweet</a></li>
   <li><a class="email-share" href="mailto:?&amp;body=http://www.suicidegirls.com{path}">Email</a></li>
  </ul></div>
 </header>
 <section class="image-section"><a href="{path}"><figure></figure></a></section>
</article>"""


# feed name -> album paths, newest first
FEEDS = {
    "sg": [f"/girls/sg{n}/album/{1000 + n}/set-{n}/" for n in range(30)],          # > one page (24)
    "girls": ["/girls/jayde/album/3315789/thankful/",
              "/girls/pink/album/6098097//",                                       # empty slug, as on the site
              "/girls/moon/album/2480614/moonlight/"],
    "hopefuls": ["/members/hope/album/6089987/the-fall/"],
}
PAGE = 24
STATE = {"hits": [], "ignore_offset": False, "partial_broken": False}


def feed_page(feed, offset, partial):
    items = FEEDS[feed]
    if STATE["ignore_offset"]:
        offset = 0
    chunk = items[offset:offset + PAGE]
    end = offset + PAGE >= len(items)
    body = "".join(article(p, last="True" if (end and i == len(chunk) - 1) else "False")
                   for i, p in enumerate(chunk))
    if partial:
        return body
    more = "" if end else '<a id="load-more" data-load-more-method="offset">Load more</a>'
    script = """<script>
      var off = %d;
      var lm = document.getElementById('load-more');
      if (lm) lm.addEventListener('click', function () {
        fetch(location.pathname + '?partial=true&offset=' + off).then(r => r.text()).then(function (t) {
          var d = document.createElement('div'); d.innerHTML = t; document.getElementById('feed').appendChild(d);
          off += d.querySelectorAll('article').length;
          if (t.indexOf('data-last-page="True"') >= 0 || !t.trim()) lm.remove();
        });
      });
    </script>""" % len(chunk)
    return (f'<!doctype html><html><body><nav><a href="/photos/sg/recent/7/">7</a>'
            f'<a href="https://other.example.com/girls/a/album/1/b/">x</a></nav>'
            f'<div id="feed">{body}</div>{more}{script}</body></html>')


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        q = parse_qs(u.query)
        STATE["hits"].append(self.path)
        m = re.match(r"^/photos/([^/]+)/recent/([^/]+)/$", u.path)
        if m and m.group(1) in FEEDS:
            partial = q.get("partial") == ["true"]
            if partial and STATE["partial_broken"]:
                return self._send(200, b"")
            offset = int(q.get("offset", ["0"])[0])
            return self._send(200, feed_page(m.group(1), offset, partial).encode())
        return self._send(404, b"nope")

    def _send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def make_spider(base=None):
    s = sgspider.SGSpider()
    if base:
        s.base_url = base
    s.max_retries = 1
    s.retry_base_delay = 0.01
    s.feed_wait_timeout = 1500
    return s


class AlbumLinkTests(unittest.TestCase):
    """Pure parsing, no browser."""

    def setUp(self):
        self.s = make_spider()

    def test_album_links_accepted_and_canonicalised(self):
        n = self.s.normalize_album_url
        want = "https://www.suicidegirls.com/girls/jayde/album/3315789/thankful/"
        self.assertEqual(n("/girls/jayde/album/3315789/thankful/"), want)
        self.assertEqual(n("http://www.suicidegirls.com/girls/jayde/album/3315789/thankful/"), want)
        self.assertEqual(n("https://www.suicidegirls.com/girls/jayde/album/3315789/thankful"), want)
        self.assertEqual(n("/girls/jayde/album/3315789/thankful/?ref=feed#top"), want)
        self.assertEqual(n("/girls/pink/album/6098097//"), "https://www.suicidegirls.com/girls/pink/album/6098097//")
        self.assertEqual(n("/members/hope/album/6089987/the-fall/"),
                         "https://www.suicidegirls.com/members/hope/album/6089987/the-fall/")

    def test_non_album_links_rejected(self):
        n = self.s.normalize_album_url
        for href in ["http://twitter.com/share?url=http://www.suicidegirls.com/girls/a/album/1/b/",
                     "mailto:?&body=http://www.suicidegirls.com/girls/a/album/1/b/",
                     "https://other.example.com/girls/a/album/1/b/",
                     "/girls/jayde/", "/photos/sg/recent/30/", "/girls/a/album/notanumber/b/",
                     "/girls/a/album/1/b/photo/2/", "javascript:void(0)", "", None]:
            self.assertIsNone(n(href), href)

    def test_parse_feed_page_real_markup(self):
        html = "".join(article(p) for p in FEEDS["girls"])
        html = html.replace('data-last-page="False"', 'data-last-page="True"', 1)  # flag on any tile
        urls, last = self.s.parse_feed_page(html)
        self.assertEqual(urls, ["https://www.suicidegirls.com" + p for p in FEEDS["girls"]])
        self.assertTrue(last)
        self.assertEqual(self.s.parse_feed_page(article(FEEDS["sg"][0]))[1], False)
        self.assertEqual(self.s.parse_feed_page("<p>nothing</p>"), ([], None))

    def test_empty_slug_uses_album_id_not_model_folder(self):
        p = self.s.parse_album_url
        self.assertEqual(p("https://www.suicidegirls.com/girls/pink/album/6098097//"), ("pink", "6098097"))
        self.assertEqual(p("https://www.suicidegirls.com/girls/jayde/album/3315789/thankful/"), ("jayde", "thankful"))
        self.assertEqual(p("https://www.suicidegirls.com/members/hope/album/6089987/the-fall/"), ("hope", "the-fall"))

    def test_defaults_read_the_photoset_of_the_day_feed(self):
        self.assertIn("sg", self.s.feeds)
        self.assertIn("girls", self.s.feeds, "the daily Photoset of the Day lives in the 'girls' feed")
        self.s.recent_period = "all"
        self.assertEqual(self.s.feed_url("girls"), "https://www.suicidegirls.com/photos/girls/recent/all/")

    def test_config_and_env_overrides(self):
        d = Path(tempfile.mkdtemp(prefix="sgspider-cfg-"))
        try:
            (d / "sgspider.ini").write_text("[main]\nusername = u\n\n[settings]\nfeeds = sg, girls, hopefuls\n"
                                            "recent_period = 30\nguard_zero_new_runs = 4\n")
            import os
            cwd = os.getcwd()
            os.chdir(d)
            old = os.environ.get("SGSPIDER_RECENT_PERIOD")
            os.environ["SGSPIDER_RECENT_PERIOD"] = "all"
            try:
                s = make_spider()
                s.load_credentials()
            finally:
                os.chdir(cwd)
                if old is None:
                    os.environ.pop("SGSPIDER_RECENT_PERIOD", None)
                else:
                    os.environ["SGSPIDER_RECENT_PERIOD"] = old
            self.assertEqual(s.feeds, ["sg", "girls", "hopefuls"])
            self.assertEqual(s.recent_period, "all")
            self.assertEqual(s.guard_zero_new_runs, 4)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class HealthGuardTests(unittest.TestCase):
    def setUp(self):
        self.s = make_spider()
        self.s.feeds = ["sg", "girls"]

    def run_once(self, prev, feeds, new, failed=0, completed=True, now=1_800_000_000):
        return self.s.evaluate_health(prev, feeds, new, failed, completed, now=now)

    def test_healthy_run(self):
        r = self.run_once({}, {"sg": 42, "girls": 31}, ["/girls/a/album/1/b"])
        self.assertTrue(r["ok"], r["warnings"])
        self.assertEqual(r["zero_new_streak"], 0)

    def test_empty_feed_is_flagged(self):
        r = self.run_once({}, {"sg": 42, "girls": 0}, ["/girls/a/album/1/b"])
        self.assertFalse(r["ok"])
        self.assertTrue(any("'girls'" in w for w in r["warnings"]), r["warnings"])

    def test_feed_missing_from_stats_is_flagged(self):
        r = self.run_once({}, {"sg": 42}, ["x"])
        self.assertFalse(r["ok"])

    def test_sharp_drop_against_history_is_flagged(self):
        prev = {}
        for day in range(5):
            prev = self.run_once(prev, {"sg": 42, "girls": 31}, ["x%d" % day], now=1_800_000_000 + day * 86400)
        r = self.run_once(prev, {"sg": 40, "girls": 9}, ["y"], now=1_800_000_000 + 6 * 86400)
        self.assertFalse(r["ok"])
        self.assertTrue(any("girls" in w and "~31" in w for w in r["warnings"]), r["warnings"])
        # a different period (one-off backfill) is not compared against the daily runs
        self.s.recent_period = "7"
        self.assertTrue(self.run_once(prev, {"sg": 7, "girls": 7}, ["z"])["ok"])

    def test_consecutive_runs_without_new_albums(self):
        r1 = self.run_once({}, {"sg": 42, "girls": 31}, [], now=1_800_000_000)
        self.assertTrue(r1["ok"], "one quiet day is normal")
        r2 = self.run_once(r1, {"sg": 42, "girls": 31}, [], now=1_800_086_400)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["zero_new_streak"], 2)
        self.assertTrue(any("no new albums in 2 runs" in w for w in r2["warnings"]), r2["warnings"])
        r3 = self.run_once(r2, {"sg": 42, "girls": 31}, ["new"], now=1_800_172_800)
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["zero_new_streak"], 0)

    def test_failures_and_early_stop_are_flagged(self):
        self.assertFalse(self.run_once({}, {"sg": 1, "girls": 1}, ["x"], failed=2)["ok"])
        self.assertFalse(self.run_once({}, {"sg": 1, "girls": 1}, ["x"], completed=False)["ok"])
        self.s.feed_errors.append("girls: paging returned no new albums at offset 24")
        self.assertIn("girls: paging returned no new albums at offset 24",
                      self.run_once({}, {"sg": 1, "girls": 1}, ["x"])["warnings"])

    def test_history_is_bounded(self):
        prev = {}
        for day in range(70):
            prev = self.run_once(prev, {"sg": 1, "girls": 1}, ["x"], now=1_800_000_000 + day * 86400)
        self.assertEqual(len(prev["history"]), 60)


class FeedCollectionTests(unittest.TestCase):
    """Real headless browser against the fixture feeds."""

    @classmethod
    def setUpClass(cls):
        cls.server = _Server(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.pw = sync_playwright().start()

    @classmethod
    def tearDownClass(cls):
        cls.pw.stop()
        cls.server.shutdown()

    def setUp(self):
        STATE.update(hits=[], ignore_offset=False, partial_broken=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="sgspider-feed-"))
        s = make_spider(self.base)
        s.download_dir = self.tmp / "dl"
        s.album_index_file = self.tmp / "albums.json"
        s.backfill_db_file = self.tmp / "backfill.db"  # never the live index
        s.load_album_index()
        s.state_file = self.tmp / "state.json"
        s.health_file = self.tmp / "health.json"
        creds = configparser.ConfigParser(interpolation=None)
        creds.read_dict({"main": {"username": "tester", "password": "x"}})
        s.credentials = creds
        s.start_browser(self.pw)
        self.s = s

    def tearDown(self):
        self.s.stop_browser()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def expected(self, *feeds):
        out = []
        for f in feeds:
            out += [self.base + p for p in FEEDS[f]]
        return out

    def test_every_page_of_every_feed_is_collected(self):
        albums = self.s.collect_album_urls()
        self.assertEqual(albums, self.expected("sg", "girls"))
        self.assertEqual(self.s.feed_stats, {"sg": 30, "girls": 3})
        self.assertIn(self.base + "/girls/jayde/album/3315789/thankful/", albums)
        sg_pages = [h for h in STATE["hits"] if h.startswith("/photos/sg/recent/30/?partial=true")]
        self.assertEqual(sg_pages, ["/photos/sg/recent/30/?partial=true&offset=0",
                                    "/photos/sg/recent/30/?partial=true&offset=24"])
        self.assertEqual(self.s.feed_errors, [])

    def test_hopefuls_feed_when_configured(self):
        self.s.feeds = ["girls", "hopefuls"]
        self.assertEqual(self.s.collect_album_urls(), self.expected("girls", "hopefuls"))

    def test_offset_ignored_stops_and_is_reported(self):
        STATE["ignore_offset"] = True
        self.s.feeds = ["sg"]
        albums = self.s.collect_album_urls()
        self.assertEqual(len(albums), PAGE)
        self.assertTrue(any("no new albums" in e for e in self.s.feed_errors), self.s.feed_errors)

    def test_browser_fallback_clicks_load_more_to_the_end(self):
        self.s.feeds = ["sg"]
        self.s.feed_use_partial = False
        albums = self.s.collect_album_urls()
        self.assertEqual(albums, self.expected("sg"))
        self.assertFalse(any("partial=true&offset=0" in h for h in STATE["hits"]))

    def test_empty_paging_endpoint_falls_back_and_is_reported(self):
        STATE["partial_broken"] = True
        self.s.feeds = ["girls"]
        albums = self.s.collect_album_urls()
        self.assertEqual(albums, self.expected("girls"))  # first page is a single page here
        self.assertTrue(any("fallback" in e for e in self.s.feed_errors), self.s.feed_errors)


if __name__ == "__main__":
    unittest.main()
