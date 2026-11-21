"""
BMS Ticket Watcher — CI/Headless mode for GitHub Actions.

Watches a movie at a specific theatre / screen format on specific dates and
emails you the moment a matching show becomes bookable.

Default watch: Avengers: Doomsday @ Prasads Multiplex (Hyderabad), PCX screen,
17-20 Dec 2026.

Configure via environment variables or edit the CONFIG below.
"""

import os
import re
import sys
import json
import time
import random
from html import escape
from datetime import datetime
from dataclasses import dataclass, field
from urllib.parse import urlparse
import requests

# ──────────────────────────────────────────────────────────────────────
# CONFIGURATION — edit these or set via env vars
# (empty env vars fall back to the defaults, so unset GitHub variables
#  don't blank out the config)
# ──────────────────────────────────────────────────────────────────────
CONFIG = {
    # Seed event URL(s), comma-separated. Sibling formats (PCX, Infinity,
    # 4DX, other languages) are discovered automatically from the API.
    "url": os.getenv("BMS_URL") or (
        "https://in.bookmyshow.com/movies/hyderabad/avengers-doomsday/"
        "buytickets/ET00439706/20261217"
    ),
    # Comma-separated YYYYMMDD
    "dates": os.getenv("BMS_DATES") or "20261217,20261218,20261219,20261220",
    # Theatre name substring(s), comma-separated, empty = all
    "theatre": os.getenv("BMS_THEATRE") or "prasads",
    # Screen/format substring(s), e.g. "pcx", empty = any
    "screen": os.getenv("BMS_SCREEN") or "pcx",
    # e.g. "evening,night", empty = all
    "time_period": os.getenv("BMS_TIME", ""),
}

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_TO_EMAIL = os.getenv("RESEND_TO_EMAIL", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "onboarding@resend.dev")

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
NTFY_SERVER = os.getenv("NTFY_SERVER") or "https://ntfy.sh"

STATE_FILE = os.getenv("BMS_STATE_FILE") or "bms_state.json"

# Corporate proxies / antivirus often re-sign HTTPS traffic with a root cert
# that Python doesn't trust. If the optional `truststore` package is
# installed, use the Windows/macOS system certificate store instead.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

# ──────────────────────────────────────────────────────────────────────
# CONSTANTS
# ──────────────────────────────────────────────────────────────────────
AVAIL_STATUS_MAP = {
    "0": ("SOLD OUT",    "🔴"),
    "1": ("ALMOST FULL", "🟡"),
    "2": ("FILLING FAST", "🟠"),
    "3": ("AVAILABLE",   "🟢"),
}

TIME_PERIODS = {
    "morning":   (600, 1200),
    "afternoon": (1200, 1600),
    "evening":   (1600, 1900),
    "night":     (1900, 2400),
}

REGION_MAP = {
    "chennai":    ("CHEN",   "chennai",    "13.056", "80.206", "tf3"),
    "mumbai":     ("MUMBAI", "mumbai",     "19.076", "72.878", "te7"),
    "delhi-ncr":  ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "delhi":      ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "bengaluru":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "bangalore":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "hyderabad":  ("HYD",    "hyderabad",  "17.385", "78.487", "tep"),
    "kolkata":    ("KOLK",   "kolkata",    "22.573", "88.364", "tun"),
    "pune":       ("PUNE",   "pune",       "18.520", "73.856", "te2"),
    "kochi":      ("KOCH",   "kochi",      "9.932",  "76.267", "t9z"),
}


# ──────────────────────────────────────────────────────────────────────
# DATA
# ──────────────────────────────────────────────────────────────────────
@dataclass
class CatInfo:
    name: str
    price: str
    status: str


@dataclass
class ShowInfo:
    venue_code: str
    venue_name: str
    session_id: str
    date_code: str
    time: str
    time_code: str
    screen_attr: str
    event_code: str = ""
    format_title: str = ""
    avail_status: str = ""
    categories: list[CatInfo] = field(default_factory=list)

    @property
    def key(self):
        return f"{self.venue_code}|{self.session_id}|{self.date_code}"

    @property
    def is_bookable(self):
        """True if at least some seats can still be booked."""
        if self.avail_status != "":
            return self.avail_status != "0"
        if self.categories:
            return any(c.status != "0" for c in self.categories)
        return True


# ──────────────────────────────────────────────────────────────────────
# URL PARSER + REGION RESOLVER
# ──────────────────────────────────────────────────────────────────────
def parse_bms_url(url):
    path = urlparse(url).path.strip("/")
    parts = path.split("/")
    result = {"event_code": None, "date_code": None, "region_slug": None}
    for p in parts:
        if re.match(r"^ET\d{8,}$", p):
            result["event_code"] = p
        elif re.match(r"^\d{8}$", p):
            result["date_code"] = p
    if "movies" in parts:
        idx = parts.index("movies")
        if idx + 1 < len(parts):
            result["region_slug"] = parts[idx + 1]
    return result


def resolve_region(slug):
    key = (slug or "").lower().strip()
    if key in REGION_MAP:
        return REGION_MAP[key]
    return (key.upper()[:6], key, "0", "0", "")


# ──────────────────────────────────────────────────────────────────────
# BMS API
# ──────────────────────────────────────────────────────────────────────
API_URL = (
    "https://in.bookmyshow.com/api/movies-data/v4/"
    "showtimes-by-event/primary-dynamic"
)


def fetch_bms(event_code, date_code, region_code, region_slug,
              lat, lon, geohash):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (
            f"https://in.bookmyshow.com/movies/"
            f"{region_slug}/buytickets/{event_code}/"
        ),
        "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "x-app-code": "WEB",
        "x-region-code": region_code,
        "x-region-slug": region_slug,
        "x-geohash": geohash,
        "x-latitude": lat,
        "x-longitude": lon,
        "x-location-selection": "manual",
        "x-lsid": "",
    }
    params = {
        "eventCode": event_code,
        "dateCode": date_code or "",
        "isDesktop": "true",
        "regionCode": region_code,
        "xLocationShared": "false",
        "memberId": "", "lsId": "", "subCode": "",
        "lat": lat, "lon": lon,
    }
    for attempt in range(2):
        try:
            resp = requests.get(API_URL, headers=headers,
                                params=params, timeout=15)
            if resp.status_code == 200:
                return resp.json()
            print(f"  HTTP {resp.status_code} ({event_code} {date_code})")
        except (requests.RequestException, ValueError) as e:
            print(f"  Request failed ({event_code} {date_code}): {e}")
    return None


# ──────────────────────────────────────────────────────────────────────
# PARSERS
# ──────────────────────────────────────────────────────────────────────
def parse_movie_info(data):
    info = {"name": "Unknown Movie", "language": ""}
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") == "horizontal-text-list":
            for item in w.get("data", []):
                for row in item.get("leftText", {}).get("data", []):
                    for c in row.get("components", []):
                        if "•" in c.get("text", ""):
                            info["language"] = c["text"].strip()
    bs = data.get("data", {}).get("bottomSheetData", {})
    for w in bs.get("format-selector", {}).get("widgets", []):
        if w.get("type") == "vertical-text-list":
            for d in w.get("data", []):
                if d.get("styleId") == "bottomsheet-subtitle":
                    info["name"] = d.get("text", info["name"])
    return info


def parse_format_events(data):
    """Sibling events (other formats / languages) of the same movie.

    Returns {event_code: "Language format-title"}.
    """
    events = {}
    bs = data.get("data", {}).get("bottomSheetData", {})
    for w in bs.get("format-selector", {}).get("widgets", []):
        if w.get("type") != "chip-list":
            continue
        lang = w.get("text", "")
        for chip in w.get("data", []):
            ad = chip.get("cta", {}).get("additionalData", {})
            code = ad.get("eventCode")
            if code:
                events[code] = f"{lang} {chip.get('title', '')}".strip()
    return events


def parse_shows(data, event_code="", format_title=""):
    shows = []
    for w in data.get("data", {}).get("showtimeWidgets", []):
        if w.get("type") != "groupList":
            continue
        for g in w.get("data", []):
            if g.get("type") != "venueGroup":
                continue
            for card in g.get("data", []):
                if card.get("type") != "venue-card":
                    continue
                addl = card.get("additionalData", {})
                vname = addl.get("venueName", "Unknown")
                vcode = addl.get("venueCode", "")

                for st in card.get("showtimes", []):
                    sa = st.get("additionalData", {})
                    date_code = str(
                        sa.get("showDateCode", "")
                        or sa.get("dateCode", "")
                    ).strip()
                    if not date_code and re.match(
                            r"^\d{8}", sa.get("cutOffDateTime", "")):
                        date_code = sa["cutOffDateTime"][:8]

                    show = ShowInfo(
                        venue_code=vcode,
                        venue_name=vname,
                        session_id=str(sa.get("sessionId", "")),
                        date_code=date_code,
                        time=st.get("title", ""),
                        time_code=sa.get("showTimeCode", ""),
                        screen_attr=(st.get("screenAttr", "")
                                     or sa.get("attributes", "")),
                        event_code=event_code,
                        format_title=format_title,
                        avail_status=str(sa.get("availStatus", "")),
                    )
                    for cat in sa.get("categories", []):
                        show.categories.append(CatInfo(
                            name=cat.get("priceDesc", ""),
                            price=cat.get("curPrice", "0"),
                            status=str(cat.get("availStatus", "")),
                        ))
                    shows.append(show)
    return shows


# ──────────────────────────────────────────────────────────────────────
# FILTERING
# ──────────────────────────────────────────────────────────────────────
def _split(value):
    return [k.strip().lower() for k in (value or "").split(",") if k.strip()]


def filter_shows(shows, theatre_filter, screen_filter, time_periods,
                 date_codes):
    kws = _split(theatre_filter)
    screens = _split(screen_filter)
    periods = _split(time_periods)
    dates_set = set(_split(date_codes))
    result = []

    for s in shows:
        if kws and not any(k in s.venue_name.lower() for k in kws):
            continue

        # BMS falls back to another date when the requested one has no
        # shows, so a show without a matching date must be dropped.
        if dates_set and s.date_code not in dates_set:
            continue

        if screens:
            haystack = f"{s.screen_attr} {s.format_title}".lower()
            if not any(k in haystack for k in screens):
                continue

        if periods:
            try:
                tc = int(s.time_code)
            except ValueError:
                tc = 0
            if not any(p in TIME_PERIODS
                       and TIME_PERIODS[p][0] <= tc < TIME_PERIODS[p][1]
                       for p in periods):
                continue

        result.append(s)
    return result


# ──────────────────────────────────────────────────────────────────────
# STATE (so each show only triggers one alert)
# ──────────────────────────────────────────────────────────────────────
def load_state():
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
            if isinstance(state, dict) and isinstance(
                    state.get("watch"), dict):
                return state
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {"watch": {}}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def fmt_date(date_code):
    try:
        return datetime.strptime(date_code, "%Y%m%d").strftime("%a %d %b")
    except ValueError:
        return date_code


def booking_link(region_slug, date_code):
    return (
        f"https://in.bookmyshow.com/cinemas/{region_slug}/"
        f"prasads-multiplex-hyderabad/buytickets/PRHN/{date_code}"
    )


def update_and_detect(state, shows, region_slug):
    """Alert for every matching show that is bookable now but wasn't on the
    previous run (new show, or previously sold out)."""
    watch = state["watch"]
    changes = []
    new_shows = []
    for s in shows:
        was_bookable = watch.get(s.key, {}).get("bookable", False)
        now_bookable = s.is_bookable
        if now_bookable and not was_bookable:
            new_shows.append(s)
            lbl, ico = AVAIL_STATUS_MAP.get(s.avail_status, ("AVAILABLE", "🟢"))
            prices = ", ".join(f"{c.name} ₹{c.price}" for c in s.categories
                               if c.status != "0")
            changes.append(
                f"{ico} NOW BOOKABLE: {s.venue_name} — "
                f"{fmt_date(s.date_code)} {s.time} "
                f"[{s.screen_attr or s.format_title}] ({lbl})"
                f"{' — ' + prices if prices else ''} "
                f"→ {booking_link(region_slug, s.date_code)}"
            )
        watch[s.key] = {
            "bookable": now_bookable,
            "date": s.date_code,
            "time": s.time,
            "venue": s.venue_name,
        }
    return changes, new_shows


# ──────────────────────────────────────────────────────────────────────
# PUSH NOTIFICATION (ntfy)
# ──────────────────────────────────────────────────────────────────────
def send_ntfy(movie_name, new_shows, region_slug):
    topic = NTFY_TOPIC.strip()
    if not topic:
        print("  ⚠️  NTFY_TOPIC not set — skipping push notification.")
        return False

    lines = [
        f"{fmt_date(s.date_code)} {s.time} [{s.screen_attr or s.format_title}]"
        for s in new_shows[:8]
    ]
    if len(new_shows) > 8:
        lines.append(f"+{len(new_shows) - 8} more")

    # JSON publishing keeps UTF-8 titles/emoji intact (HTTP headers don't).
    payload = {
        "topic": topic,
        "title": f"{movie_name}: PCX booking OPEN",
        "message": "\n".join(lines),
        "priority": 5,
        "tags": ["rotating_light", "tickets"],
        "click": booking_link(region_slug, new_shows[0].date_code),
    }
    try:
        resp = requests.post(NTFY_SERVER.rstrip("/") + "/", json=payload,
                             timeout=15)
        if resp.status_code == 200:
            print("  ✅ ntfy push sent")
            return True
        print(f"  ❌ ntfy {resp.status_code}: {resp.text}")
    except requests.RequestException as e:
        print(f"  ❌ ntfy failed: {e}")
    return False


# ──────────────────────────────────────────────────────────────────────
# EMAIL NOTIFICATION (Resend)
# ──────────────────────────────────────────────────────────────────────
def _cat_status_label(status):
    return AVAIL_STATUS_MAP.get(status, ("UNKNOWN", ""))[0]


def send_email(subject, changes, shows, movie_info):
    api_key = RESEND_API_KEY.strip()
    to = RESEND_TO_EMAIL.strip()
    frm = RESEND_FROM_EMAIL.strip() or "onboarding@resend.dev"

    if not api_key or not to:
        print("  ⚠️  RESEND_API_KEY or RESEND_TO_EMAIL not set — "
              "cannot send email.")
        return False

    now_str = datetime.now().strftime("%d %b %Y, %I:%M %p")
    movie_name = movie_info.get("name", "Movie")

    changes_html = ""
    if changes:
        rows = "".join(
            f'<li style="padding:3px 0;font-size:14px;">{escape(c)}</li>'
            for c in changes
        )
        changes_html = f"""
        <h3 style="margin:0 0 8px 0;font-size:15px;font-weight:bold;color:#333;">
            Now bookable
        </h3>
        <ul style="margin:0 0 20px 0;padding-left:20px;line-height:1.6;color:#333;">
            {rows}
        </ul>"""

    venue_groups = {}
    for s in shows:
        venue_groups.setdefault(s.venue_name, []).append(s)

    shows_html = ""
    for vname, vshows in venue_groups.items():
        show_rows = ""
        for s in vshows:
            cats = " | ".join(
                f"{escape(c.name)} Rs.{escape(c.price)} ({_cat_status_label(c.status)})"
                for c in s.categories
            )
            fmt = f" [{escape(s.screen_attr)}]" if s.screen_attr else ""
            show_rows += (
                f'<tr>'
                f'<td style="padding:5px 8px;border-bottom:1px solid #ddd;'
                f'font-size:13px;vertical-align:top;">'
                f'{escape(fmt_date(s.date_code))} {escape(s.time)}{fmt}</td>'
                f'<td style="padding:5px 8px;border-bottom:1px solid #ddd;'
                f'font-size:13px;vertical-align:top;">'
                f'{cats or ("Available" if s.is_bookable else "Sold out")}</td>'
                f'</tr>'
            )

        shows_html += f"""
        <p style="margin:14px 0 4px 0;font-size:14px;font-weight:bold;color:#333;">
            {escape(vname)}
        </p>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <tr style="background:#f5f5f5;">
                <th style="padding:5px 8px;text-align:left;border-bottom:1px solid #ddd;
                           font-weight:bold;">Show</th>
                <th style="padding:5px 8px;text-align:left;border-bottom:1px solid #ddd;
                           font-weight:bold;">Categories</th>
            </tr>
            {show_rows}
        </table>"""

    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px;font-family:Arial,Helvetica,sans-serif;
             font-size:14px;color:#333;background:#fff;">
    <h2 style="margin:0 0 4px 0;font-size:18px;color:#111;">
        BMS Alert: {escape(movie_name)}
    </h2>
    <p style="margin:0 0 20px 0;font-size:13px;color:#666;">
        {escape(now_str)}
    </p>
    <hr style="border:none;border-top:1px solid #ddd;margin:0 0 20px 0;">
    {changes_html}
    <h3 style="margin:0 0 8px 0;font-size:15px;font-weight:bold;color:#333;">
        Matching showtimes
    </h3>
    {shows_html}
    <p style="margin:24px 0 0 0;font-size:12px;color:#999;">
        This is an automated alert from BMS Ticket Notifier.
    </p>
</body>
</html>"""

    plain_lines = [subject, "", f"Checked at: {now_str}", ""]
    if changes:
        plain_lines.append("Now bookable:")
        plain_lines.extend(f"  - {c}" for c in changes)
        plain_lines.append("")
    plain_lines.append("Matching showtimes:")
    for vname, vshows in venue_groups.items():
        plain_lines.append(f"\n{vname}")
        for s in vshows:
            cats = " | ".join(
                f"{c.name} Rs.{c.price} ({_cat_status_label(c.status)})"
                for c in s.categories
            )
            fmt = f" [{s.screen_attr}]" if s.screen_attr else ""
            plain_lines.append(
                f"  {fmt_date(s.date_code)} {s.time}{fmt} - {cats}")
    plain_lines.extend(["", "This is an automated alert from BMS Ticket Notifier."])
    plain = "\n".join(plain_lines)

    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": frm, "to": [to],
                "subject": subject,
                "text": plain, "html": html,
            },
            timeout=15,
        )
        if resp.status_code in (200, 201):
            print(f"  ✅ Email sent to {to}")
            return True
        print(f"  ❌ Resend {resp.status_code}: {resp.text}")
    except requests.RequestException as e:
        print(f"  ❌ Email failed: {e}")
    return False


# ──────────────────────────────────────────────────────────────────────
# ONE CHECK
# ──────────────────────────────────────────────────────────────────────
OK, FETCH_FAILED, NOTIFY_FAILED = "ok", "fetch_failed", "notify_failed"


def _split_urls(value):
    return [u.strip() for u in value.split(",") if u.strip()]


def parse_seeds():
    seeds = []
    for url in _split_urls(CONFIG["url"]):
        parsed = parse_bms_url(url)
        if not parsed["event_code"] or not parsed["region_slug"]:
            print(f"  ❌ Invalid BMS_URL entry: {url}")
            sys.exit(1)
        seeds.append(parsed)
    if not seeds:
        print("  ❌ BMS_URL is empty.")
        sys.exit(1)
    return seeds


def check_once(state, seeds, verbose=True):
    """Fetch, filter, detect and notify once. Mutates `state`.

    Returns (status, matching_shows).
    """
    def log(msg):
        if verbose:
            print(msg)

    region_code, region_slug, lat, lon, geohash = resolve_region(
        seeds[0]["region_slug"])
    date_list = _split(CONFIG["dates"]) or [seeds[0]["date_code"] or ""]

    log(f"  Region: {region_code}  Dates: {date_list}  "
        f"Theatre: {CONFIG['theatre'] or '*'}  "
        f"Screen: {CONFIG['screen'] or '*'}")

    # Events to scan: seeds + sibling formats discovered from the API.
    pending = {p["event_code"]: "" for p in seeds}
    scanned = set()
    all_shows = []
    movie_info = {"name": "Unknown", "language": ""}
    fetched = failed = 0

    while pending:
        event_code, fmt_title = pending.popitem()
        if event_code in scanned:
            continue
        scanned.add(event_code)

        for dc in date_list:
            data = fetch_bms(event_code, dc, region_code,
                             region_slug, lat, lon, geohash)
            if not data:
                failed += 1
                continue
            fetched += 1

            if movie_info["name"] == "Unknown":
                movie_info = parse_movie_info(data)

            for code, title in parse_format_events(data).items():
                if code not in scanned:
                    pending[code] = title
                if code == event_code and not fmt_title:
                    fmt_title = title

            all_shows.extend(parse_shows(data, event_code, fmt_title))

    log(f"  Events scanned: {sorted(scanned)}")

    if not fetched:
        print("  ❌ Could not fetch any data from BookMyShow.")
        return FETCH_FAILED, []
    if failed:
        # A partial fetch is risky: a missing request could look like a
        # disappeared show, and its reappearance would alert twice.
        # update_and_detect only alerts on not-bookable -> bookable, and
        # missing shows are left untouched in state, so this is safe.
        print(f"  ⚠️  {failed} request(s) failed; continuing with partial data.")

    log(f"  🎬 {movie_info['name']}  {movie_info['language']}")

    filtered = filter_shows(
        all_shows,
        CONFIG["theatre"],
        CONFIG["screen"],
        CONFIG["time_period"],
        CONFIG["dates"],
    )
    # The same session can come back from several date queries.
    unique = {s.key: s for s in filtered}
    filtered = sorted(unique.values(),
                      key=lambda s: (s.date_code, s.time_code))
    log(f"  📊 {len(filtered)} matching show(s)")

    # Work on a copy so a failed notification leaves state untouched and
    # the next check retries the alert.
    new_state = json.loads(json.dumps(state))
    changes, new_shows = update_and_detect(new_state, filtered, region_slug)

    if changes:
        print(f"\n  ⚡ {len(changes)} show(s) newly bookable:")
        for c in changes:
            print(f"     {c}")
        # Push first (fastest), then email. Channels are independent.
        pushed = send_ntfy(movie_info["name"], new_shows, region_slug)
        emailed = send_email(
            f"🎟️ BMS: {movie_info['name']} PCX bookable - "
            f"{len(changes)} show(s)",
            changes, filtered, movie_info,
        )
        if not (pushed or emailed):
            print("  ❌ No notification channel succeeded.")
            return NOTIFY_FAILED, filtered
    else:
        log("  ✅ Nothing new.")

    state.clear()
    state.update(new_state)

    if verbose:
        print(f"\n  Current matching shows ({len(filtered)}):")
        for s in filtered:
            status = "BOOKABLE" if s.is_bookable else "sold out"
            print(f"    {s.venue_name} — {fmt_date(s.date_code)} {s.time} "
                  f"[{s.screen_attr or s.format_title}] — {status}")
    return OK, filtered


# ──────────────────────────────────────────────────────────────────────
# SINGLE RUN (GitHub Actions)
# ──────────────────────────────────────────────────────────────────────
def main():
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] BMS Ticket Watcher")
    seeds = parse_seeds()
    state = load_state()
    status, _ = check_once(state, seeds)
    if status == OK:
        save_state(state)
        print("\n  Done.")
    elif status == FETCH_FAILED:
        sys.exit(1)
    else:
        # Alert not delivered: state not saved, so the next run retries.
        sys.exit(1)


# ──────────────────────────────────────────────────────────────────────
# CONTINUOUS WATCH (always-on PC)
# ──────────────────────────────────────────────────────────────────────
def send_status_push(title, message, priority=2, tags=None):
    """Low-key operational push (heartbeat / watcher problems)."""
    topic = NTFY_TOPIC.strip()
    if not topic:
        return False
    try:
        resp = requests.post(
            NTFY_SERVER.rstrip("/") + "/",
            json={"topic": topic, "title": title, "message": message,
                  "priority": priority, "tags": tags or []},
            timeout=15,
        )
        return resp.status_code == 200
    except requests.RequestException as e:
        print(f"  ntfy status push failed: {e}")
        return False


def watch():
    interval = max(15.0, float(os.getenv("BMS_INTERVAL") or 45))
    heartbeat_s = float(os.getenv("BMS_HEARTBEAT_HOURS") or 6) * 3600
    warn_after = int(os.getenv("BMS_WARN_AFTER_FAILURES") or 8)

    seeds = parse_seeds()
    state = load_state()
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] BMS watcher started "
          f"(every ~{interval:.0f}s, heartbeat every "
          f"{heartbeat_s / 3600:g}h). Ctrl+C to stop.")
    print(f"  Theatre: {CONFIG['theatre'] or '*'}  "
          f"Screen: {CONFIG['screen'] or '*'}  Dates: {CONFIG['dates']}")
    send_status_push(
        "BMS watcher started",
        f"Watching {CONFIG['screen'] or 'all'} shows at "
        f"{CONFIG['theatre'] or 'all theatres'} on {CONFIG['dates']}.",
        tags=["eyes"])

    failures = 0
    warned = False
    last_beat = time.monotonic()
    checks = 0
    first = True

    while True:
        stamp = f"{datetime.now():%H:%M:%S}"
        try:
            status, shows = check_once(state, seeds, verbose=first)
        except Exception as e:  # keep the watcher alive no matter what
            print(f"[{stamp}] ❌ Unexpected error: {e!r}")
            status, shows = FETCH_FAILED, []

        if status == OK:
            save_state(state)
            checks += 1
            bookable = sum(1 for s in shows if s.is_bookable)
            print(f"[{stamp}] ok — {len(shows)} matching, "
                  f"{bookable} bookable (check #{checks})")
            if warned:
                send_status_push("BMS watcher recovered",
                                 "Checks are working again.", tags=["ok"])
            failures, warned = 0, False
        else:
            failures += 1
            print(f"[{stamp}] {status} (consecutive failures: {failures})")
            if failures >= warn_after and not warned:
                warned = send_status_push(
                    "BMS watcher is failing",
                    f"{failures} checks in a row failed. BookMyShow may be "
                    f"blocking this network, or the internet is down.",
                    priority=4, tags=["warning"]) or True

        first = False

        if time.monotonic() - last_beat >= heartbeat_s:
            any_open = any(v.get("bookable")
                           for v in state["watch"].values())
            send_status_push(
                "BMS watcher alive",
                f"{checks} successful checks so far. "
                + ("Matching shows are bookable." if any_open
                   else "No matching show is bookable yet."),
                priority=1, tags=["heartbeat"])
            last_beat = time.monotonic()

        # Jitter avoids a fixed pattern; back off while failing.
        delay = interval * random.uniform(0.8, 1.2)
        if failures:
            delay = min(300.0, delay * (2 ** min(failures, 4)))
        time.sleep(delay)


if __name__ == "__main__":
    try:
        if "--watch" in sys.argv or os.getenv("BMS_WATCH") == "1":
            watch()
        else:
            main()
    except KeyboardInterrupt:
        print("\n  Stopped.")
