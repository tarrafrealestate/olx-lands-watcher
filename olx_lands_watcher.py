"""
OLX Lebanon LAND watcher (lands for sale).

Run once an hour (cron / Task Scheduler). Each run:
  1. Opens the newest "Lands for Sale" pages in a real (headless) browser.
  2. Extracts every ad (id, title, price, area, location, link).
  3. Compares against ads already seen (SQLite).
  4. Sends only the NEW ads to your Telegram chat, and appends them to lands.csv.

Setup (uses its OWN Telegram bot, separate from the cars bot):
  pip install playwright requests
  playwright install chromium
  export LAND_TELEGRAM_BOT_TOKEN="123456:ABC..."   # new bot from @BotFather
  export LAND_TELEGRAM_CHAT_ID="123456789"         # your chat id (same as for cars)
  python olx_lands_watcher.py

Dealer / agency ads ARE sent by default (most land ads on OLX are from agencies).

Flags:
  --notify-first   on the very first run, also send the ads that are already listed
  --private-only   only send ads from individuals (skip dealers / agencies)
  --debug          print what was parsed from the first cards

The first run only records existing ads (no spam). Use --notify-first to send them too.
Edit the FILTERS section below to limit price, size or areas.
"""
import csv
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

BASE = "https://www.olx.com.lb"
# Newest first. If OLX changes the sort parameter, adjust here.
LIST_URL = BASE + "/properties/land-for-sale/?sorting=desc-creation&page={page}"
MAX_PAGES = 20           # upper limit; paging stops early once a page has nothing new
PRIVATE_ONLY = "--private-only" in sys.argv  # default: agencies + individuals (most land ads are agencies)
DB_PATH = Path(__file__).with_name("seen_lands.db")
CSV_PATH = Path(__file__).with_name("lands.csv")
AD_LINK = re.compile(r"/ad/[^?#]*-ID(\d+)")

# Separate bot for lands, so it doesn't clash with the cars bot's variables.
TOKEN = os.environ.get("LAND_TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("LAND_TELEGRAM_CHAT_ID", "")

# ---------------- FILTERS (leave as None / empty to accept everything) ----------------
MIN_PRICE = None          # e.g. 50_000      (USD)
MAX_PRICE = None          # e.g. 500_000     (USD)
MIN_AREA = None           # e.g. 500         (m²)
MAX_AREA = None           # e.g. 5_000       (m²)
MAX_PRICE_PER_M2 = None   # e.g. 400         (USD per m²)
# Only send ads whose location contains one of these words (case-insensitive).
# Example: ["Metn", "Keserouan", "Jbeil", "Batroun"]
AREAS = []
# ---------------------------------------------------------------------------------------


def db():
    con = sqlite3.connect(DB_PATH)
    con.execute(
        "CREATE TABLE IF NOT EXISTS ads (id TEXT PRIMARY KEY, title TEXT, url TEXT, first_seen INTEGER)"
    )
    return con


PRICE_LINE = re.compile(r"^(USD|LBP|\$)\s*([\d,\.]+)", re.I)
AREA_LINE = re.compile(r"([\d,\.]+)\s*(SQM|m²|m2|متر مربع)", re.I)
TIME_PART = re.compile(
    r"(\d+\s+(second|minute|hour|day|week|month|year)s?\s+ago|just now|yesterday|منذ.*)$", re.I
)
BUTTONS = {"call", "chat", "whatsapp", "اتصل", "دردشة", "واتساب", "تواصل"}
SKIP_PREFIX = ("featured", "elite", "negotiable", "قابل للتفاوض", "verified", "usd", "lbp", "مميز", "نخبة")


def to_number(s):
    try:
        return float(s.replace(",", ""))
    except (ValueError, AttributeError):
        return None


def is_agency(lines):
    blob = " ".join(lines).lower()
    return (
        "verified business" in blob
        or "حساب عمل موثوق" in blob
        or "real estate" in blob
        or "properties" in blob
        or "عقارات" in blob
    )


def parse_card(lines):
    """Pull price / area / location / posted time out of a card's text lines."""
    price = area = None
    location = posted = ""
    for l in lines:
        m = PRICE_LINE.match(l)
        if m and price is None:
            price = to_number(m.group(2))
            continue
        m = AREA_LINE.search(l)
        if m and area is None and len(l) < 25:
            area = to_number(m.group(1))
            continue
        # Location line looks like "Bsalim, Metn•" or "Bsalim, Metn • 5 hours ago"
        if not location and "," in l and len(l) < 80 and not l.lower().startswith(SKIP_PREFIX):
            parts = [p.strip() for p in l.split("•") if p.strip()]
            if parts:
                location = parts[0]
                if len(parts) > 1:
                    posted = parts[1]
            continue
        if not posted and TIME_PART.search(l) and len(l) < 40:
            posted = l.strip(" •")
    # title: first meaningful line that isn't price/area/badge
    title = next(
        (
            l for l in lines
            if len(l) > 6
            and not l.lower().startswith(SKIP_PREFIX)
            and not PRICE_LINE.match(l)
            and not AREA_LINE.fullmatch(l.strip())
            and l.lower() not in BUTTONS
        ),
        "Land ad",
    )
    return title, price, area, location, posted


def scrape(seen_ids=frozenset()):
    """Return {ad_id: {...}} for the newest pages."""
    ads = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            locale="en-US",
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
        )
        page = ctx.new_page()
        for n in range(1, (MAX_PAGES if seen_ids else 5) + 1):
            try:
                page.goto(LIST_URL.format(page=n), wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(2500)  # let listings render
            except Exception as e:
                print(f"page {n}: load failed ({e})", file=sys.stderr)
                break
            found = 0
            fresh = 0
            for a in page.query_selector_all("a[href*='/ad/']"):
                href = a.get_attribute("href") or ""
                m = AD_LINK.search(href)
                if not m or m.group(1) in ads:
                    continue
                text = a.evaluate(
                    """el => {
                        const c = el.closest('li, article') || el.parentElement;
                        return (c ? c.innerText : el.innerText) || '';
                    }"""
                )
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                title, price, area, location, posted = parse_card(lines)
                url = href if href.startswith("http") else BASE + href
                ad = {
                    "title": title,
                    "url": url,
                    "price": price,
                    "area": area,
                    "location": location,
                    "posted": posted,
                    "agency": is_agency(lines),
                }
                if "--debug" in sys.argv and len(ads) < 10:
                    print("LINES:", lines, "\n  ->", ad)
                ads[m.group(1)] = ad
                found += 1
                if m.group(1) not in seen_ids:
                    fresh += 1
            print(f"page {n}: {found} ads, {fresh} new")
            if found == 0:
                break  # blocked or end of results
            if seen_ids and fresh == 0:
                break  # caught up with what we already have
            time.sleep(2)
        browser.close()
    return ads


def passes_filters(a):
    p, s = a["price"], a["area"]
    if MIN_PRICE is not None and (p is None or p < MIN_PRICE):
        return False
    if MAX_PRICE is not None and (p is None or p > MAX_PRICE):
        return False
    if MIN_AREA is not None and (s is None or s < MIN_AREA):
        return False
    if MAX_AREA is not None and (s is None or s > MAX_AREA):
        return False
    if MAX_PRICE_PER_M2 is not None and (not p or not s or p / s > MAX_PRICE_PER_M2):
        return False
    if AREAS and not any(w.lower() in a["location"].lower() for w in AREAS):
        return False
    if PRIVATE_ONLY and a["agency"]:
        return False
    return True


def fmt(a):
    p, s = a["price"], a["area"]
    bits = []
    bits.append(f"USD {p:,.0f}" if p else "Price on request")
    if s:
        bits.append(f"{s:,.0f} m²")
    if p and s:
        bits.append(f"{p / s:,.0f} $/m²")
    line2 = " · ".join(bits)
    line3 = " · ".join(x for x in (a["location"], a["posted"]) if x)
    return f"🏞️ {a['title']}\n💰 {line2}\n📍 {line3}\n{a['url']}"


def save_csv(new):
    write_header = not CSV_PATH.exists()
    with CSV_PATH.open("a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(["first_seen", "ad_id", "title", "price_usd", "area_m2", "usd_per_m2", "location", "posted", "agency", "url"])
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        for i, a in new.items():
            ppm = round(a["price"] / a["area"]) if a["price"] and a["area"] else ""
            w.writerow([stamp, i, a["title"], a["price"] or "", a["area"] or "", ppm,
                        a["location"], a["posted"], "yes" if a["agency"] else "no", a["url"]])


def telegram(text):
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "false"},
        timeout=30,
    )
    r.raise_for_status()


def main():
    notify_first = "--notify-first" in sys.argv
    if not (TOKEN and CHAT_ID):
        sys.exit("Set LAND_TELEGRAM_BOT_TOKEN and LAND_TELEGRAM_CHAT_ID first.")

    con = db()
    first_run = con.execute("SELECT COUNT(*) FROM ads").fetchone()[0] == 0
    ads = scrape({r[0] for r in con.execute("SELECT id FROM ads")})
    if not ads:
        telegram("⚠️ OLX land watcher: found 0 ads (possibly blocked). Check the script.")
        return

    seen = {r[0] for r in con.execute("SELECT id FROM ads")}
    new = {i: a for i, a in ads.items() if i not in seen}
    now = int(time.time())
    con.executemany(
        "INSERT OR IGNORE INTO ads VALUES (?,?,?,?)",
        [(i, a["title"], a["url"], now) for i, a in new.items()],
    )
    con.commit()
    if new:
        save_csv(new)
    print(f"{len(new)} new ads")

    if first_run and not notify_first:
        telegram(f"✅ OLX land watcher started. Indexed {len(new)} current land ads; you'll get new ones from now on.")
        return

    to_send = [a for a in new.values() if passes_filters(a)]
    print(f"{len(to_send)} to send after filters")
    for a in to_send[:40]:  # cap per run to avoid flooding
        telegram(fmt(a))
        time.sleep(0.5)
    if len(to_send) > 40:
        telegram(f"…and {len(to_send) - 40} more new land ads (see lands.csv).")


if __name__ == "__main__":
    main()
