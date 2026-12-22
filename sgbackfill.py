"""
Full-archive (backfill) mode for sgspider.

    python3 sgspider.py --backfill-size      walk the whole album index (no image downloads), sample sizes, print an estimate
    python3 sgspider.py --backfill           walk the index if needed, then download every album, newest first
    python3 sgspider.py --backfill-status    print the progress counters

State lives in a sqlite database (.sgspider.backfill.db next to the script) so a restart skips every
album that is already done and resumes the index walk where it stopped.

Completeness rules (2026-12-22): the site's own photo list (/api/get_album_info/ID/) is the truth. An album is
only 'done' when every photo on that list is on disk (count and file names match), or when the difference has an
explicit recorded reason (video entries, spacer pixels, photos the image server no longer has). Failed or short
albums go back into the queue and are retried later with growing gaps; after max_album_attempts they are parked
and retried in later rounds (first after a day, then weekly), never given up. Albums that were marked done by older
versions are audited against the site list once, at a gentle pace (see audit_step).

Exit codes of --backfill: 0 = every album done, 4 = auth failure (stopped, needs a human),
5 = disk quota reached (stopped at ~95 %, nothing deleted), 6 = site keeps failing (the supervisor retries later),
7 = nothing is due right now but albums are still waiting for a retry round (the supervisor tries again later).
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

EXIT_DONE, EXIT_AUTH, EXIT_QUOTA, EXIT_TRANSIENT, EXIT_WAIT = 0, 4, 5, 6, 7

DEFAULTS = {
    "album_pause_min": 2.0,      # polite pause between opened albums (seconds, uniform random)
    "album_pause_max": 6.0,
    "index_page_pause": 0.5,     # pause between feed index pages
    "max_album_attempts": 3,     # an album that fails this many times in a round is parked (retried in a later round)
    "retry_gap_1": 600,          # seconds before the 2nd attempt of a round
    "retry_gap_2": 3600,         # seconds before the 3rd attempt of a round
    "park_first_round": 86400,   # a parked album is retried after a day (first round) ...
    "park_later_rounds": 604800, # ... and then weekly
    "audit_min_interval": 1.5,   # audit: at most one site-list request per this many seconds (one session only)
    "audit_pause_max": 2.2,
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


ALBUM_PATH_RE = re.compile(r"^/(?:girls|members)/([^/]+)/album/(\d+)/([^/]*)/?$")

NEW_COLUMNS = {
    "expected": "INTEGER",                      # photos the site lists for the album when it was last verified
    "reason": "TEXT",                           # why the album is done with fewer files than the site lists
    "next_try": "INTEGER NOT NULL DEFAULT 0",   # not before (epoch seconds)
    "rounds": "INTEGER NOT NULL DEFAULT 0",     # how often the album was parked
    "model": "TEXT",
    "dir": "TEXT",                              # folder below the download dir: <model>/<album name>
    "checked": "INTEGER",                       # last time the album was verified against the site list
    "kind": "TEXT",                             # last problem: 'short' (files missing) or 'failed'
}


def album_parts(url):
    """(model, album id, folder name) of an album URL; the id is the folder name when the slug is empty."""
    path = url if url.startswith("/") else re.sub(r"^https?://[^/]+", "", url)
    m = ALBUM_PATH_RE.match(path.split("?")[0])
    if not m:
        return "unknown", album_id_of(url), "unknown"
    return m.group(1), int(m.group(2)), (m.group(3) or m.group(2))


def retry_gap(cfg, attempts_done):
    """Seconds to wait after the Nth failed attempt of a round (1-based)."""
    return cfg["retry_gap_1"] if attempts_done <= 1 else cfg["retry_gap_2"]


class BackfillDB:
    def __init__(self, path):
        self.path = str(path)
        self.db = sqlite3.connect(self.path, timeout=60)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS albums(
                key TEXT PRIMARY KEY, album_id INTEGER NOT NULL, url TEXT NOT NULL, feed TEXT,
                state TEXT NOT NULL DEFAULT 'pending',   -- pending | done | empty | short | failed (= parked)
                attempts INTEGER NOT NULL DEFAULT 0, images INTEGER, bytes INTEGER, files TEXT,
                error TEXT, updated INTEGER);
            CREATE TABLE IF NOT EXISTS feeds(feed TEXT PRIMARY KEY, next_offset INTEGER NOT NULL DEFAULT 0,
                done INTEGER NOT NULL DEFAULT 0, listed INTEGER NOT NULL DEFAULT 0, updated INTEGER);
            CREATE TABLE IF NOT EXISTS samples(key TEXT PRIMARY KEY, images INTEGER, bytes_est INTEGER, updated INTEGER);
            CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        """)
        self._migrate()
        self.db.commit()

    def _migrate(self):
        have = {r[1] for r in self.db.execute("PRAGMA table_info(albums)")}
        for col, typ in NEW_COLUMNS.items():
            if col not in have:
                self.db.execute(f"ALTER TABLE albums ADD COLUMN {col} {typ}")
        rows = self.db.execute("SELECT key, url, state FROM albums WHERE model IS NULL").fetchall()
        with self.db:
            for key, url, state in rows:
                model, _, name = album_parts(url)
                # albums done by older versions already live in <model>/<name>; claim_dir() keeps pending ones apart
                self.db.execute("UPDATE albums SET model=?, dir=CASE WHEN state='done' THEN ? ELSE dir END WHERE key=?",
                                (model, f"{model}/{name}", key))
        self.db.execute("DROP INDEX IF EXISTS albums_todo")
        self.db.execute("CREATE INDEX IF NOT EXISTS albums_queue ON albums(state, next_try, model, album_id)")
        self.db.execute("CREATE INDEX IF NOT EXISTS albums_dir ON albums(dir)")
        self.db.execute("CREATE INDEX IF NOT EXISTS albums_checked ON albums(state, checked)")

    # -- index
    def feed_state(self, feed):
        row = self.db.execute("SELECT next_offset, done FROM feeds WHERE feed=?", (feed,)).fetchone()
        return row or (0, 0)

    def add_feed_page(self, feed, entries, next_offset, done):
        """entries: [(key, album_id, url)]. One transaction, so offset and albums never disagree."""
        with self.db:
            for key, aid, url in entries:
                self.db.execute("INSERT OR IGNORE INTO albums(key, album_id, url, feed, model, updated) VALUES(?,?,?,?,?,?)",
                                (key, aid, url, feed, album_parts(url)[0], int(time.time())))
            self.db.execute("INSERT INTO feeds(feed, next_offset, done, listed, updated) VALUES(?,?,?,?,?) "
                            "ON CONFLICT(feed) DO UPDATE SET next_offset=excluded.next_offset, done=excluded.done, "
                            "listed=(SELECT COUNT(*) FROM albums WHERE feed=?), updated=excluded.updated",
                            (feed, next_offset, int(done), len(entries), int(time.time()), feed))

    def ensure_album(self, key, url, feed=None):
        """Make sure an album the daily run met has a row (so a failure of it enters the retry queue)."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO albums(key, album_id, url, feed, model, updated) VALUES(?,?,?,?,?,?)",
                            (key, album_id_of(key), url, feed, album_parts(url)[0], int(time.time())))

    # -- folders
    def claim_dir(self, key, url):
        """Folder (<model>/<name>) of an album. The first album to use a name keeps it; a second album with the same
        model and title gets '<name>-<album id>'. The choice is stored, so it never changes afterwards."""
        row = self.db.execute("SELECT dir FROM albums WHERE key=?", (key,)).fetchone()
        if row and row[0]:
            return row[0]
        self.ensure_album(key, url)
        model, aid, name = album_parts(url)
        cand = f"{model}/{name}"
        if self.db.execute("SELECT 1 FROM albums WHERE dir=? AND key!=? LIMIT 1", (cand, key)).fetchone():
            cand = f"{model}/{name}-{aid}"
        with self.db:
            self.db.execute("UPDATE albums SET dir=? WHERE key=?", (cand, key))
        return cand

    def set_dir(self, key, rel):
        with self.db:
            self.db.execute("UPDATE albums SET dir=? WHERE key=?", (rel, key))

    # -- work queue
    # Fresh albums go model by model (a model's albums are finished before the next model starts); the model with
    # the newest waiting album comes first, which keeps the newest-first priority. An album that failed or came up
    # short waits out its gap (next_try) and is then retried at the next model boundary, i.e. behind the fresh
    # work of the model being processed. Parked albums come back after a day, then weekly.
    def next_album(self, now=None, model=None):
        now = int(time.time() if now is None else now)
        if model:
            row = self.db.execute(
                "SELECT key, url, attempts FROM albums WHERE state IN ('pending','short','failed') AND next_try<=? "
                "AND model=? ORDER BY (state!='pending' OR attempts>0), album_id DESC LIMIT 1", (now, model)).fetchone()
            if row:
                return row
        row = self.db.execute(
            "SELECT key, url, attempts FROM albums WHERE (state IN ('short','failed') OR (state='pending' AND attempts>0)) "
            "AND next_try<=? ORDER BY next_try ASC, album_id DESC LIMIT 1", (now,)).fetchone()
        if row:
            return row
        return self.db.execute(
            "SELECT key, url, attempts FROM albums WHERE state='pending' AND next_try<=? "
            "ORDER BY album_id DESC LIMIT 1", (now,)).fetchone()

    def next_short(self, now=None):
        """An album the audit found short whose retry is due (repairs are done before the audit goes on)."""
        now = int(time.time() if now is None else now)
        return self.db.execute("SELECT key, url, attempts FROM albums WHERE state='short' AND next_try<=? "
                               "ORDER BY next_try, album_id DESC LIMIT 1", (now,)).fetchone()

    def waiting(self):
        """Albums that are not done and not empty (queued, retrying or parked)."""
        return self.db.execute("SELECT COUNT(*) FROM albums WHERE state IN ('pending','short','failed')").fetchone()[0]

    def next_due_time(self):
        row = self.db.execute("SELECT MIN(next_try) FROM albums WHERE state IN ('pending','short','failed')").fetchone()
        return row[0] if row else None

    def model_of(self, key):
        row = self.db.execute("SELECT model FROM albums WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def state_of(self, key):
        row = self.db.execute("SELECT state FROM albums WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def attempts_of(self, key):
        row = self.db.execute("SELECT attempts FROM albums WHERE key=?", (key,)).fetchone()
        return row[0] if row else 0

    def is_done(self, key):
        return self.state_of(key) == "done"

    def is_verified_done(self, key):
        """Done AND checked against the site's list (older records have no expected count)."""
        row = self.db.execute("SELECT 1 FROM albums WHERE key=? AND state='done' AND expected IS NOT NULL", (key,)).fetchone()
        return bool(row)

    def files_of(self, key):
        row = self.db.execute("SELECT files FROM albums WHERE key=? AND state='done'", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def dir_of(self, key):
        row = self.db.execute("SELECT dir FROM albums WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def mark_done(self, key, url, filenames, nbytes, expected=None, reason=None, rel_dir=None):
        model = album_parts(url)[0]
        now = int(time.time())
        with self.db:
            self.db.execute(
                "INSERT INTO albums(key, album_id, url, model, state, images, bytes, files, expected, reason, dir, checked, updated) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET state='done', images=excluded.images, bytes=excluded.bytes, "
                "files=excluded.files, error=NULL, kind=NULL, attempts=0, next_try=0, expected=excluded.expected, "
                "reason=excluded.reason, dir=COALESCE(excluded.dir, dir), checked=excluded.checked, updated=excluded.updated",
                (key, album_id_of(key), url, model, "done", len(filenames), nbytes, json.dumps(sorted(filenames)),
                 expected, reason, rel_dir, now, now))

    def mark_checked(self, key, expected, reason=None):
        """Audit: the album matches the site's list."""
        with self.db:
            self.db.execute("UPDATE albums SET checked=?, expected=?, reason=COALESCE(?, reason) WHERE key=?",
                            (int(time.time()), expected, reason, key))

    def mark_short(self, key, error):
        """Audit found files missing: back in the queue, due now."""
        with self.db:
            self.db.execute("UPDATE albums SET state='short', kind='short', attempts=0, next_try=0, checked=?, error=?, "
                            "updated=? WHERE key=?", (int(time.time()), error[:200], int(time.time()), key))

    def mark_empty(self, key, reason):
        with self.db:
            self.db.execute("UPDATE albums SET state='empty', error=?, updated=? WHERE key=?",
                            (reason[:200], int(time.time()), key))

    def mark_failure(self, key, error, cfg, kind="failed", now=None):
        """A failed or short attempt. Returns the new state: 'pending'/'short' (retry after a gap) or 'failed' (parked)."""
        now = int(time.time() if now is None else now)
        row = self.db.execute("SELECT attempts, rounds FROM albums WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        attempts, rounds = row[0] + 1, row[1]
        if attempts >= cfg["max_album_attempts"]:
            rounds += 1
            gap = cfg["park_first_round"] if rounds == 1 else cfg["park_later_rounds"]
            state, attempts = "failed", 0
        else:
            gap = retry_gap(cfg, attempts)
            state = "short" if kind == "short" else "pending"
        with self.db:
            self.db.execute("UPDATE albums SET attempts=?, rounds=?, state=?, kind=?, next_try=?, error=?, updated=? WHERE key=?",
                            (attempts, rounds, state, kind, now + gap, error[:200], now, key))
        return state

    # kept for older callers
    def mark_attempt(self, key, error, max_attempts):
        return self.mark_failure(key, error, dict(DEFAULTS, max_album_attempts=max_attempts))

    # -- audit
    def next_unchecked(self, skip=()):
        """A done album that was never compared with the site's list (newest first)."""
        q = "SELECT key, url FROM albums WHERE state='done' AND checked IS NULL "
        if skip:
            q += "AND key NOT IN (%s) " % ",".join("?" * len(skip))
        return self.db.execute(q + "ORDER BY album_id DESC LIMIT 1", tuple(skip)).fetchone()

    def unchecked_count(self):
        return self.db.execute("SELECT COUNT(*) FROM albums WHERE state='done' AND checked IS NULL").fetchone()[0]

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

    def queue_counts(self):
        """Numbers for the health file: how many albums are short, failed or parked, and the audit state."""
        q = lambda sql, *a: self.db.execute(sql, a).fetchone()[0]
        return {
            "done": q("SELECT COUNT(*) FROM albums WHERE state='done'"),
            "pending": q("SELECT COUNT(*) FROM albums WHERE state='pending' AND attempts=0"),
            "short": q("SELECT COUNT(*) FROM albums WHERE state IN ('short','failed') AND kind='short'"),
            "failed": q("SELECT COUNT(*) FROM albums WHERE state IN ('pending','short','failed') AND kind='failed' "
                        "AND (attempts>0 OR state='failed')"),
            "retrying": q("SELECT COUNT(*) FROM albums WHERE state IN ('pending','short') AND attempts>0"),
            "parked": q("SELECT COUNT(*) FROM albums WHERE state='failed'"),
            "done_with_reason": q("SELECT COUNT(*) FROM albums WHERE state='done' AND reason IS NOT NULL"),
            "empty": q("SELECT COUNT(*) FROM albums WHERE state='empty'"),
            "audit_unchecked": q("SELECT COUNT(*) FROM albums WHERE state='done' AND checked IS NULL"),
            "next_retry_at": self.next_retry_time(),
        }

    def next_retry_time(self):
        row = self.db.execute("SELECT MIN(next_try) FROM albums WHERE state IN ('short','failed') "
                              "OR (state='pending' AND attempts>0)").fetchone()
        return row[0] if row and row[0] else None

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
    def has_work(self):
        """True when a session is worth opening: index walk unfinished, a due album, or an audit left."""
        if any(not self.db.feed_state(f)[1] for f in self.s.feeds):
            return True
        return bool(self.db.next_album() or self.db.unchecked_count())

    def exit_when_idle(self):
        """Exit code when nothing is due: done only when nothing is waiting any more."""
        return EXIT_WAIT if (self.db.waiting() or self.db.unchecked_count()) else EXIT_DONE

    def write_queue_health(self):
        try:
            self.s.update_health_queue(self.db.queue_counts())
        except Exception as e:  # health is informational, never fatal
            log(f"could not update the health file: {e}")

    def record_failure(self, key, error, kind="failed"):
        state = self.db.mark_failure(key, error, self.cfg, kind)
        if state == "failed":
            log(f"parked {key} after {self.cfg['max_album_attempts']} attempts ({error}); retried in a later round")
        elif state:
            log(f"{key}: {kind} ({error}); back in the queue, retried later")
        return state

    def audit_step(self, skip):
        """Compare one done album with the site's photo list. Returns 'ok'|'short'|'reason'|'error'|'transient'."""
        row = self.db.next_unchecked(skip)
        if row is None:
            return None
        key, url = row
        s = self.s
        res = s.fetch_album_api(album_id_of(key), min_interval=self.cfg["audit_min_interval"])
        if res is None:
            return "transient"
        status, info = res
        if status == 404 or (status == 200 and not (info or {}).get("photos")):
            why = "the site no longer lists any photos for this album" if status == 200 else "the album was removed from the site"
            log(f"audit {key}: {why}; files kept")
            self.db.mark_checked(key, 0, why)
            return "reason"
        if status != 200 or not isinstance(info, dict):
            log(f"audit {key}: HTTP {status}, not checked now")
            skip.add(key)
            return "error"
        plan = s.plan_from_api(info, key)
        rel = self.db.dir_of(key) or self.db.claim_dir(key, url)
        have = s.list_album_dir(s.download_dir / rel)
        from sgspider import MIN_VALID_IMAGE_SIZE
        missing = [e for e in plan["entries"] if have.get(e["name"], 0) < MIN_VALID_IMAGE_SIZE]
        extra = f", {plan['no_url']} entries without an image" if plan["no_url"] else ""
        if missing:
            err = f"audit: {len(missing)} of {len(plan['entries'])} photos missing on disk (site lists {plan['total']}{extra})"
            self.db.mark_short(key, err)
            log(f"audit {key}: SHORT {err}")
            return "short"
        reason = None
        if plan["no_url"]:
            reason = f"{plan['no_url']} of {plan['total']} entries have no image file on the site"
        self.db.mark_checked(key, plan["total"], reason)
        return "reason" if reason else "ok"

    def run(self):
        s = self.s
        c = self.cfg
        self.walk_index()
        fail_streak = 0
        processed = 0
        opened_since_restart = 0
        audit_skip = set()
        audit_errors = 0
        audited_since_log = 0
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

            # 1. albums marked done by older versions are compared with the site's list first (gentle: one request
            #    per audit_min_interval, one session); an album found short is filled in right away
            from_queue = False
            row = self.db.next_short()
            if row is None:
                result = self.audit_step(audit_skip)
                if result == "transient":
                    audit_errors += 1
                    if audit_errors >= 3:
                        log("the site keeps refusing the audit requests; stopping, the supervisor retries later")
                        return EXIT_TRANSIENT
                    s.sleep(300 * audit_errors, "audit back-off")
                    continue
                if result == "error":
                    audit_errors += 1
                    if audit_errors >= 20:
                        log("too many audit requests were refused; stopping, the supervisor retries later")
                        return EXIT_TRANSIENT
                    continue
                if result is not None:
                    audit_errors = 0
                    audited_since_log += 1
                    if audited_since_log >= 100:
                        audited_since_log = 0
                        log(f"audit progress: {self.db.unchecked_count()} albums still to compare | {self.progress_line()}")
                        self.write_queue_health()
                    continue
                from_queue = True
                row = self.db.next_album(model=self.db.get_meta("current_model") or None)
            if row is None:
                self.write_queue_health()
                if self.db.waiting() or self.db.unchecked_count():
                    nxt = self.db.next_due_time()
                    log(f"nothing is due now; {self.db.waiting()} albums wait for a retry round, "
                        f"{self.db.unchecked_count()} still to compare"
                        + (f" (next retry at {time.strftime('%Y-%m-%d %H:%M', time.localtime(nxt))})" if nxt else ""))
                    return EXIT_WAIT
                self.notify("complete", "backfill complete", self.progress_line())
                return EXIT_DONE
            key, url, attempts = row
            if from_queue:
                self.db.set_meta("current_model", self.db.model_of(key) or "")
            log(f"album {key} (attempt {attempts + 1}) | {self.progress_line()}")
            s.current_key, s.current_url = key, url
            processed += 1
            try:
                count, auth_failure, opened = s.process_album(url)
            except Exception as e:
                log(f"error on {key}: {e}")
                count, auth_failure, opened = 0, False, True
                if self.db.state_of(key) != "done":
                    self.record_failure(key, str(e) or type(e).__name__)
                s.last_outcome = {"status": "failed", "recorded": True}

            outcome = getattr(s, "last_outcome", None) or {}
            state = self.db.state_of(key)
            if state == "done":
                fail_streak = 0
                self.consecutive_cooldowns = 0
                if outcome.get("have") is not None:
                    log(f"completed {key}: {outcome['have']} of {outcome['expected']} photos on disk, "
                        f"matched against the site's list" + (f" (reason recorded: {outcome['reason']})" if outcome.get("reason") else ""))
            elif auth_failure:
                log("auth failure (placeholder images); re-logging in")
                if not s.login():
                    return self.auth_stop("login failed after placeholder images")
                self.record_failure(key, "placeholder images")
                # a second placeholder run right after a fresh login is a real auth problem
                count2, auth2, _ = s.process_album(url)
                if auth2:
                    return self.auth_stop("still receiving placeholder images after re-login")
                fail_streak = 0
            elif not opened and outcome.get("status") == "empty":
                self.db.mark_empty(key, outcome.get("error") or "unavailable on the site")
            elif not opened:
                self.db.mark_empty(key, "unavailable on the site")
            else:
                if not outcome.get("recorded"):
                    self.record_failure(key, outcome.get("error") or getattr(s, "last_album_error", None) or
                                        "no images / download failure", outcome.get("status") if outcome.get("status") == "short" else "failed")
                fail_streak += 1
            self.write_queue_health()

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

    # ---------------------------------------------------------------- same-title albums
    def fix_shared_folders(self):
        """Done albums that share one folder (same model, same title): the lowest album id keeps the folder, each
        other album's own files are moved (not copied, not re-downloaded) to '<name>-<album id>'. Other albums
        and every file stay as they are."""
        rows = self.db.db.execute("SELECT key, album_id, url, dir, files FROM albums WHERE state='done' AND dir IN "
                                  "(SELECT dir FROM albums WHERE state='done' AND dir IS NOT NULL GROUP BY dir "
                                  "HAVING COUNT(*)>1) ORDER BY dir, album_id").fetchall()
        groups = {}
        for r in rows:
            groups.setdefault(r[3], []).append(r)
        moved = []
        for rel, members in groups.items():
            for key, aid, url, _, files in members[1:]:
                new_rel = f"{rel}-{aid}"
                src, dst = self.s.download_dir / rel, self.s.download_dir / new_rel
                names = json.loads(files or "[]")
                dst.mkdir(parents=True, exist_ok=True)
                n = 0
                for name in names:
                    if (src / name).exists() and not (dst / name).exists():
                        os.rename(src / name, dst / name)
                        n += 1
                self.db.set_dir(key, new_rel)
                # its record is re-checked against the site's list in the audit
                with self.db.db:
                    self.db.db.execute("UPDATE albums SET checked=NULL WHERE key=?", (key,))
                log(f"same-title albums: {key} now in {new_rel} ({n} of {len(names)} files moved from {rel})")
                moved.append((key, rel, new_rel, n))
        return moved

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
        q = self.db.queue_counts()
        return (f"done {done_n}/{self.db.total_albums()} albums, {done_img} images, {done_b/2**30:.1f} GiB; "
                f"pending {q['pending']}, short {q['short']}, failed {q['failed']}, parked {q['parked']}, "
                f"empty {g('empty')[0]}, audit left {q['audit_unchecked']}")


class IndexWalkError(Exception):
    pass


if __name__ == "__main__":
    # "python3 sgbackfill.py --backfill" is "python3 sgspider.py --backfill" (the service runs it under this name)
    import sgspider
    if len(sys.argv) == 1:
        sys.argv.append("--backfill")
    sgspider.main()
