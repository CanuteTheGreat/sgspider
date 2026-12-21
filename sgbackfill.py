"""
Full-archive (backfill) mode for sgspider.

    python3 sgspider.py --backfill-size      walk the whole album index (no image downloads), sample sizes, print an estimate
    python3 sgspider.py --backfill           walk the index if needed, then download every album, newest first
    python3 sgspider.py --backfill-status    print the progress counters

State lives in a sqlite database (.sgspider.backfill.db next to the script) so a restart skips every
album that is already done and resumes the index walk where it stopped.

Exit codes of --backfill: 0 = every album done, 4 = auth failure (stopped, needs a human),
5 = disk quota reached (stopped at ~95 %, nothing deleted), 6 = site keeps failing (the supervisor retries later).
"""

import configparser
import json
import os
import random
import re
import smtplib
import sqlite3
import statistics
import sys
import time
from email.mime.text import MIMEText
from pathlib import Path

EXIT_DONE, EXIT_AUTH, EXIT_QUOTA, EXIT_TRANSIENT = 0, 4, 5, 6

DEFAULTS = {
    "album_pause_min": 2.0,      # polite pause between opened albums (seconds, uniform random)
    "album_pause_max": 6.0,
    "index_page_pause": 0.5,     # pause between feed index pages
    "max_album_attempts": 3,     # an album that fails this many times is parked as 'failed'
    "stop_fraction": 0.95,       # stop when the download filesystem is this full
    "fail_streak_cooldown": 5,   # consecutive failed albums before a cool-down
    "cooldown_seconds": 600,
    "max_cooldowns": 3,          # consecutive cool-downs before exiting with EXIT_TRANSIENT
    "sample_albums": 30,         # albums sampled by --backfill-size
    "sample_heads": 8,           # images HEAD-ed per sampled album
    "notify_to": "",
    "notify_from": "",
}


def log(msg):
    print(f"[backfill {time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


class BackfillDB:
    def __init__(self, path):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, timeout=60)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS albums(
                key TEXT PRIMARY KEY, album_id INTEGER NOT NULL, url TEXT NOT NULL, feed TEXT,
                state TEXT NOT NULL DEFAULT 'pending',   -- pending | done | empty | failed
                attempts INTEGER NOT NULL DEFAULT 0, images INTEGER, bytes INTEGER, files TEXT,
                error TEXT, updated INTEGER);
            CREATE INDEX IF NOT EXISTS albums_todo ON albums(state, attempts, album_id);
            CREATE TABLE IF NOT EXISTS feeds(feed TEXT PRIMARY KEY, next_offset INTEGER NOT NULL DEFAULT 0,
                done INTEGER NOT NULL DEFAULT 0, listed INTEGER NOT NULL DEFAULT 0, updated INTEGER);
            CREATE TABLE IF NOT EXISTS samples(key TEXT PRIMARY KEY, images INTEGER, bytes_est INTEGER, updated INTEGER);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        """)
        self.db.commit()

    # -- index
    def feed_state(self, feed):
        row = self.db.execute("SELECT next_offset, done FROM feeds WHERE feed=?", (feed,)).fetchone()
        return row or (0, 0)

    def add_feed_page(self, feed, entries, next_offset, done):
        """entries: [(key, album_id, url)]. One transaction, so offset and albums never disagree."""
        with self.db:
            for key, aid, url in entries:
                self.db.execute("INSERT OR IGNORE INTO albums(key, album_id, url, feed, updated) VALUES(?,?,?,?,?)",
                                (key, aid, url, feed, int(time.time())))
            self.db.execute("INSERT INTO feeds(feed, next_offset, done, listed, updated) VALUES(?,?,?,?,?) "
                            "ON CONFLICT(feed) DO UPDATE SET next_offset=excluded.next_offset, done=excluded.done, "
                            "listed=(SELECT COUNT(*) FROM albums WHERE feed=?), updated=excluded.updated",
                            (feed, next_offset, int(done), len(entries), int(time.time()), feed))

    # -- work queue
    def next_album(self, max_attempts):
        return self.db.execute(
            "SELECT key, url, attempts FROM albums WHERE state='pending' AND attempts<? "
            "ORDER BY attempts ASC, album_id DESC LIMIT 1", (max_attempts,)).fetchone()

    def state_of(self, key):
        row = self.db.execute("SELECT state FROM albums WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def is_done(self, key):
        return self.state_of(key) == "done"

    def files_of(self, key):
        row = self.db.execute("SELECT files FROM albums WHERE key=? AND state='done'", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def mark_done(self, key, url, filenames, nbytes):
        with self.db:
            self.db.execute(
                "INSERT INTO albums(key, album_id, url, state, images, bytes, files, updated) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET state='done', images=excluded.images, bytes=excluded.bytes, "
                "files=excluded.files, error=NULL, updated=excluded.updated",
                (key, album_id_of(key), url, "done", len(filenames), nbytes, json.dumps(sorted(filenames)), int(time.time())))

    def mark_empty(self, key, reason):
        with self.db:
            self.db.execute("UPDATE albums SET state='empty', error=?, updated=? WHERE key=?",
                            (reason[:200], int(time.time()), key))

    def mark_attempt(self, key, error, max_attempts):
        with self.db:
            self.db.execute("UPDATE albums SET attempts=attempts+1, error=?, updated=?, "
                            "state=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END WHERE key=?",
                            (error[:200], int(time.time()), max_attempts, key))

    def set_meta(self, k, v):
        with self.db:
            self.db.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

    def get_meta(self, k, default=None):
        row = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else default

    def counts(self):
        out = {r[0]: (r[1], r[2] or 0, r[3] or 0) for r in self.db.execute(
            "SELECT state, COUNT(*), SUM(images), SUM(bytes) FROM albums GROUP BY state")}
        return out

    def total_albums(self):
        return self.db.execute("SELECT COUNT(*) FROM albums").fetchone()[0]


def album_id_of(key):
    m = re.search(r"/album/(\d+)", key)
    return int(m.group(1)) if m else 0


def verify_album_files(album_dir: Path, filenames, min_bytes=1000):
    """Check every file of an album on disk. Returns (ok, total_bytes, problem)."""
    from sgspider import looks_like_image
    total = 0
    for name in filenames:
        p = album_dir / name
        try:
            size = p.stat().st_size
            if size < min_bytes:
                return False, total, f"{name}: only {size} bytes"
            with open(p, "rb") as fh:
                if not looks_like_image(fh.read(16)):
                    return False, total, f"{name}: not an image"
            total += size
        except OSError as e:
            return False, total, f"{name}: {e}"
    return True, total, None


class Backfill:
    def __init__(self, spider):
        self.s = spider
        self.cfg = dict(DEFAULTS)
        self.base_dir = Path(__file__).parent.resolve()
        self.db = spider.open_backfill_db()
        self.marker_dir = self.base_dir
        self.consecutive_cooldowns = 0
        self.limit = None  # --limit N: stop after N albums were processed this run (first verified batch)

    # ---------------------------------------------------------------- config / notifications
    def load_config(self):
        cp = self.s.credentials
        if cp is not None and cp.has_section("backfill"):
            for k, default in DEFAULTS.items():
                if k in cp["backfill"]:
                    raw = cp["backfill"][k].strip()
                    self.cfg[k] = type(default)(raw) if not isinstance(default, str) else raw
        self.cfg["notify_from"] = self.cfg["notify_from"] or os.environ.get("SGSPIDER_NOTIFY_FROM", "")
        self.cfg["notify_to"] = self.cfg["notify_to"] or os.environ.get("SGSPIDER_NOTIFY_TO", "")

    def notify(self, tag, subject, body):
        """One email per event type (marker file); the marker is removed when the condition is cleared."""
        marker = self.marker_dir / f".sgspider.backfill.{tag}"
        marker.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {subject}\n{body}\n")
        log(f"EVENT {tag}: {subject} -- {body}")
        if not (self.cfg["notify_to"] and self.cfg["notify_from"]):
            log("(no notify_to/notify_from configured: not emailing)")
            return
        if self.db.get_meta(f"notified_{tag}") == marker.read_text().split("\n", 1)[0][:10]:
            return  # at most one email per event type per day
        try:
            msg = MIMEText(body + "\n\nsgspider backfill on hacktheplanet (HOGSMEADE).")
            msg["Subject"], msg["From"], msg["To"] = f"[sgspider backfill] {subject}", self.cfg["notify_from"], self.cfg["notify_to"]
            with smtplib.SMTP("localhost", timeout=30) as srv:
                srv.sendmail(self.cfg["notify_from"], [self.cfg["notify_to"]], msg.as_string())
            self.db.set_meta(f"notified_{tag}", time.strftime("%Y-%m-%d"))
        except Exception as e:  # never let a mail problem kill the run
            log(f"notification failed: {e}")

    # ---------------------------------------------------------------- disk
    def disk_fraction(self):
        st = os.statvfs(self.s.download_dir if self.s.download_dir.exists() else self.base_dir)
        total = st.f_blocks * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        return used / total if total else 0.0, used, total

    # ---------------------------------------------------------------- index walk
    def walk_index(self, force=False):
        """Page through each feed's all-time listing (/photos/<feed>/?partial=true&offset=N), resumably."""
        s = self.s
        for feed in s.feeds:
            offset, done = self.db.feed_state(feed)
            if done and not force:
                log(f"index {feed}: already complete")
                continue
            log(f"index {feed}: resuming at offset {offset}")
            pages = 0
            while True:
                url = f"{s.base_url}/photos/{feed}/?partial=true&offset={offset}"

                def fetch(u=url):
                    resp = s.page.request.get(u, timeout=s.page_load_timeout)
                    if resp.status == 429 or resp.status >= 500:
                        from sgspider import RetryableError, parse_retry_after
                        raise RetryableError(f"HTTP {resp.status} on feed page", parse_retry_after(resp.headers.get("retry-after")))
                    if resp.status in (401, 403) or "/login" in resp.url:
                        from sgspider import PermanentError
                        raise PermanentError(f"HTTP {resp.status} (auth?) on feed page")
                    if resp.status != 200:
                        from sgspider import PermanentError
                        raise PermanentError(f"HTTP {resp.status} on feed page")
                    return resp.text()

                html = s.retry_operation(fetch, f"{feed} index at offset {offset}", max_retries=6)
                if html is None:
                    raise IndexWalkError(f"{feed}: index page at offset {offset} failed")
                urls, last = s.parse_feed_page(html)
                entries = [(s.album_key(u), album_id_of(u), u) for u in urls]
                nxt = offset + len(urls)
                finished = bool(last) or not urls
                self.db.add_feed_page(feed, entries, nxt, finished)
                pages += 1
                if pages % 25 == 0:
                    log(f"index {feed}: offset {nxt}, {self.db.total_albums()} albums known")
                if finished:
                    log(f"index {feed}: complete at offset {nxt}")
                    break
                offset = nxt
                s.sleep(self.cfg["index_page_pause"], "index page pause")

    # ---------------------------------------------------------------- sizing
    def head_size(self, img_url):
        sess = self.s.http_session()
        r = sess.head(img_url, timeout=25, allow_redirects=True)
        if r.status_code in (405, 403):
            r = sess.get(img_url, stream=True, timeout=25)
            r.close()
        return int(r.headers.get("Content-Length") or 0) if r.status_code == 200 else 0

    def run_size(self):
        """Index the whole archive and sample ~N albums spread over it (no image downloads)."""
        s = self.s
        self.walk_index()
        rows = self.db.db.execute("SELECT key, url, feed FROM albums ORDER BY album_id DESC").fetchall()
        total = len(rows)
        per_feed = dict(self.db.db.execute("SELECT feed, COUNT(*) FROM albums GROUP BY feed").fetchall())
        n = min(self.cfg["sample_albums"], total)
        picks = [rows[int(i * total / n)] for i in range(n)] if n else []
        imgs, avg_sizes = [], []
        for key, url, feed in picks:
            cached = self.db.db.execute("SELECT images, bytes_est FROM samples WHERE key=?", (key,)).fetchone()
            if cached:
                imgs.append(cached[0]); avg_sizes.append(cached[1] / max(cached[0], 1)); continue
            urls = s.extract_image_urls(url)
            if not urls:
                continue
            step = max(1, len(urls) // self.cfg["sample_heads"])
            sizes = [x for x in (self.head_size(u) for u in urls[::step][: self.cfg["sample_heads"]]) if x]
            if not sizes:
                continue
            mean = statistics.mean(sizes)
            with self.db.db:
                self.db.db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?)", (key, len(urls), int(mean * len(urls)), int(time.time())))
            imgs.append(len(urls)); avg_sizes.append(mean)
            log(f"sample {key}: {len(urls)} images, ~{mean/1e6:.2f} MB each")
            s.sleep(random.uniform(1, 3), "sample pause")
        if not imgs:
            raise IndexWalkError("no usable samples")
        mean_imgs, mean_size = statistics.mean(imgs), statistics.mean(avg_sizes)
        est_images = int(mean_imgs * total)
        est_bytes = int(est_images * mean_size)
        report = {
            "albums_total": total, "albums_per_feed": per_feed, "sampled_albums": len(imgs),
            "images_per_album_mean": round(mean_imgs, 1), "images_per_album_min_max": [min(imgs), max(imgs)],
            "image_mb_mean": round(mean_size / 1e6, 2), "est_images": est_images,
            "est_total_gb": round(est_bytes / 1e9, 1), "est_total_tib": round(est_bytes / 2**40, 2),
        }
        self.db.set_meta("size_report", json.dumps(report))
        print(json.dumps(report, indent=1))
        return EXIT_DONE

    # ---------------------------------------------------------------- download
    def run(self):
        s = self.s
        c = self.cfg
        self.walk_index()
        # an album the daily run completed (json index) still counts; everything else is the queue
        fail_streak = 0
        processed = 0
        opened_since_restart = 0
        cleared = (self.marker_dir / ".sgspider.backfill.auth_failure")
        if cleared.exists():
            cleared.unlink()
        while True:
            frac, used, total = self.disk_fraction()
            if frac >= c["stop_fraction"]:
                self.notify("quota", f"stopped at {frac*100:.1f}% of the disk quota",
                            f"Backfill stopped: {used/2**30:.0f} GiB of {total/2**30:.0f} GiB used ({frac*100:.1f}%). "
                            f"Nothing was deleted. {self.progress_line()}")
                return EXIT_QUOTA
            if self.limit is not None and processed >= self.limit:
                log(f"--limit {self.limit} reached")
                return EXIT_DONE
            row = self.db.next_album(c["max_album_attempts"])
            if row is None:
                self.notify("complete", "backfill complete", self.progress_line())
                return EXIT_DONE
            key, url, attempts = row
            log(f"album {key} (attempt {attempts + 1}) | {self.progress_line()}")
            s.current_key, s.current_url = key, url
            processed += 1
            try:
                count, auth_failure, opened = s.process_album(url)
            except Exception as e:
                log(f"error on {key}: {e}")
                count, auth_failure, opened = 0, False, True

            state = self.db.state_of(key)
            if state == "done":
                fail_streak = 0
                self.consecutive_cooldowns = 0
            elif auth_failure:
                log("auth failure (placeholder images); re-logging in")
                if not s.login():
                    return self.auth_stop("login failed after placeholder images")
                self.db.mark_attempt(key, "placeholder images", c["max_album_attempts"])
                # a second placeholder run right after a fresh login is a real auth problem
                count2, auth2, _ = s.process_album(url)
                if auth2:
                    return self.auth_stop("still receiving placeholder images after re-login")
                fail_streak = 0
            elif not opened:
                self.db.mark_empty(key, "unavailable on the site")
            else:
                self.db.mark_attempt(key, getattr(s, "last_album_error", None) or "no images / download failure", c["max_album_attempts"])
                fail_streak += 1

            if fail_streak >= c["fail_streak_cooldown"]:
                log(f"{fail_streak} albums failed in a row: checking the session, then cooling down")
                if not s.login():
                    return self.auth_stop("login failed while albums were failing")
                self.consecutive_cooldowns += 1
                if self.consecutive_cooldowns > c["max_cooldowns"]:
                    log("site keeps failing; exiting so the supervisor retries later")
                    return EXIT_TRANSIENT
                s.sleep(c["cooldown_seconds"] * self.consecutive_cooldowns, "cool-down")
                fail_streak = 0
                continue

            if opened:
                opened_since_restart += 1
                if s.browser_restart_interval > 0 and opened_since_restart >= s.browser_restart_interval:
                    opened_since_restart = 0
                    if not s.restart_browser() and not s.login():
                        return self.auth_stop("could not recover the browser session")
                s.sleep(random.uniform(c["album_pause_min"], c["album_pause_max"]), "album pause")

    def auth_stop(self, why):
        self.notify("auth_failure", "AUTH FAILURE - backfill stopped",
                    f"{why}. The SuicideGirls login no longer works (expired password / account problem?). "
                    "Fix sgspider.ini on the hacktheplanet guest, then delete "
                    "/home/canutethegreat/sgspider/.sgspider.backfill.auth_failure; the supervisor resumes by itself.")
        return EXIT_AUTH

    def progress_line(self):
        c = self.db.counts()
        g = lambda st: c.get(st, (0, 0, 0))
        done_n, done_img, done_b = g("done")
        return (f"done {done_n}/{self.db.total_albums()} albums, {done_img} images, {done_b/2**30:.1f} GiB; "
                f"pending {g('pending')[0]}, empty {g('empty')[0]}, failed {g('failed')[0]}")


class IndexWalkError(Exception):
    pass
