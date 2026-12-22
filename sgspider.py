#!/usr/bin/env python3
"""
SGSpider - A web scraper for SuicideGirls using Playwright.

The browser is used only for what needs a browser: logging in, scrolling the
album feed and reading album pages. Images live on an external CDN, so they are
fetched with a plain HTTP client (requests) that reuses the browser session's
cookies, several at a time, and streamed straight to disk.
"""

import sys
import time
import re
import random
import gc
import fcntl
import atexit
import json
import os
import threading
import configparser
import platform
import hashlib
from contextlib import contextmanager
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

# Default configuration values (can be overridden in the [settings] section of sgspider.ini)
DEFAULT_HEADLESS = True
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY = 5
DEFAULT_MAX_BACKOFF = 60  # seconds; cap for exponential backoff and Retry-After
DEFAULT_DOWNLOAD_TIMEOUT = 30000  # 30 seconds for image downloads
DEFAULT_PAGE_LOAD_TIMEOUT = 60000  # 60 seconds for page loads
DEFAULT_MAX_ALBUM_PAGES = 0  # Limit album loading iterations (0 = unlimited)
# Browser engine: "firefox" (default) or "chromium". On non-Debian systems
# (Gentoo/Horcrux, OpenRC, etc.) Playwright's bundled Chromium often can't run
# because its deps installer is apt-only and the Chromium build pins Ubuntu
# library versions (ICU, libjpeg.so.8, libsystemd); Playwright's Firefox has no
# such problem. After `playwright install <engine>`.
DEFAULT_BROWSER_ENGINE = "firefox"
# Optional Chromium channel when browser_engine=chromium: "" uses Playwright's
# bundled Chromium; "chrome"/"msedge"/"chromium" drives a system-installed
# browser instead (useful where the bundled Chromium's libraries are missing).
DEFAULT_BROWSER_CHANNEL = ""
DEFAULT_BROWSER_RESTART_INTERVAL = 50  # Restart browser every N opened albums to manage memory
DEFAULT_RECENT_PERIOD = "30"  # Album feed period: feed_url_template's {period} (e.g. "all", "30")
# Feeds to collect, comma-separated, each filled into feed_url_template's {feed}.
# The site splits its photo feeds by set type: "sg" lists only "SG Set" albums,
# "girls" lists the daily "Photoset of the Day", "hopefuls" lists Hopeful Sets
# (/members/... URLs). Reading only "sg" silently missed every Photoset of the
# Day (one new album every day), so both are collected by default.
DEFAULT_FEEDS = "sg,girls"
DEFAULT_FEED_URL_TEMPLATE = "/photos/{feed}/recent/{period}/"
# Album page paths accepted from the feeds (regex on the URL path). Group 1 = model,
# group 2 = numeric album id, group 3 = album slug (may be empty on the site).
DEFAULT_ALBUM_URL_PATTERN = r"^/(?:girls|members)/([^/]+)/album/(\d+)/([^/]*)/?$"
# Feed pages come from the site's own paging endpoint (<feed>?partial=true&offset=N),
# read over the logged-in browser context; false = scroll/click "Load more" instead.
DEFAULT_FEED_USE_PARTIAL = True
# Silent-rot guard (see write_health): warn and exit non-zero when a run looks like
# it under-collected.
DEFAULT_GUARD_MIN_FEED_ALBUMS = 1   # a feed listing fewer albums than this is broken
DEFAULT_GUARD_DROP_RATIO = 0.5      # feed count below this x its recent median (same period)
DEFAULT_GUARD_ZERO_NEW_RUNS = 2     # this many feed runs in a row with no new album
# Parallel image downloads from the image CDN. Measured 2026-10-20 on hacktheplanet
# (one cold album per level): 4 -> ~10 s/album, 8 -> ~5 s, 16 -> ~2.2 s, 24 -> ~2 s,
# no HTTP errors at any level; the goofys write side stays ~5-6 MB/s at any level.
DEFAULT_DOWNLOAD_CONCURRENCY = 16
DEFAULT_ALBUM_DELAY_MIN = 0.0  # optional pause between album page loads (seconds)
DEFAULT_ALBUM_DELAY_MAX = 0.0
DEFAULT_SKIP_COMPLETED_ALBUMS = True
DEFAULT_BLOCK_PAGE_ASSETS = True  # don't render images/fonts/media on listing pages
DEFAULT_FEED_WAIT_TIMEOUT = 5000  # ms to wait for more albums after load-more/scroll
DEFAULT_FEED_MAX_IDLE = 3  # (scroll fallback) stop after N attempts that load nothing new
DEFAULT_ALBUM_WAIT_TIMEOUT = 15000  # ms to wait for an album's photo links to appear
# Requests to the site's album-list API (/api/get_album_info/ID/) are at least this many seconds apart.
DEFAULT_API_MIN_INTERVAL = 1.5
# A photo the image server answers 404/410 for on this many attempts of the album is recorded as removed.
REMOVED_PHOTO_AFTER_ATTEMPTS = 2

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

# Age-confirmation interstitial ("This is an adult website ... Enter - I'm 18+").
# It is a fancybox modal whose full-page .fancybox-overlay intercepts every click,
# so it must be confirmed before anything else on the page can be clicked.
AGE_GATE_CONFIRM_SELECTORS = [
    "[data-adult-confirm]",
    ".adult-gate button:has-text('Enter')",
    "#adult-gate button",
]
BLOCKING_OVERLAY_SELECTOR = ".fancybox-overlay"

LOGIN_SELECTORS = [
    "#login",
    "a:has-text('Login')",
    "a:has-text('Log in')",
    "button:has-text('Login')",
    "button:has-text('Log in')",
    ".login-button",
    "[data-action='login']",
    "a[href*='login']",
]

ALBUM_PHOTO_SELECTOR = (
    "li.photo-container a[href*='cloudfront'], li.photo-container a[href*='amazonaws']"
)
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp")
BLOCKED_RESOURCE_TYPES = {"image", "font", "media"}
PART_PREFIX = ".sgpart-"  # in-progress downloads; renamed to the real name when complete
MIN_VALID_IMAGE_SIZE = 10000
MIN_PHOTO_BYTES = 1000  # a valid image smaller than this is a spacer pixel, not a photo
SPACER = (None, False)  # download_image() result for a skipped spacer image

# HTTP statuses worth retrying (rate limiting / transient server trouble).
RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def looks_like_image(header: bytes) -> bool:
    """True if the first bytes are a known image format's magic bytes."""
    return (
        header[0:2] == b"\xff\xd8"  # JPEG
        or header[0:4] == b"\x89PNG"  # PNG
        or header[0:6] in (b"GIF87a", b"GIF89a")  # GIF
        or (header[0:4] == b"RIFF" and header[8:12] == b"WEBP")  # WebP
        or header[0:2] == b"BM"  # BMP
        # Some older albums serve the photographer's original Photoshop file (or a TIFF)
        # under the .jpg name; it is the real full-size photo, so keep it.
        or header[0:4] == b"8BPS"  # Photoshop PSD/PSB
        or header[0:4] in (b"II*\x00", b"MM\x00*")  # TIFF
    )


# First path segment of the pages the site redirects to when the session is not logged in.
AUTH_PAGE_SEGMENTS = {"join", "login", "signup", "register"}


def is_auth_page(url: str) -> bool:
    """True if URL is the site's login/join page (a logged-out redirect).

    Only the first path segment counts: album slugs often contain these words
    ("/girls/x/album/1/join-me-at-dawn/", "a-spike-lee-joint"), and a plain
    substring test treated every such album as a login redirect and never
    downloaded it.
    """
    parts = [p for p in urlparse(url).path.lower().split("/") if p]
    return bool(parts) and parts[0] in AUTH_PAGE_SEGMENTS


def parse_retry_after(value, now: float = None):
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds, or None."""
    if not value:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError, IndexError):
        return None
    return max(0.0, when - (now if now is not None else time.time()))


class RetryableError(Exception):
    """A failure worth retrying, optionally with a server-requested wait."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class PermanentError(Exception):
    """A failure that retrying won't fix (e.g. HTTP 404)."""


class Profiler:
    """Thread-safe accumulator of wall time per phase plus simple counters."""

    def __init__(self):
        self.lock = threading.Lock()
        self.times = defaultdict(float)
        self.calls = defaultdict(int)
        self.counters = defaultdict(int)
        self.started = time.time()

    @contextmanager
    def phase(self, name):
        t = time.time()
        try:
            yield
        finally:
            self.add(name, time.time() - t)

    def add(self, name, seconds):
        with self.lock:
            self.times[name] += seconds
            self.calls[name] += 1

    def count(self, name, n=1):
        with self.lock:
            self.counters[name] += n

    def summary(self) -> str:
        wall = time.time() - self.started
        lines = ["=== Timing summary ===", f"  {'total wall time':38s} {wall:8.1f}s"]
        for name, secs in sorted(self.times.items(), key=lambda kv: -kv[1]):
            lines.append(f"  {name:38s} {secs:8.1f}s  ({self.calls[name]}x)")
        for name, n in sorted(self.counters.items()):
            lines.append(f"  {name:38s} {n}")
        mb = self.counters.get("bytes downloaded", 0) / 1e6
        dl = self.times.get("image downloads (wall, per album)", 0)
        if mb and dl:
            lines.append(f"  {'download throughput':38s} {mb / dl:8.1f} MB/s")
        return "\n".join(lines)


class SGSpider:
    """Main spider class that handles all scraping operations."""

    def __init__(self):
        self.browser = None
        self.context = None
        self.page = None
        self.credentials = None
        self.base_url = "https://www.suicidegirls.com"
        self.download_dir = Path("suicidegirls").absolute()
        self.placeholder_hash = None  # Hash of the unauthenticated placeholder image
        self.placeholder_size = None  # Its size, so existing files only get hashed when they match
        self.state_file = Path(__file__).parent / ".sgspider.state.json"
        self.album_index_file = Path(__file__).parent / ".sgspider.albums.json"
        self.album_index = {}
        self.backfill_db_file = Path(__file__).parent / ".sgspider.backfill.db"
        self.backfill_db = None      # sqlite index shared by --backfill and the daily run (see sgbackfill.py)
        self.backfill_mode = False   # True: the sqlite index is the only album index (no JSON rewrite per album)
        self.last_album_error = None
        self.last_outcome = None     # result of the last process_album(): status done|short|failed|empty, counts, reason
        self.api_min_interval = DEFAULT_API_MIN_INTERVAL
        self._last_api = 0.0
        self._api_lock = threading.Lock()
        self._download_status = {}   # file name -> HTTP status of its last permanent download failure
        self.profiler = Profiler()

        # Settings loaded from config (with defaults)
        self.headless = DEFAULT_HEADLESS
        self.max_retries = DEFAULT_MAX_RETRIES
        self.retry_base_delay = DEFAULT_RETRY_BASE_DELAY
        self.max_backoff = DEFAULT_MAX_BACKOFF
        self.download_timeout = DEFAULT_DOWNLOAD_TIMEOUT
        self.page_load_timeout = DEFAULT_PAGE_LOAD_TIMEOUT
        self.max_album_pages = DEFAULT_MAX_ALBUM_PAGES
        self.browser_engine = DEFAULT_BROWSER_ENGINE
        self.browser_channel = DEFAULT_BROWSER_CHANNEL
        self.browser_restart_interval = DEFAULT_BROWSER_RESTART_INTERVAL
        self.recent_period = DEFAULT_RECENT_PERIOD
        self.feeds = [f.strip() for f in DEFAULT_FEEDS.split(",") if f.strip()]
        self.feed_url_template = DEFAULT_FEED_URL_TEMPLATE
        self.album_url_pattern = re.compile(DEFAULT_ALBUM_URL_PATTERN)
        self.feed_use_partial = DEFAULT_FEED_USE_PARTIAL
        self.guard_min_feed_albums = DEFAULT_GUARD_MIN_FEED_ALBUMS
        self.guard_drop_ratio = DEFAULT_GUARD_DROP_RATIO
        self.guard_zero_new_runs = DEFAULT_GUARD_ZERO_NEW_RUNS
        self.health_file = Path(__file__).parent / ".sgspider.health.json"
        self.feed_stats = {}      # feed -> albums listed this run
        self.feed_errors = []     # problems seen while reading the feeds
        self.download_concurrency = DEFAULT_DOWNLOAD_CONCURRENCY
        self.album_delay_min = DEFAULT_ALBUM_DELAY_MIN
        self.album_delay_max = DEFAULT_ALBUM_DELAY_MAX
        self.skip_completed_albums = DEFAULT_SKIP_COMPLETED_ALBUMS
        self.block_page_assets = DEFAULT_BLOCK_PAGE_ASSETS
        self.feed_wait_timeout = DEFAULT_FEED_WAIT_TIMEOUT
        self.feed_max_idle = DEFAULT_FEED_MAX_IDLE
        self.album_wait_timeout = DEFAULT_ALBUM_WAIT_TIMEOUT

        # Playwright instance reference (needed for browser restarts)
        self.playwright = None
        # One requests.Session per download thread (Session isn't thread-safe)
        self._local = threading.local()
        self._cookie_snapshot = []
        self._cookie_version = 0

    # ------------------------------------------------------------------ config

    def load_credentials(self) -> dict:
        """Load credentials and settings from config file."""
        print("Reading configuration...")
        config = configparser.ConfigParser(interpolation=None)
        config.read("sgspider.ini")
        self.credentials = config

        if config.has_section("settings"):
            s = config["settings"]
            self.headless = s.getboolean("headless", self.headless)
            self.max_retries = max(1, s.getint("max_retries", self.max_retries))
            self.retry_base_delay = s.getfloat("retry_base_delay", self.retry_base_delay)
            self.max_backoff = s.getfloat("max_backoff", self.max_backoff)
            self.download_timeout = s.getint("download_timeout", self.download_timeout)
            self.page_load_timeout = s.getint("page_load_timeout", self.page_load_timeout)
            self.max_album_pages = s.getint("max_album_pages", self.max_album_pages)
            self.browser_engine = (os.environ.get("SGSPIDER_BROWSER_ENGINE")
                                   or s.get("browser_engine", self.browser_engine)).strip().lower()
            if self.browser_engine not in ("firefox", "chromium"):
                print(f"  Unknown browser_engine '{self.browser_engine}', using firefox")
                self.browser_engine = "firefox"
            self.browser_channel = (os.environ.get("SGSPIDER_BROWSER_CHANNEL")
                                    or s.get("browser_channel", self.browser_channel)).strip()
            self.browser_restart_interval = s.getint("browser_restart_interval", self.browser_restart_interval)
            self.recent_period = s.get("recent_period", self.recent_period).strip().strip("/") or DEFAULT_RECENT_PERIOD
            self.feeds = [f.strip().strip("/") for f in s.get("feeds", ",".join(self.feeds)).split(",") if f.strip()]
            self.feed_url_template = s.get("feed_url_template", self.feed_url_template).strip() or DEFAULT_FEED_URL_TEMPLATE
            self.album_url_pattern = re.compile(s.get("album_url_pattern", self.album_url_pattern.pattern).strip())
            self.feed_use_partial = s.getboolean("feed_use_partial", self.feed_use_partial)
            self.guard_min_feed_albums = s.getint("guard_min_feed_albums", self.guard_min_feed_albums)
            self.guard_drop_ratio = s.getfloat("guard_drop_ratio", self.guard_drop_ratio)
            self.guard_zero_new_runs = s.getint("guard_zero_new_runs", self.guard_zero_new_runs)
            self.download_concurrency = max(1, s.getint("download_concurrency", self.download_concurrency))
            self.album_delay_min = max(0.0, s.getfloat("album_delay_min", self.album_delay_min))
            self.album_delay_max = max(self.album_delay_min, s.getfloat("album_delay_max", self.album_delay_max))
            self.skip_completed_albums = s.getboolean("skip_completed_albums", self.skip_completed_albums)
            self.block_page_assets = s.getboolean("block_page_assets", self.block_page_assets)
            self.feed_wait_timeout = s.getint("feed_wait_timeout", self.feed_wait_timeout)
            self.feed_max_idle = max(1, s.getint("feed_max_idle", self.feed_max_idle))
            self.album_wait_timeout = s.getint("album_wait_timeout", self.album_wait_timeout)
            self.api_min_interval = max(DEFAULT_API_MIN_INTERVAL, s.getfloat("api_min_interval", self.api_min_interval))

        # One-off overrides without editing the ini, e.g. a full backfill:
        #   SGSPIDER_RECENT_PERIOD=all python3 sgspider.py
        if os.environ.get("SGSPIDER_RECENT_PERIOD"):
            self.recent_period = os.environ["SGSPIDER_RECENT_PERIOD"].strip().strip("/")
        if os.environ.get("SGSPIDER_FEEDS"):
            self.feeds = [f.strip() for f in os.environ["SGSPIDER_FEEDS"].split(",") if f.strip()]

        print("Configuration loaded.")
        print(f"  feeds={','.join(self.feeds)} recent_period={self.recent_period}")
        print(
            f"  download_concurrency={self.download_concurrency} "
            f"album_delay={self.album_delay_min}-{self.album_delay_max}s "
            f"skip_completed_albums={self.skip_completed_albums} block_page_assets={self.block_page_assets}"
        )
        return config

    # ------------------------------------------------------------------ waits

    def sleep(self, seconds: float, reason: str = "sleep/backoff"):
        """All deliberate sleeps go through here so they show up in the timing summary."""
        if seconds <= 0:
            return
        with self.profiler.phase(reason):
            time.sleep(seconds)

    def album_delay(self):
        """Optional pause between album page loads (0 by default)."""
        if self.album_delay_max > 0:
            self.sleep(random.uniform(self.album_delay_min, self.album_delay_max), "album delay (configured)")

    def backoff_delay(self, attempt: int, retry_after=None) -> float:
        """Seconds to wait before retry number ``attempt`` (0-based). Retry-After wins when given."""
        if retry_after is not None:
            return min(self.max_backoff, retry_after)
        return min(self.max_backoff, self.retry_base_delay * (2 ** attempt) + random.uniform(0, 1))

    def retry_operation(self, operation, description: str, max_retries: int = None):
        """
        Execute an operation with exponential backoff retry logic.

        Returns the operation's result, or None if all retries failed.
        PermanentError is not retried; RetryableError.retry_after is honoured.
        """
        if max_retries is None:
            max_retries = self.max_retries

        for attempt in range(max_retries):
            try:
                return operation()
            except PermanentError as e:
                print(f"  Giving up on {description}: {e}")
                return None
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = self.backoff_delay(attempt, getattr(e, "retry_after", None))
                    print(f"  Attempt {attempt + 1}/{max_retries} failed for {description}: {e}")
                    print(f"  Retrying in {delay:.1f} seconds...")
                    self.sleep(delay)
                else:
                    print(f"  All {max_retries} attempts failed for {description}: {e}")
        return None

    # ------------------------------------------------------------------ browser

    def start_browser(self, playwright):
        """Initialize the browser with anti-detection settings."""
        self.playwright = playwright
        print(f"System architecture: {platform.machine()}")

        with self.profiler.phase("browser start"):
            if self.browser_engine == "firefox":
                print("Launching Playwright Firefox browser...")
                # Firefox takes prefs, not Chromium flags. Reduce automation
                # tells and WebRTC; pages are only read for links.
                self.browser = playwright.firefox.launch(
                    headless=self.headless,
                    firefox_user_prefs={
                        "dom.webdriver.enabled": False,
                        "useAutomationExtension": False,
                        "media.peerconnection.enabled": False,
                        "general.useragent.override": USER_AGENT,
                    },
                )
            else:
                channel_note = f" (channel={self.browser_channel})" if self.browser_channel else ""
                print(f"Launching Playwright Chromium browser{channel_note}...")
                chromium_kwargs = dict(
                    headless=self.headless,
                    args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    # Comprehensive GPU disabling
                    "--disable-gpu",
                    "--disable-gpu-compositing",
                    "--disable-gpu-sandbox",
                    "--disable-software-rasterizer",
                    "--disable-accelerated-2d-canvas",
                    "--disable-accelerated-video-decode",
                    "--disable-accelerated-video-encode",
                    "--disable-webgl",
                    "--disable-webgl2",
                    "--use-gl=swiftshader",
                    "--disable-features=VizDisplayCompositor,UseSkiaRenderer,Vulkan",
                    # Anti-detection
                    "--disable-blink-features=AutomationControlled",
                    "--disable-infobars",
                    "--disable-extensions",
                    "--disable-default-apps",
                    "--no-first-run",
                    "--disable-background-networking",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-client-side-phishing-detection",
                    "--disable-crash-reporter",
                    "--disable-oopr-debug-crash-dump",
                    "--no-crash-upload",
                    "--disable-low-res-tiling",
                    "--ignore-certificate-errors",
                    "--ignore-ssl-errors",
                    "--ignore-certificate-errors-spki-list",
                    "--allow-running-insecure-content",
                    "--disable-web-security",
                    ],
                )
                self.browser = playwright.chromium.launch(
                    channel=self.browser_channel or None,
                    **chromium_kwargs,
                )

            self.context = self.browser.new_context(
                ignore_https_errors=True,
                viewport={"width": 1440, "height": 900},
                user_agent=USER_AGENT,
            )

            self.context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined,
                    configurable: true
                });

                for (let prop in window) {
                    if (prop && prop.includes('webdriver')) {
                        delete window[prop];
                    }
                }

                Object.defineProperty(navigator, 'plugins', {
                    get: () => [{
                        description: "Portable Document Format",
                        filename: "internal-pdf-viewer",
                        name: "Chrome PDF Plugin"
                    }, {
                        description: "Chromium PDF Plugin",
                        filename: "libpdf.so",
                        name: "Chromium PDF Viewer"
                    }],
                    configurable: true
                });

                Object.defineProperty(navigator, 'languages', {
                    get: () => ['en-US', 'en'],
                    configurable: true
                });

                const originalQuery = window.navigator.permissions.query;
                window.navigator.permissions.query = (parameters) => (
                    parameters.name === 'notifications' ?
                        Promise.resolve({ state: Notification.permission }) :
                        originalQuery(parameters)
                );
            """)

            if self.block_page_assets:
                # Pages are only read for links; never render images/fonts/media in the browser.
                # (Image downloads use requests, which is unaffected.)
                def block_assets(route):
                    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
                        route.abort()
                    else:
                        route.continue_()

                self.context.route("**/*", block_assets)

            self.page = self.context.new_page()
            self.page.set_default_timeout(self.page_load_timeout)

        # Handle popup windows - close any unwanted new tabs/popups
        def handle_popup(popup):
            popup_url = popup.url
            if "suicidegirls.com" not in popup_url:
                print(f"  Closing unwanted popup: {popup_url}")
                popup.close()

        self.context.on("page", handle_popup)
        print("Browser initialized successfully.")

    def stop_browser(self):
        """Clean up browser resources."""
        if self.browser:
            self.browser.close()
            print("Browser closed.")

    def restart_browser(self) -> bool:
        """Restart browser to free memory. Preserves login state by re-authenticating."""
        print("\n=== Restarting browser to free memory ===")
        self.stop_browser()
        self.browser = None
        self.context = None
        self.page = None
        gc.collect()

        if not self.playwright:
            print("Error: No playwright instance available for restart.")
            return False
        self.start_browser(self.playwright)
        if self.login():
            print("Browser restarted and re-logged in successfully.")
            return True
        print("Browser restarted but re-login failed!")
        return False

    # ------------------------------------------------------------------ HTTP client

    def sync_cookies(self):
        """Snapshot the browser context's cookies for the download threads."""
        try:
            cookies = self.context.cookies()
        except Exception as e:
            print(f"  Warning: could not read browser cookies: {e}")
            return
        if cookies != self._cookie_snapshot:
            self._cookie_snapshot = cookies
            self._cookie_version += 1

    def http_session(self) -> requests.Session:
        """The calling thread's requests.Session, carrying the browser's current cookies."""
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({
                "User-Agent": USER_AGENT,
                "Referer": self.base_url + "/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            })
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            self._local.session = sess
            self._local.cookie_version = -1
        if self._local.cookie_version != self._cookie_version:
            sess.cookies.clear()
            for c in self._cookie_snapshot:
                sess.cookies.set(
                    c["name"], c["value"],
                    domain=c.get("domain", ""), path=c.get("path", "/"),
                    secure=c.get("secure", False),
                )
            self._local.cookie_version = self._cookie_version
        return sess

    def capture_placeholder_hash(self, sample_image_url: str) -> bool:
        """
        Download an image WITHOUT authentication to capture the placeholder image hash,
        used to detect when we're getting placeholder images instead of real content.
        """
        print("\n=== Capturing Placeholder Image Hash ===")
        print(f"Downloading image without authentication: {sample_image_url}")
        try:
            with self.profiler.phase("placeholder capture"):
                resp = requests.get(
                    sample_image_url,
                    headers={"User-Agent": USER_AGENT},
                    timeout=self.download_timeout / 1000,
                )
            if resp.status_code != 200:
                print(f"  Failed to download: HTTP {resp.status_code}")
                return False
            body = resp.content
            self.placeholder_hash = hashlib.sha256(body).hexdigest()
            self.placeholder_size = len(body)
            print(f"  Placeholder image size: {len(body)} bytes")
            print(f"  Placeholder hash: {self.placeholder_hash}")
            print("  This hash will be used to detect authentication failures.")
            return True
        except Exception as e:
            print(f"  Error capturing placeholder hash: {e}")
            return False

    def is_placeholder_image(self, data: bytes) -> bool:
        """True if the downloaded data matches the placeholder image."""
        if not self.placeholder_hash:
            return False
        return hashlib.sha256(data).hexdigest() == self.placeholder_hash

    def is_valid_existing_file(self, file_path: Path, size: int = None) -> bool:
        """
        Cheap validity check for a file already on disk.

        The download directory is a goofys (S3/B2) mount where every read is a remote
        GET (~0.5 s for a 16-byte header, several seconds for a full file), so this
        only uses the size from the directory listing. Files we write are validated
        (magic bytes, length, not-the-placeholder) before they get their final name,
        so size is enough: anything under 10 KB is a broken download, and a file is
        only read and hashed when its size equals the placeholder's.
        """
        try:
            if size is None:
                size = file_path.stat().st_size
            if size < MIN_VALID_IMAGE_SIZE:
                return False
            if self.placeholder_hash and size == self.placeholder_size:
                with open(file_path, "rb") as f:
                    if hashlib.sha256(f.read()).hexdigest() == self.placeholder_hash:
                        return False
            return True
        except OSError:
            return False

    def download_image(self, url: str, save_path: Path) -> tuple:
        """
        Fetch one image with requests and stream it to disk.

        Data goes to a hidden part file next to the target and is renamed to the
        real name only once it is complete and validated, so an interrupted run
        never leaves a partial file under a real image name.

        Returns (success: bool, is_placeholder: bool), or SPACER ((None, False)) when
        the URL is a valid but tiny spacer image that is not saved.
        """
        def do_download():
            sess = self.http_session()
            part = save_path.parent / f"{PART_PREFIX}{save_path.name}"
            try:
                resp = sess.get(url, stream=True, timeout=self.download_timeout / 1000)
            except requests.RequestException as e:
                raise RetryableError(f"{type(e).__name__}: {e}")
            with resp:
                if resp.status_code in RETRYABLE_STATUSES:
                    self.profiler.count(f"HTTP {resp.status_code} responses")
                    raise RetryableError(
                        f"HTTP {resp.status_code}",
                        retry_after=parse_retry_after(resp.headers.get("Retry-After")),
                    )
                if resp.status_code != 200:
                    self.profiler.count(f"HTTP {resp.status_code} responses")
                    self._download_status[save_path.name] = resp.status_code
                    raise PermanentError(f"HTTP {resp.status_code}")
                expected = resp.headers.get("Content-Length")
                digest = hashlib.sha256()
                written = 0
                header = b""
                t_io = 0.0
                try:
                    save_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(part, "wb") as fh:
                        for chunk in resp.iter_content(chunk_size=256 * 1024):
                            if not chunk:
                                continue
                            if len(header) < 16:
                                header += chunk[: 16 - len(header)]
                            digest.update(chunk)
                            t = time.time()
                            fh.write(chunk)
                            t_io += time.time() - t
                            written += len(chunk)
                    if self.placeholder_hash and digest.hexdigest() == self.placeholder_hash:
                        part.unlink(missing_ok=True)
                        return (False, True)  # Got placeholder - auth issue
                    if expected is not None and written != int(expected):
                        raise RetryableError(f"truncated: got {written} of {expected} bytes")
                    if not looks_like_image(header):
                        raise RetryableError(f"not an image ({written} bytes)")
                    if written < MIN_PHOTO_BYTES:
                        # A valid but tiny image (the site lists a 43-byte 1x1 GIF spacer in
                        # some albums): not a photo, so skip it instead of failing the album.
                        part.unlink(missing_ok=True)
                        return SPACER
                    t = time.time()
                    os.replace(part, save_path)
                    t_io += time.time() - t
                except BaseException:
                    try:
                        part.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                finally:
                    self.profiler.add("file writes (summed over threads)", t_io)
                self.profiler.count("bytes downloaded", written)
                return (True, False)

        result = self.retry_operation(do_download, f"download {save_path.name}")
        if result is None:
            return (False, False)
        return result

    # Kept for compatibility with older callers/tests.
    download_image_via_navigation = download_image

    # ------------------------------------------------------------------ site

    def dismiss_age_gate(self, wait_ms: int = 0) -> bool:
        """Confirm the site's age-verification modal if it is showing.

        The modal's overlay intercepts pointer events, so the login button (and
        anything else) can't be clicked until it is dismissed. Confirming sets the
        site's ``confirmed-adult`` cookie, so it normally only appears once per
        browser context.

        Args:
            wait_ms: how long to wait for the gate to appear (0 = only check now).

        Returns:
            True if a gate was found and dismissed, False if none was showing.
        """
        combined = self.page.locator(", ".join(AGE_GATE_CONFIRM_SELECTORS)).first
        if wait_ms:
            try:
                combined.wait_for(state="visible", timeout=wait_ms)
            except PlaywrightTimeout:
                return False
        for selector in AGE_GATE_CONFIRM_SELECTORS:
            try:
                btn = self.page.locator(selector).first
                if btn.is_visible():
                    print("Confirming age-verification prompt...")
                    btn.click(timeout=10000)
                    try:
                        self.page.locator(BLOCKING_OVERLAY_SELECTOR).first.wait_for(
                            state="hidden", timeout=10000
                        )
                    except PlaywrightTimeout:
                        print("  Warning: overlay still visible after confirming age prompt")
                    return True
            except PlaywrightTimeout:
                continue
            except Exception as e:
                print(f"  Could not dismiss age prompt via {selector}: {e}")
                continue
        return False

    def accept_cookies(self):
        """Accept cookie consent if present."""
        try:
            cookie_btn = self.page.locator(
                "button:has-text('Accept'), button:has-text('Agree'), button:has-text('OK')"
            ).first
            if cookie_btn.is_visible():
                print("Accepting cookies...")
                cookie_btn.click(timeout=10000)
        except Exception:
            pass

    def is_logged_in(self) -> bool:
        """Check if we're currently logged in."""
        try:
            if is_auth_page(self.page.url):
                return False

            logged_in_selectors = [
                "a[href*='/member/']",  # Member profile link
                "a[href*='/account']",  # Account settings
                ".user-menu",           # User menu
                ".logged-in",           # Logged-in class
                "#logout",              # Logout button
                "a[href*='logout']",    # Logout link
                ".member-nav",          # Member navigation
            ]
            for selector in logged_in_selectors:
                try:
                    if self.page.locator(selector).first.is_visible():
                        return True
                except Exception:
                    continue

            content = self.page.content().lower()
            if "logout" in content:
                return True
            if self.credentials:
                username = self.credentials["main"]["username"].lower()
                if username in content:
                    return True
            return False
        except Exception as e:
            print(f"Error checking login status: {e}")
            return False

    def wait_until_logged_in(self, timeout_s: float = 20.0) -> bool:
        """Poll the page until it shows the logged-in state (or time runs out)."""
        deadline = time.time() + timeout_s
        while True:
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            if self.is_logged_in():
                return True
            if time.time() >= deadline:
                return False
            self.page.wait_for_timeout(250)

    def login(self) -> bool:
        """Perform login to the site. Returns True if login was successful."""
        def attempt_login():
            print("Navigating to main page...")
            self.page.goto(self.base_url, wait_until="domcontentloaded")
            # Wait for whichever shows up first: the age gate or the page's login control.
            gate_or_login = ", ".join(AGE_GATE_CONFIRM_SELECTORS + ["#login"])
            try:
                self.page.locator(gate_or_login).first.wait_for(state="visible", timeout=15000)
            except PlaywrightTimeout:
                pass
            self.dismiss_age_gate()

            if self.is_logged_in():
                print("Already logged in!")
                return True

            self.accept_cookies()
            self.page.keyboard.press("Escape")
            self.dismiss_age_gate()

            login_clicked = False
            last_click_error = None
            for selector in LOGIN_SELECTORS:
                try:
                    btn = self.page.locator(selector).first
                    if btn.is_visible():
                        print(f"Found login button: {selector}")
                        btn.click(timeout=10000)
                        self.page.wait_for_selector(
                            "input[name='username']", state="visible", timeout=5000
                        )
                        print("Login form appeared.")
                        login_clicked = True
                        break
                except Exception as e:
                    # Keep the first line of the real reason (e.g. an overlay
                    # intercepting clicks) instead of silently swallowing it.
                    last_click_error = f"{selector}: {str(e).splitlines()[0]}"
                    print(f"  Login button {selector} did not open the form: {last_click_error}")
                    continue

            if not login_clicked:
                detail = f" (last error: {last_click_error})" if last_click_error else ""
                raise Exception(f"Could not open login form{detail}")

            user_field = self.page.locator("input[name='username']")
            pass_field = self.page.locator("input[name='password']")

            print("Entering username...")
            user_field.fill(self.credentials["main"]["username"])
            print("Entering password...")
            pass_field.fill(self.credentials["main"]["password"])

            print("Submitting login form...")
            pass_field.press("Enter")

            if not self.wait_until_logged_in():
                raise Exception("Login verification failed")
            return True

        print("\n=== Logging In ===")
        with self.profiler.phase("login"):
            result = self.retry_operation(attempt_login, "login")

        if result:
            self.sync_cookies()
            print("Login successful!")
            return True
        print("Login failed after all retries.")
        return False

    def ensure_logged_in(self) -> bool:
        """Check login status and re-login if necessary."""
        if self.is_logged_in():
            return True
        print("Session expired, re-authenticating...")
        return self.login()

    # ------------------------------------------------------------------ feed

    def normalize_album_url(self, href: str):
        """Canonical album URL for an href from a feed page, or None if it is not an album link.

        Only links on the site itself whose path matches album_url_pattern count; share
        links (twitter.com/share?url=..., mailto:) and other pages are dropped.
        """
        if not href:
            return None
        href = href.strip()
        parsed = urlparse(href)
        if parsed.scheme and parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        base = urlparse(self.base_url)
        if host and host != (base.hostname or "").lower() and not (
                host == "suicidegirls.com" or host.endswith(".suicidegirls.com")):
            return None
        path = parsed.path
        if not self.album_url_pattern.match(path):
            return None
        if not path.endswith("/"):
            path += "/"
        return f"{base.scheme}://{base.netloc}{path}"

    def parse_feed_page(self, html: str) -> tuple:
        """(album URLs in page order, last_page flag or None) from a feed page / partial."""
        urls = []
        for href in re.findall(r'href\s*=\s*["\']([^"\']+)["\']', html or ""):
            url = self.normalize_album_url(href.replace("&amp;", "&"))
            if url and url not in urls:
                urls.append(url)
        flags = re.findall(r'data-last-page\s*=\s*["\']([^"\']*)["\']', html or "")
        last = any(f.strip().lower() == "true" for f in flags) if flags else None
        return urls, last

    def feed_url(self, feed: str) -> str:
        return self.base_url + self.feed_url_template.format(feed=feed, period=self.recent_period)

    def _collect_feed_partial(self, feed: str) -> list:
        """Page through the feed's own paging endpoint until it reports the last page.

        Returns None if the endpoint gives nothing usable on the first page, so the caller
        can fall back to the browser's "Load more" button.
        """
        url = self.feed_url(feed)
        sep = "&" if "?" in url else "?"
        albums, offset, pages = [], 0, 0
        while True:
            if self.max_album_pages > 0 and pages >= self.max_album_pages:
                print(f"  {feed}: page limit ({self.max_album_pages}) reached")
                break

            def fetch(off=offset):
                resp = self.page.request.get(f"{url}{sep}partial=true&offset={off}",
                                             timeout=self.page_load_timeout)
                if resp.status in (429,) or resp.status >= 500:
                    raise RetryableError(f"HTTP {resp.status} on feed page",
                                      parse_retry_after(resp.headers.get("retry-after")))
                if resp.status != 200:
                    raise PermanentError(f"HTTP {resp.status} on feed page")
                return resp.text()

            html = self.retry_operation(fetch, f"load {feed} feed page at offset {offset}")
            if html is None or html is False:
                if pages == 0:
                    return None
                self.feed_errors.append(f"{feed}: feed page at offset {offset} failed; list may be incomplete")
                break
            urls, last = self.parse_feed_page(html)
            pages += 1
            new = [u for u in urls if u not in albums]
            if pages == 1 and not urls:
                return None
            albums.extend(new)
            if pages % 20 == 0:
                print(f"  {feed}: {len(albums)} albums after {pages} pages...", flush=True)
            if last or not urls:
                break
            if not new:
                # The endpoint ignored the offset (served the same albums again): stop
                # instead of looping forever, and say so.
                self.feed_errors.append(f"{feed}: paging returned no new albums at offset {offset}")
                break
            offset += len(urls)
        print(f"  {feed}: {len(albums)} albums from {pages} feed pages")
        return albums

    def _feed_state(self):
        return self.page.evaluate(
            "() => [document.querySelectorAll(\"a[href*='/album/']\").length, document.body.scrollHeight]"
        )

    def _wait_for_feed_growth(self, before) -> bool:
        """Wait (up to feed_wait_timeout) for more album links or a taller page."""
        try:
            self.page.wait_for_function(
                """([links, height]) =>
                    document.querySelectorAll("a[href*='/album/']").length > links ||
                    document.body.scrollHeight > height""",
                arg=list(before),
                timeout=self.feed_wait_timeout,
            )
            return True
        except PlaywrightTimeout:
            return False

    def _collect_feed_browser(self, feed: str) -> list:
        """Fallback: open the feed in the browser and click "Load more" until it is gone."""
        def load_albums_page():
            self.page.goto(self.feed_url(feed), wait_until="domcontentloaded")
            self.dismiss_age_gate()
            if "server error" in self.page.content().lower():
                raise Exception("Server error on photos page")
            return True

        if not self.retry_operation(load_albums_page, f"load {feed} photos page"):
            self.feed_errors.append(f"{feed}: could not load the feed page")
            return []

        print(f"  {feed}: loading feed in the browser ", end="", flush=True)
        idle = 0
        pages_loaded = 0
        while idle < self.feed_max_idle:
            if self.max_album_pages > 0 and pages_loaded >= self.max_album_pages:
                print(" LIMIT REACHED", end="")
                break
            pages_loaded += 1
            try:
                before = self._feed_state()
                load_more = self.page.locator("#load-more").first
                has_button = load_more.count() > 0 and load_more.is_visible() and load_more.is_enabled()
                if has_button:
                    load_more.click(timeout=10000)
                    mark = "."
                else:
                    self.page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
                    mark = "s"
                if self._wait_for_feed_growth(before):
                    print(mark, end="", flush=True)
                    idle = 0
                else:
                    print("x", end="", flush=True)
                    idle += 1
            except Exception:
                print("x", end="", flush=True)
                idle += 1
        print(f" ({pages_loaded} iterations)")
        urls, _ = self.parse_feed_page(self.page.content())
        return urls

    def collect_album_urls(self) -> list:
        """Collect album URLs from every configured feed (all pages of each)."""
        print("\n=== Collecting Album URLs ===")
        self.feed_stats = {}
        album_urls = []
        with self.profiler.phase("feed load"):
            for feed in self.feeds:
                urls = None
                if self.feed_use_partial:
                    try:
                        urls = self._collect_feed_partial(feed)
                    except Exception as e:
                        print(f"  {feed}: paging endpoint failed ({e}); using the browser")
                    if urls is None:
                        self.feed_errors.append(f"{feed}: paging endpoint gave no albums; used the browser fallback")
                if urls is None:
                    urls = self._collect_feed_browser(feed)
                self.feed_stats[feed] = len(urls)
                for u in urls:
                    if u not in album_urls:
                        album_urls.append(u)
        print(f"Found {len(album_urls)} unique albums "
              f"({', '.join(f'{k}={v}' for k, v in self.feed_stats.items())}).", flush=True)
        return album_urls

    def parse_album_url(self, url: str) -> tuple:
        """Parse an album URL into (model name, album dir name).

        The site sometimes publishes an album with an empty slug (/girls/x/album/123//);
        the album id is used as its folder name then, never the model's own folder.
        """
        try:
            m = self.album_url_pattern.match(urlparse(url).path)
            if m and len(m.groups()) >= 3:
                girl, album_id, slug = m.group(1), m.group(2), m.group(3)
                return girl, (slug or album_id)
            parts = [p for p in urlparse(url).path.split("/") if p]
            if len(parts) >= 4 and parts[2] == "album":
                return parts[1], (parts[4] if len(parts) >= 5 else parts[3])
        except Exception:
            pass
        return "unknown", "unknown"

    def extract_image_urls(self, album_url: str, expected: int = None) -> list:
        """Open an album page and return its full-size image URLs (query strings kept).

        The photo grid fills in after the page opens, so the list is read repeatedly until it has the
        ``expected`` number of photos (when known) or has stopped growing for a couple of seconds."""
        def load_and_extract():
            resp = self.page.goto(album_url, wait_until="domcontentloaded")
            if resp is not None and (resp.status == 429 or resp.status >= 500):
                raise RetryableError(f"HTTP {resp.status} on album page",
                                     parse_retry_after(resp.headers.get("retry-after")))
            self.dismiss_age_gate()

            if is_auth_page(self.page.url):
                raise Exception("Redirected to login page")

            try:
                self.page.wait_for_selector(ALBUM_PHOTO_SELECTOR, state="attached", timeout=self.album_wait_timeout)
            except PlaywrightTimeout:
                # No photo grid (empty album / different layout): fall back below once the page settled.
                try:
                    self.page.wait_for_load_state("load", timeout=self.album_wait_timeout)
                except PlaywrightTimeout:
                    pass

            # IMPORTANT: keep the full URL including query params - they may contain auth tokens
            read = lambda: self.page.evaluate(
                "sel => Array.from(document.querySelectorAll(sel)).map(a => a.getAttribute('href'))",
                ALBUM_PHOTO_SELECTOR,
            )
            hrefs = read()
            if hrefs:
                hrefs = self.settle_hrefs(read, hrefs, expected)
            image_urls = []
            for href in hrefs:
                if href and href not in image_urls:
                    image_urls.append(href)

            if not image_urls:
                for href in self.page.evaluate(
                    "() => Array.from(document.querySelectorAll('a[href]')).map(a => a.getAttribute('href'))"
                ):
                    if not href or ("cloudfront" not in href and "amazonaws" not in href):
                        continue
                    if href.split("?")[0].lower().endswith(IMAGE_EXTENSIONS) and href not in image_urls:
                        image_urls.append(href)
            return image_urls

        with self.profiler.phase("album page load+extract"):
            result = self.retry_operation(load_and_extract, f"extract images from {album_url}")
        return result if result else []

    def settle_hrefs(self, read, hrefs, expected=None):
        """Re-read the grid until it has `expected` photos, or (no count known) stopped growing for ~2 s.
        Gives up after album_wait_timeout so a page that really has fewer photos is not waited on forever."""
        deadline = time.time() + self.album_wait_timeout / 1000
        stable = 0
        while time.time() < deadline:
            if expected is not None and len(set(hrefs)) >= expected:
                break
            if expected is None and stable >= 4:
                break
            self.sleep(0.5, "album grid settle")
            now = read()
            stable = stable + 1 if len(now) == len(hrefs) else 0
            hrefs = now if len(now) >= len(hrefs) else hrefs
        return hrefs

    # ------------------------------------------------------------------ the site's own photo list

    def fetch_album_api(self, album_id, min_interval: float = None):
        """The site's photo list for an album: (HTTP status, JSON or None), or None when the site keeps failing.

        One request at a time and never more often than every ``min_interval`` seconds (default api_min_interval);
        429/5xx are retried with back-off (Retry-After honoured) by retry_operation."""
        gap = self.api_min_interval if min_interval is None else max(min_interval, 0)
        url = f"{self.base_url}/api/get_album_info/{album_id}/"

        def call():
            with self._api_lock:
                wait = self._last_api + gap - time.monotonic()
                if wait > 0:
                    self.sleep(wait + random.uniform(0, 0.4), "api pacing")
                try:
                    resp = self.page.request.get(url, timeout=self.album_wait_timeout)
                finally:
                    self._last_api = time.monotonic()
            if resp.status == 429 or resp.status >= 500:
                raise RetryableError(f"HTTP {resp.status} on the album list", parse_retry_after(resp.headers.get("retry-after")))
            if resp.status == 200:
                return (200, resp.json())
            return (resp.status, None)

        return self.retry_operation(call, f"album list {album_id}")

    @staticmethod
    def plan_from_api(info: dict, key: str = "") -> dict:
        """What the site says an album consists of.

        entries: one per photo that has an image file: {"number", "url", "name"} (original size). Entries whose
        image file is the same file (the site lists such photos separately) are all kept; the later ones get a
        '__p<number>' file name so each listed photo has its own file. no_url: entries without any image file."""
        photos = [p for p in (info.get("photos") or []) if isinstance(p, dict)]
        photos.sort(key=lambda p: (p.get("number") if isinstance(p.get("number"), int) else 10**9, p.get("album_photo_id") or 0))
        entries, names, no_url = [], set(), 0
        for n, p in enumerate(photos):
            urls = p.get("urls") or {}
            url = urls.get("original")
            if not url:
                sizes = [(int(re.match(r"\d+", k).group()), v) for k, v in urls.items() if v and re.match(r"\d+", k)]
                url = max(sizes)[1] if sizes else None
            if not url:
                no_url += 1
                continue
            number = p.get("number") if isinstance(p.get("number"), int) else n
            name = SGSpider.image_filename(url, number)
            if name in names:
                stem, ext = os.path.splitext(name)
                name = f"{stem}__p{number}{ext}"
                while name in names:
                    name = f"{stem}__p{number}_{len(names)}{ext}"
            names.add(name)
            entries.append({"number": number, "url": url, "name": name})
        return {"entries": entries, "no_url": no_url, "total": len(photos)}

    def album_dir_for(self, album_url: str) -> Path:
        """Folder of an album. Two albums of one model with the same title get separate folders: the second one
        is '<title>-<album id>'. The choice is stored in the index and never changes afterwards."""
        if self.backfill_db is not None:
            return self.download_dir / self.backfill_db.claim_dir(self.album_key(album_url), album_url)
        girl_name, album_name = self.parse_album_url(album_url)
        return self.download_dir / girl_name / album_name

    def update_health_queue(self, counts: dict):
        """Put the short/failed/parked counts into the health file (read by the daily email)."""
        rec = self.read_health()
        rec["queue"] = counts
        rec["queue_updated"] = int(time.time())
        tmp = self.health_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(rec, indent=1, sort_keys=True))
        os.replace(tmp, self.health_file)

    def album_unavailable_reason(self, album_url: str):
        """Why an album page that is open in the browser has no photos, if the site says so.

        Returns a short reason when the site itself shows the album has nothing to
        download (removed, not published yet, or listed with zero photos), else None
        (a real failure: layout change, logged out, ...). Logged out, the album info
        API answers 400 exactly like an unpublished album does, so a login page or an
        unconfirmed state never counts as "nothing to download".
        """
        try:
            if is_auth_page(self.page.url):
                return None
            page = self.page.evaluate(
                "() => ({h: ((document.querySelector('h1,h2') || {}).innerText || '').trim(),"
                " t: (document.body ? document.body.innerText : '').slice(0, 20000)})"
            )
            if page["h"] == "404":
                return "the album was removed from the site (404)"
            if re.search(r"\bgoes up in\b", page["t"], re.IGNORECASE):
                return "the album is not published yet"
            m = re.search(r"/album/(\d+)(?:/|$)", urlparse(album_url).path)
            if not m:
                return None
            resp = self.page.request.get(f"{self.base_url}/api/get_album_info/{m.group(1)}/",
                                         timeout=self.album_wait_timeout)
            if resp.status == 404:
                return "the album was removed from the site"
            if resp.status == 200:
                info = resp.json()
                if str(info.get("id")) == m.group(1) and info.get("photos") == []:
                    return "the site lists no photos for this album"
        except Exception as e:
            print(f"  Could not check why the album is empty: {e}")
        return None

    # ------------------------------------------------------------------ album index

    @staticmethod
    def album_key(album_url: str) -> str:
        return urlparse(album_url).path.rstrip("/")

    def open_backfill_db(self):
        if self.backfill_db is None:
            from sgbackfill import BackfillDB
            self.backfill_db = BackfillDB(self.backfill_db_file)
        return self.backfill_db

    def load_album_index(self):
        try:
            self.open_backfill_db()
        except Exception as e:
            print(f"Warning: could not open the backfill index ({e})")
        try:
            self.album_index = json.loads(self.album_index_file.read_text())
        except FileNotFoundError:
            self.album_index = {}
        except Exception as e:
            print(f"Warning: could not read album index ({e}); starting a new one.")
            self.album_index = {}

    def save_album_index(self):
        tmp = self.album_index_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.album_index, indent=0, sort_keys=True))
            os.replace(tmp, self.album_index_file)
        except Exception as e:
            print(f"Warning: could not save album index: {e}")

    def list_album_dir(self, album_dir: Path) -> dict:
        """filename -> size for the album directory (one listing call), cleaning stale part files."""
        files = {}
        try:
            with os.scandir(album_dir) as it:
                for entry in it:
                    if not entry.is_file():
                        continue
                    if entry.name.startswith(PART_PREFIX):
                        try:
                            os.unlink(entry.path)
                            print(f"    Removed leftover partial download: {entry.name}")
                        except OSError:
                            pass
                        continue
                    files[entry.name] = entry.stat().st_size
        except FileNotFoundError:
            pass
        return files

    def album_already_complete(self, album_url: str, album_dir: Path) -> bool:
        """True if the album was verified against the site's photo list and its files are still on disk.

        Only the sqlite index counts: a record without the site's photo count (older versions) is not trusted,
        the album is opened and compared once."""
        db = self.backfill_db
        key = self.album_key(album_url)
        if db is None:  # no sqlite index at all (library use): the JSON index is all there is
            names = (self.album_index.get(key) or {}).get("files") or []
        elif not db.is_verified_done(key):
            return False
        else:
            names = db.files_of(key) or []
        if not names:
            return False
        with self.profiler.phase("skip check (album dir listing)"):
            on_disk = self.list_album_dir(album_dir)
        return all(on_disk.get(n, 0) >= MIN_VALID_IMAGE_SIZE for n in names)

    def mark_album_complete(self, album_url: str, filenames: list, expected: int = None, reason: str = None,
                            album_dir: Path = None):
        """Record an album as done (only called once every listed photo is on disk, or the gap has a reason)."""
        key = self.album_key(album_url)
        if album_dir is None:
            album_dir = self.album_dir_for(album_url)
        if self.backfill_db is not None:
            from sgbackfill import verify_album_files
            ok, nbytes, problem = verify_album_files(album_dir, filenames, MIN_PHOTO_BYTES)
            if not ok:
                self.last_album_error = f"verification failed: {problem}"
                print(f"  VERIFY FAILED: {problem}")
                return False
            self.backfill_db.mark_done(key, album_url, filenames, nbytes, expected=expected, reason=reason,
                                       rel_dir=str(album_dir.relative_to(self.download_dir)))
        if not self.backfill_mode:
            self.album_index[key] = {"files": sorted(filenames), "completed": int(time.time())}
            self.save_album_index()
        return True

    def note_outcome(self, album_url: str, status: str, error: str = None, **extra):
        """Remember how an album ended; a failed or short album goes into the retry queue (daily run and backfill)."""
        self.last_outcome = dict(status=status, error=error, **extra)
        if error:
            self.last_album_error = error
        if status in ("short", "failed") and self.backfill_db is not None:
            key = self.album_key(album_url)
            self.backfill_db.ensure_album(key, album_url)
            if status == "failed" and self.backfill_db.state_of(key) == "done":
                return  # a done album the site could not be asked about: the audit looks at it, it stays done
            self.backfill_db.mark_failure(key, error or status, getattr(self, "queue_cfg", self._queue_defaults()), status)
            self.last_outcome["recorded"] = True

    @staticmethod
    def _queue_defaults():
        from sgbackfill import DEFAULTS
        return DEFAULTS

    # ------------------------------------------------------------------ albums

    @staticmethod
    def image_filename(img_url: str, fallback_index: int) -> str:
        filename = img_url.split("/")[-1].split("?")[0] or f"image_{fallback_index}.jpg"
        return re.sub(r'[<>:"/\\|?*]', "_", filename)

    def process_album(self, album_url: str) -> tuple:
        """
        Process a single album: the site's photo list decides what the album consists of; every listed photo
        is downloaded, and the album only counts as done when each of them is on disk (or a shortfall has a
        recorded reason).

        Returns (downloaded_count, auth_failure, opened_page). The outcome (done/short/failed/empty) is left in
        self.last_outcome; failed and short albums are already back in the retry queue when this returns.
        """
        self.last_outcome = None
        self.last_album_error = None
        key = self.album_key(album_url)
        album_dir = self.album_dir_for(album_url)
        print(f"\n  Album: {album_dir.relative_to(self.download_dir)}")
        m = re.search(r"/album/(\d+)", urlparse(album_url).path)
        album_id = m.group(1) if m else None

        if self.skip_completed_albums and self.album_already_complete(album_url, album_dir):
            print("  Already complete on disk (verified against the site's list) - skipped without opening")
            self.profiler.count("albums skipped (index)")
            self.last_outcome = {"status": "done", "skipped": True}
            return (0, False, False)

        # 1. the site's own list of photos
        if album_id is None:
            self.note_outcome(album_url, "failed", "not an album URL")
            return (0, False, True)
        res = self.fetch_album_api(album_id)
        self.profiler.count("albums opened")
        if res is None:
            self.note_outcome(album_url, "failed", "the site's photo list could not be read (site errors)")
            return (0, False, True)
        status, info = res
        if status == 404:
            print("  No images: the album was removed from the site.")
            self.note_outcome(album_url, "empty", "the album was removed from the site")
            return (0, False, False)
        if status != 200 or not isinstance(info, dict):
            # logged out or not published: the page tells which (a login redirect is a failure, not an empty album)
            try:
                page_urls = self.extract_image_urls(album_url)
            except Exception as e:
                self.note_outcome(album_url, "failed", f"{e}")
                return (0, False, True)
            reason = None if page_urls else self.album_unavailable_reason(album_url)
            if reason:
                print(f"  No images: {reason}.")
                self.profiler.count("albums with no photos on the site")
                self.note_outcome(album_url, "empty", reason)
                return (0, False, False)
            self.note_outcome(album_url, "failed", f"the site's photo list answered HTTP {status}; the photo count cannot be checked")
            return (0, False, True)

        plan = self.plan_from_api(info, key)
        entries = plan["entries"]
        if not entries:
            reason = ("the site lists no photos for this album" if plan["total"] == 0
                      else f"none of the {plan['total']} entries of this album has an image file")
            print(f"  No images: {reason}.")
            self.profiler.count("albums with no photos on the site")
            self.note_outcome(album_url, "empty", reason)
            return (0, False, False)
        print(f"  The site lists {plan['total']} photos ({len(entries)} with an image file)")

        if self.placeholder_hash is None:
            self.capture_placeholder_hash(entries[0]["url"].split("?")[0])

        with self.profiler.phase("existing-file check (dir listing)"):
            on_disk = self.list_album_dir(album_dir)

        jobs, skipped = [], 0
        for e in entries:
            save_path = album_dir / e["name"]
            if e["name"] in on_disk:
                if self.is_valid_existing_file(save_path, on_disk[e["name"]]):
                    skipped += 1
                    continue
                print(f"    Replacing corrupted: {e['name']}")
                try:
                    save_path.unlink()
                except OSError:
                    pass
            jobs.append((e["url"], save_path))

        downloaded = failed = placeholders = 0
        spacers, failed_names = [], []
        if jobs:
            self.sync_cookies()
            for _, p in jobs:
                self._download_status.pop(p.name, None)
            with self.profiler.phase("image downloads (wall, per album)"):
                with ThreadPoolExecutor(max_workers=min(self.download_concurrency, len(jobs))) as pool:
                    futures = {pool.submit(self.download_image, u, p): p for u, p in jobs}
                    for fut in as_completed(futures):
                        path = futures[fut]
                        try:
                            success, is_placeholder = fut.result()
                        except Exception as e:
                            success, is_placeholder = False, False
                            print(f"    Error: {path.name}: {e}")
                        if success is None:
                            spacers.append(path.name)  # 1x1 spacer pixel: listed by the site, not a photo
                            print(f"    Skipped spacer image: {path.name}")
                        elif success:
                            downloaded += 1
                            print(f"    Downloaded: {path.name}")
                        elif is_placeholder:
                            placeholders += 1
                            print(f"    AUTH FAILURE: {path.name} (got placeholder image)")
                            if placeholders >= 2:
                                for f in futures:
                                    f.cancel()
                        else:
                            failed += 1
                            failed_names.append(path.name)
                            print(f"    Failed: {path.name}")
            self.profiler.count("images downloaded", downloaded)

        if skipped:
            print(f"  Skipped {skipped} existing files")
            self.profiler.count("images already on disk", skipped)
        print(f"  Downloaded {downloaded} new images")

        if placeholders >= 2:
            print("  Multiple placeholder images detected - session expired!")
            self.last_outcome = {"status": "auth", "error": "placeholder images (session expired?)"}
            return (downloaded, True, True)

        # 2. count and identity: every listed photo must be a file in the album folder
        spacer_set = set(spacers)
        wanted = [e["name"] for e in entries if e["name"] not in spacer_set]
        final = self.list_album_dir(album_dir)
        missing = sorted(n for n in wanted if final.get(n, 0) < MIN_VALID_IMAGE_SIZE)
        reasons = []
        if missing:
            # photos the image server itself says are gone (HTTP 404/410 on repeated attempts) are a recorded shortfall
            gone = [n for n in missing if self._download_status.get(n) in (404, 410)]
            attempts = self.backfill_db.attempts_of(key) if self.backfill_db is not None else 0
            if len(gone) == len(missing) and attempts >= REMOVED_PHOTO_AFTER_ATTEMPTS:
                reasons.append(f"{len(gone)} photo(s) are no longer on the image server (HTTP {self._download_status[gone[0]]})")
                wanted = [n for n in wanted if n not in gone]
                missing = []
        if missing:
            have = len(wanted) - len(missing)
            err = f"{len(missing)} of {len(wanted)} listed photos are missing (site lists {plan['total']})"
            print(f"  INCOMPLETE: {err}")
            self.note_outcome(album_url, "short" if have else "failed", err, have=have, expected=plan["total"])
            return (downloaded, False, True)
        if plan["no_url"]:
            reasons.append(f"{plan['no_url']} listed entr{'y has' if plan['no_url'] == 1 else 'ies have'} no image file (video or removed)")
        if spacers:
            reasons.append(f"{len(spacers)} listed entr{'y is' if len(spacers) == 1 else 'ies are'} 1x1 spacer images, not saved")
        reason = "; ".join(reasons) or None
        if not self.mark_album_complete(album_url, wanted, expected=plan["total"], reason=reason, album_dir=album_dir):
            self.note_outcome(album_url, "failed", self.last_album_error or "verification failed")
            return (downloaded, False, True)
        print(f"  Verified: {len(wanted)} of {plan['total']} listed photos are on disk" + (f" ({reason})" if reason else ""))
        self.last_outcome = {"status": "done", "have": len(wanted), "expected": plan["total"], "reason": reason}
        return (downloaded, False, True)

    # ------------------------------------------------------------------ health guard

    def evaluate_health(self, prev: dict, feed_stats: dict, new_albums: list, failed_albums: int,
                        completed_run: bool, now: float = None) -> dict:
        """Build this run's health record and its warnings (pure: no I/O).

        Catches the ways this scraper has rotted silently: a feed that lists nothing, a
        feed whose count collapses against its own recent history, many runs in a row
        that find nothing new, albums that failed, and runs that stopped early.
        """
        now = time.time() if now is None else now
        prev = prev or {}
        history = [h for h in prev.get("history", []) if isinstance(h, dict)]
        warnings = []
        for feed in self.feeds:
            count = feed_stats.get(feed, 0)
            if count < self.guard_min_feed_albums:
                warnings.append(f"feed '{feed}' ({self.recent_period}) listed {count} albums")
                continue
            past = sorted(h["feeds"][feed] for h in history[-7:]
                          if h.get("period") == self.recent_period and feed in h.get("feeds", {}))
            if past:
                median = past[len(past) // 2]
                if median > 0 and count < self.guard_drop_ratio * median:
                    warnings.append(f"feed '{feed}' listed {count} albums, recent runs listed ~{median}")
        streak = 0 if new_albums else int(prev.get("zero_new_streak", 0)) + 1
        last_new = now if new_albums else prev.get("last_new_album_at")
        if streak >= self.guard_zero_new_runs > 0:
            since = (time.strftime("%Y-%m-%d", time.localtime(last_new)) if last_new else "never")
            warnings.append(f"no new albums in {streak} runs in a row (last new album: {since})")
        if failed_albums:
            warnings.append(f"{failed_albums} album(s) failed to download completely")
        warnings.extend(self.feed_errors)
        if not completed_run:
            warnings.append("run stopped before processing every album")
        entry = {"ts": int(now), "period": self.recent_period, "feeds": dict(feed_stats),
                 "new_albums": len(new_albums)}
        return {
            "last_run": int(now),
            "period": self.recent_period,
            "feeds": dict(feed_stats),
            "albums_listed": sum(feed_stats.values()),
            "new_albums": len(new_albums),
            "new_album_list": list(new_albums)[:200],
            "failed_albums": failed_albums,
            "zero_new_streak": streak,
            "last_new_album_at": int(last_new) if last_new else None,
            "warnings": warnings,
            "ok": not warnings,
            "history": (history + [entry])[-60:],
        }

    def write_health(self, record: dict):
        """Persist the health record (read by the daily email) and print its warnings."""
        try:
            if self.backfill_db is not None:
                record["queue"] = self.backfill_db.queue_counts()
                record["queue_updated"] = int(time.time())
                q = record["queue"]
                if q["short"] or q["failed"] or q["parked"]:
                    print(f"  albums waiting for a retry: {q['short']} short, {q['failed']} failed, {q['parked']} parked")
        except Exception as e:
            print(f"Warning: could not read the retry queue: {e}")
        try:
            tmp = self.health_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(record, indent=1, sort_keys=True))
            os.replace(tmp, self.health_file)
        except Exception as e:
            print(f"Warning: could not write health file: {e}")
        print("\n=== Health check ===")
        print(f"  feeds: {record['feeds']}  new albums: {record['new_albums']}")
        for w in record["warnings"]:
            print(f"  HEALTH WARNING: {w}")
        if record["ok"]:
            print("  OK")

    def read_health(self) -> dict:
        try:
            return json.loads(self.health_file.read_text())
        except Exception:
            return {}

    # ------------------------------------------------------------------ resume state

    def save_state(self, albums: list, current_index: int, total_downloaded: int):
        """Save current progress to state file for resume capability."""
        state = {
            "albums": albums,
            "current_index": current_index,
            "total_downloaded": total_downloaded,
            "timestamp": time.time(),
            "period": self.recent_period,
            "feed_stats": self.feed_stats,
            "new_albums": getattr(self, "_new_albums", []),
            "failed_albums": getattr(self, "_failed_total", 0),
        }
        try:
            with open(self.state_file, "w") as f:
                json.dump(state, f)
        except Exception as e:
            print(f"Warning: Could not save state: {e}")

    def load_state(self) -> dict:
        """Load saved state if it exists."""
        if not self.state_file.exists():
            return None
        try:
            with open(self.state_file, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Could not load state: {e}")
            return None

    def clear_state(self):
        """Remove state file when run completes successfully."""
        try:
            if self.state_file.exists():
                self.state_file.unlink()
        except Exception as e:
            print(f"Warning: Could not remove state file: {e}")

    # ------------------------------------------------------------------ entry points

    def check_login(self) -> bool:
        """Smoke check: log in with the configured account and report the result."""
        self.load_credentials()
        with sync_playwright() as playwright:
            try:
                self.start_browser(playwright)
                ok = self.login()
                print("LOGIN CHECK: OK" if ok else "LOGIN CHECK: FAILED")
                print(self.profiler.summary())
                return bool(ok)
            finally:
                self.stop_browser()

    def bench_downloads(self, album_urls: list, levels: list, dest: Path) -> list:
        """Measure download throughput per concurrency level.

        Level i downloads album ``album_urls[i % len(album_urls)]`` into ``dest``
        (deleted afterwards). Give one album per level: once an album has been
        fetched the CDN edge has it cached, which would flatter later levels.
        """
        self.load_credentials()
        results = []
        with sync_playwright() as playwright:
            try:
                self.start_browser(playwright)
                if not self.login():
                    return results
                for n, level in enumerate(levels):
                    album_url = album_urls[n % len(album_urls)]
                    urls = self.extract_image_urls(album_url)
                    if not urls:
                        print(f"BENCH skip: no images in {album_url}")
                        continue
                    if self.placeholder_hash is None:
                        self.capture_placeholder_hash(urls[0].split("?")[0])
                    self.sync_cookies()
                    target = dest / f"c{level}"
                    target.mkdir(parents=True, exist_ok=True)
                    before_bytes = self.profiler.counters.get("bytes downloaded", 0)
                    before_errs = sum(v for k, v in self.profiler.counters.items() if k.startswith("HTTP "))
                    t = time.time()
                    with ThreadPoolExecutor(max_workers=level) as pool:
                        outcomes = list(pool.map(
                            lambda u: self.download_image(u, target / self.image_filename(u, 0)), urls
                        ))
                    secs = time.time() - t
                    mb = (self.profiler.counters.get("bytes downloaded", 0) - before_bytes) / 1e6
                    ok = sum(1 for s, _ in outcomes if s)
                    errs = sum(v for k, v in self.profiler.counters.items() if k.startswith("HTTP ")) - before_errs
                    print(f"BENCH concurrency={level:3d} ok={ok}/{len(urls)} http_errors={errs} "
                          f"{mb:.1f} MB in {secs:.1f}s = {mb / secs:.1f} MB/s  ({album_url})", flush=True)
                    results.append((level, ok, errs, mb, secs))
                    for f in target.iterdir():
                        f.unlink()
                    target.rmdir()
            finally:
                self.stop_browser()
        return results

    def run(self, album_urls: list = None) -> bool:
        """Main entry point - run the spider.

        Args:
            album_urls: Optional list of specific album URLs to process.
                        If not provided, collects albums from the feeds.

        Returns True when the run was healthy. Feed runs write the health record
        (.sgspider.health.json) that the silent-rot guard and the daily email use.
        """
        print("=" * 60)
        print("SGSpider - Starting")
        print("=" * 60)

        self.load_credentials()
        self.load_album_index()

        saved_state = self.load_state()
        start_index = 0
        total_downloaded = 0
        albums = None
        feed_run = not album_urls
        self._new_albums = []
        self._failed_total = 0
        completed = False

        if saved_state and not album_urls:
            state_age_hours = (time.time() - saved_state.get("timestamp", 0)) / 3600
            if state_age_hours < 24:
                albums = saved_state.get("albums", [])
                start_index = saved_state.get("current_index", 0)
                total_downloaded = saved_state.get("total_downloaded", 0)
                if albums and start_index < len(albums):
                    print("\n=== Resuming from saved state ===")
                    print(f"  State saved {state_age_hours:.1f} hours ago")
                    print(f"  Resuming at album {start_index + 1} of {len(albums)}")
                    print(f"  Previously downloaded: {total_downloaded} images")
                    # The health record describes the run that collected this list.
                    self.recent_period = saved_state.get("period", self.recent_period)
                    self.feed_stats = saved_state.get("feed_stats") or {}
                    self._new_albums = list(saved_state.get("new_albums") or [])
                    self._failed_total = int(saved_state.get("failed_albums") or 0)
                else:
                    albums = None
                    start_index = 0
                    total_downloaded = 0
                    self.clear_state()
            else:
                print(f"\nFound saved state but it's {state_age_hours:.1f} hours old (>24h). Starting fresh.")
                self.clear_state()

        with sync_playwright() as playwright:
            try:
                self.start_browser(playwright)

                if not self.login():
                    print("Failed to log in. Exiting.")
                    self.feed_errors.append("login failed")
                    return self._finish_health(feed_run, completed)

                if albums is None:
                    if album_urls:
                        albums = album_urls
                        print(f"\n=== Processing {len(albums)} Specified Album(s) ===")
                    else:
                        albums = self.collect_album_urls()

                if not albums:
                    print("No albums found. Exiting.")
                    return self._finish_health(feed_run, True)

                if start_index > 0:
                    print(f"\n=== Resuming: Processing albums {start_index + 1} to {len(albums)} ===")
                else:
                    print(f"\n=== Processing {len(albums)} Albums ===")

                failed_albums = 0
                opened_since_restart = 0
                stopped = False
                for i in range(start_index, len(albums)):
                    album_url = albums[i]
                    print(f"\n[{i + 1}/{len(albums)}] {album_url}")
                    key = self.album_key(album_url)
                    was_indexed = key in self.album_index

                    opened = False
                    self.last_outcome = None
                    try:
                        count, auth_failure, opened = self.process_album(album_url)
                        total_downloaded += count
                        if auth_failure:
                            print("  Auth failure detected, attempting re-login...")
                            if self.login():
                                print("  Re-login successful, continuing...")
                                failed_albums = 0
                            else:
                                print("  Re-login failed!")
                                failed_albums += 1
                        else:
                            failed_albums = 0
                    except Exception as e:
                        print(f"  Error processing album: {e}")
                        failed_albums += 1
                        opened = True
                        self.last_outcome = {"status": "failed", "error": f"{type(e).__name__}: {e}"}

                    outcome = self.last_outcome or {}
                    if key in self.album_index and outcome.get("status", "done") == "done":
                        if not was_indexed:
                            self._new_albums.append(key)
                    elif opened:
                        self._failed_total += 1
                        if not outcome.get("recorded") and self.backfill_db is not None and outcome.get("status") != "auth":
                            # an exception inside process_album: still queue the album for a later retry
                            self.backfill_db.ensure_album(key, album_url)
                            if self.backfill_db.state_of(key) != "done":
                                self.backfill_db.mark_failure(key, outcome.get("error") or "error while processing",
                                                              self._queue_defaults(), "failed")

                    if not album_urls:
                        self.save_state(albums, i + 1, total_downloaded)

                    if failed_albums >= 3:
                        print("\nToo many consecutive failures, attempting recovery...")
                        if not self.login():
                            print("Session lost and could not recover. Stopping.")
                            stopped = True
                            break
                        failed_albums = 0

                    if opened:
                        opened_since_restart += 1
                        more_left = i + 1 < len(albums)
                        if (self.browser_restart_interval > 0 and more_left
                                and opened_since_restart >= self.browser_restart_interval):
                            opened_since_restart = 0
                            if not self.restart_browser():
                                print("Browser restart failed, attempting to continue...")
                                if not self.login():
                                    print("Could not recover session. Stopping.")
                                    stopped = True
                                    break
                        elif more_left:
                            self.album_delay()

                completed = not stopped
                if completed:
                    self.clear_state()  # a stopped run keeps its state so the next one resumes

                print("\n" + "=" * 60)
                print(f"{'Finished' if completed else 'Stopped early'}! Downloaded {total_downloaded} images total, "
                      f"{len(self._new_albums)} new album(s).")
                print("=" * 60)
                return self._finish_health(feed_run, completed)
            finally:
                self.stop_browser()
                print(self.profiler.summary())

    def _finish_health(self, feed_run: bool, completed: bool) -> bool:
        if not feed_run:
            return self._failed_total == 0 and completed
        record = self.evaluate_health(self.read_health(), self.feed_stats, self._new_albums,
                                      self._failed_total, completed)
        self.write_health(record)
        return record["ok"]


def run_backfill_cli(spider, mode: str) -> int:
    """--backfill / --backfill-size / --backfill-status (see sgbackfill.py for the exit codes)."""
    from sgbackfill import Backfill, IndexWalkError, EXIT_AUTH, EXIT_TRANSIENT, log
    spider.load_credentials()
    spider.backfill_mode = True
    bf = Backfill(spider)
    bf.load_config()
    spider.queue_cfg = bf.cfg
    if "--limit" in sys.argv:
        bf.limit = int(sys.argv[sys.argv.index("--limit") + 1])
    if mode == "--backfill-status":
        print(bf.progress_line())
        for feed in spider.feeds:
            print(f"feed {feed}: next_offset/done = {bf.db.feed_state(feed)}")
        print("size report:", bf.db.get_meta("size_report"))
        return 0
    if mode == "--backfill-fix-folders":
        bf.fix_shared_folders()
        return 0
    if mode == "--backfill" and not bf.has_work():
        # nothing due: no login, no requests; waiting albums are looked at again by the supervisor later
        bf.write_queue_health()
        code = bf.exit_when_idle()
        if code == 0:
            bf.notify("complete", "backfill complete", bf.progress_line())
        log(f"nothing to do now ({bf.progress_line()})")
        return code
    with sync_playwright() as playwright:
        try:
            spider.start_browser(playwright)
            if not spider.login():
                return bf.auth_stop("login failed")
            return bf.run_size() if mode == "--backfill-size" else bf.run()
        except IndexWalkError as e:
            log(f"index walk problem: {e}")
            return EXIT_TRANSIENT
        finally:
            spider.stop_browser()
            print(spider.profiler.summary())


def main():
    # Acquire exclusive lock to prevent multiple instances
    # --backfill has its own lock so the daily run is never blocked by a long backfill
    backfill_cmd = bool(sys.argv[1:]) and sys.argv[1] in ("--backfill", "--backfill-size", "--backfill-fix-folders")
    lock_file = Path(__file__).parent / (".sgspider.backfill.lock" if backfill_cmd else ".sgspider.lock")
    lock_fp = open(lock_file, "w")
    try:
        fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Error: Another instance of SGSpider is already running.")
        print(f"If this is incorrect, delete the lock file: {lock_file}")
        sys.exit(1)

    def release_lock():
        fcntl.flock(lock_fp, fcntl.LOCK_UN)
        lock_fp.close()
        try:
            lock_file.unlink()
        except OSError:
            pass

    atexit.register(release_lock)

    spider = SGSpider()
    args = sys.argv[1:]
    if args and args[0] == "--check-login":
        # Smoke check: start the browser, log in, and exit (no downloads).
        sys.exit(0 if spider.check_login() else 1)
    if args and args[0] == "--bench-downloads":
        # --bench-downloads <album_url[,album_url...]> [levels, e.g. 4,8,16] [scratch dir]
        if len(args) < 2:
            print("usage: sgspider.py --bench-downloads <album_url[,...]> [4,8,16] [scratch_dir]")
            sys.exit(2)
        levels = [int(x) for x in (args[2] if len(args) > 2 else "4,8,12,16").split(",")]
        dest = Path(args[3] if len(args) > 3 else "/tmp/sgspider-bench")
        sys.exit(0 if spider.bench_downloads(args[1].split(","), levels, dest) else 1)
    if args and args[0] in ("--backfill", "--backfill-size", "--backfill-status", "--backfill-fix-folders"):
        sys.exit(run_backfill_cli(spider, args[0]))
    # If album URLs provided as arguments, use them; otherwise collect from the feeds.
    # Exit 3 = finished but the health guard found a problem (see the log / health file).
    ok = spider.run(args or None)
    sys.exit(0 if ok else 3)


if __name__ == "__main__":
    main()
