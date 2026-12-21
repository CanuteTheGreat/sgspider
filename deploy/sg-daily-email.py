"""SG daily email: one random album from the archive, images embedded (the old hotlink bucket is gone).

Sends through the local postfix (relay: Resend). Same sender/recipient as on ollivanders.
Images are attached inline (cid) up to MAX_BYTES so the mail stays deliverable.
"""
import html
import json
import os
import random
import smtplib
import sqlite3
import time
from datetime import datetime
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

BASE_PATH = "/home/canutethegreat/sgspider/suicidegirls/"
HEALTH_FILE = "/home/canutethegreat/sgspider/.sgspider.health.json"
BACKFILL_DB = "/home/canutethegreat/sgspider/.sgspider.backfill.db"
FROM_EMAIL = "sg-daily-email@canutethegreat.com"
EMAIL_TO = "canutethegreat@gmail.com"
MAX_BYTES = 12 * 1024 * 1024
EXTS = (".png", ".jpg", ".jpeg")


def pick_album(base_path):
    albums = []
    for root, dirs, files in os.walk(base_path):
        if any(f.lower().endswith(EXTS) and not f.startswith(".") for f in files):
            albums.append(root)
    return random.choice(albums) if albums else None


def health_banner(max_age_hours=36):
    try:
        with open(HEALTH_FILE) as f:
            h = json.load(f)
        problems = list(h.get("warnings") or [])
        age = (time.time() - float(h.get("last_run") or 0)) / 3600
        if age > max_age_hours:
            problems.append(f"sgspider has not finished a run for {age:.0f} hours")
    except FileNotFoundError:
        problems = ["sgspider health file is missing (has the daily run stopped?)"]
    except Exception as e:
        problems = [f"sgspider health file unreadable: {e}"]
    if not problems:
        return ""
    items = "".join(f"<li>{html.escape(p)}</li>" for p in problems)
    return ('<div style="border:2px solid #c00;background:#fee;padding:8px;margin-bottom:12px">'
            f'<b>sgspider health warning</b><ul>{items}</ul>See /home/canutethegreat/sgspider/log.txt on hacktheplanet.</div>')


def backfill_line():
    try:
        db = sqlite3.connect(f"file:{BACKFILL_DB}?mode=ro", uri=True, timeout=10)
        rows = dict((s, (n, b or 0)) for s, n, b in db.execute("SELECT state, COUNT(*), SUM(bytes) FROM albums GROUP BY state"))
        total = sum(n for n, _ in rows.values())
        done_n, done_b = rows.get("done", (0, 0))
        marker = os.path.exists("/home/canutethegreat/sgspider/.sgspider.backfill.auth_failure")
        return (f"Archive backfill: {done_n}/{total} albums, {done_b/2**30:.1f} GiB"
                + (" - STOPPED: auth failure" if marker else ""))
    except Exception:
        return ""


def main():
    album = pick_album(BASE_PATH)
    if not album:
        print("No albums on disk yet.")
        return
    files = sorted(f for f in os.listdir(album) if f.lower().endswith(EXTS) and not f.startswith("."))
    chosen, used = [], 0
    for f in files:
        size = os.path.getsize(os.path.join(album, f))
        if used + size > MAX_BYTES:
            continue
        chosen.append(f)
        used += size
    rel = os.path.relpath(album, BASE_PATH)
    body = "<html><body>" + health_banner()
    body += f"<p><b>{html.escape(rel)}</b> ({len(chosen)} of {len(files)} images)</p>"
    for i, _ in enumerate(chosen):
        body += f'<p><img src="cid:img{i}" width="400"></p>'
    bf = backfill_line()
    if bf:
        body += f"<p><small>{html.escape(bf)}</small></p>"
    body += "</body></html>"

    msg = MIMEMultipart("related")
    msg["Subject"] = f"SG Daily Email - {datetime.now().strftime('%Y-%m-%d')}"
    msg["From"], msg["To"] = FROM_EMAIL, EMAIL_TO
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(body, "html"))
    msg.attach(alt)
    for i, f in enumerate(chosen):
        with open(os.path.join(album, f), "rb") as fh:
            img = MIMEImage(fh.read())
        img.add_header("Content-ID", f"<img{i}>")
        img.add_header("Content-Disposition", "inline", filename=f)
        msg.attach(img)
    try:
        with smtplib.SMTP("localhost", timeout=60) as server:
            server.sendmail(FROM_EMAIL, [EMAIL_TO], msg.as_string())
        print("Email sent successfully!")
    except Exception as e:
        print("Error sending email: {}".format(e))


if __name__ == "__main__":
    main()
