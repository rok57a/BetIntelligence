"""Bet Intelligence - version 1 (horse racing only).

Reads tips from the sites listed in sources.txt, keeps the picks that appear on
at least MIN_SOURCES different sites, and writes tips.html (with a copy button).

Run:  python tips.py
"""
import html as htmllib
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from string import Template
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# ----------------------------- settings you can change -----------------------
MIN_SOURCES = 2        # a pick must be on at least this many different sites
MIN_PUNTHUB_TIPS = 6   # Punt Hub only counts a runner with at least this many tips
MIN_FORMPICKS_SCORE = 75   # FormPicks only counts a top pick with at least this score
# -----------------------------------------------------------------------------

SYDNEY = ZoneInfo("Australia/Sydney")
HERE = Path(__file__).parent
DEBUG_DIR = HERE / "debug"
HEADERS = {"User-Agent": "Mozilla/5.0 (personal tips tool)"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
NUM_WORDS = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}
# Different sites name some tracks differently. Add a line here when two sites disagree:
# "name one site uses": "name to use instead".
TRACK_ALIASES = {
    "Beaumont": "Newcastle",
    "Sandown-Lakeside": "Sandown",
    "Sandown-Hillside": "Sandown",
}
SITE_NAMES = {
    "mrtab.com.au": "Mr Tab",
    "onthepunt.co.nz": "On The Punt",
    "justhorseracing.com.au": "Just Horse Racing",
    "punthub.com.au": "Punt Hub",
    "formpicks.com": "FormPicks",
}


EXTRA_WARNINGS = []   # warnings a reader wants shown on the page
SITE_NOTES = []       # plain information a reader wants shown on the page (e.g. meetings it found)
JHR_ACTUAL_RACES = set()  # (track, race, day): excludes standalone Best/Next/Value labels from the count


WORDS = {v: k.capitalize() for k, v in NUM_WORDS.items()}


def race_label(n):
    return f"Race {WORDS.get(n, n)}"


class NoTips(Exception):
    """A site was read fine but has no tips for today (yet)."""


@dataclass
class Tip:
    track: str
    race: int
    horse: str
    source: str
    number: str = ""
    time: str = ""   # HHMM, Sydney time
    tag: str = ""    # "mt" / "ph": always show this pick, with the tag after it
    day: int = 0     # 0 = today, 1 = tomorrow
    jhr: str = ""    # Just Horse Racing: "best" (Best Bet) or "next" (Next Best)


# ----------------------------- small helpers ---------------------------------
def fetch(url, **kwargs):
    r = requests.get(url, headers=HEADERS, timeout=30, **kwargs)
    r.raise_for_status()
    return r


def save_debug(name, text):
    DEBUG_DIR.mkdir(exist_ok=True)
    (DEBUG_DIR / name).write_text(text, encoding="utf-8")


def norm(s):
    s = htmllib.unescape(str(s)).lower().replace("\u2019", "'")
    return re.sub(r"[^a-z0-9]+", "", s)


def nice(name):
    return " ".join(w.capitalize() for w in name.split())


ALIAS_NORM = {norm(k): v for k, v in TRACK_ALIASES.items()}


def schedule_time(times, track_norm, race):
    """Start time for a race, tolerating small differences in the track name."""
    track_norm = norm(track_norm)
    if (track_norm, race) in times:
        return times[(track_norm, race)]
    for (k, r), v in times.items():
        if r == race and k and (k in track_norm or track_norm in k):
            return v
    return ""


def display_time(hhmm):
    """Convert stored 24-hour HHMM to the requested 12-hour HMM display."""
    if not re.fullmatch(r"\d{4}", str(hhmm or "")):
        return str(hhmm or "")
    hour, minute = int(hhmm[:2]), hhmm[2:]
    return f"{hour % 12 or 12}{minute}"


def canon_track(raw, tracks):
    """Turn a track name from any site into one agreed spelling (Punt Hub's, where it lists the track)."""
    raw = ALIAS_NORM.get(norm(raw), raw)
    n = norm(raw)
    best = None
    for k in tracks:
        if k and (k in n or n in k) and (best is None or len(k) > len(best)):
            best = k
    return tracks[best] if best else nice(raw)


def site_key(url):
    return urlparse(url).netloc.lower().removeprefix("www.")


def read_sources(path):
    sections, current = {}, None
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections[current] = []
        elif current:
            sections[current].append(line)
    return sections



def render_page(url, wait_for=None, click_more=None, click_tab=None):
    """Load a page in a hidden browser so its JavaScript runs, and return the finished HTML.
    Needs Playwright; without it this falls back to a plain download."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        EXTRA_WARNINGS.append(
            "Playwright is not installed, so pages that need JavaScript can't be read "
            "(run: pip install playwright, then: python -m playwright install chromium)."
        )
        return fetch(url).text

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_context(
                timezone_id="Australia/Sydney",
                locale="en-AU"
            ).new_page()

            page.goto(url, wait_until="domcontentloaded", timeout=45000)

            try:
                if wait_for:
                    page.wait_for_selector(wait_for, timeout=20000)
                else:
                    page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass

            if click_tab:
                clicked = False
                try:
                    tabs = page.get_by_text(click_tab, exact=True)

                    for i in range(tabs.count()):
                        if tabs.nth(i).is_visible():
                            tabs.nth(i).click(timeout=8000)
                            clicked = True
                            break

                    if not clicked:
                        page.get_by_role(
                            "button",
                            name=click_tab,
                            exact=True
                        ).first.click(timeout=8000)
                        clicked = True

                except Exception:
                    pass

                if clicked:
                    try:
                        page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:
                        pass

                    page.wait_for_timeout(3000)

            if click_more:
                pattern = re.compile(click_more, re.I)
                clicks = 0
                stopped_reason = "no more button"

                for _ in range(60):
                    target = None

                    # Retry button lookup because FormPicks can temporarily
                    # remove the button while loading another batch.
                    for attempt in range(5):
                        found = page.get_by_role(
                            "button",
                            name=pattern
                        )

                        if found.count() == 0:
                            found = page.get_by_text(pattern)

                        for i in range(found.count()):
                            candidate = found.nth(i)

                            if candidate.is_visible():
                                target = candidate
                                break

                        if target is not None:
                            break

                        if attempt < 4:
                            page.wait_for_timeout(1000)

                    if target is None:
                        stopped_reason = "no more button after 5 checks"
                        break

                    try:
                        before_text = page.locator("body").inner_text(
                            timeout=5000
                        )
                        before_length = len(before_text)

                        target.click(timeout=8000)
                        clicks += 1

                        # Wait for additional race information.
                        try:
                            page.wait_for_function(
                                """
                                before => document.body &&
                                document.body.innerText.length > before
                                """,
                                arg=before_length,
                                timeout=20000
                            )
                        except Exception:
                            stopped_reason = (
                                "page content did not grow after a click"
                            )
                            break

                    except Exception as err:
                        stopped_reason = (
                            f"pagination click failed ({type(err).__name__})"
                        )
                        break

                else:
                    stopped_reason = "safety limit of 60 clicks reached"

                after_text = page.locator("body").inner_text(timeout=5000)

                race_count = len(
                    re.findall(
                        r"(?im)^Race\s*\d{1,2}\s*$",
                        after_text
                    )
                )

                label = (
                    "FormPicks tomorrow"
                    if click_tab else "FormPicks today"
                )

                if stopped_reason != "no more button after 5 checks":
                    EXTRA_WARNINGS.append(
                        f"{label}: stopped loading more results because "
                        f"{stopped_reason}. Check the saved FormPicks "
                        "debug HTML/text to confirm all races loaded."
                    )

            html = page.content()
            browser.close()
            return html

    except Exception as err:
        EXTRA_WARNINGS.append(
            f"Browser reader failed ({type(err).__name__}: "
            f"{str(err)[:120]}); used a plain download instead."
        )
        return fetch(url).text



def page_lines(url):
    soup = BeautifulSoup(fetch(url).text, "html.parser")
    return [l.strip() for l in soup.get_text("\n", strip=True).split("\n") if l.strip()]


# ----------------------------- Punt Hub: race times --------------------------

def load_schedule():
    """Today's thoroughbred meetings and race start times (Sydney time)."""

    # ---------------------------------------------------------
    # 1. Load Punt Hub racing page for meeting names.
    # ---------------------------------------------------------
    url = "https://punthub.com.au/racing"

    html = render_page(url)
    soup = BeautifulSoup(html, "html.parser")

    lines = [
        l.strip()
        for l in soup.get_text("\n", strip=True).split("\n")
        if l.strip()
    ]

    save_debug("punthub_racing.txt", "\n".join(lines))
    save_debug("punthub_racing.html", html)

    times, tracks = {}, {}
    track, kind = None, None

    states = (
        "NSW", "VIC", "QLD", "SA",
        "WA", "TAS", "NT", "ACT"
    )

    i = 0

    while i < len(lines):
        line = lines[i]

        # Old Punt Hub layout.
        old = re.match(
            r"^([A-Z]{2,3})\s+·\s+"
            r"(thoroughbred|greyhound|harness)\s+·\s+\d+\s+races?$",
            line,
            re.I
        )

        if old and i > 0:
            track = lines[i - 1]
            kind = old.group(2).lower()

            if kind == "thoroughbred":
                tracks[norm(track)] = track

            i += 1
            continue

        # New Punt Hub layout.
        if (
            i + 2 < len(lines)
            and lines[i + 1] in states
            and lines[i + 2].lower()
            in ("thoroughbred", "greyhound", "harness")
        ):
            track = line
            kind = lines[i + 2].lower()

            if kind == "thoroughbred":
                tracks[norm(track)] = track

            i += 3
            continue

        # Retain support for any old-format race times.
        if track and kind == "thoroughbred":
            r = re.match(
                r"^Race\s+(\d+):.*?\u2014\s*"
                r"\d+\s+\w+\s+\d{4},\s*"
                r"(\d{1,2}):(\d{2})\s*(am|pm)",
                line,
                re.I
            )

            if r:
                hour = int(r.group(2)) % 12 + (
                    12 if r.group(4).lower() == "pm" else 0
                )

                times[(norm(track), int(r.group(1)))] = (
                    f"{hour:02d}{r.group(3)}"
                )

        i += 1

    if not tracks:
        raise NoTips("could not find today's race list")

    # ---------------------------------------------------------
    # 2. Load FormPicks for individual race start times.
    # ---------------------------------------------------------
    fp_url = "https://www.formpicks.com/racing"

    try:
        fp_html = render_page(
            fp_url,
            click_more=r"Show\s+\d+\s+more"
        )

        fp_soup = BeautifulSoup(fp_html, "html.parser")

        fp_lines = [
            l.strip()
            for l in fp_soup.get_text("\n", strip=True).split("\n")
            if l.strip()
        ]

        save_debug("formpicks_schedule.txt", "\n".join(fp_lines))
        save_debug("formpicks_schedule.html", fp_html)

        # Match FormPicks meeting names to Punt Hub names.
        track_lookup = {
            norm(name): name
            for name in tracks.values()
        }

        
        found = 0

        i = 0
        while i < len(fp_lines):

            # FormPicks race heading:
            # Race
            # 2
            if (
                fp_lines[i].lower() == "race"
                and i + 1 < len(fp_lines)
                and re.fullmatch(r"\d{1,2}", fp_lines[i + 1])
            ):
                race_no = int(fp_lines[i + 1])

                meeting = None
                race_time = None

                # Meeting, state and time follow the race number.
                for j in range(i + 2, min(i + 7, len(fp_lines))):

                    if (
                        j + 1 < len(fp_lines)
                        and fp_lines[j + 1] in states
                    ):
                        meeting = fp_lines[j].strip()

                    time_match = re.match(
                        r"^(\d{1,2}):(\d{2})\s*(am|pm)$",
                        fp_lines[j],
                        re.I
                    )

                    if time_match:
                        race_time = time_match
                        break

                if meeting and race_time:
                    track_name = track_lookup.get(norm(meeting))

                    if track_name:
                        hour = int(race_time.group(1)) % 12 + (
                            12 if race_time.group(3).lower() == "pm" else 0
                        )

                        hhmm = f"{hour:02d}{race_time.group(2)}"

                        times[(norm(track_name), race_no)] = hhmm
                        found += 1

                i += 2
                continue

            i += 1

    except Exception as err:
        EXTRA_WARNINGS.append(
            f"FormPicks schedule could not be loaded "
            f"({type(err).__name__}: {str(err)[:120]})."
        )

    return times, tracks

    """Today's thoroughbred meetings and race start times (Sydney time)."""
    url = "https://punthub.com.au/racing"

    html = render_page(url)

    soup = BeautifulSoup(html, "html.parser")
    lines = [
        l.strip()
        for l in soup.get_text("\n", strip=True).split("\n")
        if l.strip()
    ]

    save_debug("punthub_racing.txt", "\n".join(lines))
    save_debug("punthub_racing.html", html)

    times, tracks = {}, {}
    track, kind = None, None

    states = (
        "NSW", "VIC", "QLD", "SA",
        "WA", "TAS", "NT", "ACT"
    )

    i = 0

    while i < len(lines):
        line = lines[i]

        # Old layout:
        # Ballina
        # NSW · thoroughbred · 7 races
        old = re.match(
            r"^([A-Z]{2,3})\s+·\s+"
            r"(thoroughbred|greyhound|harness)\s+·\s+\d+\s+races?$",
            line,
            re.I
        )

        if old and i > 0:
            track = lines[i - 1]
            kind = old.group(2).lower()

            if kind == "thoroughbred":
                tracks[norm(track)] = track

            i += 1
            continue

        # New layout:
        # Cairns
        # QLD
        # Thoroughbred
        if (
            i + 2 < len(lines)
            and lines[i + 1] in states
            and lines[i + 2].lower()
            in ("thoroughbred", "greyhound", "harness")
        ):
            track = line
            kind = lines[i + 2].lower()

            if kind == "thoroughbred":
                tracks[norm(track)] = track

            i += 3
            continue

        if not track or kind != "thoroughbred":
            i += 1
            continue

        # Original format: individual race time
        r = re.match(
            r"^Race\s+(\d+):.*?\u2014\s*"
            r"\d+\s+\w+\s+\d{4},\s*"
            r"(\d{1,2}):(\d{2})\s*(am|pm)",
            line,
            re.I
        )

        if r:
            hour = int(r.group(2)) % 12 + (
                12 if r.group(4).lower() == "pm" else 0
            )

            times[(norm(track), int(r.group(1)))] = (
                f"{hour:02d}{r.group(3)}"
            )

            i += 1
            continue

        # New layout: standalone race headings.
        # Individual times are only recorded if the page
        # actually provides a time alongside that race.
        r = re.match(
            r"^R(\d{1,2})(?:\s+.*?(\d{1,2}):(\d{2})\s*(am|pm))?$",
            line,
            re.I
        )

        if r and r.group(2):
            hour = int(r.group(2)) % 12 + (
                12 if r.group(4).lower() == "pm" else 0
            )

            times[(norm(track), int(r.group(1)))] = (
                f"{hour:02d}{r.group(3)}"
            )

        i += 1

    if not tracks:
        raise NoTips("could not find today's race list")

    return times, tracks

    """Today's thoroughbred meetings and race start times (Sydney time)."""
    lines = [
        l.strip()
        for l in BeautifulSoup(
            render_page("https://punthub.com.au/racing"),
            "html.parser"
        ).get_text("\n", strip=True).split("\n")
        if l.strip()
    ]

    save_debug("punthub_racing.txt", "\n".join(lines))

    times, tracks = {}, {}
    track, kind = None, None

    for i, line in enumerate(lines):

        # Original meeting heading format
        heading = re.match(
            r"^([A-Z]{2,3})\s+·\s+(thoroughbred|greyhound|harness)\s+·\s+\d+\s+races?$",
            line,
            re.I
        )

        # New meeting heading format: track / state / code
        if heading and i > 0:
            track = lines[i - 1]
            kind = heading.group(2).lower()

        elif (
            i + 2 < len(lines)
            and lines[i + 1] in ("NSW", "VIC", "QLD", "SA", "WA", "TAS", "NT", "ACT")
            and lines[i + 2].lower() in ("thoroughbred", "greyhound", "harness")
        ):
            track = line
            kind = lines[i + 2].lower()

        else:
            heading = None

        if heading or (
            i + 2 < len(lines)
            and lines[i + 1] in ("NSW", "VIC", "QLD", "SA", "WA", "TAS", "NT", "ACT")
            and lines[i + 2].lower() in ("thoroughbred", "greyhound", "harness")
        ):
            if kind == "thoroughbred":
                tracks[norm(track)] = track
            continue

        if not track or kind != "thoroughbred":
            continue

        # Original format with individual race times
        r = re.match(
            r"^Race\s+(\d+):.*?\u2014\s*\d+\s+\w+\s+\d{4},\s*(\d{1,2}):(\d{2})\s*(am|pm)",
            line,
            re.I
        )

        if r:
            hour = int(r.group(2)) % 12 + (
                12 if r.group(4).lower() == "pm" else 0
            )
            times[(norm(track), int(r.group(1)))] = (
                f"{hour:02d}{r.group(3)}"
            )

    if not tracks:
        raise NoTips("could not find today's race list")

    return times, tracks

    """Today's thoroughbred meetings and race start times (Sydney time)."""
    lines = [
        l.strip()
        for l in BeautifulSoup(
            render_page("https://punthub.com.au/racing"),
            "html.parser"
        ).get_text("\n", strip=True).split("\n")
        if l.strip()
    ]

    save_debug("punthub_racing.txt", "\n".join(lines))

    times, tracks = {}, {}
    track, kind = None, None

    for i, line in enumerate(lines):

        # Original meeting heading format
        heading = re.match(
            r"^([A-Z]{2,3})\s+·\s+(thoroughbred|greyhound|harness)\s+·\s+\d+\s+races?$",
            line,
            re.I
        )

        # New meeting heading format: track / state / code
        if heading and i > 0:
            track = lines[i - 1]
            kind = heading.group(2).lower()

        elif (
            i + 2 < len(lines)
            and lines[i + 1] in ("NSW", "VIC", "QLD", "SA", "WA", "TAS", "NT", "ACT")
            and lines[i + 2].lower() in ("thoroughbred", "greyhound", "harness")
        ):
            track = line
            kind = lines[i + 2].lower()

        else:
            heading = None

        if heading or (
            i + 2 < len(lines)
            and lines[i + 1] in ("NSW", "VIC", "QLD", "SA", "WA", "TAS", "NT", "ACT")
            and lines[i + 2].lower() in ("thoroughbred", "greyhound", "harness")
        ):
            if kind == "thoroughbred":
                tracks[norm(track)] = track
            continue

        if not track or kind != "thoroughbred":
            continue

        # Original format with individual race times
        r = re.match(
            r"^Race\s+(\d+):.*?\u2014\s*\d+\s+\w+\s+\d{4},\s*(\d{1,2}):(\d{2})\s*(am|pm)",
            line,
            re.I
        )

        if r:
            hour = int(r.group(2)) % 12 + (
                12 if r.group(4).lower() == "pm" else 0
            )
            times[(norm(track), int(r.group(1)))] = (
                f"{hour:02d}{r.group(3)}"
            )

    if not tracks:
        raise NoTips("could not find today's race list")

    return times, tracks

# ----------------------------- Punt Hub: most tipped -------------------------
def parse_punthub(url, today, tracks, times):
    """Read Punt Hub's current Most Tipped page, including its ranked-card layout."""
    # Punt Hub now publishes the actual crowd counts on /tips/most-tipped.
    # The older /tips page can show a stale snapshot or a different card layout.
    tips_url = "https://punthub.com.au/tips/most-tipped"

    # Try the ordinary HTTP response first. Some sites serve the data in their
    # server-rendered HTML to normal requests but return only the navigation shell
    # to automated Chromium sessions. If that response has no meeting cards, try
    # the browser-rendered version as a fallback.
    html_text = ""
    http_error = None
    try:
        response_html = fetch(tips_url).text
        if re.search(r"·\s*[A-Z]{2,3}\s*·\s*(?:thoroughbred|harness|greyhound)",
                     BeautifulSoup(response_html, "html.parser").get_text(" ", strip=True), re.I):
            html_text = response_html
        else:
            http_error = "ordinary HTTP response contained no meeting headings"
    except Exception as err:
        http_error = f"ordinary HTTP request failed ({type(err).__name__})"

    if not html_text:
        browser_html = render_page(tips_url)
        browser_text = BeautifulSoup(browser_html, "html.parser").get_text(" ", strip=True)
        if re.search(r"·\s*[A-Z]{2,3}\s*·\s*(?:thoroughbred|harness|greyhound)",
                     browser_text, re.I):
            html_text = browser_html
        else:
            html_text = browser_html
            EXTRA_WARNINGS.append(
                "Punt Hub: neither the ordinary HTTP response nor the browser-rendered page "
                "contained meeting headings. This is a page-data delivery issue, not a "
                "horse-name or tip-count parsing issue. " + (http_error or "")
            )

    save_debug("punthub_tips.html", html_text)
    soup = BeautifulSoup(html_text, "html.parser")
    lines = [l.strip() for l in soup.get_text("\n", strip=True).split("\n") if l.strip()]
    save_debug("punthub_tips.txt", "\n".join(lines))
    tips = []
    matched_rows = 0
    flat = soup.get_text(" ", strip=True)

    def record(track_name, num, name, count, race):
        nonlocal matched_rows
        if int(count) >= MIN_PUNTHUB_TIPS:
            horse = nice(name.strip())
            if horse:
                tips.append(Tip(canon_track(track_name, tracks), int(race), horse, "Punt Hub", num))
                matched_rows += 1

    # Parse each meeting as a block of flattened text. This deliberately avoids
    # relying on HTML line breaks: the current page splits the ranking, runner,
    # tip-count badge and race details across separate nested elements.
    headers = []
    search_from = 0
    for line in lines:
        h = re.fullmatch(
            r"(.+?)\s*·\s*([A-Z]{2,3})\s*·\s*(thoroughbred|greyhound|harness)",
            line, re.I,
        )
        if not h:
            continue
        position = flat.find(line, search_from)
        if position < 0:
            position = flat.find(line)
        if position >= 0:
            headers.append((position, position + len(line), h.group(1).strip(), h.group(3).lower()))
            search_from = position + len(line)
    meeting_headers = len(headers)
    for index, (header_start, header_end, track_name, code) in enumerate(headers):
        if code != "thoroughbred":
            continue
        block_end = headers[index + 1][0] if index + 1 < len(headers) else len(flat)
        block = flat[header_end:block_end]

        # Current layout: "1. 6. Zeffirelli 4 tips · R3". The first
        # number is the list rank; the second is the saddlecloth number.
        ranked_rows = list(re.finditer(
            r"(?:^|\s)\d+\.\s+(\d{1,2})\.\s*(.+?)\s*(\d+)\s+tips?\s*·\s*R(\d{1,2})\b",
            block, re.I,
        ))
        for row in ranked_rows:
            record(track_name, row.group(1), row.group(2), row.group(3), row.group(4))

        # Older layout has no separate ranking prefix. Only use this fallback
        # when the meeting block contained no ranked rows.
        if not ranked_rows:
            for row in re.finditer(
                r"(?:^|\s)(\d{1,2})\.\s*(.+?)\s*(\d+)\s+tips?\s*·\s*R(\d{1,2})\b",
                block, re.I,
            ):
                record(track_name, row.group(1), row.group(2), row.group(3), row.group(4))

    # Last-resort compatibility parser for older pages where meeting and runner
    # details are emitted as separate text lines rather than one flattened block.
    if matched_rows == 0:
        track, kind, pending = None, None, None
        for i, line in enumerate(lines):
            h = re.match(r"^(.+?)\s*·\s*[A-Z]{2,3}\s*·\s*(thoroughbred|greyhound|harness)\s*$", line, re.I)
            if h:
                track, kind, pending = h.group(1).strip(), h.group(2).lower(), None
                continue
            h2 = re.match(r"^[A-Z]{2,3}\s*·\s*(thoroughbred|greyhound|harness)\b", line, re.I)
            if h2 and i > 0:
                track, kind, pending = lines[i - 1], h2.group(1).lower(), None
                continue
            if kind != "thoroughbred" or not track:
                continue
            ranked = re.match(
                r"^\d+\.\s+(\d{1,2})\.\s*(.+?)\s*(\d+)\s+tips?\s*·\s*R(\d{1,2})\b",
                line, re.I,
            )
            one = re.match(
                r"^(\d{1,2})\.\s*(.+?)\s*(\d+)\s+tips?\s*·\s*R(\d{1,2})\b",
                line, re.I,
            )
            row = ranked or one
            if row:
                record(track, row.group(1), row.group(2), row.group(3), row.group(4))
                pending = None
                continue
            item = re.match(r"^(?:\d+\.\s+)?(\d{1,2})\.\s+(.+?)\s*$", line)
            if item:
                pending = (item.group(1), item.group(2))
                continue
            second = re.match(r"^(\d+)\s+tips?\s*·\s*R(\d{1,2})\b", line, re.I)
            if second and pending:
                record(track, pending[0], pending[1], second.group(1), second.group(2))
                pending = None

    # Best of the Day is a separate signal and is still retained independently.
    best = parse_best_cards(soup, tracks)
    if not best:
        try:
            best_html = render_page("https://punthub.com.au/best-of-the-day", wait_for='[data-testid="card-best-of-day"]')
            save_debug("punthub_best_of_day.html", best_html)
            best = parse_best_cards(BeautifulSoup(best_html, "html.parser"), tracks)
        except Exception:
            best = []
    if not best:
        found = find_best_of_day(lines, tracks)
        best = [found] if found else []
    tips += best

    SITE_NOTES.append(
        f"Punt Hub: found {meeting_headers} meeting heading(s), "
        f"{matched_rows} thoroughbred runner(s) with {MIN_PUNTHUB_TIPS}+ tips."
    )
    if not best:
        EXTRA_WARNINGS.append("Punt Hub: no 'best of the day' found on the page.")
    if not tips:
        raise NoTips(
            f"no thoroughbred runner with {MIN_PUNTHUB_TIPS}+ tips and no best of the day "
            f"was parsed from Punt Hub's Most Tipped page"
        )
    return tips

def parse_best_cards(soup, tracks):
    """Parse Punt Hub's current Best of the Day card, excluding ValueBet."""
    out = []

    section = soup.find(
        "section",
        attrs={"aria-labelledby": "today-pick-heading"}
    )

    if not section:
        return out

    for link in section.find_all("a", href=True):

        # Ignore ValueBet selections.
        if "valuebet" in link.get_text(" ", strip=True).lower():
            continue

        paragraphs = link.find_all("p")

        if len(paragraphs) < 2:
            continue

        name_text = paragraphs[0].get_text(" ", strip=True)
        info_text = paragraphs[1].get_text(" ", strip=True)

        m = re.match(r"(\d{1,2})\.\s*(.+)", name_text)
        r = re.search(r"(.+?)\s*·\s*R(\d{1,2})", info_text)

        if not (m and r):
            continue

        track = r.group(1).strip()
        race = int(r.group(2))

        hhmm = ""

        out.append(
            Tip(
                canon_track(track, tracks),
                race,
                nice(m.group(2).strip()),
                "Punt Hub",
                m.group(1),
                hhmm,
                tag="ph"
            )
        )

    return out

    """Punt Hub 'Best of the Day' card: <section id="best-of-day"> ... 11. Tennessee River ... Tuncurry · R2 · 2:25 pm"""
    out = []
    section = soup.find(id="best-of-day") or soup
    for card in section.select('[data-testid="card-best-of-day"]'):
        name = card.find("strong")
        info = card.select_one(".tips-botd-race")
        if not (name and info):
            continue
        m = re.match(r"(\d{1,2})\.\s*(.+)", name.get_text(" ", strip=True))
        parts = [x.strip() for x in info.get_text(" ", strip=True).split("\u00b7")]
        r = re.search(r"R(\d{1,2})", parts[1]) if len(parts) > 1 else None
        if not (m and r and parts[0]):
            continue
        hhmm = ""
        t = re.search(r"(\d{1,2}):(\d{2})\s*(am|pm)", parts[2], re.I) if len(parts) > 2 else None
        if t:
            hhmm = f"{int(t.group(1)) % 12 + (12 if t.group(3).lower() == 'pm' else 0):02d}{t.group(2)}"
        out.append(Tip(canon_track(parts[0], tracks), int(r.group(1)), nice(m.group(2).strip()),
                       "Punt Hub", m.group(1), hhmm, tag="ph"))
    return out


def find_best_of_day(lines, tracks):
    """Punt Hub's 'best of the day' section -> a tip tagged ph (track/race may be filled in later)."""
    for i, line in enumerate(lines):
        if not re.search(r"best\s+of\s+(the\s+)?day", line, re.I):
            continue
        for j in range(i, min(i + 8, len(lines))):
            m = re.search(r"(\d{1,2})\.\s*([A-Za-z][A-Za-z0-9'\u2019.\- ]{1,40})", lines[j])
            if not m:
                continue
            horse = nice(m.group(2).strip())
            track, race = "", 0
            for k in range(max(i, j - 2), min(j + 5, len(lines))):
                text = lines[k].lower()
                if not track:
                    for key, display in tracks.items():
                        if re.search(rf"\b{re.escape(display.lower())}\b", text):
                            track = display
                            break
                r = re.search(r"\bR(\d{1,2})\b|\bRace\s+(\d{1,2})\b", lines[k])
                if r and not race:
                    race = int(r.group(1) or r.group(2))
            return Tip(track, race, horse, "Punt Hub", m.group(1), tag="ph")
    return None


# ----------------------------- On The Punt (official JSON feed) --------------
def flatten(obj, prefix=""):
    out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.update(flatten(v, f"{prefix}{k}."))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.update(flatten(v, f"{prefix}{i}."))
    else:
        out[prefix.rstrip(".")] = obj
    return out


def pick(flat, *groups):
    for g in groups:
        for key, val in flat.items():
            k = key.lower().replace("_", "")
            if all(n in k for n in g) and isinstance(val, (str, int)) and val != "":
                return val
    return None


def parse_onthepunt(url, today, tracks, times):
    tips, seen_confidence, seen_items = [], False, False
    for offset in (0, 1):   # today, then tomorrow
        day = today + timedelta(days=offset)
        try:
            data = fetch("https://www.onthepunt.co.nz/api/races", params={"date": day.isoformat()}).json()
        except Exception:
            if offset == 0:
                raise
            continue
        save_debug("onthepunt.json" if offset == 0 else "onthepunt_tomorrow.json", json.dumps(data, indent=1)[:300000])
        items = data
        if isinstance(data, dict):
            items = next((v for v in data.values() if isinstance(v, list)), [])
        seen_items = seen_items or bool(items)
        for it in items:
            flat = flatten(it)
            track = pick(flat, ["meeting", "name"], ["track"], ["venue"], ["course"], ["meeting"])
            race = pick(flat, ["racenumber"], ["raceno"], ["race", "number"])
            horse = pick(flat, ["horse", "name"], ["runner", "name"], ["selection", "name"], ["selected", "name"])
            num = pick(flat, ["horse", "number"], ["runner", "number"], ["selection", "number"], ["tabno"], ["saddlecloth"])
            start = pick(flat, ["start", "time"], ["starttime"], ["advertised"], ["jump"])
            race_digits = re.search(r"\d+", str(race or ""))
            if not (track and horse and race_digits):
                continue
            confidence = pick(flat, ["confidence"])
            if confidence is not None:
                seen_confidence = True
            if not re.search(r"medium|high", str(confidence or ""), re.I):
                continue
            hhmm = ""
            try:
                hhmm = datetime.fromisoformat(str(start).replace("Z", "+00:00")).astimezone(SYDNEY).strftime("%H%M")
            except (ValueError, TypeError):
                pass
            tips.append(Tip(canon_track(str(track), tracks), int(race_digits.group()), nice(str(horse)),
                            "On The Punt", str(num or ""), hhmm, day=offset))
    if not tips:
        if seen_items and not seen_confidence:
            raise NoTips("no confidence field found in the feed - send me debug/onthepunt.json")
        raise NoTips("no medium or high confidence tips for today or tomorrow")
    return tips


# ----------------------------- Mr Tab ----------------------------------------
def parse_mrtab(url, today, tracks, times):
    text = BeautifulSoup(fetch(url).text, "html.parser").get_text("\n")
    save_debug("mrtab.txt", text)
    head = re.compile(rf"TIPS\s*[\u2013\u2014-]\s*{MONTHS[today.month - 1]}\s+{today.day}(?:ST|ND|RD|TH)?\b", re.I)
    any_head = re.compile(r"TIPS\s*[\u2013\u2014-]\s*[A-Z]+\s+\d+", re.I)
    token = re.compile(r"([A-Z][A-Z .'\u2019-]{2,}):|RACE\s+(\d+)|(\d{1,2})\s*\.\s*([A-Za-z'\u2019 .-]+?)\s+\$\d")
    tips, matched = [], False
    for m in head.finditer(text):
        matched = True
        nxt = any_head.search(text, m.end())
        seg = text[m.end(): nxt.start() if nxt else m.end() + 4000]
        track = race = None
        toks = list(token.finditer(seg))
        for n, t in enumerate(toks):
            if t.group(1):
                track = t.group(1).strip()
            elif t.group(2):
                race = int(t.group(2))
            elif track and race:
                end = toks[n + 1].start() if n + 1 < len(toks) else len(seg)
                is_best = "BEST BET" in seg[t.end(): end][:40].upper()
                tips.append(Tip(canon_track(track, tracks), race, nice(t.group(4).strip()), "Mr Tab",
                                t.group(3), tag="mt" if is_best else ""))
    if not matched:
        raise NoTips("no post for today yet")
    if not tips:
        raise NoTips("today's post found but no picks read - send me debug/mrtab.txt")
    return tips


# ----------------------------- Just Horse Racing -----------------------------
STOP_WORDS = {"Best", "Long", "Next", "Roughie", "Value", "Quaddie", "Race", "Bet", "Tips",
              "Early", "Mail", "Back", "Each", "Eachway", "Top"}
SMALL_WORDS = {"of", "the", "de", "la", "van", "von", "du", "le", "and", "in", "on"}


def clean_horse_name(text):
    words = []
    for w in text.split():
        bare = w.strip(".,;:!?()")
        if bare in STOP_WORDS:
            break
        if not (bare[:1].isupper() or bare[:1] in "'\u2019" or bare.lower() in SMALL_WORDS or bare[:1].isdigit()):
            break
        words.append(bare)
        if w[-1] in ".,;:!?)" or len(words) >= 5:
            break
    return " ".join(words)


def parse_jhr(url, today, tracks, times):
    """Read today's/tomorrow's JHR meeting articles and their race-by-race picks."""
    from urllib.parse import urljoin

    index = BeautifulSoup(fetch(url).text, "html.parser")
    links = []

    now = datetime.now(SYDNEY)

    # Only load tomorrow's JHR articles from 10pm Sydney time.
    days_to_load = [1] if now.hour >= 22 else [0]

    for offset in days_to_load:
        d = today + timedelta(days=offset)
        # Match the date in the article URL (the usual WordPress format), title,
        # or visible link text. Keep the check scoped to /tips/ articles.
        url_date = re.compile(
            rf"(?<!\d)0?{d.day}-0?{d.month}-{d.year}(?!\d)", re.I
        )
        title_date = re.compile(
            rf"(?<!\d)0?{d.day}/0?{d.month}/{d.year}(?!\d)", re.I
        )
        for a in index.find_all("a", href=True):
            href = urljoin(url, a["href"])
            if "/tips/" not in urlparse(href).path:
                continue
            if any(existing_day == offset and existing_url == href for existing_day, existing_url in links):
                continue
            label = " ".join((a.get("title", ""), a.get_text(" ", strip=True)))
            if url_date.search(urlparse(href).path) or title_date.search(label):
                links.append((offset, href))

    if not links:
        raise NoTips("no meetings listed for today or tomorrow yet")

    tips = []
    race_word = "|".join(NUM_WORDS)
    # A race is counted only when the line itself begins with the word Race
    # followed by a valid number/name. Selection labels such as Best Bet,
    # Next Best and Value Bet are deliberately not race headings.
    race_line = re.compile(
    rf"^Race\s+({race_word}|\d{{1,2}})(?:(?:\s*:\s*|\s+)(.*))?$", re.I
    )
    number_name = re.compile(r"^(?:Number\s+)?(\d{1,2})\s+(.+)$", re.I)

    for n, (day, link) in enumerate(links):
        path_parts = [part for part in urlparse(link).path.split("/") if part]
        slug = path_parts[path_parts.index("tips") + 1] if "tips" in path_parts else "jhr-article"
        page = fetch(link).text
        if n == 0:
            save_debug("justhorseracing_sample.html", page)
        debug_name = f"justhorseracing_{slug[:50]}.html"
        save_debug(debug_name, page)

        # The article title/slug gives the meeting name. Newcastle articles are
        # commonly titled "Newcastle" while the body calls the venue Beaumont Newcastle.
        track_slug = re.sub(r"-horse-racing.*$", "", slug)
        track = canon_track(track_slug.replace("-", " "), tracks)

        lines = [
            line.strip()
            for line in BeautifulSoup(page, "html.parser").get_text("\n").split("\n")
            if line.strip()
        ]
        found, flags = [], {}
        race_numbers_seen = set()

        # Read the standard "Race One: 2 Horse Name" format, and the older
        # "Race One Number 2 Horse Name" format. Also allow the horse on next line.
        pending_race = None
        for i, line in enumerate(lines):
            flag = None
            # These are named selections, not race headings. Do not let a race
            # reference embedded in one of these labels inflate the race count.
            if re.match(r"^(?:BEST BET|NEXT BEST|VALUE BET)\b", line, re.I):
                flag = re.match(r"^(BEST BET|NEXT BEST)\s*:\s*(.*)$", line, re.I)
                if not flag:
                    continue
            if flag:
                flag_text = flag.group(2)
                if not flag_text and i + 1 < len(lines):
                    flag_text = lines[i + 1]
                fm = re.match(
                    rf"Race\s+({race_word}|\d{{1,2}})\s+Number\s+(\d{{1,2}})\s+(.+)",
                    flag_text, re.I
                )
                if fm:
                    word = fm.group(1).lower()
                    race_no = NUM_WORDS.get(word) or (int(word) if word.isdigit() else None)
                    horse = clean_horse_name(fm.group(3))
                    if race_no and horse:
                        flags[(race_no, norm(horse))] = (
                            "best" if flag.group(1).upper() == "BEST BET" else "next",
                            fm.group(2), horse
                        )
                continue

            rm = race_line.match(line)
            if rm:
                word = rm.group(1).lower()
                race_no = NUM_WORDS.get(word) or (int(word) if word.isdigit() else None)
                rest = rm.group(2).strip()
                if race_no:
                    race_numbers_seen.add(race_no)
                    if rest:
                        pick = number_name.match(rest)
                        if pick:
                            horse = clean_horse_name(pick.group(2))
                            if horse:
                                found.append(Tip(track, race_no, nice(horse),
                                                 "Just Horse Racing", pick.group(1), day=day))
                    else:
                        pending_race = race_no
                continue

            if pending_race is not None:
                pick = number_name.match(line)
                if pick:
                    horse = clean_horse_name(pick.group(2))
                    if horse:
                        found.append(Tip(track, pending_race, nice(horse),
                                         "Just Horse Racing", pick.group(1), day=day))
                pending_race = None

        used = set()
        for tip in found:
            key = (tip.race, norm(tip.horse))
            if key in flags:
                tip.jhr = flags[key][0]
                used.add(key)
            # Count each actual race once. Best/Next/Value labels are not
            # separate race picks and must not inflate the JHR site total.
            JHR_ACTUAL_RACES.add((norm(tip.track), tip.race, day))
        for key, (kind, number, horse) in flags.items():
            if key not in used:
                found.append(Tip(
                    track, key[0], nice(horse), "Just Horse Racing",
                    number, day=day, jhr=kind))

        when = " (tomorrow)" if day else ""

        if not found:
            EXTRA_WARNINGS.append(
                f"Just Horse Racing: the {track}{when} article was found but no picks "
                f"could be read - send me debug/{debug_name}."
            )
        tips += found

    if not tips:
        raise NoTips("meetings found but no picks read - send me debug/justhorseracing_sample.html")
    return tips


# ----------------------------- FormPicks (needs the browser reader) ----------
STATE_END = re.compile(r"(NSW|VIC|QLD|SA|WA|TAS|NT|ACT)$")

def formpicks_from_lines(lines, tracks):
    """Extract race times independently of whether the top pick meets the score threshold."""
    heads = []
    for i, line in enumerate(lines):
        m = re.match(r"^Race\s*(\d{1,2})$", line)
        if m:
            heads.append((i, int(m.group(1)), 1))
        elif line == "Race" and i + 1 < len(lines) and re.match(r"^\d{1,2}$", lines[i + 1]):
            heads.append((i, int(lines[i + 1]), 2))

    out = []

    for n, (start, race, skip) in enumerate(heads):
        block = lines[
            start + skip:
            heads[n + 1][0] if n + 1 < len(heads) else len(lines)
        ]

        # Extract the race time independently of the pick score.
        t_idx = next(
            (k for k, l in enumerate(block)
             if re.match(r"^\d{1,2}:\d{2}\s*[ap]m$", l, re.I)),
            None
        )

        if t_idx is None:
            continue

        tm = re.match(
            r"(\d{1,2}):(\d{2})\s*([ap])m",
            block[t_idx],
            re.I
        )

        hhmm = (
            f"{int(tm.group(1)) % 12 + (12 if tm.group(3).lower() == 'p' else 0):02d}"
            f"{tm.group(2)}"
        )

        # Find the top pick's score.
        d_idx, score = None, None

        for k, l in enumerate(block):
            merged = re.fullmatch(r"(\d{1,3})\s*Score", l)

            if merged:
                d_idx, score = k, int(merged.group(1))
                break

            if l == "Score" and k >= 1 and re.fullmatch(r"\d{1,3}", block[k - 1]):
                d_idx, score = k - 1, int(block[k - 1])
                break

        # No qualifying pick: the race time has still been extracted.
        if d_idx is None or d_idx < 2:
            continue

        horse_idx = d_idx - 2

        if not re.match(r"^[JT]\s|\u00b7", block[d_idx - 1]):
            horse_idx = d_idx - 1

        if horse_idx <= t_idx:
            continue

        track = STATE_END.sub(
            "", "".join(block[:t_idx]).strip()
        ).strip()

        horse = block[horse_idx].strip()

        if track and horse:
            out.append((
                Tip(
                    canon_track(track, tracks),
                    race,
                    nice(horse),
                    "FormPicks",
                    "",
                    hhmm
                ),
                score
            ))

    return out

def parse_formpicks(url, today, tracks, times):
    tips, today_keys = [], set()
    now = datetime.now(SYDNEY)
    tabs = [(1, "Tomorrow")] if now.hour >= 22 else [(0, None)]

    for offset, tab in tabs:
        html_text = render_page(
            url,
            "text=Past performance is not indicative",
            click_more=r"^Show \d+ more",
            click_tab=tab
        )
        suffix = "" if offset == 0 else "_tomorrow"
        save_debug(f"formpicks{suffix}.html", html_text)
        soup = BeautifulSoup(html_text, "html.parser")
        lines = [l.strip() for l in soup.get_text("\n", strip=True).split("\n") if l.strip()]
        save_debug(f"formpicks{suffix}.txt", "\n".join(lines))

        # Read all race times independently of the qualifying selections.
        heads = []
        for i, line in enumerate(lines):
            m = re.match(r"^Race\s*(\d{1,2})$", line)
            if m:
                heads.append((i, int(m.group(1)), 1))
            elif line == "Race" and i + 1 < len(lines) and re.match(r"^\d{1,2}$", lines[i + 1]):
                heads.append((i, int(lines[i + 1]), 2))

        for n, (start, race, skip) in enumerate(heads):
            block = lines[start + skip: heads[n + 1][0] if n + 1 < len(heads) else len(lines)]
            t_idx = next(
                (k for k, l in enumerate(block)
                 if re.match(r"^\d{1,2}:\d{2}\s*[ap]m$", l, re.I)),
                None
            )
            if t_idx is None or t_idx == 0:
                continue

            track = STATE_END.sub("", "".join(block[:t_idx]).strip()).strip()
            tm = re.match(r"(\d{1,2}):(\d{2})\s*([ap])m", block[t_idx], re.I)

            if track and tm:
                hhmm = f"{int(tm.group(1)) % 12 + (12 if tm.group(3).lower() == 'p' else 0):02d}{tm.group(2)}"
                track_key = norm(canon_track(track, tracks))
                times[(track_key, race)] = hhmm

        # Existing selection and score processing remains unchanged.
        scored = formpicks_from_lines(lines, tracks)

        if not scored:
            if offset == 0:
                raise NoTips("no races read (the page needs the browser reader; if Playwright is working, "
                             "send me debug/formpicks.txt)")
            continue

        keys = {(t.track, t.race, t.horse) for t, _ in scored}
        if offset == 0:
            today_keys = keys
        elif len(keys & today_keys) >= 0.5 * len(keys):
            EXTRA_WARNINGS.append("FormPicks: the page still showed today's races after clicking Tomorrow, "
                                  "so tomorrow was skipped.")
            continue

        if all(score is None for _, score in scored):
            if offset == 0:
                raise NoTips("races found but no scores could be read - send me debug/formpicks.txt")
            continue

        for t, score in scored:
            if score is not None and score >= MIN_FORMPICKS_SCORE:
                t.day = offset
                tips.append(t)

    if not tips:
        raise NoTips(f"no top pick with a score of {MIN_FORMPICKS_SCORE}+ right now")

    return tips


PARSERS = {
    "onthepunt.co.nz": parse_onthepunt,
    "mrtab.com.au": parse_mrtab,
    "justhorseracing.com.au": parse_jhr,
    "punthub.com.au": parse_punthub,
    "formpicks.com": parse_formpicks,
}


# ----------------------------- matching and output ---------------------------
def find_common(tips, times, tracks):
    names = {}
    for t in tips:
        names.setdefault(norm(t.track), t.track)
    canon = {n: max([m for m in names if m != n and n in m] or [n], key=len) for n in names}
    groups = defaultdict(list)
    for t in tips:
        groups[(canon[norm(t.track)], t.race, norm(t.horse))].append(t)
    # Underline eligibility is checked against Just Horse Racing selections
    # for the same runner, track and race.
    jhr_index = [t for t in tips if t.source == "Just Horse Racing"]

    def appears_in_jhr(track_key, race, horse_key):
        return any(
            canon.get(norm(jt.track), norm(jt.track)) == track_key
            and jt.race == race
            and norm(jt.horse) == horse_key
            for jt in jhr_index
        )

    # Keep a race-level time index as a fallback. Some sources publish a
    # race time on one runner but omit it on another runner from that same race.
    race_tip_times = {}
    for tip in tips:
        if tip.time:
            race_tip_times.setdefault((tip.day, canon.get(norm(tip.track), norm(tip.track)), tip.race), tip.time)

    common = []
    for (tk, race, horse_key), ts in groups.items():
        # Which day is it? Trust the sources that know the date (their link / feed / post date);
        # FormPicks' Today and Tomorrow lists can be a day out (e.g. late at night).
        dated = [t for t in ts if t.source in ("Just Horse Racing", "On The Punt", "Mr Tab")]
        day = dated[0].day if dated else min(t.day for t in ts)
        sources = sorted({t.source for t in ts})
        tags = sorted({t.tag for t in ts if t.tag})
        jhr_tips = [t for t in ts if t.source == "Just Horse Racing"]
        if len(sources) < MIN_SOURCES and not tags:
            continue
        race_time = schedule_time(times, tk, race) if day == 0 else ""
        race_time = race_time or race_tip_times.get((day, tk, race), "")
        race_time = race_time or next((t.time for t in ts if t.time), "")
        common.append({
            "track": names[tk],
            "race": race,
            "horse": ts[0].horse,
            "number": next((t.number for t in ts if t.number), ""),
            "time": race_time,
            "day": day,
            "sources": sources,
            "tags": tags,
            "bold": any(t.jhr for t in jhr_tips),            # Just Horse Racing best bet / next best
            # Underline only Mr Tab Best Bets / Punt Hub Best of the Day picks
            # that are absent from Just Horse Racing for the same track and race.
            "underline": (
                any((t.source == "Mr Tab" and t.tag == "mt") or
                    (t.source == "Punt Hub" and t.tag == "ph") for t in ts)
                and not appears_in_jhr(tk, race, horse_key)
            ),
        })
    first = {}
    for c in common:
        k = (c["day"], c["track"])
        first[k] = min(first.get(k, "9999"), c["time"] or "9999")
    common.sort(key=lambda c: (c["day"], first[(c["day"], c["track"])], c["track"], c["race"]))
    return common


def format_output(common, markup=False):
    """Combine all selections for each race onto one line, with JHR first."""
    esc = htmllib.escape if markup else (lambda x: x)

    if not common:
        return "Horse\n\nNo common tips found."

    sections = []

    for day, title in ((0, "Horse"), (1, "Horse (Tomorrow)")):
        items = [c for c in common if c["day"] == day]
        if not items:
            continue

        by_track = defaultdict(list)
        for c in items:
            by_track[c["track"]].append(c)

        lines = [title, ""]

        for track, rows in by_track.items():
            lines.append(esc(track))

            # Group all selections for the same race and order JHR first.
            by_race = defaultdict(list)
            for c in rows:
                by_race[c["race"]].append(c)

            for race, race_tips in sorted(by_race.items()):
                race_tips.sort(
                    key=lambda c: (
                        0 if "Just Horse Racing" in c["sources"] else 1
                    )
                )

                picks = []

                for c in race_tips:
                    num = f"{c['number']} " if c["number"] else ""
                    tag = (" " + " ".join(c["tags"])) if c["tags"] else ""
                    pick = esc(f"{num}{c['horse']}{tag}")

                    if markup and c["bold"]:
                        pick = f"<b>{pick}</b>"
                    elif markup and c["underline"]:
                        pick = f"<u>{pick}</u>"

                    picks.append(pick)

                when = f" {display_time(race_tips[0]['time'])}" if race_tips[0]["time"] else ""

                lines.append(
                    f"{race_label(race)}{when}: {' / '.join(picks)}"
                )

            lines.append("")

        sections.append("\n".join(lines).strip())

    return "\n\n".join(sections)



def format_text(common):
    return format_output(common, False)


PAGE = Template("""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Common tips</title>
<style>
:root{--bg:#fff;--fg:#1a1a1a;--mut:#666;--card:#f4f4f4;--bd:#ddd}
@media (prefers-color-scheme:dark){:root{--bg:#161616;--fg:#eee;--mut:#9a9a9a;--card:#232323;--bd:#3a3a3a}}
body{font-family:system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:720px;margin:0 auto;padding:16px;line-height:1.4}
h1{font-size:1.3rem;margin:.2rem 0}h2{font-size:1.05rem;margin-top:1.6rem}
.mut{color:var(--mut);font-size:.85rem}
pre{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:12px;white-space:pre-wrap;font-size:1rem}
button{font-size:1rem;padding:10px 16px;border-radius:8px;border:1px solid var(--bd);background:var(--card);color:var(--fg);cursor:pointer}
.warn{background:var(--card);border-left:4px solid #d98e00;padding:8px 12px;margin:6px 0;border-radius:4px}
table{border-collapse:collapse;width:100%;font-size:.9rem}td,th{border-bottom:1px solid var(--bd);padding:6px;text-align:left}
</style></head><body>
<h1>Common tips</h1>
<p class="mut">Generated <span id="stamp">$stamp</span> (Sydney). A pick is listed when $minsrc or more sites agree. <b>Bold</b> = Just Horse Racing best bet or next best. <u>Underlined</u> = Mr Tab best bet or Punt Hub best of the day that Just Horse Racing doesn't have.</p>
<button onclick="copyText()" id="btn">Copy for notepad</button>
<div id="runbox" style="display:none;margin:12px 0">
<button onclick="runScript()" id="runbtn">Refresh tips (run the script)</button>
<span class="mut" id="runmsg"></span>
<div class="mut"><a href="#" onclick="forgetToken();return false">Forget saved token</a></div>
</div>
<pre id="out">$text</pre>
<h2>Who agreed</h2>
$agree
<h2>What each site gave</h2>
$counts
$warnings
<script>
(function(){
  var host=location.hostname;
  if(host.slice(-10)!=='.github.io'){return}
  var owner=host.split('.')[0], repo=location.pathname.split('/')[1];
  if(!repo){return}
  var KEY='gh_token_'+repo;
  document.getElementById('runbox').style.display='block';
  function say(t){document.getElementById('runmsg').textContent=' '+t}
  function dispatch(tok,ref){
    return fetch('https://api.github.com/repos/'+owner+'/'+repo+'/actions/workflows/tips.yml/dispatches',{
      method:'POST',
      headers:{'Authorization':'Bearer '+tok,'Accept':'application/vnd.github+json',
               'X-GitHub-Api-Version':'2022-11-28','Content-Type':'application/json'},
      body:JSON.stringify({ref:ref})});
  }
  function waitForNewPage(oldStamp,tries){
    if(tries>40){say('Still running. Try reloading in a minute or two.');return}
    setTimeout(function(){
      fetch(location.pathname+'?t='+Date.now(),{cache:'no-store'}).then(function(r){return r.text()}).then(function(t){
        var m=t.match(/id="stamp">([^<]*)</);
        if(m&&m[1]!==oldStamp){location.reload()}else{waitForNewPage(oldStamp,tries+1)}
      }).catch(function(){waitForNewPage(oldStamp,tries+1)});
    },15000);
  }
  window.forgetToken=function(){try{localStorage.removeItem(KEY)}catch(e){}say('Token forgotten.')};
  window.runScript=function(){
    var tok=null;try{tok=localStorage.getItem(KEY)}catch(e){}
    if(!tok){
      tok=prompt('Paste your GitHub token. It is saved only on this device.');
      if(!tok){return}
      tok=tok.trim();
      try{localStorage.setItem(KEY,tok)}catch(e){}
    }
    say('Starting...');
    var oldStamp=document.getElementById('stamp').textContent;
    dispatch(tok,'main').then(function(r){
      if(r.status===422){return dispatch(tok,'master')}
      return r;
    }).then(function(r){
      if(r.status===204){say('Started. This takes about 4 minutes; the page reloads itself when it is ready.');waitForNewPage(oldStamp,0)}
      else if(r.status===401||r.status===403||r.status===404){
        try{localStorage.removeItem(KEY)}catch(e){}
        say('GitHub refused the token ('+r.status+'). Check it can run Actions on this repo, then tap again.');
      }else{say('Something went wrong ('+r.status+').')}
    }).catch(function(){say('Could not reach GitHub.')});
  };
})();
function done(){var b=document.getElementById('btn');b.textContent='Copied!';setTimeout(function(){b.textContent='Copy for notepad'},1500)}
function copyText(){
  var el=document.getElementById('out');
  function fallback(){
    var r=document.createRange();r.selectNodeContents(el);
    var sel=window.getSelection();sel.removeAllRanges();sel.addRange(r);
    document.execCommand('copy');sel.removeAllRanges();done();
  }
  if(navigator.clipboard&&window.ClipboardItem&&window.isSecureContext){
    navigator.clipboard.write([new ClipboardItem({
      'text/html':new Blob(['<html><body><div style="font-family:Arial,sans-serif;white-space:pre-wrap;">' + el.innerHTML + '</div></body></html>'],{type:'text/html'}),
      'text/plain':new Blob([el.innerText],{type:'text/plain'})})]).then(done,fallback);
  }else{fallback()}
}
</script></body></html>""")


def build_page(common, tips, warnings, now):
    e = htmllib.escape
    agree = "<p class='mut'>Nothing yet.</p>" if not common else (
        "<table><tr><th>Pick</th><th>Sites</th></tr>" + "".join(
            f"<tr><td>{e(c['track'])}{' (tomorrow)' if c['day'] else ''} {e(race_label(c['race']))}: {e(c['horse'])}{e(' ' + ' '.join(c['tags'])) if c['tags'] else ''}</td><td>{e(', '.join(c['sources']))}</td></tr>"
            for c in common) + "</table>")
    per_site = defaultdict(int)
    for t in tips:
        per_site[t.source] += 1
    if "Just Horse Racing" in per_site:
        per_site["Just Horse Racing"] = len(JHR_ACTUAL_RACES)
    counts = "<table>" + "".join(
        f"<tr><td>{e(s)}</td><td>{n} picks read</td></tr>" for s, n in sorted(per_site.items())) + "</table>"
    counts += "".join(f"<p class='mut'>{e(n)}</p>" for n in SITE_NOTES)
    warn = "".join(f"<div class='warn'>{e(w)}</div>" for w in warnings)
    if warn:
        warn = "<h2>Warnings</h2>" + warn
    return PAGE.substitute(stamp=now.strftime("%a %d %b %Y, %I:%M %p"), minsrc=MIN_SOURCES,
                           text=format_output(common, True), agree=agree, counts=counts, warnings=warn)

def main():
    JHR_ACTUAL_RACES.clear()
    now = datetime.now(SYDNEY)
    today = now.date()
    sections = read_sources(HERE / "sources.txt")
    warnings, tips = [], []

    after_10pm = now.hour >= 22

    # Skip the Punt Hub schedule after 10pm.
    if after_10pm:
        times, tracks = {}, {}
        print("Punt Hub race schedule: skipped after 10pm Sydney time.")
    else:
        try:
            times, tracks = load_schedule()
        except Exception as err:
            times, tracks = {}, {}
            warnings.append(
                f"Punt Hub race list: skipped ({err}). "
                "Race times and track names may be missing."
            )

    for sport, urls in sections.items():
        if sport.lower() != "horse racing":
            if urls:
                warnings.append(f"{sport}: not built yet, skipped.")
            continue

        for url in urls:
            key = site_key(url)
            name = SITE_NAMES.get(key, key)
            parser = PARSERS.get(key)

            if not parser:
                warnings.append(
                    f"{name}: no reader built for this site yet, skipped."
                )
                continue

            # Skip Mr Tab and Punt Hub after 10pm.
            if after_10pm and key in (
                "mrtab.com.au",
                "punthub.com.au"
            ):
                print(f"{name}: skipped after 10pm Sydney time.")
                continue

            try:
                got = parser(url, today, tracks, times)
                tips += got
                pick_count = len(JHR_ACTUAL_RACES) if name == "Just Horse Racing" else len(got)
                print(f"{name}: {pick_count} picks")

            except NoTips as err:
                warnings.append(f"{name}: {err}.")
                print(f"{name}: nothing ({err})")

            except Exception as err:
                warnings.append(
                    f"{name}: could not be read "
                    f"({type(err).__name__}: {err})."
                )
                print(f"{name}: FAILED ({err})")

    warnings += EXTRA_WARNINGS
    # a best-of-the-day pick with no track/race: borrow them from another site's pick of the same horse
    for t in [t for t in tips if t.tag == "ph" and not (t.track and t.race)]:
        twin = next((o for o in tips if o is not t and o.track and o.race and norm(o.horse) == norm(t.horse)), None)
        if twin:
            t.track, t.race = twin.track, twin.race
        else:
            tips.remove(t)
            warnings.append(f"Punt Hub best of the day is {t.number} {t.horse}, but I couldn't work out its track "
                            f"and race. Send me debug/punthub_tips.txt.")

    common = find_common(tips, times, tracks)
    out = HERE / "tips.html"
    out.write_text(build_page(common, tips, warnings, now), encoding="utf-8")
    print(f"\n{len(common)} common picks. Saved {out} (browser not opened).")


if __name__ == "__main__":
    main()
