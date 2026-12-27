import ast
import base64
import calendar
import collections
import colorsys
import difflib
import hashlib
import html as _html
import inspect
import ipaddress
import json
import math
import mimetypes
import operator
import os
import queue
import random
import re
import secrets
import shutil
import socket
import ssl
import statistics
import threading
import time
import unicodedata
import uuid
import webbrowser
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from fractions import Fraction
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse
from xml.etree import ElementTree

import requests

try:
    import psutil  # optional, only used by pc_status
except ImportError:
    psutil = None


# =============================================================================
# CONFIGURATION
# Everything secret or machine-specific lives in the .env file three folders up
# from this file (.../.env). Real environment variables win over the file,
# so `WEATHER_API_KEY=xyz python server.py` still overrides it.
# No dependency needed: python-dotenv is used if it happens to be installed.
# =============================================================================
ENV_FILE = Path(os.environ.get(
    "ENV_FILE",
    Path(__file__).resolve().parent.parent / ".env",
))


def _load_env(path: Path = ENV_FILE) -> None:
    """Load KEY=VALUE lines from a .env file into os.environ."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return  # no .env is fine: defaults and the real environment are used

    # If python-dotenv is installed, let it handle the fancy cases.
    try:
        from dotenv import load_dotenv
    except ImportError:
        pass
    else:
        load_dotenv(path, override=False)
        return

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]                      # quoted: keep it verbatim
        else:
            value = re.sub(r"\s+#.*$", "", value)    # unquoted: strip "  # comment"
        os.environ.setdefault(key, value)


_load_env()


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ---- settings from .../.env ------------------------------------------------
WEATHER_API_KEY = _env("WEATHER_API_KEY")
WEATHER_BASE_URL = _env("WEATHER_BASE_URL", "https://api.weatherapi.com/v1").rstrip("/")
NEWS_BASE_URL = _env("NEWS_BASE_URL", "https://news.google.com/rss").rstrip("/")

# ---- shared HTTP helper ----------------------------------------------------
_RETRY_STATUS = {429, 500, 502, 503, 504}
_RETRY_DELAY = 0.4          # seconds between the two attempts


def _req(method: str, url: str, **kwargs):
    """Send one request, and retry it once after a short pause when the server hiccups.

    One busy API or a single dropped connection should not turn a tool answer into
    an apology. A 4xx (other than 429) is a real answer and is not retried.
    """
    for attempt in (0, 1):
        try:
            response = requests.request(method, url, **kwargs)
        except requests.RequestException:
            if attempt:
                raise
        else:
            if attempt or response.status_code not in _RETRY_STATUS:
                return response
            response.close()
        time.sleep(_RETRY_DELAY)
    raise requests.ConnectionError("request failed")


def get_weather(location: str = "") -> str:
    """Get the current weather for a location as a short, speech-friendly summary."""
    location = (location or "").strip() or _default_location()
    if not location:
        return "Tell me which place you mean, or tell me your home city so I can remember it"
    if not WEATHER_API_KEY:
        return "I have no weather key set up, so I cannot check the weather"
    params = {
        "key": WEATHER_API_KEY,
        "q": location,
        "aqi": "no",
    }
    try:
        response = _req("GET", f"{WEATHER_BASE_URL}/current.json", params=params, timeout=10)
    except requests.RequestException:
        # Do not put the exception text in the answer: it contains the request URL, key included.
        return "Sorry, I could not reach the weather service"
    if response.status_code != 200:
        try:
            message = response.json().get("error", {}).get("message", response.text)
        except ValueError:
            message = response.text
        return f"The weather service could not answer for {location}: {message}"
    try:
        data = response.json()
    except ValueError:
        return "Sorry, the weather service sent something I could not read"
    current = data.get("current", {})
    condition = current.get("condition", {}).get("text", "unknown conditions")
    # No place name and no trailing period: the result is inserted mid-sentence.
    return (
        f"{condition}, {round(current.get('temp_c', 0))} degrees Celsius, "
        f"feels like {round(current.get('feelslike_c', 0))} degrees Celsius, "
        f"humidity {current.get('humidity', '?')}%, "
        f"wind {round(current.get('wind_kph', 0))} kilometers per hour"
    )


def get_time() -> str:
    """Get the current local date and time."""
    now = time.localtime()
    # strftime's %-d and %-I are not portable (Windows), so strip the zeros by hand.
    return (
        f"{time.strftime('%A, %B', now)} {now.tm_mday}, {now.tm_year}, "
        f"{now.tm_hour % 12 or 12}:{now.tm_min:02d} {'AM' if now.tm_hour < 12 else 'PM'}"
    )


def say(message: str = "") -> str:
    """Speak a short message; mainly the action of a recurring reminder automation."""
    text = " ".join((message or "").split()).rstrip(" .")
    return text or "Reminder"


# ---- news: headlines, and more about one story ------------------------------
_NEWS_SECTIONS = {"world": "WORLD", "business": "BUSINESS", "technology": "TECHNOLOGY", "tech": "TECHNOLOGY",
                  "entertainment": "ENTERTAINMENT", "sports": "SPORTS", "sport": "SPORTS",
                  "science": "SCIENCE", "health": "HEALTH"}
_LOCAL_WORDS = {"local", "here", "home", "national", "nearby", "my area", "my city", "my country", "around me"}
_ORDINALS = {"first": 0, "1st": 0, "one": 0, "top": 0, "second": 1, "2nd": 1, "two": 1, "third": 2, "3rd": 2,
             "three": 2, "fourth": 3, "4th": 3, "four": 3, "fifth": 4, "5th": 4, "five": 4, "sixth": 5,
             "6th": 5, "six": 5, "seventh": 6, "7th": 6, "seven": 6, "eighth": 7, "8th": 7, "eight": 7,
             "ninth": 8, "9th": 8, "nine": 8, "tenth": 9, "10th": 9, "ten": 9}
_BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/124.0 Safari/537.36", "Accept-Language": "en-US,en;q=0.9"}
_NEWS_LOCK = threading.Lock()
_LAST_NEWS: list = []        # the stories of the last headline list, so "tell me more about the second" works
_NEWS_POS = 0                # the story talked about last ("the next one" moves from here)


def _clean_html(text: str) -> str:
    text = re.sub(r"<(script|style|noscript)\b.*?</\1>", " ", text or "", flags=re.S | re.I)
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", text)).split())


def _age_text(stamp: str) -> str:
    try:
        seconds = (datetime.now(timezone.utc) - parsedate_to_datetime(stamp)).total_seconds()
    except (TypeError, ValueError):
        return ""
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{round(seconds / 60)} minutes ago"
    if seconds < 86400:
        hours = round(seconds / 3600)
        return f"{hours} {'hour' if hours == 1 else 'hours'} ago"
    days = int(seconds // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


def _news_request(topic: str):
    """(url, params, search_query) for a topic: nothing, a section like technology, 'local', or free words."""
    params = {"hl": "en-US", "gl": "US", "ceid": "US:en"}
    low = (topic or "").strip().lower()
    if low in _LOCAL_WORDS:
        low = topic = (_home().get("name") or _env("DEFAULT_LOCATION").split(",")[0]).strip()
        if not low:
            return None, params, ""
        low = ""   # a search for the home city, not a section
    elif _NEWS_SECTIONS.get(low):
        return f"{NEWS_BASE_URL}/headlines/section/topic/{_NEWS_SECTIONS[low]}", params, ""
    if (topic or "").strip():
        return f"{NEWS_BASE_URL}/search", params, topic.strip()
    return NEWS_BASE_URL, params, ""


def _news_stories(root, limit: int) -> list:
    stories, seen = [], []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        # Google News titles end with " - Publisher"; keep the publisher apart, she cannot say it well in a list.
        headline, tail = title.rsplit(" - ", 1) if " - " in title else (title, "")
        source = (item.findtext("source") or tail or "").strip()
        words = {w for w in re.findall(r"[a-z0-9]+", headline.lower()) if len(w) > 3}
        if any(len(words & other) >= 3 and len(words & other) / min(len(words), len(other)) >= 0.7 for other in seen):
            continue        # the same story from another outlet
        seen.append(words)
        summary = _clean_html(item.findtext("description") or "")
        for noise in (headline, source, title):
            summary = summary.replace(noise, " ")
        stories.append({"headline": headline, "source": source, "link": (item.findtext("link") or "").strip(),
                        "age": _age_text(item.findtext("pubDate") or ""), "summary": " ".join(summary.split())})
        if len(stories) >= limit:
            break
    return stories


def _fetch_news(topic: str = "", limit: int = 5) -> tuple:
    """(stories, error_message). Searches ask for the last two days first, then for anything."""
    url, params, query = _news_request(topic)
    if url is None:
        return [], "Tell me your home city first, then I know what local means"
    variants = [dict(params, q=f"{query} when:2d"), dict(params, q=query)] if query else [params]
    stories = []
    for variant in variants:
        try:
            response = _req("GET", url, params=variant, timeout=10)
        except requests.RequestException:
            return [], "Sorry, I could not reach the news service"
        if response.status_code != 200:
            return [], f"The news service could not answer, error {response.status_code}"
        try:
            stories = _news_stories(ElementTree.fromstring(response.content), limit)
        except ElementTree.ParseError:
            return [], "Sorry, the news service sent something I could not read"
        if len(stories) >= min(3, limit):
            break
    return stories, ""


def _remember_news(stories: list) -> None:
    global _NEWS_POS
    with _NEWS_LOCK:
        _LAST_NEWS[:] = stories
        _NEWS_POS = 0


def get_news(topic: str = "", count: str = "5") -> str:
    """Latest headlines (numbered, so a story can be picked afterwards with news_details)."""
    try:
        n = max(1, min(10, int(re.search(r"\d+", str(count or "5")).group())))
    except (AttributeError, ValueError):
        n = 5
    topic = (topic or "").strip()
    stories, error = _fetch_news(topic, n)
    if error:
        return error
    if not stories:
        return f"I could not find any news about {topic}" if topic else "I could not find any news"
    _remember_news(stories)
    about = f" about {topic}" if topic else ""
    listed = ", ".join(f"{i + 1}) {s['headline']}" for i, s in enumerate(stories))
    return f"The latest news{about}: {listed}"


def _google_target(link: str) -> str:
    """Older Google News links carry the real article address inside; newer ones do not (returns '')."""
    match = re.search(r"/articles/([A-Za-z0-9_-]+)", link or "")
    if not match:
        return ""
    token = match.group(1)
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("latin-1")
    except (ValueError, UnicodeError):
        return ""
    found = re.search(r"https?://[^\x00-\x20\"<>\\]+", raw)
    return found.group(0) if found else ""


_BOILERPLATE = re.compile(r"cookie|subscribe|newsletter|sign up|advertisement|all rights reserved|javascript|"
                          r"privacy policy|follow us|click here|read more|terms of use|log in", re.I)


def _article_text(link: str) -> str:
    """The readable text of an article (page description, then paragraphs), or '' when it cannot be opened."""
    url = _google_target(link) or link
    if not url.lower().startswith("http"):
        return ""
    try:
        response = _req("GET", url, headers=_BROWSER, timeout=10, stream=True)
    except requests.RequestException:
        return ""
    try:
        if response.status_code != 200 or "html" not in response.headers.get("Content-Type", "").lower():
            return ""
        if "google." in urlparse(response.url).netloc:   # stuck on Google's redirect or consent page
            return ""
        raw = b""
        for chunk in response.iter_content(65536):
            raw += chunk
            if len(raw) > 900_000:
                break
        encoding = response.encoding or "utf-8"
    finally:
        response.close()
    page = raw.decode(encoding, errors="ignore")
    meta = ""
    for tag in re.findall(r"<meta\b[^>]*>", page, flags=re.I):
        if re.search(r"(?:property|name)\s*=\s*[\"'](?:og:description|description|twitter:description)[\"']", tag, re.I):
            found = re.search(r"content\s*=\s*([\"'])(.*?)\1", tag, re.I | re.S)
            if found and len(found.group(2)) > 40:
                meta = _clean_html(found.group(2))
                break
    paragraphs = []
    for paragraph in re.findall(r"<p\b[^>]*>(.*?)</p>", page, flags=re.S | re.I):
        text = _clean_html(paragraph)
        if len(text) >= 70 and not _BOILERPLATE.search(text) and text not in paragraphs:
            paragraphs.append(text)
    if meta and paragraphs and paragraphs[0][:40] == meta[:40]:
        paragraphs.pop(0)
    return " ".join(([meta] if meta else []) + paragraphs)[:6000]


def _first_sentences(text: str, count: int, limit: int) -> str:
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"“‘'])", text.strip())
    out = ""
    for sentence in sentences[:count]:
        if out and len(out) + len(sentence) > limit:
            break
        out += ("" if not out else " ") + sentence
    return out.strip()[:limit].rstrip()


def _pick_story(selector: str):
    """The remembered story a phrase points at: 'second', '3', 'the next one', 'the one about ...'; None if unknown."""
    global _NEWS_POS
    low = " ".join((selector or "").lower().replace("#", " ").split())
    with _NEWS_LOCK:
        stories, pos = list(_LAST_NEWS), _NEWS_POS
    if not stories:
        return None
    index = None
    words = re.findall(r"[a-z0-9]+", low)
    filler = {"the", "a", "an", "story", "article", "about", "news", "that", "this", "with", "tell", "me", "more",
              "on", "of", "number", "item", "one", "headline", "read", "please", "and", "to", "it", "is", "what"}
    keywords = {w for w in words if len(w) > 2 and w not in filler and w not in _ORDINALS and not w.isdigit()
                and w not in ("next", "previous", "back", "last", "first", "second", "third")}
    if keywords:        # "the moon one": words from the headline decide, not the word "one"
        best, score = None, 0
        for i, s in enumerate(stories):
            have = set(re.findall(r"[a-z0-9]+", f"{s['headline']} {s['source']}".lower()))
            hit = len(keywords & have)
            if hit > score:
                best, score = i, hit
        index = best
    elif not words or low in ("it", "that", "this", "that one", "this one", "the story", "story", "the same"):
        index = pos
    elif "next" in words:
        index = min(pos + 1, len(stories) - 1)
    elif "previous" in words or "back" in words:
        index = max(pos - 1, 0)
    elif "last" in words:
        index = len(stories) - 1
    else:
        for w in words:
            if w in _ORDINALS:
                index = _ORDINALS[w]
                break
            if w.isdigit() and 1 <= int(w) <= len(stories):
                index = int(w) - 1
                break
    if index is None or not 0 <= index < len(stories):
        return None
    with _NEWS_LOCK:
        _NEWS_POS = index
    return stories[index]


def news_details(story: str = "", depth: str = "short") -> str:
    """More about one story of the last headlines: who reports it, how old it is, what the article says."""
    chosen = _pick_story(story)
    if chosen is None:
        words = (story or "").strip()
        if not words or words.lower() in ("it", "that", "this"):
            return "Ask me for the news first, then tell me which story you want to hear more about"
        stories, error = _fetch_news(words, 1)       # not in the list: look for it
        if error:
            return error
        if not stories:
            return f"I could not find a story about {words}"
        _remember_news(stories)
        chosen = stories[0]
    detailed = str(depth or "").lower().startswith(("l", "d", "f", "m", "a"))   # long / detailed / full / more / all
    count, limit = (7, 1400) if detailed else (3, 600)
    text = _first_sentences(_article_text(chosen["link"]), count, limit)
    head = chosen["headline"].rstrip(".")
    source = f"This is from {chosen['source']}" if chosen["source"] else "This is"
    when = f", {chosen['age']}" if chosen["age"] else ""
    if text:
        return f"{head}. {source}{when}. {text}"
    if chosen["summary"]:
        return f"{head}. {source}{when}. {_first_sentences(chosen['summary'], count, limit)}"
    related, _ = _fetch_news(chosen["headline"], 8)      # the article is closed to me: what do the others report?
    others, seen = [], {chosen["source"]}
    for s in related or []:
        shared = {w for w in re.findall(r"[a-z0-9]+", chosen["headline"].lower()) if len(w) > 3} & \
                 set(re.findall(r"[a-z0-9]+", s["headline"].lower()))
        if s["source"] and s["source"] not in seen and len(shared) >= 2 and s["headline"].lower() != chosen["headline"].lower():
            seen.add(s["source"])
            others.append(f"{s['source']} reports {s['headline']}")
    if others:
        return (f"{head}. {source}{when}. I could not open the article itself, but "
                + "; ".join(others[: 4 if detailed else 2]))
    return f"{head}. {source}{when}. I could not open the article, that is all I know"


# =============================================================================
# TIME TOOLS: timers, reminders / alarms, stopwatch
# Timers are stored in timers.json (next to memory.json) so they survive a restart.
# timer_loop() runs in a thread (server.py starts it) and hands each finished
# timer's sentence to a callback, like automatization.scheduler_loop().
# =============================================================================
TIMERS_FILE = Path(os.environ.get(
    "TIMERS_FILE",
    Path(__file__).resolve().parent.parent / "timers.json",
))

POLL_SECONDS = 1.0          # how often timer_loop() looks for finished timers
MAX_SECONDS = 24 * 3600     # longest timer
STALE_SECONDS = 600         # a timer that ran out this long ago (server was off) is dropped silently

_TIMER_LOCK = threading.RLock()


# ---- numbers and durations -------------------------------------------------
_ONES = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_ONES_RE = "|".join(sorted(_ONES, key=len, reverse=True))
_TENS_RE = "|".join(sorted(_TENS, key=len, reverse=True))
# 10, 2.5, twenty five, ninety, a, an
_NUM = rf"(?:\d+(?:\.\d+)?|(?:(?:{_TENS_RE})[ -]?)?(?:{_ONES_RE})|(?:{_TENS_RE})|an?)"
_UNIT = r"(?:seconds?|secs?|minutes?|mins?|hours?|hrs?)"


def _to_number(token: str) -> float:
    token = token.strip().lower()
    try:
        return float(token)
    except ValueError:
        pass
    if token in ("a", "an"):
        return 1.0
    return float(sum(_ONES.get(w) or _TENS.get(w) or 0 for w in re.split(r"[ -]", token)))


def _unit_seconds(unit: str) -> int:
    return {"s": 1, "m": 60, "h": 3600}[unit.lower()[0]]


def parse_duration(text: str, bare_minutes: bool = True):
    """'1 hour 30 minutes', 'half an hour', 'an hour and a half', '90 seconds' -> seconds, or None."""
    low = " ".join(re.sub(r"[,]", " ", (text or "").lower()).split())
    low = re.sub(r"^(?:in|for|after|of)\s+", "", low)
    total, found = 0.0, False

    def with_half(match):
        nonlocal total, found
        total += (_to_number(match.group(1)) + 0.5) * _unit_seconds(match.group(2))
        found = True
        return " "

    low = re.sub(rf"\b({_NUM})\s*(hour|minute)s?\s+and\s+a\s+half\b", with_half, low)
    for pattern, seconds in ((r"\bhalf\s+an?\s+hour\b|\ban?\s+half\s+hour\b|\bhalf\s+hour\b", 1800),
                             (r"\b(?:a\s+)?quarter(?:\s+of\s+an?)?\s+hour\b", 900)):
        low, count = re.subn(pattern, " ", low)
        if count:
            total += seconds * count
            found = True
    for match in re.finditer(rf"\b({_NUM})\s*({_UNIT})\b", low):
        total += _to_number(match.group(1)) * _unit_seconds(match.group(2))
        found = True
    if not found and bare_minutes and re.fullmatch(r"\d+(?:\.\d+)?", low):
        total, found = float(low) * 60, True   # a bare "10" means ten minutes
    return int(round(total)) if found else None


def say_duration(seconds: float, exact: bool = False) -> str:
    """Speech-friendly: '1 hour and 30 minutes', '45 seconds'. Long spans drop the seconds."""
    seconds = int(round(seconds))
    if seconds <= 0:
        return "a moment"
    if seconds >= 600 and not exact:
        seconds = (seconds + 30) // 60 * 60
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    for value, word in ((hours, "hour"), (minutes, "minute"), (secs, "second")):
        if value:
            parts.append(f"{value} {word}{'' if value == 1 else 's'}")
    if len(parts) <= 2:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


# ---- clock times (for alarms and reminders) --------------------------------
def parse_clock(text: str):
    """'6 PM', '7:30', 'at 18:00', 'noon' -> (hour, minute, ambiguous), or None.

    ambiguous is True for '7:30' (no AM/PM): the next 7:30, morning or evening, is used.
    """
    low = re.sub(r"\.(?=[a-z])", "", (text or "").lower())
    meridiem = None
    match = re.search(r"\b(\d{1,2})[:.](\d{2})\s*(am|pm)?\b", low)
    if match:
        hour, minute, meridiem = int(match.group(1)), int(match.group(2)), match.group(3)
    else:
        match = re.search(r"\b(\d{1,2})\s*(am|pm)\b", low)
        if match:
            hour, minute, meridiem = int(match.group(1)), 0, match.group(2)
        else:
            match = re.search(r"\b(\d{1,2})\s*o'?clock\b", low) or re.search(r"\bat\s+(\d{1,2})\b", low)
            if match:
                hour, minute = int(match.group(1)), 0
            elif re.search(r"\bnoon\b", low):
                hour, minute, meridiem = 12, 0, "pm"
            elif re.search(r"\bmidnight\b", low):
                hour, minute, meridiem = 12, 0, "am"
            else:
                return None
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    ambiguous = meridiem is None and 1 <= hour <= 11
    return hour, minute, ambiguous


def next_occurrence(hour: int, minute: int, ambiguous: bool = False,
                    now: float = None, min_days: int = 0) -> float:
    """Timestamp of the next time the clock shows hour:minute (tomorrow if min_days=1)."""
    now = time.time() if now is None else now
    today = time.localtime(now)
    hours = [hour, hour + 12] if ambiguous else [hour]
    best = None
    for day in range(min_days, min_days + 3):
        for h in hours:
            stamp = time.mktime((today.tm_year, today.tm_mon, today.tm_mday + day,
                                 h, minute, 0, -1, -1, -1))
            if stamp > now and (best is None or stamp < best):
                best = stamp
        if best is not None:
            break
    return best


def _clock_phrase(stamp: float, now: float = None) -> str:
    now = time.time() if now is None else now
    t = time.localtime(stamp)
    clock = f"{t.tm_hour % 12 or 12}" if t.tm_min == 0 else f"{t.tm_hour % 12 or 12}:{t.tm_min:02d}"
    clock += " AM" if t.tm_hour < 12 else " PM"
    same_day = time.localtime(now)[:3] == t[:3]
    return clock if same_day else f"{clock} tomorrow"


# ---- storage ---------------------------------------------------------------
def _timers_load(path=None) -> dict:
    target = Path(path) if path else TIMERS_FILE
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    timers = [t for t in data.get("timers", [])
              if isinstance(t, dict) and isinstance(t.get("due"), (int, float))]
    stopwatch = data.get("stopwatch")
    return {"timers": timers, "stopwatch": stopwatch if isinstance(stopwatch, (int, float)) else None}


def _timers_save(state: dict, path=None) -> None:
    target = Path(path) if path else TIMERS_FILE
    temp = target.with_name(target.name + ".tmp")
    try:
        # temp file first, so a crash cannot leave half a JSON file behind
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(target)
    except OSError as exc:
        print(f"Could not save timers: {exc}")


def _clean(text) -> str:
    return " ".join(str(text or "").replace('"', "").replace("'", "").split())


def _add(kind: str, seconds: int, label: str = "", message: str = "", due: float = None) -> None:
    now = time.time()
    timer = {
        "id": uuid.uuid4().hex[:8], "kind": kind, "label": label, "message": message,
        "created": now, "seconds": int(seconds), "due": due if due is not None else now + seconds,
    }
    with _TIMER_LOCK:
        state = _timers_load()
        for old in state["timers"]:  # the LLM sometimes writes the same tag twice
            if (now - old.get("created", 0) < 5 and old.get("kind") == kind
                    and old.get("label") == label and old.get("message") == message
                    and old.get("seconds") == timer["seconds"]):
                return
        state["timers"].append(timer)
        _timers_save(state)


# ---- descriptions ----------------------------------------------------------
def _adjective(seconds: float) -> str:
    """'10 minutes' -> '10 minute', for 'the 10 minute timer'."""
    return re.sub(r"(\d+) (hour|minute|second)s\b", r"\1 \2", say_duration(seconds))


def _name(timer: dict) -> str:
    if timer.get("kind") == "timer":
        return f"the {timer['label']} timer" if timer.get("label") else f"the {_adjective(timer.get('seconds', 0))} timer"
    message = timer.get("message", "")
    return f"the reminder to {message}" if message else "the alarm"


def _describe(timer: dict, now: float) -> str:
    left = say_duration(timer["due"] - now)
    if timer.get("kind") == "timer":
        return f"{_name(timer)} with {left} left"
    return f"{_name(timer)} in {left}"


def fire_message(timer: dict) -> str:
    if timer.get("kind") == "timer":
        label = timer.get("label")
        return f"Your {label} timer is done" if label else f"Your {_adjective(timer.get('seconds', 0))} timer is done"
    message = timer.get("message")
    return f"Reminder: {message}" if message else "This is your alarm"


# ---- the tools -------------------------------------------------------------
def set_timer(duration: str = "", label: str = "") -> str:
    """Start a countdown timer. Kate speaks up when it runs out."""
    seconds = parse_duration(duration)
    if seconds is None or seconds < 1:
        return "I did not catch how long the timer should run. Try something like 10 minutes"
    if seconds > MAX_SECONDS:
        return "I can only do timers up to 24 hours. For longer, use a reminder at a clock time"
    label = _clean(label)
    _add("timer", seconds, label=label)
    if label:
        return f"Done, the {label} timer is set for {say_duration(seconds)}"
    return f"Done, timer set for {say_duration(seconds)}"


def set_reminder(when: str = "", message: str = "") -> str:
    """Remind the user later, either after a delay ('in 20 minutes') or at a clock time ('at 6 PM')."""
    message = re.sub(r"^to\s+", "", _clean(message), flags=re.IGNORECASE)
    now = time.time()
    seconds = parse_duration(when, bare_minutes=False)
    if seconds is not None:
        if not 1 <= seconds <= MAX_SECONDS:
            return "I can remind you from one second up to 24 hours from now"
        _add("reminder", seconds, message=message)
        if message:
            return f"Done, I will remind you to {message} in {say_duration(seconds)}"
        return f"Done, alarm set for {say_duration(seconds)} from now"
    clock = parse_clock(when)
    if clock is None:
        return "I did not catch when. Try in 20 minutes, or at 6 PM"
    hour, minute, ambiguous = clock
    due = next_occurrence(hour, minute, ambiguous, now, 1 if "tomorrow" in (when or "").lower() else 0)
    _add("reminder", int(due - now), message=message, due=due)
    when_text = _clock_phrase(due, now)
    if message:
        return f"Done, I will remind you to {message} at {when_text}"
    return f"Done, alarm set for {when_text}"


def list_timers() -> str:
    """Say which timers and reminders are running."""
    now = time.time()
    with _TIMER_LOCK:
        timers = sorted(_timers_load()["timers"], key=lambda t: t["due"])
    if not timers:
        return "You have no timers or reminders running"
    parts = [_describe(t, now) for t in timers]
    if len(parts) == 1:
        return f"You have one running: {parts[0]}"
    joined = " and ".join(parts) if len(parts) == 2 else ", ".join(parts[:-1]) + ", and " + parts[-1]
    return f"You have {len(parts)} running: {joined}"


_CANCEL_STOP = {"the", "my", "a", "an", "timer", "timers", "reminder", "reminders", "alarm",
                "alarms", "please", "cancel", "stop", "delete", "remove", "one", "for", "that",
                "this", "it", "to", "of"}


def _stems(text: str) -> set:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", (text or "").lower())}


def cancel_timer(name: str = "") -> str:
    """Cancel a timer or reminder by name, 'all', or the only one."""
    key = (name or "").strip().lower()
    now = time.time()
    with _TIMER_LOCK:
        state = _timers_load()
        timers = state["timers"]
        if not timers:
            return "You have no timers or reminders running"
        if re.search(r"\b(all|every|everything)\b", key):
            state["timers"] = []
            _timers_save(state)
            return "Done, I cancelled all of them"
        candidates = timers
        if re.search(r"\b(reminders?|alarms?)\b", key):
            candidates = [t for t in timers if t.get("kind") == "reminder"]
        elif re.search(r"\btimers?\b", key):
            candidates = [t for t in timers if t.get("kind") == "timer"]
        if not candidates:
            return "I could not find that one"
        words = {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", key) if w not in _CANCEL_STOP}
        if words:
            scored = []
            for t in candidates:
                have = _stems(t.get("label", "") + " " + t.get("message", "") + " " + say_duration(t.get("seconds", 0)))
                if words & have:
                    scored.append((len(words & have), t))
            if not scored:
                return f"I could not find one called {key}. {list_timers()}"
            best = max(score for score, _ in scored)
            candidates = [t for score, t in scored if score == best]
        if len(candidates) > 1:
            names = ", ".join(_describe(t, now) for t in sorted(candidates, key=lambda t: t["due"]))
            return f"I have a few that could be it: {names}. Which one do you mean?"
        target = candidates[0]
        state["timers"] = [t for t in timers if t is not target]
        _timers_save(state)
        return f"Done, I cancelled {_name(target)}"


def stopwatch(action: str = "check") -> str:
    """Start, check, stop or reset a stopwatch."""
    action = (action or "check").strip().lower()
    now = time.time()
    with _TIMER_LOCK:
        state = _timers_load()
        started = state["stopwatch"]
        if re.search(r"\b(start|begin|go)\b", action):
            if started is not None:
                return f"The stopwatch is already running, at {say_duration(now - started, exact=True)}"
            state["stopwatch"] = now
            _timers_save(state)
            return "Stopwatch started"
        if re.search(r"\b(reset|clear)\b", action):
            state["stopwatch"] = None
            _timers_save(state)
            return "Stopwatch reset"
        if started is None:
            return "The stopwatch is not running. Say start the stopwatch to begin"
        elapsed = say_duration(now - started, exact=True)
        if re.search(r"\b(stop|end|finish)\b", action):
            state["stopwatch"] = None
            _timers_save(state)
            return f"Stopped at {elapsed}"
        return f"The stopwatch is at {elapsed}"


# ---- scheduler -------------------------------------------------------------
def fire_due(now: float = None, path=None) -> list:
    """Remove every finished timer and return [(sentence_to_speak, timer)]."""
    now = time.time() if now is None else now
    with _TIMER_LOCK:
        state = _timers_load(path)
        due = [t for t in state["timers"] if t["due"] <= now]
        if not due:
            return []
        state["timers"] = [t for t in state["timers"] if t["due"] > now]
        _timers_save(state, path)
    fired = []
    for timer in sorted(due, key=lambda t: t["due"]):
        if now - timer["due"] > STALE_SECONDS:
            print(f"Dropped a stale timer: {fire_message(timer)}")
            continue
        fired.append((fire_message(timer), timer))
    return fired


def timer_loop(stop_event=None, handler=None, interval: float = POLL_SECONDS, path=None) -> None:
    """Blocking loop: `handler(sentence, timer)` is called for every timer that runs out."""
    while stop_event is None or not stop_event.is_set():
        try:
            for message, timer in fire_due(path=path):
                if handler is not None:
                    handler(message, timer)
        except Exception as exc:  # one bad entry must not kill the loop
            print(f"Timer loop error: {exc}")
        if stop_event is None:
            time.sleep(interval)
        elif stop_event.wait(interval):
            break


# =============================================================================
# HARDWARE TOOLS: speaker volume
# The speaker is on the ESP32, so the server only keeps the wanted value. server.py
# sends it in an "X-Volume" header on every reply and the ESP32 applies it.
# Stored in device_state.json so it survives a restart.
# =============================================================================
DEVICE_STATE_FILE = Path(os.environ.get(
    "DEVICE_STATE_FILE",
    Path(__file__).resolve().parent.parent / "device_state.json",
))

DEFAULT_VOLUME = 40   # same as the ESP32 sketch
STEP = 10             # "louder" / "quieter"
SMALL_STEP = 5        # "a bit louder"
BIG_STEP = 25         # "a lot louder"
FLOOR = 5             # "quieter" never goes below this, so it cannot silence her by accident
LOWEST = 10           # what "minimum volume" means

_DEVICE_LOCK = threading.RLock()


def _clamp(value: int) -> int:
    return max(0, min(100, int(value)))


def _device_load() -> dict:
    try:
        data = json.loads(DEVICE_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    volume = data.get("volume")
    return {
        "volume": _clamp(volume) if isinstance(volume, (int, float)) else DEFAULT_VOLUME,
        "muted": bool(data.get("muted", False)),
    }


def _device_save() -> None:
    temp = DEVICE_STATE_FILE.with_name(DEVICE_STATE_FILE.name + ".tmp")
    try:
        temp.write_text(json.dumps(_device, indent=2), encoding="utf-8")
        temp.replace(DEVICE_STATE_FILE)
    except OSError as exc:
        print(f"Could not save device state: {exc}")


_device = _device_load()


def effective_volume() -> int:
    """What the speaker should use right now: 0 while muted."""
    with _DEVICE_LOCK:
        return 0 if _device["muted"] else _device["volume"]


def volume_header() -> str:
    """Value for the X-Volume HTTP header."""
    return str(effective_volume())


_UP_RE = re.compile(r"\b(up|louder|higher|increase|raise|boost|more)\b")
_DOWN_RE = re.compile(r"\b(down|quieter|lower|softer|decrease|reduce|less)\b")


def set_volume(level: str = "") -> str:
    """Change the speaker volume: a number 0-100, louder/quieter, max, min, mute or unmute."""
    low = " ".join(str(level or "").lower().split())
    with _DEVICE_LOCK:
        volume = _device["volume"]
        if re.search(r"\bun-?mute\b|\bsound on\b", low):
            _device["muted"] = False
            if volume == 0:
                _device["volume"] = volume = DEFAULT_VOLUME
            message = f"Okay, I am back at {volume} percent"
        elif re.search(r"\b(mute|silent|silence|off)\b", low):
            _device["muted"] = True
            message = "Okay, I am muted"
        else:
            number = re.search(r"(?<!\d)(\d{1,3})(?!\d)", low)
            up, down = _UP_RE.search(low), _DOWN_RE.search(low)
            direction = None
            if up and down:
                direction = "up" if up.start() < down.start() else "down"
            elif up:
                direction = "up"
            elif down:
                direction = "down"

            new = None
            if re.search(r"\b(max|maximum|full|loudest|highest)\b", low):
                new = 100
            elif re.search(r"\b(min|minimum|lowest|quietest|softest)\b", low):
                new = LOWEST
            elif re.search(r"\bhalf\b", low):
                new = 50
            elif re.search(r"\b(default|normal)\b", low):
                new = DEFAULT_VOLUME
            elif direction is None and number:
                new = _clamp(number.group(1))

            if new is not None:
                _device["muted"] = False
                _device["volume"] = new
                message = f"Okay, volume set to {new} percent"
            elif direction:
                _device["muted"] = False  # "louder" while muted brings her back first
                if number:
                    delta = max(1, int(number.group(1)))
                elif re.search(r"\b(bit|little|slightly|touch|tad)\b", low):
                    delta = SMALL_STEP
                elif re.search(r"\b(lot|much|way|far)\b", low):
                    delta = BIG_STEP
                else:
                    delta = STEP
                if direction == "up":
                    if volume >= 100:
                        message = "I am already at the maximum volume"
                    else:
                        _device["volume"] = _clamp(volume + delta)
                        message = f"Okay, volume up to {_device['volume']} percent"
                else:
                    if volume <= FLOOR:
                        message = "I am already at the lowest volume"
                    else:
                        _device["volume"] = max(FLOOR, _clamp(volume - delta))
                        message = f"Okay, volume down to {_device['volume']} percent"
            else:
                return "I did not catch that. Say louder, quieter, or a volume from 0 to 100"
        _device_save()
        return message


def get_volume() -> str:
    """Say the current volume."""
    with _DEVICE_LOCK:
        if _device["muted"]:
            return f"I am muted, the volume is stored at {_device['volume']} percent"
        return f"The volume is at {_device['volume']} percent"



# =============================================================================
# EXTRA TOOLS: math, units, money, forecast, dates, fun, notes, lists, pc status
# No new API keys. Free keyless services: Open-Meteo, Frankfurter, CoinGecko,
# Wikipedia, dictionaryapi.dev, MyMemory, Nager.Date, icanhazdadjoke, uselessfacts.
# Optional .env settings: DEFAULT_LOCATION=Prague, DEFAULT_COUNTRY=CZ,
#   DISABLED_TOOLS=fun_fact,pc_status (comma separated), USER_DATA_FILE=...
# Results are written to be spoken: short, no emoji, no trailing period.
# =============================================================================
UA = {"User-Agent": "KateVoiceAssistant/1.0 (personal project)"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _get(url: str, params: dict = None, headers: dict = None):
    """GET a JSON document. Returns None on any failure (the key or URL never leaks into speech)."""
    try:
        response = _req("GET", url, params=params, headers={**UA, **(headers or {})}, timeout=10)
        if response.status_code != 200:
            return None
        return response.json()
    except (requests.RequestException, ValueError):
        return None


def _num(x) -> str:
    """A number as it should be spoken."""
    if isinstance(x, float):
        if math.isnan(x) or math.isinf(x):
            return "not a number"
        if x == int(x) and abs(x) < 1e15:
            x = int(x)
    if isinstance(x, int):
        if abs(x) < 10 ** 15:
            return f"{x:,}"
        text = f"{x:.6g}"
    elif abs(x) >= 1e15 or 0 < abs(x) < 1e-4:
        text = f"{x:.4g}"
    else:
        return f"{round(x, 6):,.6f}".rstrip("0").rstrip(".")
    return re.sub(r"e([+-]?)0*(\d+)", lambda m: f" times 10 to the {'minus ' if m.group(1) == '-' else ''}{m.group(2)}", text)


def _short(x: float) -> str:
    """Rounded for unit and money answers: 2 decimals normally, more for tiny values."""
    if x == 0:
        return "0"
    if abs(x) >= 1000:
        return _num(round(x))
    if abs(x) >= 1:
        return _num(round(x, 2))
    return _num(float(f"{x:.3g}"))


def _clock(hour: int, minute: int) -> str:
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def _fmt_date(d: date, weekday: bool = True) -> str:
    base = f"{MONTHS[d.month - 1]} {d.day}"
    return f"{WEEKDAYS[d.weekday()]}, {base}" if weekday else base


def _join(items: list) -> str:
    items = [str(i) for i in items]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


# =============================================================================
# 1. calculate
# =============================================================================
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
        ast.Pow: operator.pow}
_UN = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_FUNCS = {
    "sqrt": math.sqrt, "abs": abs, "round": round, "floor": math.floor, "ceil": math.ceil,
    "ln": math.log, "log": math.log10, "exp": math.exp,
    "factorial": lambda x: math.factorial(int(x)) if 0 <= x <= 170 and x == int(x) else (_ for _ in ()).throw(ValueError()),
    "sin": lambda x: math.sin(math.radians(x)),   # degrees: that is what people mean when they talk
    "cos": lambda x: math.cos(math.radians(x)),
    "tan": lambda x: math.tan(math.radians(x)),
}
_CONSTS = {"pi": math.pi, "e": math.e}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and a not in (0, 1, -1) and abs(b) * math.log10(abs(a)) > 300:
            raise OverflowError
        return _BIN[type(node.op)](a, b)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UN:
        return _UN[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    raise ValueError("unsupported")


def _average_expr(numbers: str) -> str:
    values = re.findall(r"\d+(?:\.\d+)?", numbers)
    return f"(({'+'.join(values)})/{len(values)})" if values else "0"


def _words_to_math(text: str) -> str:
    low = " " + text.lower().strip().rstrip("?=.") + " "
    low = re.sub(r"(?<=\d),(?=\d{3}\b)", "", low)                       # 1,000 -> 1000
    low = re.sub(r"\b(what is|what's|calculate|compute|equals?)\b", " ", low)
    low = re.sub(r"(\d+(?:\.\d+)?)\s*(?:%|percent)\s*of\b\s*", r"(\1/100)*", low)
    n = r"(\d+(?:\.\d+)?)"
    low = re.sub(rf"{n}\s*(?:%|percent)\s*(?:off|discount)(?: of| on| from)?\s*{n}", r"(\2*(1-\1/100))", low)        # 20% off 80
    low = re.sub(rf"{n}\s*(?:\+|plus)\s*{n}\s*(?:%|percent)", r"(\1*(1+\2/100))", low)                       # 100 plus 21%
    low = re.sub(rf"{n}\s*(?:-|minus)\s*{n}\s*(?:%|percent)", r"(\1*(1-\2/100))", low)                        # 100 minus 20%
    low = re.sub(rf"what (?:percent|percentage) is {n} of {n}", r"(\1/\2*100)", low)                            # what percent is 20 of 80
    low = re.sub(rf"{n} is what (?:percent|percentage) of {n}", r"(\1/\2*100)", low)
    low = re.sub(rf"(?:factorial of {n}|{n}\s*factorial)", lambda m: f"factorial({m.group(1) or m.group(2)})", low)
    low = re.sub(r"(?:average|mean) of ([\d.,\sand]+)", lambda m: _average_expr(m.group(1)), low)
    low = re.sub(r"square root of\s*(\d+(?:\.\d+)?)", r"sqrt(\1)", low)
    low = re.sub(r"(\d+(?:\.\d+)?)\s*squared", r"(\1)**2", low)
    low = re.sub(r"(\d+(?:\.\d+)?)\s*cubed", r"(\1)**3", low)
    for pattern, symbol in ((r"\bto the power of\b", "**"), (r"\bplus\b", "+"), (r"\bminus\b", "-"),
                            (r"\b(?:multiplied by|times)\b", "*"), (r"\b(?:divided by|over)\b", "/"),
                            (r"\b(?:modulo|mod)\b", "%"), (r"\^", "**"), ("×", "*"), ("÷", "/")):
        low = re.sub(pattern, f" {symbol} ", low)
    low = re.sub(r"(?<=[\d)])\s*x\s*(?=[\d(])", " * ", low)
    return low.strip()


def calculate(expression: str = "") -> str:
    """Evaluate a math expression safely."""
    text = _words_to_math(expression)
    if not text:
        return "Tell me what to calculate"
    try:
        return _num(_eval(ast.parse(text, mode="eval")))
    except ZeroDivisionError:
        return "You cannot divide by zero"
    except OverflowError:
        return "That number is far too big for me"
    except (ValueError, SyntaxError, TypeError):
        return "Sorry, I could not work that out"


# =============================================================================
# 2. convert_units
# =============================================================================
_UNITS = {}   # alias -> (category, factor to the base unit, singular, plural)


def _def(category: str, factor: float, singular: str, plural: str, *aliases: str) -> None:
    for name in {singular, plural, *aliases}:
        _UNITS[name] = (category, factor, singular, plural)


_def("length", 0.001, "millimeter", "millimeters", "mm")
_def("length", 0.01, "centimeter", "centimeters", "cm")
_def("length", 1, "meter", "meters", "m")
_def("length", 1000, "kilometer", "kilometers", "km")
_def("length", 0.0254, "inch", "inches", "in")
_def("length", 0.3048, "foot", "feet", "ft")
_def("length", 0.9144, "yard", "yards", "yd")
_def("length", 1609.344, "mile", "miles", "mi")
_def("length", 1852, "nautical mile", "nautical miles")
_def("mass", 1e-6, "milligram", "milligrams", "mg")
_def("mass", 0.001, "gram", "grams", "g")
_def("mass", 1, "kilogram", "kilograms", "kg", "kilo", "kilos")
_def("mass", 1000, "tonne", "tonnes", "ton", "tons", "metric ton")
_def("mass", 0.028349523125, "ounce", "ounces", "oz")
_def("mass", 0.45359237, "pound", "pounds", "lb", "lbs")
_def("mass", 6.35029318, "stone", "stone")
_def("volume", 0.001, "milliliter", "milliliters", "ml")
_def("volume", 1, "liter", "liters", "l")
_def("volume", 3.785411784, "gallon", "gallons", "us gallon", "us gallons")
_def("volume", 0.946352946, "quart", "quarts")
_def("volume", 0.473176473, "pint", "pints")
_def("volume", 0.2365882365, "cup", "cups")
_def("volume", 0.0295735296, "fluid ounce", "fluid ounces", "fl oz")
_def("volume", 0.01478676478, "tablespoon", "tablespoons", "tbsp")
_def("volume", 0.00492892159, "teaspoon", "teaspoons", "tsp")
_def("speed", 1, "meter per second", "meters per second", "m/s", "mps")
_def("speed", 1 / 3.6, "kilometer per hour", "kilometers per hour", "km/h", "kmh", "kph")
_def("speed", 0.44704, "mile per hour", "miles per hour", "mph")
_def("speed", 0.514444, "knot", "knots", "kn")
_def("area", 1, "square meter", "square meters", "sq m", "m2")
_def("area", 1e6, "square kilometer", "square kilometers", "sq km", "km2")
_def("area", 1e4, "hectare", "hectares", "ha")
_def("area", 4046.8564224, "acre", "acres")
_def("area", 0.09290304, "square foot", "square feet", "sq ft")
_def("area", 2589988.110336, "square mile", "square miles", "sq mi")
_def("time", 1, "second", "seconds", "sec", "s")
_def("time", 60, "minute", "minutes", "min")
_def("time", 3600, "hour", "hours", "hr", "h")
_def("time", 86400, "day", "days")
_def("time", 604800, "week", "weeks")
_def("time", 31536000, "year", "years")
_def("energy", 1, "joule", "joules", "j")
_def("energy", 1000, "kilojoule", "kilojoules", "kj")
_def("energy", 4184, "calorie", "calories", "kcal", "kilocalorie", "kilocalories", "food calorie")
_def("energy", 3.6e6, "kilowatt hour", "kilowatt hours", "kwh")
_def("pressure", 1, "pascal", "pascals", "pa")
_def("pressure", 1000, "kilopascal", "kilopascals", "kpa")
_def("pressure", 1e5, "bar", "bars")
_def("pressure", 100, "millibar", "millibars", "mbar")
_def("pressure", 6894.757, "psi", "pounds per square inch")
_def("pressure", 101325, "atmosphere", "atmospheres", "atm")
_def("pressure", 133.322, "millimeter of mercury", "millimeters of mercury", "mmhg")
_def("power", 1, "watt", "watts", "w")
_def("power", 1000, "kilowatt", "kilowatts", "kw")
_def("power", 745.7, "horsepower", "horsepowers", "hp")
_def("data", 1, "byte", "bytes")
_def("data", 1e3, "kilobyte", "kilobytes", "kb")
_def("data", 1e6, "megabyte", "megabytes", "mb")
_def("data", 1e9, "gigabyte", "gigabytes", "gb")
_def("data", 1e12, "terabyte", "terabytes", "tb")

_TEMPS = {"c": "Celsius", "celsius": "Celsius", "centigrade": "Celsius",
          "f": "Fahrenheit", "fahrenheit": "Fahrenheit",
          "k": "Kelvin", "kelvin": "Kelvin"}


def _unit_key(name: str) -> str:
    low = " ".join(str(name).lower().replace("°", " ").split())
    low = low.replace("metre", "meter").replace("litre", "liter").replace("squared", "")
    low = re.sub(r"\bdegrees?\b", " ", low)
    return " ".join(low.split())


def convert_units(value: str = "", from_unit: str = "", to_unit: str = "") -> str:
    """Convert between units of length, mass, volume, speed, area, time, data and temperature."""
    amount = _amount(value)
    if amount is None:
        return "Tell me the number to convert"
    a, b = _unit_key(from_unit), _unit_key(to_unit)
    if a in _TEMPS and b in _TEMPS:
        src, dst = _TEMPS[a], _TEMPS[b]
        celsius = {"Celsius": amount, "Fahrenheit": (amount - 32) * 5 / 9, "Kelvin": amount - 273.15}[src]
        result = {"Celsius": celsius, "Fahrenheit": celsius * 9 / 5 + 32, "Kelvin": celsius + 273.15}[dst]
        unit = lambda n: n if n == "Kelvin" else f"degrees {n}"
        return f"{_short(amount)} {unit(src)} is about {_short(result)} {unit(dst)}"
    ua, ub = _UNITS.get(a), _UNITS.get(b)
    if not ua or not ub:
        return f"Sorry, I do not know how to convert {from_unit} to {to_unit}"
    if ua[0] != ub[0]:
        return f"I cannot convert {ua[3]} to {ub[3]}, they measure different things"
    result = amount * ua[1] / ub[1]
    name = lambda unit, n: unit[2] if n == 1 else unit[3]
    return f"{_short(amount)} {name(ua, amount)} is about {_short(result)} {name(ub, round(result, 2))}"


# =============================================================================
# 3. convert_currency, 4. get_crypto_price
# =============================================================================
_CURRENCY_WORDS = {
    "dollar": "USD", "us dollar": "USD", "american dollar": "USD", "buck": "USD",
    "euro": "EUR", "pound": "GBP", "british pound": "GBP", "sterling": "GBP",
    "koruna": "CZK", "czech koruna": "CZK", "crown": "CZK", "czech crown": "CZK", "kc": "CZK",
    "yen": "JPY", "zloty": "PLN", "franc": "CHF", "swiss franc": "CHF", "forint": "HUF",
    "canadian dollar": "CAD", "australian dollar": "AUD", "yuan": "CNY", "renminbi": "CNY",
    "rupee": "INR", "swedish krona": "SEK", "krona": "SEK", "norwegian krone": "NOK",
    "danish krone": "DKK", "lira": "TRY", "real": "BRL", "won": "KRW", "mexican peso": "MXN",
    "new zealand dollar": "NZD", "rand": "ZAR", "shekel": "ILS", "leu": "RON", "lev": "BGN",
}
_CURRENCY_NAMES = {
    "USD": "US dollars", "EUR": "euros", "GBP": "British pounds", "CZK": "Czech korunas",
    "JPY": "Japanese yen", "PLN": "Polish zloty", "CHF": "Swiss francs", "HUF": "Hungarian forint",
    "CAD": "Canadian dollars", "AUD": "Australian dollars", "CNY": "Chinese yuan",
    "INR": "Indian rupees", "SEK": "Swedish kronor", "NOK": "Norwegian kroner",
    "DKK": "Danish kroner", "TRY": "Turkish lira", "BRL": "Brazilian reals", "KRW": "South Korean won",
}


def _currency_code(text: str):
    low = " ".join(str(text).lower().replace(".", "").split())
    if re.fullmatch(r"[a-z]{3}", low) and low.upper() in {*_CURRENCY_NAMES, *_CURRENCY_WORDS.values()}:
        return low.upper()
    for candidate in (low, low[:-1] if low.endswith("s") else low, low[:-2] if low.endswith("es") else low):
        if candidate in _CURRENCY_WORDS:
            return _CURRENCY_WORDS[candidate]
    if re.fullmatch(r"[a-z]{3}", low):
        return low.upper()
    return None


_RATE_CACHE = {}


def _rate(src: str, dst: str):
    """(rate, is_stale). Fresh rates are reused for an hour; an old one is the fallback when offline."""
    hit = _RATE_CACHE.get((src, dst))
    if hit and time.time() - hit[1] < 3600:
        return hit[0], False
    data = _get("https://api.frankfurter.dev/v1/latest", {"base": src, "symbols": dst})
    rate = ((data or {}).get("rates") or {}).get(dst)
    if rate:
        _RATE_CACHE[(src, dst)] = (rate, time.time())
        return rate, False
    return (hit[0], True) if hit else (None, False)


def convert_currency(amount: str = "1", from_currency: str = "", to_currency: str = "") -> str:
    """Convert money using the European Central Bank rates."""
    raw = "" if amount is None else str(amount).strip()
    value = _amount(raw) if raw else 1.0
    if value is None:
        return "Tell me the amount to convert"
    src, dst = _currency_code(from_currency), _currency_code(to_currency)
    if not src or not dst:
        return "I did not recognize one of those currencies"
    if src == dst:
        return f"That is the same currency, {_short(value)}"
    rate, stale = _rate(src, dst)
    if not rate:
        return "Sorry, I could not get the exchange rate for that"
    name = lambda code: _CURRENCY_NAMES.get(code, code)
    text = f"{_short(value)} {name(src)} is about {_short(value * rate)} {name(dst)}"
    return text + (", using my last known rate because I am offline" if stale else "")


_COINS = {"btc": "bitcoin", "eth": "ethereum", "ether": "ethereum", "sol": "solana", "doge": "dogecoin",
          "xrp": "ripple", "ada": "cardano", "ltc": "litecoin", "bnb": "binancecoin", "dot": "polkadot",
          "xmr": "monero", "usdt": "tether", "ton": "the-open-network", "toncoin": "the-open-network",
          "trx": "tron", "tron": "tron", "bitcoin cash": "bitcoin-cash", "binance coin": "binancecoin"}


def get_crypto_price(coin: str = "bitcoin", currency: str = "USD") -> str:
    """Current price of a cryptocurrency."""
    low = " ".join(str(coin or "bitcoin").lower().split())
    coin_id = _COINS.get(low, low.replace(" ", "-"))
    code = _currency_code(currency or "USD") or "USD"
    data = _get("https://api.coingecko.com/api/v3/simple/price",
                {"ids": coin_id, "vs_currencies": code.lower(), "include_24hr_change": "true"})
    entry = (data or {}).get(coin_id)
    if not entry or code.lower() not in entry:
        return f"Sorry, I could not find a price for {coin}"
    price = entry[code.lower()]
    change = entry.get(f"{code.lower()}_24h_change")
    text = f"{coin_id.replace('-', ' ').title()} is at {_short(price)} {_CURRENCY_NAMES.get(code, code)}"
    if isinstance(change, (int, float)):
        text += f", {'up' if change >= 0 else 'down'} {abs(change):.1f} percent in the last 24 hours"
    return text


# =============================================================================
# 5. define_word, 6. wiki_summary, 7. translate, 8. spell_word
# =============================================================================
def define_word(word: str = "") -> str:
    """Dictionary definition of an English word: the main meaning, a second one, and an example."""
    word = (word or "").strip().lower()
    if not word:
        return "Tell me which word"
    data = _get(f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(word)}")
    try:
        meanings = data[0]["meanings"]
        first = meanings[0]
        text = f"{word}, a {first['partOfSpeech']}: {first['definitions'][0]['definition'].strip().rstrip('.')}"
        second = next((m for m in meanings[1:] if m["partOfSpeech"] != first["partOfSpeech"]), None)
        if second:
            text += f". It can also be a {second['partOfSpeech']}: {second['definitions'][0]['definition'].strip().rstrip('.')}"
        example = next((d["example"] for m in meanings for d in m["definitions"] if d.get("example")), "")
        if example:
            text += f". For example: {example.strip().rstrip('.')}"
        return text
    except (TypeError, KeyError, IndexError):
        return f"I could not find a definition for {word}"


def wiki_summary(topic: str = "", detail: str = "short") -> str:
    """Summary of a topic from Wikipedia: two sentences, or about six when more is wanted."""
    topic = (topic or "").strip()
    if not topic:
        return "Tell me what to look up"
    found = _get("https://en.wikipedia.org/w/api.php",
                 {"action": "opensearch", "search": topic, "limit": 1, "format": "json"})
    try:
        title = found[1][0]
    except (TypeError, IndexError):
        return f"I could not find anything about {topic}"
    long = str(detail or "").lower().startswith(("l", "d", "m", "f"))
    if long:   # the whole intro section, not just the summary
        extract = _get("https://en.wikipedia.org/w/api.php",
                       {"action": "query", "prop": "extracts", "exintro": 1, "explaintext": 1,
                        "titles": title, "format": "json", "redirects": 1})
        try:
            page = next(iter(extract["query"]["pages"].values()))
            text = page.get("extract") or ""
        except (TypeError, KeyError, StopIteration):
            text = ""
    else:
        page = _get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'))}")
        if page and page.get("type") == "disambiguation":
            return f"{title} could mean many things, be more specific"
        text = (page or {}).get("extract") or ""
    if not text:
        return f"I could not read the article about {topic}"
    text = re.sub(r"\s*\([^)]*\)", "", text)
    return _first_sentences(text, 6 if long else 2, 1100 if long else 450).rstrip(".")


_LANGUAGES = {"czech": "cs", "german": "de", "french": "fr", "spanish": "es", "italian": "it",
              "polish": "pl", "slovak": "sk", "russian": "ru", "portuguese": "pt", "dutch": "nl",
              "swedish": "sv", "japanese": "ja", "chinese": "zh-CN", "korean": "ko",
              "ukrainian": "uk", "hungarian": "hu", "turkish": "tr", "arabic": "ar", "greek": "el",
              "hindi": "hi", "norwegian": "no", "danish": "da", "finnish": "fi", "latin": "la",
              "english": "en"}


def translate(text: str = "", language: str = "", from_language: str = "") -> str:
    """Translate text from English into another language, or from another language back into English."""
    text = (text or "").strip()[:500]
    low = (language or "").strip().lower()
    source = (from_language or "english").strip().lower()
    code = _LANGUAGES.get(low) or (low if re.fullmatch(r"[a-z]{2}", low) else None)
    source_code = _LANGUAGES.get(source) or (source if re.fullmatch(r"[a-z]{2}", source) else None)
    if not text:
        return "Tell me what to translate"
    if not code:
        return "Tell me which language to translate into"
    if not source_code:
        return f"Sorry, I do not know the language {from_language}"
    if source_code == code:
        name = low.title() if low in _LANGUAGES else code
        if code == "en":
            return "That is already English, so tell me which language you want it in"
        return f"That is already {name}"
    data = _get("https://api.mymemory.translated.net/get", {"q": text, "langpair": f"{source_code}|{code}"})
    try:
        if int(data["responseStatus"]) != 200:
            raise ValueError
        result = data["responseData"]["translatedText"].strip()
    except (TypeError, KeyError, ValueError):
        return "Sorry, the translation service did not answer"
    name = low.title() if low in _LANGUAGES else code
    return f"in {name} that is {result}"


def spell_word(word: str = "") -> str:
    """Spell a word letter by letter."""
    word = (word or "").strip()
    if not word:
        return "Tell me which word to spell"
    names = {"-": "dash", "'": "apostrophe", " ": "space"}
    letters = ", ".join(names.get(c, c.upper()) for c in word)
    return f"{word.lower()} is spelled {letters}"


# =============================================================================
# 9-13. Places: world_time, get_forecast, get_sun_times, get_air_quality
# =============================================================================
_GEO_CACHE = {}


def _geocode(query: str):
    query = (query or "").strip() or _default_location()
    if not query:
        return None
    key = query.lower()
    if key in _GEO_CACHE:
        return _GEO_CACHE[key]
    name, _, qualifier = query.partition(",")
    data = _get("https://geocoding-api.open-meteo.com/v1/search",
                {"name": name.strip(), "count": 5, "language": "en", "format": "json"})
    results = (data or {}).get("results") or []
    if not results:
        return None
    chosen = results[0]
    wanted = qualifier.strip().lower()
    if wanted:
        for r in results:
            if wanted in f"{r.get('country', '')} {r.get('admin1', '')} {r.get('country_code', '')}".lower():
                chosen = r
                break
    _GEO_CACHE[key] = chosen
    return chosen


def _no_place(location: str) -> str:
    return f"I could not find a place called {location}" if (location or "").strip() else "Tell me which place you mean"


def _world_time_one(location: str = "") -> str:
    """Current local date and time in another city."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"],
                 "current": "temperature_2m", "timezone": "auto"})
    if not data or "utc_offset_seconds" not in data:
        return "Sorry, I could not get the time there"
    local = datetime.now(timezone.utc) + timedelta(seconds=data["utc_offset_seconds"])
    text = f"{WEEKDAYS[local.weekday()]}, {MONTHS[local.month - 1]} {local.day}, {_clock(local.hour, local.minute)}"
    diff = (data["utc_offset_seconds"] - time.localtime().tm_gmtoff) / 3600
    if diff == 0:
        return text + ", the same time as here"
    unit = "hour" if abs(diff) == 1 else "hours"
    return text + f", {_num(abs(diff))} {unit} {'ahead of' if diff > 0 else 'behind'} you"


def world_time(location: str = "") -> str:
    """Local time in one or several places ('Tokyo and London')."""
    places = [p.strip() for p in re.split(r",|;|\band\b", location or "") if p.strip()][:4]
    if len(places) <= 1:
        return _world_time_one(places[0] if places else location)
    return "; ".join(f"{p.title()}: {_world_time_one(p)}" for p in places)


_WMO = {0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
        51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
        61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
        71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
        80: "light rain showers", 81: "rain showers", 82: "heavy rain showers",
        85: "snow showers", 86: "heavy snow showers", 95: "thunderstorm", 96: "thunderstorm with hail",
        99: "thunderstorm with hail"}


def _day_index(day: str, dates: list) -> object:
    """today=0 ... or 'week' for the overview; None if not understood."""
    low = (day or "today").lower().strip()
    if re.search(r"week|next days|coming days|few days", low):
        return "week"
    if "day after" in low:
        return 2
    if "tomorrow" in low:
        return 1
    if re.search(r"today|tonight|now|^$", low):
        return 0
    match = re.search(r"in (\d+) days?", low)
    if match:
        return int(match.group(1))
    for i, name in enumerate(WEEKDAYS):
        if name.lower() in low:
            today = date.fromisoformat(dates[0]).weekday()
            return (i - today) % 7
    return None


_WET_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}
_SNOW_CODES = {71, 73, 75, 77, 85, 86}


def _advice(code: int, tmax: float, tmin: float, rain, uv=None) -> str:
    """What to do about the weather: umbrella, coat, water, sunscreen, ice."""
    snow = code in _SNOW_CODES
    tips = []
    if snow:
        tips.append("dress warmly because of the snow")
    elif code in _WET_CODES or (isinstance(rain, (int, float)) and rain >= 60):
        tips.append("take an umbrella")
    if tmax <= 5 and not snow:
        tips.append("wear a warm coat")
    elif tmax >= 28:
        tips.append("drink plenty of water")
    if isinstance(uv, (int, float)) and uv >= 6 and code not in _WET_CODES:
        tips.append("wear sunscreen")
    if tmin <= 0:
        tips.append("watch for ice in the morning")
    return _join(tips)


def _forecast_text(place: dict, day: str = "today") -> str:
    """Forecast sentence for one day or the week. Raises ValueError with a speakable message."""
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 7,
                 "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                          "precipitation_probability_max,wind_speed_10m_max,uv_index_max"})
    daily = (data or {}).get("daily")
    if not daily:
        raise ValueError("Sorry, I could not get the forecast")
    dates = daily["time"]
    index = _day_index(day, dates)
    if index is None or (index != "week" and index >= len(dates)):
        raise ValueError("I can only give the forecast for the next seven days")

    def one(i: int, label: bool) -> str:
        code = daily["weather_code"][i]
        hi, lo = round(daily["temperature_2m_max"][i]), round(daily["temperature_2m_min"][i])
        text = f"{_WMO.get(code, 'mixed weather')}, high of {hi} and low of {lo} degrees Celsius"
        rain = daily["precipitation_probability_max"][i]
        if isinstance(rain, (int, float)) and rain >= 20:
            text += f", {round(rain)} percent chance of precipitation"
        wind = daily["wind_speed_10m_max"][i]
        if not label:
            if isinstance(wind, (int, float)) and wind >= 30:
                text += f", windy with gusts up to {round(wind)} kilometers per hour"
            uv = (daily.get("uv_index_max") or [None] * 7)[i]
            tip = _advice(code, hi, lo, rain, uv)
            if tip:
                text += f", so {tip}"
        return (WEEKDAYS[date.fromisoformat(dates[i]).weekday()] + " " + text) if label else text

    if index == "week":
        return "; ".join(one(i, True) for i in range(1, 6))
    return one(index, False)


def get_forecast(location: str = "", day: str = "today") -> str:
    """Weather forecast for the next days, with practical advice."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    try:
        return _forecast_text(place, day)
    except ValueError as exc:
        return str(exc)


def _sun_times(place: dict):
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 1, "daily": "sunrise,sunset"})
    try:
        return (datetime.fromisoformat(data["daily"]["sunrise"][0]),
                datetime.fromisoformat(data["daily"]["sunset"][0]))
    except (TypeError, KeyError, IndexError, ValueError):
        raise ValueError("Sorry, I could not get the sun times")


def get_sun_times(location: str = "") -> str:
    """Sunrise, sunset and daylight length today."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    try:
        rise, sset = _sun_times(place)
    except ValueError as exc:
        return str(exc)
    span = int((sset - rise).total_seconds() // 60)
    return (f"sunrise at {_clock(rise.hour, rise.minute)} and sunset at {_clock(sset.hour, sset.minute)}, "
            f"that is {span // 60} hours {span % 60} minutes of daylight")


def _air_data(place: dict):
    """(aqi, label, fine_dust_or_None). Raises ValueError with a speakable message."""
    data = _get("https://air-quality-api.open-meteo.com/v1/air-quality",
                {"latitude": place["latitude"], "longitude": place["longitude"],
                 "current": "european_aqi,pm2_5,pm10"})
    current = (data or {}).get("current") or {}
    aqi = current.get("european_aqi")
    if aqi is None:
        raise ValueError("Sorry, I could not get the air quality there")
    for limit, label in ((20, "good"), (40, "fair"), (60, "moderate"), (80, "poor"), (100, "very poor")):
        if aqi < limit:
            break
    else:
        label = "extremely poor"
    return aqi, label, current.get("pm2_5")


def get_air_quality(location: str = "") -> str:
    """Current air quality (European index), fine dust and what to do about it."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    try:
        aqi, label, pm = _air_data(place)
    except ValueError as exc:
        return str(exc)
    text = f"air quality is {label}, index {round(aqi)}"
    if pm is not None:
        text += f", fine dust {round(pm)} micrograms per cubic meter"
    if label == "moderate":
        text += ", sensitive people may want to take it easy outside"
    elif label == "poor":
        text += ", better to limit outdoor exercise and keep windows closed"
    elif label in ("very poor", "extremely poor"):
        text += ", stay indoors if you can, especially with asthma or heart problems"
    return text


def rain_check(location: str = "", hours: str = "12") -> str:
    """Will it rain in the next hours? When it starts and stops."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    try:
        span = max(1, min(48, int(re.search(r"\d+", str(hours or "12")).group())))
    except (AttributeError, ValueError):
        span = 12
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 3, "hourly": "precipitation_probability,precipitation"})
    try:
        times = [datetime.fromisoformat(x) for x in data["hourly"]["time"]]
        probs = data["hourly"]["precipitation_probability"]
        mms = data["hourly"]["precipitation"]
        now = (datetime.now(timezone.utc) + timedelta(seconds=data["utc_offset_seconds"])).replace(
            tzinfo=None, minute=0, second=0, microsecond=0)
    except (TypeError, KeyError, ValueError):
        return "Sorry, I could not get the rain forecast"
    window = [(t_, p or 0, m or 0) for t_, p, m in zip(times, probs, mms) if now <= t_ < now + timedelta(hours=span)]
    if not window:
        return "Sorry, I could not get the rain forecast"
    wet = [i for i, (_, p, m) in enumerate(window) if p >= 50 or m >= 0.3]
    if not wet:
        top = max(p for _, p, _ in window)
        return f"no rain expected in the next {span} hours, the highest chance is {round(top)} percent"
    start = wet[0]
    end = start
    while end + 1 < len(window) and (end + 1) in wet:
        end += 1

    def when(stamp: datetime) -> str:
        day = "" if stamp.date() == now.date() else ("tomorrow " if stamp.date() == now.date() + timedelta(days=1) else WEEKDAYS[stamp.weekday()] + " ")
        return f"{day}{_clock(stamp.hour, stamp.minute)}"

    first, last = window[start][0], window[end][0] + timedelta(hours=1)
    total = sum(m for _, _, m in window[start:end + 1])
    text = ("precipitation is likely right now" if first <= now else f"precipitation is likely from about {when(first)}")
    text += f" until about {when(last)}" if end < len(window) - 1 else f" for the rest of the next {span} hours"
    if total >= 0.3:
        text += f", around {_num(round(total, 1))} millimeters"
    return text + ", take an umbrella"


# =============================================================================
# 14-15. Dates: days_until, next_holiday   16. moon_phase
# =============================================================================
def _easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 19 * l) // 433
    month = (h + l - 7 * m + 90) // 25
    return date(year, month, (h + l - 7 * m + 33 * month + 19) % 32)


_FIXED_DAYS = {"christmas eve": (12, 24), "christmas": (12, 25), "new years eve": (12, 31),
               "new year": (1, 1), "new years": (1, 1), "halloween": (10, 31),
               "valentine": (2, 14), "valentines": (2, 14), "st patricks": (3, 17),
               "may day": (5, 1)}


def _parse_date(text: str, today: date):
    low = " ".join(re.sub(r"[']", "", text.lower()).replace(",", " ").split())
    low = re.sub(r"^(the|on|until|to)\s+", "", low)
    low = re.sub(r"\bday\b$", "", low).strip()
    if low in ("today", "now"):
        return today
    if low == "tomorrow":
        return today + timedelta(days=1)
    if low == "yesterday":
        return today - timedelta(days=1)

    def roll(month: int, day: int, year=None):
        if year:
            return date(year, month, day)
        d = date(today.year, month, day)
        return d if d >= today else date(today.year + 1, month, day)

    try:
        if low.startswith("easter"):
            d = _easter(today.year)
            return d if d >= today else _easter(today.year + 1)
        for name in sorted(_FIXED_DAYS, key=len, reverse=True):
            if low.startswith(name):
                return roll(*_FIXED_DAYS[name])
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", low)
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = re.fullmatch(r"(\d{1,2})\.\s*(\d{1,2})\.?\s*(\d{4})?", low)        # 24.12. or 24.12.2026
        if m:
            return roll(int(m[2]), int(m[1]), int(m[3]) if m[3] else None)
        names = "|".join(n.lower() for n in MONTHS) + "|" + "|".join(n[:3].lower() for n in MONTHS)
        m = re.fullmatch(rf"(\d{{1,2}})(?:st|nd|rd|th)?(?: of)? ({names})[a-z]*(?: (\d{{4}}))?", low)
        if not m:
            m2 = re.fullmatch(rf"({names})[a-z]* (\d{{1,2}})(?:st|nd|rd|th)?(?: (\d{{4}}))?", low)
            if m2:
                m = (None, m2[2], m2[1], m2[3])
        if m:
            month = next(i + 1 for i, n in enumerate(MONTHS) if n.lower().startswith(m[2][:3]))
            return roll(month, int(m[1]), int(m[3]) if m[3] else None)
    except ValueError:
        return None
    return None


def days_until(target: str = "") -> str:
    """How many days until (or since) a date or holiday."""
    today = date.today()
    d = _parse_date(target or "", today)
    if d is None:
        return "Sorry, I did not understand that date. Try something like December 25 or Easter"
    n = (d - today).days
    when = _fmt_date(d)
    if n == 0:
        return f"That is today, {when}"
    if n == 1:
        return f"That is tomorrow, {when}"
    if n == -1:
        return f"That was yesterday, {when}"
    if n < 0:
        return f"That was {-n} days ago, on {when}"
    weeks = f", about {round(n / 7)} weeks" if n >= 21 else ""
    return f"That is in {n} days{weeks}, on {when}"


_COUNTRIES = {"czech republic": "CZ", "czechia": "CZ", "czech": "CZ", "slovakia": "SK", "poland": "PL",
              "germany": "DE", "austria": "AT", "united kingdom": "GB", "uk": "GB", "england": "GB",
              "britain": "GB", "united states": "US", "usa": "US", "america": "US", "us": "US",
              "france": "FR", "spain": "ES", "italy": "IT", "canada": "CA", "australia": "AU",
              "japan": "JP", "hungary": "HU", "netherlands": "NL", "switzerland": "CH", "sweden": "SE",
              "norway": "NO", "ireland": "IE", "portugal": "PT", "greece": "GR", "belgium": "BE"}


def next_holiday(country: str = "") -> str:
    """The next public holidays in a country."""
    low = (country or "").strip().lower() or _default_country().lower()
    code = _COUNTRIES.get(low) or (low.upper() if re.fullmatch(r"[a-z]{2}", low) else None)
    if not code:
        return f"I do not know the country {country}"
    data = _get(f"https://date.nager.at/api/v3/NextPublicHolidays/{code}")
    if not data:
        return "Sorry, I could not get the holidays"
    parts = []
    for h in data[:3]:
        d = date.fromisoformat(h["date"])
        parts.append(f"{h['name']} on {_fmt_date(d)}, in {(d - date.today()).days} days")
    return "the next public holidays are " + "; ".join(parts)


def moon_phase() -> str:
    """Current phase of the moon, computed offline."""
    synodic = 29.530588853
    ref = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    age = ((datetime.now(timezone.utc) - ref).total_seconds() / 86400) % synodic
    names = ((1.85, "new moon"), (5.54, "waxing crescent"), (9.23, "first quarter"),
             (12.91, "waxing gibbous"), (16.61, "full moon"), (20.30, "waning gibbous"),
             (23.99, "last quarter"), (27.68, "waning crescent"))
    phase = next((n for limit, n in names if age < limit), "new moon")
    lit = round((1 - math.cos(2 * math.pi * age / synodic)) / 2 * 100)
    today = date.today()
    full = today + timedelta(days=round((synodic / 2 - age) % synodic))
    new = today + timedelta(days=round((synodic - age) % synodic))
    return (f"the moon is a {phase}, {lit} percent lit. The next full moon is around "
            f"{_fmt_date(full, False)} and the next new moon around {_fmt_date(new, False)}")


# =============================================================================
# 17-21. Fun: flip_coin, roll_dice, random_number, pick_random, tell_joke, fun_fact
# =============================================================================
def flip_coin() -> str:
    return f"It landed on {random.choice(['heads', 'tails'])}"


def roll_dice(sides: str = "6", count: str = "1") -> str:
    """Roll dice. Also understands '2d6' and 'd20'."""
    s = str(sides or "6").lower()
    m = re.search(r"(\d*)\s*d\s*(\d+)", s)
    if m:
        count, sides = m.group(1) or count, m.group(2)
    try:
        n = max(1, min(20, int(re.search(r"\d+", str(count or "1")).group())))
        faces = max(2, min(1000, int(re.search(r"\d+", str(sides or "6")).group())))
    except (AttributeError, ValueError):
        return "Tell me how many dice and how many sides"
    rolls = [random.randint(1, faces) for _ in range(n)]
    if n == 1:
        return f"You rolled a {rolls[0]}"
    return f"You rolled {_join(rolls)}, that makes {sum(rolls)}"


def random_number(low: str = "1", high: str = "10") -> str:
    try:
        a, b = int(float(str(low or 1))), int(float(str(high or 10)))
    except ValueError:
        return "Tell me the lowest and highest number"
    if a > b:
        a, b = b, a
    return f"Your number is {random.randint(a, b)}"


def pick_random(options: str = "") -> str:
    """Choose one of several options."""
    items = [o.strip() for o in re.split(r",|\bor\b", options or "") if o.strip()]
    if len(items) < 2:
        return "Give me at least two options to choose from"
    return f"I pick {random.choice(items)}"


_JOKES = ["I told my computer I needed a break, and now it will not stop sending me vacation ads",
          "Why do programmers prefer dark mode? Because light attracts bugs",
          "I would tell you a UDP joke, but you might not get it",
          "Why did the scarecrow win an award? He was outstanding in his field"]
_FACTS = ["Honey never spoils, jars found in ancient Egyptian tombs were still edible",
          "Octopuses have three hearts and blue blood",
          "A day on Venus is longer than a year on Venus",
          "Bananas are berries, but strawberries are not"]


_JOKE_CATEGORIES = (("Programming", ("program", "code", "coding", "computer", "tech", "developer", "software")),
                    ("Pun", ("pun", "wordplay")), ("Spooky", ("spooky", "halloween", "ghost", "scary")),
                    ("Christmas", ("christmas", "xmas", "santa")))


def tell_joke(topic: str = "") -> str:
    """A joke. Dad jokes by default; programming, pun, spooky and Christmas jokes on request."""
    low = (topic or "").lower()
    category = next((c for c, words in _JOKE_CATEGORIES if any(w in low for w in words)), "")
    if category or (low and "dad" not in low):
        data = _get(f"https://v2.jokeapi.dev/joke/{category or 'Misc'}",
                    {"safe-mode": "", "blacklistFlags": "nsfw,religious,political,racist,sexist,explicit"})
        if isinstance(data, dict) and not data.get("error"):
            if data.get("type") == "twopart":
                return f"{data.get('setup', '').strip()} {data.get('delivery', '').strip()}".strip()
            if data.get("joke"):
                return " ".join(str(data["joke"]).split())
    data = _get("https://icanhazdadjoke.com/", headers={"Accept": "application/json"})
    return (data or {}).get("joke") or random.choice(_JOKES)


def fun_fact() -> str:
    data = _get("https://uselessfacts.jsph.pl/api/v2/facts/random", {"language": "en"})
    return ((data or {}).get("text") or random.choice(_FACTS)).strip().rstrip(".")


# =============================================================================
# 22-29. Memory of the user: notes and lists (stored in user_data.json)
# =============================================================================
USER_DATA_FILE = Path(os.environ.get("USER_DATA_FILE", Path(__file__).resolve().parent.parent / "user_data.json"))
_DATA_LOCK = threading.RLock()


def _data_load() -> dict:
    try:
        data = json.loads(USER_DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    notes, lists = data.get("notes"), data.get("lists")
    # keep every other key too (the home location lives in here)
    return {**data, "notes": notes if isinstance(notes, list) else [],
            "lists": lists if isinstance(lists, dict) else {}}


def _home() -> dict:
    with _DATA_LOCK:
        home = _data_load().get("home")
    return home if isinstance(home, dict) else {}


def _default_location() -> str:
    """The home city the user told Kate, else DEFAULT_LOCATION from .env, else nothing."""
    return _home().get("query") or _env("DEFAULT_LOCATION")


def _default_country() -> str:
    return _home().get("country_code") or _env("DEFAULT_COUNTRY", "CZ")


def _data_save(data: dict) -> None:
    temp = USER_DATA_FILE.with_name(USER_DATA_FILE.name + ".tmp")
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(USER_DATA_FILE)
    except OSError as exc:
        print(f"Could not save user data: {exc}")


def add_note(text: str = "") -> str:
    text = (text or "").strip()
    if not text:
        return "Tell me what to write down"
    with _DATA_LOCK:
        data = _data_load()
        data["notes"].append({"text": text, "time": time.time()})
        _data_save(data)
        count = len(data["notes"])
        return f"Okay, I wrote that down. You have {count} {'note' if count == 1 else 'notes'}"


def _age(stamp) -> str:
    try:
        days = (date.today() - date.fromtimestamp(float(stamp))).days
    except (TypeError, ValueError, OverflowError, OSError):
        return ""
    return "" if days <= 0 else ("yesterday" if days == 1 else f"{days} days ago")


def read_notes(query: str = "") -> str:
    """Read the latest notes, or search them for a word."""
    with _DATA_LOCK:
        notes = [n for n in _data_load()["notes"] if isinstance(n, dict) and n.get("text")]
    if not notes:
        return "You have no notes"
    numbered = list(enumerate(notes, start=1))
    words = [w for w in re.findall(r"\w+", (query or "").lower()) if len(w) > 2]
    if words:
        numbered = [(i, n) for i, n in numbered if any(w in n["text"].lower() for w in words)]
        if not numbered:
            return f"I found no note about {query.strip()}"
        shown, intro = numbered[-5:], f"Notes about {query.strip()}"
    else:
        shown, intro = numbered[-5:], "Your notes"
    listed = ", ".join(f"{i}) {n['text']}" + (f" ({_age(n.get('time'))})" if _age(n.get("time")) else "") for i, n in shown)
    more = f", and {len(numbered) - len(shown)} older ones" if len(numbered) > len(shown) else ""
    return f"{intro}: {listed}{more}"


def clear_notes(which: str = "all") -> str:
    """Delete all notes, the last one, or one by number."""
    low = (which or "all").strip().lower()
    with _DATA_LOCK:
        data = _data_load()
        notes = data["notes"]
        if not notes:
            return "You have no notes"
        number = re.search(r"\d+", low)
        if "last" in low:
            notes.pop()
            message = "Okay, I deleted the last note"
        elif number:
            i = int(number.group()) - 1
            if not 0 <= i < len(notes):
                return f"You only have {len(notes)} notes"
            notes.pop(i)
            message = f"Okay, I deleted note {i + 1}"
        else:
            data["notes"] = []
            message = "Okay, all notes are deleted"
        _data_save(data)
        return message


def _list_name(name: str) -> str:
    low = " ".join(str(name or "").lower().replace("to-do", "todo").replace("to do", "todo").split())
    low = re.sub(r"\b(my|the|a|our)\b", " ", low)
    low = re.sub(r"\blist\b", " ", low)
    return " ".join(low.split()) or "shopping"


def _items(text: str) -> list:
    return [p.strip() for p in re.split(r",|\band\b", text or "") if p.strip()]


def _same(a: str, b: str) -> bool:
    a, b = a.lower().strip(), b.lower().strip()
    return a == b or a.rstrip("s") == b.rstrip("s") or (len(b) > 2 and b in a)


def add_to_list(item: str = "", list_name: str = "shopping") -> str:
    """Add things to a named list."""
    name, items = _list_name(list_name), _items(item)
    if not items:
        return "Tell me what to add"
    with _DATA_LOCK:
        data = _data_load()
        current = data["lists"].setdefault(name, [])
        added = [i for i in items if not any(i.lower() == c.lower() for c in current)]
        current.extend(added)
        _data_save(data)
    if not added:
        return f"That is already on your {name} list"
    return f"Okay, I added {_join(added)} to your {name} list"


def read_list(list_name: str = "shopping") -> str:
    """Read one list, or give an overview of all lists when asked for 'all'."""
    name = _list_name(list_name)
    if name in ("all", "everything", "lists", "all lists"):
        with _DATA_LOCK:
            lists = {k: v for k, v in _data_load()["lists"].items() if v}
        if not lists:
            return "All your lists are empty"
        return "You have " + _join([f"{k} with {len(v)} {'item' if len(v) == 1 else 'items'}" for k, v in lists.items()])
    with _DATA_LOCK:
        current = _data_load()["lists"].get(name, [])
    if not current:
        return f"Your {name} list is empty"
    return f"Your {name} list has {len(current)} {'item' if len(current) == 1 else 'items'}: {_join(current)}"


def remove_from_list(item: str = "", list_name: str = "shopping") -> str:
    name, items = _list_name(list_name), _items(item)
    with _DATA_LOCK:
        data = _data_load()
        current = data["lists"].get(name, [])
        removed = []
        for wanted in items:
            for existing in list(current):
                if _same(existing, wanted):
                    current.remove(existing)
                    removed.append(existing)
                    break
        if not removed:
            return f"I did not find that on your {name} list"
        _data_save(data)
    return f"Okay, I removed {_join(removed)} from your {name} list"


def clear_list(list_name: str = "shopping") -> str:
    name = _list_name(list_name)
    with _DATA_LOCK:
        data = _data_load()
        if not data["lists"].get(name):
            return f"Your {name} list is already empty"
        data["lists"][name] = []
        _data_save(data)
    return f"Okay, your {name} list is empty now"


# =============================================================================
# 30. pc_status (the computer Kate runs on)
# =============================================================================
def pc_status() -> str:
    parts = []
    if psutil:
        parts.append(f"processor at {round(psutil.cpu_percent(interval=0.4))} percent")
        parts.append(f"memory {round(psutil.virtual_memory().percent)} percent used")
        battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
        if battery:
            parts.append(f"battery at {round(battery.percent)} percent{', charging' if battery.power_plugged else ''}")
    try:
        free = shutil.disk_usage(Path.home().anchor or "/").free / 1e9
        parts.append(f"{round(free)} gigabytes free on the disk")
    except OSError:
        pass
    if not parts:
        return "Sorry, I could not read the computer status"
    return "the computer has " + ", ".join(parts)





# =============================================================================
# NEW: set_home_location, daily_briefing, tip_split, date_math, distance_between
# =============================================================================
def set_home_location(location: str = "") -> str:
    """Remember the user's home city: forecast, weather, air quality... use it when no place is said."""
    if not (location or "").strip():
        return "Tell me which city you live in"
    place = _geocode(location)
    if not place:
        return _no_place(location)
    name, country = place.get("name", location), place.get("country", "")
    with _DATA_LOCK:
        data = _data_load()
        data["home"] = {"query": f"{name}, {country}" if country else name, "name": name,
                        "country": country, "country_code": place.get("country_code", "")}
        _data_save(data)
    return f"Okay, I will remember that you live in {name}{', ' + country if country else ''}"


def _money(x: float) -> str:
    return f"{x:,.2f}".replace(".00", "")


def tip_split(bill: str = "", tip_percent: str = "", people: str = "1") -> str:
    """Tip and per-person share of a restaurant bill."""
    total = _amount(bill)
    if total is None or total <= 0:
        return "Tell me the amount of the bill"
    try:
        pct = float(re.search(r"\d+(?:\.\d+)?", str(tip_percent)).group()) if str(tip_percent or "").strip() else float(_env("DEFAULT_TIP", "10"))
    except (AttributeError, ValueError):
        pct = 10.0
    try:
        n = max(1, int(re.search(r"\d+", str(people or "1")).group()))
    except (AttributeError, ValueError):
        n = 1
    tip = total * pct / 100
    grand = total + tip
    text = f"a {_num(pct)} percent tip on {_money(total)} is {_money(tip)}, so the total is {_money(grand)}"
    if n > 1:
        text += f", that is {_money(grand / n)} each for {n} people"
    return text


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    year, month = d.year + m // 12, m % 12 + 1
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(d.day, last))


def date_math(start: str = "today", change: str = "", until: str = "") -> str:
    """Add or subtract time from a date, or measure the time between two dates (also ages)."""
    today = date.today()
    first = _parse_date(start or "today", today)
    if first is None:
        return "Sorry, I did not understand the date. Try something like October 5 or 2026-10-05"
    if (until or "").strip():
        second = _parse_date(until, today)
        if second is None:
            return "Sorry, I did not understand the second date"
        a, b = sorted((first, second))
        k = (b.year - a.year) * 12 + b.month - a.month
        if _add_months(a, k) > b:
            k -= 1
        days = (b - _add_months(a, k)).days
        years, months = divmod(k, 12)
        parts = [f"{x} {u}{'' if x == 1 else 's'}" for x, u in ((years, "year"), (months, "month"), (days, "day")) if x]
        total = (b - a).days
        return f"that is {total:,} days, or {_join(parts) if parts else '0 days'}" + (f", about {round(total / 7)} weeks" if 21 <= total < 365 else "")
    if (change or "").strip():
        low = change.lower()
        sign = -1 if re.search(r"\bago\b|\bbefore\b|\bback\b|\bminus\b|^\s*-", low) else 1
        found = re.findall(r"(\d+)\s*(day|week|month|year)s?", low)
        if not found:
            return "Tell me how much time to add, like 90 days or 3 weeks"
        result = first
        for amount, unit in found:
            n = int(amount) * sign
            result = (result + timedelta(days=n * {"day": 1, "week": 7}[unit])) if unit in ("day", "week") \
                else _add_months(result, n * (12 if unit == "year" else 1))
        return f"that is {_fmt_date(result)}, {result.year}"
    day_of_year = first.timetuple().tm_yday
    return f"{_fmt_date(first)}, {first.year} is day {day_of_year} of the year, in week {first.isocalendar()[1]}"


def _haversine_km(a: dict, b: dict) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a["latitude"], a["longitude"], b["latitude"], b["longitude"]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def distance_between(from_place: str = "", to_place: str = "") -> str:
    """Straight-line distance between two places with a rough driving time. Empty from_place means home."""
    start, end = _geocode(from_place), _geocode(to_place) if (to_place or "").strip() else None
    if not start:
        return _no_place(from_place)
    if not end:
        return _no_place(to_place)
    km = _haversine_km(start, end)
    if km < 1:
        return "those two places are practically at the same spot"
    road = km * 1.2                                     # roads are never straight

    def span(minutes: float) -> str:
        minutes = int(round(minutes / 5) * 5)
        if minutes < 60:
            return f"{minutes} minutes"
        h, m = divmod(minutes, 60)
        return f"{h} {'hour' if h == 1 else 'hours'}" + (f" {m} minutes" if m else "")

    text = (f"{start.get('name')} to {end.get('name')} is about {_num(round(km))} kilometers, "
            f"{_num(round(km * 0.621371))} miles, in a straight line")
    if road <= 2500:
        text += f". By car it is very roughly {span(road / (50 if road < 60 else 80 if road < 150 else 95) * 60)}"
    if km > 600:
        text += f". Flying takes very roughly {span(km / 800 * 60 + 30)}"
    return text


def daily_briefing() -> str:
    """One spoken morning summary: date, weather, air, sunset, holidays, to-do list."""
    now = datetime.now()
    parts = [f"It is {_fmt_date(now.date())}, {_clock(now.hour, now.minute)}"]
    place = _geocode("")
    if place:
        for build in (
            lambda: f"Weather today: {_forecast_text(place, 'today')}",
            lambda: _air_warning(place),
            lambda: (lambda s: f"Sunset is at {_clock(s[1].hour, s[1].minute)}")(_sun_times(place)),
        ):
            try:
                text = build()
            except ValueError:
                continue
            if text:
                parts.append(text)
    else:
        parts.append("Tell me your home city and I will add the weather next time")
    data = _get(f"https://date.nager.at/api/v3/NextPublicHolidays/{_default_country().upper()}")
    for h in (data or [])[:1]:
        try:
            days = (date.fromisoformat(h["date"]) - now.date()).days
        except (KeyError, ValueError):
            break
        if days <= 7:
            parts.append(f"{h['name']} is " + ("today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"))
    with _DATA_LOCK:
        data = _data_load()
    soon = [b for b in data.get("birthdays", []) if isinstance(b, dict) and b.get("name")
            and (_next_birthday(b["month"], b["day"], now.date()) - now.date()).days <= 7]
    for b in sorted(soon, key=lambda b: _next_birthday(b["month"], b["day"], now.date()))[:2]:
        parts.append(_birthday_line(b, now.date()))
    today_events = sorted((e for e in _events(data) if e["date"] == now.date().isoformat()), key=lambda e: e.get("time") or "99")
    if today_events:
        parts.append("In your calendar today: " + _join([_event_line(e) for e in today_events]))
    todo = data["lists"].get("todo") or []
    if todo:
        parts.append(f"On your to do list: {_join(todo)}")
    if _env("BRIEFING_NEWS", "1") != "0":
        stories, _error = _fetch_news("", 3)
        if stories:
            _remember_news(stories)
            parts.append("Top headlines: " + "; ".join(s["headline"] for s in stories))
    return ". ".join(parts)


def _air_warning(place: dict) -> str:
    """A sentence only when the air is bad enough to matter."""
    aqi, label, _ = _air_data(place)
    return f"Air quality is {label}, better to limit outdoor exercise" if label in ("poor", "very poor", "extremely poor") else ""


# =============================================================================
# MORE TOOLS: animal_sound, recipe_search, get_stock_price, today_in_history, trivia,
# birthdays, expenses, sleep_calculator, magic_8ball, word_finder, inspire_me
# =============================================================================
_ANIMALS = {
    "dog": ("woof woof", "dogs can learn more than a hundred and fifty words"),
    "cat": ("meow", "cats sleep around fifteen hours a day"),
    "cow": ("moo, moooo", "cows have best friends and get stressed when they are separated"),
    "pig": ("oink oink", "pigs are about as smart as dogs"),
    "sheep": ("baaaa", "sheep can recognize faces for years"),
    "goat": ("maaaa", "goats have rectangular pupils"),
    "horse": ("neigh, neeigh", "horses can sleep standing up"),
    "donkey": ("hee haw, hee haw", "donkeys have an excellent memory"),
    "chicken": ("cluck cluck", "chickens can remember over a hundred faces"),
    "rooster": ("cock a doodle doo", "roosters crow because of an internal clock, not just at sunrise"),
    "duck": ("quack quack", "ducks have waterproof feathers thanks to an oil gland"),
    "goose": ("honk honk", "geese fly in a V to save energy"),
    "turkey": ("gobble gobble", "wild turkeys can run about 25 miles an hour"),
    "owl": ("hoo hoo", "owls can turn their heads about two hundred and seventy degrees"),
    "crow": ("caw caw", "crows can recognize human faces"),
    "frog": ("ribbit ribbit", "some frogs can freeze solid in winter and thaw back to life"),
    "snake": ("sssss", "snakes smell with their tongues"),
    "lion": ("roooaar", "a lion's roar can be heard from about eight kilometers away"),
    "tiger": ("grrrrr, roar", "every tiger has its own stripe pattern"),
    "bear": ("grrroar", "bears can smell food from kilometers away"),
    "wolf": ("awooooo", "wolves howl to keep their pack in touch"),
    "fox": ("yip yip, ring ding ding ding", "foxes use the earth's magnetic field to hunt"),
    "elephant": ("pffrrrooo, a big trumpet toot", "elephants can recognize themselves in a mirror"),
    "monkey": ("ooh ooh, aah aah", "some monkeys call each other by name"),
    "dolphin": ("click click, eee eee", "dolphins have signature whistles that work like names"),
    "whale": ("a slow, deep song", "humpback whale songs can go on for hours"),
    "seal": ("arf arf", "seals can sleep with half of the brain at a time"),
    "mouse": ("squeak squeak", "mice sing songs too high for humans to hear"),
    "bee": ("bzzzzz", "bees can recognize human faces"),
    "cricket": ("chirp chirp", "you can estimate the temperature by counting cricket chirps"),
    "bird": ("tweet tweet", "some birds can copy human speech"),
    "parrot": ("squawk, hello", "parrots can live for more than sixty years"),
    "seagull": ("kyow kyow", "seagulls can drink sea water"),
    "penguin": ("honk, bray", "penguins sometimes propose with a pebble"),
    "camel": ("grrrunt, bleat", "a camel's hump stores fat, not water"),
    "giraffe": ("hmmmm, a quiet hum", "giraffes hum to each other at night"),
    "hyena": ("hahaha hee hee", "a hyena's laugh tells the others how it is feeling"),
    "kangaroo": ("grunt, cluck", "kangaroos cannot walk backwards"),
    "cuckoo": ("cuckoo, cuckoo", "cuckoos lay their eggs in other birds' nests"),
    "peacock": ("a loud scream, ee-ow", "a peacock's tail can have over two hundred feathers"),
    "bat": ("eek, too high for you to hear", "bats are the only mammals that truly fly"),
    "hamster": ("squeak squeak", "hamsters can store food in their cheeks up to a fifth of their body weight"),
    "deer": ("a grunt, or a bellow", "deer antlers can grow an inch a day"),
    "dinosaur": ("ROOOOAR", "birds are living dinosaurs"),
}
_ANIMAL_ALIASES = {"doggy": "dog", "puppy": "dog", "kitty": "cat", "kitten": "cat", "cats": "cat", "dogs": "dog",
                   "piggy": "pig", "hen": "chicken", "chick": "chicken", "calf": "cow", "bull": "cow",
                   "lamb": "sheep", "ram": "sheep", "pony": "horse", "birdie": "bird", "mice": "mouse",
                   "wolves": "wolf", "geese": "goose", "bees": "bee", "lions": "lion", "bears": "bear",
                   "monkeys": "monkey", "elephants": "elephant", "whales": "whale", "dolphins": "dolphin",
                   "cock": "rooster", "t-rex": "dinosaur", "t rex": "dinosaur"}


def animal_sound(animal: str = "") -> str:
    """What an animal says, with a fun fact. A random animal when none is named."""
    low = re.sub(r"^(a|an|the)\s+", "", " ".join((animal or "").lower().replace("?", " ").split()))
    low = re.sub(r"^(what|how) (does|do|did) (a |an |the )?", "", low)
    low = re.sub(r"\s+(say|sound|make|go|goes)$", "", low).strip()
    key = _ANIMAL_ALIASES.get(low, low)
    if key not in _ANIMALS and key.endswith("s") and key[:-1] in _ANIMALS:
        key = key[:-1]
    if not key:
        key = random.choice(list(_ANIMALS))
        prefix = "Here is a random one. "
    else:
        prefix = ""
    if key not in _ANIMALS:
        return (f"I do not know what a {low} says. I can do " + _join(random.sample(sorted(_ANIMALS), 6))
                + " and many more")
    sound, fact = _ANIMALS[key]
    article = "an" if key[0] in "aeiou" else "a"
    return f"{prefix}{article.capitalize()} {key} says {sound}. Fun fact: {fact}"


# ---- recipes (TheMealDB, keyless) -------------------------------------------
def recipe_search(dish: str = "", part: str = "overview") -> str:
    """A recipe: overview, ingredients with amounts, or the steps. Random when no dish is named."""
    dish = (dish or "").strip()
    data = _get("https://www.themealdb.com/api/json/v1/1/" + ("search.php" if dish else "random.php"),
                {"s": dish} if dish else None)
    meals = (data or {}).get("meals") or []
    if not meals:
        return f"I could not find a recipe for {dish}" if dish else "Sorry, I could not get a recipe"
    meal = meals[0]
    ingredients = []
    for i in range(1, 21):
        name = (meal.get(f"strIngredient{i}") or "").strip()
        if name:
            ingredients.append((name, (meal.get(f"strMeasure{i}") or "").strip()))
    steps = [s.strip() for s in re.split(r"\r?\n+", meal.get("strInstructions") or "") if len(s.strip()) > 3]
    if len(steps) < 3:   # one big paragraph: split by sentence
        steps = re.split(r"(?<=[.!?])\s+", " ".join(steps))
    steps = [s for s in (re.sub(r"^(step\s*)?\d+[.:)]?\s*", "", s, flags=re.I).strip() for s in steps) if len(s) > 3]
    name, area, category = meal.get("strMeal", dish), meal.get("strArea", ""), meal.get("strCategory", "")
    low = (part or "overview").lower()
    if low.startswith("ingr"):
        return f"For {name} you need " + "; ".join(f"{m} {n}".strip() for n, m in ingredients)
    if low.startswith(("step", "method", "instr", "how", "direction")):
        listed = " ".join(f"Step {i + 1}: {s.rstrip('.')}." for i, s in enumerate(steps[:8]))
        return f"{name}. {listed}" + (f" There are {len(steps) - 8} more steps" if len(steps) > 8 else "")
    names = [n for n, _ in ingredients]
    shown = _join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
    kind = " ".join(x for x in (area, category.lower()) if x)
    article = "an" if kind[:1].lower() in "aeiou" and kind else "a"
    return (f"{name}, {article} {kind} dish. Ingredients: {shown}. It takes {len(steps)} steps, the first is: "
            f"{steps[0].rstrip('.') if steps else 'not listed'}")


# ---- stocks (Stooq, keyless, delayed) ---------------------------------------
_TICKERS = {"apple": "aapl", "tesla": "tsla", "microsoft": "msft", "google": "googl", "alphabet": "googl",
            "amazon": "amzn", "nvidia": "nvda", "meta": "meta", "facebook": "meta", "netflix": "nflx",
            "intel": "intc", "amd": "amd", "disney": "dis", "coca cola": "ko", "nike": "nke", "boeing": "ba",
            "walmart": "wmt", "visa": "v", "paypal": "pypl", "uber": "uber", "spotify": "spot",
            "sp500": "^spx", "s&p 500": "^spx", "s and p 500": "^spx", "nasdaq": "^ndq", "dow jones": "^dji",
            "dax": "^dax", "bitcoin etf": "ibit"}


def get_stock_price(company: str = "") -> str:
    """Latest price of a stock or index, and how it moved since the open (delayed data)."""
    low = " ".join((company or "").lower().replace(".", " ").split()).replace(" stock", "").replace(" shares", "")
    if not low:
        return "Tell me which company or ticker"
    ticker = _TICKERS.get(low) or (low.replace(" ", "") if re.fullmatch(r"[a-z]{1,6}(\.[a-z]{2})?|\^[a-z]{2,5}", low.replace(" ", "")) else "")
    if not ticker:
        return f"I do not know the ticker for {company}, try the stock symbol"
    if "." not in ticker and not ticker.startswith("^"):
        ticker += ".us"
    try:
        response = requests.get("https://stooq.com/q/l/", params={"s": ticker, "f": "sd2t2ohlcv", "h": "", "e": "csv"},
                                headers=UA, timeout=10)
        lines = response.text.strip().splitlines()
        row = dict(zip(lines[0].lower().split(","), lines[1].split(",")))
        close, opened = float(row["close"]), float(row["open"])
    except (requests.RequestException, IndexError, KeyError, ValueError):
        return f"Sorry, I could not get a price for {company}"
    move = (close - opened) / opened * 100 if opened else 0.0
    unit = " dollars" if ticker.endswith(".us") else " points" if ticker.startswith("^") else ""
    label = company.strip().title() if (low in _TICKERS or " " in low or len(low) > 5) else low.upper()
    return (f"{label} is at {_short(close)}{unit}, "
            f"{'up' if move >= 0 else 'down'} {abs(move):.1f} percent since the open. The data may be delayed")


# ---- this day in history (Wikipedia, keyless) --------------------------------
def today_in_history(day: str = "", count: str = "2") -> str:
    """Events that happened on this day (or another day) in history."""
    today = date.today()
    target = _parse_date(day, today) if (day or "").strip() else today
    if target is None:
        return "Sorry, I did not understand that date"
    try:
        n = max(1, min(4, int(re.search(r"\d+", str(count or "2")).group())))
    except (AttributeError, ValueError):
        n = 2
    data = _get(f"https://api.wikimedia.org/feed/v1/wikipedia/en/onthisday/events/{target.month:02d}/{target.day:02d}")
    events = [e for e in (data or {}).get("events", []) if e.get("text") and e.get("year")]
    if not events:
        return "Sorry, I could not look up that day in history"
    picked = sorted(random.sample(events, min(n, len(events))), key=lambda e: e["year"])
    when = "On this day" if target == today else f"On {MONTHS[target.month - 1]} {target.day}"
    return f"{when}, " + "; ".join(f"in {e['year']}, {e['text'].rstrip('.')}" for e in picked)


# ---- trivia ------------------------------------------------------------------
_TRIVIA_BANK = [
    ("What is the largest planet in our solar system?", "Jupiter", ["Saturn", "Neptune", "Earth"]),
    ("Which element has the chemical symbol Au?", "Gold", ["Silver", "Iron", "Copper"]),
    ("How many continents are there?", "Seven", ["Five", "Six", "Eight"]),
    ("What is the capital of Australia?", "Canberra", ["Sydney", "Melbourne", "Perth"]),
    ("Who painted the Mona Lisa?", "Leonardo da Vinci", ["Michelangelo", "Raphael", "Van Gogh"]),
    ("Which ocean is the largest?", "The Pacific", ["The Atlantic", "The Indian", "The Arctic"]),
    ("How many bones does an adult human have?", "206", ["180", "250", "300"]),
    ("In which country were the first modern Olympic Games held in 1896?", "Greece", ["France", "Italy", "England"]),
]
_TRIVIA = {}


def trivia(action: str = "new", guess: str = "") -> str:
    """A multiple-choice question; later check the answer, or reveal it."""
    act = (action or "new").lower()
    guess = (guess or "").strip()
    if guess or act.startswith(("check", "guess", "answer")) and guess:
        if not _TRIVIA:
            return "There is no question waiting, ask me for a trivia question first"
        low = re.sub(r"^(it'?s|its|is it|maybe|i think|option|letter|answer)\s+", "", guess.lower()).strip(" .?!")
        letter = re.fullmatch(r"([a-d])", low)
        right = low == _TRIVIA["answer"].lower() or (letter and letter.group(1).upper() == _TRIVIA["letter"]) \
            or (len(low) > 2 and (low in _TRIVIA["answer"].lower() or _TRIVIA["answer"].lower() in low))
        answer = _TRIVIA["answer"]
        _TRIVIA.clear()
        return f"Correct, it is {answer}" if right else f"Not quite, the answer is {answer}"
    if act.startswith(("reveal", "give", "show", "answer", "skip")):
        if not _TRIVIA:
            return "There is no question waiting"
        answer = _TRIVIA["answer"]
        _TRIVIA.clear()
        return f"The answer is {answer}"
    question = answer = None
    data = _get("https://opentdb.com/api.php", {"amount": 1, "type": "multiple", "encode": "url3986"})
    try:
        item = data["results"][0]
        question, answer = unquote(item["question"]), unquote(item["correct_answer"])
        wrong = [unquote(x) for x in item["incorrect_answers"]]
    except (TypeError, KeyError, IndexError):
        question, answer, wrong = random.choice(_TRIVIA_BANK)
    options = wrong + [answer]
    random.shuffle(options)
    letters = "ABCD"[: len(options)]
    _TRIVIA.update({"answer": answer, "letter": letters[options.index(answer)]})
    listed = "; ".join(f"{l}, {o}" for l, o in zip(letters, options))
    return f"{question} Is it {listed}?"


# ---- birthdays ---------------------------------------------------------------
def _next_birthday(month: int, day: int, today: date) -> date:
    def make(year):
        try:
            return date(year, month, day)
        except ValueError:
            return date(year, 2, 28)
    nxt = make(today.year)
    return nxt if nxt >= today else make(today.year + 1)


def _owner(name: str) -> str:
    return f"{name}'" if name.endswith("s") else f"{name}'s"


def add_birthday(name: str = "", birthday: str = "") -> str:
    """Remember a birthday (with the year to also know the age)."""
    name = (name or "").strip().title()
    if not name or not (birthday or "").strip():
        return "Tell me whose birthday it is and the date"
    parsed = _parse_date(birthday, date.today())
    if parsed is None:
        return "Sorry, I did not understand that date. Try May 12 or 1990-05-12"
    year = parsed.year if re.search(r"\b(19|20)\d{2}\b", birthday) else None
    with _DATA_LOCK:
        data = _data_load()
        people = [b for b in data.get("birthdays", []) if isinstance(b, dict) and b.get("name", "").lower() != name.lower()]
        people.append({"name": name, "month": parsed.month, "day": parsed.day, "year": year})
        data["birthdays"] = people
        _data_save(data)
    return f"Okay, I will remember that {_owner(name)} birthday is on {MONTHS[parsed.month - 1]} {parsed.day}"


def _birthday_line(b: dict, today: date) -> str:
    nxt = _next_birthday(b["month"], b["day"], today)
    days = (nxt - today).days
    when = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days, on {_fmt_date(nxt)}"
    age = f", turning {nxt.year - b['year']}" if b.get("year") and nxt.year - b["year"] > 0 else ""
    return f"{_owner(b['name'])} birthday is {when}{age}"


def get_birthdays(who: str = "") -> str:
    """When a person's birthday is, or which birthdays come next."""
    with _DATA_LOCK:
        people = [b for b in _data_load().get("birthdays", []) if isinstance(b, dict) and b.get("name")]
    if not people:
        return "I do not know any birthdays yet. Tell me one, like Anna on May 12"
    today = date.today()
    who = (who or "").strip().lower()
    if who:
        found = [b for b in people if who in b["name"].lower() or b["name"].lower() in who]
        return "; ".join(_birthday_line(b, today) for b in found) if found else f"I do not know a birthday for {who.title()}"
    ordered = sorted(people, key=lambda b: _next_birthday(b["month"], b["day"], today))
    return "; ".join(_birthday_line(b, today) for b in ordered[:3])


def remove_birthday(name: str = "") -> str:
    name = (name or "").strip().lower()
    with _DATA_LOCK:
        data = _data_load()
        people = [b for b in data.get("birthdays", []) if isinstance(b, dict)]
        kept = [b for b in people if name not in b.get("name", "").lower()] if name else people
        if len(kept) == len(people) or not name:
            return f"I do not have a birthday for {name.title()}" if name else "Tell me whose birthday to forget"
        data["birthdays"] = kept
        _data_save(data)
    return f"Okay, I forgot the birthday of {name.title()}"


# ---- expenses ----------------------------------------------------------------
def _amount(text: str):
    raw_text = "" if text is None else str(text)
    found = re.search(r"-?\d[\d.,]*", raw_text)
    if not found:
        return None
    raw = found.group(0).rstrip(".,")
    # 1,5 is a decimal comma; 1,000 is a thousands separator (the usual European mix)
    raw = re.sub(r"(?<=\d),(?=\d{1,2}(?!\d))", ".", raw).replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _spent(x: float) -> str:
    unit = _env("EXPENSE_CURRENCY")
    return f"{_money(x)}{' ' + unit if unit else ''}"


def log_expense(amount: str = "", category: str = "", note: str = "") -> str:
    """Write down money spent."""
    value = _amount(amount)
    if value is None or value <= 0:
        return "Tell me how much you spent"
    category = (category or "other").strip().lower() or "other"
    with _DATA_LOCK:
        data = _data_load()
        items = [e for e in data.get("expenses", []) if isinstance(e, dict)]
        items.append({"amount": value, "category": category, "note": (note or "").strip(), "time": time.time()})
        data["expenses"] = items
        _data_save(data)
    now = date.today()
    month = sum(e["amount"] for e in items if date.fromtimestamp(e["time"]).replace(day=1) == now.replace(day=1))
    return f"Okay, I logged {_spent(value)} for {category}. That is {_spent(month)} this month"


def _period_start(period: str, today: date):
    low = (period or "month").lower()
    if "today" in low:
        return today, "today"
    if "yesterday" in low:
        return today - timedelta(days=1), "yesterday"
    if "week" in low:
        return today - timedelta(days=today.weekday()), "this week"
    if "year" in low:
        return today.replace(month=1, day=1), "this year"
    if "all" in low or "ever" in low or "total" in low:
        return date.min, "in total"
    return today.replace(day=1), "this month"


def spending_summary(period: str = "month", category: str = "") -> str:
    """How much was spent today, this week, month or year, and on what."""
    today = date.today()
    start, label = _period_start(period, today)
    with _DATA_LOCK:
        items = [e for e in _data_load().get("expenses", []) if isinstance(e, dict)]
    chosen = [e for e in items if start <= date.fromtimestamp(e["time"]) <= (today if "yesterday" not in label else start)]
    wanted = (category or "").strip().lower()
    if wanted:
        chosen = [e for e in chosen if wanted in e.get("category", "")]
    if not chosen:
        return f"You have no expenses {label}" + (f" for {wanted}" if wanted else "")
    total = sum(e["amount"] for e in chosen)
    text = f"You spent {_spent(total)} {label}" + (f" on {wanted}" if wanted else "") + f", in {len(chosen)} {'purchase' if len(chosen) == 1 else 'purchases'}"
    if not wanted:
        by = {}
        for e in chosen:
            by[e["category"]] = by.get(e["category"], 0) + e["amount"]
        top = sorted(by.items(), key=lambda kv: kv[1], reverse=True)[:3]
        if len(top) > 1:
            text += ". Most of it went on " + _join([f"{c} {_spent(a)}" for c, a in top])
    return text


def undo_last_expense() -> str:
    with _DATA_LOCK:
        data = _data_load()
        items = [e for e in data.get("expenses", []) if isinstance(e, dict)]
        if not items:
            return "You have no expenses to undo"
        last = items.pop()
        data["expenses"] = items
        _data_save(data)
    return f"Okay, I removed the last expense, {_spent(last['amount'])} for {last['category']}"


# ---- sleep, 8 ball, words, quotes ---------------------------------------------
def _clock_time(text: str):
    low = (text or "").lower().strip()
    if low in ("now", "right now", "at once"):
        n = datetime.now()
        return n.hour, n.minute
    m = re.search(r"(\d{1,2})(?:[:.h](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?", low)
    if not m:
        return None
    hour, minute, mer = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").replace(".", "")
    if mer == "pm" and hour < 12:
        hour += 12
    elif mer == "am" and hour == 12:
        hour = 0
    return (hour, minute) if hour < 24 and minute < 60 else None


def sleep_calculator(wake_time: str = "", bedtime: str = "") -> str:
    """Best bedtimes for a wake-up time, or best wake-up times for a bedtime (90 minute sleep cycles, 15 to fall asleep)."""
    def fmt(minutes: int) -> str:
        minutes %= 1440
        return _clock(minutes // 60, minutes % 60)
    if (wake_time or "").strip():
        t = _clock_time(wake_time)
        if not t:
            return "I did not understand the wake-up time"
        base = t[0] * 60 + t[1]
        options = [(fmt(base - (c * 90 + 15)), c) for c in (6, 5, 4)]
        return ("to wake up at " + fmt(base) + " go to sleep at "
                + "; ".join(f"{when} for {c * 1.5:g} hours of sleep" for when, c in options))
    t = _clock_time(bedtime or "now")
    if not t:
        return "I did not understand the bedtime"
    base = t[0] * 60 + t[1]
    options = [(fmt(base + 15 + c * 90), c) for c in (4, 5, 6)]
    return ("if you fall asleep at " + fmt(base) + " the best times to wake up are "
            + "; ".join(f"{when} after {c * 1.5:g} hours" for when, c in options))


_EIGHT_BALL = ["It is certain", "Without a doubt", "Yes, definitely", "You may rely on it", "Most likely",
               "Outlook good", "Signs point to yes", "Yes", "Reply hazy, try again", "Ask again later",
               "Better not tell you now", "Cannot predict now", "Concentrate and ask again",
               "Do not count on it", "My reply is no", "My sources say no", "Outlook not so good", "Very doubtful"]


def magic_8ball(question: str = "") -> str:
    return random.choice(_EIGHT_BALL)


_WORD_KINDS = (("rhym", "rel_rhy", "rhymes with"), ("antonym", "rel_ant", "opposites of"), ("opposite", "rel_ant", "opposites of"),
               ("sounds like", "sl", "words that sound like"), ("sound", "sl", "words that sound like"),
               ("means like", "ml", "words that mean something like"), ("related", "ml", "words related to"),
               ("synonym", "rel_syn", "synonyms for"))


def word_finder(word: str = "", kind: str = "synonyms") -> str:
    """Synonyms, opposites, rhymes or similar-sounding words."""
    word = (word or "").strip().lower()
    if not word:
        return "Tell me which word"
    low = (kind or "synonyms").lower()
    param, label = next(((p, l) for key, p, l in _WORD_KINDS if key in low), ("rel_syn", "synonyms for"))
    data = _get("https://api.datamuse.com/words", {param: word, "max": 8})
    words = [d["word"] for d in (data or []) if isinstance(d, dict) and d.get("word")]
    if not words:
        return f"I could not find {label} {word}"
    return f"{label} {word}: {_join(words[:7])}"


_QUOTES = [("The only way to do great work is to love what you do", "Steve Jobs"),
           ("It always seems impossible until it is done", "Nelson Mandela"),
           ("Well done is better than well said", "Benjamin Franklin"),
           ("You miss one hundred percent of the shots you do not take", "Wayne Gretzky"),
           ("The best time to plant a tree was twenty years ago, the second best time is now", "Chinese proverb")]


def inspire_me() -> str:
    """A short quote."""
    data = _get("https://zenquotes.io/api/random")
    try:
        quote_, author = data[0]["q"].strip().rstrip("."), data[0]["a"].strip()
        if quote_ and author and "too many requests" not in quote_.lower():
            return f"{quote_}, {'says the' if 'proverb' in author.lower() else 'said'} {author}"
    except (TypeError, KeyError, IndexError, AttributeError):
        pass
    quote_, author = random.choice(_QUOTES)
    return f"{quote_}, {'says the' if 'proverb' in author.lower() else 'said'} {author}"


# =============================================================================
# 20 MORE TOOLS: live data and handy calculators
# Keyless services: USGS, wheretheiss.at, CountriesNow, ipify, GitHub,
# PyPI / npm, TheCocktailDB, Open Library, MusicBrainz, AniList, PokeAPI,
# catfact.ninja, Wikipedia and Open-Meteo.
# Results are written to be spoken: short, no emoji, no trailing period.
# =============================================================================
def _time_ago(stamp: float) -> str:
    """'12 minutes ago' for an epoch timestamp."""
    try:
        seconds = max(0.0, time.time() - float(stamp))
    except (TypeError, ValueError, OverflowError):
        return ""
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{round(seconds / 60)} minutes ago"
    if seconds < 86400:
        hours = round(seconds / 3600)
        return f"{hours} {'hour' if hours == 1 else 'hours'} ago"
    days = int(seconds // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


def _reverse_place(latitude, longitude) -> str:
    """A rough place name for coordinates, or '' when it cannot be looked up."""
    try:
        response = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"format": "jsonv2", "lat": latitude, "lon": longitude,
                    "zoom": 3, "addressdetails": 1},
            headers={**UA, "Accept-Language": "en"}, timeout=8,
        )
        if response.status_code != 200:
            return ""
        data = response.json()
        address = data.get("address") or {}
        for key in ("country", "state", "city", "town", "village", "county", "ocean", "sea"):
            if address.get(key):
                return address[key]
        return (data.get("display_name") or "").split(",")[0].strip()
    except (requests.RequestException, ValueError):
        return ""


def _post_json(url: str, payload: dict, headers: dict = None):
    """POST a JSON document. Returns None on any failure, like _get."""
    try:
        response = _req("POST", url, json=payload, headers={**UA, **(headers or {})}, timeout=15)
        if response.status_code != 200:
            return None
        return response.json()
    except (requests.RequestException, ValueError):
        return None


# ---- live data --------------------------------------------------------------
def get_earthquakes(period: str = "day", count: str = "3") -> str:
    """Recent notable earthquakes from the USGS feed."""
    low = (period or "day").lower()
    window = "week" if "week" in low else "month" if "month" in low else "day"
    try:
        n = max(1, min(5, int(re.search(r"\d+", str(count or "3")).group())))
    except (AttributeError, ValueError):
        n = 3
    data = _get(f"https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_{window}.geojson")
    features = (data or {}).get("features") or []
    if not features:
        return f"I could not find any notable earthquakes in the last {window}"
    items = []
    for feature in features[:n]:
        props = feature.get("properties") or {}
        magnitude = props.get("mag")
        if not isinstance(magnitude, (int, float)):
            continue
        place = (props.get("place") or "an unknown place").strip()
        stamp = props.get("time")
        when = _time_ago(stamp / 1000) if isinstance(stamp, (int, float)) else ""
        items.append(f"magnitude {_num(round(magnitude, 1))} near {place}" + (f", {when}" if when else ""))
    if not items:
        return "Sorry, I could not read the earthquake report"
    return f"Notable earthquakes in the last {window}: " + "; ".join(items)


def iss_location() -> str:
    """Where the International Space Station is right now."""
    data = _get("https://api.wheretheiss.at/v1/satellites/25544")
    if not data:
        return "Sorry, I could not find the space station"
    try:
        latitude, longitude = float(data["latitude"]), float(data["longitude"])
    except (KeyError, TypeError, ValueError):
        return "Sorry, I could not read the space station position"
    text = (f"the International Space Station is at {abs(latitude):.1f} degrees "
            f"{'north' if latitude >= 0 else 'south'}, {abs(longitude):.1f} degrees "
            f"{'east' if longitude >= 0 else 'west'}")
    place = _reverse_place(latitude, longitude)
    if place:
        text += f", over {place}"
    speed = data.get("velocity")
    if isinstance(speed, (int, float)):
        text += f", moving at about {_num(round(speed))} kilometers per hour"
    return text


_COUNTRY_LIST = []


def _country_rows() -> list:
    """The CountriesNow country list, fetched once per process."""
    global _COUNTRY_LIST
    if not _COUNTRY_LIST:
        data = _get("https://countriesnow.space/api/v0.1/countries/info",
                    {"returns": "currency,capital"})
        _COUNTRY_LIST = (data or {}).get("data") or []
    return _COUNTRY_LIST


def country_info(country: str = "") -> str:
    """Capital, population and currency of a country."""
    name = (country or "").strip()
    if not name:
        return "Tell me which country"
    rows = _country_rows()
    low = name.lower()
    match = next((r for r in rows if str(r.get("name", "")).lower() == low), None)
    if match is None:
        match = next((r for r in rows if low in str(r.get("name", "")).lower()
                      or str(r.get("name", "")).lower() in low), None)
    if match is None:
        return f"I could not find a country called {name}"
    common = match.get("name") or name.title()
    capital = match.get("capital") or "no capital listed"
    currency = match.get("currency") or ""
    parts = [f"{common}, capital {capital}"]
    population = _post_json("https://countriesnow.space/api/v0.1/countries/population",
                            {"country": common})
    counts = ((population or {}).get("data") or {}).get("populationCounts") or []
    latest = max((c for c in counts if isinstance(c, dict)),
                 key=lambda c: c.get("year", 0), default=None)
    value = (latest or {}).get("value")
    if isinstance(value, (int, float)):
        parts.append(f"about {_num(round(value))} people")
    if currency:
        parts.append(f"currency {_CURRENCY_NAMES.get(currency, currency)}")
    return ", ".join(parts)


def public_ip() -> str:
    """The user's public IP address."""
    data = _get("https://api.ipify.org", {"format": "json"})
    address = (data or {}).get("ip")
    if not address:
        return "Sorry, I could not find your public IP address"
    return f"your public IP address is {address}"


def website_status(site: str = "") -> str:
    """Check whether a website answers, and how quickly."""
    raw = (site or "").strip()
    if not raw:
        return "Tell me which website to check"
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    parsed = urlparse(raw)
    if not parsed.netloc:
        return f"I could not read the address {site}"
    started = time.time()
    try:
        response = requests.get(raw, headers=UA, timeout=10, allow_redirects=True, stream=True)
    except requests.RequestException:
        return f"{parsed.netloc} is not responding"
    elapsed = (time.time() - started) * 1000
    code = response.status_code
    response.close()
    if 200 <= code < 400:
        return f"{parsed.netloc} is up, HTTP {code}, answered in {round(elapsed)} milliseconds"
    if 400 <= code < 500:
        return f"{parsed.netloc} is reachable but returned HTTP {code}"
    return f"{parsed.netloc} has a server problem, HTTP {code}"


def github_repo(repo: str = "") -> str:
    """Stars, forks, issues and language of a GitHub repository."""
    raw = (repo or "").strip()
    if not raw:
        return "Tell me which repository, like python/cpython"
    match = re.search(r"github\.com/([^/\s]+)/([^/\s#?]+)", raw, re.I)
    if match:
        owner, name = match.group(1), match.group(2)
    elif "/" in raw:
        owner, name = raw.split("/", 1)
        name = name.split()[0]
    else:
        return "Tell me the repository as owner and name, like python/cpython"
    name = name.removesuffix(".git")
    data = _get(f"https://api.github.com/repos/{quote(owner)}/{quote(name)}",
                headers={"Accept": "application/vnd.github+json"})
    if not data:
        return f"I could not find the GitHub repository {owner}/{name}"
    full = data.get("full_name") or f"{owner}/{name}"
    parts = [f"{full} has {_num(data.get('stargazers_count', 0))} stars "
             f"and {_num(data.get('forks_count', 0))} forks"]
    issues = data.get("open_issues_count")
    if isinstance(issues, int):
        parts.append(f"{_num(issues)} open issues")
    parts.append(f"mainly {data.get('language') or 'no single language'}")
    description = (data.get("description") or "").strip().rstrip(".")
    if description:
        parts.append(description)
    pushed = data.get("pushed_at")
    if pushed:
        try:
            stamp = datetime.fromisoformat(pushed.replace("Z", "+00:00")).timestamp()
            parts.append(f"last push {_time_ago(stamp)}")
        except (ValueError, OverflowError):
            pass
    return ", ".join(parts)


def _pypi_info(name: str):
    data = _get(f"https://pypi.org/pypi/{quote(name)}/json")
    info = (data or {}).get("info") or {}
    version = info.get("version")
    if not version:
        return None
    text = f"the Python package {info.get('name') or name} is at version {version}"
    summary = (info.get("summary") or "").strip().rstrip(".")
    author = (info.get("author") or "").strip()
    if summary:
        text += f", {summary}"
    if author:
        text += f", by {author}"
    return text


def _npm_info(name: str, quiet: bool = False):
    data = _get(f"https://registry.npmjs.org/{quote(name, safe='@')}/latest")
    version = (data or {}).get("version")
    if not version:
        return None if quiet else f"I could not find the npm package {name}"
    text = f"the npm package {data.get('name') or name} is at version {version}"
    description = (data.get("description") or "").strip().rstrip(".")
    license_ = (data.get("license") or "").strip()
    if description:
        text += f", {description}"
    if license_:
        text += f", license {license_}"
    return text


def package_info(name: str = "", ecosystem: str = "pypi") -> str:
    """Latest version and summary of a Python or JavaScript package."""
    package = (name or "").strip()
    if not package:
        return "Tell me which package"
    low = (ecosystem or "pypi").lower()
    if low.startswith(("npm", "node", "javascript", "js")):
        return _npm_info(package)
    return _pypi_info(package) or _npm_info(package, quiet=True) \
        or f"I could not find a package called {package}"


def cocktail_recipe(drink: str = "", part: str = "overview") -> str:
    """A cocktail recipe: overview, ingredients, or the steps."""
    name = (drink or "").strip()
    data = _get("https://www.thecocktaildb.com/api/json/v1/1/" + ("search.php" if name else "random.php"),
                {"s": name} if name else None)
    drinks = (data or {}).get("drinks") or []
    if not drinks:
        return f"I could not find a cocktail called {name}" if name else "Sorry, I could not get a cocktail"
    item = drinks[0]
    ingredients = []
    for i in range(1, 16):
        ingredient = (item.get(f"strIngredient{i}") or "").strip()
        if ingredient:
            measure = (item.get(f"strMeasure{i}") or "").strip()
            ingredients.append(f"{measure} {ingredient}".strip())
    title = item.get("strDrink") or name or "this cocktail"
    instructions = (item.get("strInstructions") or "").strip()
    low = (part or "overview").lower()
    if low.startswith("ingr"):
        return f"for a {title} you need " + "; ".join(ingredients)
    if low.startswith(("step", "method", "instr", "how", "direction")):
        steps = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\r?\n+", instructions) if len(s.strip()) > 3]
        listed = " ".join(f"Step {i + 1}: {s.rstrip('.')}." for i, s in enumerate(steps[:6]))
        return f"{title}. {listed}" if listed else f"I have no instructions for a {title}"
    kind = " ".join(x for x in (item.get("strCategory"), item.get("strAlcoholic"), item.get("strGlass")) if x)
    first = _first_sentences(instructions, 2, 300)
    return f"{title}, {kind}. You need {_join(ingredients[:8])}." + (f" {first}" if first else "")


def book_search(query: str = "", detail: str = "short") -> str:
    """Find a book and say who wrote it and what it is about."""
    query = (query or "").strip()
    if not query:
        return "Tell me which book or author"
    data = _get("https://openlibrary.org/search.json",
                {"q": query, "limit": 1,
                 "fields": "title,author_name,first_publish_year,subject,edition_count"})
    docs = (data or {}).get("docs") or []
    if not docs:
        return f"I could not find a book matching {query}"
    book = docs[0]
    title = book.get("title") or query.title()
    authors = ", ".join((book.get("author_name") or [])[:3]) or "an unknown author"
    year = book.get("first_publish_year")
    text = f"{title} by {authors}"
    if year:
        text += f", first published in {year}"
    subjects = [s for s in (book.get("subject") or []) if s and len(s) < 30][:5]
    if subjects:
        text += f". It is about {_join(subjects)}"
    if str(detail or "").lower().startswith(("l", "d", "m", "f")):
        editions = book.get("edition_count")
        if editions:
            text += f". There are {_num(editions)} editions"
    return text


def music_artist(name: str = "") -> str:
    """Country, active years and style of a music artist or band."""
    artist = (name or "").strip()
    if not artist:
        return "Tell me which artist or band"
    data = _get("https://musicbrainz.org/ws/2/artist/",
                {"query": f'artist:"{artist}"', "fmt": "json", "limit": 1},
                headers={"Accept": "application/json"})
    artists = (data or {}).get("artists") or []
    if not artists:
        return f"I could not find an artist called {artist}"
    item = artists[0]
    display = item.get("name") or artist
    kind = (item.get("type") or "artist").lower()
    area = (item.get("area") or {}).get("name") or item.get("country") or ""
    life = item.get("life-span") or {}
    begin, end = life.get("begin"), life.get("end")
    text = f"{display} is a {kind}"
    if area:
        text += f" from {area}"
    if kind == "person":
        if begin and end:
            text += f", lived from {begin[:4]} to {end[:4]}"
        elif begin:
            text += f", born in {begin[:4]}"
    elif begin and end:
        text += f", active from {begin[:4]} to {end[:4]}"
    elif begin:
        text += f", active since {begin[:4]}"
    tags = [t.get("name") for t in (item.get("tags") or []) if t.get("name")][:3]
    if tags:
        text += f", known for {_join(tags)}"
    return text


_ANILIST_QUERY = (
    "query ($search: String) { Media(search: $search, type: ANIME) { "
    "title { english romaji } startDate { year } episodes averageScore "
    "description(asHtml: false) } }"
)


def anime_info(title: str = "") -> str:
    """Year, episode count, rating and synopsis of an anime."""
    title = (title or "").strip()
    if not title:
        return "Tell me which anime"
    data = _post_json("https://graphql.anilist.co",
                      {"query": _ANILIST_QUERY, "variables": {"search": title}})
    media = ((data or {}).get("data") or {}).get("Media")
    if not media:
        return f"I could not find an anime called {title}"
    titles = media.get("title") or {}
    name = titles.get("english") or titles.get("romaji") or title
    year = (media.get("startDate") or {}).get("year")
    text = name
    if year:
        text += f", from {year}"
    episodes = media.get("episodes")
    if isinstance(episodes, int):
        text += f", {_num(episodes)} episodes"
    score = media.get("averageScore")
    if isinstance(score, (int, float)):
        text += f", rated {score / 10:.1f} out of 10"
    synopsis = re.sub(r"\(Source:.*$", "", _clean_html(media.get("description") or ""),
                      flags=re.I | re.S).strip()
    if synopsis:
        text += f". {_first_sentences(synopsis, 2, 350)}"
    return text


def pokemon_info(name: str = "") -> str:
    """Type, size, abilities and a short Pokedex description of a Pokemon."""
    pokemon = re.sub(r"[^a-z0-9-]+", "-", (name or "").strip().lower()).strip("-")
    if not pokemon:
        return "Tell me which Pokemon"
    data = _get(f"https://pokeapi.co/api/v2/pokemon/{quote(pokemon)}")
    if not data:
        return f"I could not find a Pokemon called {name}"
    species = _get(f"https://pokeapi.co/api/v2/pokemon-species/{quote(pokemon)}") or {}
    display = (species.get("name") or data.get("name") or name).replace("-", " ").title()
    types = [t.get("type", {}).get("name") for t in (data.get("types") or []) if t.get("type")]
    abilities = [a.get("ability", {}).get("name", "").replace("-", " ")
                 for a in (data.get("abilities") or []) if a.get("ability")]
    parts = [f"{display} is a {' and '.join(types) if types else 'unknown'} type"]
    height = data.get("height")
    weight = data.get("weight")
    if isinstance(height, (int, float)):
        parts.append(f"{height / 10:g} meters tall")
    if isinstance(weight, (int, float)):
        parts.append(f"{weight / 10:g} kilograms")
    if abilities:
        parts.append(f"abilities {_join(abilities[:3])}")
    flavor = ""
    for entry in species.get("flavor_text_entries") or []:
        if (entry.get("language") or {}).get("name") == "en":
            flavor = _clean_html(entry.get("flavor_text") or "")
            break
    if flavor:
        parts.append(_first_sentences(flavor, 1, 200))
    return ", ".join(parts)


_NUMBER_FACTS = [
    "forty two is the answer to life, the universe and everything",
    "a million seconds is about eleven and a half days",
    "zero is the only number that cannot be represented in Roman numerals",
    "twelve is the smallest number with exactly six divisors",
    "one hundred and eleven million one hundred and eleven thousand one hundred and eleven is a perfect square",
]


def _local_number_fact(raw: str) -> str:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        try:
            value = int(float(raw))
        except (TypeError, ValueError):
            return random.choice(_NUMBER_FACTS)
    if value == 0:
        return "zero is neither positive nor negative"
    properties = []
    if value < 0:
        properties.append("negative")
    properties.append("even" if value % 2 == 0 else "odd")
    small = 1 < value <= 10_000_000      # keep the checks quick for huge numbers
    if small and all(value % i for i in range(2, math.isqrt(value) + 1)):
        properties.append("prime")
    if value > 0:
        root = math.isqrt(value)
        if root * root == value:
            properties.append(f"a perfect square, {root} squared")
        if small:
            divisors = sum(1 for i in range(1, math.isqrt(value) + 1) if value % i == 0) * 2
            if root * root == value:
                divisors -= 1
            properties.append(f"has {divisors} divisors")
    text = f"{value} is " + _join(properties)
    special = {
        42: "it is the answer to life, the universe and everything",
        7: "there are seven days in a week",
        12: "there are twelve months in a year",
        13: "some people call it an unlucky number",
        100: "it is ten squared",
        365: "there are about 365 days in a year",
    }.get(value)
    return f"{text}. {special[:1].upper()}{special[1:]}" if special else text


def number_fact(number: str = "") -> str:
    """A fun fact about a number, or a random number fact."""
    raw = re.sub(r"[^0-9.-]", "", str(number or ""))
    return _local_number_fact(raw) if raw else random.choice(_NUMBER_FACTS)


_CAT_FACTS = [
    "cats have five toes on their front paws and four on their back paws",
    "a group of cats is called a clowder",
    "cats cannot taste sweetness",
    "cats spend about seventy percent of their lives asleep",
    "a cat's nose print is unique, like a fingerprint",
]


def cat_fact() -> str:
    """A random fact about cats."""
    data = _get("https://catfact.ninja/fact")
    fact = (data or {}).get("fact")
    return (fact or random.choice(_CAT_FACTS)).strip().rstrip(".")


def random_wikipedia() -> str:
    """A summary of a random Wikipedia article."""
    data = _get("https://en.wikipedia.org/api/rest_v1/page/random/summary")
    if not data or not data.get("extract"):
        return "Sorry, I could not find a random article"
    title = data.get("title") or "this article"
    text = _first_sentences(re.sub(r"\s*\([^)]*\)", "", data["extract"]), 2, 400)
    return f"{title}. {text}".strip()


_POLLEN_NAMES = {
    "alder_pollen": "alder", "birch_pollen": "birch", "grass_pollen": "grass",
    "mugwort_pollen": "mugwort", "olive_pollen": "olive", "ragweed_pollen": "ragweed",
}


def _pollen_values(place: dict) -> list:
    keys = ",".join(_POLLEN_NAMES)
    params = {"latitude": place["latitude"], "longitude": place["longitude"],
              "current": keys, "timezone": "auto"}
    current = (_get("https://air-quality-api.open-meteo.com/v1/air-quality", params) or {}).get("current") or {}
    values = [(label, current.get(key)) for key, label in _POLLEN_NAMES.items()
              if isinstance(current.get(key), (int, float))]
    if values:
        return values
    hourly = (_get("https://air-quality-api.open-meteo.com/v1/air-quality",
                   {"latitude": place["latitude"], "longitude": place["longitude"],
                    "hourly": keys, "forecast_days": 1, "timezone": "auto"}) or {}).get("hourly") or {}
    for key, label in _POLLEN_NAMES.items():
        numbers = [x for x in (hourly.get(key) or []) if isinstance(x, (int, float))]
        if numbers:
            values.append((label, numbers[0]))
    return values


def get_pollen(location: str = "") -> str:
    """Pollen levels for trees, grass and weeds."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    values = _pollen_values(place)
    if not values:
        return "Sorry, I could not get the pollen levels there"
    name = place.get("name") or "your area"
    high = max(values, key=lambda item: item[1])
    if high[1] < 1:
        return f"pollen levels are low in {name}"
    listed = ", ".join(f"{label} {round(value)}" for label, value in values if value >= 1)
    return f"pollen in {name}: {listed} grains per cubic meter, highest is {high[0]}"


# ---- handy calculators -------------------------------------------------------
def _weight_kg(text: str):
    low = str(text or "").lower()
    value = _amount(low)
    if value is None:
        return None
    if re.search(r"\b(lb|lbs|pound|pounds)\b", low):
        return value * 0.45359237
    if re.search(r"\b(st|stone|stones)\b", low):
        return value * 6.35029318
    return value


def _height_meters(text: str):
    low = str(text or "").lower()
    feet = re.search(r"(\d+(?:\.\d+)?)\s*(?:ft|feet|foot|')", low)
    inches = re.search(r"(\d+(?:\.\d+)?)\s*(?:in|inch|inches|\")", low)
    if feet:
        total = float(feet.group(1)) * 12 + (float(inches.group(1)) if inches else 0)
        return total * 0.0254
    value = _amount(low)
    if value is None:
        return None
    if re.search(r"\b(cm|centimeter|centimeters)\b", low):
        return value / 100
    if re.search(r"\b(in|inch|inches)\b|\"", low):
        return value * 0.0254
    return value / 100 if value > 3 else value


def bmi(weight: str = "", height: str = "", units: str = "metric") -> str:
    """Body mass index from weight and height, with the category."""
    low = (units or "").lower()
    imperial = any(word in low for word in ("imperial", "pound", "lb", "inch", "feet", "ft"))
    if not imperial:
        imperial = bool(re.search(r"\b(lbs?|pounds?|inches?|feet|ft)\b",
                                 f"{weight} {height}".lower()))
    if imperial:
        if not re.search(r"\b(lb|lbs|pound|pounds|kg|kilo|stone)\b", str(weight).lower()):
            weight = f"{weight} pounds"
        if not re.search(r"\b(cm|centimeter|meters?|m|ft|feet|foot|in|inch|inches)\b", str(height).lower()):
            height = f"{height} inches"
    kg, meters = _weight_kg(weight), _height_meters(height)
    if kg is None or meters is None or kg <= 0 or meters <= 0:
        return "Tell me your weight and height, for example 80 kilos and 180 centimeters"
    if not 0.5 <= meters <= 2.5:
        return "That height does not look right, tell me centimeters or meters"
    value = kg / (meters ** 2)
    if value < 18.5:
        label = "underweight"
    elif value < 25:
        label = "a healthy weight"
    elif value < 30:
        label = "overweight"
    else:
        label = "obese"
    return f"your body mass index is {_short(value)}, which is {label}"


def daily_calories(weight: str = "", height: str = "", age: str = "", sex: str = "female",
                   activity: str = "moderate", units: str = "metric") -> str:
    """Estimated daily calories from weight, height, age, sex and activity."""
    unit_low = (units or "").lower()
    imperial = any(word in unit_low for word in ("imperial", "pound", "lb", "inch", "feet", "ft"))
    if not imperial:
        imperial = bool(re.search(r"\b(lbs?|pounds?|inches?|feet|ft)\b",
                                 f"{weight} {height}".lower()))
    if imperial:
        if not re.search(r"\b(lb|lbs|pound|pounds|kg|kilo|stone)\b", str(weight).lower()):
            weight = f"{weight} pounds"
        if not re.search(r"\b(cm|centimeter|meters?|m|ft|feet|foot|in|inch|inches)\b", str(height).lower()):
            height = f"{height} inches"
    kg, meters = _weight_kg(weight), _height_meters(height)
    years = _amount(age)
    if kg is None or meters is None or years is None or kg <= 0 or meters <= 0 or years <= 0:
        return "Tell me your weight, height and age, for example 80 kilos, 180 centimeters and 30 years"
    if not 0.5 <= meters <= 2.5:
        return "That height does not look right, tell me centimeters or meters, or say imperial"
    male = str(sex or "").lower().startswith(("m", "man", "male", "boy"))
    bmr = 10 * kg + 6.25 * (meters * 100) - 5 * years + (5 if male else -161)
    low = (activity or "moderate").lower()
    factor, label = 1.55, "moderate"
    for key, value, name in (("very active", 1.9, "very active"), ("extra", 1.9, "very active"),
                             ("sedentary", 1.2, "sedentary"), ("light", 1.375, "light"),
                             ("moderate", 1.55, "moderate"), ("active", 1.725, "active")):
        if key in low:
            factor, label = value, name
            break
    assumed = "" if str(sex or "").strip() else ", assuming female"
    return (f"your basal metabolic rate is about {_num(round(bmr))} calories, and with "
            f"{label} activity you need about {_num(round(bmr * factor))} a day{assumed}")


def _distance_km(text: str):
    low = " ".join(str(text or "").lower().split())
    if not low:
        return None
    if "half marathon" in low or "half-marathon" in low:
        return 21.0975
    if "marathon" in low:
        return 42.195
    if re.search(r"\b5\s*k\b|\b5k\b", low):
        return 5.0
    if re.search(r"\b10\s*k\b|\b10k\b", low):
        return 10.0
    value = _amount(low)
    if value is None:
        return None
    if re.search(r"\b(miles?|mi)\b", low):
        return value * 1.609344
    return value


def _time_seconds(text: str):
    low = " ".join(str(text or "").lower().split())
    if not low:
        return None
    match = re.fullmatch(r"(\d+):(\d{1,2})(?::(\d{2}))?", low)
    if match:
        if match.group(3) is not None:
            return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
        first, second = int(match.group(1)), int(match.group(2))
        return first * 3600 + second * 60 if first <= 6 else first * 60 + second
    seconds = parse_duration(low, bare_minutes=True)
    return int(seconds) if seconds else None


def pace_calculator(distance: str = "", time_text: str = "", unit: str = "km") -> str:
    """Running pace and speed from a distance and a time."""
    km = _distance_km(distance)
    seconds = _time_seconds(time_text)
    if not km or not seconds or km <= 0 or seconds <= 0:
        return "Tell me the distance and the time, for example 10 kilometers in 50 minutes"
    low = (unit or "km").lower()
    if "mile" in low or "mi" in low:
        pace_seconds = seconds / (km / 1.609344)
        pace_unit = "mile"
    else:
        pace_seconds = seconds / km
        pace_unit = "kilometer"
    speed = km / (seconds / 3600)
    return (f"{_num(round(km, 2))} kilometers in {say_duration(seconds, exact=True)} is "
            f"{say_duration(pace_seconds, exact=True)} per {pace_unit}, about "
            f"{_short(speed)} kilometers per hour")


def fuel_cost(distance: str = "", consumption: str = "", price: str = "",
              units: str = "metric") -> str:
    """Fuel needed and cost for a trip."""
    km = _distance_km(distance)
    use = _amount(consumption)
    cost = _amount(price)
    if km is None or use is None or cost is None or km <= 0 or use <= 0 or cost <= 0:
        return "Tell me the distance, the fuel use and the fuel price, for example 300 kilometers, 6.5 liters and 1.50"
    low = (units or "").lower()
    imperial = any(word in low for word in ("imperial", "gallon", "mpg", "mile"))
    if not imperial:
        imperial = bool(re.search(r"\b(mpg|gallons?|miles?)\b",
                                  f"{distance} {consumption} {price}".lower()))
    currency = _env("EXPENSE_CURRENCY")
    suffix = f" {currency}" if currency else ""
    if imperial:
        miles = km / 1.609344
        gallons = miles / use
        return (f"that trip is about {_num(round(miles))} miles, needs about "
                f"{_short(gallons)} gallons of fuel and costs about {_short(gallons * cost)}{suffix}")
    liters = km * use / 100
    return (f"that trip needs about {_short(liters)} liters of fuel and costs about "
            f"{_short(liters * cost)}{suffix}")


# =============================================================================
# MORE TOOLS (3): calendar, habits, time zones, money maths, sports, smart home,
# wake on lan, cooking timers, ingredients, nutrition, name days, workouts
# =============================================================================
def _when_parse(text: str, today: date = None):
    """('tomorrow at 3 PM', 'Friday 18:30', 'October 30 at 9') -> (date or None, (hour, minute) or None)."""
    today = today or date.today()
    low = " ".join((text or "").lower().replace(",", " ").split())
    at = None
    m = (re.search(r"\b(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", low) or re.search(r"\b(?:at\s+)?\d{1,2}:\d{2}\b", low)
         or re.search(r"\bat\s+\d{1,2}\b", low))
    if m:
        at = _clock_time(m.group(0).replace("at", "").strip())
        low = (low[:m.start()] + " " + low[m.end():]).strip()
    low = re.sub(r"\b(on|the|at)\b", " ", low)
    low = " ".join(low.split())
    if not low or low == "today":
        return today, at
    day = next((i for i, w in enumerate(WEEKDAYS) if w.lower() in low), None)
    if day is not None:
        gap = (day - today.weekday()) % 7
        now = datetime.now()
        if gap == 0 and at and (at[0], at[1]) <= (now.hour, now.minute):
            gap = 7
        return today + timedelta(days=gap + (7 if "next" in low and gap < 7 and gap > 0 else 0)), at
    m = re.search(r"in (\d+) (day|week)s?", low)
    if m:
        return today + timedelta(days=int(m.group(1)) * (7 if m.group(2) == "week" else 1)), at
    return _parse_date(low, today), at


def _events(data: dict) -> list:
    return [e for e in data.get("events", []) if isinstance(e, dict) and e.get("title") and e.get("date")]


def add_event(title: str = "", when: str = "") -> str:
    """Put an appointment in the calendar."""
    title = (title or "").strip()
    d, at = _when_parse(when)
    if not title:
        return "Tell me what the event is"
    if d is None:
        return "Sorry, I did not understand when. Try tomorrow at 3 PM or October 30 at 6 PM"
    if d < date.today():
        return "That date is already in the past"
    if d == date.today() and at and at <= (datetime.now().hour, datetime.now().minute):
        return f"{_clock(*at)} has already passed today"
    with _DATA_LOCK:
        data = _data_load()
        keep = [e for e in _events(data) if e["date"] >= (date.today() - timedelta(days=30)).isoformat()]
        keep.append({"title": title, "date": d.isoformat(), "time": f"{at[0]:02d}:{at[1]:02d}" if at else ""})
        data["events"] = keep
        _data_save(data)
    return f"Okay, {title} is in your calendar on {_fmt_date(d)}" + (f" at {_clock(*at)}" if at else "")


def _event_line(e: dict) -> str:
    h = e.get("time")
    return f"{_clock(int(h[:2]), int(h[3:]))} {e['title']}" if h else e["title"]


def get_events(day: str = "today") -> str:
    """What is in the calendar today, tomorrow, on a day, or in the coming week."""
    low = (day or "today").lower()
    today = date.today()
    with _DATA_LOCK:
        events = _events(_data_load())
    if re.search(r"week|coming|upcoming|next days|soon", low):
        days = [today + timedelta(days=i) for i in range(7)]
    else:
        d, _ = _when_parse(low)
        if d is None:
            return "Sorry, I did not understand which day"
        days = [d]
    parts = []
    for d in days:
        todays = sorted((e for e in events if e["date"] == d.isoformat()), key=lambda e: e.get("time") or "99")
        if todays:
            name = "Today" if d == today else "Tomorrow" if d == today + timedelta(days=1) else WEEKDAYS[d.weekday()]
            parts.append(f"{name}: " + _join([_event_line(e) for e in todays]))
    if not parts:
        return "You have nothing planned" + ("" if len(days) > 1 else " " + ("today" if days[0] == today else f"on {_fmt_date(days[0])}"))
    return "; ".join(parts)


def cancel_event(title: str = "") -> str:
    """Delete the next calendar event whose title matches."""
    words = [w for w in re.findall(r"\w+", (title or "").lower()) if len(w) > 2]
    with _DATA_LOCK:
        data = _data_load()
        events = sorted(_events(data), key=lambda e: (e["date"], e.get("time") or ""))
        hit = next((e for e in events if e["date"] >= date.today().isoformat() and words and any(w in e["title"].lower() for w in words)), None)
        if not hit:
            return f"I found no upcoming event called {title}" if title else "Tell me which event to cancel"
        data["events"] = [e for e in _events(data) if e is not hit and e != hit]
        _data_save(data)
    return f"Okay, I removed {hit['title']} on {_fmt_date(date.fromisoformat(hit['date']))}"


def log_habit(habit: str = "", amount: str = "1") -> str:
    """Count something the user did: glasses of water, workouts, pages read."""
    name = re.sub(r"^(a |an |the |some )?(glass(es)? of |cup(s)? of |bottle(s)? of )?", "", (habit or "").lower().strip()).strip()
    value = _amount(amount) or 1
    if not name:
        return "Tell me what to count"
    with _DATA_LOCK:
        data = _data_load()
        habits = data.get("habits") if isinstance(data.get("habits"), dict) else {}
        habits.setdefault(name, []).append({"d": date.today().isoformat(), "n": value})
        data["habits"] = habits
        _data_save(data)
        total = sum(x["n"] for x in habits[name] if x["d"] == date.today().isoformat())
    return f"Logged. That is {_num(total)} for {name} today"


def habit_stats(habit: str = "") -> str:
    """Today, this week and the streak for a counted habit."""
    with _DATA_LOCK:
        habits = _data_load().get("habits") or {}
    if not habits:
        return "You have not counted anything yet"
    low = (habit or "").lower().strip()
    names = [n for n in habits if low and (low in n or n in low)] or ([] if low else list(habits))
    if not names:
        return f"I have not counted {habit} yet"
    today, out = date.today(), []
    for n in names[:3]:
        by = {}
        for x in habits[n]:
            by[x["d"]] = by.get(x["d"], 0) + x["n"]
        week = sum(v for d, v in by.items() if today - timedelta(days=6) <= date.fromisoformat(d) <= today)
        streak, cursor = 0, today if today.isoformat() in by else today - timedelta(days=1)
        while cursor.isoformat() in by:
            streak, cursor = streak + 1, cursor - timedelta(days=1)
        out.append(f"{n}: {_num(by.get(today.isoformat(), 0))} today, {_num(week)} in the last seven days, "
                   f"{streak} {'day' if streak == 1 else 'days'} in a row")
    return "; ".join(out)


def _utc_offset(place: dict):
    data = _get("https://api.open-meteo.com/v1/forecast", {"latitude": place["latitude"], "longitude": place["longitude"],
                                                           "current": "temperature_2m", "timezone": "auto"})
    return (data or {}).get("utc_offset_seconds")


def convert_time(clock: str = "", from_place: str = "", to_place: str = "") -> str:
    """What a clock time in one place is in another place (empty from_place = here)."""
    at = _clock_time(clock)
    if not at:
        return "Tell me the time, like 3 PM"
    a = _geocode(from_place) if (from_place or "").strip() else None
    b = _geocode(to_place)
    if (from_place or "").strip() and not a:
        return _no_place(from_place)
    if not b:
        return _no_place(to_place)
    off_a = time.localtime().tm_gmtoff if a is None else _utc_offset(a)
    off_b = _utc_offset(b)
    if off_a is None or off_b is None:
        return "Sorry, I could not get the time zones"
    minutes = at[0] * 60 + at[1] + round((off_b - off_a) / 60)
    shift = "the same day" if 0 <= minutes < 1440 else "the next day" if minutes >= 1440 else "the day before"
    there = _clock((minutes % 1440) // 60, minutes % 60)
    return f"{_clock(*at)} {'here' if a is None else 'in ' + a['name']} is {there} in {b['name']}, {shift}"


def compare_deals(price_a: str = "", amount_a: str = "", price_b: str = "", amount_b: str = "") -> str:
    """Which of two offers is cheaper per unit (amounts may carry units like '500 g' and '1 kg')."""
    pa, pb = _amount(price_a), _amount(price_b)
    def qty(text):
        n = _amount(text)
        unit = _UNITS.get(_unit_key(re.sub(r"[\d.,\s]+", " ", str(text or "")).strip()))
        return n, unit
    (qa, ua), (qb, ub) = qty(amount_a), qty(amount_b)
    if None in (pa, pb, qa, qb) or 0 in (qa, qb):
        return "Tell me both prices and both amounts, like 40 for 500 grams and 70 for 1 kilogram"
    if ua and ub and ua[0] == ub[0]:
        ba, bb, label = qa * ua[1], qb * ub[1], ua[3]
        base_a, base_b = pa / ba, pb / bb
        scale = 1 / ua[1]            # price per one of the first unit
        per_a, per_b = base_a * ua[1], base_b * ua[1]
    else:
        per_a, per_b, label = pa / qa, pb / qb, "unit"
    for k in (1, 100, 1000):
        if min(per_a, per_b) * k >= 1:
            break
    names = f"per {k} {label}" if k > 1 and label != "unit" else f"per {label[:-1] if label.endswith('s') and k == 1 else label}"
    cheaper, dear = ("A", "B") if per_a <= per_b else ("B", "A")
    gap = abs(per_a - per_b) / max(per_a, per_b) * 100
    if gap < 0.5:
        return "Both offers cost the same per unit"
    return f"Offer {cheaper} is cheaper by {gap:.0f} percent: {_money(per_a * k)} against {_money(per_b * k)} {names}" if cheaper == "A" \
        else f"Offer {cheaper} is cheaper by {gap:.0f} percent: {_money(per_b * k)} against {_money(per_a * k)} {names}"


def _years(text: str):
    n = _amount(text)
    if n is None:
        return None
    return n / 12 if re.search(r"month", str(text).lower()) else n


def loan_payment(amount: str = "", rate: str = "", years: str = "") -> str:
    """Monthly payment, total cost and interest of a loan or mortgage."""
    p, r, y = _amount(amount), _amount(rate), _years(years)
    if not p or r is None or not y:
        return "Tell me the amount, the yearly interest rate and the number of years"
    n, m = round(y * 12), r / 1200
    pay = p / n if m == 0 else p * m / (1 - (1 + m) ** -n)
    return (f"the monthly payment is about {_money(pay)}, you pay {_money(pay * n)} in total, "
            f"of which {_money(pay * n - p)} is interest")


def compound_interest(amount: str = "", rate: str = "", years: str = "", monthly_deposit: str = "0") -> str:
    """What savings grow to with yearly interest and optional monthly deposits."""
    p, r, y, d = _amount(amount) or 0.0, _amount(rate), _years(years), _amount(monthly_deposit) or 0.0
    if r is None or not y or (p == 0 and d == 0):
        return "Tell me the starting amount, the yearly interest rate and the number of years"
    n, m = round(y * 12), r / 1200
    growth = (1 + m) ** n
    final = p * growth + (d * n if m == 0 else d * (growth - 1) / m)
    put_in = p + d * n
    return f"after {_num(y)} years you would have about {_money(final)}, of which {_money(final - put_in)} is interest on {_money(put_in)} put in"


def vat_calculator(amount: str = "", rate: str = "", mode: str = "add") -> str:
    """Add VAT to a net price or take it out of a gross price."""
    a = _amount(amount)
    r = _amount(rate) if (rate or "").strip() else float(_env("DEFAULT_VAT", "21"))
    if a is None:
        return "Tell me the amount"
    if re.search(r"remove|without|excl|net|out|gross|incl|with.?in|contain", (mode or "").lower()) and not re.search(r"^add|plus", (mode or "").lower()):
        net = a / (1 + r / 100)
        return f"{_money(a)} with {_num(r)} percent VAT is {_money(net)} without VAT, the VAT is {_money(a - net)}"
    return f"{_money(a)} plus {_num(r)} percent VAT is {_money(a * (1 + r / 100))}, the VAT is {_money(a * r / 100)}"


_LEAGUES = {"premier league": "soccer/eng.1", "english": "soccer/eng.1", "la liga": "soccer/esp.1", "spanish": "soccer/esp.1",
            "bundesliga": "soccer/ger.1", "german": "soccer/ger.1", "serie a": "soccer/ita.1", "italian": "soccer/ita.1",
            "ligue 1": "soccer/fra.1", "french": "soccer/fra.1", "champions league": "soccer/uefa.champions",
            "europa league": "soccer/uefa.europa", "czech": "soccer/cze.1", "mls": "soccer/usa.1", "nba": "basketball/nba",
            "wnba": "basketball/wnba", "nfl": "football/nfl", "nhl": "hockey/nhl", "mlb": "baseball/mlb"}


_SPORT_STATUS = {"ft": "full time", "ht": "half time", "aet": "after extra time", "final": "final", "f/ot": "final after overtime"}


def sports_scores(league: str = "", team: str = "") -> str:
    """Today's scores for a league, or just a team's game."""
    low = (league or "").lower().strip()
    path = next((v for k, v in _LEAGUES.items() if k in low or (low and low in k)), None)
    if not path:
        return "Tell me the league, like Premier League, NBA, NHL or Champions League"
    data = _get(f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard")
    games = []
    for ev in (data or {}).get("events", []):
        try:
            comp = ev["competitions"][0]
            teams = sorted(comp["competitors"], key=lambda c: c.get("homeAway") != "home")
            names = [c["team"]["displayName"] for c in teams]
            status = ev["status"]["type"]
            line = f"{names[0]} {teams[0].get('score', '')} against {names[1]} {teams[1].get('score', '')}".replace("  ", " ")
            games.append((names, line + (f", {_SPORT_STATUS.get(status.get('shortDetail', '').strip().lower(), status.get('shortDetail', '').lower())}" if status.get("shortDetail") else "")))
        except (KeyError, IndexError, TypeError):
            continue
    if (team or "").strip():
        games = [g for g in games if any(team.lower() in n.lower() for n in g[0])]
    if not games:
        return (f"I found no game for {team} today" if team else f"No {league} games today") if data is not None else "Sorry, I could not get the scores"
    return "; ".join(g[1] for g in games[:6])


def _ha(method: str, path: str, body: dict = None):
    base, token = _env("HA_URL").rstrip("/"), _env("HA_TOKEN")
    if not base or not token:
        return None, "The smart home is not set up. Add HA_URL and HA_TOKEN for Home Assistant to the dot env file"
    try:
        r = requests.request(method, base + path, json=body, timeout=8, headers={"Authorization": f"Bearer {token}"})
    except requests.RequestException:
        return None, "Sorry, I could not reach Home Assistant"
    if r.status_code == 401:
        return None, "Home Assistant refused my access token"
    return (r.json() if r.status_code < 300 and r.content else None), "" if r.status_code < 300 else f"Home Assistant answered error {r.status_code}"


_HA_DOMAINS = ("light", "switch", "fan", "cover", "lock", "climate", "media_player", "scene", "script", "input_boolean", "sensor", "binary_sensor", "vacuum")


def _ha_find(device: str, states: list, domains=_HA_DOMAINS):
    words = {w for w in re.findall(r"[a-z0-9]+", (device or "").lower()) if w not in ("the", "my", "light", "lights", "lamp") or len(re.findall(r"\w+", device)) == 1}
    best, score = None, 0
    for s in states:
        if s["entity_id"].split(".")[0] not in domains:
            continue
        have = set(re.findall(r"[a-z0-9]+", f"{s.get('attributes', {}).get('friendly_name', '')} {s['entity_id']}".lower()))
        hit = len(words & have)
        if words and hit > score or (hit == score and best and hit and len(have) < len(set(re.findall(r'[a-z0-9]+', best['entity_id'])))):
            best, score = s, hit
    return best if score else None


def smart_home(device: str = "", action: str = "toggle", value: str = "") -> str:
    """Control a Home Assistant device: lights, switches, blinds, locks, scenes, thermostat."""
    states, error = _ha("GET", "/api/states")
    if error:
        return error
    found = _ha_find(device, states or [], _HA_DOMAINS[:10])
    if not found:
        return f"I could not find a device called {device}"
    eid, domain = found["entity_id"], found["entity_id"].split(".")[0]
    name = found.get("attributes", {}).get("friendly_name", eid)
    act, body = (action or "toggle").lower(), {"entity_id": eid}
    number = _amount(value) if (value or "").strip() else _amount(act)
    if domain == "cover":
        service = "open_cover" if re.search(r"open|up|raise", act) else "close_cover" if re.search(r"close|down|lower", act) else "stop_cover"
    elif domain == "lock":
        service = "unlock" if "unlock" in act else "lock"
    elif domain in ("scene", "script"):
        service = "turn_on"
    elif domain == "climate" and number is not None:
        service, body["temperature"] = "set_temperature", number
    elif domain == "light" and number is not None and not re.search(r"\boff\b", act):
        service, body["brightness_pct"] = "turn_on", max(1, min(100, int(number)))
    else:
        service = "turn_off" if re.search(r"\boff\b|stop|close|disable", act) else "turn_on" if re.search(r"\bon\b|start|enable|activate|open", act) else "toggle"
    _, error = _ha("POST", f"/api/services/{domain}/{service}", body)
    if error:
        return error
    done = {"turn_on": "is on", "turn_off": "is off", "toggle": "is toggled", "open_cover": "is opening", "close_cover": "is closing",
            "stop_cover": "has stopped", "lock": "is locked", "unlock": "is unlocked", "set_temperature": f"is set to {_num(number or 0)} degrees"}
    return f"Okay, {name} " + (done.get(service, "is done") if "brightness_pct" not in body else f"is at {body['brightness_pct']} percent")


def home_status(device: str = "") -> str:
    """State of a device or sensor, or which lights are on."""
    states, error = _ha("GET", "/api/states")
    if error:
        return error
    if not (device or "").strip():
        on = [s["attributes"].get("friendly_name", s["entity_id"]) for s in states or []
              if s["entity_id"].startswith("light.") and s["state"] == "on"]
        return f"These lights are on: {_join(on[:8])}" if on else "All lights are off"
    found = _ha_find(device, states or [])
    if not found:
        return f"I could not find a device called {device}"
    attrs = found.get("attributes", {})
    unit = attrs.get("unit_of_measurement", "")
    return f"{attrs.get('friendly_name', found['entity_id'])} is {found['state']}{(' ' + unit) if unit else ''}"


def wake_on_lan(device: str = "") -> str:
    """Wake a computer on the network. Devices come from WOL_DEVICES=pc=AA:BB:CC:DD:EE:FF,nas=..."""
    import socket
    known = {}
    for pair in _env("WOL_DEVICES").split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            known[k.strip().lower()] = re.sub(r"[^0-9a-fA-F]", "", v)
    if not known:
        return "No devices are set up. Add WOL_DEVICES like pc=AA:BB:CC:DD:EE:FF to the dot env file"
    low = (device or "").lower().strip()
    key = next((k for k in known if low and (k in low or low in k)), next(iter(known)) if len(known) == 1 and not low else None)
    if not key or len(known[key]) != 12:
        return f"I do not know that device, I know {_join(list(known))}"
    packet = bytes.fromhex("FF" * 6 + known[key] * 16)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.sendto(packet, (_env("WOL_BROADCAST", "255.255.255.255"), 9))
    except OSError:
        return "Sorry, I could not send the wake up signal"
    return f"Okay, I sent the wake up signal to {key}"


_COOK = [(("egg", "soft"), 6, "soft boiled egg"), (("egg", "medium"), 8, "medium boiled egg"), (("egg",), 10, "hard boiled egg"),
         (("spaghetti",), 10, "spaghetti"), (("penne",), 11, "penne"), (("pasta",), 10, "pasta"), (("noodle",), 3, "noodles"),
         (("rice", "brown"), 40, "brown rice"), (("rice",), 15, "rice"), (("couscous",), 5, "couscous"), (("quinoa",), 15, "quinoa"),
         (("lentil",), 20, "lentils"), (("potato",), 20, "boiled potatoes"), (("dumpling",), 20, "dumplings"), (("broccoli",), 5, "broccoli"),
         (("oat",), 5, "oatmeal"), (("pizza",), 12, "frozen pizza"), (("tea", "green"), 3, "green tea"), (("tea", "herbal"), 7, "herbal tea"),
         (("tea", "fruit"), 7, "fruit tea"), (("tea",), 4, "tea"), (("coffee",), 4, "french press coffee"), (("steak",), 8, "steak")]


def cook_timer(food: str = "", doneness: str = "") -> str:
    """Start a timer with the usual cooking time for a food."""
    text = f"{food} {doneness}".lower()
    for words, minutes, label in _COOK:
        if all(w in text for w in words):
            return set_timer(f"{minutes} minutes", label)
    return "I do not know that one. I know eggs, pasta, rice, potatoes, dumplings, tea and a few more"


def recipe_by_ingredient(ingredient: str = "") -> str:
    """Dishes that can be cooked with an ingredient."""
    item = (ingredient or "").strip().lower().replace(" ", "_")
    if not item:
        return "Tell me which ingredient you have"
    meals = ((_get("https://www.themealdb.com/api/json/v1/1/filter.php", {"i": item}) or {}).get("meals")) or []
    if not meals:
        return f"I found no dishes with {ingredient}"
    picks = random.sample([m["strMeal"] for m in meals if m.get("strMeal")], min(5, len(meals)))
    return f"With {ingredient.strip().lower()} you could make {_join(picks)}. Ask for any of them and I will read the recipe"


def nutrition_info(food: str = "", amount: str = "") -> str:
    """Calories, protein, carbs and fat of a food (Open Food Facts), per 100 grams or a given weight."""
    food = (food or "").strip()
    if not food:
        return "Tell me which food"
    data = _get("https://world.openfoodfacts.org/cgi/search.pl", {"search_terms": food, "search_simple": 1, "action": "process",
                                                                   "json": 1, "page_size": 5, "fields": "product_name,nutriments"})
    for product in (data or {}).get("products", []):
        n = product.get("nutriments") or {}
        kcal = n.get("energy-kcal_100g")
        if kcal:
            grams = _amount(amount) if re.search(r"\bg\b|gram", str(amount).lower()) else (_amount(amount) * 1000 if re.search(r"kg|kilo", str(amount).lower()) and _amount(amount) else None)
            k = (grams or 100) / 100
            f = lambda key: _num(round((n.get(key) or 0) * k, 1))
            return (f"{product.get('product_name') or food} has about {_num(round(kcal * k))} calories, {f('proteins_100g')} grams of protein, "
                    f"{f('carbohydrates_100g')} grams of carbs and {f('fat_100g')} grams of fat per {_num(round(grams)) if grams else 100} grams")
    return f"I could not find nutrition facts for {food}"


def name_day(day: str = "") -> str:
    """Czech name day (svátek) for today, tomorrow or a date."""
    d = date.today() if not (day or "").strip() else _parse_date(day, date.today())
    if d is None:
        return "Sorry, I did not understand the date"
    data = _get(f"https://svatkyapi.cz/api/day/{d.isoformat()}")
    if not data or not data.get("name"):
        return "Sorry, I could not look up the name day"
    when = "Today" if d == date.today() else "Tomorrow" if d == date.today() + timedelta(days=1) else _fmt_date(d)
    return f"{when} the name day is {data['name']}"


_MOVES = {"legs": ["squats", "lunges", "glute bridges", "wall sit", "calf raises", "jump squats"],
          "arms": ["push ups", "tricep dips on a chair", "plank shoulder taps", "arm circles", "diamond push ups", "pike push ups"],
          "core": ["plank", "crunches", "bicycle crunches", "leg raises", "mountain climbers", "russian twists"],
          "cardio": ["jumping jacks", "high knees", "butt kicks", "burpees", "skaters", "fast feet"]}


def quick_workout(minutes: str = "10", focus: str = "") -> str:
    """A bodyweight workout of the asked length: 40 seconds work, 20 seconds rest."""
    n = max(5, min(30, int(_amount(minutes) or 10)))
    low = (focus or "").lower()
    key = next((k for k in _MOVES if k in low), None) or ("legs" if "leg" in low else None)
    pool = _MOVES[key] if key else [m for k in _MOVES for m in random.sample(_MOVES[k], 2)]
    random.shuffle(pool)
    moves = [pool[i % len(pool)] for i in range(n - 2)]
    return (f"{n} minute {key or 'full body'} workout. Start with one minute of marching on the spot. Then do each for 40 seconds with 20 seconds rest: "
            + ", ".join(moves) + ". Finish with one minute of stretching")



TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "Get the current weather for a place. Use for questions about "
                "weather, temperature, rain, wind, or humidity anywhere in the world."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "City or place name, e.g. 'Prague' or 'Paris, France'. Leave empty for the home city.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_time",
            "description": (
                "Get the current date and local time. Use when the user asks "
                "what time or date it is, or anything about today."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_news",
            "description": (
                "Get the latest news headlines, numbered, worldwide or about a topic. Use for questions about "
                "the news, current events, or what is happening. After the headlines the user can ask for "
                "more about one story: then use news_details."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": ("Topic or place for the news, e.g. 'technology'. Also 'Czech Republic', 'football', "
                                        "'business', 'science', 'health', or 'local' for the home city. "
                                        "Leave empty for the top world headlines."),
                    },
                    "count": {
                        "type": "string",
                        "description": "How many headlines, e.g. '3'. Up to 10. Leave empty for five.",
                    },
                },
                "required": [],
            },
        },
    },
]

def _tool(name: str, description: str, properties: dict = None, required: list = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties or {}, "required": required or []},
        },
    }


def _text(description: str, example: str = None) -> dict:
    prop = {"type": "string", "description": description}
    if example is not None:
        prop["example"] = example
    return prop


TOOLS.extend([
    # ---- time tools (timers.py) ----
    _tool(
        "set_timer",
        "Start a countdown timer; Kate speaks up when it runs out. Use for 'set a timer for ...', "
        "'timer for 10 minutes', 'tell me when 5 minutes are over'.",
        {
            "duration": _text("How long, e.g. '10 minutes'. Also fine: '1 hour 30 minutes', '90 seconds', 'half an hour'."),
            "label": _text("Optional name of the timer, e.g. 'pasta'. Leave empty if the user gave none."),
        },
        ["duration"],
    ),
    _tool(
        "set_reminder",
        "Remind the user of something later, or set an alarm, after a delay or at a clock time. "
        "Use for 'remind me in 20 minutes to ...', 'wake me at 7', 'remind me at 6 PM'. "
        "If the user gives no time at all, ask them when instead of using this.",
        {
            "when": _text("A delay or a clock time, e.g. 'in 20 minutes'. Also: 'at 6 PM', 'at 7:30 AM', 'tomorrow at 8'."),
            "message": _text("What to remind about, as a short phrase, e.g. 'call mom'. Leave empty for a plain alarm."),
        },
        ["when"],
    ),
    _tool(
        "list_timers",
        "Say which timers, reminders and alarms are running and how long is left. "
        "Use for 'how much time is left', 'what timers do I have'.",
    ),
    _tool(
        "cancel_timer",
        "Cancel a timer, reminder or alarm. Use for 'cancel the timer', 'stop the pasta timer', 'delete my reminder'.",
        {"name": _text("Which one, e.g. 'pasta'. Use 'all' for every one. Leave empty when there is only one.")},
    ),
    _tool(
        "stopwatch",
        "Start, check, stop or reset a stopwatch. Use for 'start the stopwatch', 'how long has it been', 'stop the stopwatch'.",
        {"action": _text("One of 'start', 'check', 'stop' or 'reset', e.g. 'start'.")},
        ["action"],
    ),
    # ---- hardware tools (hardware.py) ----
    _tool(
        "set_volume",
        "Change how loud Kate speaks. Use for 'louder', 'quieter', 'turn it up', 'turn it down', "
        "'set the volume to 60', 'mute', 'unmute'.",
        {"level": _text("A number from 0 to 100, or a change, e.g. 'louder'. Also: 'quieter', 'a bit louder', 'up 20', 'max', 'mute', 'unmute'.")},
        ["level"],
    ),
    _tool(
        "get_volume",
        "Tell the current speaker volume. Use for 'what is the volume'.",
    ),
])

_EXTRA_SPECS = [
    _tool("calculate", "Do math: arithmetic, percentages, powers, roots. Use for 'what is 15 percent of 80', "
          "'12 times 7', 'square root of 144', 'split 86 by 4'. Never calculate in your head.",
          {"expression": _text("The math, e.g. '15% of 80'. Also: '12 * 7', 'sqrt(144)', '2 to the power of 10'.")},
          ["expression"]),
    _tool("convert_units", "Convert between units of length, weight, volume, speed, area, time, data size and "
          "temperature. Use for 'how many miles is 10 kilometers', '350 Fahrenheit in Celsius', 'cups in a liter'.",
          {"value": _text("The number, e.g. '10'."),
           "from_unit": _text("Unit to convert from, e.g. 'kilometers'. Also: 'pounds', 'fahrenheit', 'mph'."),
           "to_unit": _text("Unit to convert to, e.g. 'miles'.")},
          ["value", "from_unit", "to_unit"]),
    _tool("convert_currency", "Convert money at today's exchange rate. Use for 'how many euros is 100 dollars', "
          "'what is 50 pounds in crowns'.",
          {"amount": _text("The amount, e.g. '100'."),
           "from_currency": _text("Currency to convert from, e.g. 'dollars'. Also: 'EUR', 'pounds', 'crowns'."),
           "to_currency": _text("Currency to convert to, e.g. 'euros'.")},
          ["amount", "from_currency", "to_currency"]),
    _tool("get_crypto_price", "Get the current price of a cryptocurrency. Use for 'bitcoin price', 'how much is ethereum'.",
          {"coin": _text("Coin name or symbol, e.g. 'bitcoin'. Also: 'ETH', 'solana'."),
           "currency": _text("Price currency, e.g. 'USD'. Also: 'EUR', 'CZK'. Leave empty for dollars.")},
          ["coin"]),
    _tool("define_word", "Give the dictionary definition of an English word. Use for 'what does ... mean', 'define ...'.",
          {"word": _text("The word, e.g. 'ephemeral'.")}, ["word"]),
    _tool("wiki_summary", "Short encyclopedia summary of a person, place, thing or idea. Use for 'who is ...', "
          "'what is ...', 'tell me about ...' when it is a factual topic.",
          {"topic": _text("What to look up, e.g. 'Marie Curie'."),
           "detail": _text("How much, e.g. 'short'. Use 'long' when the user wants to hear more.")}, ["topic"]),
    _tool("translate", "Translate between English and another language, in either direction. Use for 'how do you say ... "
          "in German', 'translate ... to Czech', or 'what does this German sentence mean'.",
          {"text": _text("The text to translate, e.g. 'where is the train station'."),
           "language": _text("Target language, e.g. 'German'. Also: 'Czech', 'French', 'Japanese'."),
           "from_language": _text("Source language when it is not English, e.g. 'German'. "
                                  "Leave empty when translating from English.", "")},
          ["text", "language"]),
    _tool("spell_word", "Spell a word letter by letter. Use for 'how do you spell ...', 'spell ...'.",
          {"word": _text("The word, e.g. 'necessary'.")}, ["word"]),
    _tool("world_time", "Current date and time in another city or country. Use for 'what time is it in Tokyo'.",
          {"location": _text("City or place, e.g. 'Tokyo' or 'New York'.")}, ["location"]),
    _tool("get_forecast", "Weather FORECAST for later today, tomorrow, a weekday or the coming week (get_weather is only "
          "for right now). Use for 'will it rain tomorrow', 'forecast for Friday', 'weather this week'.",
          {"location": _text("City or place, e.g. 'Prague'. Leave empty for the home location."),
           "day": _text("Which day, e.g. 'tomorrow'. Also: 'today', 'Friday', 'in 3 days', 'week'.")},
          ["location"]),
    _tool("get_sun_times", "Sunrise, sunset and daylight length today. Use for 'when is sunset', 'when does the sun rise'.",
          {"location": _text("City or place, e.g. 'Prague'. Leave empty for the home location.")}),
    _tool("get_air_quality", "Current air quality and fine dust in a place. Use for 'how is the air', 'is there smog', 'air quality'.",
          {"location": _text("City or place, e.g. 'Ostrava'. Leave empty for the home location.")}),
    _tool("days_until", "Count the days until a date or holiday, and say which weekday it is. Use for "
          "'how many days until Christmas', 'what day is June 5', 'days till Easter'.",
          {"target": _text("A date or holiday, e.g. 'December 25'. Also: 'Easter', 'Halloween', '2027-01-01', '24.12.'.")},
          ["target"]),
    _tool("next_holiday", "The next public holidays of a country. Use for 'when is the next holiday', 'next day off'.",
          {"country": _text("Country, e.g. 'Czech Republic'. Leave empty for the home country.")}),
    _tool("moon_phase", "Current phase of the moon and the next full and new moon. Use for 'is there a full moon', 'moon phase'."),
    _tool("flip_coin", "Flip a coin. Use for 'flip a coin', 'heads or tails'."),
    _tool("roll_dice", "Roll one or more dice. Use for 'roll a die', 'roll two dice', 'roll a d20'.",
          {"sides": _text("Number of sides, e.g. '6'. Also '20' or '2d6'."),
           "count": _text("How many dice, e.g. '1'.")}),
    _tool("random_number", "Pick a random number in a range. Use for 'pick a number between 1 and 100'.",
          {"low": _text("Lowest number, e.g. '1'."), "high": _text("Highest number, e.g. '100'.")},
          ["low", "high"]),
    _tool("pick_random", "Choose one of several options for the user. Use for 'help me decide', 'pizza or pasta, you pick'.",
          {"options": _text("The options separated by commas, e.g. 'pizza, pasta, sushi'.")}, ["options"]),
    _tool("tell_joke", "Tell a joke. Use for 'tell me a joke', 'make me laugh', 'tell me a programming joke'.",
          {"topic": _text("Kind of joke, e.g. 'programming'. Also 'pun', 'spooky', 'christmas'. Leave empty for a dad joke.")}),
    _tool("fun_fact", "Tell a random fun fact. Use for 'tell me something interesting', 'fun fact'."),
    _tool("add_note", "Write down a note for later. Use for 'make a note that ...', 'remember that ...', 'write down ...'.",
          {"text": _text("The note, e.g. 'the wifi password is in the drawer'.")}, ["text"]),
    _tool("read_notes", "Read the saved notes, or search them. Use for 'what are my notes', 'what did I ask you to remember', "
          "'what did I note about the dentist', 'where did I write the wifi password'.",
          {"query": _text("Word to search for, e.g. 'wifi'. Leave empty to read the latest notes.")}),
    _tool("clear_notes", "Delete notes. Use for 'delete my notes', 'delete the last note', 'delete note 2'.",
          {"which": _text("What to delete, e.g. 'all'. Also: 'last' or a number like '2'.")}),
    _tool("add_to_list", "Add things to the shopping list, to-do list or any named list. Use for 'add milk to my shopping list', "
          "'put call the dentist on my to-do list'.",
          {"item": _text("What to add, e.g. 'milk, eggs'."),
           "list_name": _text("Which list, e.g. 'shopping'. Also: 'todo' or any name. Leave empty for shopping.")},
          ["item"]),
    _tool("read_list", "Read a list out loud. Use for 'what is on my shopping list', 'read my to-do list', 'what lists do I have'.",
          {"list_name": _text("Which list, e.g. 'shopping'. Also: 'todo', or 'all' for an overview. Leave empty for shopping.")}),
    _tool("remove_from_list", "Remove things from a list. Use for 'take milk off the list', 'I bought the eggs', 'done with the dentist'.",
          {"item": _text("What to remove, e.g. 'milk'."),
           "list_name": _text("Which list, e.g. 'shopping'. Also: 'todo'. Leave empty for shopping.")},
          ["item"]),
    _tool("clear_list", "Empty a whole list. Use for 'clear my shopping list', 'start the list over'.",
          {"list_name": _text("Which list, e.g. 'shopping'. Also: 'todo'. Leave empty for shopping.")}),
    _tool("pc_status", "Status of the computer Kate runs on: processor, memory, disk, battery. Use for 'how is the computer doing'."),
    _tool("set_home_location", "Remember which city the user lives in, so weather, forecast, air quality, sun times and "
          "holidays work without naming a place. Use for 'I live in Ostrava', 'my home is Brno', 'set my location to Prague'.",
          {"location": _text("City, e.g. 'Ostrava'. Also: 'Paris, France'.")}, ["location"]),
    _tool("daily_briefing", "A spoken morning summary: date, weather, air quality warning, sunset, upcoming holiday and the to-do list. "
          "Use for 'good morning', 'brief me', 'catch me up', 'what does my day look like'."),
    _tool("rain_check", "Will it rain in the next hours, and when does it start and stop. Use for 'do I need an umbrella', "
          "'will it rain this afternoon', 'is it going to rain soon'.",
          {"location": _text("City or place, e.g. 'Prague'. Leave empty for the home city."),
           "hours": _text("How many hours ahead, e.g. '12'. Up to 48.")}),
    _tool("tip_split", "Work out the tip and split a restaurant bill between people. Use for 'what is a tip on 850', "
          "'split 1200 between 4 people with a 10 percent tip'.",
          {"bill": _text("The bill amount, e.g. '850'."),
           "tip_percent": _text("Tip in percent, e.g. '10'. Leave empty for the usual tip."),
           "people": _text("How many people share it, e.g. '4'. Leave empty for one.")}, ["bill"]),
    _tool("date_math", "Date calculations: what date is it in N days or weeks, what was it N days ago, how many days between "
          "two dates, how old someone is, what weekday a date is. Use for 'what date is in 90 days', 'how old is someone "
          "born in 1990', 'how long since March 3', 'what day of the week is July 4 2027'.",
          {"start": _text("Starting date, e.g. 'today'. Also: 'March 3 2026', '1990-05-12', 'tomorrow'."),
           "change": _text("Time to add or subtract, e.g. '90 days'. Also: '3 weeks', '2 months ago', '1 year'. Leave empty if not needed."),
           "until": _text("Second date to measure the time between, e.g. 'today'. Leave empty if not needed.")}),
    _tool("distance_between", "Distance between two places with a rough driving time. Use for 'how far is Vienna from Prague', "
          "'how far is it to Berlin' (from home).",
          {"from_place": _text("Starting place, e.g. 'Prague'. Leave empty for the home city."),
           "to_place": _text("Destination, e.g. 'Vienna'.")}, ["to_place"]),
    _tool("news_details", "More about ONE story from the headlines just read: who reports it, how old it is and what the "
          "article says. Use for 'tell me more about the second one', 'what is that story about', 'more on the "
          "Ukraine one', 'read me the third article'. Pass the story number or a few words from its headline.",
          {"story": _text("Which story, e.g. 'second'. Also '3', 'the next one', or words like 'Ukraine'."),
           "depth": _text("'short' normally. Use 'long' when the user wants all the details.")}),
    _tool("animal_sound", "What sound an animal makes, with a fun fact. Use for 'what does a cow say', "
          "'make a cat sound', 'do an owl', 'give me a random animal sound'.",
          {"animal": _text("The animal, e.g. 'cow'. Leave empty for a random animal.")}),
    _tool("recipe_search", "Find a recipe: ingredients and steps. Use for 'how do I make carbonara', 'a recipe for pancakes', "
          "'what should I cook' (random).",
          {"dish": _text("The dish, e.g. 'lasagne'. Leave empty for a random recipe."),
           "part": _text("What to say: 'overview' normally, 'ingredients' for the full shopping list, 'steps' for the method.")}),
    _tool("get_stock_price", "Latest price of a stock or index and how it moved today. Use for 'how is Tesla stock', "
          "'apple share price', 'how is the S and P 500'.",
          {"company": _text("Company or ticker, e.g. 'Apple'. Also 'TSLA', 'Nasdaq', 'S and P 500'.")}, ["company"]),
    _tool("today_in_history", "Things that happened on this day in history. Use for 'what happened today in history', "
          "'on this day', 'what happened on July 4'.",
          {"day": _text("A date, e.g. 'July 4'. Leave empty for today."),
           "count": _text("How many events, e.g. '2'. Up to 4.")}),
    _tool("trivia", "Play trivia: ask a quiz question, then check the answer. Use for 'ask me a trivia question', 'quiz me', "
          "and when the user answers a pending question, or gives up.",
          {"action": _text("'new' for a question. 'reveal' when the user gives up."),
           "guess": _text("The user's answer to the pending question, e.g. 'B' or 'Jupiter'. Leave empty for a new question.")}),
    _tool("add_birthday", "Remember someone's birthday. Use for 'Anna's birthday is May 12', 'remember my dad was born on 3 March 1965'.",
          {"name": _text("The person, e.g. 'Anna'."),
           "birthday": _text("The date, e.g. 'May 12'. Add the year, like '1990-05-12', to also know their age.")},
          ["name", "birthday"]),
    _tool("get_birthdays", "Say when a birthday is, or which birthdays are coming up. Use for 'when is Anna's birthday', "
          "'whose birthday is next', 'any birthdays coming up'.",
          {"who": _text("The person, e.g. 'Anna'. Leave empty for the next birthdays.")}),
    _tool("remove_birthday", "Forget a saved birthday. Use for 'forget Anna's birthday'.",
          {"name": _text("The person, e.g. 'Anna'.")}, ["name"]),
    _tool("log_expense", "Write down money the user spent. Use for 'I spent 250 on lunch', 'log 40 for coffee', 'add an expense of 1200 for groceries'.",
          {"amount": _text("The amount, e.g. '250'."),
           "category": _text("What kind, e.g. 'food'. Also 'transport', 'groceries', 'fun'."),
           "note": _text("Optional detail, e.g. 'lunch with Tom'.")}, ["amount"]),
    _tool("spending_summary", "How much the user spent and on what. Use for 'how much did I spend this month', "
          "'what did I spend on food', 'spending today'.",
          {"period": _text("'month' normally. Also 'today', 'yesterday', 'week', 'year', 'all'."),
           "category": _text("Optional category to look at, e.g. 'food'.")}),
    _tool("undo_last_expense", "Delete the last logged expense. Use for 'undo that expense', 'that was a mistake'."),
    _tool("sleep_calculator", "Best bedtime for a wake-up time, or best wake-up time for a bedtime, based on 90 minute sleep "
          "cycles. Use for 'when should I go to bed to wake at 7', 'if I sleep now when should I wake up'.",
          {"wake_time": _text("When the user wants to wake up, e.g. '7 AM'. Leave empty if they give a bedtime."),
           "bedtime": _text("When the user goes to sleep, e.g. '11 PM' or 'now'. Leave empty if they give a wake-up time.")}),
    _tool("magic_8ball", "Answer a yes or no question like a magic 8 ball, for fun. Use for 'ask the magic 8 ball', 'should I order pizza, 8 ball'.",
          {"question": _text("The question, e.g. 'will I win tonight'.")}),
    _tool("word_finder", "Synonyms, opposites, rhymes or similar-sounding words. Use for 'another word for happy', "
          "'what rhymes with orange', 'opposite of brave'.",
          {"word": _text("The word, e.g. 'happy'."),
           "kind": _text("'synonyms' normally. Also 'opposites', 'rhymes', 'sounds like', 'related'.")}, ["word"]),
    _tool("inspire_me", "A short inspiring quote. Use for 'motivate me', 'give me a quote', 'inspire me'."),
]

_MORE_SPECS = [
    _tool("get_earthquakes", "Recent notable earthquakes, magnitude 4.5 and up. Use for 'any earthquakes today', "
          "'latest earthquakes', 'biggest earthquake this week'.",
          {"period": _text("'day' normally, e.g. 'day'. Also 'week' or 'month'."),
           "count": _text("How many, e.g. '3'. Up to 5.")}),
    _tool("iss_location", "Where the International Space Station is right now. Use for 'where is the ISS', "
          "'where is the space station', 'what is the ISS flying over'."),
    _tool("country_info", "Facts about a country: capital, population and currency. Use for "
          "'tell me about Japan', 'what is the capital of Brazil', 'population of Canada'.",
          {"country": _text("Country name, e.g. 'Japan'.")}, ["country"]),
    _tool("public_ip", "The user's public IP address. Use for 'what is my IP', 'what is my public IP address'."),
    _tool("website_status", "Check whether a website is up and how fast it answers. Use for 'is github down', "
          "'is example.com working', 'check my website'.",
          {"site": _text("Website address, e.g. 'example.com'.")}, ["site"]),
    _tool("github_repo", "Stats about a GitHub repository: stars, forks, issues and language. Use for "
          "'how many stars does python have on github', 'tell me about the opencode repo'.",
          {"repo": _text("Repository as owner and name, e.g. 'python/cpython'. A full GitHub URL also works.")},
          ["repo"]),
    _tool("package_info", "Latest version and summary of a Python or JavaScript package. Use for "
          "'what is the latest version of requests', 'npm version of react'.",
          {"name": _text("Package name, e.g. 'requests'. Also 'react'."),
           "ecosystem": _text("'pypi' for Python, 'npm' for JavaScript, e.g. 'pypi'. Leave empty to try both.")},
          ["name"]),
    _tool("cocktail_recipe", "A cocktail recipe: ingredients and how to make it. Use for 'how do I make a margarita', "
          "'recipe for mojito', 'give me a random cocktail'.",
          {"drink": _text("The cocktail, e.g. 'margarita'. Leave empty for a random one."),
           "part": _text("'overview' normally, e.g. 'overview'. Also 'ingredients' or 'steps'.")}),
    _tool("book_search", "Find a book and say who wrote it and what it is about. Use for 'who wrote Dune', "
          "'tell me about the book 1984', 'find a book by Isaac Asimov'.",
          {"query": _text("Book title or author, e.g. 'Dune'."),
           "detail": _text("'short' normally, e.g. 'short'. Use 'long' for more detail.")}, ["query"]),
    _tool("music_artist", "Facts about a music artist or band: country, active years and style. Use for "
          "'who is Nirvana', 'tell me about Dua Lipa', 'what kind of music does Radiohead make'.",
          {"name": _text("Artist or band, e.g. 'Nirvana'.")}, ["name"]),
    _tool("anime_info", "Find an anime and say its year, episode count, rating and what it is about. Use for "
          "'tell me about Attack on Titan', 'what is One Piece about'.",
          {"title": _text("Anime title, e.g. 'Attack on Titan'.")}, ["title"]),
    _tool("pokemon_info", "Pokedex facts about a Pokemon: type, size, abilities and a short description. Use for "
          "'tell me about Pikachu', 'what type is Charizard'.",
          {"name": _text("Pokemon name, e.g. 'Pikachu'.")}, ["name"]),
    _tool("number_fact", "A fun fact about a number, or a random number fact. Use for 'tell me a fact about 42', "
          "'random number fact'.",
          {"number": _text("The number, e.g. '42'. Leave empty for a random fact.")}),
    _tool("cat_fact", "A random fact about cats. Use for 'tell me a cat fact', 'something about cats'."),
    _tool("random_wikipedia", "A random Wikipedia article summary. Use for 'tell me something random', "
          "'random Wikipedia article', 'surprise me with a fact'."),
    _tool("get_pollen", "Pollen levels for trees, grass and weeds in a place. Use for 'how is the pollen today', "
          "'is it bad for allergies', 'pollen count'.",
          {"location": _text("City or place, e.g. 'Prague'. Leave empty for the home location.")}),
    _tool("bmi", "Calculate body mass index from weight and height, with the category. Use for 'what is my BMI', "
          "'BMI for 80 kilos and 180 centimeters'.",
          {"weight": _text("Weight, e.g. '80'. Also '176 pounds'."),
           "height": _text("Height, e.g. '180'. Also '5 feet 10 inches' or '1.8'."),
           "units": _text("'metric' normally, e.g. 'metric'. Use 'imperial' for pounds and inches.")},
          ["weight", "height"]),
    _tool("daily_calories", "Estimate daily calories from weight, height, age, sex and activity. Use for "
          "'how many calories should I eat', 'my daily calorie needs'.",
          {"weight": _text("Weight, e.g. '80'."),
           "height": _text("Height, e.g. '180'."),
           "age": _text("Age in years, e.g. '30'."),
           "sex": _text("'female' or 'male', e.g. 'female'."),
           "activity": _text("'sedentary', 'light', 'moderate', 'active' or 'very active', e.g. 'moderate'."),
           "units": _text("'metric' normally, e.g. 'metric'. Use 'imperial' for pounds and inches.")},
          ["weight", "height", "age"]),
    _tool("pace_calculator", "Running pace and speed from a distance and a time. Use for 'what pace is a 4 hour marathon', "
          "'pace for 10 kilometers in 50 minutes', 'how fast is a 5k in 25 minutes'.",
          {"distance": _text("Distance, e.g. '10 kilometers'. Also '5k', 'marathon', '26.2 miles'."),
           "time_text": _text("Time, e.g. '50 minutes'. Also '4 hours', '3:30:00'."),
           "unit": _text("'km' for pace per kilometer, e.g. 'km'. Use 'mile' for pace per mile.")},
          ["distance", "time_text"]),
    _tool("fuel_cost", "Fuel needed and cost for a trip. Use for 'how much fuel for 300 kilometers', "
          "'trip cost for 200 miles at 30 mpg'.",
          {"distance": _text("Distance, e.g. '300 kilometers'. Also '200 miles'."),
           "consumption": _text("Fuel use, e.g. '6.5' liters per 100 kilometers. Also '30 mpg'."),
           "price": _text("Fuel price per liter or gallon, e.g. '1.50'."),
           "units": _text("'metric' normally, e.g. 'metric'. Use 'imperial' for miles, gallons and mpg.")},
          ["distance", "consumption", "price"]),
]

_EXTRA_SPECS.extend(_MORE_SPECS)


_MORE_SPECS2 = [
    _tool("add_event", "Put an appointment or event in the calendar. Use for 'add dentist tomorrow at 3 PM', 'remind me about the meeting on Friday at 9', 'put a party on October 30'.",
          {"title": _text("What it is, e.g. 'dentist'."), "when": _text("When, e.g. 'tomorrow at 3 PM'. Also 'Friday 18:30', 'October 30 at 6 PM', 'in 2 weeks'.")}, ["title", "when"]),
    _tool("get_events", "Read the calendar. Use for 'what do I have today', 'what is on tomorrow', 'what is my week like', 'am I free on Friday'.",
          {"day": _text("Which day, e.g. 'today'. Also 'tomorrow', 'Friday', 'October 30', or 'week'.")}),
    _tool("cancel_event", "Delete an upcoming calendar event. Use for 'cancel the dentist', 'remove the meeting from my calendar'.",
          {"title": _text("Words from the event, e.g. 'dentist'.")}, ["title"]),
    _tool("log_habit", "Count something the user did, for tracking. Use for 'I drank a glass of water', 'log a workout', 'I read 20 pages'.",
          {"habit": _text("What was done, e.g. 'water'. Also 'workout', 'pages'."), "amount": _text("How many, e.g. '1'. Use '20' for 20 pages.")}, ["habit"]),
    _tool("habit_stats", "Totals and streak of counted habits. Use for 'how much water did I drink', 'how many workouts this week', 'what is my streak'.",
          {"habit": _text("Which habit, e.g. 'water'. Leave empty for all of them.")}),
    _tool("convert_time", "Convert a clock time between two places. Use for 'when it is 3 PM in Prague what time is it in Tokyo', 'my call is at 9 in New York, what is that for me'.",
          {"clock": _text("The time, e.g. '3 PM'."), "from_place": _text("Where that time is, e.g. 'Prague'. Leave empty for here."), "to_place": _text("Where to convert to, e.g. 'Tokyo'.")}, ["clock", "to_place"]),
    _tool("compare_deals", "Which of two offers is cheaper per unit. Use for 'is 500 grams for 40 or 1 kilo for 70 cheaper', 'compare two shampoos'.",
          {"price_a": _text("Price of the first offer, e.g. '40'."), "amount_a": _text("Amount of the first, with unit, e.g. '500 g'."),
           "price_b": _text("Price of the second offer, e.g. '70'."), "amount_b": _text("Amount of the second, with unit, e.g. '1 kg'.")}, ["price_a", "amount_a", "price_b", "amount_b"]),
    _tool("loan_payment", "Monthly payment of a loan or mortgage. Use for 'what is the payment on a 3 million loan at 5 percent for 20 years'.",
          {"amount": _text("Loan amount, e.g. '3000000'."), "rate": _text("Yearly interest in percent, e.g. '5'."), "years": _text("Length, e.g. '20'. Also '36 months'.")}, ["amount", "rate", "years"]),
    _tool("compound_interest", "What savings grow to. Use for 'what is 10000 worth in 10 years at 4 percent', 'if I save 200 a month for 5 years'.",
          {"amount": _text("Starting amount, e.g. '10000'. Use '0' if none."), "rate": _text("Yearly interest in percent, e.g. '4'."), "years": _text("How long, e.g. '10'."),
           "monthly_deposit": _text("Saved every month, e.g. '200'. Leave empty if none.")}, ["amount", "rate", "years"]),
    _tool("vat_calculator", "Add VAT to a price or take it out. Use for 'what is 1000 with VAT', 'how much VAT is in 1210'.",
          {"amount": _text("The amount, e.g. '1000'."), "rate": _text("VAT percent, e.g. '21'. Leave empty for the usual rate."),
           "mode": _text("'add' for a price without VAT, 'remove' for a price that already includes VAT.")}, ["amount"]),
    _tool("sports_scores", "Today's scores for a league or one team. Use for 'how did Arsenal do', 'NBA scores', 'Champions League results', 'is there a hockey game'.",
          {"league": _text("The league, e.g. 'Premier League'. Also 'NBA', 'NHL', 'NFL', 'La Liga', 'Bundesliga', 'Champions League'."), "team": _text("Optional team, e.g. 'Arsenal'.")}, ["league"]),
    _tool("smart_home", "Control the smart home (Home Assistant): lights, switches, blinds, locks, scenes, thermostat. Use for 'turn off the living room light', 'dim the bedroom lamp to 30 percent', 'close the blinds', 'lock the door'.",
          {"device": _text("The device, e.g. 'living room light'."), "action": _text("'on', 'off', 'toggle', 'open', 'close', 'lock', 'unlock'. For a level use 'set'."),
           "value": _text("A number when needed, e.g. '30' for brightness percent or '21' for degrees.")}, ["device", "action"]),
    _tool("home_status", "State of a smart home device or sensor, or which lights are on. Use for 'is the garage door closed', 'how warm is the bedroom', 'which lights are on'.",
          {"device": _text("The device or sensor, e.g. 'bedroom temperature'. Leave empty to list lights that are on.")}),
    _tool("wake_on_lan", "Wake up a computer on the home network. Use for 'turn on my PC', 'wake the NAS'.",
          {"device": _text("The device name, e.g. 'pc'.")}),
    _tool("cook_timer", "Start a timer with the usual cooking time of a food. Use for 'boil an egg', 'timer for the pasta', 'brew green tea'.",
          {"food": _text("The food, e.g. 'egg'. Also 'pasta', 'rice', 'potatoes', 'dumplings', 'tea'."), "doneness": _text("Optional, e.g. 'soft', 'hard', 'brown', 'green'.")}, ["food"]),
    _tool("recipe_by_ingredient", "Dishes you can make with an ingredient. Use for 'what can I cook with chicken', 'ideas for potatoes'.",
          {"ingredient": _text("The ingredient, e.g. 'chicken'.")}, ["ingredient"]),
    _tool("nutrition_info", "Calories, protein, carbs and fat of a food. Use for 'how many calories in a banana', 'nutrition of 200 grams of rice'.",
          {"food": _text("The food, e.g. 'banana'."), "amount": _text("Optional weight, e.g. '200 g'.")}, ["food"]),
    _tool("name_day", "Czech name day for a day. Use for 'who has a name day today', 'name day tomorrow'.",
          {"day": _text("Which day, e.g. 'tomorrow'. Leave empty for today.")}),
    _tool("quick_workout", "A short bodyweight workout. Use for 'give me a 10 minute workout', 'a quick ab workout', 'I want to exercise'.",
          {"minutes": _text("Length in minutes, e.g. '10'. 5 to 30."), "focus": _text("'legs', 'arms', 'core' or 'cardio'. Leave empty for full body.")}),
]
_EXTRA_SPECS.extend(_MORE_SPECS2)

# ---------------------------------------------------------------------------
# 20 more tools: sky & network, calculators, health, kitchen, converters, fun
# ---------------------------------------------------------------------------

def _floats(text) -> list:
    """All numbers in a text. Both 1,5 and 1.5 are decimals; 1,000 is a thousand."""
    cleaned = re.sub(r"(?<=\d),(?=\d{1,2}(?!\d))", ".", str(text or ""))
    cleaned = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", cleaned)
    return [float(m) for m in re.findall(r"-?\d+(?:\.\d+)?", cleaned)]


def _first_float(text, default=None):
    found = _floats(text)
    return found[0] if found else default


def _cash(x: float) -> str:
    """An amount with the user's currency label, e.g. '1,200 CZK'."""
    return f"{_money(x)} {_env('EXPENSE_CURRENCY')}".strip()


def _and_join(items: list) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


_COMPASS = ["north", "north-northeast", "northeast", "east-northeast", "east", "east-southeast",
            "southeast", "south-southeast", "south", "south-southwest", "southwest", "west-southwest",
            "west", "west-northwest", "northwest", "north-northwest"]


def uv_index(location: str = "") -> str:
    """Current and peak UV index with sunscreen advice (Open-Meteo, no key)."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"],
                 "current": "uv_index", "daily": "uv_index_max", "timezone": "auto"})
    now = ((data or {}).get("current") or {}).get("uv_index")
    peaks = ((data or {}).get("daily") or {}).get("uv_index_max") or [None]
    peak = peaks[0]
    if now is None and peak is None:
        return "Sorry, I could not get the UV index"

    def level(v: float) -> str:
        return ("low" if v < 3 else "moderate" if v < 6 else "high" if v < 8
                else "very high" if v < 11 else "extreme")

    name = place.get("name") or "there"
    parts = []
    if now is not None:
        parts.append(f"In {name} the UV index is {_short(now)} right now, which is {level(now)}")
    if peak is not None:
        parts.append(f"today's peak is {_short(peak)}, {level(peak)}")
    text = ", and ".join(parts) if len(parts) == 2 else parts[0]
    if peak is not None and peak >= 3:
        text += ". Sunscreen is a good idea"
    return text


def wind_info(location: str = "") -> str:
    """Current wind speed, gusts and direction (Open-Meteo, no key)."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"],
                 "current": "wind_speed_10m,wind_gusts_10m,wind_direction_10m", "timezone": "auto"})
    cur = (data or {}).get("current") or {}
    speed = cur.get("wind_speed_10m")
    if speed is None:
        return "Sorry, I could not get the wind"
    gust = cur.get("wind_gusts_10m")
    degrees = cur.get("wind_direction_10m")
    feel = ("calm" if speed < 5 else "a light breeze" if speed < 20 else "a moderate wind" if speed < 40
            else "a strong wind" if speed < 60 else "a storm-force wind")
    text = f"In {place.get('name') or 'there'} it is {feel}, {_short(speed)} kilometers per hour"
    if degrees is not None:
        text += f" from the {_COMPASS[int((degrees % 360) / 22.5 + 0.5) % 16]}"
    if gust is not None and gust - speed >= 10:
        text += f", with gusts up to {_short(gust)}"
    return text


def password_generator(length: str = "", kind: str = "") -> str:
    """A random password or PIN, read out character by character (uses `secrets`)."""
    kind = (kind or "").strip().lower()
    wanted = _first_float(length)
    if "pin" in kind or "digit" in kind or "number" in kind:
        size = max(4, min(int(wanted or 6), 12))
        chars = [secrets.choice("0123456789") for _ in range(size)]
        label = "PIN"
    else:
        size = max(8, min(int(wanted or 14), 40))
        lower, upper, digits = "abcdefghijkmnopqrstuvwxyz", "ABCDEFGHJKLMNPQRSTUVWXYZ", "23456789"
        pool = lower + upper + digits
        while True:
            chars = [secrets.choice(pool) for _ in range(size)]
            if (any(c in lower for c in chars) and any(c in upper for c in chars)
                    and any(c in digits for c in chars)):
                break
        label = "password"
    spoken = ", ".join(f"capital {c}" if c.isupper() else c for c in chars)
    return f"Here is a {size} character {label}: {spoken}"


_ROMAN_PAIRS = [(1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
                (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def _to_roman(n: int) -> str:
    out = []
    for value, symbol in _ROMAN_PAIRS:
        while n >= value:
            out.append(symbol)
            n -= value
    return "".join(out)


def _from_roman(s: str) -> int:
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    total = 0
    for i, ch in enumerate(s):
        v = values[ch]
        total += -v if i + 1 < len(s) and values[s[i + 1]] > v else v
    return total


def roman_numerals(value: str = "") -> str:
    """Convert a number to Roman numerals or Roman numerals to a number."""
    s = re.sub(r"[\s,]", "", str(value or "")).upper()
    if re.fullmatch(r"\d+", s):
        n = int(s)
        if not 1 <= n <= 3999:
            return "Roman numerals only cover 1 to 3999"
        return f"{n} in Roman numerals is {' '.join(_to_roman(n))}"
    if re.fullmatch(r"[IVXLCDM]+", s):
        n = _from_roman(s)
        if _to_roman(n) != s:
            return f"{' '.join(s)} is not a valid Roman numeral"
        return f"{' '.join(s)} is {n}"
    return "Tell me a number or a Roman numeral"


_NW_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
            "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
            "eighteen", "nineteen"]
_NW_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_NW_SCALES = ["", "thousand", "million", "billion", "trillion"]


def _under_thousand_words(n: int) -> str:
    parts = []
    if n >= 100:
        parts.append(f"{_NW_ONES[n // 100]} hundred")
        n %= 100
    if n:
        if n < 20:
            parts.append(_NW_ONES[n])
        else:
            parts.append(_NW_TENS[n // 10] + (f"-{_NW_ONES[n % 10]}" if n % 10 else ""))
    return " ".join(parts)


def _int_words(n: int) -> str:
    if n == 0:
        return "zero"
    chunks, i = [], 0
    while n:
        n, rest = divmod(n, 1000)
        if rest:
            chunks.append(" ".join(x for x in (_under_thousand_words(rest), _NW_SCALES[i]) if x))
        i += 1
    return " ".join(reversed(chunks))


def number_to_words(number: str = "") -> str:
    """Spell a number in words, e.g. for writing a cheque."""
    s = re.sub(r"[\s,]", "", str(number or ""))
    m = re.fullmatch(r"(-?)(\d+)(?:\.(\d+))?", s)
    if not m:
        return "Tell me a number to spell out"
    if len(m.group(2)) > 15:
        return "That number is too big for me to spell"
    text = ("minus " if m.group(1) else "") + _int_words(int(m.group(2)))
    if m.group(3):
        text += " point " + " ".join(_NW_ONES[int(d)] for d in m.group(3))
    return f"{s} is {text}"


_BASE_NAMES = {"binary": 2, "bin": 2, "octal": 8, "oct": 8, "decimal": 10, "dec": 10,
               "hex": 16, "hexadecimal": 16}
_BASE_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


def _base_of(name: str):
    s = str(name or "").strip().lower()
    if not s:
        return None
    if s in _BASE_NAMES:
        return _BASE_NAMES[s]
    m = re.search(r"\d+", s)
    return int(m.group()) if m and 2 <= int(m.group()) <= 36 else None


def _to_base(n: int, base: int) -> str:
    if n == 0:
        return "0"
    sign, n, out = ("-" if n < 0 else ""), abs(n), []
    while n:
        n, r = divmod(n, base)
        out.append(_BASE_DIGITS[r])
    return sign + "".join(reversed(out))


def _base_name(base: int) -> str:
    return {2: "binary", 8: "octal", 10: "decimal", 16: "hexadecimal"}.get(base, f"base {base}")


def base_converter(number: str = "", from_base: str = "", to_base: str = "") -> str:
    """Convert between binary, octal, decimal, hexadecimal and any base up to 36."""
    s = re.sub(r"[\s_]", "", str(number or "").lower())
    if not s or len(s) > 64:
        return "Tell me the number to convert"
    src = _base_of(from_base)
    for prefix, b in (("0x", 16), ("0b", 2), ("0o", 8)):
        body = s.lstrip("-")
        if body.startswith(prefix):
            src = src or b
            s = ("-" if s.startswith("-") else "") + body[len(prefix):]
    src = src or (16 if re.search(r"[a-f]", s) else 10)
    try:
        value = int(s, src)
    except ValueError:
        return f"{number} is not a valid {_base_name(src)} number"
    dst = _base_of(to_base)
    targets = [dst] if dst else ([2, 8, 16] if src == 10 else [10])

    def shown(n: int, base: int) -> str:
        text = _to_base(n, base)
        return text if base == 10 else " ".join(text)

    results = [f"{shown(value, b)} in {_base_name(b)}" for b in targets if b != src] or [f"{value} in {_base_name(src)}"]
    return f"{number} in {_base_name(src)} is " + _and_join(results)


_SI_WORDS = (("milli", 1e-3), ("micro", 1e-6), ("mega", 1e6), ("meg", 1e6), ("kilo", 1e3))


def _si_value(text):
    """'20 mA' -> 0.02, '2.2k' -> 2200, '5 volts' -> 5."""
    m = re.match(r"\s*(-?\d+(?:\.\d+)?)\s*([a-zA-Zµ]*)", str(text or ""))
    if not m:
        return None
    value, unit = float(m.group(1)), m.group(2)
    low = unit.lower()
    for word, factor in _SI_WORDS:
        if low.startswith(word):
            return value * factor
    if unit[:1] in ("µ", "u"):
        return value * 1e-6
    if unit[:1] == "m" and len(unit) <= 2:
        return value * 1e-3
    if unit[:1] == "M":
        return value * 1e6
    if unit[:1] == "k" or unit[:1] == "K":
        return value * 1e3
    return value


def _eng(value: float, unit: str) -> str:
    for factor, prefix in ((1e6, "mega"), (1e3, "kilo"), (1, ""), (1e-3, "milli")):
        if abs(value) >= factor:
            return f"{_short(value / factor)} {prefix}{unit}"
    return f"{_short(value / 1e-6)} micro{unit}"


def ohms_law(voltage: str = "", current: str = "", resistance: str = "", power: str = "") -> str:
    """Give any two of voltage, current, resistance, power and get the other two."""
    given = {k: _si_value(v) for k, v in
             (("v", voltage), ("i", current), ("r", resistance), ("p", power)) if str(v or "").strip()}
    given = {k: v for k, v in given.items() if v is not None}
    if len(given) < 2:
        return "Give me any two of voltage, current, resistance or power"
    v, i, r, p = (given.get(k) for k in ("v", "i", "r", "p"))
    try:
        if v is not None and i is not None:
            r, p = v / i, v * i
        elif v is not None and r is not None:
            i, p = v / r, v * v / r
        elif i is not None and r is not None:
            v, p = i * r, i * i * r
        elif v is not None and p is not None:
            i, r = p / v, v * v / p
        elif i is not None and p is not None:
            v, r = p / i, p / (i * i)
        else:
            v, i = math.sqrt(p * r), math.sqrt(p / r)
    except (ZeroDivisionError, ValueError):
        return "Those values do not work together"
    return (f"That gives {_eng(v, 'volts')}, {_eng(i, 'amps')}, {_eng(r, 'ohms')} "
            f"and {_eng(p, 'watts')}")


def paint_calculator(room: str = "", coats: str = "2", ceiling: str = "") -> str:
    """Liters of paint for a room, from length, width and optional wall height."""
    nums = _floats(room)
    if len(nums) < 2:
        return "Tell me the room size, like 4 by 5 meters"
    feet = bool(re.search(r"\b(ft|feet|foot)\b", str(room).lower()))
    k = 0.3048 if feet else 1.0
    length, width = nums[0] * k, nums[1] * k
    height = nums[2] * k if len(nums) >= 3 else 2.5
    n_coats = max(1, min(int(_first_float(coats, 2)), 4))
    walls = 2 * (length + width) * height
    area = walls + (length * width if re.search(r"yes|ceil|true|with", str(ceiling).lower()) else 0)
    liters = math.ceil(area * n_coats / 10 * 2) / 2
    ceil_note = " including the ceiling" if area > walls else ""
    return (f"About {_short(area)} square meters{ceil_note}. For {n_coats} coats you need roughly "
            f"{_short(liters)} liters of paint, at 10 square meters per liter. Subtract doors and windows if you like")


def _md_y(text):
    """(month, day, year or None) from 'tomorrow', '2026-12-24', '24.12.2026', 'March 14', 'Dec 24th 2026'."""
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", str(text or "").strip().lower())
    today = date.today()
    if s in ("", "today", "now"):
        return today.month, today.day, today.year
    if s in ("tomorrow", "yesterday"):
        d = today + timedelta(days=1 if s == "tomorrow" else -1)
        return d.month, d.day, d.year
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return int(m.group(2)), int(m.group(3)), int(m.group(1))
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", s)
    if m:
        return int(m.group(2)), int(m.group(1)), int(m.group(3))
    names = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    month = next((i + 1 for i, n in enumerate(names) if re.search(rf"\b{n}[a-z]*", s)), None)
    nums = [int(x) for x in re.findall(r"\d+", s)]
    day = next((n for n in nums if 1 <= n <= 31), None)
    year = next((n for n in nums if n >= 1000), None)
    return (month, day, year) if month and day else None


def calendar_facts(date_text: str = "") -> str:
    """Weekday, week number, day of the year and leap-year status for a date."""
    parsed = _md_y(date_text)
    if not parsed:
        return "I could not understand that date"
    month, day, year = parsed
    try:
        d = date(year or date.today().year, month, day)
    except ValueError:
        return "That date does not exist"
    total = 366 if calendar.isleap(d.year) else 365
    yday = d.timetuple().tm_yday
    left = total - yday
    text = (f"{d.strftime('%A')}, {d.strftime('%B')} {d.day}, {d.year} is day {yday} of {total} "
            f"and falls in week {d.isocalendar()[1]}. {d.year} is {'' if total == 366 else 'not '}a leap year")
    if left == 0:
        return text + ". It is the last day of the year"
    return text + f". {left} day{'' if left == 1 else 's'} left in the year"


_MORSE = {"a": ".-", "b": "-...", "c": "-.-.", "d": "-..", "e": ".", "f": "..-.", "g": "--.", "h": "....",
          "i": "..", "j": ".---", "k": "-.-", "l": ".-..", "m": "--", "n": "-.", "o": "---", "p": ".--.",
          "q": "--.-", "r": ".-.", "s": "...", "t": "-", "u": "..-", "v": "...-", "w": ".--", "x": "-..-",
          "y": "-.--", "z": "--..", "1": ".----", "2": "..---", "3": "...--", "4": "....-", "5": ".....",
          "6": "-....", "7": "--...", "8": "---..", "9": "----.", "0": "-----"}
_MORSE_BACK = {v: k for k, v in _MORSE.items()}


def morse_code(text: str = "") -> str:
    """Encode text to Morse (spoken as dots and dashes) or decode dots and dashes."""
    raw = str(text or "").strip().lower()
    if not raw:
        return "Tell me what to translate into Morse code"
    symbols = re.sub(r"\bdot\b", ".", re.sub(r"\bdash\b", "-", raw.replace("slash", "/")))
    if re.fullmatch(r"[.\-/\s,|]+", symbols):
        words = re.split(r"\s*[/|]\s*", symbols.strip())
        decoded = ["".join(_MORSE_BACK.get(code, "?") for code in re.split(r"[\s,]+", w.strip()) if code)
                   for w in words]
        return "That says " + " ".join(decoded).strip().upper()
    if len(raw) > 40:
        return "That is too long for me to say in Morse code. Keep it under 40 characters"
    spoken = []
    for word in raw.split():
        letters = [_MORSE[c] for c in word if c in _MORSE]
        if letters:
            spoken.append(", ".join(c.replace(".", "dot ").replace("-", "dash ").strip() for c in letters))
    return f"{raw} in Morse code is " + "; new word; ".join(spoken) if spoken else "I could not find any letters to translate"


def heart_rate_zones(age: str = "", resting_heart_rate: str = "") -> str:
    """Estimated max heart rate and training zones (Tanaka formula, Karvonen with resting rate)."""
    years = _first_float(age)
    if years is None or not 5 <= years <= 100:
        return "Tell me your age, like 35"
    peak = 208 - 0.7 * years
    rest = _first_float(resting_heart_rate)
    if rest is not None and not 30 <= rest < peak:
        rest = None

    def bpm(fraction: float) -> int:
        return round(rest + fraction * (peak - rest)) if rest is not None else round(peak * fraction)

    how = " using your resting rate" if rest is not None else ""
    return (f"Your estimated maximum heart rate is {round(peak)} beats per minute{how}. "
            f"Easy zone: {bpm(.6)} to {bpm(.7)}. Aerobic zone: {bpm(.7)} to {bpm(.8)}. "
            f"Hard zone: {bpm(.8)} to {bpm(.9)}. Above {bpm(.9)} is peak effort")


def water_intake(weight: str = "", exercise_minutes: str = "") -> str:
    """Rough daily water need from body weight and exercise."""
    value = _first_float(weight)
    if value is None:
        return "Tell me your weight, like 70 kilos"
    kg = value * 0.4536 if re.search(r"lb|pound|stone", str(weight).lower()) else value
    if not 20 <= kg <= 300:
        return "That weight does not look right to me"
    minutes = max(0.0, min(_first_float(exercise_minutes, 0.0), 600.0))
    liters = kg * 0.033 + minutes / 60 * 0.5
    text = f"You need about {_short(round(liters, 1))} liters of water a day, around {round(liters / 0.25)} glasses"
    if minutes:
        text += f", counting {_short(minutes)} minutes of exercise"
    return text + ". More if it is hot"


def electricity_cost(power: str = "", hours_per_day: str = "", price_per_kwh: str = "") -> str:
    """Running cost of a device from its power draw, daily hours and the electricity price."""
    watts = _si_value(power)
    hours = _first_float(hours_per_day)
    price = _first_float(price_per_kwh, _first_float(_env("ELECTRICITY_PRICE")))
    if watts is None or watts <= 0:
        return "Tell me the power of the device, like 100 watts"
    if hours is None or not 0 < hours <= 24:
        return "Tell me how many hours a day it runs"
    if price is None:
        return "Tell me the electricity price per kilowatt hour"
    daily_kwh = watts / 1000 * hours
    daily = daily_kwh * price
    return (f"It uses {_short(daily_kwh)} kilowatt hours a day, which costs {_cash(daily)} a day, "
            f"about {_cash(daily * 30)} a month and {_cash(daily * 365)} a year")


def discount_calculator(price: str = "", discount: str = "", extra_discount: str = "") -> str:
    """Sale price after one or two percentage discounts."""
    amount, first = _first_float(price), _first_float(discount)
    second = _first_float(extra_discount, 0.0)
    if amount is None or first is None:
        return "Tell me the price and the discount percent"
    if not (0 <= first <= 100 and 0 <= second <= 100):
        return "A discount has to be between 0 and 100 percent"
    final = amount * (1 - first / 100) * (1 - second / 100)
    both = f"{_short(first)} and then {_short(second)} percent" if second else f"{_short(first)} percent"
    return f"With {both} off, it costs {_cash(final)}. You save {_cash(amount - final)}"


def statistics_summary(numbers: str = "") -> str:
    """Count, total, average, median, extremes and spread of a list of numbers."""
    values = _floats(numbers)
    if not values:
        return "Tell me some numbers"
    if len(values) > 200:
        return "That is too many numbers for me to read out, keep it under 200"
    text = (f"{len(values)} number{'s' if len(values) != 1 else ''}. Total {_short(sum(values))}, "
            f"average {_short(statistics.fmean(values))}, median {_short(statistics.median(values))}, "
            f"lowest {_short(min(values))}, highest {_short(max(values))}")
    if len(values) >= 2:
        text += f", standard deviation {_short(statistics.stdev(values))}"
    return text


_ZODIAC_STARTS = [(1, 20, "Aquarius"), (2, 19, "Pisces"), (3, 21, "Aries"), (4, 20, "Taurus"),
                  (5, 21, "Gemini"), (6, 21, "Cancer"), (7, 23, "Leo"), (8, 23, "Virgo"),
                  (9, 23, "Libra"), (10, 23, "Scorpio"), (11, 22, "Sagittarius"), (12, 22, "Capricorn")]
_CHINESE_ZODIAC = ["Rat", "Ox", "Tiger", "Rabbit", "Dragon", "Snake", "Horse", "Goat", "Monkey",
                   "Rooster", "Dog", "Pig"]


def zodiac_sign(birthday: str = "") -> str:
    """Western star sign for a birth date, plus the Chinese animal when a year is given."""
    parsed = _md_y(birthday) if str(birthday or "").strip() else None
    if not parsed:
        return "Tell me a birthday, like March 14 1990"
    month, day, year = parsed
    try:
        date(2000, month, day)
    except ValueError:
        return "That date does not exist"
    sign = "Capricorn"
    for m, d, name in _ZODIAC_STARTS:
        if (month, day) >= (m, d):
            sign = name
    text = f"Someone born on {date(2000, month, day).strftime('%B')} {day} is a {sign}"
    if year:
        text += f". In the Chinese zodiac {year} is the year of the {_CHINESE_ZODIAC[(year - 4) % 12]}"
        if month <= 2:
            text += ", unless the birthday is before Lunar New Year"
    return text


def ping_host(host: str = "", port: str = "") -> str:
    """Check whether a host answers, and how fast, by timing a TCP connection."""
    m = re.match(r"^\s*(?:\w+://)?([a-z0-9._-]+)(?::(\d+))?", str(host or "").lower())
    if not m:
        return "Tell me which host to check"
    name = m.group(1)
    explicit = _first_float(port) or (int(m.group(2)) if m.group(2) else None)
    ports = [int(explicit)] if explicit and 1 <= explicit <= 65535 else [443, 80]
    for p in ports:
        start = time.perf_counter()
        try:
            with socket.create_connection((name, p), timeout=3):
                ms = (time.perf_counter() - start) * 1000
            return f"{name} answered in {round(ms)} milliseconds on port {p}"
        except socket.gaierror:
            return f"I could not find a host called {name}"
        except OSError:
            continue
    return f"{name} did not answer on port {_and_join([str(p) for p in ports]).replace(' and ', ' or ')}"


_GRAMS_PER_CUP = {
    "powdered sugar": 120, "icing sugar": 120, "brown sugar": 213, "sugar": 200, "flour": 120,
    "butter": 227, "honey": 340, "milk": 245, "water": 237, "rice": 185, "oats": 90, "cocoa": 85,
    "olive oil": 216, "oil": 218, "salt": 288, "yogurt": 245, "cream": 238, "peanut butter": 258,
    "chocolate chips": 170, "parmesan": 100,
}
_COOK_UNIT_PATTERNS = ((r"tbsp|tbs|tablespoons?", "tbsp"), (r"tsp|teaspoons?", "tsp"), (r"cups?", "cup"),
                       (r"kg|kilograms?|kilos?", "kg"), (r"g|grams?", "g"), (r"oz|ounces?", "oz"),
                       (r"lbs?|pounds?", "lb"), (r"ml|milliliters?|millilitres?", "ml"))
_COOK_LABELS = {"cup": "cups", "tbsp": "tablespoons", "tsp": "teaspoons", "g": "grams", "kg": "kilograms",
                "oz": "ounces", "lb": "pounds", "ml": "milliliters"}


def _cook_unit(word: str):
    w = str(word or "").strip().lower().rstrip(".")
    return next((unit for pattern, unit in _COOK_UNIT_PATTERNS if re.fullmatch(pattern, w)), None)


def _qty(text: str):
    """(number, rest) from '2 cups', '1/2 cup', '1 1/2 cups'."""
    s = str(text or "").lower().strip()
    m = re.match(r"(\d+)\s+(\d+)\s*/\s*(\d+)\s*(.*)", s)
    if m and int(m.group(3)):
        return int(m.group(1)) + int(m.group(2)) / int(m.group(3)), m.group(4).strip()
    m = re.match(r"(\d+)\s*/\s*(\d+)\s*(.*)", s)
    if m and int(m.group(2)):
        return int(m.group(1)) / int(m.group(2)), m.group(3).strip()
    m = re.match(r"(\d+(?:\.\d+)?)\s*(.*)", s)
    return (float(m.group(1)), m.group(2).strip()) if m else None


def cooking_measure(amount: str = "", ingredient: str = "", to: str = "") -> str:
    """Convert baking measures between cups, spoons, grams and ounces for common ingredients."""
    parsed = _qty(amount)
    if not parsed:
        return "Tell me the amount, like 2 cups"
    value, rest = parsed
    words = rest.split()
    src = _cook_unit(words[0]) if words else None
    if not src:
        return "Tell me the unit, like cups, tablespoons or grams"
    item = re.sub(r"\bof\b", " ", (ingredient or " ".join(words[1:])).lower()).strip()
    key = next((k for k in sorted(_GRAMS_PER_CUP, key=len, reverse=True) if k in item), None)
    if not key:
        return "I know flour, sugar, butter, honey, milk, water, rice, oats, cocoa, oil, salt and a few more"
    cup = _GRAMS_PER_CUP[key]
    per_unit = {"cup": cup, "tbsp": cup / 16, "tsp": cup / 48, "ml": cup / 236.588,
                "g": 1, "kg": 1000, "oz": 28.3495, "lb": 453.592}
    dst = _cook_unit(to) or ("g" if src in ("cup", "tbsp", "tsp", "ml") else "cup")
    result = value * per_unit[src] / per_unit[dst]
    def label(unit: str, n: float) -> str:
        word = _COOK_LABELS[unit]
        return word[:-1] if abs(n - 1) < 1e-9 else word

    return f"{_short(value)} {label(src, value)} of {key} is about {_short(result)} {label(dst, result)}"


def _data_parse(text: str):
    """(amount in base units, is_bits, unit text) from '4 GB', '100 Mbps', '50 megabytes per second'."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*([a-z/ ]*)", str(text or "").lower())
    if not m:
        return None
    unit = m.group(2).strip()
    factor = 1.0
    for key, f in (("tera", 1e12), ("giga", 1e9), ("mega", 1e6), ("kilo", 1e3),
                   ("t", 1e12), ("g", 1e9), ("m", 1e6), ("k", 1e3)):
        if unit.startswith(key):
            factor = f
            break
    return float(m.group(1)) * factor, ("bit" in unit or "bps" in unit), unit


def _spoken_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds < 1:
        return "less than a second"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{n} {name}{'' if n == 1 else 's'}"
             for n, name in ((days, "day"), (hours, "hour"), (minutes, "minute"), (secs, "second")) if n]
    return _and_join(parts[:2])


def download_time(size: str = "", speed: str = "") -> str:
    """How long a download takes from file size and connection speed."""
    file = _data_parse(size)
    if not file or not file[2]:
        return "Tell me the file size, like 4 gigabytes"
    link = _data_parse(speed)
    if not link:
        return "Tell me the connection speed, like 100 megabits per second"
    if not link[2]:  # a bare number is read as megabits per second, the usual way ISPs quote it
        link = (link[0] * 1e6, True, "")
    file_bytes = file[0] / 8 if file[1] else file[0]
    link_bytes = link[0] / 8 if link[1] else link[0]
    if link_bytes <= 0:
        return "That speed does not look right"
    return f"It would take about {_spoken_duration(file_bytes / link_bytes)} at full speed"


def hourly_wage(amount: str = "", period: str = "hour", hours_per_week: str = "40") -> str:
    """Convert pay between hourly, weekly, monthly and yearly."""
    cleaned = re.sub(r"(?<=\d),(?=\d{1,2}(?!\d))", ".", str(amount or "").lower())
    cleaned = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", cleaned)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(k|thousand|m|million)?\b", cleaned)
    if not m:
        return "Tell me the amount, like 30 an hour or 60 thousand a year"
    value = float(m.group(1)) * {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6}.get(m.group(2), 1)
    p = str(period or "hour").lower()
    p = ("hour" if "hour" in p else "week" if "week" in p else "month" if "month" in p
         else "year" if re.search(r"year|annual|salary", p) else "hour")
    hours = _first_float(hours_per_week, 40.0)
    if not 0 < hours <= 100:
        return "Hours per week should be between 1 and 100"
    weekly = {"hour": value * hours, "week": value, "month": value * 12 / 52, "year": value / 52}[p]
    figures = {"hour": weekly / hours, "week": weekly, "month": weekly * 52 / 12, "year": weekly * 52}
    per = {"hour": "an hour", "week": "a week", "month": "a month", "year": "a year"}
    others = [f"{_cash(figures[k])} {per[k]}" for k in ("hour", "week", "month", "year") if k != p]
    return f"{_cash(value)} {per[p]} works out to {_and_join(others)}, at {_short(hours)} hours a week"


_MORE_SPECS3 = [
    _tool("uv_index", "UV index now and today's peak, with sunscreen advice. Use for 'what is the UV index', 'do I need sunscreen', 'how strong is the sun'.",
          {"location": _text("City, e.g. 'Prague'. Leave empty for home.")}),
    _tool("wind_info", "Current wind speed, gusts and direction. Use for 'how windy is it', 'what is the wind like in Brno', 'is it stormy'.",
          {"location": _text("City, e.g. 'Prague'. Leave empty for home.")}),
    _tool("password_generator", "Generate a random password or PIN and read it out. Use for 'make me a password', 'give me a 6 digit PIN'.",
          {"length": _text("How many characters, e.g. '14'."), "kind": _text("'password' normally, e.g. 'password'. Use 'pin' for digits only.")}),
    _tool("roman_numerals", "Convert a number to Roman numerals or back. Use for 'what is 2026 in Roman numerals', 'what is XIV'.",
          {"value": _text("A number like '2026' or Roman numerals like 'XIV'.")}, ["value"]),
    _tool("number_to_words", "Spell a number in words. Use for 'write 1250 in words', 'how do you spell the number 4096'.",
          {"number": _text("The number, e.g. '1250'. Decimals like '3.14' work too.")}, ["number"]),
    _tool("base_converter", "Convert numbers between binary, octal, decimal and hexadecimal. Use for 'what is 255 in binary', 'convert ff from hex to decimal'.",
          {"number": _text("The number, e.g. '255'. Also 'ff', '1010', '0x1F'."), "from_base": _text("Its base, e.g. 'decimal'. Also 'binary', 'octal', 'hex'. Leave empty for decimal."),
           "to_base": _text("Target base, e.g. 'binary'. Leave empty to show the usual ones.")}, ["number"]),
    _tool("ohms_law", "Electronics: give any two of voltage, current, resistance and power, get the rest. Use for 'what resistor for 5 volts and 20 milliamps', 'current through 220 ohms at 3.3 volts'.",
          {"voltage": _text("e.g. '5 V' or '3.3'."), "current": _text("e.g. '20 mA'."), "resistance": _text("e.g. '220 ohm' or '4.7k'."), "power": _text("e.g. '0.5 W'.")}),
    _tool("paint_calculator", "How much paint a room needs. Use for 'how much paint for a 4 by 5 meter room', 'paint for my bedroom'.",
          {"room": _text("Length, width and optional wall height, e.g. '4 by 5 meters, 2.5 high'. Say 'feet' for feet."),
           "coats": _text("Number of coats, e.g. '2'."), "ceiling": _text("'yes' to include the ceiling. Leave empty otherwise.")}, ["room"]),
    _tool("calendar_facts", "Weekday, week number, day of the year and leap year for a date. Use for 'what week is it', 'what day of the year is it', 'is 2028 a leap year', 'what weekday is December 24'.",
          {"date_text": _text("The date, e.g. 'December 24'. Also 'tomorrow', '2028-02-29'. Leave empty for today.")}),
    _tool("morse_code", "Translate text into Morse code or Morse back into text. Use for 'say SOS in Morse code', 'what is dot dash dot in Morse'.",
          {"text": _text("The words to encode, e.g. 'SOS'. Or dots and dashes to decode, e.g. '... --- ...'.")}, ["text"]),
    _tool("heart_rate_zones", "Heart rate training zones from age. Use for 'what is my max heart rate', 'heart rate zones for a 40 year old'.",
          {"age": _text("Age in years, e.g. '35'."), "resting_heart_rate": _text("Optional resting pulse, e.g. '60'.")}, ["age"]),
    _tool("water_intake", "How much water to drink a day. Use for 'how much water should I drink', 'daily water for 70 kilos'.",
          {"weight": _text("Body weight, e.g. '70 kg'. Also '150 pounds'."), "exercise_minutes": _text("Optional minutes of exercise per day, e.g. '45'.")}, ["weight"]),
    _tool("electricity_cost", "Running cost of an appliance. Use for 'what does a 2000 watt heater cost to run', 'cost of leaving a 100 watt PC on all day'.",
          {"power": _text("Device power, e.g. '100 W'. Also '2 kW'."), "hours_per_day": _text("Hours it runs per day, e.g. '8'."),
           "price_per_kwh": _text("Electricity price per kilowatt hour, e.g. '5'. Leave empty for the saved price.")}, ["power", "hours_per_day"]),
    _tool("discount_calculator", "Price after a percentage discount, or two stacked discounts. Use for 'what is 1200 with 30 percent off', 'a jacket for 90 at 20 percent off and another 10'.",
          {"price": _text("Original price, e.g. '1200'."), "discount": _text("Discount percent, e.g. '30'."), "extra_discount": _text("Optional second discount percent, e.g. '10'.")}, ["price", "discount"]),
    _tool("statistics_summary", "Average, median, total, lowest, highest and spread of a list of numbers. Use for 'average of 4, 8 and 15', 'what is the median of these numbers'.",
          {"numbers": _text("The numbers, e.g. '4, 8, 15, 16, 23'.")}, ["numbers"]),
    _tool("zodiac_sign", "Star sign and Chinese zodiac animal for a birthday. Use for 'what sign is March 14', 'what is my zodiac if I was born in 1990'.",
          {"birthday": _text("The birthday, e.g. 'March 14 1990'. Without a year only the star sign is given.")}, ["birthday"]),
    _tool("ping_host", "Check whether a computer, router or server answers and how fast. Use for 'is my NAS up', 'ping google.com', 'can you reach 192.168.1.1'.",
          {"host": _text("Host name or IP, e.g. 'google.com' or '192.168.1.1'."), "port": _text("Optional port, e.g. '22'. Leave empty to try the web ports.")}, ["host"]),
    _tool("cooking_measure", "Convert baking amounts between cups, spoons, grams and ounces for an ingredient. Use for 'how many grams is a cup of flour', '200 grams of sugar in cups'.",
          {"amount": _text("Amount with unit, e.g. '2 cups'. Also '200 g', '3 tbsp'."), "ingredient": _text("The ingredient, e.g. 'flour'. Also 'sugar', 'butter', 'honey'."),
           "to": _text("Optional target unit, e.g. 'grams'. Also 'cups', 'ounces'.")}, ["amount", "ingredient"]),
    _tool("download_time", "How long a download takes. Use for 'how long to download 50 gigabytes on 100 megabit', 'how fast will a 700 MB file arrive'.",
          {"size": _text("File size, e.g. '4 GB'."), "speed": _text("Connection speed, e.g. '100 Mbps'. Also '12 MB/s'.")}, ["size", "speed"]),
    _tool("hourly_wage", "Convert pay between hourly, weekly, monthly and yearly. Use for 'what is 30 an hour per year', 'what is 60 thousand a year per hour'.",
          {"amount": _text("The pay, e.g. '30'. Also '60k'."), "period": _text("What the amount covers: 'hour', 'week', 'month' or 'year'."),
           "hours_per_week": _text("Working hours per week, e.g. '40'.")}, ["amount", "period"]),
]
_EXTRA_SPECS.extend(_MORE_SPECS3)


# ---------------------------------------------------------------------------
# 30 more tools: outfit and clock advice, network checks, electronics, maths,
# fitness and weight tracking. Same rules as above: no API keys, speech-ready
# strings, no trailing period.
# ---------------------------------------------------------------------------
_EXTRA_COUNTRY_NAMES = {
    "china": "CN", "india": "IN", "russia": "RU", "turkey": "TR", "iceland": "IS", "south korea": "KR",
    "korea": "KR", "singapore": "SG", "thailand": "TH", "indonesia": "ID", "vietnam": "VN", "pakistan": "PK",
    "brazil": "BR", "mexico": "MX", "new zealand": "NZ", "ukraine": "UA", "denmark": "DK", "finland": "FI",
    "croatia": "HR", "romania": "RO", "bulgaria": "BG", "slovenia": "SI", "estonia": "EE", "latvia": "LV",
    "lithuania": "LT", "luxembourg": "LU", "malta": "MT", "cyprus": "CY", "serbia": "RS", "uae": "AE",
    "united arab emirates": "AE", "saudi arabia": "SA", "south africa": "ZA", "argentina": "AR", "chile": "CL",
}


def _country_code(text: str = ""):
    """'Czech Republic' / 'cz' / '' (the home country) -> 'CZ', or None when unknown."""
    low = re.sub(r"^(?:the|in)\s+", "", " ".join(str(text or "").lower().split()))
    if not low:
        return _default_country().upper()
    if low in _COUNTRIES:
        return _COUNTRIES[low]
    if low in _EXTRA_COUNTRY_NAMES:
        return _EXTRA_COUNTRY_NAMES[low]
    return low.upper() if re.fullmatch(r"[a-z]{2}", low) else None


def _host_of(text: str) -> str:
    """The host name inside 'https://example.com/page', 'example.com:8080' or 'is example.com up'."""
    low = re.sub(r"^[a-z][a-z0-9+.-]*://", "", str(text or "").lower().strip())
    found = re.search(r"(?:[a-z0-9-]+\.)+[a-z0-9-]+", low) or re.fullmatch(r"[a-z0-9-]+", re.split(r"[/:]", low)[0])
    host = found.group(0).strip(".") if found else ""
    return host if 0 < len(host) <= 253 else ""


def _neg(x: float) -> str:
    """A signed number the way it is spoken: 'minus 3'."""
    return f"minus {_short(-x)}" if x < 0 else _short(x)


def _ohms_text(value: float) -> str:
    text = _eng(value, "ohms")
    return text.replace("ohms", "ohm", 1) if text.startswith("1 ") else text


_FRACTION_NAMES = {2: "half", 3: "third", 4: "quarter", 5: "fifth", 6: "sixth", 7: "seventh", 8: "eighth",
                   9: "ninth", 10: "tenth"}


def _say_fraction(fr: Fraction) -> str:
    """Fraction as it is spoken: 3 quarters, 1 and a half, 5 over 12."""
    sign = "minus " if fr < 0 else ""
    fr = abs(fr)
    whole, rest = divmod(fr.numerator, fr.denominator)
    if rest == 0:
        return f"{sign}{whole}"
    name = _FRACTION_NAMES.get(fr.denominator)
    if name is None:
        part = f"{rest} over {fr.denominator}"
    elif rest == 1:
        part = f"{'an' if name[0] in 'aeiou' else 'a'} {name}"
    else:
        part = f"{rest} {name}s"
    return f"{sign}{whole} and {part}" if whole else f"{sign}{part}"


def _parse_fraction(text: str):
    """'3/12', '1 1/2', '0.75', '2' -> Fraction, or None."""
    s = " ".join(re.sub(r"\band\b", " ", str(text or "").lower().replace(",", "")).split())
    try:
        m = re.fullmatch(r"(-?\d+)\s+(\d+)\s*/\s*(\d+)", s)
        if m:
            fr = Fraction(abs(int(m[1])) * int(m[3]) + int(m[2]), int(m[3]))
            return -fr if m[1].startswith("-") else fr
        if re.fullmatch(r"-?\d+\s*/\s*\d+", s):
            return Fraction(s.replace(" ", ""))
        if re.fullmatch(r"-?(?:\d+\.?\d*|\.\d+)", s):
            return Fraction(s)
    except (ZeroDivisionError, ValueError):
        return None
    return None


def _big_amount(text):
    """'5000', '50k', '1.5 million', '1,5 million' -> a float, or None."""
    s = re.sub(r"(?<=\d),(?=\d{1,2}(?!\d))", ".", str(text or "").lower())
    s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(k|thousand|m|million)?\b", s)
    if not m:
        return None
    return float(m.group(1)) * {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6}.get(m.group(2), 1)


def _on(label: str) -> str:
    return label if label in ("today", "yesterday") else f"on {label}"


def _when_label(d: date) -> str:
    days = (date.today() - d).days
    return "today" if days == 0 else "yesterday" if days == 1 else _fmt_date(d, False)


# ---- sky and calendar -------------------------------------------------------
_OUTFITS = ((-5, "a heavy winter coat, a hat, gloves and a scarf over warm layers"),
            (3, "a warm winter coat, a hat and gloves"),
            (10, "a warm jacket and long trousers"),
            (16, "a light jacket or a sweater"),
            (22, "a long sleeve shirt or a thin layer you can take off"),
            (27, "a t-shirt and light trousers or shorts"))


def what_to_wear(location: str = "", day: str = "today") -> str:
    """What to put on, from the day's forecast: layers, rain gear, wind, sun and ice."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 7,
                 "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                          "precipitation_probability_max,wind_speed_10m_max,uv_index_max"})
    daily = (data or {}).get("daily")
    if not daily:
        return "Sorry, I could not get the forecast"
    dates = daily["time"]
    index = _day_index(day, dates)
    if index == "week":
        return "Ask me about one day at a time, like today, tomorrow or Friday"
    if index is None or index >= len(dates):
        return "I can only look seven days ahead"
    hi, lo = daily["temperature_2m_max"][index], daily["temperature_2m_min"][index]
    if hi is None or lo is None:
        return "Sorry, I could not get the temperatures"
    code = daily["weather_code"][index]
    rain = daily["precipitation_probability_max"][index] or 0
    wind = daily["wind_speed_10m_max"][index] or 0
    uv = (daily.get("uv_index_max") or [None] * 7)[index] or 0
    feel = hi * 0.6 + lo * 0.4
    outfit = next((text for limit, text in _OUTFITS if feel < limit), "light, breathable clothes and a hat")
    extras = []
    if code in _SNOW_CODES:
        extras.append("waterproof boots")
    elif code in _WET_CODES or rain >= 50:
        extras.append("a rain jacket or an umbrella")
    elif rain >= 30:
        extras.append("an umbrella just in case")
    if wind >= 35 and feel < 22:
        extras.append("a windproof layer")
    if uv >= 6 and code not in _WET_CODES:
        extras.append("sunglasses and sunscreen")
    if lo <= 0:
        extras.append("shoes with a good grip, there may be ice")
    when = date.fromisoformat(dates[index])
    label = "Today" if index == 0 else "Tomorrow" if index == 1 else WEEKDAYS[when.weekday()]
    text = (f"{label} in {place.get('name') or 'your area'} it will be {_WMO.get(code, 'mixed weather')}, "
            f"between {round(lo)} and {round(hi)} degrees, so wear {outfit}")
    return text + (f". Also bring {_and_join(extras)}" if extras else "")


def _sunday_on_or_after(year: int, month: int, day: int) -> date:
    d = date(year, month, day)
    return d + timedelta(days=(6 - d.weekday()) % 7)


def _last_sunday(year: int, month: int) -> date:
    d = date(year, month, calendar.monthrange(year, month)[1])
    return d - timedelta(days=(d.weekday() + 1) % 7)


_DST_RULES = {   # kind -> (changes of a year as (date, 'forward' | 'back'), clock text forward, clock text back)
    "eu": (lambda y: [(_last_sunday(y, 3), "forward"), (_last_sunday(y, 10), "back")], "2 AM to 3 AM", "3 AM to 2 AM"),
    "us": (lambda y: [(_sunday_on_or_after(y, 3, 8), "forward"), (_sunday_on_or_after(y, 11, 1), "back")],
           "2 AM to 3 AM", "2 AM to 1 AM"),
    "au": (lambda y: [(_sunday_on_or_after(y, 4, 1), "back"), (_sunday_on_or_after(y, 10, 1), "forward")],
           "2 AM to 3 AM", "3 AM to 2 AM"),
    "nz": (lambda y: [(_sunday_on_or_after(y, 4, 1), "back"), (_last_sunday(y, 9), "forward")],
           "2 AM to 3 AM", "3 AM to 2 AM"),
}
_DST_EU = {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU",
           "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE", "GB", "NO", "CH", "LI", "MC", "SM", "VA", "AD", "AL",
           "BA", "ME", "MK", "RS", "UA"}
_DST_NONE = {"JP", "CN", "IN", "RU", "TR", "IS", "KR", "SG", "TH", "ID", "VN", "PK", "AE", "SA", "BR", "MX", "ZA"}


def clock_change(country: str = "") -> str:
    """When the clocks next change for daylight saving time, and what it does to a night's sleep."""
    code = _country_code(country)
    if not code:
        return f"I do not know the country {country}"
    label = " ".join(str(country or "").split()).title() or "your country"
    if len(label) <= 3 and label.isalpha():
        label = label.upper()
    kind = ("eu" if code in _DST_EU else "us" if code in ("US", "CA") else "au" if code == "AU"
            else "nz" if code == "NZ" else None)
    if kind is None:
        if code in _DST_NONE:
            return f"{label} does not change its clocks"
        return f"I do not know the clock rules for {label}"
    rule, text_forward, text_back = _DST_RULES[kind]
    today = date.today()
    changes = sorted(rule(today.year) + rule(today.year + 1))
    when, direction = next((d, k) for d, k in changes if d >= today)
    days = (when - today).days
    away = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
    caveat = {"us": ", in most places", "au": ", in the states that use daylight saving"}.get(kind, "")
    if direction == "forward":
        return (f"In {label} the clocks go forward one hour on {_fmt_date(when)}, {away}{caveat}. "
                f"At night the clock jumps from {text_forward}, so you lose an hour of sleep")
    return (f"In {label} the clocks go back one hour on {_fmt_date(when)}, {away}{caveat}. "
            f"At night the clock goes from {text_back}, so you gain an hour of sleep")


def long_weekends(country: str = "", year: str = "") -> str:
    """The next long weekends (three or more days off) of a country, and whether a bridge day is needed."""
    code = _country_code(country)
    if not code:
        return f"I do not know the country {country}"
    today = date.today()
    wanted = _first_float(year)
    years = [int(wanted)] if wanted and 2000 <= wanted <= 2100 else [today.year, today.year + 1]
    found, answered = [], False
    for y in years:
        data = _get(f"https://date.nager.at/api/v3/LongWeekend/{y}/{code}")
        answered = answered or data is not None
        for item in data or []:
            try:
                start, end = date.fromisoformat(item["startDate"]), date.fromisoformat(item["endDate"])
            except (KeyError, TypeError, ValueError):
                continue
            if end >= today:
                found.append((start, end, item.get("dayCount") or (end - start).days + 1, bool(item.get("needBridgeDay"))))
        if len(found) >= 3 and not wanted:
            break
    if not found:
        return "I found no upcoming long weekends" if answered else "Sorry, I could not get the long weekends"
    found.sort()
    parts = [f"{_fmt_date(s)} to {_fmt_date(e)}, {n} days" + (", with one bridge day" if bridge else "")
             for s, e, n, bridge in found[:3]]
    return "The next long weekends are " + "; ".join(parts)


def time_until(clock: str = "") -> str:
    """How long it is until a clock time, like 6 PM (the next time the clock shows it)."""
    parsed = parse_clock(clock) or parse_clock("at " + str(clock or ""))
    if parsed is None:
        return "Tell me a time, like 6 PM"
    hour, minute, ambiguous = parsed
    now = time.time()
    due = next_occurrence(hour, minute, ambiguous, now, 1 if "tomorrow" in str(clock).lower() else 0)
    if due is None:
        return "Sorry, I could not work that out"
    return f"{say_duration(due - now, exact=due - now < 600)} until {_clock_phrase(due, now)}"


# ---- network ----------------------------------------------------------------
def ip_lookup(address: str = "") -> str:
    """Where an IP address or a website is (country, city) and who runs the network. Empty means your own."""
    raw = str(address or "").strip().lower()
    target, host = "", ""
    if raw:
        found = (re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", raw)
                 or re.search(r"\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}\b", raw))
        if found:
            target = found.group(0)
        else:
            host = _host_of(raw)
            if not host:
                return "Tell me an IP address or a website"
            try:
                target = socket.gethostbyname(host)
            except OSError:
                return f"I could not find a host called {host}"
    if target:
        try:
            ip = ipaddress.ip_address(target)
        except ValueError:
            return f"{target} is not a valid IP address"
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return f"{target} is a private address on a local network, so it has no location"
    data = _get(f"https://ipwho.is/{target}")
    if not data or not data.get("success"):
        return "Sorry, I could not look up that address"
    place = ", ".join(x for x in (data.get("city"), data.get("region"), data.get("country")) if x)
    owner = (data.get("connection") or {}).get("isp") or (data.get("connection") or {}).get("org")
    subject = f"{host} is at {data.get('ip')}, which" if host else (data.get("ip") if target else "Your public address")
    text = f"{subject} is in {place or 'an unknown place'}"
    return text + (f", on the network of {owner}" if owner else "")


def dns_lookup(host: str = "") -> str:
    """The IP addresses a website or host name points to."""
    name = _host_of(host)
    if not name:
        return "Tell me which website or host to look up"
    try:
        infos = socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return f"I could not find a host called {name}"
    except OSError:
        return "Sorry, the name lookup failed"
    v4, v6 = [], []
    for family, _kind, _proto, _canon, sockaddr in infos:
        bucket = v4 if family == socket.AF_INET else v6 if family == socket.AF_INET6 else None
        if bucket is not None and sockaddr[0] not in bucket:
            bucket.append(sockaddr[0])
    if not v4 and not v6:
        return f"I could not find an address for {name}"
    text = f"{name} points to {_and_join(v4[:4])}" if v4 else f"{name} only has IPv6 addresses"
    if v4 and len(v4) > 4:
        text += f" and {len(v4) - 4} more"
    if v6 and v4:
        text += f", and it has {len(v6)} IPv6 {'address' if len(v6) == 1 else 'addresses'} as well"
    elif v6:
        text += f", {len(v6)} of them"
    return text


def ssl_expiry(site: str = "") -> str:
    """Days until the HTTPS certificate of a website expires."""
    host = _host_of(site)
    if not host:
        return "Tell me which website to check"
    try:
        with socket.create_connection((host, 443), timeout=6) as sock:
            with ssl.create_default_context().wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
    except ssl.SSLCertVerificationError as exc:
        return f"The certificate of {host} is not valid: {exc.verify_message}"
    except socket.gaierror:
        return f"I could not find a host called {host}"
    except (OSError, ssl.SSLError):
        return f"I could not open a secure connection to {host}"
    try:
        expires = ssl.cert_time_to_seconds(cert["notAfter"])
    except (KeyError, ValueError, TypeError):
        return f"I could not read the certificate of {host}"
    days = int((expires - time.time()) // 86400)
    when = _fmt_date(datetime.fromtimestamp(expires, timezone.utc).date())
    issuer = next((v for rdn in cert.get("issuer", ()) for k, v in rdn if k == "organizationName"), "")
    by = f", issued by {issuer}" if issuer else ""
    if days < 0:
        return f"The certificate of {host} expired {-days} days ago, on {when}{by}"
    soon = ". That is soon, time to renew it" if days < 14 else ""
    return f"The certificate of {host} is valid for {days} more days, until {when}{by}{soon}"


def next_launch(count: str = "1") -> str:
    """The next rocket launches (Launch Library 2): who, what, from where and when."""
    n = max(1, min(3, int(_first_float(count, 1.0))))
    results = ((_get("https://ll.thespacedevs.com/2.2.0/launch/upcoming/", {"limit": n}) or {}).get("results")) or []
    if not results:
        return "Sorry, I could not get the launch schedule"
    now, lines = datetime.now(timezone.utc), []
    for r in results[:n]:
        parts = [p.strip() for p in str(r.get("name") or "a launch").split("|")]
        rocket, mission = parts[0], parts[1] if len(parts) > 1 else ""
        provider = (r.get("launch_service_provider") or {}).get("name") or ""
        place = ((r.get("pad") or {}).get("location") or {}).get("name") or ""
        what = f"{mission} on a {rocket}" if mission else rocket
        line = f"{provider} launches {what}" if provider else f"{what} launches"
        if place:
            line += f" from {place}"
        try:
            local = datetime.fromisoformat(str(r["net"]).replace("Z", "+00:00")).astimezone()
            precision = ((r.get("net_precision") or {}).get("name") or "").lower()
            delta = (local - now.astimezone()).total_seconds()
            if precision in ("month", "year", "quarter", "half", "subquarter", "subhalf"):
                line += f", around {MONTHS[local.month - 1]}"
            elif delta < 0:
                line += ", any moment now"
            else:
                away = f"{int(delta // 86400)} days" if delta >= 172800 else say_duration(delta)
                line += f", in {away}, on {_fmt_date(local.date())}"
                if precision in ("", "minute", "hour", "second"):
                    line += f" at {_clock(local.hour, local.minute)}"
        except (KeyError, ValueError, TypeError):
            pass
        if str((r.get("status") or {}).get("abbrev") or "").upper() in ("TBC", "TBD"):
            line += " (the date is not confirmed yet)"
        lines.append(line)
    return ". Then ".join(lines) if n > 1 else lines[0]


# ---- focus and weight tracking -----------------------------------------------
def pomodoro(work_minutes: str = "25", break_minutes: str = "5", rounds: str = "1") -> str:
    """Start focus rounds with breaks: spoken reminders say when to rest and when to start again."""
    work, rest = int(round(_first_float(work_minutes, 25.0))), int(round(_first_float(break_minutes, 5.0)))
    n = int(_first_float(rounds, 1.0))
    if not 1 <= work <= 120 or not 1 <= rest <= 60 or not 1 <= n <= 4:
        return "I can do focus rounds of 1 to 120 minutes, breaks of 1 to 60 minutes, and up to 4 rounds"
    now = stamp = time.time()
    for i in range(n):
        stamp += work * 60
        last = i == n - 1
        _add("reminder", int(stamp - now), due=stamp,
             message="end your focus session, well done" if last else f"take a {rest} minute break")
        if not last:
            stamp += rest * 60
            _add("reminder", int(stamp - now), due=stamp, message="get back to focus, the break is over")
    if n == 1:
        return f"Okay, focus for {work} minutes. I will tell you when it is over"
    return (f"Okay, {n} rounds of {work} minutes with {rest} minute breaks, {say_duration(stamp - now)} in all. "
            f"I will tell you when to rest and when to start again")


def _show_weight(kg: float, unit: str = "kg") -> str:
    return f"{_short(kg / 0.45359237)} pounds" if unit == "lb" else f"{_short(kg)} kilograms"


def _weight_log(data: dict) -> list:
    log = [e for e in data.get("weights", []) if isinstance(e, dict) and isinstance(e.get("kg"), (int, float))
           and isinstance(e.get("d"), str)]
    return sorted(log, key=lambda e: e["d"])


def _last_weight():
    with _DATA_LOCK:
        log = _weight_log(_data_load())
    return log[-1]["kg"] if log else None


def log_weight(weight: str = "", unit: str = "") -> str:
    """Write down today's weight (one weigh in per day) and say how it changed since the last one."""
    text = f"{weight} {unit}".strip()
    kg = _weight_kg(text)
    if kg is None or not 20 <= kg <= 400:
        return "Tell me your weight, like 80 kilos or 176 pounds"
    low = text.lower()
    chosen = "lb" if re.search(r"\b(lb|lbs|pound|pounds|stone|st)\b", low) else "kg" if re.search(r"\b(kg|kilo|kilos|kilograms?)\b", low) else None
    today = date.today()
    with _DATA_LOCK:
        data = _data_load()
        log = [e for e in _weight_log(data) if e["d"] != today.isoformat()]
        previous = log[-1] if log else None
        log.append({"d": today.isoformat(), "kg": round(kg, 2)})
        data["weights"] = log[-1000:]
        data["weight_unit"] = chosen or data.get("weight_unit") or "kg"
        _data_save(data)
        shown_unit = data["weight_unit"]
    text = f"Okay, I wrote down {_show_weight(kg, shown_unit)} for today"
    if previous:
        diff, when = kg - previous["kg"], _when_label(date.fromisoformat(previous["d"]))
        if abs(diff) < 0.05:
            text += f", the same as {when}"
        else:
            text += f", {'up' if diff > 0 else 'down'} {_show_weight(abs(diff), shown_unit)} since {when}"
    return text


def weight_trend(period: str = "month") -> str:
    """How the logged weight changed over the last week, month, three months, year or since the start."""
    with _DATA_LOCK:
        data = _data_load()
        log = _weight_log(data)
    if not log:
        return "You have not logged your weight yet. Tell me what you weigh and I will write it down"
    unit = data.get("weight_unit") or "kg"
    low = (period or "month").lower()
    days, label, label_in = ((7, "over the last week", "in the last week") if "week" in low
                             else (90, "over the last three months", "in the last three months") if re.search(r"3 months|three months|quarter", low)
                             else (365, "over the last year", "in the last year") if "year" in low
                             else (None, "since you started", "so far") if re.search(r"\ball\b|ever|start|begin", low)
                             else (30, "over the last month", "in the last month"))
    window = log if days is None else [e for e in log if e["d"] >= (date.today() - timedelta(days=days)).isoformat()]
    last = log[-1]
    if len(window) < 2:
        return (f"I have only one weigh in {label_in}, {_show_weight(last['kg'], unit)}, "
                f"{_on(_when_label(date.fromisoformat(last['d'])))}")
    first, last = window[0], window[-1]
    diff = last["kg"] - first["kg"]
    span = max(1, (date.fromisoformat(last["d"]) - date.fromisoformat(first["d"])).days)
    text = f"{label.capitalize()} you went from {_show_weight(first['kg'], unit)} to {_show_weight(last['kg'], unit)}"
    if abs(diff) < 0.05:
        return text + ", no change"
    text += f", {'up' if diff > 0 else 'down'} {_show_weight(abs(diff), unit)}"
    if span >= 10:
        text += f", about {_show_weight(abs(diff) / span * 7, unit)} a week"
    return text


# ---- words ------------------------------------------------------------------
_NATO = dict(zip("abcdefghijklmnopqrstuvwxyz",
                 "Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliett Kilo Lima Mike November Oscar Papa "
                 "Quebec Romeo Sierra Tango Uniform Victor Whiskey Xray Yankee Zulu".split()))


_NATO_DIGITS = {str(i): w for i, w in enumerate(_NW_ONES[:10])}


def nato_alphabet(text: str = "") -> str:
    """Spell a word or name with the phonetic alphabet (Alpha, Bravo, Charlie), handy on the phone."""
    raw = str(text or "").strip()
    if not raw:
        return "Tell me which word or name to spell"
    if len(raw) > 30:
        return "That is too long to spell out, keep it under 30 characters"
    words = []
    for word in raw.split():
        coded = [_NATO[c] if c in _NATO else _NATO_DIGITS[c] for c in word.lower() if c in _NATO or c in _NATO_DIGITS]
        if coded:
            words.append(", ".join(coded))
    if not words:
        return "I could not find any letters to spell"
    return f"{raw} is " + "; then ".join(words)


def anagram_check(word_a: str = "", word_b: str = "") -> str:
    """Are two words or phrases anagrams of each other? With only one, is it a palindrome?"""
    clean = lambda s: re.sub(r"[^a-z0-9]", "", str(s or "").lower())
    a, b = clean(word_a), clean(word_b)
    if not a:
        return "Tell me a word or a phrase"
    if not b:
        if len(a) < 2:
            return "That is too short to say"
        if a == a[::-1]:
            return f"Yes, {str(word_a).strip()} reads the same backwards"
        return f"No, backwards {str(word_a).strip()} reads {' '.join(w[::-1] for w in reversed(str(word_a).split()))}"
    if a == b:
        return "Those are the same letters in the same order, so not really an anagram"
    if sorted(a) == sorted(b):
        return f"Yes, {str(word_a).strip()} and {str(word_b).strip()} are anagrams"
    first, second = collections.Counter(a) - collections.Counter(b), collections.Counter(b) - collections.Counter(a)
    hints = []
    if first:
        hints.append("the first has extra " + _and_join(sorted(first.elements())))
    if second:
        hints.append("the second has extra " + _and_join(sorted(second.elements())))
    return "No, they are not anagrams: " + " and ".join(hints)


# ---- kitchen, fitness ----------------------------------------------------------
_UNIT_ABBREVIATIONS = {"g", "kg", "ml", "l", "dl", "cl", "tsp", "tbsp", "oz", "lb", "lbs", "pt", "qt"}


def _scaled_amount(x: float) -> str:
    """A scaled recipe amount, spoken: 3, 1 and a half, 3 quarters, 0.15."""
    if x >= 10:
        return _num(round(x))
    fr = Fraction(x).limit_denominator(8)
    if fr and abs(float(fr) - x) / x < 0.04:
        return _say_fraction(fr)
    return _short(x)


def _agree(word: str, amount: float) -> str:
    """Singular up to one, plural above: 'cups', 'egg'."""
    if not word or word in _UNIT_ABBREVIATIONS or not word.isalpha():
        return word
    if amount > 1.0001:
        return word if word.endswith("s") else word + "s"
    return word[:-1] if word.endswith("s") and not word.endswith("ss") and len(word) > 3 else word


def recipe_scaler(ingredients: str = "", from_servings: str = "", to_servings: str = "") -> str:
    """Scale the amounts of a recipe from one number of servings to another."""
    before, after = _first_float(from_servings), _first_float(to_servings)
    if not before or not after or not (0 < before <= 200 and 0 < after <= 200):
        return "Tell me how many servings the recipe is for and how many you want"
    items = [p.strip() for p in re.split(r",|;|\band\b(?=\s+\d)", str(ingredients or "")) if p.strip()]
    if not items:
        return "Tell me the ingredients with amounts, like 2 cups flour and 3 eggs"
    factor, out = after / before, []
    for item in items[:12]:
        parsed = _qty(item)
        if not parsed or parsed[0] <= 0:
            out.append(item)        # 'salt to taste' stays as it is
            continue
        value, rest = parsed
        scaled = value * factor
        words = rest.split()
        if words:
            words[0] = _agree(words[0], scaled)
        out.append(" ".join([_scaled_amount(scaled)] + words))
    return f"For {_short(after)} servings instead of {_short(before)}: " + "; ".join(out)


def one_rep_max(weight: str = "", reps: str = "") -> str:
    """Estimated one rep max from a lift (Epley and Brzycki averaged) and the weights for common rep ranges."""
    w, r = _first_float(weight), _first_float(reps)
    if w is None or r is None or w <= 0 or not 1 <= r <= 30:
        return "Tell me the weight you lifted and how many reps, like 80 kilos for 5 reps"
    unit = "pounds" if re.search(r"\b(lb|lbs|pound|pounds)\b", str(weight).lower()) else "kilograms"
    if r == 1:
        estimate = w
    else:
        estimate = (w * (1 + r / 30) + w * 36 / (37 - r)) / 2
    text = (f"Your estimated one rep max is about {_short(estimate)} {unit}. For working sets: "
            f"90 percent is {_short(estimate * 0.9)} for about 3 reps, 80 percent is {_short(estimate * 0.8)} "
            f"for about 8, and 70 percent is {_short(estimate * 0.7)} for about 12")
    return text + (". With more than 12 reps this is only a rough guess" if r > 12 else "")


_MET = {"brisk walking": 4.3, "power walking": 4.8, "walking": 3.5, "walk": 3.5, "jogging": 7.0, "running": 9.8,
        "run": 9.8, "sprint": 12.0, "cycling": 7.5, "biking": 7.5, "bike": 7.5, "swimming": 6.0, "swim": 6.0,
        "hiking": 6.0, "hike": 6.0, "yoga": 2.5, "pilates": 3.0, "weightlifting": 3.5, "weights": 3.5,
        "strength": 3.5, "dancing": 5.0, "dance": 5.0, "rowing": 7.0, "stairs": 8.8, "football": 7.0,
        "soccer": 7.0, "basketball": 6.5, "tennis": 7.3, "table tennis": 4.0, "jump rope": 11.0,
        "skipping": 11.0, "cleaning": 3.3, "gardening": 3.8, "mowing": 5.5, "skiing": 7.0, "skating": 7.0,
        "elliptical": 5.0, "hiit": 8.0, "climbing": 8.0, "boxing": 7.8, "volleyball": 4.0, "badminton": 5.5,
        "golf": 4.8}


def calories_burned(activity: str = "", minutes: str = "", weight: str = "") -> str:
    """Rough calories burned by an activity (MET values). Uses the last logged weight when none is given."""
    low = " ".join(str(activity or "").lower().split())
    key = next((k for k in sorted(_MET, key=len, reverse=True) if re.search(rf"\b{re.escape(k)}", low)), None)
    if not key:
        return "I know walking, running, cycling, swimming, hiking, yoga, weights, dancing and many more sports"
    seconds = parse_duration(str(minutes or ""), bare_minutes=True)
    if not seconds or seconds <= 0:
        return "Tell me how long you did it, like 30 minutes"
    kg = _weight_kg(weight) if str(weight or "").strip() else _last_weight()
    if kg is None:
        return "Tell me your weight, or log it first by saying what you weigh"
    if not 20 <= kg <= 400:
        return "That weight does not look right to me"
    burned = _MET[key] * kg * seconds / 3600
    return f"About {_num(round(burned))} calories burned in {say_duration(seconds)} of {key}, at {_short(kg)} kilograms"


_RACES = ((5.0, "5 kilometers"), (10.0, "10 kilometers"), (21.0975, "a half marathon"), (42.195, "a marathon"))


def race_predictor(distance: str = "", time_text: str = "", target: str = "") -> str:
    """Predict race times for other distances from one result (Riegel formula)."""
    km, seconds = _distance_km(distance), _time_seconds(time_text)
    if not km or not seconds or km <= 0 or seconds <= 0:
        return "Tell me a recent race, like 5 kilometers in 25 minutes"
    if str(target or "").strip():
        goal = _distance_km(target)
        if not goal or goal <= 0:
            return "I did not understand the distance you want a prediction for"
        targets = [(goal, str(target).strip())]
    else:
        targets = [(d, name) for d, name in _RACES if abs(d - km) / km > 0.02]
    if not targets:
        return "That is already the distance you ran"
    parts = [f"{name} in {say_duration(seconds * (d / km) ** 1.06, exact=True)}" for d, name in targets]
    return "With similar training you could run " + "; ".join(parts)


# ---- maths -------------------------------------------------------------------
def percentage_change(old: str = "", new: str = "") -> str:
    """Percent change from an old value to a new one."""
    a, b = _first_float(old), _first_float(new)
    if a is None or b is None:
        return "Tell me the old value and the new value"
    if a == 0:
        return "I cannot work out a percent change from zero"
    change = (b - a) / abs(a) * 100
    if abs(change) < 0.005:
        return f"From {_neg(a)} to {_neg(b)} there is no change"
    return (f"From {_neg(a)} to {_neg(b)} is {'an increase' if change > 0 else 'a decrease'} of "
            f"{_short(abs(change))} percent, a difference of {_short(abs(b - a))}")


def _months_text(months: float) -> str:
    months = max(1, int(math.ceil(months - 1e-9)))
    years, rest = divmod(months, 12)
    parts = [f"{x} {u}{'' if x == 1 else 's'}" for x, u in ((years, "year"), (rest, "month")) if x]
    return _and_join(parts)


def savings_goal(goal: str = "", monthly_deposit: str = "", years: str = "", rate: str = "0",
                 current_savings: str = "0") -> str:
    """How much to save a month for a goal, how long a monthly saving takes, or whether a plan reaches it."""
    target = _big_amount(goal)
    if target is None or target <= 0:
        return "Tell me the amount you want to save up"
    deposit = _big_amount(monthly_deposit) if str(monthly_deposit or "").strip() else None
    span = _years(years) if str(years or "").strip() else None
    yearly = _first_float(rate, 0.0)
    have = (_big_amount(current_savings) if str(current_savings or "").strip() else 0.0) or 0.0
    m = yearly / 1200
    at_rate = f" at {_short(yearly)} percent interest" if yearly else ""
    if deposit is None and span:
        n = max(1, round(span * 12))
        growth = (1 + m) ** n
        need = (target - have) / n if m == 0 else (target - have * growth) / ((growth - 1) / m)
        if need <= 0:
            return "Your current savings already grow to that goal on their own"
        return f"To have {_cash(target)} in {_months_text(n)} you need to save about {_cash(need)} a month{at_rate}"
    if deposit and span is None:
        if have >= target:
            return "You already have that much"
        if m == 0:
            n = (target - have) / deposit
        else:
            n = math.log((target + deposit / m) / (have + deposit / m)) / math.log(1 + m)
        if n > 1200:
            return "At that pace it would take more than a hundred years"
        return f"Saving {_cash(deposit)} a month you reach {_cash(target)} in about {_months_text(n)}{at_rate}"
    if deposit and span:
        n = max(1, round(span * 12))
        growth = (1 + m) ** n
        final = have * growth + (deposit * n if m == 0 else deposit * (growth - 1) / m)
        verdict = "that reaches" if final >= target else f"that falls {_cash(target - final)} short of"
        return f"Saving {_cash(deposit)} a month for {_months_text(n)} gives about {_cash(final)}{at_rate}, {verdict} your goal"
    return "Tell me either how much you can save a month or how many years you have"


def fraction_tools(value: str = "") -> str:
    """Simplify a fraction, turn a decimal into a fraction, or add, subtract, multiply and divide fractions."""
    text = " ".join(str(value or "").lower().split())
    if not text:
        return "Tell me a fraction or a decimal, like 3/12 or 0.375"
    for pattern, symbol in ((r"\bplus\b", "+"), (r"\bminus\b", "-"), (r"\b(?:times|multiplied by)\b", "*"),
                            (r"\bdivided by\b", "/"), ("×", "*"), ("÷", "/")):
        text = re.sub(pattern, f" {symbol} ", text)
    parts = re.split(r"\s+([+\-*/])\s+", " ".join(text.split()))

    def decimal(fr: Fraction) -> str:
        return _num(round(float(fr), 4))

    if len(parts) == 1:
        fr = _parse_fraction(parts[0])
        if fr is None:
            return "Sorry, I could not read that fraction"
        if "/" in parts[0] and "." not in parts[0]:
            if fr.denominator == 1:
                return f"{parts[0]} is {fr.numerator}"
            if str(fr) == parts[0].replace(" ", ""):
                return f"{parts[0]} is already as simple as it gets, {decimal(fr)} as a decimal"
            return f"{parts[0]} simplifies to {_say_fraction(fr)}, which is {decimal(fr)} as a decimal"
        proper = f", or {fr.numerator} over {fr.denominator}" if abs(fr) > 1 and fr.denominator != 1 else ""
        return f"{parts[0]} is {_say_fraction(fr)} as a fraction{proper}"
    result = _parse_fraction(parts[0])
    words = {"+": "plus", "-": "minus", "*": "times", "/": "divided by"}
    try:
        for op, operand in zip(parts[1::2], parts[2::2]):
            other = _parse_fraction(operand)
            if result is None or other is None:
                return "Sorry, I could not read those fractions"
            result = (result + other if op == "+" else result - other if op == "-"
                      else result * other if op == "*" else result / other)
    except ZeroDivisionError:
        return "You cannot divide by zero"
    sentence = " ".join(words.get(p, p) for p in parts)
    text = f"{sentence} is {_say_fraction(result)}"
    return text + (f", which is {decimal(result)} as a decimal" if result.denominator != 1 else "")


def _factorize(n: int) -> dict:
    factors, d = {}, 2
    while d * d <= n:
        while n % d == 0:
            factors[d] = factors.get(d, 0) + 1
            n //= d
        d += 1 if d == 2 else 2
    if n > 1:
        factors[n] = factors.get(n, 0) + 1
    return factors


def number_theory(numbers: str = "", kind: str = "factors") -> str:
    """Prime check and prime factors of one number, or the greatest common divisor / least common multiple."""
    values = [int(abs(x)) for x in _floats(numbers) if x == int(x)]
    if not values:
        return "Tell me a whole number"
    low = str(kind or "").lower()
    if re.search(r"gcd|greatest|highest|common (?:divisor|factor)", low) or re.search(r"lcm|least|lowest|common multiple", low):
        if len(values) < 2:
            return "Give me at least two numbers"
        values = values[:8]
        if max(values) > 10 ** 18:
            return "Those numbers are too big for me"
        if re.search(r"lcm|least|lowest|multiple", low):
            return f"The least common multiple of {_and_join([str(v) for v in values])} is {_num(math.lcm(*values))}"
        return f"The greatest common divisor of {_and_join([str(v) for v in values])} is {_num(math.gcd(*values))}"
    n = values[0]
    if n < 2:
        return f"{n} is neither prime nor composite"
    if n > 10 ** 12:
        return "That number is too big for me to factor"
    factors = _factorize(n)
    if factors == {n: 1}:
        text = f"{_num(n)} is a prime number"
        if n < 10 ** 9:
            nxt = n + 1
            while _factorize(nxt) != {nxt: 1}:
                nxt += 1
            text += f". The next prime is {_num(nxt)}"
        return text
    spoken = " times ".join(" times ".join([str(p)] * e) for p, e in sorted(factors.items()))
    divisors = math.prod(e + 1 for e in factors.values())
    return f"{_num(n)} is not prime. Its prime factors are {spoken}, and it has {divisors} divisors"


def _quad_coeffs(text: str):
    """(a, b, c) from '2x^2 - 4x + 1 = 0', or None."""
    s = re.sub(r"\s+", "", str(text or "").lower().replace("²", "^2").replace("−", "-")).split("=")[0]
    coeffs = {2: 0.0, 1: 0.0, 0: 0.0}
    for m in re.finditer(r"([+-]?)(\d*\.?\d*)(x(?:\^(\d))?)?", s):
        if not m.group(0):
            continue
        power = 0 if not m.group(3) else int(m.group(4)) if m.group(4) else 1
        if power not in coeffs or (not m.group(2) and not m.group(3)):
            return None
        number = float(m.group(2)) if m.group(2) not in ("", ".") else 1.0
        coeffs[power] += -number if m.group(1) == "-" else number
    return coeffs[2], coeffs[1], coeffs[0]


def quadratic_solver(a: str = "", b: str = "", c: str = "") -> str:
    """Solve a x squared plus b x plus c equals zero. Also reads an equation like '2x^2 - 4x + 1'."""
    if "x" in str(a or "").lower() and not str(b or "").strip() and not str(c or "").strip():
        found = _quad_coeffs(a)
        if found is None:
            return "Sorry, I could not read that equation"
        qa, qb, qc = found
    else:
        qa = _first_float(a)
        if qa is None:
            return "Tell me the three numbers a, b and c of a x squared plus b x plus c"
        qb, qc = _first_float(b, 0.0), _first_float(c, 0.0)
    if qa == 0:
        if qb == 0:
            return "That is not an equation I can solve"
        return f"That is not quadratic, it is a straight line, x equals {_neg(-qc / qb)}"
    disc = qb * qb - 4 * qa * qc
    if disc > 0:
        r1, r2 = (-qb + math.sqrt(disc)) / (2 * qa), (-qb - math.sqrt(disc)) / (2 * qa)
        return f"There are two solutions, x equals {_neg(r1)} or x equals {_neg(r2)}. The discriminant is {_neg(disc)}"
    if disc == 0:
        return f"There is one solution, x equals {_neg(-qb / (2 * qa))}, a double root"
    real, imag = -qb / (2 * qa), math.sqrt(-disc) / (2 * abs(qa))
    return (f"There are no real solutions. The complex solutions are {_neg(real)} plus {_short(imag)} i "
            f"and {_neg(real)} minus {_short(imag)} i")


def _len_unit(text: str) -> str:
    m = re.search(r"\b(millimet\w*|mm|centimet\w*|cm|kilomet\w*|km|met(?:er|re)s?|m|inch(?:es)?|in|feet|foot|ft|yards?|yd|miles?|mi)\b",
                  str(text or "").lower())
    if not m:
        return ""
    word = m.group(1)
    for starts, name in (("milli", "millimeters"), ("mm", "millimeters"), ("centi", "centimeters"), ("cm", "centimeters"),
                         ("kilo", "kilometers"), ("km", "kilometers"), ("met", "meters"), ("m", "meters"),
                         ("inch", "inches"), ("in", "inches"), ("f", "feet"), ("y", "yards"), ("mi", "miles")):
        if word.startswith(starts):
            return name
    return ""


def shape_calculator(shape: str = "", dimensions: str = "") -> str:
    """Area, perimeter, volume and surface of a circle, square, rectangle, triangle, sphere, cube, box, cylinder or cone."""
    text = f"{shape} {dimensions}".lower()
    nums = [abs(x) for x in (_floats(dimensions) or _floats(shape))]
    unit = _len_unit(text)
    sq, cu, ln = (f"square {unit}", f"cubic {unit}", unit) if unit else ("square units", "cubic units", "units")
    kind = next((k for k in ("sphere", "cylinder", "cone", "cube", "cuboid", "box", "circle", "triangle", "square",
                             "rectangle") if k in text), None)
    if kind is None:
        return "I know circles, squares, rectangles, triangles, spheres, cubes, boxes, cylinders and cones"
    need = {"sphere": 1, "cube": 1, "circle": 1, "square": 1, "cylinder": 2, "cone": 2, "rectangle": 2,
            "triangle": 2, "box": 3, "cuboid": 3}[kind]
    if len(nums) < need or any(x == 0 for x in nums[:need]):
        return f"For a {kind} I need {need} measurement{'s' if need > 1 else ''}, and they must be above zero"
    pi = math.pi
    if kind == "circle":
        r = nums[0] / 2 if "diameter" in text else nums[0]
        return f"A circle with radius {_short(r)} has an area of {_short(pi * r * r)} {sq} and a circumference of {_short(2 * pi * r)} {ln}"
    if kind == "square":
        s = nums[0]
        return f"A square with side {_short(s)} has an area of {_short(s * s)} {sq}, a perimeter of {_short(4 * s)} {ln} and a diagonal of {_short(s * math.sqrt(2))} {ln}"
    if kind == "rectangle":
        w, h = nums[0], nums[1]
        return (f"A rectangle of {_short(w)} by {_short(h)} has an area of {_short(w * h)} {sq}, a perimeter of "
                f"{_short(2 * (w + h))} {ln} and a diagonal of {_short(math.hypot(w, h))} {ln}")
    if kind == "triangle":
        if len(nums) >= 3 and not re.search(r"\b(base|height)\b", text):
            x, y, z = nums[:3]
            if x + y <= z or x + z <= y or y + z <= x:
                return "Those three sides cannot make a triangle"
            p = (x + y + z) / 2
            return (f"A triangle with sides {_short(x)}, {_short(y)} and {_short(z)} has an area of "
                    f"{_short(math.sqrt(p * (p - x) * (p - y) * (p - z)))} {sq} and a perimeter of {_short(x + y + z)} {ln}")
        return f"A triangle with base {_short(nums[0])} and height {_short(nums[1])} has an area of {_short(nums[0] * nums[1] / 2)} {sq}"
    if kind == "sphere":
        r = nums[0] / 2 if "diameter" in text else nums[0]
        return f"A sphere with radius {_short(r)} has a volume of {_short(4 / 3 * pi * r ** 3)} {cu} and a surface of {_short(4 * pi * r * r)} {sq}"
    if kind == "cube":
        s = nums[0]
        return f"A cube with side {_short(s)} has a volume of {_short(s ** 3)} {cu} and a surface of {_short(6 * s * s)} {sq}"
    if kind in ("box", "cuboid"):
        x, y, z = nums[:3]
        return f"A box of {_short(x)} by {_short(y)} by {_short(z)} has a volume of {_short(x * y * z)} {cu} and a surface of {_short(2 * (x * y + y * z + x * z))} {sq}"
    r, h = nums[0], nums[1]
    if kind == "cylinder":
        return f"A cylinder with radius {_short(r)} and height {_short(h)} has a volume of {_short(pi * r * r * h)} {cu} and a surface of {_short(2 * pi * r * (r + h))} {sq}"
    slant = math.hypot(r, h)
    return f"A cone with radius {_short(r)} and height {_short(h)} has a volume of {_short(pi * r * r * h / 3)} {cu} and a surface of {_short(pi * r * (r + slant))} {sq}"


_holiday_cache = {}


def _holiday_dates(code: str, years) -> set:
    """Public holidays (nationwide ones) as ISO date strings; empty when they cannot be fetched."""
    out = set()
    for y in years:
        if (code, y) not in _holiday_cache:
            data = _get(f"https://date.nager.at/api/v3/PublicHolidays/{y}/{code}")
            _holiday_cache[(code, y)] = ({h["date"] for h in data if isinstance(h, dict) and h.get("date")
                                          and (h.get("global", True) or not h.get("counties"))} if isinstance(data, list) else None)
        out |= _holiday_cache[(code, y)] or set()
    return out


def working_days(start: str = "today", until: str = "", days: str = "", country: str = "") -> str:
    """Count working days until a date, or find the date N working days from a start (weekends and public holidays skipped)."""
    first = _when_parse(start or "today")[0]
    if first is None:
        return "Sorry, I did not understand the start date"
    code = _country_code(country)
    if not code:
        return f"I do not know the country {country}"
    if str(until or "").strip():
        last = _when_parse(until)[0]
        if last is None:
            return "Sorry, I did not understand the end date"
        a, b = sorted((first, last))
        if (b - a).days > 3650:
            return "That is too far apart for me"
        holidays = _holiday_dates(code, range(a.year, b.year + 1))
        count, d = 0, a
        while d < b:
            d += timedelta(days=1)
            if d.weekday() < 5 and d.isoformat() not in holidays:
                count += 1
        note = "weekends and public holidays" if holidays else "weekends"
        return f"There are {count} working days from {_fmt_date(a, False)} until {_fmt_date(b, False)}, not counting {note}"
    n = _first_float(days)
    if n is None or n != int(n) or not 0 < abs(n) <= 2000:
        return "Tell me an end date, or how many working days to count"
    step, left = (1 if n > 0 else -1), int(abs(n))
    holidays = _holiday_dates(code, range(first.year - (step < 0), first.year + 6))
    d = first
    for _ in range(40000):
        if left == 0:
            break
        d += timedelta(days=step)
        if d.weekday() < 5 and d.isoformat() not in holidays:
            left -= 1
    return f"{int(abs(n))} working days {'after' if step > 0 else 'before'} {_fmt_date(first, False)} is {_fmt_date(d)}, {d.year}"


_FUEL_NAMES = {"l100": "liters per 100 kilometers", "kpl": "kilometers per liter",
               "mpg_us": "US miles per gallon", "mpg_uk": "British miles per gallon"}


def _fuel_kind(text: str):
    low = str(text or "").lower()
    if re.search(r"(?:l|liters?|litres?)\s*(?:/|per)\s*100|100\s*km", low):
        return "l100"
    if re.search(r"km\s*/\s*l|kilomet\w+ per (?:liter|litre)|kpl|km per l", low):
        return "kpl"
    if re.search(r"mpg|miles per gallon|mi\s*/\s*gal", low):
        return "mpg_uk" if re.search(r"\buk\b|imperial|british", low) else "mpg_us"
    return None


def fuel_economy(value: str = "", from_unit: str = "", to_unit: str = "") -> str:
    """Convert fuel economy between liters per 100 kilometers, kilometers per liter and miles per gallon."""
    amount = _first_float(value)
    src = _fuel_kind(from_unit) or _fuel_kind(value)
    if amount is None or amount <= 0 or not src:
        return "Tell me the number and its unit, like 6.5 liters per 100 kilometers or 35 mpg"
    dst = _fuel_kind(to_unit) or ("mpg_us" if src == "l100" else "l100")
    if dst == src:
        return f"That is already in {_FUEL_NAMES[src]}"
    per_100 = {"l100": amount, "kpl": 100 / amount, "mpg_us": 235.214583 / amount, "mpg_uk": 282.480936 / amount}[src]
    result = {"l100": per_100, "kpl": 100 / per_100, "mpg_us": 235.214583 / per_100, "mpg_uk": 282.480936 / per_100}[dst]
    return f"{_short(amount)} {_FUEL_NAMES[src]} is about {_short(result)} {_FUEL_NAMES[dst]}"


# ---- tech and DIY --------------------------------------------------------------
def subnet_calculator(network: str = "") -> str:
    """Network, mask, broadcast and usable hosts of 192.168.1.0/24, or the subnet that fits N hosts."""
    text = " ".join(str(network or "").lower().split())
    if not text:
        return "Tell me a network like 192.168.1.0/24, or how many hosts you need"
    hosts = re.fullmatch(r"(?:for\s+)?(\d+)\s*(?:hosts?|devices?|computers?|machines?|addresses)?", text)
    if hosts and "." not in text:
        n = int(hosts.group(1))
        if not 1 <= n <= 2 ** 24 - 2:
            return "I can size a network for 1 to about 16 million hosts"
        prefix = 32 - max(2, math.ceil(math.log2(n + 2)))
        net = ipaddress.ip_network(f"10.0.0.0/{prefix}")
        return (f"For {n} hosts you need a slash {prefix} network, mask {net.netmask}, "
                f"which gives {_num(net.num_addresses - 2)} usable addresses")
    text = re.sub(r"\s*(?:/|\bslash\b)\s*", "/", text)
    text = re.sub(r"\s+(?=\d+\.\d+\.\d+\.\d+$)", "/", text)
    if "/" not in text:
        return "Tell me the mask too, like 192.168.1.10/24 or 192.168.1.10 255.255.255.0"
    try:
        iface = ipaddress.ip_interface(text)
    except ValueError:
        return "I could not read that network. Try 192.168.1.0/24"
    net = iface.network
    lead = f"The address {iface.ip} sits in the network {net}. " if iface.ip != net.network_address else ""
    if net.version == 6:
        return f"{lead}{net} has {_num(net.num_addresses)} addresses"
    if net.prefixlen == 32:
        return f"{net} is a single address"
    if net.prefixlen == 31:
        return f"{lead}{net} holds two addresses, {net[0]} and {net[1]}, used for point to point links"
    return (f"{lead}{net} has {_num(net.num_addresses - 2)} usable addresses. Network address {net.network_address}, "
            f"mask {net.netmask}, broadcast {net.broadcast_address}, hosts from {net[1]} to {net[-2]}")


_LED_VF = {"red": 2.0, "orange": 2.0, "yellow": 2.1, "green": 2.2, "blue": 3.2, "white": 3.2, "pink": 3.2,
           "purple": 3.2, "infrared": 1.3, "ir": 1.3}


_E12 = (1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2)


def _std_resistor(ohms: float) -> float:
    """The smallest standard (E12) resistor at or above a value."""
    if ohms <= 0:
        return 1.0
    exp = math.floor(math.log10(ohms))
    for k in (exp, exp + 1):
        for base in _E12:
            value = round(base * 10 ** k, 6)
            if value >= ohms - 1e-9:
                return value
    return ohms


def led_resistor(supply_voltage: str = "", led_voltage: str = "red", current: str = "20 mA") -> str:
    """The series resistor for an LED: the minimum value, the next standard one and its power."""
    vs = _si_value(supply_voltage)
    if vs is None or vs <= 0:
        return "Tell me the supply voltage, like 5 volts"
    word = next((k for k in _LED_VF if re.search(rf"\b{k}\b", str(led_voltage or "").lower())), None)
    vf = _LED_VF[word] if word else (_si_value(led_voltage) if str(led_voltage or "").strip() else 2.0)
    if vf is None or vf <= 0:
        return "Tell me the LED color or its forward voltage, like red or 2 volts"
    amps = _si_value(current or "20 mA")
    if amps is not None and not re.search(r"[a-zA-Zµ]", str(current)):
        amps /= 1000            # a bare number means milliamps
    if amps is None or amps <= 0:
        return "Tell me the LED current, like 20 milliamps"
    if vs <= vf:
        return f"The supply voltage must be higher than the LED voltage of {_short(vf)} volts"
    exact = (vs - vf) / amps
    std = _std_resistor(exact)
    real = (vs - vf) / std
    power = real * real * std
    size = "a quarter watt resistor is fine" if power <= 0.25 else "use a half watt resistor" if power <= 0.5 else "use a resistor rated above one watt" if power > 1 else "use a one watt resistor"
    return (f"You need at least {_ohms_text(exact)}. The next standard value is {_ohms_text(std)}, which gives "
            f"{_eng(real, 'amps')} and heats up with {_eng(power, 'watts')}, {size}")


_DIGIT_COLORS = ["black", "brown", "red", "orange", "yellow", "green", "blue", "violet", "grey", "white"]
_COLOR_DIGIT = {**{c: i for i, c in enumerate(_DIGIT_COLORS)}, "purple": 7, "gray": 8}
_COLOR_TOL = {"brown": 1, "red": 2, "green": 0.5, "blue": 0.25, "violet": 0.1, "purple": 0.1, "grey": 0.05,
              "gray": 0.05, "gold": 5, "silver": 10}


def resistor_code(bands: str = "") -> str:
    """Resistor color bands to a value, or a value to its color bands."""
    low = str(bands or "").lower()
    colors = re.findall(r"\b(?:black|brown|red|orange|yellow|green|blue|violet|purple|grey|gray|white|gold|silver)\b", low)
    if len(colors) >= 3:
        colors = colors[:5]
        digits = 3 if len(colors) == 5 else 2
        if len(colors) < digits + 1 or any(c not in _COLOR_DIGIT for c in colors[:digits]):
            return "I could not read those bands. The first bands must be black, brown, red, orange, yellow, green, blue, violet, grey or white"
        mult = colors[digits]
        factor = 10 ** _COLOR_DIGIT[mult] if mult in _COLOR_DIGIT else 0.1 if mult == "gold" else 0.01
        value = int("".join(str(_COLOR_DIGIT[c]) for c in colors[:digits])) * factor
        tol = _COLOR_TOL.get(colors[digits + 1], None) if len(colors) > digits + 1 else 20
        if tol is None:
            return "I did not understand the tolerance band"
        return f"{', '.join(colors)} is {_ohms_text(value)}, plus or minus {_num(tol)} percent"
    found = re.search(r"\d+(?:\.\d+)?\s*[a-zµ]*", low)
    value = _si_value(found.group(0)) if found else None
    if value is None or value <= 0:
        return "Tell me the color bands, like brown black red gold, or a value like 4.7 kilo ohms"
    exp = math.floor(math.log10(value)) - 1
    digits = round(value / 10 ** exp)
    if digits >= 100:
        digits, exp = digits // 10, exp + 1
    if exp < -2 or exp > 9:
        return "That value is outside what the color code can show"
    mult = "gold" if exp == -1 else "silver" if exp == -2 else _DIGIT_COLORS[exp]
    approx = digits * 10 ** exp
    note = f". The closest value the 4 bands can show is {_ohms_text(approx)}" if abs(approx - value) / value > 0.005 else ""
    return (f"{_ohms_text(value)} is {_DIGIT_COLORS[digits // 10]}, {_DIGIT_COLORS[digits % 10]}, {mult}, "
            f"then gold for 5 percent tolerance{note}")


def battery_life(capacity: str = "", draw: str = "", voltage: str = "3.7") -> str:
    """How long a battery lasts: capacity in mAh, Ah or Wh against a draw in mA, A or W."""
    cap = re.search(r"(\d+(?:\.\d+)?)\s*(mah|ah|wh|kwh)\b", str(capacity or "").lower())
    use = re.search(r"(\d+(?:\.\d+)?)\s*(ua|µa|ma|a|mw|w|kw)\b", str(draw or "").lower())
    if not cap:
        return "Tell me the battery capacity, like 2000 mAh or 10 Wh"
    if not use:
        return "Tell me how much the device draws, like 150 mA or 2 W"
    volts = _first_float(voltage, 3.7)
    value = float(cap.group(1)) * {"mah": 1.0, "ah": 1000.0, "wh": 1.0, "kwh": 1000.0}[cap.group(2)]
    energy_cap = cap.group(2) in ("wh", "kwh")           # Wh, else mAh
    amount = float(use.group(1)) * {"ua": 1e-3, "µa": 1e-3, "ma": 1.0, "a": 1000.0, "mw": 1e-3, "w": 1.0, "kw": 1000.0}[use.group(2)]
    power_draw = use.group(2) in ("mw", "w", "kw")        # W, else mA
    if amount <= 0 or not volts or volts <= 0:
        return "That draw does not look right"
    if energy_cap == power_draw:
        hours = value / amount
    elif energy_cap:                                        # Wh against a current in mA
        hours = value / (amount / 1000 * volts)
    else:                                                    # mAh against a power in W
        hours = value / (amount / volts * 1000)
    seconds = hours * 3600
    if seconds > 10 * 365 * 86400:
        return "That would last more than ten years, the battery would age before it runs out"
    return (f"In theory the battery lasts about {_spoken_duration(seconds)}. With 80 percent usable capacity, "
            f"which is more realistic, about {_spoken_duration(seconds * 0.8)}")


def unix_time(value: str = "") -> str:
    """Unix timestamp to a date, a date to a timestamp, or the current timestamp."""
    raw = str(value or "").strip()
    if raw.lower() in ("", "now", "current", "right now"):
        return f"The current Unix time is {int(time.time())}"
    plain = raw.replace(",", "").replace(" ", "")
    if re.fullmatch(r"-?\d{1,14}(?:\.\d+)?", plain):
        stamp = float(plain)
        millis = abs(stamp) >= 1e11
        try:
            utc = datetime.fromtimestamp(stamp / 1000 if millis else stamp, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return "That timestamp is out of range"
        local = utc.astimezone()
        text = f"{plain} is {_fmt_date(utc.date())}, {utc.year}, {_clock(utc.hour, utc.minute)} UTC"
        if local.utcoffset() != timedelta(0):
            text += f", {_clock(local.hour, local.minute)} your time"
        return text + (", reading it as milliseconds" if millis else "")
    moment = None
    try:
        moment = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", raw))
    except ValueError:
        d, at = _when_parse(raw)
        if d is not None:
            moment = datetime(d.year, d.month, d.day, *(at or (0, 0)))
    if moment is None:
        return "Tell me a Unix timestamp or a date, like 2027-01-01"
    naive = moment.tzinfo is None
    moment = moment.replace(tzinfo=timezone.utc) if naive else moment
    return f"{raw} is Unix time {int(moment.timestamp())}" + (", reading it as UTC" if naive else "")


_MORE_SPECS4 = [
    _tool("what_to_wear", "What to wear, from the day's forecast: layers, rain gear, wind, sun and ice. Use for 'what should I wear today', "
          "'do I need a jacket', 'what do I wear tomorrow in Berlin'.",
          {"location": _text("City, e.g. 'Prague'. Leave empty for the home city."),
           "day": _text("Which day, e.g. 'today'. Also 'tomorrow', 'Friday', 'in 3 days'.")}),
    _tool("clock_change", "When the clocks next change for daylight saving time. Use for 'when do the clocks change', "
          "'is it summer time soon', 'do we lose an hour of sleep'.",
          {"country": _text("Country, e.g. 'Germany'. Leave empty for the home country.")}),
    _tool("long_weekends", "The next long weekends of a country, and whether a bridge day is needed. Use for 'when is the next long "
          "weekend', 'plan a trip around the holidays', 'which days off are coming'.",
          {"country": _text("Country, e.g. 'Czech Republic'. Leave empty for the home country."),
           "year": _text("Optional year, e.g. '2027'. Leave empty for the coming ones.")}),
    _tool("time_until", "How long it is until a clock time today or tomorrow. Use for 'how long until 6 PM', 'how many hours until noon', "
          "'how long till my meeting at 3'.",
          {"clock": _text("The clock time, e.g. '6 PM'. Also 'noon', '18:30', 'tomorrow at 7'.")}, ["clock"]),
    _tool("ip_lookup", "Where an IP address or a website is hosted (country, city) and which company runs the network. Use for "
          "'where is 8.8.8.8', 'where is github.com hosted', 'what is my IP location'.",
          {"address": _text("IP address or website, e.g. '8.8.8.8'. Also 'github.com'. Leave empty for your own address.")}),
    _tool("dns_lookup", "The IP addresses a website or host name points to. Use for 'what IP is example.com', 'resolve my NAS name', "
          "'dns lookup for github.com'.",
          {"host": _text("Website or host, e.g. 'example.com'.")}, ["host"]),
    _tool("ssl_expiry", "Days until the HTTPS certificate of a website expires. Use for 'when does the certificate of example.com "
          "expire', 'is the ssl of my site still valid'.",
          {"site": _text("Website, e.g. 'example.com'.")}, ["site"]),
    _tool("next_launch", "The next rocket launches in the world: who, what, from where and when. Use for 'when is the next rocket launch', "
          "'is there a SpaceX launch soon', 'upcoming launches'.",
          {"count": _text("How many launches, e.g. '1'. Up to 3.")}),
    _tool("pomodoro", "Start focus rounds with breaks; Kate tells the user when to rest and when to start again. Use for 'start a "
          "pomodoro', 'focus for 25 minutes then a break', 'help me study for two rounds'. Cancel with cancel_timer.",
          {"work_minutes": _text("Minutes of focus, e.g. '25'."), "break_minutes": _text("Minutes of break, e.g. '5'."),
           "rounds": _text("How many rounds, e.g. '1'. Up to 4.")}),
    _tool("log_weight", "Write down the user's weight today, one weigh in per day. Use for 'I weigh 80 kilos', 'my weight today is 176 pounds', "
          "'log my weight'.",
          {"weight": _text("The weight, e.g. '80'. Also '176 pounds'."), "unit": _text("Optional unit, e.g. 'kilos'. Also 'pounds'.")},
          ["weight"]),
    _tool("weight_trend", "How the logged weight has changed. Use for 'how is my weight going', 'did I lose weight this month', "
          "'my weight trend'.",
          {"period": _text("'month' normally, e.g. 'month'. Also 'week', '3 months', 'year', 'all'.")}),
    _tool("nato_alphabet", "Spell a word or name with the phonetic alphabet (Alpha, Bravo, Charlie), for the phone. Use for 'spell my "
          "name with the phonetic alphabet', 'nato spelling of Novak'.",
          {"text": _text("The word or name, e.g. 'Novak'.")}, ["text"]),
    _tool("anagram_check", "Check whether two words or phrases are anagrams, or with one word whether it is a palindrome. Use for "
          "'is listen an anagram of silent', 'is racecar a palindrome'.",
          {"word_a": _text("First word or phrase, e.g. 'listen'."),
           "word_b": _text("Second word or phrase, e.g. 'silent'. Leave empty to test for a palindrome.")}, ["word_a"]),
    _tool("recipe_scaler", "Scale recipe amounts to another number of servings. Use for 'make this for 6 instead of 4', 'halve the "
          "recipe', 'scale 2 cups flour and 3 eggs from 4 servings to 6'.",
          {"ingredients": _text("The amounts, e.g. '2 cups flour, 3 eggs, 1 tsp salt'."),
           "from_servings": _text("Servings of the recipe, e.g. '4'."), "to_servings": _text("Servings wanted, e.g. '6'.")},
          ["ingredients", "from_servings", "to_servings"]),
    _tool("one_rep_max", "Estimate the one rep max of a lift and the working weights. Use for 'what is my one rep max', "
          "'I benched 80 for 5 reps, what is my max'.",
          {"weight": _text("Weight lifted, e.g. '80'. Also '176 pounds'."), "reps": _text("Reps done, e.g. '5'.")},
          ["weight", "reps"]),
    _tool("calories_burned", "Rough calories burned by an activity. Uses the last logged weight unless one is given. Use for "
          "'how many calories did a 30 minute run burn', 'calories for an hour of cycling'.",
          {"activity": _text("The activity, e.g. 'running'. Also 'walking', 'cycling', 'swimming', 'yoga'."),
           "minutes": _text("How long, e.g. '30 minutes'. Also '1 hour'."),
           "weight": _text("Optional weight, e.g. '80 kg'. Leave empty to use the logged weight.")},
          ["activity", "minutes"]),
    _tool("race_predictor", "Predict race times for other distances from one result. Use for 'if I run 5k in 25 minutes what is my "
          "marathon time', 'predict my half marathon'.",
          {"distance": _text("Distance of the result, e.g. '5 kilometers'. Also '10k', 'half marathon'."),
           "time_text": _text("Time of the result, e.g. '25 minutes'. Also '1:45:00'."),
           "target": _text("Optional distance to predict, e.g. 'marathon'. Leave empty for the usual ones.")},
          ["distance", "time_text"]),
    _tool("percentage_change", "Percent change from an old value to a new one. Use for 'how much did it go up from 80 to 100', "
          "'what percent is the increase from 1200 to 1500'.",
          {"old": _text("The old value, e.g. '80'."), "new": _text("The new value, e.g. '100'.")}, ["old", "new"]),
    _tool("savings_goal", "Saving plans: how much to save a month for a goal, how long a monthly saving takes, or whether a plan reaches the "
          "goal. Use for 'how much to save per month for 300000 in 5 years', 'how long to save 50000 at 2000 a month'.",
          {"goal": _text("The goal amount, e.g. '300000'. Also '50k'."),
           "monthly_deposit": _text("Saved each month, e.g. '2000'. Leave empty to find it."),
           "years": _text("Years available, e.g. '5'. Also '18 months'. Leave empty to find it."),
           "rate": _text("Yearly interest in percent, e.g. '3'. Leave empty for none."),
           "current_savings": _text("Already saved, e.g. '10000'. Leave empty for none.")}, ["goal"]),
    _tool("fraction_tools", "Simplify fractions, turn decimals into fractions, or add, subtract, multiply and divide fractions. Use for "
          "'simplify 18 over 24', 'what is 0.375 as a fraction', 'what is 1/2 plus 1/3'.",
          {"value": _text("The fraction, decimal or sum, e.g. '3/12'. Also '0.375', '1/2 + 1/3', '1 1/2 times 2/3'.")}, ["value"]),
    _tool("number_theory", "Prime check and prime factors of a number, or the greatest common divisor or least common multiple of numbers. "
          "Use for 'is 97 prime', 'prime factors of 360', 'gcd of 12 and 18', 'lcm of 4 and 6'.",
          {"numbers": _text("The number or numbers, e.g. '360'. Also '12 and 18'."),
           "kind": _text("'factors' normally, e.g. 'factors'. Also 'gcd' or 'lcm' for several numbers.")}, ["numbers"]),
    _tool("quadratic_solver", "Solve a quadratic equation a x squared plus b x plus c equals zero. Use for 'solve x squared minus 5x plus 6', "
          "'roots of 2x^2 - 4x + 1'.",
          {"a": _text("The a number, e.g. '1'. Or the whole equation like '2x^2 - 4x + 1'."),
           "b": _text("The b number, e.g. '-5'. Leave empty if a is the whole equation."),
           "c": _text("The c number, e.g. '6'. Leave empty if a is the whole equation.")}, ["a"]),
    _tool("shape_calculator", "Area, perimeter, volume and surface of a circle, square, rectangle, triangle, sphere, cube, box, cylinder or cone. "
          "Use for 'area of a circle with radius 5', 'volume of a box 2 by 3 by 4 meters', 'area of a triangle with sides 3 4 5'.",
          {"shape": _text("The shape, e.g. 'circle'. Also 'rectangle', 'triangle', 'sphere', 'cylinder', 'cone', 'box'."),
           "dimensions": _text("The measurements, e.g. '5 meters'. Also '2 by 3 by 4', 'radius 3 height 10', 'diameter 10'.")},
          ["shape", "dimensions"]),
    _tool("working_days", "Count working days until a date, or find the date some working days away (weekends and public holidays skipped). "
          "Use for 'how many working days until December 24', 'what date is 10 working days from now'.",
          {"start": _text("Starting date, e.g. 'today'. Also 'tomorrow', 'March 3'."),
           "until": _text("End date to count to, e.g. 'December 24'. Leave empty when counting forward by days."),
           "days": _text("Working days to add, e.g. '10'. Negative counts back. Leave empty when an end date is given."),
           "country": _text("Optional country for its holidays, e.g. 'Czech Republic'. Leave empty for the home country.")}),
    _tool("fuel_economy", "Convert fuel economy between liters per 100 kilometers, kilometers per liter and miles per gallon. Use for "
          "'6.5 liters per 100 km in mpg', 'what is 35 mpg in liters per 100'.",
          {"value": _text("The number, e.g. '6.5'."), "from_unit": _text("Its unit, e.g. 'l/100km'. Also 'mpg', 'uk mpg', 'km/l'."),
           "to_unit": _text("Target unit, e.g. 'mpg'. Leave empty for the usual counterpart.")}, ["value", "from_unit"]),
    _tool("subnet_calculator", "Network address, mask, broadcast and usable hosts of an IP network, or the subnet that fits a number of hosts. "
          "Use for 'subnet details for 192.168.1.0/24', 'what network fits 50 devices'.",
          {"network": _text("Network, e.g. '192.168.1.0/24'. Also '192.168.1.10 255.255.255.0' or '50 hosts'.")}, ["network"]),
    _tool("led_resistor", "The series resistor for an LED. Use for 'what resistor for a red LED on 5 volts', 'resistor for a blue LED on "
          "3.3 volts at 10 milliamps'.",
          {"supply_voltage": _text("Supply voltage, e.g. '5 V'. Also '3.3'."),
           "led_voltage": _text("LED color or forward voltage, e.g. 'red'. Also 'blue', '2.1 V'."),
           "current": _text("LED current, e.g. '20 mA'. Also '10'.")}, ["supply_voltage"]),
    _tool("resistor_code", "Resistor color bands to a value, or a value to its color bands. Use for 'what is brown black red gold', "
          "'color code for a 4.7 kilo ohm resistor'.",
          {"bands": _text("The colors, e.g. 'brown black red gold'. Or a value like '4.7k'.")}, ["bands"]),
    _tool("battery_life", "How long a battery lasts for a given draw. Use for 'how long will a 2000 mAh battery last at 150 mA', "
          "'battery life of 10 Wh at 2 watts'.",
          {"capacity": _text("Battery capacity, e.g. '2000 mAh'. Also '2 Ah', '10 Wh'."),
           "draw": _text("What the device draws, e.g. '150 mA'. Also '2 W', '10 uA'."),
           "voltage": _text("Battery voltage when units are mixed, e.g. '3.7'.")}, ["capacity", "draw"]),
    _tool("unix_time", "Convert a Unix timestamp to a date, a date to a timestamp, or give the current Unix time. Use for "
          "'what date is timestamp 1700000000', 'unix time for January 1 2027', 'what is the epoch now'.",
          {"value": _text("A timestamp, e.g. '1700000000'. Or a date like '2027-01-01'. Leave empty for now.")}),
]
_EXTRA_SPECS.extend(_MORE_SPECS4)


# =============================================================================
# MORE TOOLS: memory, PC, text and code, science, money, health, internet
# (speech-friendly functions; specs are in _MORE_SPECS5 below)
# =============================================================================
def _x_words(text) -> list:
    return [w for w in re.findall(r"\w+", (text or "").lower()) if len(w) > 2]


def _x_duration(seconds: float) -> str:
    seconds = float(seconds)
    if seconds < 1:
        return "less than a second"
    if seconds < 60:
        return f"{seconds:.1f} seconds" if seconds < 10 else f"{round(seconds)} seconds"
    parts = []
    for name, size in (("year", 31557600), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = int(seconds // size)
            seconds -= n * size
            parts.append(f"{_num(n)} {name}{'' if n == 1 else 's'}")
        if len(parts) == 2:
            break
    return _join(parts)


def _x_when_days(d: date) -> str:
    n = (d - date.today()).days
    label = d.strftime("%A, %B ") + str(d.day)
    if n == 0:
        return f"today, {label}"
    if n == 1:
        return f"tomorrow, {label}"
    if n > 1:
        return f"in {n} days, on {label}"
    return f"on {label}"


# ---- A. personal memory and tracking ---------------------------------------
def remember_fact(fact: str = "") -> str:
    fact = (fact or "").strip()
    if not fact:
        return "Tell me what to remember"
    with _DATA_LOCK:
        data = _data_load()
        facts = [f for f in data.get("facts", []) if isinstance(f, dict)]
        facts.append({"text": fact, "time": time.time()})
        data["facts"] = facts[-500:]
        _data_save(data)
    return "Okay, I will remember that"


def recall_fact(query: str = "") -> str:
    with _DATA_LOCK:
        facts = [f for f in _data_load().get("facts", []) if isinstance(f, dict) and f.get("text")]
    if not facts:
        return "You have not asked me to remember anything yet"
    words = _x_words(query)
    if not words:
        return "I remember: " + "; ".join(f["text"] for f in facts[-3:])
    scored = sorted(((sum(w in f["text"].lower() for w in words), i, f) for i, f in enumerate(facts)),
                    key=lambda t: (t[0], t[1]), reverse=True)
    hits = [f for score, _, f in scored if score > 0][:3]
    if not hits:
        return f"I do not remember anything about {query.strip()}"
    return "I remember: " + "; ".join(f["text"] for f in hits)


def save_contact(name: str = "", phone: str = "", email: str = "") -> str:
    name, phone, email = (name or "").strip(), (phone or "").strip(), (email or "").strip()
    if not name or not (phone or email):
        return "Tell me the name and a phone number or an email"
    with _DATA_LOCK:
        data = _data_load()
        contacts = data.get("contacts") if isinstance(data.get("contacts"), dict) else {}
        entry = contacts.get(name.lower(), {"name": name.title()})
        if phone:
            entry["phone"] = phone
        if email:
            entry["email"] = email
        contacts[name.lower()] = entry
        data["contacts"] = contacts
        _data_save(data)
    return f"Okay, I saved the contact {name.title()}"


def get_contact(name: str = "") -> str:
    name = (name or "").strip().lower()
    with _DATA_LOCK:
        contacts = _data_load().get("contacts")
    contacts = contacts if isinstance(contacts, dict) else {}
    if not contacts:
        return "You have no saved contacts"
    if not name:
        return "Tell me whose contact you want"
    found = contacts.get(name) or next((c for k, c in contacts.items() if name in k or k in name), None)
    if not found:
        return f"I have no contact named {name.title()}"
    bits = [f"phone {found['phone']}"] if found.get("phone") else []
    bits += [f"email {found['email']}"] if found.get("email") else []
    return f"{found.get('name', name.title())}: " + ", ".join(bits)


def log_mood(mood: str = "", note: str = "") -> str:
    value = _amount(mood)
    if value is None or not 1 <= value <= 10:
        return "Tell me your mood as a number from 1 to 10"
    today = date.today().isoformat()
    with _DATA_LOCK:
        data = _data_load()
        log = [e for e in data.get("moods", []) if isinstance(e, dict) and e.get("d") != today]
        log.append({"d": today, "m": value, "note": (note or "").strip()})
        data["moods"] = log[-1000:]
        _data_save(data)
    return f"Okay, I wrote down a mood of {_num(value)} out of 10 for today"


def mood_trend(period: str = "week") -> str:
    low = (period or "week").lower()
    days = 30 if "month" in low else 365 if "year" in low else 7
    label = "month" if days == 30 else "year" if days == 365 else "week"
    cutoff = date.today() - timedelta(days=days)
    with _DATA_LOCK:
        raw = [e for e in _data_load().get("moods", []) if isinstance(e, dict)]
    log = []
    for e in raw:
        try:
            d = date.fromisoformat(e["d"])
            if d > cutoff:
                log.append((d, float(e["m"])))
        except (KeyError, TypeError, ValueError):
            continue
    if not log:
        return f"I have no mood entries for the last {label}"
    avg = sum(m for _, m in log) / len(log)
    best, worst = max(log, key=lambda t: t[1]), min(log, key=lambda t: t[1])
    text = f"Your average mood over the last {label} was {_num(round(avg, 1))} out of 10 from {len(log)} entries"
    if len(log) > 1 and best[1] != worst[1]:
        text += f". Best was {best[0].strftime('%A')} with {_num(best[1])}, lowest was {worst[0].strftime('%A')} with {_num(worst[1])}"
    return text


def _x_balances(data: dict) -> dict:
    totals = {}
    for e in data.get("debts", []):
        if isinstance(e, dict) and e.get("who"):
            who = str(e["who"]).strip()
            totals.setdefault(who.lower(), [who.title(), 0.0])[1] += float(e.get("amt", 0))
    return totals


def _x_balance_text(display: str, balance: float) -> str:
    if abs(balance) < 0.005:
        return f"you and {display} are all settled"
    return f"{display} owes you {_spent(balance)}" if balance > 0 else f"you owe {display} {_spent(-balance)}"


def log_debt(who: str = "", amount: str = "", direction: str = "owes me") -> str:
    who, low = (who or "").strip(), (direction or "").lower()
    if not who:
        return "Tell me who it is about"
    settle = bool(re.search(r"\b(settle|settled|paid|pay|repaid|repay|returned|back|clear|cleared)\b", low))
    owe = bool(re.search(r"\bi\s+owe\b|\bi_owe\b|\bowe them\b|\bborrowed\b", low))
    value = _amount(amount)
    if value is not None and value <= 0:
        value = None
    with _DATA_LOCK:
        data = _data_load()
        debts = [e for e in data.get("debts", []) if isinstance(e, dict)]
        display, balance = _x_balances(data).get(who.lower(), [who.title(), 0.0])
        if settle:
            if abs(balance) < 0.005:
                return f"Nothing is open with {display}"
            pay = abs(balance) if value is None else min(value, abs(balance))
            entry = -math.copysign(pay, balance)
        else:
            if value is None:
                return "Tell me how much"
            entry = -value if owe else value
        debts.append({"who": display, "amt": entry, "d": date.today().isoformat()})
        data["debts"] = debts[-1000:]
        _data_save(data)
    return f"Okay. Now {_x_balance_text(display, balance + entry)}"


def debts_summary(who: str = "") -> str:
    with _DATA_LOCK:
        totals = _x_balances(_data_load())
    open_ = {k: v for k, v in totals.items() if abs(v[1]) >= 0.005}
    who = (who or "").strip().lower()
    if who:
        item = open_.get(who) or next((v for k, v in open_.items() if who in k), None)
        return _x_balance_text(item[0], item[1]).capitalize() if item else f"Nothing is open with {who.title()}"
    if not open_:
        return "Nobody owes anything right now"
    lines = [_x_balance_text(n, b) for n, b in sorted(open_.values(), key=lambda v: -abs(v[1]))[:5]]
    return _join(lines).capitalize()


def _x_monthly(price: float, cycle: str) -> float:
    low = (cycle or "monthly").lower()
    if "week" in low:
        return price * 52 / 12
    if "quarter" in low:
        return price / 3
    if "year" in low or "annual" in low:
        return price / 12
    return price


def add_subscription(name: str = "", price: str = "", cycle: str = "monthly") -> str:
    name = (name or "").strip()
    if not name:
        return "Tell me which subscription"
    with _DATA_LOCK:
        data = _data_load()
        subs = [s for s in data.get("subs", []) if isinstance(s, dict)]
        if re.search(r"\b(cancel|cancelled|remove|delete|stop)\b", (price or "").lower()):
            kept = [s for s in subs if s.get("name", "").lower() != name.lower()]
            data["subs"] = kept
            _data_save(data)
            return f"Okay, I removed {name.title()}" if len(kept) != len(subs) else f"I had no subscription called {name.title()}"
        value = _amount(price)
        if value is None or value < 0:
            return "Tell me what it costs"
        low = (cycle or "").lower()
        canon = "weekly" if "week" in low else "quarterly" if "quarter" in low else "yearly" if re.search(r"year|annual", low) else "monthly"
        subs = [s for s in subs if s.get("name", "").lower() != name.lower()]
        subs.append({"name": name.title(), "price": value, "cycle": canon})
        data["subs"] = subs
        _data_save(data)
    return f"Okay, {name.title()} for {_spent(value)} {canon} is saved"


def subscriptions_total() -> str:
    with _DATA_LOCK:
        subs = [s for s in _data_load().get("subs", []) if isinstance(s, dict) and "price" in s]
    if not subs:
        return "You have no subscriptions saved"
    costs = sorted(((_x_monthly(float(s["price"]), s.get("cycle", "")), s["name"]) for s in subs), reverse=True)
    monthly = sum(c for c, _ in costs)
    top = _join([f"{n} at {_spent(c)}" for c, n in costs[:3]])
    return (f"You have {len(subs)} subscription{'' if len(subs) == 1 else 's'} costing {_spent(monthly)} a month, "
            f"or {_spent(monthly * 12)} a year. The biggest {'is' if len(costs[:3]) == 1 else 'are'} {top}")


def _x_month_spent(data: dict, category: str = "") -> float:
    first, total = date.today().replace(day=1), 0.0
    for e in data.get("expenses", []):
        if not isinstance(e, dict):
            continue
        try:
            d = date.fromtimestamp(e["time"])
            if d >= first and (not category or e.get("category") == category):
                total += float(e.get("amount", 0))
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
    return total


def _x_budget_key(category: str) -> str:
    low = (category or "").strip().lower()
    return "total" if low in ("", "total", "all", "overall", "everything") else low


def set_budget(category: str = "", amount: str = "") -> str:
    value, key = _amount(amount), _x_budget_key(category)
    if value is None or value <= 0:
        return "Tell me the monthly amount for the budget"
    with _DATA_LOCK:
        data = _data_load()
        budgets = data.get("budgets") if isinstance(data.get("budgets"), dict) else {}
        budgets[key] = value
        data["budgets"] = budgets
        _data_save(data)
    return f"Okay, your monthly {'budget' if key == 'total' else key + ' budget'} is {_spent(value)}"


def budget_status(category: str = "") -> str:
    with _DATA_LOCK:
        data = _data_load()
    budgets = data.get("budgets") if isinstance(data.get("budgets"), dict) else {}
    if not budgets:
        return "You have not set a budget yet"
    key = _x_budget_key(category)
    keys = [key] if (category or "").strip() else list(budgets)[:4]
    lines = []
    for k in keys:
        if k not in budgets:
            spent = _x_month_spent(data, "" if k == "total" else k)
            lines.append(f"you have no {k} budget, and spent {_spent(spent)} this month")
            continue
        spent, limit = _x_month_spent(data, "" if k == "total" else k), float(budgets[k])
        name = "overall" if k == "total" else k
        left = limit - spent
        tail = f"{_spent(left)} left" if left >= 0 else f"over by {_spent(-left)}"
        lines.append(f"{name}: {_spent(spent)} of {_spent(limit)} spent, {tail}")
    return "This month, " + "; ".join(lines)


# ---- B. PC and system ------------------------------------------------------
_X_MEDIA = {"play": 0xB3, "pause": 0xB3, "toggle": 0xB3, "resume": 0xB3, "next": 0xB0, "skip": 0xB0,
            "previous": 0xB1, "back": 0xB1, "stop": 0xB2, "mute": 0xAD}
_X_PLAYERCTL = {0xB3: "play-pause", 0xB0: "next", 0xB1: "previous", 0xB2: "stop"}


def media_control(action: str = "") -> str:
    low = (action or "").lower()
    key = next((_X_MEDIA[w] for w in re.findall(r"[a-z]+", low) if w in _X_MEDIA), None)
    if key is None:
        return "Say play, pause, next, previous, stop or mute"
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.keybd_event(key, 0, 0, 0)
        ctypes.windll.user32.keybd_event(key, 0, 2, 0)
        return "Done"
    if shutil.which("playerctl") and key in _X_PLAYERCTL:
        import subprocess
        subprocess.run(["playerctl", _X_PLAYERCTL[key]], timeout=5, check=False)
        return "Done"
    return "I cannot control media on this computer"


_X_SITES = {"youtube": "https://www.youtube.com", "gmail": "https://mail.google.com", "google": "https://www.google.com",
            "github": "https://github.com", "maps": "https://maps.google.com", "wikipedia": "https://www.wikipedia.org",
            "news": "https://news.google.com", "calendar": "https://calendar.google.com",
            "drive": "https://drive.google.com", "spotify": "https://open.spotify.com"}


def open_website(site: str = "") -> str:
    name = (site or "").strip().lower()
    if not name:
        return "Tell me which website to open"
    sites = dict(_X_SITES)
    for pair in _env("OPEN_SITES").split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            sites[k.strip().lower()] = v.strip()
    url = sites.get(name) or sites.get(name.replace(" ", ""))
    if not url and _env("OPEN_ANY_SITE") == "1":
        candidate = name if "://" in name else "https://" + name.replace(" ", "")
        host = urlparse(candidate).hostname or ""
        if urlparse(candidate).scheme in ("http", "https") and "." in host:
            url = candidate
    if not url or urlparse(url).scheme not in ("http", "https"):
        return f"I am not allowed to open {site.strip()}. Add it to OPEN_SITES in the settings"
    try:
        opened = webbrowser.open(url)
    except webbrowser.Error:
        opened = False
    return f"Opening {name.title()}" if opened else "I could not open a browser on this computer"


def local_ip() -> str:
    ip = ""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = ""
    finally:
        sock.close()
    return f"The local address of this computer is {ip}" if ip else "I could not find the local address"


def top_processes(by: str = "memory", count: str = "3") -> str:
    try:
        import psutil
    except ImportError:
        return "I need the psutil package for that"
    n = int(min(5, max(1, _amount(count) or 3)))
    use_cpu = "cpu" in (by or "").lower() or "processor" in (by or "").lower()
    procs = []
    for p in psutil.process_iter(["name", "pid"]):
        try:
            if use_cpu:
                p.cpu_percent(None)
            procs.append(p)
        except psutil.Error:
            continue
    if use_cpu:
        time.sleep(0.6)
    totals = {}
    cores = psutil.cpu_count() or 1
    for p in procs:
        try:
            if not p.info["pid"]:
                continue
            value = p.cpu_percent(None) / cores if use_cpu else p.memory_percent()
            name = re.sub(r"\.exe$", "", p.info["name"] or "unknown", flags=re.I)
            totals[name] = totals.get(name, 0.0) + value
        except psutil.Error:
            continue
    top = sorted(((v, k) for k, v in totals.items() if k.lower() != "system idle process"), reverse=True)[:n]
    if not top:
        return "I could not read the process list"
    return f"Most {'processor' if use_cpu else 'memory'} use: " + _join([f"{k} at {_num(round(v, 1))} percent" for v, k in top])


def find_file(name: str = "", folder: str = "") -> str:
    tokens = [t for t in re.findall(r"\w+", (name or "").lower()) if t]
    if not tokens:
        return "Tell me which file to look for"
    home = Path.home()
    root = home
    wanted = (folder or "").strip().lower()
    if wanted:
        try:
            root = next((p for p in home.iterdir() if p.is_dir() and p.name.lower() == wanted), home)
        except OSError:
            root = home
    skip = {"node_modules", "appdata", "site-packages", "__pycache__", "venv", "library", ".git", "windows", "$recycle.bin"}
    deadline, found = time.time() + 6, []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d.lower() not in skip]
        for fn in filenames:
            low = fn.lower()
            if all(t in low for t in tokens):
                found.append((fn, Path(dirpath).name))
        if len(found) >= 5 or time.time() > deadline:
            break
    if not found:
        return f"I found no file matching {name.strip()}"
    shown = _join([f"{fn} in {parent}" for fn, parent in found[:3]])
    return f"I found {len(found)}{'+' if len(found) >= 5 else ''} file{'' if len(found) == 1 else 's'}: {shown}"


# ---- C. text and code utilities --------------------------------------------
def word_count(text: str = "") -> str:
    text = text or ""
    words = len(re.findall(r"[\w'’-]+", text))
    if not words:
        return "Give me some text to count"
    chars = len(text.strip())
    sentences = max(1, len(re.findall(r"[.!?]+(?:\s|$)", text.strip())))
    return (f"{_num(words)} words, {_num(chars)} characters and {sentences} sentence{'' if sentences == 1 else 's'}. "
            f"Reading it takes about {_x_duration(max(1, words / 200 * 60))}")


def _x_split_words(text: str) -> list:
    return re.findall(r"[A-Za-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or ""))


def change_case(text: str = "", style: str = "upper") -> str:
    text, low = text or "", (style or "upper").lower()
    parts = [w.lower() for w in _x_split_words(text)]
    if not text.strip():
        return "Give me some text to change"
    if "snake" in low:
        out, label = "_".join(parts), "snake case"
    elif "kebab" in low or "dash" in low:
        out, label = "-".join(parts), "kebab case"
    elif "constant" in low:
        out, label = "_".join(parts).upper(), "constant case"
    elif "pascal" in low or "upper camel" in low:
        out, label = "".join(w.capitalize() for w in parts), "Pascal case"
    elif "camel" in low:
        out, label = (parts[0] + "".join(w.capitalize() for w in parts[1:])) if parts else "", "camel case"
    elif "lower" in low:
        out, label = text.lower(), "lower case"
    elif "title" in low:
        out, label = text.title(), "title case"
    elif "sentence" in low:
        out, label = text.strip().capitalize(), "sentence case"
    else:
        out, label = text.upper(), "upper case"
    return f"In {label}: {out}"


def caesar_cipher(text: str = "", shift: str = "13", mode: str = "encode") -> str:
    if not (text or "").strip():
        return "Give me the text"
    amount = 13 if "rot" in (shift or "").lower() and not re.search(r"\d", shift) else int(_amount(shift) or 13)
    if re.search(r"decode|decrypt|undo", (mode or "").lower()):
        amount = -amount

    def move(ch):
        if ch.isascii() and ch.isalpha():
            base = ord("A") if ch.isupper() else ord("a")
            return chr((ord(ch) - base + amount) % 26 + base)
        return ch
    return "".join(move(c) for c in text)


def base64_tool(text: str = "", mode: str = "encode") -> str:
    if not (text or "").strip():
        return "Give me the text"
    if re.search(r"decode|decrypt", (mode or "").lower()):
        try:
            out = base64.b64decode(text.strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return "That is not valid Base64 text"
        return f"Decoded: {out[:300]}"
    return base64.b64encode(text.encode("utf-8")).decode("ascii")[:400]


def hash_text(text: str = "", algorithm: str = "sha256") -> str:
    if not text:
        return "Give me the text to hash"
    key = re.sub(r"[^a-z0-9]", "", (algorithm or "sha256").lower())
    key = key if key in ("md5", "sha1", "sha256", "sha512") else "sha256"
    digest = hashlib.new(key, text.encode("utf-8")).hexdigest()
    return f"The {key.upper()} hash begins {digest[:12]} and is {len(digest)} characters long. The full value is {digest}"


def uuid_generator(count: str = "1") -> str:
    n = int(min(3, max(1, _amount(count) or 1)))
    return "; ".join(str(uuid.uuid4()) for _ in range(n))


_X_COLORS = {"black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0), "green": (0, 128, 0), "lime": (0, 255, 0),
             "blue": (0, 0, 255), "yellow": (255, 255, 0), "cyan": (0, 255, 255), "magenta": (255, 0, 255),
             "orange": (255, 165, 0), "purple": (128, 0, 128), "pink": (255, 192, 203), "brown": (165, 42, 42),
             "gray": (128, 128, 128), "silver": (192, 192, 192), "navy": (0, 0, 128), "teal": (0, 128, 128),
             "maroon": (128, 0, 0), "olive": (128, 128, 0), "gold": (255, 215, 0), "turquoise": (64, 224, 208),
             "violet": (238, 130, 238), "indigo": (75, 0, 130), "salmon": (250, 128, 114), "coral": (255, 127, 80),
             "beige": (245, 245, 220), "crimson": (220, 20, 60), "khaki": (240, 230, 140), "lavender": (230, 230, 250)}


def color_converter(color: str = "") -> str:
    raw = (color or "").strip().lower()
    key = raw.replace(" ", "").replace("grey", "gray")
    rgb = _X_COLORS.get(key)
    if rgb is None:
        hexm = re.fullmatch(r"#?([0-9a-f]{3}|[0-9a-f]{6})", key)
        if hexm:
            h = hexm.group(1)
            h = "".join(c * 2 for c in h) if len(h) == 3 else h
            rgb = tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
        else:
            nums = _floats(raw)
            if raw.startswith("hsl") and len(nums) >= 3:
                r, g, b = colorsys.hls_to_rgb((nums[0] % 360) / 360, min(1, nums[2] / 100), min(1, nums[1] / 100))
                rgb = (round(r * 255), round(g * 255), round(b * 255))
            elif len(nums) >= 3 and all(0 <= n <= 255 for n in nums[:3]):
                rgb = tuple(int(n) for n in nums[:3])
    if rgb is None:
        return "Give me a color as a name, a hex code like ff8800, or three RGB numbers"
    h, l, s = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
    nearest = min(_X_COLORS, key=lambda n: sum((a - b) ** 2 for a, b in zip(_X_COLORS[n], rgb)))
    return (f"Hex #{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}, RGB {rgb[0]}, {rgb[1]}, {rgb[2]}, "
            f"HSL {round(h * 360)} degrees, {round(s * 100)} percent, {round(l * 100)} percent. Closest color name: {nearest}")


_X_HTTP = {100: "Continue, the server got the request headers", 101: "Switching protocols", 200: "OK, the request worked",
           201: "Created, a new resource was made", 202: "Accepted, but not finished yet", 204: "No content, it worked and there is nothing to return",
           206: "Partial content, a piece of the file was sent", 301: "Moved permanently to a new address",
           302: "Found, a temporary redirect", 303: "See other, look at a different address", 304: "Not modified, use your cached copy",
           307: "Temporary redirect that keeps the request method", 308: "Permanent redirect that keeps the request method",
           400: "Bad request, the server could not understand it", 401: "Unauthorized, you need to log in",
           403: "Forbidden, you are not allowed to see this", 404: "Not found, that page does not exist",
           405: "Method not allowed", 408: "Request timeout, the client was too slow", 409: "Conflict with the current state",
           410: "Gone, it was removed for good", 413: "Payload too large", 414: "The address was too long",
           415: "Unsupported media type", 418: "I am a teapot, an April Fools joke that stuck", 422: "Unprocessable content, the data was invalid",
           429: "Too many requests, slow down", 431: "Request headers too large", 451: "Unavailable for legal reasons",
           500: "Internal server error, something broke on the server", 501: "Not implemented", 502: "Bad gateway, a server upstream failed",
           503: "Service unavailable, the server is overloaded or down", 504: "Gateway timeout, an upstream server was too slow"}


def http_status_info(code: str = "") -> str:
    text = (code or "").strip().lower()
    number = next((int(n) for n in re.findall(r"\d{3}", text)), None)
    if number is None and text:
        number = next((c for c, d in _X_HTTP.items() if text in d.lower()), None)
    if number is None:
        return "Give me an HTTP status code like 404"
    meaning = _X_HTTP.get(number)
    if meaning:
        return f"{number}: {meaning}"
    family = {1: "an informational response", 2: "a success", 3: "a redirect", 4: "a client error", 5: "a server error"}.get(number // 100)
    return f"{number} is not a common code, but its group means {family}" if family else f"{number} is not an HTTP status code"


_X_PORTS = {20: ("FTP data", "file transfer"), 21: ("FTP", "file transfer control"), 22: ("SSH", "secure remote login"),
            23: ("Telnet", "unencrypted remote login"), 25: ("SMTP", "sending email between servers"), 53: ("DNS", "name lookups"),
            67: ("DHCP", "handing out network addresses"), 80: ("HTTP", "websites"), 110: ("POP3", "receiving email"),
            123: ("NTP", "time sync"), 143: ("IMAP", "reading email"), 161: ("SNMP", "network monitoring"),
            389: ("LDAP", "directory services"), 443: ("HTTPS", "secure websites"), 445: ("SMB", "Windows file sharing"),
            465: ("SMTPS", "secure email sending"), 587: ("SMTP submission", "sending email from a client"),
            636: ("LDAPS", "secure directory services"), 993: ("IMAPS", "secure email reading"), 995: ("POP3S", "secure email receiving"),
            1234: ("LM Studio", "its default local server"), 1433: ("SQL Server", "Microsoft database"), 1883: ("MQTT", "IoT messaging"),
            3000: ("dev servers", "often Node or React apps"), 3306: ("MySQL", "database"), 3389: ("RDP", "Windows remote desktop"),
            5000: ("Flask", "a common Python dev server"), 5432: ("PostgreSQL", "database"), 5900: ("VNC", "remote screen sharing"),
            6379: ("Redis", "in-memory database"), 8080: ("HTTP alternate", "proxies and dev servers"), 8123: ("Home Assistant", "its web interface"),
            8883: ("MQTT over TLS", "secure IoT messaging"), 9200: ("Elasticsearch", "search engine"), 27017: ("MongoDB", "database")}


def port_info(port: str = "") -> str:
    text = (port or "").strip().lower()
    number = next((int(n) for n in re.findall(r"\d+", text) if int(n) < 65536), None)
    if number is not None:
        name, what = _X_PORTS.get(number, (None, None))
        if name:
            return f"Port {number} is {name}, used for {what}"
        return f"Port {number} is not a well known port" + (", it is in the private range" if number >= 49152 else "")
    hits = [(p, n, w) for p, (n, w) in _X_PORTS.items() if text and text in n.lower()]
    if not hits:
        return "Give me a port number or a service name like SSH"
    return _join([f"{n} uses port {p}" for p, n, _ in hits[:3]])


_X_DOW = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_X_MONTHS = ["", "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]


def _x_cron_part(part: str, names=None) -> str:
    step = None
    if "/" in part:
        part, step = part.split("/", 1)

    def nm(v):
        return names[int(v)] if names and v.isdigit() and int(v) < len(names) else v
    if part in ("*", ""):
        base = ""
    elif "-" in part:
        a, b = part.split("-", 1)
        base = f"{nm(a)} to {nm(b)}"
    else:
        base = nm(part)
    if step:
        return f"every {step} from {base}" if base else f"every {step}"
    return base


def cron_explain(expression: str = "") -> str:
    expr = (expression or "").strip().strip("\"'`").lower()
    aliases = {"@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *", "@weekly": "0 0 * * 0",
               "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}
    expr = aliases.get(expr, expr)
    expr = re.sub(r"\b(sun|mon|tue|wed|thu|fri|sat)\w*", lambda m: str(["sun", "mon", "tue", "wed", "thu", "fri", "sat"].index(m.group(1))), expr)
    expr = re.sub(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*",
                  lambda m: str(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(m.group(1)) + 1), expr)
    parts = expr.split()
    if len(parts) != 5:
        return "A cron expression has five fields: minute, hour, day of month, month and day of week"
    minute, hour, dom, month, dow = parts
    num = r"\d+(?:,\d+)*"
    if re.fullmatch(num, minute) and re.fullmatch(num, hour):
        times = [f"{int(h):02d}:{int(m):02d}" for h in hour.split(",") for m in minute.split(",")]
        when = "at " + _join(times[:6])
    elif minute == "*" and hour == "*":
        when = "every minute"
    elif minute.startswith("*/") and hour == "*":
        when = f"every {minute[2:]} minutes"
    elif re.fullmatch(num, minute) and hour == "*":
        when = "at the start of every hour" if minute == "0" else f"at minute {minute} of every hour"
    else:
        mtext = "every minute" if minute == "*" else (f"every {minute[2:]} minutes" if minute.startswith("*/") else f"at minute {minute}")
        when = f"{mtext}, during hour {_x_cron_part(hour)}" if hour != "*" else mtext
    extra = []
    if dom != "*":
        extra.append("on day " + _join([_x_cron_part(p) for p in dom.split(",")]) + " of the month")
    if month != "*":
        extra.append("in " + _join([_x_cron_part(p, _X_MONTHS) for p in month.split(",")]))
    if dow != "*":
        extra.append("on " + _join([_x_cron_part(p, _X_DOW) for p in dow.split(",")]))
    return ", ".join([when.capitalize()] + extra) if extra else when.capitalize() + (" every day" if "every" not in when else "")


# ---- D. math and science ---------------------------------------------------
_X_ELEMENTS = ("H Hydrogen,He Helium,Li Lithium,Be Beryllium,B Boron,C Carbon,N Nitrogen,O Oxygen,F Fluorine,Ne Neon,"
               "Na Sodium,Mg Magnesium,Al Aluminium,Si Silicon,P Phosphorus,S Sulfur,Cl Chlorine,Ar Argon,K Potassium,"
               "Ca Calcium,Sc Scandium,Ti Titanium,V Vanadium,Cr Chromium,Mn Manganese,Fe Iron,Co Cobalt,Ni Nickel,"
               "Cu Copper,Zn Zinc,Ga Gallium,Ge Germanium,As Arsenic,Se Selenium,Br Bromine,Kr Krypton,Rb Rubidium,"
               "Sr Strontium,Y Yttrium,Zr Zirconium,Nb Niobium,Mo Molybdenum,Tc Technetium,Ru Ruthenium,Rh Rhodium,"
               "Pd Palladium,Ag Silver,Cd Cadmium,In Indium,Sn Tin,Sb Antimony,Te Tellurium,I Iodine,Xe Xenon,"
               "Cs Caesium,Ba Barium,La Lanthanum,Ce Cerium,Pr Praseodymium,Nd Neodymium,Pm Promethium,Sm Samarium,"
               "Eu Europium,Gd Gadolinium,Tb Terbium,Dy Dysprosium,Ho Holmium,Er Erbium,Tm Thulium,Yb Ytterbium,"
               "Lu Lutetium,Hf Hafnium,Ta Tantalum,W Tungsten,Re Rhenium,Os Osmium,Ir Iridium,Pt Platinum,Au Gold,"
               "Hg Mercury,Tl Thallium,Pb Lead,Bi Bismuth,Po Polonium,At Astatine,Rn Radon,Fr Francium,Ra Radium,"
               "Ac Actinium,Th Thorium,Pa Protactinium,U Uranium,Np Neptunium,Pu Plutonium,Am Americium,Cm Curium,"
               "Bk Berkelium,Cf Californium,Es Einsteinium,Fm Fermium,Md Mendelevium,No Nobelium,Lr Lawrencium,"
               "Rf Rutherfordium,Db Dubnium,Sg Seaborgium,Bh Bohrium,Hs Hassium,Mt Meitnerium,Ds Darmstadtium,"
               "Rg Roentgenium,Cn Copernicium,Nh Nihonium,Fl Flerovium,Mc Moscovium,Lv Livermorium,Ts Tennessine,"
               "Og Oganesson").split(",")
_X_MASSES = ("1.008 4.0026 6.94 9.0122 10.81 12.011 14.007 15.999 18.998 20.180 22.990 24.305 26.982 28.085 30.974 32.06 "
             "35.45 39.948 39.098 40.078 44.956 47.867 50.942 51.996 54.938 55.845 58.933 58.693 63.546 65.38 69.723 "
             "72.630 74.922 78.971 79.904 83.798 85.468 87.62 88.906 91.224 92.906 95.95 98 101.07 102.91 106.42 "
             "107.87 112.41 114.82 118.71 121.76 127.60 126.90 131.29 132.91 137.33 138.91 140.12 140.91 144.24 145 "
             "150.36 151.96 157.25 158.93 162.50 164.93 167.26 168.93 173.05 174.97 178.49 180.95 183.84 186.21 "
             "190.23 192.22 195.08 196.97 200.59 204.38 207.2 208.98 209 210 222 223 226 227 232.04 231.04 238.03 "
             "237 244 243 247 247 251 252 257 258 259 266 267 268 269 270 277 278 281 282 285 286 289 290 293 294 294").split()
_X_ALIASES = {"aluminum": "aluminium", "cesium": "caesium", "sulphur": "sulfur"}


def periodic_element(element: str = "") -> str:
    key = (element or "").strip().lower()
    key = _X_ALIASES.get(key, key)
    number = None
    if key.isdigit() and 1 <= int(key) <= 118:
        number = int(key)
    else:
        for i, entry in enumerate(_X_ELEMENTS, start=1):
            sym, name = entry.split(" ", 1)
            if key in (sym.lower(), name.lower()):
                number = i
                break
    if number is None:
        return "Give me an element name, a symbol like Fe, or an atomic number"
    sym, name = _X_ELEMENTS[number - 1].split(" ", 1)
    mass = _X_MASSES[number - 1]
    unstable = number in (43, 61) or 84 <= number <= 89 or number >= 93
    if number in (2, 10, 18, 36, 54, 86, 118):
        kind = "a noble gas"
    elif number in (3, 11, 19, 37, 55, 87):
        kind = "an alkali metal"
    elif number in (4, 12, 20, 38, 56, 88):
        kind = "an alkaline earth metal"
    elif number in (9, 17, 35, 53, 85, 117):
        kind = "a halogen"
    elif number in (5, 14, 32, 33, 51, 52):
        kind = "a metalloid"
    elif 57 <= number <= 71:
        kind = "a lanthanide"
    elif 89 <= number <= 103:
        kind = "an actinide"
    elif number in (1, 6, 7, 8, 15, 16, 34):
        kind = "a nonmetal"
    elif number in (13, 31, 49, 50, 81, 82, 83, 84, 113, 114, 115, 116):
        kind = "a post-transition metal"
    else:
        kind = "a transition metal"
    period = 1 if number <= 2 else 2 if number <= 10 else 3 if number <= 18 else 4 if number <= 36 else 5 if number <= 54 else 6 if number <= 86 else 7
    mass_text = f"its most stable isotope has mass number {mass}" if unstable else f"atomic mass {mass}"
    return f"{name}, symbol {sym}, atomic number {number}, {mass_text}. It is {kind} in period {period}"


_X_PLANETS = {  # distance from the Sun in million km, diameter km, gravity m/s2, day, year, moons
    "mercury": (57.9, 4879, 3.70, "59 Earth days to rotate once", "88 Earth days", "no moons"),
    "venus": (108.2, 12104, 8.87, "243 Earth days to rotate once, backwards", "225 Earth days", "no moons"),
    "earth": (149.6, 12742, 9.81, "24 hours", "365 days", "one moon"),
    "mars": (227.9, 6779, 3.71, "24.6 hours", "687 Earth days", "two moons"),
    "jupiter": (778.5, 139820, 24.79, "9.9 hours", "11.9 Earth years", "more than 90 moons"),
    "saturn": (1432, 116460, 10.44, "10.7 hours", "29.4 Earth years", "well over 100 moons"),
    "uranus": (2867, 50724, 8.87, "17.2 hours", "84 Earth years", "about 28 moons"),
    "neptune": (4515, 49244, 11.15, "16.1 hours", "165 Earth years", "about 16 moons"),
    "pluto": (5906, 2377, 0.62, "6.4 Earth days", "248 Earth years", "five moons"),
}


def planet_info(planet: str = "", weight: str = "") -> str:
    key = next((p for p in _X_PLANETS if p in (planet or "").lower()), None)
    if not key:
        return "Tell me a planet, from Mercury to Neptune, or Pluto"
    dist, diam, g, day, year, moons = _X_PLANETS[key]
    text = (f"{key.title()} is {_num(dist)} million kilometers from the Sun and {_num(diam)} kilometers wide. "
            f"A day takes {day}, a year takes {year}, and it has {moons}. Gravity is {g / 9.81:.2f} times Earth's")
    kg = _weight_kg(weight) if (weight or "").strip() else None
    if kg:
        there = kg * g / 9.81
        if re.search(r"\b(lb|lbs|pound|pounds)\b", weight.lower()):
            text += f". You would weigh {_num(round(there * 2.20462, 1))} pounds there"
        else:
            text += f". You would weigh {_num(round(there, 1))} kilograms there"
    return text


def triangle_solver(known: str = "") -> str:
    low = (known or "").lower()
    nums = _floats(low)
    if any(n <= 0 for n in nums):
        return "Triangle sides must be positive numbers"
    if len(nums) == 3:
        a, b, c = sorted(nums)
        if a + b <= c:
            return "Those three sides cannot make a triangle"
        s = (a + b + c) / 2
        area = math.sqrt(s * (s - a) * (s - b) * (s - c))
        angles = [math.degrees(math.acos(max(-1, min(1, v)))) for v in
                  ((b * b + c * c - a * a) / (2 * b * c), (a * a + c * c - b * b) / (2 * a * c), (a * a + b * b - c * c) / (2 * a * b))]
        kind = "equilateral" if a == c else "isosceles" if a == b or b == c else "scalene"
        if abs(a * a + b * b - c * c) < 1e-9 * c * c:
            kind += " and right-angled"
        return (f"It is a {kind} triangle with area {_num(round(area, 2))}, perimeter {_num(round(a + b + c, 2))} "
                f"and angles {', '.join(_num(round(x, 1)) for x in angles)} degrees")
    if len(nums) == 2:
        hyp = re.search(r"hypotenuse\D{0,12}(\d+(?:[.,]\d+)?)", low)
        if hyp:
            h = _first_float(hyp.group(1))
            leg = next((n for n in nums if n != h), nums[1] if nums[0] == h else nums[0])
            if leg >= h:
                return "The hypotenuse must be the longest side"
            other = math.sqrt(h * h - leg * leg)
            return (f"The other leg is {_num(round(other, 3))}, the area is {_num(round(leg * other / 2, 3))}, "
                    f"and the angles are {_num(round(math.degrees(math.atan2(leg, other)), 1))} and "
                    f"{_num(round(math.degrees(math.atan2(other, leg)), 1))} degrees")
        a, b = nums
        h = math.hypot(a, b)
        return (f"The hypotenuse is {_num(round(h, 3))} and the area is {_num(round(a * b / 2, 3))}. "
                f"The angles are {_num(round(math.degrees(math.atan2(a, b)), 1))} and {_num(round(math.degrees(math.atan2(b, a)), 1))} degrees")
    return "Give me two legs, a leg and the hypotenuse, or all three sides"


def combinatorics(n: str = "", r: str = "", kind: str = "combinations") -> str:
    nn, rr = _amount(n), _amount(r)
    if nn is None or nn < 0 or nn != int(nn) or nn > 1000:
        return "Give me a whole number n, up to 1000"
    nn = int(nn)
    low = (kind or "").lower()
    if "fact" in low or (rr is None and "perm" not in low and "comb" not in low and "choose" not in low):
        return f"{nn} factorial is {_num(math.factorial(nn))}"
    if rr is None or rr < 0 or rr != int(rr) or rr > nn:
        return "Give me a whole number r that is not larger than n"
    rr = int(rr)
    if "perm" in low:
        return f"There are {_num(math.perm(nn, rr))} ordered ways to pick {rr} from {nn}"
    return f"There are {_num(math.comb(nn, rr))} ways to choose {rr} from {nn}"


def sequence_calc(sequence: str = "fibonacci", first: str = "", step: str = "", n: str = "10") -> str:
    low = (sequence or "").lower()
    count = _amount(n)
    if count is None or count < 1 or count != int(count) or count > 5000:
        return "Tell me which term you want, from 1 to 5000"
    count = int(count)
    if "fib" in low:
        a, b, terms = 1, 1, []
        for i in range(count):
            terms.append(a)
            a, b = b, a + b
        ordinal = f"{count}th" if count not in (1, 2, 3) else {1: "first", 2: "second", 3: "third"}[count]
        text = f"The {ordinal} Fibonacci number is {_num(terms[-1])}"
        shown = terms[:10] if count <= 10 else terms[:8]
        return text + f". The sequence starts {', '.join(_num(t) for t in shown)}"
    a1, d = _amount(first), _amount(step)
    if a1 is None or d is None:
        return "Give me the first term and the step, or the ratio for a geometric sequence"
    try:
        if "geo" in low:
            term = a1 * d ** (count - 1)
            total = a1 * count if d == 1 else a1 * (d ** count - 1) / (d - 1)
            kind = "geometric"
        else:
            term = a1 + (count - 1) * d
            total = count * (2 * a1 + (count - 1) * d) / 2
            kind = "arithmetic"
    except OverflowError:
        return "That number is too large to calculate"
    return f"In this {kind} sequence, term {count} is {_num(term)} and the sum of the first {count} terms is {_num(total)}"


_X_LY = 9.4607304725808e12
_X_SPACE_KM = {"moon": 384400, "sun": 149597870.7, "mars": 225e6, "jupiter": 778e6, "saturn": 1.43e9, "uranus": 2.87e9,
               "neptune": 4.5e9, "pluto": 5.9e9, "voyager": 25.3e9, "proxima": 4.2465 * _X_LY, "alpha centauri": 4.37 * _X_LY,
               "andromeda": 2.537e6 * _X_LY, "space station": 420, "iss": 420, "geostationary": 35786}


def light_travel_time(destination: str = "", speed: str = "") -> str:
    low = (destination or "").lower()
    key = next((k for k in _X_SPACE_KM if k in low), None)
    if key:
        km = float(_X_SPACE_KM[key])
    else:
        value = _amount(low)
        if value is None:
            return "Tell me a place like the Moon, Mars or Proxima Centauri, or a distance"
        km = value * (1e6 if "million" in low else _X_LY if re.search(r"light.?year|\bly\b", low) else 1.609344 if re.search(r"\bmiles?\b", low) else 1)
    text = f"Light needs {_x_duration(km / 299792.458)} to travel {_num(round(km, 1))} kilometers"
    spd = speed or ""
    v = _amount(spd)
    kmh = 100.0 if v is None else v * (1.609344 if re.search(r"mph|mile", spd.lower()) else 3600 if re.search(r"km/s|per second", spd.lower()) else 3.6 if re.search(r"m/s", spd.lower()) else 1)
    who = "by car at 100 kilometers an hour" if v is None else f"at {_num(round(kmh))} kilometers an hour"
    return text + f". Going {who} would take {_x_duration(km / kmh * 3600)}"


# ---- E. money --------------------------------------------------------------
def rule_of_72(rate: str = "", years: str = "") -> str:
    r, y = _amount(rate), _amount(years)
    if r and r > 0:
        exact = math.log(2) / math.log(1 + r / 100)
        return f"At {_num(r)} percent a year, money doubles in about {_num(round(72 / r, 1))} years by the rule of 72, or {_num(round(exact, 1))} years exactly"
    if y and y > 0:
        return f"To double in {_num(y)} years you need about {_num(round(72 / y, 1))} percent a year, or {_num(round((2 ** (1 / y) - 1) * 100, 2))} percent exactly"
    return "Tell me an interest rate, or in how many years you want to double your money"


def profit_margin(cost: str = "", price: str = "", margin: str = "") -> str:
    c, p, m = _amount(cost), _amount(price), _amount(margin)
    if c is not None and c > 0 and m is not None and 0 <= m < 100 and p is None:
        sell = c / (1 - m / 100)
        return f"To get a {_num(m)} percent margin on a cost of {_num(c)}, sell for {_num(round(sell, 2))}. That is a {_num(round((sell / c - 1) * 100, 1))} percent markup"
    if c is None or p is None or c < 0 or p <= 0:
        return "Give me the cost and the selling price"
    profit = p - c
    markup = f"{_num(round(profit / c * 100, 1))} percent" if c > 0 else "not defined"
    return f"The profit is {_num(round(profit, 2))}, the margin is {_num(round(profit / p * 100, 1))} percent and the markup is {markup}"


def _x_loan_run(principal: float, rate: float, payment: float, extra: float):
    balance, months, interest = principal, 0, 0.0
    while balance > 0.005 and months < 1200:
        charge = balance * rate
        pay = min(balance + charge, payment + extra)
        if pay <= charge and extra == 0:
            return None
        balance += charge - pay
        interest += charge
        months += 1
    return months, interest


def loan_payoff(principal: str = "", rate: str = "", years: str = "", extra: str = "") -> str:
    p, apr, y, e = _amount(principal), _amount(rate), _amount(years), _amount(extra) or 0.0
    if not p or p <= 0 or apr is None or apr < 0 or not y or y <= 0:
        return "Give me the loan amount, the yearly rate and the number of years"
    r, n = apr / 1200, int(round(y * 12))
    payment = p / n if r == 0 else p * r / (1 - (1 + r) ** -n)
    base = _x_loan_run(p, r, payment, 0.0)
    text = f"The payment is {_spent(payment)} a month and the total interest is {_spent(base[1])}"
    if e > 0:
        fast = _x_loan_run(p, r, payment, e)
        saved = base[0] - fast[0]
        yrs, mos = divmod(fast[0], 12)
        length = _join([x for x in (f"{yrs} years" if yrs else "", f"{mos} months" if mos else "") if x])
        text += (f". Paying {_spent(e)} extra a month finishes it in {length}, {saved} months sooner, "
                 f"and saves {_spent(base[1] - fast[1])} in interest")
    return text


# ---- F. health and home ----------------------------------------------------
def _x_cm(text: str):
    low = (text or "").lower()
    if re.search(r"\b(ft|feet|foot)\b|'", low):
        m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:ft|feet|foot|')\s*(?:(\d+(?:[.,]\d+)?))?", low)
        if m:
            inches = float(m.group(1).replace(",", ".")) * 12 + (float(m.group(2).replace(",", ".")) if m.group(2) else 0)
            return inches * 2.54
    v = _amount(low)
    if v is None:
        return None
    if re.search(r"\b(in|inch|inches)\b|\"", low):
        return v * 2.54
    if re.search(r"\bm\b|meter|metre", low) and v < 3:
        return v * 100
    return v


def body_fat(gender: str = "", height: str = "", waist: str = "", neck: str = "", hip: str = "") -> str:
    low = (gender or "").lower()
    female = bool(re.search(r"\b(f|female|woman|women|girl)\b", low))
    male = bool(re.search(r"\b(m|male|man|men|boy)\b", low))
    if not (female or male):
        return "Tell me if the measurements are for a man or a woman"
    h, w, nk, hp = _x_cm(height), _x_cm(waist), _x_cm(neck), _x_cm(hip)
    if not (h and w and nk) or (female and not hp):
        return "I need height, waist and neck" + (", and hip for women" if female else "") + ", in centimeters or inches"
    try:
        if female:
            bf = 495 / (1.29579 - 0.35004 * math.log10(w + hp - nk) + 0.22100 * math.log10(h)) - 450
            bands = [(13, "essential fat"), (20, "athletic"), (24, "fit"), (31, "average")]
        else:
            bf = 495 / (1.0324 - 0.19077 * math.log10(w - nk) + 0.15456 * math.log10(h)) - 450
            bands = [(5, "essential fat"), (13, "athletic"), (17, "fit"), (24, "average")]
    except (ValueError, ZeroDivisionError):
        return "Those measurements do not look right, check waist and neck"
    if not 2 <= bf <= 60:
        return "Those measurements do not look right, check them again"
    label = next((name for limit, name in bands if bf < limit + 0.5), "above average")
    return f"Your body fat is roughly {_num(round(bf))} percent, in the {label} range. This is a rough tape measure estimate, not a medical result"


_X_MACROS = {"balanced": (45, 25, 30), "fat loss": (40, 35, 25), "muscle": (45, 30, 25), "low carb": (20, 35, 45), "keto": (5, 20, 75)}


def macro_split(calories: str = "", goal: str = "balanced") -> str:
    kcal = _amount(calories)
    if not kcal or not 800 <= kcal <= 6000:
        return "Tell me your daily calories, for example 2200"
    low = (goal or "").lower()
    key = "keto" if "keto" in low else "low carb" if "low" in low and "carb" in low else "muscle" if re.search(r"muscle|bulk|gain", low) else "fat loss" if re.search(r"loss|lose|cut|fat", low) else "balanced"
    carb, prot, fat = _X_MACROS[key]
    return (f"For {_num(kcal)} calories on a {key} split: {_num(round(kcal * carb / 100 / 4))} grams of carbs, "
            f"{_num(round(kcal * prot / 100 / 4))} grams of protein and {_num(round(kcal * fat / 100 / 9))} grams of fat. "
            f"That is {carb}, {prot} and {fat} percent of calories")


_X_BREATH = {
    "box": "Box breathing. Breathe in for four seconds, hold for four, breathe out for four, hold for four. Repeat it four times",
    "478": "Four seven eight breathing. Breathe in through your nose for four seconds, hold for seven, breathe out slowly through your mouth for eight. Repeat it four times",
    "calm": "Calm breathing. Breathe in through your nose for four seconds, then breathe out slowly for six. Repeat it for a minute",
    "belly": "Belly breathing. Put a hand on your stomach, breathe in slowly so the hand rises, and breathe out slowly. Repeat it ten times",
}


def breathing_exercise(style: str = "box") -> str:
    low = re.sub(r"[^a-z0-9]", "", (style or "box").lower())
    key = "478" if "478" in low else "calm" if "calm" in low or "relax" in low else "belly" if "belly" in low or "diaphragm" in low else "box"
    return _X_BREATH[key]


_X_COFFEE = {"espresso": (2, "espresso"), "pour": (16, "pour over"), "french": (15, "French press"), "press": (15, "French press"),
             "aero": (15, "AeroPress"), "moka": (10, "moka pot"), "cold": (8, "cold brew concentrate"), "drip": (16, "drip")}


def coffee_ratio(method: str = "pour over", amount: str = "") -> str:
    low = (method or "").lower()
    ratio, label = next((v for k, v in _X_COFFEE.items() if k in low), (16, "pour over"))
    text, v = (amount or "").lower(), _amount(amount)
    if v is not None and v > 0 and re.search(r"\bg\b|gram", text):
        coffee = v
        water = coffee * ratio
    else:
        water = 250.0 if v is None or v <= 0 else v * (250 if "cup" in text else 1000 if re.search(r"\bl\b|liter|litre", text) else 1)
        coffee = water / ratio
    return f"For {label} at one to {ratio}, use {_num(round(coffee, 1))} grams of coffee for {_num(round(water))} milliliters of water"


_X_GAS = [(0.25, 110, 225), (0.5, 120, 250), (1, 140, 275), (2, 150, 300), (3, 170, 325), (4, 180, 350), (5, 190, 375),
          (6, 200, 400), (7, 220, 425), (8, 230, 450), (9, 240, 475)]


def oven_temperature(temperature: str = "") -> str:
    low = (temperature or "").lower()
    if "gas" in low:
        mark = 0.5 if re.search(r"1/2|half", low) else 0.25 if re.search(r"1/4|quarter", low) else _amount(re.sub(r"gas|mark", "", low))
        entry = next((e for e in _X_GAS if mark is not None and abs(e[0] - mark) < 0.01), None)
        if not entry:
            return "Gas mark goes from one quarter to 9"
    else:
        v = _amount(low)
        if v is None:
            return "Give me an oven temperature like 180 C, 350 F or gas mark 4"
        fahrenheit = bool(re.search(r"\bf\b|fahrenheit|°f", low)) or (v >= 260 and not re.search(r"\bc\b|celsius|°c", low))
        c = (v - 32) * 5 / 9 if fahrenheit else v
        entry = min(_X_GAS, key=lambda e: abs(e[1] - c))
        if abs(entry[1] - c) > 25:
            return f"That is {_num(round(c))} degrees Celsius, outside the usual gas mark range"
        return f"{_num(round(c))} degrees Celsius is {_num(round(c * 9 / 5 + 32))} Fahrenheit, about gas mark {_num(entry[0])}, or {_num(round(c - 20))} Celsius in a fan oven"
    return f"Gas mark {_num(entry[0])} is {entry[1]} degrees Celsius or {entry[2]} Fahrenheit, about {entry[1] - 20} Celsius in a fan oven"


# ---- G. internet and fun (free public APIs) --------------------------------
def hacker_news(count: str = "3") -> str:
    n = int(min(5, max(1, _amount(count) or 3)))
    ids = _get("https://hacker-news.firebaseio.com/v0/topstories.json")
    if not isinstance(ids, list):
        return "I could not reach Hacker News"
    titles = []
    for item_id in ids[:n]:
        item = _get(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json")
        if isinstance(item, dict) and item.get("title"):
            titles.append(f"{len(titles) + 1}) {item['title']}")
    return "Top on Hacker News: " + ", ".join(titles) if titles else "I could not read the stories"


def xkcd(which: str = "latest") -> str:
    low = (which or "latest").strip().lower()
    latest = _get("https://xkcd.com/info.0.json")
    if not isinstance(latest, dict):
        return "I could not reach xkcd"
    comic = latest
    wanted = None
    if low.isdigit():
        wanted = int(low)
    elif "random" in low and latest.get("num"):
        wanted = random.randint(1, int(latest["num"]))
    if wanted and wanted != 404 and wanted != latest.get("num"):
        comic = _get(f"https://xkcd.com/{wanted}/info.0.json") or {}
    if not comic.get("title"):
        return "I could not find that comic"
    return f"xkcd number {comic.get('num')}, {comic['title']}. The caption says: {str(comic.get('alt', ''))[:300]}"


def people_in_space() -> str:
    data = _get("http://api.open-notify.org/astros.json")
    people = (data or {}).get("people") if isinstance(data, dict) else None
    if not people:
        return "I could not find out who is in space"
    crafts = {}
    for p in people:
        crafts.setdefault(p.get("craft", "space"), []).append(p.get("name", ""))
    parts = [f"{len(v)} on {k}: {_join(v)}" for k, v in crafts.items()]
    return f"There are {len(people)} people in space right now. " + "; ".join(parts)


def _x_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return bool(infos)


def read_rss(url: str = "", count: str = "3") -> str:
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    n = int(min(5, max(1, _amount(count) or 3)))
    response = None
    for _ in range(4):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or not _x_public_host(parsed.hostname):
            return "I can only read public feeds from the internet"
        try:
            response = _req("GET", url, headers=UA, timeout=10, allow_redirects=False)
        except requests.RequestException:
            return "I could not reach that feed"
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
            url = urljoin(url, response.headers["Location"])
            continue
        break
    if response is None or response.status_code != 200:
        return "I could not read that feed"
    try:
        root = ElementTree.fromstring(response.content[:2_000_000])
    except ElementTree.ParseError:
        return "That does not look like an RSS feed"
    atom = "{http://www.w3.org/2005/Atom}"
    entries = root.findall(".//item") or root.findall(f".//{atom}entry")
    titles = []
    for e in entries[:n]:
        t = e.find("title") if e.find("title") is not None else e.find(f"{atom}title")
        if t is not None and (t.text or "").strip():
            titles.append(f"{len(titles) + 1}) {t.text.strip()[:140]}")
    head = root.find(".//channel/title") if root.find(".//channel/title") is not None else root.find(f"{atom}title")
    source = (head.text or "").strip() if head is not None and head.text else urlparse(url).hostname
    return f"From {source}: " + ", ".join(titles) if titles else "That feed has no entries"


def tv_next_episode(show: str = "") -> str:
    show = (show or "").strip()
    if not show:
        return "Tell me which TV show"
    data = _get("https://api.tvmaze.com/singlesearch/shows", {"q": show, "embed[]": ["nextepisode", "previousepisode"]})
    if not isinstance(data, dict) or not data.get("name"):
        return f"I could not find a show called {show}"
    emb = data.get("_embedded") or {}
    nxt, prev = emb.get("nextepisode"), emb.get("previousepisode")
    name = data["name"]
    if nxt and nxt.get("airdate"):
        try:
            when = _x_when_days(date.fromisoformat(nxt["airdate"]))
        except ValueError:
            when = f"on {nxt['airdate']}"
        return f"The next {name} episode, season {nxt.get('season')} episode {nxt.get('number')}, {nxt.get('name', '')}, airs {when}"
    status = (data.get("status") or "").lower()
    ended = " It has ended" if status == "ended" else " No new episode is announced yet"
    last = f". The last one aired on {prev['airdate']}" if prev and prev.get("airdate") else ""
    return f"{name}:{ended}{last}"


def game_deals(game: str = "", count: str = "3") -> str:
    n = int(min(5, max(1, _amount(count) or 3)))
    params = {"onSale": 1, "pageSize": n, "sortBy": "Price" if (game or "").strip() else "Deal Rating"}
    if (game or "").strip():
        params["title"] = game.strip()
    deals = _get("https://www.cheapshark.com/api/1.0/deals", params)
    if not isinstance(deals, list) or not deals:
        return f"I found no deals for {game.strip()}" if (game or "").strip() else "I could not load game deals"
    lines = []
    for d in deals[:n]:
        try:
            lines.append(f"{d['title']} for {d['salePrice']} dollars, down from {d['normalPrice']}, {round(float(d['savings']))} percent off")
        except (KeyError, ValueError, TypeError):
            continue
    return "Game deals: " + "; ".join(lines) if lines else "I could not read the deals"


def dnd_spell(spell: str = "") -> str:
    name = (spell or "").strip().lower()
    if not name:
        return "Tell me which spell"
    index = re.sub(r"[^a-z0-9]+", "-", name).strip("-")
    data = _get(f"https://www.dnd5eapi.co/api/spells/{index}")
    if not isinstance(data, dict) or not data.get("name"):
        found = _get("https://www.dnd5eapi.co/api/spells", {"name": name})
        results = (found or {}).get("results") if isinstance(found, dict) else None
        if not results:
            return f"I could not find a spell called {spell.strip()}"
        data = _get(f"https://www.dnd5eapi.co/api/spells/{results[0]['index']}")
        if not isinstance(data, dict) or not data.get("name"):
            return "I could not load that spell"
    level = "a cantrip" if data.get("level") == 0 else f"a level {data.get('level')} spell"
    desc = " ".join((data.get("desc") or [""])[:1])
    if len(desc) > 260:
        desc = desc[:260].rsplit(" ", 1)[0] + "..."
    school = (data.get("school") or {}).get("name", "")
    return (f"{data['name']} is {level} of {school}. Casting time {data.get('casting_time', '?')}, range {data.get('range', '?')}, "
            f"duration {data.get('duration', '?')}. {desc}")


_X_COUNTRY_CODES = {"czech republic": "cz", "czechia": "cz", "germany": "de", "united states": "us", "usa": "us", "america": "us",
                    "united kingdom": "gb", "uk": "gb", "france": "fr", "spain": "es", "italy": "it", "poland": "pl",
                    "austria": "at", "slovakia": "sk", "netherlands": "nl", "canada": "ca", "australia": "au", "switzerland": "ch"}


def postal_code(code: str = "", country: str = "") -> str:
    zipcode = re.sub(r"\s+", "", (code or "").strip())
    if not zipcode:
        return "Tell me the postal code"
    raw = (country or "").strip().lower()
    cc = _X_COUNTRY_CODES.get(raw) or (raw if re.fullmatch(r"[a-z]{2}", raw) else "") or _default_country().lower()
    data = _get(f"https://api.zippopotam.us/{cc}/{quote(zipcode)}")
    places = (data or {}).get("places") if isinstance(data, dict) else None
    if not places:
        return f"I found no place for postal code {zipcode} in {cc.upper()}"
    place = places[0]
    where = place.get("place name", "")
    state = place.get("state", "")
    return f"{zipcode} in {cc.upper()} is {where}" + (f", {state}" if state and state != where else "")


def mac_vendor(mac: str = "") -> str:
    digits = re.sub(r"[^0-9a-fA-F]", "", mac or "")
    if len(digits) < 6:
        return "Give me a MAC address like 3C:5A:B4:12:34:56"
    oui = ":".join(digits[i:i + 2] for i in (0, 2, 4))
    try:
        response = _req("GET", f"https://api.macvendors.com/{oui}", headers=UA, timeout=10)
    except requests.RequestException:
        return "I could not reach the MAC address lookup"
    if response.status_code == 200 and response.text.strip():
        return f"That network card was made by {response.text.strip()[:100]}"
    if response.status_code == 429:
        return "Too many lookups, try again in a moment"
    return "I could not find the maker of that address"


# =============================================================================
# NEWEST TOOLS (50): weather and sky, internet, knowledge, food and health
# All of these use keyless services or plain Python. Results are written to be
# spoken: short, no emoji, no trailing period.
# =============================================================================
def _n_date(text, default=None):
    """A date the user meant, preferring the past when no year is given."""
    low = " ".join(str(text or "").lower().replace(",", " ").split())
    today = date.today()
    if not low:
        return default
    if low in ("today", "now"):
        return today
    if low == "yesterday":
        return today - timedelta(days=1)
    m = re.search(r"(\d+)\s+days?\s+ago", low)
    if m:
        return today - timedelta(days=int(m.group(1)))
    m = re.search(r"\b(\d+)\s+weeks?\s+ago", low)
    if m:
        return today - timedelta(weeks=int(m.group(1)))
    m = re.search(r"\blast\s+(\w+)", low)
    if m:
        names = [w.lower() for w in WEEKDAYS]
        if m.group(1)[:3] in names:
            gap = (today.weekday() - names.index(m.group(1)[:3])) % 7 or 7
            return today - timedelta(days=gap)
    parsed = _parse_date(low, today)
    if parsed and parsed > today and not re.search(r"\d{4}", low):
        try:
            parsed = parsed.replace(year=parsed.year - 1)
        except ValueError:
            pass
    return parsed


def _n_dims(text, default_unit="cm"):
    """Dimensions like '3 x 4 m' or '30 x 30 cm' in metres."""
    low = str(text or "").lower()
    values = _floats(low)
    if not values:
        return []
    if re.search(r"\bmm\b|millimet", low):
        factor = 0.001
    elif re.search(r"\bcm\b|centimet", low):
        factor = 0.01
    elif re.search(r"\b(ft|feet|foot)\b|'", low):
        factor = 0.3048
    elif re.search(r"\b(in|inch|inches)\b|\"", low):
        factor = 0.0254
    elif re.search(r"\bm\b|metre|meter", low):
        factor = 1.0
    else:
        factor = {"mm": 0.001, "cm": 0.01, "m": 1.0, "in": 0.0254, "ft": 0.3048}.get(default_unit, 0.01)
    return [v * factor for v in values]


def _n_place_name(place):
    return (place or {}).get("name") or "your area"


def _n_safe_url(text):
    url = str(text or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return ""
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return ""
    except ValueError:
        pass
    return url


def _n_aqi_label(value):
    for limit, label in ((20, "good"), (40, "fair"), (60, "moderate"), (80, "poor"), (100, "very poor")):
        if value < limit:
            return label
    return "extremely poor"


# ---- weather and sky --------------------------------------------------------
def weather_on_date(location: str = "", date_text: str = "") -> str:
    """The weather on a past date for a place."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    d = _n_date(date_text)
    if d is None:
        return "Tell me the date, like October 20 or yesterday"
    today = date.today()
    if d > today:
        return "I can only look up past weather, not the future"
    days_ago = (today - d).days
    daily_fields = "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,wind_speed_10m_max"
    if days_ago <= 7:
        data = _get("https://api.open-meteo.com/v1/forecast",
                    {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                     "forecast_days": 1, "past_days": max(1, days_ago), "daily": daily_fields})
    else:
        data = _get("https://archive-api.open-meteo.com/v1/archive",
                    {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                     "start_date": d.isoformat(), "end_date": d.isoformat(), "daily": daily_fields})
    daily = (data or {}).get("daily") or {}
    times = daily.get("time") or []
    if d.isoformat() not in times:
        return f"I could not find weather for {_fmt_date(d)} in {_n_place_name(place)}"
    i = times.index(d.isoformat())
    try:
        code = daily["weather_code"][i]
        hi, lo = round(daily["temperature_2m_max"][i]), round(daily["temperature_2m_min"][i])
        rain = daily.get("precipitation_sum", [0] * len(times))[i] or 0
        wind = daily.get("wind_speed_10m_max", [0] * len(times))[i] or 0
    except (KeyError, IndexError, TypeError, ValueError):
        return f"I could not read the weather for {_fmt_date(d)}"
    text = (f"In {_n_place_name(place)} on {_fmt_date(d)} it was {_WMO.get(code, 'mixed weather')}, "
            f"high {hi} and low {lo} degrees Celsius")
    if rain >= 0.2:
        text += f", with {_num(round(rain, 1))} millimeters of precipitation"
    if wind >= 30:
        text += f", and wind up to {round(wind)} kilometers per hour"
    return text


def air_quality_forecast(location: str = "", day: str = "today") -> str:
    """Air quality and pollen for today or tomorrow."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    target = date.today() + timedelta(days=1 if "tomorrow" in (day or "").lower() else 0)
    data = _get("https://air-quality-api.open-meteo.com/v1/air-quality",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 3,
                 "hourly": "european_aqi,pm2_5,pm10,birch_pollen,grass_pollen,ragweed_pollen"})
    hourly = (data or {}).get("hourly") or {}
    times = hourly.get("time") or []
    rows = [i for i, t in enumerate(times) if str(t).startswith(target.isoformat())]
    aqi_values = [hourly.get("european_aqi", [None] * len(times))[i] for i in rows
                  if hourly.get("european_aqi") and hourly["european_aqi"][i] is not None]
    if not aqi_values:
        return "Sorry, I could not get the air quality forecast"
    peak = max(aqi_values)
    text = f"{'tomorrow' if target != date.today() else 'today'} the air quality in {_n_place_name(place)} is {_n_aqi_label(peak)}, index {round(peak)}"
    pm_values = [hourly.get("pm2_5", [None] * len(times))[i] for i in rows
                 if hourly.get("pm2_5") and hourly["pm2_5"][i] is not None]
    if pm_values:
        text += f", fine dust around {round(sum(pm_values) / len(pm_values))} micrograms per cubic meter"
    pollen = []
    for key, label in (("birch_pollen", "birch"), ("grass_pollen", "grass"), ("ragweed_pollen", "ragweed")):
        values = [hourly.get(key, [None] * len(times))[i] for i in rows
                  if hourly.get(key) and hourly[key][i] is not None]
        if values and max(values) >= 1:
            pollen.append(f"{label} {round(max(values))}")
    if pollen:
        text += f". Pollen: {_join(pollen)}"
    return text


def _n_sun_altitude(latitude: float, longitude: float, when_utc: datetime) -> float:
    """Approximate solar altitude in degrees (NOAA equation of time)."""
    n = when_utc.timetuple().tm_yday
    hour = when_utc.hour + when_utc.minute / 60 + when_utc.second / 3600
    gamma = 2 * math.pi / 365.0 * (n - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
            - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
            - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    tst = hour * 60 + eqtime + 4 * longitude
    ha = math.radians(tst / 4 - 180)
    cos_z = (math.sin(math.radians(latitude)) * math.sin(decl)
             + math.cos(math.radians(latitude)) * math.cos(decl) * math.cos(ha))
    return math.degrees(math.asin(max(-1.0, min(1.0, cos_z))))


def _n_light_window(latitude, longitude, offset, start_local, end_local, low, high):
    """Local (start, end) intervals where the sun is between two altitudes."""
    step = timedelta(minutes=2)
    found, opened, t = [], None, start_local
    while t <= end_local:
        altitude = _n_sun_altitude(latitude, longitude, t - timedelta(seconds=offset))
        inside = low <= altitude <= high
        if inside and opened is None:
            opened = t
        elif not inside and opened is not None:
            found.append((opened, t - step))
            opened = None
        t += step
    if opened is not None:
        found.append((opened, end_local))
    return max(found, key=lambda pair: pair[1] - pair[0]) if found else None


def golden_hour(location: str = "", date_text: str = "today") -> str:
    """Morning and evening golden hour and blue hour for photography."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    d = _parse_date(date_text or "today", date.today())
    if d is None:
        return "Tell me a day, like today, tomorrow or Friday"
    if not (date.today() - timedelta(days=1) <= d <= date.today() + timedelta(days=7)):
        return "I can only do the next seven days"
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "start_date": d.isoformat(), "end_date": d.isoformat(), "daily": "sunrise,sunset"})
    try:
        rise = datetime.fromisoformat(data["daily"]["sunrise"][0])
        sset = datetime.fromisoformat(data["daily"]["sunset"][0])
        offset = data["utc_offset_seconds"]
    except (TypeError, KeyError, IndexError, ValueError):
        return "Sorry, I could not get the sun times"
    morning = _n_light_window(place["latitude"], place["longitude"], offset,
                              rise - timedelta(minutes=90), rise + timedelta(minutes=90), -4, 6)
    evening = _n_light_window(place["latitude"], place["longitude"], offset,
                              sset - timedelta(minutes=90), sset + timedelta(minutes=90), -4, 6)
    blue_m = _n_light_window(place["latitude"], place["longitude"], offset,
                             rise - timedelta(minutes=90), rise + timedelta(minutes=90), -6, -4)
    blue_e = _n_light_window(place["latitude"], place["longitude"], offset,
                             sset - timedelta(minutes=90), sset + timedelta(minutes=90), -6, -4)
    parts = []
    if morning:
        parts.append(f"morning {_clock(morning[0].hour, morning[0].minute)} to {_clock(morning[1].hour, morning[1].minute)}")
    if evening:
        parts.append(f"evening {_clock(evening[0].hour, evening[0].minute)} to {_clock(evening[1].hour, evening[1].minute)}")
    if blue_m:
        parts.append(f"blue hour before sunrise {_clock(blue_m[0].hour, blue_m[0].minute)} to {_clock(blue_m[1].hour, blue_m[1].minute)}")
    if blue_e:
        parts.append(f"blue hour after sunset {_clock(blue_e[0].hour, blue_e[0].minute)} to {_clock(blue_e[1].hour, blue_e[1].minute)}")
    if not parts:
        return f"The sun stays too low or too high for a golden hour in {_n_place_name(place)} that day"
    return f"Golden hour in {_n_place_name(place)} on {_fmt_date(d)}: " + "; ".join(parts)


def aurora_forecast(location: str = "") -> str:
    """Current Kp index and whether aurora could reach the user's latitude."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json")
    rows = [row for row in (data or []) if isinstance(row, dict) and row.get("Kp") is not None]
    if not rows:   # older shape: a list of [time_tag, Kp, ...]
        rows = [row for row in (data or []) if isinstance(row, list) and len(row) >= 2
                and re.match(r"\d{4}-\d{2}-\d{2}", str(row[0]))]
    if not rows:
        return "Sorry, I could not get the aurora forecast"
    try:
        latest = rows[-1]
        kp = float(latest["Kp"] if isinstance(latest, dict) else latest[1])
    except (TypeError, ValueError):
        return "Sorry, I could not read the aurora forecast"
    latitude = abs(float(place.get("latitude") or 0))
    needed = 9 if latitude < 40 else 8 if latitude < 45 else 7 if latitude < 50 else 6 if latitude < 55 else 5 if latitude < 60 else 3
    where = f"{_n_place_name(place)}, {round(latitude)} degrees north"
    if latitude < 0:
        where = f"{_n_place_name(place)}, {round(latitude)} degrees south"
    if kp >= needed:
        return (f"The Kp index is {_num(round(kp, 1))}. At {where}, aurora could be visible low on the "
                f"{'northern' if latitude >= 0 else 'southern'} horizon if the sky is clear and dark")
    return (f"The Kp index is {_num(round(kp, 1))}. At {where}, aurora would need about Kp {needed}, "
            f"so it is unlikely tonight")


# ---- a very small ephemeris for sky_tonight ---------------------------------
_N_ORB = {
    "mercury": (48.3313, 3.24587e-5, 7.0047, 5.00e-8, 29.1241, 1.01444e-5, 0.387098, 0.0,
                0.205635, 5.59e-10, 168.6562, 4.0923344368),
    "venus": (76.6799, 2.46590e-5, 3.3946, 2.75e-8, 54.8910, 1.38374e-5, 0.723330, 0.0,
              0.006773, -1.302e-9, 48.0052, 1.6021302244),
    "earth": (0.0, 0.0, 0.0, 0.0, 282.9404, 4.70935e-5, 1.0, 0.0,
              0.016709, -1.151e-9, 356.0470, 0.9856002585),
    "mars": (49.5574, 2.11081e-5, 1.8497, -1.78e-8, 286.5016, 2.92961e-5, 1.523688, 0.0,
             0.093405, 2.516e-9, 18.6021, 0.5240207766),
    "jupiter": (100.4542, 2.76854e-5, 1.3030, -1.557e-7, 273.8777, 1.64505e-5, 5.20256, 0.0,
                0.048498, 4.469e-9, 19.8950, 0.0830853001),
    "saturn": (113.6634, 2.38980e-5, 2.4886, -1.081e-7, 339.3939, 2.97661e-5, 9.55475, 0.0,
               0.055546, -9.499e-9, 316.9670, 0.0334442282),
    "uranus": (74.0005, 1.3978e-5, 0.7733, 1.9e-8, 96.6612, 3.0565e-5, 19.18171, -1.55e-8,
               0.047318, 7.45e-9, 142.5905, 0.011725806),
    "neptune": (131.7806, 3.0173e-5, 1.7700, -2.55e-7, 272.8461, -6.027e-6, 30.05826, 3.313e-8,
                0.008606, 2.15e-9, 260.2471, 0.005995147),
}


def _n_days_since_2000(when_utc: datetime) -> float:
    if when_utc.tzinfo is None:
        when_utc = when_utc.replace(tzinfo=timezone.utc)
    return (when_utc - datetime(1999, 12, 31, tzinfo=timezone.utc)).total_seconds() / 86400


def _n_orbital(name: str, d: float):
    """Heliocentric ecliptic coordinates in AU (Schlyter's low precision elements)."""
    n0, nd, i0, id_, w0, wd, a0, ad, e0, ed, m0, md = _N_ORB[name]
    n = math.radians((n0 + nd * d) % 360)
    i = math.radians(i0 + id_ * d)
    w = math.radians(w0 + wd * d)
    a = a0 + ad * d
    e = e0 + ed * d
    mean = math.radians((m0 + md * d) % 360)
    eccentric = mean
    for _ in range(8):
        eccentric -= (eccentric - e * math.sin(eccentric) - mean) / (1 - e * math.cos(eccentric))
    xv = a * (math.cos(eccentric) - e)
    yv = a * math.sqrt(max(0.0, 1 - e * e)) * math.sin(eccentric)
    true_anomaly = math.atan2(yv, xv)
    radius = math.hypot(xv, yv)
    vw = true_anomaly + w
    x = radius * (math.cos(n) * math.cos(vw) - math.sin(n) * math.sin(vw) * math.cos(i))
    y = radius * (math.sin(n) * math.cos(vw) + math.cos(n) * math.sin(vw) * math.cos(i))
    z = radius * (math.sin(vw) * math.sin(i))
    return x, y, z


def _n_ra_dec(x: float, y: float, z: float, d: float):
    lon = math.atan2(y, x)
    lat = math.atan2(z, math.hypot(x, y))
    eps = math.radians(23.4393 - 3.563e-7 * d)
    ra = math.atan2(math.sin(lon) * math.cos(eps) - math.tan(lat) * math.sin(eps), math.cos(lon))
    dec = math.asin(max(-1.0, min(1.0, math.sin(lat) * math.cos(eps)
                                 + math.cos(lat) * math.sin(eps) * math.sin(lon))))
    return math.degrees(ra) % 360, math.degrees(dec)


def _n_alt_az(ra: float, dec: float, latitude: float, longitude: float, when_utc: datetime, d: float):
    mean = 356.0470 + 0.9856002585 * d
    peri = 282.9404 + 4.70935e-5 * d
    gmst0 = (mean + peri + 180) % 360
    ut = when_utc.hour + when_utc.minute / 60 + when_utc.second / 3600
    sidereal = (gmst0 + ut * 15 + longitude) % 360
    hour_angle = math.radians((sidereal - ra) % 360)
    lat_r, dec_r = math.radians(latitude), math.radians(dec)
    altitude = math.asin(max(-1.0, min(1.0, math.sin(lat_r) * math.sin(dec_r)
                                          + math.cos(lat_r) * math.cos(dec_r) * math.cos(hour_angle))))
    azimuth = math.atan2(math.sin(hour_angle),
                         math.cos(hour_angle) * math.sin(lat_r) - math.tan(dec_r) * math.cos(lat_r))
    return math.degrees(altitude), (math.degrees(azimuth) + 180) % 360


def _n_compass(azimuth: float) -> str:
    names = ("north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west")
    return names[int((azimuth + 22.5) % 360 // 45)]


def _n_moon_now():
    synodic = 29.530588853
    ref = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    age = ((datetime.now(timezone.utc) - ref).total_seconds() / 86400) % synodic
    names = ((1.85, "new moon"), (5.54, "waxing crescent"), (9.23, "first quarter"),
             (12.91, "waxing gibbous"), (16.61, "full moon"), (20.30, "waning gibbous"),
             (23.99, "last quarter"), (27.68, "waning crescent"))
    phase = next((name for limit, name in names if age < limit), "new moon")
    lit = round((1 - math.cos(2 * math.pi * age / synodic)) / 2 * 100)
    return phase, lit


def sky_tonight(location: str = "") -> str:
    """Which bright planets are visible tonight and where to look."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 2, "daily": "sunrise,sunset"})
    try:
        sunset = datetime.fromisoformat(data["daily"]["sunset"][0])
        sunrise = datetime.fromisoformat(data["daily"]["sunrise"][1])
        offset = data.get("utc_offset_seconds", 0)
    except (TypeError, KeyError, IndexError, ValueError):
        return "Sorry, I could not get the sun times"
    midnight = datetime.combine(sunset.date() + timedelta(days=1), datetime.min.time())
    samples = sorted({sunset + timedelta(hours=1), sunset + timedelta(hours=2),
                      sunset + timedelta(hours=3), midnight, sunrise - timedelta(hours=1)})
    samples = [s for s in samples if sunset < s < sunrise]
    if not samples:
        return "Sorry, I could not work out tonight's sky"
    best = {}
    for sample in samples:
        utc = sample - timedelta(seconds=offset)
        d = _n_days_since_2000(utc)
        earth = _n_orbital("earth", d)
        for planet in ("mercury", "venus", "mars", "jupiter", "saturn"):
            px, py, pz = _n_orbital(planet, d)
            ra, dec = _n_ra_dec(px - earth[0], py - earth[1], pz - earth[2], d)
            altitude, azimuth = _n_alt_az(ra, dec, place["latitude"], place["longitude"], utc, d)
            if altitude > 5 and (planet not in best or altitude > best[planet][0]):
                best[planet] = (altitude, sample, azimuth)
    phase, lit = _n_moon_now()
    moon = f"The moon is {phase}, {lit} percent lit"
    if not best:
        return f"No bright planets are above the horizon tonight in {_n_place_name(place)}. {moon}"
    ordered = sorted(best.items(), key=lambda item: item[1][0], reverse=True)[:3]
    parts = [f"{name.title()} is {_n_compass(values[2])} around {_clock(values[1].hour, values[1].minute)}"
             for name, values in ordered]
    return (f"Tonight in {_n_place_name(place)}, " + "; ".join(parts)
            + f". {moon}. Give your eyes twenty minutes to adapt to the dark")


_N_SHOWERS = (
    ("Quadrantids", 1, 3, "the northern sky before dawn"),
    ("Lyrids", 4, 22, "the north-east after midnight"),
    ("Eta Aquariids", 5, 6, "the east before dawn"),
    ("Perseids", 8, 12, "the north-east after midnight"),
    ("Orionids", 10, 21, "the east after midnight"),
    ("Leonids", 11, 17, "the east after midnight"),
    ("Geminids", 12, 14, "near the twins, all night"),
    ("Ursids", 12, 22, "the north all night"),
)


def _n_moon_on(d: date):
    synodic = 29.530588853
    ref = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    when = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    age = ((when - ref).total_seconds() / 86400) % synodic
    return round((1 - math.cos(2 * math.pi * age / synodic)) / 2 * 100)


def meteor_shower(when: str = "next") -> str:
    """The next meteor shower peak and whether the moon will spoil it."""
    today = date.today()
    low = (when or "").lower()
    wanted = next((name for name, *_ in _N_SHOWERS
                   if name.lower() in low or name.lower().split()[-1].rstrip("s") in low), None)
    upcoming = []
    for name, month, day, where in _N_SHOWERS:
        if wanted and name != wanted:
            continue
        peak = date(today.year, month, day)
        if peak < today:
            peak = date(today.year + 1, month, day)
        upcoming.append((peak, name, where))
    if not upcoming:
        return f"I do not know a meteor shower called {when}"
    peak, name, where = min(upcoming, key=lambda item: item[0])
    days = (peak - today).days
    light = _n_moon_on(peak)
    when_text = "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"
    text = f"The {name} peak on {_fmt_date(peak)}, {when_text}, in {where}."
    if light >= 60:
        text += f" The moon is {light} percent lit, so the bright moonlight will hide the faint ones"
    else:
        text += f" The moon is {light} percent lit, so the sky should be dark enough"
    return text + ". Look away from city lights and give your eyes twenty minutes"


# ---- internet ---------------------------------------------------------------
def reddit_top(subreddit: str = "", count: str = "5") -> str:
    """Top posts in a subreddit today."""
    sub = re.sub(r"[^A-Za-z0-9_+]", "", (subreddit or "").replace("r/", "")).strip() or "popular"
    try:
        n = max(1, min(10, int(_amount(count) or 5)))
    except (TypeError, ValueError):
        n = 5
    data = _get(f"https://www.reddit.com/r/{sub}/top.json", {"limit": n, "t": "day"}, headers=_BROWSER)
    if not data:
        data = _get(f"https://api.reddit.com/r/{sub}/top", {"limit": n, "t": "day"}, headers=_BROWSER)
    posts = []
    for child in ((data or {}).get("data") or {}).get("children") or []:
        post = child.get("data") or {}
        title = " ".join(str(post.get("title") or "").split())
        if title:
            posts.append(f"{title[:130]} ({_num(post.get('score', 0))} points, {_num(post.get('num_comments', 0))} comments)")
    if not posts:   # the JSON API is often blocked, the feed usually is not
        try:
            response = _req("GET", f"https://www.reddit.com/r/{sub}/top/.rss", headers=_BROWSER, timeout=12)
            if response.status_code == 200:
                root = ElementTree.fromstring(response.content)
                ns = {"a": "http://www.w3.org/2005/Atom"}
                posts = [" ".join((entry.findtext("a:title", "", ns) or "").split())[:150]
                         for entry in root.findall("a:entry", ns)]
                posts = [post for post in posts if post][:n]
        except (requests.RequestException, ElementTree.ParseError):
            posts = []
    if not posts:
        return f"I could not read r/{sub} right now"
    return f"Top posts in r/{sub}: " + "; ".join(f"{i + 1}) {text}" for i, text in enumerate(posts))


def arxiv_search(query: str = "", count: str = "3") -> str:
    """Recent papers on a topic from arXiv."""
    query = (query or "").strip()
    if not query:
        return "Tell me what topic to search for"
    try:
        n = max(1, min(5, int(_amount(count) or 3)))
    except (TypeError, ValueError):
        n = 3
    try:
        response = _req("GET", "https://export.arxiv.org/api/query",
                        params={"search_query": f"all:{query}", "start": 0, "max_results": n,
                                "sortBy": "submittedDate", "sortOrder": "descending"}, timeout=12)
    except requests.RequestException:
        return "Sorry, I could not reach arXiv"
    if response.status_code != 200:
        return "Sorry, arXiv did not answer"
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError:
        return "Sorry, arXiv sent something I could not read"
    ns = {"a": "http://www.w3.org/2005/Atom"}
    papers = []
    for entry in root.findall("a:entry", ns)[:n]:
        title = " ".join((entry.findtext("a:title", "", ns) or "").split())
        authors = [a.findtext("a:name", "", ns) for a in entry.findall("a:author", ns)]
        published = (entry.findtext("a:published", "", ns) or "")[:10]
        if title:
            lead = authors[0] if authors else "unknown authors"
            papers.append(f"{title[:140]} by {lead}" + (f" and others, {published}" if len(authors) > 1 else f", {published}"))
    if not papers:
        return f"I could not find papers about {query}"
    return f"Recent papers on {query}: " + "; ".join(f"{i + 1}) {p}" for i, p in enumerate(papers))


def trending_searches(country: str = "") -> str:
    """What is trending in a country right now."""
    code = _country_code(country) or "US"
    try:
        response = _req("GET", "https://trends.google.com/trending/rss", params={"geo": code.upper()}, timeout=10)
    except requests.RequestException:
        return "Sorry, I could not reach the trending service"
    if response.status_code != 200:
        return "Sorry, the trending service did not answer"
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError:
        return "Sorry, the trending service sent something I could not read"
    names = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        traffic = item.findtext("{https://trends.google.com/trending/rss}approx_traffic") or ""
        if title:
            names.append(f"{title}" + (f" ({traffic})" if traffic else ""))
    if not names:
        return "I could not find any trending searches"
    return f"Trending in {code.upper()}: " + "; ".join(names[:5])


def stackoverflow_search(query: str = "", count: str = "3") -> str:
    """Top Stack Overflow questions for a programming problem."""
    query = (query or "").strip()
    if not query:
        return "Tell me what to search for"
    try:
        n = max(1, min(5, int(_amount(count) or 3)))
    except (TypeError, ValueError):
        n = 3
    data = _get("https://api.stackexchange.com/2.3/search/advanced",
                {"order": "desc", "sort": "relevance", "q": query, "site": "stackoverflow",
                 "pagesize": n, "filter": "default"})
    items = (data or {}).get("items") or []
    if not items:
        return f"I could not find a Stack Overflow answer for {query}"
    found = []
    for item in items[:n]:
        title = _html.unescape(re.sub(r"<[^>]+>", "", item.get("title") or "")).strip()
        score = item.get("score", 0)
        answers = item.get("answer_count", 0)
        found.append(f"{title[:130]} ({_num(score)} points, {_num(answers)} answers)")
    return f"Top Stack Overflow results: " + "; ".join(f"{i + 1}) {text}" for i, text in enumerate(found))


def github_user(username: str = "") -> str:
    """Profile facts for a GitHub user."""
    name = re.sub(r"[^A-Za-z0-9-]", "", (username or "").replace("@", "")).strip()
    if not name:
        return "Tell me the GitHub username"
    data = _get(f"https://api.github.com/users/{quote(name)}")
    if not data or data.get("message"):
        return f"I could not find the GitHub user {name}"
    joined = (data.get("created_at") or "")[:4]
    text = (f"{data.get('name') or data.get('login')} has {_num(data.get('public_repos', 0))} public repositories "
            f"and {_num(data.get('followers', 0))} followers")
    if joined:
        text += f", on GitHub since {joined}"
    if data.get("bio"):
        text += f". {_first_sentences(str(data['bio']), 1, 160)}"
    return text


def _n_vcard_name(entity: dict) -> str:
    vcard = entity.get("vcardArray")
    if isinstance(vcard, list) and len(vcard) > 1:
        for item in vcard[1]:
            if isinstance(item, list) and len(item) >= 4 and item[0] == "fn":
                return str(item[3]).strip()
    return ""


def domain_info(domain: str = "") -> str:
    """Registrar, age, expiry and nameservers of a domain."""
    host = _host_of(domain)
    if not host or "." not in host:
        return "Tell me a domain, like example.com"
    data = _get(f"https://rdap.org/domain/{quote(host)}")
    if not data:
        return f"I could not look up {host}"
    events = {}
    for event in data.get("events") or []:
        action, when = event.get("eventAction"), event.get("eventDate")
        if action and when:
            events[action] = when[:10]
    registrar = ""
    for entity in data.get("entities") or []:
        if "registrar" in (entity.get("roles") or []):
            registrar = _n_vcard_name(entity)
            break
    text = host
    if registrar:
        text += f" is registered with {registrar}"
    registered = events.get("registration")
    expiry = events.get("expiration")
    if registered:
        try:
            years = date.today().year - date.fromisoformat(registered).year
            text += f", created in {registered[:4]} ({years} years ago)"
        except ValueError:
            text += f", created in {registered[:4]}"
    if expiry:
        text += f", and expires on {expiry}"
    nameservers = [str(ns.get("ldhName") or "").lower() for ns in data.get("nameservers") or [] if ns.get("ldhName")]
    if nameservers:
        text += f". Nameservers: {', '.join(nameservers[:3])}"
    return text


def link_preview(url: str = "") -> str:
    """Title and description of a web page."""
    target = _n_safe_url(url)
    if not target:
        return "Give me a web address, like example.com"
    try:
        response = _req("GET", target, headers=_BROWSER, timeout=10, stream=True)
    except requests.RequestException:
        return "Sorry, I could not open that page"
    try:
        if response.status_code != 200:
            return f"That page answered with status {response.status_code}"
        raw = b""
        for chunk in response.iter_content(65536):
            raw += chunk
            if len(raw) > 500_000:
                break
        encoding = response.encoding or "utf-8"
        if encoding.lower() in ("iso-8859-1", "ascii"):
            encoding = "utf-8"
    finally:
        response.close()
    page = raw.decode(encoding, errors="ignore")
    title = ""
    match = re.search(r"<title[^>]*>(.*?)</title>", page, flags=re.S | re.I)
    if match:
        title = _clean_html(match.group(1))
    description = ""
    for tag in re.findall(r"<meta\b[^>]*>", page, flags=re.I):
        if re.search(r"(?:property|name)\s*=\s*[\"'](?:og:description|description|twitter:description)[\"']", tag, re.I):
            found = re.search(r"content\s*=\s*([\"'])(.*?)\1", tag, re.I | re.S)
            if found and len(found.group(2)) > 30:
                description = _clean_html(found.group(2))
                break
    if not title and not description:
        return "That page did not give me a title or a description"
    host = urlparse(target).hostname or ""
    shown = f"{title[:180]}. {description[:260]}".strip()
    return " ".join((f"{shown} ({host})" if shown else host).split())


# ---- knowledge and language -------------------------------------------------
def _n_strip_wiki(text: str) -> str:
    text = re.sub(r"<ref[^>]*>.*?</ref>", " ", text or "", flags=re.S | re.I)
    for _ in range(4):
        text = re.sub(r"\{\{[^{}]*\}\}", " ", text)
        text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"'''?", "", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = _html.unescape(text)
    return " ".join(text.split())


def word_origin(word: str = "") -> str:
    """Where a word comes from, from Wiktionary."""
    word = (word or "").strip().lower()
    if not word:
        return "Tell me which word"
    data = _get("https://en.wiktionary.org/w/api.php",
                {"action": "query", "prop": "extracts", "explaintext": 1, "titles": word,
                 "format": "json", "formatversion": 2, "redirects": 1})
    pages = ((data or {}).get("query") or {}).get("pages") or []
    page = pages[0] if pages else {}
    wikitext = page.get("extract") or ""
    match = re.search(r"Etymology\s*=*\s*\n+(.*?)(?=\n=|\Z)", wikitext, flags=re.S | re.I)
    if not match:
        return f"I could not find the origin of {word}"
    origin = re.sub(r"^(?:From|from)\s+", "", _n_strip_wiki(match.group(1)))
    if not origin:
        return f"I could not find the origin of {word}"
    return f"{word} comes from {_first_sentences(origin, 2, 320)}"


def pronounce_word(word: str = "") -> str:
    """IPA, syllables and a phonetic spelling of a word."""
    word = (word or "").strip()
    if not word:
        return "Tell me which word to pronounce"
    data = _get(f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(word.lower())}")
    if not isinstance(data, list) or not data:
        return f"I could not find how to pronounce {word}"
    entry = data[0]
    phonetic = entry.get("phonetic") or ""
    for item in entry.get("phonetics") or []:
        if item.get("text"):
            phonetic = item["text"]
            break
    syllables = max(1, len(re.findall(r"[aeiouy]+", word.lower())))
    text = f"{word.lower()} has {syllables} {'syllable' if syllables == 1 else 'syllables'}"
    if phonetic:
        text += f" and is pronounced {phonetic}"
    return text


def acronym_expand(acronym: str = "") -> str:
    """The most likely expansion of an acronym."""
    acronym = (acronym or "").strip()
    if not acronym:
        return "Tell me the acronym"
    data = _get("https://en.wikipedia.org/w/api.php",
                {"action": "query", "list": "search", "srsearch": acronym, "format": "json", "srlimit": 1})
    hits = ((data or {}).get("query") or {}).get("search") or []
    if not hits:
        return f"I could not find a common expansion for {acronym}"
    title = hits[0].get("title") or acronym
    summary = _get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(title.replace(' ', '_'))}")
    extract = _clean_html((summary or {}).get("extract") or "")
    if not extract:
        return f"I could not find a common expansion for {acronym}"
    if title.strip().upper() == acronym.strip().upper():
        return f"{acronym.upper()}: {_first_sentences(extract, 1, 260)}"
    return f"{acronym.upper()} usually means {title}. {_first_sentences(extract, 1, 260)}"


def city_info(city: str = "") -> str:
    """Population, elevation, timezone and coordinates of a city."""
    place = _geocode(city)
    if not place:
        return _no_place(city)
    name = place.get("name") or city
    country = place.get("country") or ""
    text = f"{name}{', ' + country if country else ''}"
    population = place.get("population")
    if isinstance(population, (int, float)) and population:
        text += f": population {_num(round(population))}"
    else:
        text += ":"
    elevation = place.get("elevation")
    if isinstance(elevation, (int, float)):
        text += f", elevation {_num(round(elevation))} meters"
    if place.get("timezone"):
        text += f", timezone {place['timezone']}"
    if isinstance(place.get("latitude"), (int, float)):
        lat, lon = place["latitude"], place.get("longitude", 0)
        text += (f", at {abs(lat):.1f} degrees {'north' if lat >= 0 else 'south'}"
                 f" and {abs(lon):.1f} degrees {'east' if lon >= 0 else 'west'}")
    return text


def movie_info(title: str = "") -> str:
    """Year, director and a short plot of a film."""
    title = (title or "").strip()
    if not title:
        return "Tell me which film"
    data = _get("https://en.wikipedia.org/w/api.php",
                {"action": "query", "list": "search", "srsearch": f"{title} film",
                 "format": "json", "srlimit": 5})
    hits = ((data or {}).get("query") or {}).get("search") or []
    if not hits:
        return f"I could not find a film called {title}"
    low = title.lower()
    chosen = next((hit for hit in hits
                   if "film" in f"{hit.get('title', '')} {_clean_html(hit.get('snippet', ''))}".lower()
                   and low in (hit.get("title") or "").lower()), hits[0])
    page = _get("https://en.wikipedia.org/w/api.php",
                {"action": "query", "titles": chosen.get("title") or title, "prop": "pageprops|extracts",
                 "exintro": 1, "explaintext": 1, "format": "json", "formatversion": 2, "redirects": 1})
    pages = ((page or {}).get("query") or {}).get("pages") or []
    info = pages[0] if pages else {}
    extract = (info.get("extract") or "").strip()
    if not extract:
        return f"I could not find a film called {title}"
    summary = _first_sentences(" ".join(extract.split()), 2, 320)
    if not summary.lower().startswith(low):
        summary = f"{info.get('title') or title}: {summary}"
    return summary


# ---- food, health and pets --------------------------------------------------
_N_FOOD_TEMPS = (
    (("ground", "mince", "burger", "meatball", "sausage"), 71, 0, "ground meat"),
    (("chicken", "turkey", "poultry", "duck", "goose"), 74, 0, "poultry"),
    (("beef", "steak", "lamb", "veal", "pork", "roast"), 63, 3, "beef, lamb, veal or pork"),
    (("fish", "salmon", "cod", "tuna"), 63, 0, "fish"),
    (("leftover", "casserole", "reheat"), 74, 0, "leftovers"),
    (("egg",), 71, 0, "eggs"),
    (("ham", "bacon"), 63, 3, "ham or bacon"),
)


def food_safety_temp(food: str = "") -> str:
    """Safe internal temperature for a food."""
    low = (food or "").lower()
    if not low:
        return "Tell me the food, like chicken, beef, fish or leftovers"
    for words, celsius, rest, label in _N_FOOD_TEMPS:
        if any(word in low for word in words):
            fahrenheit = round(celsius * 9 / 5 + 32)
            text = f"{label} should reach {celsius} degrees Celsius, {fahrenheit} Fahrenheit"
            if rest:
                text += f", then rest for {rest} minutes"
            return text + ". Use a meat thermometer in the thickest part"
    return "I do not have a safe temperature for that food. Chicken is 74, ground meat 71, and whole cuts 63 degrees"


def defrost_time(food: str = "", weight: str = "", method: str = "fridge") -> str:
    """How long food takes to thaw, by weight and method."""
    kilos = None
    value = _amount(weight)
    if value is not None:
        low = str(weight or "").lower()
        if re.search(r"\b(lb|lbs|pound|pounds)\b", low):
            kilos = value * 0.45359237
        elif re.search(r"\b(oz|ounce|ounces)\b", low):
            kilos = value * 0.0283495
        elif re.search(r"\b(g|gram|grams)\b", low) and not re.search(r"\bkg|kilo", low):
            kilos = value / 1000
        else:
            kilos = value
    low = (method or "fridge").lower()
    label = (food or "the food").strip()
    if "micro" in low:
        return (f"For {label}, use the defrost setting and check every two minutes. "
                "As a rough guide it takes six to eight minutes per pound, but the package is the best guide")
    if "water" in low:
        if kilos:
            minutes = round(kilos * 66)
            return (f"A {_short(kilos)} kilogram {label} takes about {minutes} minutes in cold water. "
                    "Change the water every thirty minutes and cook it straight away")
        return "In cold water, allow about thirty minutes per pound, and change the water every thirty minutes"
    if kilos:
        low_hours, high_hours = kilos * 8.8, kilos * 11
        return (f"A {_short(kilos)} kilogram {label} takes about {_short(low_hours)} to {_short(high_hours)} hours "
                "in the fridge. Keep it on the bottom shelf")
    return "In the fridge, allow about four to five hours per pound, or nine to eleven hours per kilogram"


_N_WINE = (
    (("steak", "beef", "burger", "lamb", "venison", "barbecue"), "Cabernet Sauvignon", "Malbec"),
    (("chicken", "turkey", "pork"), "Chardonnay", "Pinot Noir"),
    (("fish", "salmon", "cod", "seafood", "sushi"), "Sauvignon Blanc", "Pinot Grigio"),
    (("pasta", "pizza", "tomato"), "Chianti", "Sangiovese"),
    (("cream", "butter", "risotto"), "Chardonnay", "Viognier"),
    (("spicy", "curry", "thai", "indian"), "Riesling", "Gewurztraminer"),
    (("cheese",), "white Burgundy", "Chardonnay"),
    (("dessert", "cake", "chocolate"), "Port", "Muscat"),
    (("vegetarian", "salad", "veggie"), "rosé", "Pinot Grigio"),
)


def wine_pairing(dish: str = "") -> str:
    """A wine for a dish, with a cheaper alternative."""
    low = (dish or "").lower()
    if not low:
        return "Tell me the dish, like steak, fish, pasta or a spicy curry"
    for words, wine, cheaper in _N_WINE:
        if any(word in low for word in words):
            return f"With {dish.strip()}, try a {wine}. A cheaper option is {cheaper}"
    return "For a rich meat dish try Cabernet Sauvignon, for fish Sauvignon Blanc, and for spicy food Riesling"


_N_TEA = {
    "green": (80, "2 to 3 minutes"),
    "black": (95, "3 to 5 minutes"),
    "oolong": (90, "3 to 4 minutes"),
    "white": (85, "4 to 5 minutes"),
    "herbal": (95, "5 to 7 minutes"),
    "rooibos": (95, "5 to 7 minutes"),
    "matcha": (80, "whisk for 1 to 2 minutes"),
    "pu-erh": (95, "3 to 5 minutes"),
}


def tea_brew(tea: str = "") -> str:
    """Water temperature and steeping time for a tea."""
    low = (tea or "").lower()
    if not low:
        return "Tell me the tea, like green, black, oolong, white or herbal"
    kind = next((name for name in _N_TEA if name in low), None)
    if not kind:
        return "I know green, black, oolong, white, herbal, rooibos, matcha and pu-erh tea"
    celsius, time_text = _N_TEA[kind]
    return (f"{kind.title()} tea: water at {celsius} degrees Celsius, {round(celsius * 9 / 5 + 32)} Fahrenheit, "
            f"and steep for {time_text}")


def blood_pressure_check(systolic: str = "", diastolic: str = "") -> str:
    """Category for a blood pressure reading."""
    numbers = _floats(f"{systolic} {diastolic}")
    if len(numbers) < 2 and "/" in str(systolic):
        numbers = _floats(str(systolic).replace("/", " "))
    if len(numbers) < 2:
        return "Tell me the reading as two numbers, like 120 over 80"
    high, low = numbers[0], numbers[1]
    if high > 180 or low > 120:
        return ("That is a hypertensive crisis. Sit down, and contact emergency services if you have chest pain, "
                "breathing trouble, weakness or vision changes. This is not medical advice")
    if high >= 140 or low >= 90:
        label = "stage 2 high blood pressure"
    elif high >= 130 or low >= 80:
        label = "stage 1 high blood pressure"
    elif high >= 120:
        label = "elevated blood pressure"
    else:
        label = "normal blood pressure"
    return f"{round(high)} over {round(low)} is {label}. This is not medical advice; one reading is not a diagnosis"


def pregnancy_due_date(last_period: str = "", conception: str = "") -> str:
    """Estimated due date from the last period or conception."""
    start = _n_date(last_period) if (last_period or "").strip() else None
    offset = 280
    label = "the first day of your last period"
    if start is None and (conception or "").strip():
        start = _n_date(conception)
        offset = 266
        label = "conception"
    if start is None:
        return "Tell me the first day of your last period, or the conception date"
    if start > date.today():
        return "That date is in the future"
    due = start + timedelta(days=offset)
    weeks = (date.today() - start).days // 7
    return (f"Your due date is around {_fmt_date(due)}, {due.year}, about {weeks} weeks from {label}. "
            "This is an estimate, not medical advice")


def pet_food(species: str = "", weight: str = "", age: str = "", activity: str = "normal") -> str:
    """Daily food amount for a dog or cat."""
    low = f"{species} {age} {activity}".lower()
    if "cat" in low:
        kind = "cat"
    elif "dog" in low:
        kind = "dog"
    else:
        return "Tell me whether it is a dog or a cat"
    kilos = _weight_kg(weight)
    if kilos is None or not 0.4 <= kilos <= 90:
        return "Tell me the pet's weight, like 20 kilos or 45 pounds"
    puppy = "puppy" in low or "kitten" in low
    senior = "senior" in low or "old" in low
    loss = "loss" in low or "diet" in low or "overweight" in low
    active = "active" in low or "working" in low
    if kind == "dog":
        factor = 2.5 if puppy else 1.0 if loss else 2.0 if active else 1.4 if senior else 1.6
    else:
        factor = 2.5 if puppy else 0.8 if loss else 1.6 if active else 1.1 if senior else 1.2
    calories = 70 * (kilos ** 0.75) * factor
    grams = calories / 3.5  # 350 kcal per 100 g
    return (f"A {_short(kilos)} kilogram {kind} needs about {_num(round(calories))} calories a day, "
            f"roughly {_num(round(grams))} grams of food at 350 calories per 100 grams. Split it into two meals "
            "and adjust to body condition")


# ---- building, money and travel --------------------------------------------
def tile_calculator(room: str = "", tile: str = "", waste: str = "10") -> str:
    """How many tiles a floor needs, including cuts and waste."""
    room_dims = _n_dims(room, "m")
    tile_dims = _n_dims(tile, "cm")
    if not room_dims:
        return "Tell me the room size, like 3 by 4 meters"
    if not tile_dims:
        return "Tell me the tile size, like 30 by 30 centimeters"
    area = room_dims[0] * room_dims[1] if len(room_dims) > 1 else room_dims[0] ** 2
    tile_area = tile_dims[0] * tile_dims[1] if len(tile_dims) > 1 else tile_dims[0] ** 2
    if area <= 0 or tile_area <= 0:
        return "Those measurements do not make sense"
    extra = max(0.0, min(50.0, _first_float(waste, 10.0)))
    count = math.ceil(area * (1 + extra / 100) / tile_area)
    return (f"A {_short(area)} square meter floor needs about {_num(count)} tiles of "
            f"{_short(tile_dims[0] * 100)} by {_short(tile_dims[1] * 100)} centimeters, "
            f"including {_num(extra)} percent for cuts and waste")


def _n_thickness(text: str):
    """A slab thickness in metres: '10 cm', '4 inches', or a bare number (cm unless below 1)."""
    low = str(text or "").lower()
    value = _first_float(low)
    if value is None:
        return None
    if re.search(r"\b(mm|millimet)\b", low):
        return value / 1000
    if re.search(r"\b(cm|centimet)\b", low):
        return value / 100
    if re.search(r"\b(in|inch|inches)\b|\"", low):
        return value * 0.0254
    if re.search(r"\b(ft|feet|foot)\b|'", low):
        return value * 0.3048
    if re.search(r"\b(m|metre|meter)\b", low):
        return value
    return value / 100 if value > 1 else value


def concrete_calculator(length: str = "", width: str = "", thickness: str = "") -> str:
    """Concrete volume and 25 kilogram bags for a slab."""
    length_m = _first_float(length)
    width_m = _first_float(width)
    depth = _n_thickness(thickness)
    if length_m is None or width_m is None:
        return "Tell me the slab size, like 4 by 3 meters"
    if not depth or depth <= 0:
        return "Tell me the thickness, like 10 centimeters"
    low = f"{length} {width}".lower()
    if re.search(r"\b(ft|feet|foot)\b|'", low):
        length_m, width_m = length_m * 0.3048, width_m * 0.3048
    elif re.search(r"\b(in|inch|inches)\b", low):
        length_m, width_m = length_m * 0.0254, width_m * 0.0254
    volume = length_m * width_m * depth
    bags = math.ceil(volume / 0.0125)
    return (f"That slab is {_short(volume)} cubic meters of concrete, about {_num(round(volume * 2400))} kilograms. "
            f"Buy about {_num(bags)} bags of 25 kilograms, plus a little extra for spillage")


_N_AWG_AMPS = {-4: 380, -3: 328, -2: 283, -1: 245, 0: 211, 1: 181, 2: 158, 3: 135, 4: 118, 5: 101, 6: 89,
               7: 73, 8: 64, 9: 55, 10: 47, 11: 41, 12: 35, 13: 32, 14: 28, 15: 22, 16: 19, 17: 16, 18: 14,
               19: 11, 20: 9, 21: 7, 22: 6, 23: 4.7, 24: 3.5, 25: 2.7, 26: 2.2, 27: 1.7, 28: 1.4, 29: 1.2, 30: 0.86}


def wire_gauge(gauge: str = "") -> str:
    """Wire diameter, cross section and rough current rating for an AWG size."""
    raw = (gauge or "").lower().replace("awg", "").replace("gauge", "").strip()
    if not raw:
        return "Tell me the wire gauge, like 12 or 18 AWG"
    if re.fullmatch(r"\d+\s*/\s*0", raw):
        number = -int(raw.split("/")[0])
    elif raw in ("00", "000", "0000"):
        number = -len(raw)
    else:
        try:
            number = int(_first_float(raw))
        except (TypeError, ValueError):
            return "Tell me the wire gauge as a number, like 12 or 18"
    if not -4 <= number <= 40:
        return "I can do wire gauges from 4 aught to 40"
    diameter = 0.127 * 92 ** ((36 - number) / 39)
    area = math.pi * (diameter / 2) ** 2
    label = (f"{abs(number)} aught" if number < 0 else f"{number}") + " AWG"
    text = f"{label} wire is {_short(diameter)} millimeters across, {_short(area)} square millimeters"
    amps = _N_AWG_AMPS.get(number)
    if amps:
        text += f", and good for roughly {_num(amps)} amps in free air"
    else:
        text += ", a thin signal wire"
    return text + ". The safe current also depends on insulation and how it is installed"


def solar_panels(monthly_kwh: str = "", sun_hours: str = "", panel_watts: str = "400") -> str:
    """Rough solar system size and panel count for a monthly electricity use."""
    monthly = _first_float(monthly_kwh)
    if monthly is None or monthly <= 0:
        return "Tell me your monthly electricity use in kilowatt hours"
    sun = max(2.0, min(8.0, _first_float(sun_hours, 4.0)))
    panel = _first_float(panel_watts, 400.0)
    if panel is None or panel <= 0:
        panel = 400.0
    if panel < 50:   # the user probably said kilowatts
        panel *= 1000
    daily = monthly / 30.4
    system = daily / (sun * 0.8)
    count = max(1, math.ceil(system * 1000 / panel))
    annual = system * sun * 0.8 * 365
    return (f"For {_num(round(monthly))} kilowatt hours a month you need about a {_short(system)} kilowatt system. "
            f"That is {_num(count)} panels of {_num(round(panel))} watts, roughly {_num(round(count * 1.7))} square "
            f"meters of roof, making about {_num(round(annual))} kilowatt hours a year")


def fit_check(height: str = "", weight: str = "", fit: str = "regular") -> str:
    """A starting clothing size from height and weight."""
    centimeters = _height_meters(height)
    kilos = _weight_kg(weight)
    if centimeters is None or not 1.2 <= centimeters <= 2.2:
        return "Tell me your height, like 178 centimeters"
    if kilos is None or not 30 <= kilos <= 250:
        return "Tell me your weight, like 75 kilos"
    cm = centimeters * 100
    bands = ((158, (48, 56, 66, 78)), (165, (52, 61, 72, 85)), (172, (56, 66, 78, 92)),
             (180, (60, 71, 84, 98)), (999, (64, 76, 90, 105)))
    thresholds = next(values for limit, values in bands if cm < limit)
    index = next((i for i, limit in enumerate(thresholds) if kilos < limit), len(thresholds))
    sizes = ("extra small", "small", "medium", "large", "extra large")
    chosen = sizes[min(index, len(sizes) - 1)]
    low = (fit or "regular").lower()
    if "slim" in low or "tight" in low:
        chosen = sizes[min(index + 1, len(sizes) - 1)]
        advice = "slim cuts run narrow, so try one size up"
    elif "loose" in low or "oversized" in low or "relaxed" in low:
        chosen = sizes[max(index - 1, 0)]
        advice = "relaxed cuts run big, so try one size down"
    else:
        advice = "start there and check the chest measurement"
    return (f"At {_num(round(cm))} centimeters and {_num(round(kilos))} kilos, start with a {chosen}. "
            f"For that fit, {advice}. Sizes differ between brands, so compare their size chart")


def inflation_adjust(amount: str = "", from_year: str = "", to_year: str = "", country: str = "") -> str:
    """What an amount of money from one year is worth in another, using consumer prices."""
    value = _amount(amount)
    start = _first_float(from_year)
    end = _first_float(to_year)
    if value is None:
        return "Tell me the amount of money"
    if start is None:
        return "Tell me the starting year"
    start, end = int(start), int(end) if end is not None else date.today().year
    if not 1960 <= start <= date.today().year or not 1960 <= end <= date.today().year:
        return "I can compare years from 1960 up to this year"
    code = (_country_code(country) or "US").lower()
    data = _get(f"https://api.worldbank.org/v2/country/{code}/indicator/FP.CPI.TOTL",
                {"format": "json", "per_page": 80, "date": "1960:2026"})
    rows = data[1] if isinstance(data, list) and len(data) > 1 else []
    series = {}
    for row in rows or []:
        try:
            if row.get("value") is not None:
                series[int(row["date"])] = float(row["value"])
        except (KeyError, TypeError, ValueError):
            continue
    if not series:
        return "Sorry, I could not get the consumer price index for that country"

    def nearest(year):
        for gap in range(0, 4):
            for candidate in (year - gap, year + gap):
                if candidate in series:
                    return candidate, series[candidate]
        return None, None

    real_start, cpi_start = nearest(start)
    real_end, cpi_end = nearest(end)
    if cpi_start is None or cpi_end is None:
        return "Sorry, the price index does not cover those years"
    adjusted = value * cpi_end / cpi_start
    text = (f"{_money(value)} in {real_start} is about {_money(adjusted)} in {real_end}, "
            f"using consumer prices")
    if real_start != start or real_end != end:
        text += " (the closest years with data)"
    return text


def credit_payoff(balance: str = "", apr: str = "", payment: str = "") -> str:
    """How long a credit card takes to clear at a fixed monthly payment."""
    owed = _amount(balance)
    rate_percent = _first_float(apr)
    monthly_payment = _amount(payment)
    if owed is None or owed <= 0:
        return "Tell me the balance you owe"
    if rate_percent is None or rate_percent < 0:
        return "Tell me the interest rate, like 24 percent"
    if monthly_payment is None or monthly_payment <= 0:
        return "Tell me the monthly payment"
    monthly_rate = rate_percent / 100 / 12
    if monthly_payment <= owed * monthly_rate:
        return (f"At {_num(round(rate_percent, 1))} percent, interest alone is about "
                f"{_spent(owed * monthly_rate)} a month, so that payment never clears the balance")
    remaining, months, paid = owed, 0, 0.0
    while remaining > 0.005 and months < 1200:
        interest = remaining * monthly_rate
        remaining += interest
        paid += min(monthly_payment, remaining)
        remaining -= monthly_payment
        months += 1
    interest_paid = max(0.0, paid - owed)
    years, rest = divmod(months, 12)
    when = f"{years} years and {rest} months" if years and rest else f"{years} years" if years else f"{months} months"
    extra = f", and you pay about {_spent(interest_paid)} in interest" if monthly_rate else " with no interest"
    return f"Paying {_spent(monthly_payment)} a month clears {_spent(owed)} in {when}{extra}"


def emergency_fund(monthly_expenses: str = "", months: str = "6", saved: str = "") -> str:
    """How big an emergency fund should be and how much is still missing."""
    expenses = _amount(monthly_expenses)
    if expenses is None or expenses <= 0:
        return "Tell me your monthly essential expenses"
    cover = _first_float(months, 6.0)
    cover = max(1, min(24, int(cover or 6)))
    target = expenses * cover
    already = _amount(saved)
    if already is not None and already > 0:
        gap = max(0.0, target - already)
        if gap <= 0:
            return f"You are there: {_spent(already)} covers {cover} months of {_spent(expenses)}"
        return (f"A {cover} month cushion is {_spent(target)}. You have {_spent(already)}, "
                f"so {_spent(gap)} to go, about {_num(round(gap / target * 100))} percent of the target still to save")
    return (f"Aim for {_spent(target)} in an emergency fund, which is {cover} months of {_spent(expenses)}. "
            "Keep it in a savings account you can reach quickly")


def rent_affordability(income: str = "", rent: str = "") -> str:
    """How much of an income the rent takes and what is usually affordable."""
    monthly_income = _amount(income)
    monthly_rent = _amount(rent)
    if monthly_income is None or monthly_income <= 0:
        return "Tell me your monthly income"
    if monthly_rent is None or monthly_rent < 0:
        return "Tell me the monthly rent"
    share = monthly_rent / monthly_income * 100
    guide = monthly_income * 0.3
    if share <= 30:
        verdict = "comfortable"
    elif share <= 40:
        verdict = "a stretch"
    elif share <= 50:
        verdict = "risky"
    else:
        verdict = "too much for most budgets"
    return (f"Rent of {_spent(monthly_rent)} is {_num(round(share, 1))} percent of {_spent(monthly_income)}, "
            f"which is {verdict}. The common guide is 30 percent, about {_spent(guide)}. "
            "Use take-home pay and include utilities")


def flight_time(from_place: str = "", to_place: str = "", cruise: str = "850") -> str:
    """Approximate flying time between two places."""
    start = _geocode(from_place)
    if not start:
        return _no_place(from_place)
    end = _geocode(to_place)
    if not end:
        return _no_place(to_place)
    distance = _haversine_km(start, end) * 1.08
    speed = _first_float(cruise, 850.0)
    speed = max(400.0, min(1000.0, speed))
    air = distance / speed * 60 + 25
    hours, minutes = divmod(int(round(air)), 60)
    length = f"{hours} hours and {minutes} minutes" if hours else f"{minutes} minutes"
    return (f"{start.get('name') or 'here'} to {end.get('name') or 'there'} is about "
            f"{_num(round(distance))} kilometers. Expect roughly {length} in the air, "
            f"plus about two hours at the airports")


def jet_lag_plan(from_place: str = "", to_place: str = "", days: str = "3") -> str:
    """A small plan for shifting sleep before a flight."""
    end = _geocode(to_place)
    if not end:
        return _no_place(to_place)
    start = _geocode(from_place) if (from_place or "").strip() else None
    if (from_place or "").strip() and not start:
        return _no_place(from_place)
    offset_end = _utc_offset(end)
    offset_start = time.localtime().tm_gmtoff if start is None else _utc_offset(start)
    if offset_end is None or offset_start is None:
        return "Sorry, I could not get the time zones"
    difference = round((offset_end - offset_start) / 3600)
    if abs(difference) < 2:
        return f"{end.get('name') or 'There'} is close enough to your time zone, so jet lag should be mild"
    ahead = difference > 0
    nights = max(1, min(14, int(_first_float(days, 3.0))))
    shift = min(1.0, abs(difference) / nights)
    hours = f"{difference} hours ahead" if ahead else f"{abs(difference)} hours behind"
    direction = "earlier" if ahead else "later"
    unit = "hour" if round(shift, 1) == 1 else "hours"
    return (f"{end.get('name') or 'There'} is {hours}. In the {nights} nights before you fly, move your bedtime "
            f"about {_num(round(shift, 1))} {unit} {direction} each night. "
            f"{'Get morning light' if ahead else 'Get evening light'} on arrival, and keep meals on local time")


def packing_list(place: str = "", days: str = "3", trip: str = "") -> str:
    """A packing list that follows the forecast for the destination."""
    where = _geocode(place)
    if not where:
        return _no_place(place)
    nights = max(1, min(30, int(_first_float(days, 3.0))))
    name = where.get("name") or "your destination"
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": where["latitude"], "longitude": where["longitude"], "timezone": "auto",
                 "forecast_days": min(nights, 14),
                 "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"})
    daily = (data or {}).get("daily") or {}
    highs = [v for v in daily.get("temperature_2m_max") or [] if isinstance(v, (int, float))]
    lows = [v for v in daily.get("temperature_2m_min") or [] if isinstance(v, (int, float))]
    rain = [v for v in daily.get("precipitation_probability_max") or [] if isinstance(v, (int, float))]
    codes = set(daily.get("weather_code") or [])
    items = [f"{nights + 1} sets of underwear and socks", "toiletries", "phone charger and power bank", "medication"]
    notes = []
    if highs:
        top, bottom = max(highs), min(lows) if lows else min(highs)
        if top <= 5:
            items += ["warm coat", "hat, gloves and scarf", "thermal layers"]
            notes.append("cold")
        elif top <= 15:
            items += ["jacket or sweater", "long trousers"]
            notes.append("cool")
        elif top >= 26:
            items += ["light t-shirts", "shorts or a skirt", "sun hat"]
            notes.append("hot")
        else:
            items += ["t-shirts and a light layer", "comfortable trousers"]
            notes.append("mild")
        if max(rain or [0]) >= 40 or codes & _WET_CODES:
            items += ["umbrella or rain jacket"]
            notes.append("some rain is likely")
        if codes & _SNOW_CODES:
            items += ["waterproof boots"]
        weather_text = f"It will be about {round(bottom)} to {round(top)} degrees, {', '.join(notes)}"
    else:
        weather_text = "I could not get the forecast, so pack for the season"
    low = (trip or "").lower()
    extra = []
    if re.search(r"beach|sea|swim|pool", low):
        extra += ["swimwear", "sunscreen", "towel"]
    if re.search(r"hike|hiking|mountain|trail", low):
        extra += ["broken-in boots", "water bottle", "rain shell"]
    if re.search(r"business|work|conference|meeting", low):
        extra += ["one smart outfit", "laptop and charger"]
    if re.search(r"camp|camping|tent", low):
        extra += ["tent", "sleeping bag", "headlamp"]
    text = f"For {nights} nights in {name}, pack " + ", ".join(items) + "."
    if extra:
        text += " Add " + ", ".join(extra) + "."
    return text + " " + weather_text


_N_PLUGS = {
    "US": ("A and B", 120, 60), "CA": ("A and B", 120, 60), "MX": ("A and B", 127, 60),
    "JP": ("A and B", 100, "50 or 60"), "GB": ("G", 230, 50),
    "IE": ("G", 230, 50), "FR": ("C and E", 230, 50), "DE": ("C and F", 230, 50),
    "ES": ("C and F", 230, 50), "IT": ("C, F and L", 230, 50), "PT": ("C and F", 230, 50),
    "NL": ("C and F", 230, 50), "BE": ("C and E", 230, 50), "LU": ("C and F", 230, 50),
    "AT": ("C and F", 230, 50), "CH": ("C and J", 230, 50), "DK": ("C and K", 230, 50),
    "SE": ("C and F", 230, 50), "NO": ("C and F", 230, 50), "FI": ("C and F", 230, 50),
    "IS": ("C and F", 230, 50), "PL": ("C and E", 230, 50), "CZ": ("C and E", 230, 50),
    "SK": ("C and E", 230, 50), "HU": ("C and F", 230, 50), "SI": ("C and F", 230, 50),
    "HR": ("C and F", 230, 50), "RS": ("C and F", 230, 50), "RO": ("C and F", 230, 50),
    "BG": ("C and F", 230, 50), "GR": ("C and F", 230, 50), "TR": ("C and F", 230, 50),
    "UA": ("C and F", 230, 50), "EE": ("C and F", 230, 50), "LV": ("C and F", 230, 50),
    "LT": ("C and F", 230, 50), "RU": ("C and F", 220, 50), "IL": ("C and H", 230, 50),
    "AE": ("C and G", 230, 50), "SA": ("C and G", 230, 60), "ZA": ("C, M and N", 230, 50),
    "IN": ("C, D and M", 230, 50), "PK": ("C and D", 230, 50), "CN": ("A, C and I", 220, 50),
    "HK": ("G and D", 220, 50), "SG": ("C and G", 230, 50), "MY": ("A, C and G", 240, 50),
    "TH": ("A, B and C", 230, 50), "VN": ("A, C and G", 220, 50), "ID": ("C and F", 230, 50),
    "PH": ("A, B and C", 220, 60), "KR": ("C and F", 220, 60), "TW": ("A and B", 110, 60),
    "AU": ("I", 230, 50), "NZ": ("I", 230, 50), "BR": ("C and N", "127 and 220", 60),
    "AR": ("C and I", 220, 50), "CL": ("C and L", 220, 50), "CO": ("A and B", 110, 60),
    "PE": ("A and C", 220, 60), "EG": ("C and F", 220, 50), "KE": ("G", 240, 50),
    "NG": ("D and G", 230, 50), "MA": ("C and E", 220, 50), "TN": ("C and E", 230, 50),
    "CY": ("G", 230, 50), "MT": ("G", 230, 50),
}


def power_plug(country: str = "") -> str:
    """Plug type, voltage and frequency for a country."""
    code = _country_code(country)
    if not code:
        return f"I do not know the country {country}"
    entry = _N_PLUGS.get(code)
    if not entry:
        return (f"I do not have the socket details for {code}. Most of Europe uses C or F sockets at "
                "230 volts and 50 hertz")
    plugs, volts, hertz = entry
    return (f"{code} uses type {plugs} sockets, {volts} volts and {hertz} hertz. "
            "Check your charger labels before plugging anything in")


# ---- journal, review and school ---------------------------------------------
def log_journal(entry: str = "") -> str:
    """Write a dated journal entry."""
    text = " ".join((entry or "").split())
    if not text:
        return "Tell me what to write in your journal"
    with _DATA_LOCK:
        data = _data_load()
        items = [e for e in data.get("journal", []) if isinstance(e, dict)]
        items.append({"time": time.time(), "text": text[:2000]})
        data["journal"] = items[-3000:]
        _data_save(data)
    stamp = datetime.now()
    return f"Saved to your journal for {WEEKDAYS[stamp.weekday()]}, {MONTHS[stamp.month - 1]} {stamp.day}"


def read_journal(period: str = "today") -> str:
    """Read back journal entries for a day, a week or everything."""
    low = (period or "today").lower()
    today = date.today()
    if "last week" in low:
        start = today - timedelta(days=today.weekday() + 7)
        end, label = start + timedelta(days=6), "last week"
    elif "week" in low:
        start, end, label = today - timedelta(days=today.weekday()), today, "this week"
    elif "month" in low:
        start, end, label = today.replace(day=1), today, "this month"
    elif re.search(r"\ball\b|everything|ever", low):
        start, end, label = date.min, today, "your journal"
    else:
        d = _n_date(low) or today
        start = end = d
        label = "today" if d == today else "yesterday" if d == today - timedelta(days=1) else _fmt_date(d)
    with _DATA_LOCK:
        entries = [e for e in _data_load().get("journal", []) if isinstance(e, dict) and e.get("text")]
    found = []
    for entry in entries:
        try:
            when = date.fromtimestamp(float(entry["time"]))
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if start <= when <= end:
            found.append((when, str(entry["text"])))
    if not found:
        return f"Nothing in your journal for {label}"
    found.sort(key=lambda pair: pair[0])
    shown = found[-5:]
    parts = []
    for when, text in shown:
        prefix = "" if start == end else f"{WEEKDAYS[when.weekday()]}: "
        parts.append(prefix + text)
    text = f"{label.capitalize()}: " + "; ".join(parts)
    if len(found) > len(shown):
        text += f" And {len(found) - len(shown)} older entries"
    return text


def weekly_review() -> str:
    """A spoken summary of the last seven days."""
    today = date.today()
    cutoff = today - timedelta(days=6)
    with _DATA_LOCK:
        data = _data_load()
    entries = [e for e in data.get("journal", []) if isinstance(e, dict)]
    journal = 0
    for entry in entries:
        try:
            if date.fromtimestamp(float(entry["time"])) >= cutoff:
                journal += 1
        except (KeyError, TypeError, ValueError, OSError):
            continue
    expenses = []
    for item in data.get("expenses", []):
        try:
            when = date.fromtimestamp(float(item["time"]))
        except (KeyError, TypeError, ValueError, OSError):
            continue
        if when >= cutoff:
            expenses.append(item)
    moods = []
    for item in data.get("moods", []):
        try:
            if date.fromisoformat(item["d"]) >= cutoff:
                moods.append(float(item["m"]))
        except (KeyError, TypeError, ValueError):
            continue
    habits = data.get("habits") if isinstance(data.get("habits"), dict) else {}
    counted = []
    for name, log in habits.items():
        total = sum(x.get("n", 0) for x in log if isinstance(x, dict)
                    and str(x.get("d", "")) >= cutoff.isoformat())
        if total:
            counted.append((name, total))
    parts = []
    parts.append(f"you wrote {journal} journal {'entry' if journal == 1 else 'entries'}"
                 if journal else "no journal entries")
    if expenses:
        total = sum(float(e.get("amount", 0)) for e in expenses)
        by_category = {}
        for item in expenses:
            by_category[item.get("category", "other")] = by_category.get(item.get("category", "other"), 0) + float(item.get("amount", 0))
        top = max(by_category.items(), key=lambda pair: pair[1])
        parts.append(f"you spent {_spent(total)}, most of it on {top[0]}")
    if counted:
        counted.sort(key=lambda pair: pair[1], reverse=True)
        parts.append("counted " + ", ".join(f"{_num(v)} {name}" for name, v in counted[:3]))
    if moods:
        parts.append(f"your mood averaged {_num(round(sum(moods) / len(moods), 1))} out of 10")
    todo = data.get("lists", {}).get("todo") or []
    if todo:
        parts.append(f"{len(todo)} things are still on your to do list")
    if len(parts) == 1 and not journal and not expenses and not counted and not moods and not todo:
        return "Nothing has been logged this week yet"
    return "Here is your week: " + "; ".join(parts)


def grade_needed(current: str = "", target: str = "", final_weight: str = "") -> str:
    """The final exam score needed to reach a target grade."""
    have = _first_float(current)
    want = _first_float(target)
    weight = _first_float(final_weight)
    if have is None:
        return "Tell me your current grade as a percentage"
    if want is None:
        return "Tell me the grade you want, as a percentage"
    if weight is None or not 0 < weight <= 100:
        return "Tell me how much the final is worth, like 30 percent"
    portion = weight / 100
    needed = (want - have * (1 - portion)) / portion
    if needed <= 0:
        return f"You already have {_num(round(have, 1))} percent, so {_num(round(want, 1))} is safe even with a zero"
    if needed > 100:
        best = have * (1 - portion) + 100 * portion
        return (f"You would need {_num(round(needed, 1))} percent on the final, which is not possible. "
                f"The best you can finish with is {_num(round(best, 1))} percent")
    return (f"With {_num(round(have, 1))} percent now and a final worth {_num(round(weight))} percent, "
            f"you need {_num(round(needed, 1))} percent on the final for {_num(round(want, 1))} overall")


# ---- text and code helpers --------------------------------------------------
def json_format(text: str = "") -> str:
    """Check whether a piece of JSON is valid and describe its shape."""
    raw = (text or "").strip()
    if not raw:
        return "Paste the JSON and I will check it"
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        message = str(exc)
        position = re.search(r"line (\d+) column (\d+)", message)
        where = f" at line {position.group(1)}, column {position.group(2)}" if position else ""
        reason = message.split(":")[0]
        return f"That is not valid JSON: {reason.lower()}{where}"
    pretty = json.dumps(parsed, indent=2, ensure_ascii=False)
    kind = "an object" if isinstance(parsed, dict) else "a list" if isinstance(parsed, list) else \
        "a string" if isinstance(parsed, str) else \
        "a number" if isinstance(parsed, (int, float)) and not isinstance(parsed, bool) else \
        "true" if parsed is True else "false" if parsed is False else "null"
    text_out = f"Valid JSON: {kind}"
    if isinstance(parsed, dict):
        text_out += f" with {len(parsed)} keys"
    elif isinstance(parsed, list):
        text_out += f" with {len(parsed)} items"
    if pretty != raw:
        text_out += f". Pretty printed it is {len(pretty)} characters"
    return text_out


def regex_test(pattern: str = "", text: str = "") -> str:
    """Test a regular expression against a text."""
    raw = (pattern or "").strip()
    subject = (text or "")[:5000]
    if not raw:
        return "Tell me the regular expression"
    if len(raw) > 200:
        return "That pattern is too long for me to test safely"
    if not subject:
        return "Tell me the text to test"
    try:
        compiled = re.compile(raw)
    except re.error as exc:
        return f"That pattern does not compile: {exc}"
    found = compiled.findall(subject)
    if not found:
        return "That pattern does not match the text"
    if isinstance(found[0], tuple):
        rendered = [" / ".join(str(p) for p in match).strip(" /") for match in found[:3]]
    else:
        rendered = [str(match) for match in found[:3]]
    text_out = (f"{'One match' if len(found) == 1 else _num(len(found)) + ' matches'}: "
                + "; ".join(rendered))
    if len(found) > 3:
        text_out += f"; and {len(found) - 3} more"
    return text_out


def jwt_decode(token: str = "") -> str:
    """Read the header and claims of a JWT without verifying it."""
    raw = re.sub(r"^bearer\s+", "", (token or "").strip(), flags=re.I)
    parts = raw.split(".")
    if len(parts) != 3:
        return "That does not look like a JWT. It should have three parts separated by dots"

    def decode(part):
        padded = part + "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))

    try:
        header, payload = decode(parts[0]), decode(parts[1])
    except (ValueError, UnicodeDecodeError, TypeError):
        return "I could not decode that token"
    bits = [f"signed with {header.get('alg', 'an unknown algorithm')}"]
    for key, label in (("iss", "issuer"), ("sub", "subject"), ("aud", "audience")):
        if payload.get(key):
            bits.append(f"{label} {payload[key]}")
    for key, label in (("iat", "issued"), ("nbf", "valid from"), ("exp", "expires")):
        if isinstance(payload.get(key), (int, float)):
            try:
                when = datetime.fromtimestamp(payload[key], timezone.utc).strftime("%B %d, %Y")
                bits.append(f"{label} {when}")
            except (ValueError, OSError, OverflowError):
                continue
    if isinstance(payload.get("exp"), (int, float)) and payload["exp"] < time.time():
        bits.append("it has already expired")
    return ("The token is " + ", ".join(bits) +
            ". Nothing was verified, so do not trust it for anything important")


def text_diff(first: str = "", second: str = "") -> str:
    """What changed between two pieces of text."""
    a, b = " ".join((first or "").split())[:20000], " ".join((second or "").split())[:20000]
    if not a and not b:
        return "Give me two texts to compare"
    if a == b:
        return "The two texts are identical"
    words_a, words_b = a.split(), b.split()
    matcher = difflib.SequenceMatcher(None, words_a, words_b)
    added, removed = [], []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            added.extend(words_b[j1:j2])
        if tag in ("replace", "delete"):
            removed.extend(words_a[i1:i2])
    limit = 12
    pieces = []
    if removed:
        pieces.append("removed " + " ".join(removed[:limit]) + (" ..." if len(removed) > limit else ""))
    if added:
        pieces.append("added " + " ".join(added[:limit]) + (" ..." if len(added) > limit else ""))
    return "The second text " + " and ".join(pieces) if pieces else "The wording changed"


# ---- fun --------------------------------------------------------------------
def rock_paper_scissors(choice: str = "") -> str:
    """Play rock, paper, scissors against Kate."""
    low = re.sub(r"[^a-z]", "", (choice or "").lower())
    picked = {"rock": "rock", "stone": "rock", "paper": "paper", "scissors": "scissors",
              "scissor": "scissors", "r": "rock", "p": "paper", "s": "scissors"}.get(low)
    if not picked:
        return "Pick rock, paper or scissors"
    kate = random.choice(("rock", "paper", "scissors"))
    beats = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
    if kate == picked:
        result = "That is a draw"
    elif beats[picked] == kate:
        result = "You win"
    else:
        result = "I win"
    return f"You picked {picked}, I picked {kate}. {result}"


_N_FORTUNES = (
    "A small step today saves a long walk tomorrow",
    "The answer you need will arrive when you stop refreshing",
    "Someone is quietly rooting for you",
    "Better to ask the question than to keep guessing",
    "Your next good idea is closer than it feels",
    "A tidy desk is nice, but a finished thing is better",
    "You will hear from someone you have been thinking about",
    "Say yes to the thing that scares you a little",
    "The detour is part of the route",
    "Rest is not a reward, it is part of the work",
    "An old friend will surprise you this month",
    "What you practice in private will show up in public",
    "Do the boring part first and the day opens up",
    "A number you are worried about is smaller than you think",
    "Keep the receipt, and keep the promise",
    "Luck likes people who answer their messages",
    "You are allowed to change your mind",
    "The right words will come at the wrong time, and that is fine",
    "Plant the thing now and water it on Thursday",
    "Someone will notice the effort you thought was invisible",
    "A shortcut you skip today is a problem you skip tomorrow",
    "Your patience is about to pay out",
    "Choose the option you would defend to a friend",
    "The best time to start was earlier, the second best is now",
    "Good news travels slower than gossip, but it lasts longer",
)


def fortune_cookie() -> str:
    """A short fortune from a local list."""
    return "Your fortune: " + random.choice(_N_FORTUNES)


_N_MAJORS = (
    ("The Fool", "a fresh start, curiosity and a leap of faith", "hesitation, or a leap taken too soon"),
    ("The Magician", "skill, willpower and the tools already in your hands", "scattered effort or a trick"),
    ("The High Priestess", "intuition, secrets and listening before speaking", "ignoring a gut feeling"),
    ("The Empress", "care, growth and comfort", "neglect or giving too much"),
    ("The Emperor", "structure, boundaries and steady authority", "control or rigidity"),
    ("The Hierophant", "tradition, learning and good advice", "breaking a rule that needed breaking"),
    ("The Lovers", "a real choice, honesty and connection", "a values mismatch or indecision"),
    ("The Chariot", "momentum, discipline and a clear direction", "stalling or forcing the pace"),
    ("Strength", "quiet courage and patience with yourself", "doubt or burnout"),
    ("The Hermit", "solitude, reflection and one honest question", "isolation or avoiding the answer"),
    ("Wheel of Fortune", "a turning point and timing you cannot control", "resisting a change that is already here"),
    ("Justice", "fairness, truth and consequences", "a bias or an unfinished reckoning"),
    ("The Hanged Man", "a pause that changes the view", "waiting for no reason"),
    ("Death", "an ending that makes room for something else", "holding on past its time"),
    ("Temperance", "balance, patience and a careful mix", "excess or impatience"),
    ("The Devil", "a habit or bargain that has too much power", "breaking free from it"),
    ("The Tower", "a sudden truth that clears the ground", "a shake-up avoided too long"),
    ("The Star", "hope, recovery and a quiet sense of direction", "discouragement"),
    ("The Moon", "uncertainty, dreams and things half seen", "confusion clearing"),
    ("The Sun", "clarity, warmth and a good result", "a delay in the good news"),
    ("Judgement", "an honest reckoning and a second chance", "self-doubt or dodging the call"),
    ("The World", "completion, wholeness and a trip well taken", "loose ends still to tie"),
)

_N_SUITS = {"wands": "work, energy and ambition", "cups": "feelings, relationships and intuition",
            "swords": "thought, words and conflict", "pentacles": "money, home and the body"}
_N_RANKS = {"ace": "a beginning", "two": "a choice", "three": "early growth", "four": "a foundation",
            "five": "friction", "six": "small progress", "seven": "a test", "eight": "steady effort",
            "nine": "near completion", "ten": "a conclusion", "page": "a message", "knight": "movement",
            "queen": "care and judgement", "king": "mastery"}


def tarot_card(question: str = "") -> str:
    """Draw one tarot card, upright or reversed."""
    reversed_flag = random.random() < 0.4
    if random.random() < 0.28:   # 22 of the 78 cards are major arcana
        name, upright, downside = random.choice(_N_MAJORS)
        meaning = downside if reversed_flag else upright
    else:
        suit, rank = random.choice(tuple(_N_SUITS)), random.choice(tuple(_N_RANKS))
        name = f"{rank.title()} of {suit.title()}"
        meaning = (f"the {_N_RANKS[rank]} in {_N_SUITS[suit]} needs a second look" if reversed_flag
                   else f"{_N_RANKS[rank]} in {_N_SUITS[suit]}")
    card = (name if name.lower().startswith("the ") else f"The {name}") + \
        (", reversed" if reversed_flag else "")
    text = f"{card}. {meaning.capitalize()}"
    asked = " ".join((question or "").split())
    if asked:
        text += f". For your question about {asked[:120]}, that is the theme to sit with"
    return text


_N_LOTTERIES = {
    "eurojackpot": (5, 50, 2, 10, "euro numbers"),
    "euromillions": (5, 50, 2, 12, "lucky stars"),
    "powerball": (5, 69, 1, 26, "the powerball"),
    "megamillions": (5, 70, 1, 25, "the mega ball"),
    "mega millions": (5, 70, 1, 25, "the mega ball"),
    "lottery": (6, 49, 0, 0, ""),
    "lotto": (6, 49, 0, 0, ""),
    "649": (6, 49, 0, 0, ""),
}


def lottery_numbers(game: str = "eurojackpot") -> str:
    """Random lottery numbers for a named game."""
    low = " ".join((game or "eurojackpot").lower().split())
    custom = re.search(r"\b(\d+)\s*(?:from|/)\s*(\d+)\b", low)
    if custom:
        numbers, total_main = int(custom.group(1)), int(custom.group(2))
        extra, total_extra, extra_label = 0, 0, ""
        label = f"{numbers} from {total_main}"
    else:
        key = next((name for name in _N_LOTTERIES if name in low), "eurojackpot")
        numbers, total_main, extra, total_extra, extra_label = _N_LOTTERIES[key]
        label = "Eurojackpot" if key == "eurojackpot" else key.title()
    if not 1 <= numbers <= total_main or extra > total_extra:
        return "Tell me the game, like Eurojackpot, Powerball or 6 from 49"
    drawn = sorted(random.sample(range(1, total_main + 1), numbers))
    text = f"{label}: " + ", ".join(str(n) for n in drawn)
    if extra:
        bonus = sorted(random.sample(range(1, total_extra + 1), extra))
        text += f", and {extra_label} " + " and ".join(str(n) for n in bonus)
    return text + ". Good luck"


# =============================================================================
# NEWEST TOOLS (50 MORE): weather and outdoors, home and garden, kitchen,
# health, travel, tech, text, fun, music and school. All keyless or plain
# Python, and every result is written to be spoken.
# =============================================================================
def _n_area_m2(text):
    """An area in square metres from '20 square meters' or '4 by 5 meters'."""
    low = str(text or "").lower()
    values = _floats(low)
    if not values:
        return None
    if re.search(r"\b(square|sq)\b|m2|m²", low):
        return values[0]
    factor = 0.092903 if re.search(r"\b(ft|feet|foot)\b|'", low) else 1.0
    if len(values) >= 2 and re.search(r"\b(by|x|×)\b", low):
        return values[0] * values[1] * factor * factor
    return values[0] * factor * factor


def _n_unit_kind(text):
    """The length unit in a phrase, as a short code."""
    low = str(text or "").lower()
    if re.search(r"\bmm\b|millimet", low):
        return "mm"
    if re.search(r"\bcm\b|centimet", low):
        return "cm"
    if re.search(r"\bkm\b|kilomet", low):
        return "km"
    if re.search(r"\b(ft|feet|foot)\b|'", low):
        return "ft"
    if re.search(r"\b(in|inch|inches)\b|\"", low):
        return "in"
    if re.search(r"\bm\b|metre|meter", low):
        return "m"
    return ""


def _n_len_m(text, default=None):
    """A length in metres, defaulting to metres when no unit is given."""
    values = _floats(text)
    if not values:
        return default
    value = values[0]
    return {"mm": value / 1000, "cm": value / 100, "km": value * 1000,
            "ft": value * 0.3048, "in": value * 0.0254}.get(_n_unit_kind(text), value)


def _n_cm(text, default=None):
    """A length in centimetres."""
    value = _first_float(text)
    if value is None:
        return default
    return {"mm": value / 10, "cm": value, "km": value * 100000,
            "ft": value * 30.48, "in": value * 2.54, "m": value * 100}.get(_n_unit_kind(text), value)


def _n_inches(text):
    """A length in inches."""
    value = _first_float(text)
    if value is None:
        return None
    return {"mm": value / 25.4, "cm": value / 2.54, "km": value * 39370.1,
            "ft": value * 12, "m": value * 39.3701}.get(_n_unit_kind(text), value)


def _n_feet(text):
    """A length in feet, defaulting to feet when no unit is given."""
    value = _first_float(text)
    if value is None:
        return None
    return {"mm": value / 304.8, "cm": value / 30.48, "km": value * 3280.84,
            "in": value / 12, "m": value * 3.28084}.get(_n_unit_kind(text), value)


def _n_kg(text):
    """A weight in kilograms."""
    low = str(text or "").lower()
    value = _first_float(text)
    if value is None:
        return None
    if re.search(r"\b(lb|lbs|pound)", low):
        return value * 0.453592
    if re.search(r"\b(kg|kilo)", low):
        return value
    if re.search(r"\b(g|gram)", low):
        return value / 1000
    return value


# ---- weather and outdoors ---------------------------------------------------
def snow_report(location: str = "", day: str = "today") -> str:
    """Expected snowfall and snow depth for today or tomorrow."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    target = date.today() + timedelta(days=1 if "tomorrow" in (day or "").lower() else 0)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 3,
                 "daily": "snowfall_sum,precipitation_sum,temperature_2m_max,temperature_2m_min",
                 "hourly": "snow_depth"})
    daily = (data or {}).get("daily") or {}
    hourly = (data or {}).get("hourly") or {}
    times = daily.get("time") or []
    if target.isoformat() not in times:
        return "Sorry, I could not get the snow forecast"
    index = times.index(target.isoformat())
    try:
        new_snow = daily.get("snowfall_sum", [0] * len(times))[index] or 0
        depth_values = [hourly["snow_depth"][i] for i, stamp in enumerate(hourly.get("time") or [])
                        if str(stamp).startswith(target.isoformat())
                        and hourly.get("snow_depth") and hourly["snow_depth"][i] is not None]
        depth = (max(depth_values) if depth_values else 0) * 100
    except (IndexError, TypeError, ValueError):
        return "Sorry, I could not read the snow forecast"
    when = "tomorrow" if target != date.today() else "today"
    if new_snow < 0.1 and depth < 1:
        return f"No snow expected in {_n_place_name(place)} {when}"
    text = f"{when.capitalize()} in {_n_place_name(place)}"
    if new_snow >= 0.1:
        text += f", about {_num(round(new_snow, 1))} centimeters of new snow"
    if depth >= 1:
        text += f", with {_num(round(depth))} centimeters already on the ground"
    return text


def driving_conditions(location: str = "", hours: str = "6") -> str:
    """Visibility, rain, wind and ice risk for the next hours."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    try:
        span = max(1, min(12, int(re.search(r"\d+", str(hours or "6")).group())))
    except (AttributeError, ValueError):
        span = 6
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 2,
                 "hourly": "visibility,precipitation,weather_code,temperature_2m,wind_speed_10m"})
    hourly = (data or {}).get("hourly") or {}
    times = hourly.get("time") or []
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    rows = [i for i, stamp in enumerate(times) if datetime.fromisoformat(stamp) >= now][:span]
    if not rows:
        return "Sorry, I could not get the driving conditions"

    def values(key, default=0.0):
        column = hourly.get(key) or []
        return [column[i] for i in rows if i < len(column) and column[i] is not None] or [default]

    visibility = min(values("visibility", 10000))
    rain = max(values("precipitation", 0.0))
    wind = max(values("wind_speed_10m", 0.0))
    cold = min(values("temperature_2m", 10.0))
    codes = values("weather_code", 0)
    text = f"for the next {span} hours around {_n_place_name(place)}"
    if visibility < 500:
        text += ", visibility is very poor, under 500 meters"
    elif visibility < 2000:
        text += f", visibility is down to about {_num(round(visibility / 1000, 1))} kilometers"
    else:
        text += ", visibility is good"
    if rain >= 0.5:
        text += f", with up to {_num(round(rain, 1))} millimeters of precipitation an hour"
    if cold <= 2 and rain >= 0.1:
        text += ", so watch for ice on the roads"
    elif cold <= 0:
        text += ", and it is below freezing"
    if wind >= 50:
        text += f", strong wind up to {_num(round(wind))} kilometers per hour"
    if any(code in (45, 48) for code in codes):
        text += ", with fog"
    return text


def surf_report(location: str = "") -> str:
    """Wave height, period, direction and sea temperature."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://marine-api.open-meteo.com/v1/marine",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "current": "wave_height,wave_period,wave_direction,sea_surface_temperature"})
    current = (data or {}).get("current") or {}
    height = current.get("wave_height")
    if height is None:
        return f"I have no sea data for {_n_place_name(place)}"
    text = f"waves in {_n_place_name(place)} are about {_num(round(height, 1))} meters"
    period = current.get("wave_period")
    if period:
        text += f" every {_num(round(period))} seconds"
    direction = current.get("wave_direction")
    if direction is not None:
        text += f", coming from the {_n_compass(direction)}"
    temp = current.get("sea_surface_temperature")
    if temp is not None:
        text += f", water temperature {_num(round(temp))} degrees Celsius"
    return text


def frost_risk(location: str = "") -> str:
    """Overnight low and whether frost is likely."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 3,
                 "daily": "temperature_2m_min,temperature_2m_max,precipitation_sum,wind_speed_10m_max"})
    daily = (data or {}).get("daily") or {}
    times = daily.get("time") or []
    if len(times) < 2:
        return "Sorry, I could not get the overnight temperature"
    try:
        low = daily["temperature_2m_min"][1]
        high = daily["temperature_2m_max"][1]
    except (KeyError, IndexError, TypeError):
        return "Sorry, I could not read the overnight temperature"
    if low is None:
        return "Sorry, I could not get the overnight temperature"
    if low <= 0:
        return (f"a hard frost is likely in {_n_place_name(place)} tonight, down to {_num(round(low))} degrees, "
                "cover tender plants or bring them inside")
    if low <= 2:
        return (f"frost is possible in {_n_place_name(place)} tonight, down to {_num(round(low))} degrees, "
                "protect anything sensitive")
    text = f"no frost expected in {_n_place_name(place)} tonight, the low is about {_num(round(low))} degrees"
    if high is not None:
        text += f" and the day reaches {_num(round(high))}"
    return text


def plant_water(location: str = "") -> str:
    """Whether the garden needs watering from recent and forecast rain."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "past_days": 3, "forecast_days": 3,
                 "daily": "precipitation_sum,et0_fao_evapotranspiration,temperature_2m_max"})
    daily = (data or {}).get("daily") or {}
    times = daily.get("time") or []
    rain = daily.get("precipitation_sum") or []
    et0 = daily.get("et0_fao_evapotranspiration") or []
    if not rain:
        return "Sorry, I could not get the rain forecast"
    today = date.today().isoformat()
    past = [rain[i] for i, stamp in enumerate(times) if stamp < today and i < len(rain) and rain[i] is not None]
    future = [rain[i] for i, stamp in enumerate(times) if stamp >= today and i < len(rain) and rain[i] is not None]
    recent = sum(past[-3:])
    coming = sum(future[:2])
    loss = sum(value for value in et0 if value is not None)
    if coming >= 5:
        return (f"no need to water in {_n_place_name(place)}, about {_num(round(coming, 1))} millimeters of rain "
                "is coming in the next two days")
    if recent >= 10:
        return (f"the garden in {_n_place_name(place)} got about {_num(round(recent, 1))} millimeters of rain "
                "in the last three days, so it can wait")
    if loss and recent + coming < loss * 0.5:
        return (f"the garden in {_n_place_name(place)} is probably dry, only {_num(round(recent + coming, 1))} "
                f"millimeters of rain against about {_num(round(loss, 1))} millimeters of evaporation, "
                "water deeply in the morning")
    return (f"a light watering may help in {_n_place_name(place)}, about {_num(round(recent + coming, 1))} "
            "millimeters of rain recently and coming")


def laundry_drying(location: str = "") -> str:
    """Whether laundry will dry outside today."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 1,
                 "hourly": "temperature_2m,relative_humidity_2m,wind_speed_10m,"
                           "precipitation_probability,precipitation"})
    hourly = (data or {}).get("hourly") or {}
    times = hourly.get("time") or []
    rows = [i for i, stamp in enumerate(times) if 8 <= datetime.fromisoformat(stamp).hour <= 19]
    if not rows:
        return "Sorry, I could not get the drying weather"

    def average(key, default=0.0):
        column = hourly.get(key) or []
        found = [column[i] for i in rows if i < len(column) and column[i] is not None]
        return sum(found) / len(found) if found else default

    temp = average("temperature_2m", 15)
    humidity = average("relative_humidity_2m", 60)
    wind = average("wind_speed_10m", 10)
    rain = max([hourly.get("precipitation_probability", [0] * len(times))[i] or 0 for i in rows] or [0])
    wet = max([hourly.get("precipitation", [0] * len(times))[i] or 0 for i in rows] or [0])
    reasons = []
    if rain >= 40 or wet >= 0.2:
        reasons.append("rain is likely")
    if humidity >= 80:
        reasons.append("the air is damp")
    if temp < 12:
        reasons.append("it is cool")
    if wind < 6:
        reasons.append("there is little wind")
    if len(reasons) >= 2 or rain >= 60:
        return f"better dry laundry inside in {_n_place_name(place)} today, " + ", ".join(reasons)
    if reasons:
        return f"laundry will dry slowly outside in {_n_place_name(place)} today, " + ", ".join(reasons)
    return (f"good drying weather in {_n_place_name(place)} today, about {_num(round(temp))} degrees, "
            f"wind {_num(round(wind))} kilometers per hour and humidity {_num(round(humidity))} percent")


def stargazing_conditions(location: str = "") -> str:
    """Cloud cover, moon brightness and the dark window tonight."""
    place = _geocode(location)
    if not place:
        return _no_place(location)
    data = _get("https://api.open-meteo.com/v1/forecast",
                {"latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
                 "forecast_days": 2, "daily": "sunrise,sunset",
                 "hourly": "cloud_cover,precipitation_probability"})
    daily = (data or {}).get("daily") or {}
    hourly = (data or {}).get("hourly") or {}
    try:
        sunset = datetime.fromisoformat(daily["sunset"][0])
        sunrise = datetime.fromisoformat(daily["sunrise"][1])
    except (KeyError, IndexError, TypeError, ValueError):
        return "Sorry, I could not get tonight's sky"
    times = hourly.get("time") or []
    rows = [i for i, stamp in enumerate(times) if sunset <= datetime.fromisoformat(stamp) <= sunrise]
    if not rows:
        return "Sorry, I could not get tonight's cloud cover"
    clouds = [hourly.get("cloud_cover", [0] * len(times))[i] for i in rows
              if hourly.get("cloud_cover") and hourly["cloud_cover"][i] is not None]
    rain = [hourly.get("precipitation_probability", [0] * len(times))[i] for i in rows
            if hourly.get("precipitation_probability") and hourly["precipitation_probability"][i] is not None]
    cover = sum(clouds) / len(clouds) if clouds else 0
    chance = max(rain) if rain else 0
    phase, lit = _n_moon_now()
    if cover <= 25 and chance <= 20:
        quality = "good"
    elif cover <= 60 and chance <= 40:
        quality = "mixed"
    else:
        quality = "poor"
    text = (f"tonight in {_n_place_name(place)} looks {quality}, average cloud cover {_num(round(cover))} percent "
            f"and a {phase} about {lit} percent lit")
    if chance >= 30:
        text += f", with a {_num(round(chance))} percent chance of rain"
    if quality == "good" and lit >= 60:
        text += ", the bright moon will wash out faint stars"
    elif quality == "good":
        text += ", a good night for the constellations"
    return text


_CONSTELLATIONS = {
    "orion": ("Orion", "December to February", "Betelgeuse and Rigel",
              "look for three evenly spaced stars in a short line, the belt"),
    "ursa major": ("Ursa Major", "March to June", "Alioth",
                   "the Big Dipper is part of it, and its two end stars point to Polaris"),
    "ursa minor": ("Ursa Minor", "all year from the north", "Polaris",
                   "Polaris sits almost exactly above the north"),
    "cassiopeia": ("Cassiopeia", "September to January", "Schedar", "look for a bright W or M shape"),
    "cygnus": ("Cygnus", "June to October", "Deneb", "the Northern Cross lies along the Milky Way"),
    "lyra": ("Lyra", "June to October", "Vega", "Vega is one corner of the Summer Triangle"),
    "aquila": ("Aquila", "July to October", "Altair", "Altair is the southern corner of the Summer Triangle"),
    "scorpius": ("Scorpius", "June to August", "Antares", "a curved tail of stars near the southern horizon"),
    "sagittarius": ("Sagittarius", "July to September", "Kaus Australis",
                    "the Teapot shape points toward the Milky Way core"),
    "leo": ("Leo", "March to May", "Regulus", "look for a backwards question mark, the Sickle"),
    "taurus": ("Taurus", "November to February", "Aldebaran",
               "the V-shaped face of the bull, with the Pleiades nearby"),
    "gemini": ("Gemini", "December to March", "Pollux", "two bright twins, Castor and Pollux"),
    "canis major": ("Canis Major", "December to March", "Sirius", "Sirius is the brightest star in the night sky"),
    "canis minor": ("Canis Minor", "January to March", "Procyon", "a small pair with bright Procyon"),
    "auriga": ("Auriga", "December to April", "Capella", "a pentagon shape high in the winter sky"),
    "perseus": ("Perseus", "November to February", "Mirfak",
                "a curve of stars, and the radiant of the Perseids"),
    "andromeda": ("Andromeda", "September to December", "Alpheratz",
                  "the Andromeda Galaxy is a faint smudge nearby"),
    "pegasus": ("Pegasus", "September to December", "Enif", "the Great Square of Pegasus is easy to spot"),
    "crux": ("Crux", "March to June in the south", "Acrux", "the Southern Cross points toward the south pole"),
    "centaurus": ("Centaurus", "March to June in the south", "Rigil Kentaurus",
                  "the closest star system, Alpha Centauri, is here"),
    "carina": ("Carina", "January to April in the south", "Canopus",
               "Canopus is the second brightest star in the sky"),
    "bootes": ("Bootes", "April to August", "Arcturus", "follow the arc of the Big Dipper handle to Arcturus"),
    "virgo": ("Virgo", "March to June", "Spica", "Spica is a bright blue-white star"),
    "libra": ("Libra", "April to July", "Zubeneschamali", "a faint pair of scales between Virgo and Scorpius"),
    "capricornus": ("Capricornus", "August to October", "Deneb Algedi", "a faint triangle in the southern sky"),
    "aquarius": ("Aquarius", "August to November", "Sadalsuud", "a faint water bearer near the Great Square"),
    "pisces": ("Pisces", "September to January", "Eta Piscium", "a faint pair of fish tied together"),
    "aries": ("Aries", "September to December", "Hamal", "a small bent line of three stars"),
    "cancer": ("Cancer", "January to April", "Tarf", "the Beehive Cluster is a faint patch inside it"),
}


def constellation_info(name: str = "") -> str:
    """Facts, brightest star and best months for a constellation."""
    key = " ".join(str(name or "").lower().replace("the ", " ").split())
    if not key:
        return "Tell me which constellation, like Orion"
    found = next((value for name_key, value in _CONSTELLATIONS.items()
                  if key in name_key or name_key in key), None)
    if not found:
        return f"I do not know the constellation {name}"
    title, months, star, tip = found
    return f"{title} is best seen in {months}, its brightest star is {star}, {tip}"


# ---- home and garden --------------------------------------------------------
def wallpaper_calculator(room: str = "", height: str = "", openings: str = "",
                         roll: str = "", repeat: str = "") -> str:
    """Rolls of wallpaper for a room, with pattern repeat and openings."""
    dims = _n_dims(room)
    if len(dims) < 2:
        return "Tell me the room size, like 4 by 5 meters"
    wall_height = _n_len_m(height, 2.5)
    opening_area = _n_area_m2(openings) if (openings or "").strip() else 3.5
    if opening_area is None:
        opening_area = 3.5
    roll_dims = _n_dims(roll) if (roll or "").strip() else [0.53, 10.0]
    roll_width = roll_dims[0] if roll_dims else 0.53
    roll_length = roll_dims[1] if len(roll_dims) > 1 else 10.0
    pattern = _first_float(repeat, 0.0) or 0.0
    if pattern > 1:
        pattern /= 100
    perimeter = 2 * (dims[0] + dims[1])
    wall_area = max(0.0, perimeter * wall_height - opening_area)
    strips_per_roll = max(1, int((roll_length - pattern) // wall_height))
    strips = math.ceil(wall_area / max(0.1, roll_width * wall_height) * 1.1)
    rolls = math.ceil(strips / strips_per_roll)
    return (f"you need about {rolls} {'roll' if rolls == 1 else 'rolls'} of wallpaper for "
            f"{_num(round(wall_area))} square meters of wall, that is {strips} strips")


def board_foot(thickness: str = "", width: str = "", length: str = "",
               quantity: str = "1", price: str = "") -> str:
    """Board feet and cost from lumber dimensions."""
    thick = _n_inches(thickness)
    wide = _n_inches(width)
    long = _n_feet(length)
    try:
        count = max(1, int(_first_float(quantity, 1)))
    except (TypeError, ValueError):
        count = 1
    if not thick or not wide or not long:
        return "Tell me the thickness, width and length, like 2 by 4 inches and 8 feet"
    feet = thick * wide * long / 12 * count
    text = f"{count} {'piece' if count == 1 else 'pieces'} is {_num(round(feet, 2))} board feet"
    cost = _amount(price)
    if cost:
        text += f", about {_cash(feet * cost)} at {_cash(cost)} per board foot"
    return text


def roof_pitch(pitch: str = "") -> str:
    """Pitch ratio, angle and slope from a roof pitch."""
    text = str(pitch or "").lower()
    if not text.strip():
        return "Tell me the roof pitch, like 6/12 or 30 degrees"
    ratio = re.search(r"(\d+(?:\.\d+)?)\s*(?:/|in|to)\s*(\d+(?:\.\d+)?)", text)
    if ratio:
        rise, run = float(ratio.group(1)), float(ratio.group(2))
    else:
        angle_value = _first_float(text)
        if angle_value is None:
            return "Tell me the roof pitch, like 6/12 or 30 degrees"
        run = 12.0
        rise = math.tan(math.radians(angle_value)) * run
    if run <= 0:
        return "Tell me the roof pitch, like 6/12 or 30 degrees"
    slope = rise / run
    angle = math.degrees(math.atan(slope))
    multiplier = math.sqrt(1 + slope * slope)
    return (f"a {_num(round(rise, 1))} in {_num(round(run))} pitch is {_num(round(angle, 1))} degrees, "
            f"a {_num(round(slope * 100))} percent slope, with a roof multiplier of {_num(round(multiplier, 2))}")


def stair_calculator(total_rise: str = "", tread: str = "") -> str:
    """Risers, riser height and tread depth for a staircase."""
    rise_cm = _n_cm(total_rise)
    if not rise_cm or rise_cm <= 0:
        return "Tell me the total rise, like 2.7 meters"
    risers = max(2, min(20, round(rise_cm / 18)))
    riser = rise_cm / risers
    tread_cm = _n_cm(tread) if (tread or "").strip() else 63 - 2 * riser
    tread_cm = max(22.0, min(32.0, tread_cm))
    run = (risers - 1) * tread_cm
    return (f"{risers} risers at {_num(round(riser, 1))} centimeters each, tread depth "
            f"{_num(round(tread_cm, 1))} centimeters, total run {_num(round(run / 100, 2))} meters")


def mulch_calculator(area: str = "", depth: str = "") -> str:
    """Mulch or soil volume and bags for a bed."""
    size = _n_area_m2(area)
    if not size:
        return "Tell me the area, like 4 by 5 meters"
    depth_cm = _n_cm(depth, 5.0)
    volume = size * depth_cm / 100
    bags = math.ceil(volume * 1000 / 50)
    unit = "cubic meter" if round(volume, 2) == 1 else "cubic meters"
    return (f"you need about {_num(round(volume, 2))} {unit} of mulch for {_num(round(size))} "
            f"square meters at {_num(round(depth_cm))} centimeters deep, about {bags} bags of 50 liters")


def grass_seed(area: str = "", rate: str = "") -> str:
    """Grass seed quantity for a lawn."""
    size = _n_area_m2(area)
    if not size:
        return "Tell me the lawn area, like 100 square meters"
    grams = _first_float(rate, 30.0) or 30.0
    kg = size * grams / 1000
    return (f"you need about {_num(round(kg, 2))} kilograms of grass seed for {_num(round(size))} "
            f"square meters at {_num(round(grams))} grams per square meter")


def fence_calculator(length: str = "", spacing: str = "", panel: str = "",
                     concrete: str = "") -> str:
    """Posts, panels and concrete for a fence run."""
    run = _n_len_m(length)
    if not run:
        return "Tell me the fence length, like 20 meters"
    gap = _n_len_m(spacing, 2.4) or 2.4
    posts = max(2, math.floor(run / gap) + 1)
    panels = posts - 1
    panel_width = _n_len_m(panel) if (panel or "").strip() else gap
    if panel_width and panel_width > 0:
        panels = max(1, math.ceil(run / panel_width))
    bags_per_post = _first_float(concrete, 2.0) or 2.0
    bags = math.ceil(posts * bags_per_post)
    return (f"for {_num(round(run, 1))} meters of fence you need about {posts} posts, "
            f"{panels} panels or bays, and {bags} bags of concrete")


def room_heating(room: str = "", height: str = "", insulation: str = "average") -> str:
    """Heater or air conditioner size for a room."""
    dims = _n_dims(room)
    if not dims:
        return "Tell me the room size, like 4 by 5 meters"
    area = dims[0] * dims[1] if len(dims) > 1 else dims[0]
    high = _n_len_m(height, 2.5)
    volume = area * high
    low = (insulation or "average").lower()
    factor = 60 if "poor" in low else 30 if "good" in low else 40
    watts = volume * factor
    return (f"you need roughly {_num(round(watts / 1000, 1))} kilowatts, or "
            f"{_num(round(watts * 3.412))} BTU, to heat or cool {_num(round(area))} square meters")


# ---- kitchen ----------------------------------------------------------------
_RICE = {
    "white": ("1 to 1.75", 15, "rinse, bring to a boil, cover and simmer"),
    "long grain": ("1 to 1.75", 15, "rinse, boil, cover and simmer"),
    "brown": ("1 to 2.5", 40, "rinse, boil, cover and simmer"),
    "jasmine": ("1 to 1.5", 15, "rinse, boil, cover and simmer"),
    "basmati": ("1 to 1.5", 15, "rinse and soak for 15 minutes first"),
    "sushi": ("1 to 1.1", 15, "rinse until the water runs clear"),
    "wild": ("1 to 3", 45, "simmer until the grains burst"),
    "risotto": ("1 to 3", 20, "add the stock a little at a time and stir"),
    "quinoa": ("1 to 2", 15, "rinse well before cooking"),
}


def rice_ratio(rice: str = "", cups: str = "1") -> str:
    """Water ratio and cooking time by rice type."""
    low = (rice or "white").lower()
    key = next((name for name in _RICE if name in low), "white")
    ratio, minutes, note = _RICE[key]
    amount = _first_float(cups, 1.0) or 1.0
    water = amount * float(ratio.split("to")[-1])
    return (f"for {_num(round(amount, 2))} cups of {key} rice use {_num(round(water, 2))} cups of water, "
            f"about {minutes} minutes, {note}")


def pizza_dough(count: str = "4", ball_weight: str = "250") -> str:
    """Flour, water, yeast and salt for a number of pizzas."""
    try:
        pizzas = max(1, int(_first_float(count, 4)))
    except (TypeError, ValueError):
        pizzas = 4
    ball = _first_float(ball_weight, 250) or 250
    total = pizzas * ball
    flour = total / 1.67
    water = flour * 0.62
    salt = flour * 0.025
    yeast = flour * 0.005
    oil = flour * 0.02
    return (f"for {pizzas} dough balls of {_num(round(ball))} grams, use {_num(round(flour))} grams of flour, "
            f"{_num(round(water))} grams of water, {_num(round(salt, 1))} grams of salt, "
            f"{_num(round(yeast, 1))} grams of yeast and {_num(round(oil, 1))} grams of oil")


def brine_calculator(weight: str = "", style: str = "wet") -> str:
    """Salt and water for wet or dry brining."""
    kg = _n_kg(weight)
    if not kg or kg <= 0:
        return "Tell me the weight of the meat, like 2 kilos"
    low = (style or "wet").lower()
    if "dry" in low:
        salt = kg * 15
        return (f"for a dry brine, rub about {_num(round(salt))} grams of salt over {_num(round(kg, 1))} "
                "kilos and leave it uncovered in the fridge")
    water = kg
    salt = (kg + water) * 50
    sugar = salt * 0.4
    return (f"for a wet brine, dissolve about {_num(round(salt))} grams of salt and "
            f"{_num(round(sugar))} grams of sugar in {_num(round(water, 1))} liters of water for "
            f"{_num(round(kg, 1))} kilos of meat")


def _pan_area(text):
    low = str(text or "").lower()
    values = _floats(low)
    if not values:
        return None
    if "round" in low or "cake" in low:
        radius = values[0] / 2
        return math.pi * radius * radius
    if "loaf" in low:
        if len(values) >= 2:
            return values[0] * values[1]
        return values[0] * values[0] * 0.6
    if len(values) >= 2:
        return values[0] * values[1]
    return values[0] * values[0]


def cake_pan(pan_from: str = "", pan_to: str = "") -> str:
    """Convert a recipe between pan sizes."""
    first = _pan_area(pan_from)
    second = _pan_area(pan_to)
    if not first or not second:
        return "Tell me the two pans, like a 20 centimeter round pan and a 20 centimeter square pan"
    factor = second / first
    direction = "more" if factor > 1 else "less"
    return (f"the new pan takes about {_num(round(factor, 2))} times the batter, so use "
            f"{_num(round(abs(factor - 1) * 100))} percent {direction}, keep the temperature and start "
            f"checking a little {'later' if factor > 1 else 'earlier'}")


_SPICE_SUBS = {
    "cumin": "ground coriander or chili powder, use a little less",
    "coriander": "ground cumin or caraway",
    "paprika": "cayenne mixed with a little sugar, or chili powder",
    "cayenne": "hot paprika or a few drops of hot sauce",
    "oregano": "marjoram or thyme",
    "thyme": "oregano or savory",
    "basil": "oregano or a little mint",
    "rosemary": "thyme or savory",
    "sage": "rosemary or poultry seasoning",
    "parsley": "chervil or a little celery leaf",
    "cilantro": "parsley with a squeeze of lime",
    "dill": "fennel fronds or tarragon",
    "bay leaf": "a pinch of thyme or oregano",
    "cinnamon": "nutmeg or allspice, use half",
    "nutmeg": "cinnamon or mace",
    "ginger": "allspice or a little cinnamon",
    "turmeric": "a pinch of saffron or curry powder",
    "saffron": "turmeric for color, though the flavor is different",
    "vanilla": "maple syrup or almond extract, use half",
    "honey": "maple syrup or sugar with a little water",
    "soy sauce": "tamari or coconut aminos",
    "vinegar": "lemon juice in the same amount",
    "lemon juice": "lime juice or white vinegar",
    "garlic": "garlic powder, use a quarter of the amount",
    "onion": "shallot or leek",
    "chili powder": "paprika plus a pinch of cayenne",
    "curry powder": "garam masala or a mix of turmeric, cumin and coriander",
    "garam masala": "curry powder or a pinch of cinnamon and cumin",
    "five spice": "a mix of cinnamon, cloves, fennel and pepper",
    "worcestershire": "soy sauce with a little vinegar and sugar",
}


def spice_substitute(spice: str = "") -> str:
    """A substitute for a spice or herb."""
    key = " ".join(str(spice or "").lower().split())
    if not key:
        return "Tell me the spice, like cumin"
    found = next((name for name in _SPICE_SUBS if key == name or key in name or name in key), None)
    if not found:
        return f"I do not know a substitute for {spice}"
    return f"for {found}, use {_SPICE_SUBS[found]}"


_FREEZER = {
    "chicken": ("1 to 2 days", "9 to 12 months"),
    "beef": ("3 to 5 days", "4 to 12 months"),
    "pork": ("3 to 5 days", "4 to 6 months"),
    "fish": ("1 to 2 days", "3 to 6 months"),
    "shrimp": ("1 to 2 days", "3 to 6 months"),
    "eggs": ("3 to 5 weeks", "not recommended in the shell"),
    "milk": ("5 to 7 days", "3 months"),
    "cheese": ("1 to 2 weeks", "2 to 3 months"),
    "butter": ("1 to 2 months", "6 to 9 months"),
    "bread": ("3 to 5 days", "2 to 3 months"),
    "soup": ("3 to 4 days", "2 to 3 months"),
    "stew": ("3 to 4 days", "2 to 3 months"),
    "cooked rice": ("3 to 4 days", "1 month"),
    "pasta": ("3 to 5 days", "1 to 2 months"),
    "pizza": ("3 to 4 days", "1 to 2 months"),
    "fruit": ("3 to 7 days", "8 to 12 months"),
    "vegetables": ("3 to 7 days", "8 to 12 months"),
    "berries": ("3 to 7 days", "8 to 12 months"),
    "bananas": ("2 to 3 days", "2 to 3 months"),
    "avocado": ("2 to 3 days", "not recommended"),
    "mayonnaise": ("2 months", "not recommended"),
    "yogurt": ("1 to 2 weeks", "1 to 2 months"),
    "bacon": ("7 days", "1 month"),
    "sausage": ("1 to 2 days", "1 to 2 months"),
    "ham": ("3 to 5 days", "1 to 2 months"),
    "turkey": ("1 to 2 days", "2 to 6 months"),
    "tofu": ("3 to 5 days", "3 months"),
    "nuts": ("3 to 6 months", "6 to 12 months"),
    "flour": ("6 to 12 months", "6 to 12 months"),
    "coffee": ("1 to 2 weeks", "6 months"),
}


def freezer_storage(food: str = "") -> str:
    """How long a food keeps in the fridge and freezer."""
    key = " ".join(str(food or "").lower().split())
    if not key:
        return "Tell me the food, like chicken"
    found = next((name for name in _FREEZER if key == name or key in name or name in key), None)
    if not found:
        return f"I do not know storage times for {food}"
    fridge, freezer = _FREEZER[found]
    return f"{found} keeps {fridge} in the fridge and {freezer} in the freezer"


# ---- health -----------------------------------------------------------------
def a1c_convert(value: str = "", unit: str = "") -> str:
    """Convert HbA1c between percent and mmol/mol, with estimated average glucose."""
    number = _first_float(value)
    if number is None:
        return "Tell me the HbA1c value, like 5.7 percent or 39 mmol/mol"
    low = f"{value} {unit}".lower()
    if "mmol" in low or number > 20:
        mmol = number
        percent = mmol / 10.929 + 2.15
    else:
        percent = number
        mmol = (percent - 2.15) * 10.929
    average = 28.7 * percent - 46.7
    return (f"an HbA1c of {_num(round(percent, 1))} percent is {_num(round(mmol))} mmol/mol, "
            f"an estimated average glucose of about {_num(round(average))} milligrams per deciliter, "
            f"or {_num(round(average / 18, 1))} millimoles per liter")


def cholesterol_ratio(total: str = "", hdl: str = "") -> str:
    """Total cholesterol to HDL ratio."""
    total_value, hdl_value = _first_float(total), _first_float(hdl)
    if not total_value or not hdl_value:
        return "Tell me the total cholesterol and the HDL, like 200 and 50"
    ratio = total_value / hdl_value
    if ratio < 3.5:
        label = "optimal"
    elif ratio < 5:
        label = "about average"
    else:
        label = "high"
    return (f"a total of {_num(round(total_value))} with an HDL of {_num(round(hdl_value))} gives a ratio "
            f"of {_num(round(ratio, 1))}, which is {label}")


def ideal_weight(height: str = "", sex: str = "") -> str:
    """Healthy weight range and a rough ideal weight for a height."""
    cm = _n_cm(height)
    if not cm or cm <= 0:
        return "Tell me the height, like 175 centimeters"
    metres = cm / 100
    low = 18.5 * metres * metres
    high = 24.9 * metres * metres
    inches_over_five_feet = max(0.0, cm / 2.54 - 60)
    male = "female" not in (sex or "").lower() and "woman" not in (sex or "").lower()
    ideal = (50 if male else 45.5) + 2.3 * inches_over_five_feet
    return (f"a healthy weight for {_num(round(cm))} centimeters is about {_num(round(low))} to "
            f"{_num(round(high))} kilos, with a rough ideal of {_num(round(ideal))} kilos")


def protein_target(weight: str = "", activity: str = "") -> str:
    """Daily protein grams by weight and activity."""
    kg = _n_kg(weight)
    if not kg or kg <= 0:
        return "Tell me the weight, like 70 kilos"
    low = (activity or "").lower()
    if "athlete" in low or "training" in low:
        factor_low, factor_high = 1.6, 2.2
    elif "active" in low or "gym" in low or "sport" in low:
        factor_low, factor_high = 1.4, 2.0
    elif "diet" in low or "lose" in low:
        factor_low, factor_high = 1.6, 2.2
    else:
        factor_low, factor_high = 1.0, 1.6
    return (f"aim for about {_num(round(kg * factor_low))} to {_num(round(kg * factor_high))} grams of "
            f"protein a day at {_num(round(kg, 1))} kilos")


def bac_estimate(drinks: str = "", weight: str = "", hours: str = "0", sex: str = "male") -> str:
    """Rough blood alcohol estimate from standard drinks, weight and time."""
    count = _first_float(drinks)
    kg = _n_kg(weight)
    if count is None or not kg or kg <= 0:
        return "Tell me how many standard drinks and the body weight, like 3 drinks and 70 kilos"
    elapsed = _first_float(hours, 0.0) or 0.0
    female = "female" in (sex or "").lower() or "woman" in (sex or "").lower()
    water = 0.55 if female else 0.68
    grams = count * 14.0
    bac = max(0.0, grams / (kg * 1000 * water) * 100 - 0.015 * elapsed)
    if bac == 0:
        return "that should be back to zero by now, but never drive if you feel affected"
    if bac < 0.05:
        level = "below the usual 0.05 limit"
    elif bac < 0.08:
        level = "around the usual 0.05 limit"
    else:
        level = "over the usual 0.08 limit"
    return (f"roughly {_num(round(bac, 2))} percent blood alcohol, {level}. This is only an estimate, "
            "never drive after drinking")


# ---- travel and everyday ----------------------------------------------------
_AIRPORTS = {
    "PRG": ("Prague Vaclav Havel", "Prague", "Czech Republic"),
    "BRQ": ("Brno Turany", "Brno", "Czech Republic"),
    "VIE": ("Vienna International", "Vienna", "Austria"),
    "BTS": ("Bratislava Milan Rastislav Stefanik", "Bratislava", "Slovakia"),
    "BER": ("Berlin Brandenburg", "Berlin", "Germany"),
    "MUC": ("Munich", "Munich", "Germany"),
    "FRA": ("Frankfurt", "Frankfurt", "Germany"),
    "DUS": ("Dusseldorf", "Dusseldorf", "Germany"),
    "HAM": ("Hamburg", "Hamburg", "Germany"),
    "CDG": ("Paris Charles de Gaulle", "Paris", "France"),
    "ORY": ("Paris Orly", "Paris", "France"),
    "LHR": ("London Heathrow", "London", "United Kingdom"),
    "LGW": ("London Gatwick", "London", "United Kingdom"),
    "STN": ("London Stansted", "London", "United Kingdom"),
    "AMS": ("Amsterdam Schiphol", "Amsterdam", "Netherlands"),
    "BRU": ("Brussels", "Brussels", "Belgium"),
    "ZRH": ("Zurich", "Zurich", "Switzerland"),
    "GVA": ("Geneva", "Geneva", "Switzerland"),
    "MAD": ("Madrid Barajas", "Madrid", "Spain"),
    "BCN": ("Barcelona El Prat", "Barcelona", "Spain"),
    "PMI": ("Palma de Mallorca", "Palma", "Spain"),
    "LIS": ("Lisbon Humberto Delgado", "Lisbon", "Portugal"),
    "OPO": ("Porto Francisco Sa Carneiro", "Porto", "Portugal"),
    "FCO": ("Rome Fiumicino", "Rome", "Italy"),
    "MXP": ("Milan Malpensa", "Milan", "Italy"),
    "VCE": ("Venice Marco Polo", "Venice", "Italy"),
    "ATH": ("Athens Eleftherios Venizelos", "Athens", "Greece"),
    "IST": ("Istanbul", "Istanbul", "Turkey"),
    "WAW": ("Warsaw Chopin", "Warsaw", "Poland"),
    "KRK": ("Krakow John Paul II", "Krakow", "Poland"),
    "BUD": ("Budapest Ferenc Liszt", "Budapest", "Hungary"),
    "OTP": ("Bucharest Henri Coanda", "Bucharest", "Romania"),
    "SOF": ("Sofia", "Sofia", "Bulgaria"),
    "ZAG": ("Zagreb", "Zagreb", "Croatia"),
    "LJU": ("Ljubljana Joze Pucnik", "Ljubljana", "Slovenia"),
    "CPH": ("Copenhagen", "Copenhagen", "Denmark"),
    "ARN": ("Stockholm Arlanda", "Stockholm", "Sweden"),
    "OSL": ("Oslo Gardermoen", "Oslo", "Norway"),
    "HEL": ("Helsinki Vantaa", "Helsinki", "Finland"),
    "DUB": ("Dublin", "Dublin", "Ireland"),
    "EDI": ("Edinburgh", "Edinburgh", "United Kingdom"),
    "JFK": ("New York John F. Kennedy", "New York", "United States"),
    "EWR": ("Newark Liberty", "Newark", "United States"),
    "LGA": ("New York LaGuardia", "New York", "United States"),
    "LAX": ("Los Angeles", "Los Angeles", "United States"),
    "SFO": ("San Francisco", "San Francisco", "United States"),
    "ORD": ("Chicago O'Hare", "Chicago", "United States"),
    "ATL": ("Atlanta Hartsfield-Jackson", "Atlanta", "United States"),
    "MIA": ("Miami", "Miami", "United States"),
    "BOS": ("Boston Logan", "Boston", "United States"),
    "SEA": ("Seattle Tacoma", "Seattle", "United States"),
    "DEN": ("Denver", "Denver", "United States"),
    "YYZ": ("Toronto Pearson", "Toronto", "Canada"),
    "YVR": ("Vancouver", "Vancouver", "Canada"),
    "MEX": ("Mexico City Benito Juarez", "Mexico City", "Mexico"),
    "GRU": ("Sao Paulo Guarulhos", "Sao Paulo", "Brazil"),
    "EZE": ("Buenos Aires Ezeiza", "Buenos Aires", "Argentina"),
    "DXB": ("Dubai", "Dubai", "United Arab Emirates"),
    "DOH": ("Doha Hamad", "Doha", "Qatar"),
    "DEL": ("Delhi Indira Gandhi", "Delhi", "India"),
    "BOM": ("Mumbai Chhatrapati Shivaji", "Mumbai", "India"),
    "SIN": ("Singapore Changi", "Singapore", "Singapore"),
    "BKK": ("Bangkok Suvarnabhumi", "Bangkok", "Thailand"),
    "HKG": ("Hong Kong", "Hong Kong", "China"),
    "PEK": ("Beijing Capital", "Beijing", "China"),
    "PVG": ("Shanghai Pudong", "Shanghai", "China"),
    "NRT": ("Tokyo Narita", "Tokyo", "Japan"),
    "HND": ("Tokyo Haneda", "Tokyo", "Japan"),
    "KIX": ("Osaka Kansai", "Osaka", "Japan"),
    "ICN": ("Seoul Incheon", "Seoul", "South Korea"),
    "SYD": ("Sydney", "Sydney", "Australia"),
    "MEL": ("Melbourne", "Melbourne", "Australia"),
    "AKL": ("Auckland", "Auckland", "New Zealand"),
    "JNB": ("Johannesburg O. R. Tambo", "Johannesburg", "South Africa"),
    "CPT": ("Cape Town", "Cape Town", "South Africa"),
    "CAI": ("Cairo", "Cairo", "Egypt"),
    "CMN": ("Casablanca Mohammed V", "Casablanca", "Morocco"),
    "TLV": ("Tel Aviv Ben Gurion", "Tel Aviv", "Israel"),
}


def airport_lookup(query: str = "") -> str:
    """Airport name and city from an IATA code or city."""
    text = " ".join(str(query or "").upper().split())
    if not text:
        return "Tell me the airport code or city, like PRG or Prague"
    if text in _AIRPORTS:
        name, city, country = _AIRPORTS[text]
        return f"{text} is {name} in {city}, {country}"
    found = [(code, data) for code, data in _AIRPORTS.items()
             if text in data[1].upper() or text in data[0].upper()]
    if not found:
        return f"I do not know an airport called {query}"
    code, (name, city, country) = found[0]
    more = f", and {len(found) - 1} more" if len(found) > 1 else ""
    return f"{code} is {name} in {city}, {country}{more}"


_EMERGENCY = {
    "united states": "911", "usa": "911", "canada": "911", "mexico": "911",
    "united kingdom": "999 or 112", "uk": "999 or 112", "ireland": "112 or 999",
    "czech republic": "112", "czechia": "112", "slovakia": "112", "poland": "112",
    "germany": "112", "austria": "112", "switzerland": "112", "france": "112",
    "spain": "112", "portugal": "112", "italy": "112", "netherlands": "112",
    "belgium": "112", "denmark": "112", "sweden": "112", "norway": "112",
    "finland": "112", "greece": "112", "hungary": "112", "romania": "112",
    "bulgaria": "112", "croatia": "112", "slovenia": "112", "australia": "000",
    "new zealand": "111", "japan": "110 for police, 119 for fire and ambulance",
    "south korea": "112 for police, 119 for fire and ambulance",
    "china": "110 for police, 120 for ambulance", "india": "112",
    "brazil": "190 for police, 192 for ambulance", "argentina": "911",
    "south africa": "10111 for police, 10177 for ambulance",
    "united arab emirates": "999 for police, 998 for ambulance",
    "israel": "100 for police, 101 for ambulance", "turkey": "112",
}


def emergency_numbers(country: str = "") -> str:
    """The emergency phone number for a country."""
    key = " ".join(str(country or "").lower().split())
    if not key:
        return "Tell me the country, or remember that 112 works in most of Europe"
    found = next((name for name in _EMERGENCY if key == name or key in name or name in key), None)
    if not found:
        return f"I do not know the emergency number for {country}, but 112 works in most of Europe"
    return f"in {found.title()} the emergency number is {_EMERGENCY[found]}"


_SHOES = [
    (36, 4.0, 5.5, 3.0, 22.5),
    (37, 5.0, 6.5, 4.0, 23.5),
    (38, 6.0, 7.5, 5.0, 24.5),
    (39, 7.0, 8.5, 6.0, 25.0),
    (40, 7.5, 9.0, 6.5, 25.5),
    (41, 8.0, 9.5, 7.0, 26.0),
    (42, 9.0, 10.5, 8.0, 27.0),
    (43, 10.0, 11.5, 9.0, 27.5),
    (44, 11.0, 12.5, 10.0, 28.0),
    (45, 12.0, 13.5, 11.0, 29.0),
    (46, 13.0, 14.5, 12.0, 29.5),
    (47, 14.0, 15.5, 13.0, 30.5),
    (48, 15.0, 16.5, 14.0, 31.0),
]


def shoe_size(size: str = "", system: str = "") -> str:
    """Convert a shoe size between EU, US, UK and centimetres."""
    value = _first_float(size)
    if value is None:
        return "Tell me the size, like EU 42 or US 9"
    low = (system or "").lower()
    if "eu" in low or "europe" in low:
        column = 0
    elif "women" in low or "woman" in low:
        column = 2
    elif "uk" in low or "brit" in low:
        column = 3
    elif "cm" in low or "centimet" in low:
        column = 4
    elif "us" in low or "americ" in low:
        column = 1
    else:
        column = 0 if value >= 35 else 4 if value >= 20 else 1
    row = min(_SHOES, key=lambda item: abs(item[column] - value))
    return (f"EU {row[0]} is US men {_num(row[1])}, US women {_num(row[2])}, UK {_num(row[3])}, "
            f"for a foot about {_num(row[4])} centimeters long")


_RINGS = [
    (4, "H", 47, 46.8, 14.9),
    (5, "J", 49, 49.3, 15.7),
    (6, "L", 51, 51.9, 16.5),
    (7, "N", 54, 54.4, 17.3),
    (8, "P", 56, 57.0, 18.1),
    (9, "R", 58, 59.5, 18.9),
    (10, "T", 60, 62.1, 19.8),
    (11, "V", 62, 64.6, 20.6),
    (12, "X", 65, 67.2, 21.4),
    (13, "Z", 67, 69.7, 22.2),
]


def ring_size(size: str = "", system: str = "") -> str:
    """Convert a ring size between US, UK, EU, circumference and diameter."""
    value = _first_float(size)
    if value is None:
        return "Tell me the ring size, like US 7 or 54 millimeters around"
    low = (system or "").lower()
    if "diameter" in low:
        column = 4
    elif "circum" in low or "around" in low or "mm" in low:
        column = 3
    elif "uk" in low or "brit" in low:
        column = 1
    elif "eu" in low or "europe" in low:
        column = 2
    elif "us" in low or "americ" in low:
        column = 0
    else:
        column = 0 if value <= 15 else 2
    if column == 1:
        row = min(_RINGS, key=lambda item: abs(ord(item[1]) - ord(str(size).strip().upper()[:1] or "A")))
    else:
        row = min(_RINGS, key=lambda item: abs(item[column] - value))
    return (f"US {row[0]} is UK {row[1]}, EU {row[2]}, {_num(row[3])} millimeters around and "
            f"{_num(row[4])} millimeters across")


def meeting_time_overlap(from_place: str = "", to_place: str = "",
                         start: str = "9", end: str = "17") -> str:
    """Best overlapping working hours between two places."""
    first = _geocode(from_place) if (from_place or "").strip() else None
    second = _geocode(to_place)
    if (from_place or "").strip() and not first:
        return _no_place(from_place)
    if not second:
        return _no_place(to_place)
    offset_first = time.localtime().tm_gmtoff if first is None else _utc_offset(first)
    offset_second = _utc_offset(second)
    if offset_first is None or offset_second is None:
        return "Sorry, I could not get the time zones"
    try:
        start_hour = max(0, min(23, int(_first_float(start, 9))))
        end_hour = max(start_hour + 1, min(24, int(_first_float(end, 17))))
    except (TypeError, ValueError):
        start_hour, end_hour = 9, 17
    first_start = start_hour * 60 - offset_first / 60
    first_end = end_hour * 60 - offset_first / 60
    second_start = start_hour * 60 - offset_second / 60
    second_end = end_hour * 60 - offset_second / 60
    overlap_start = max(first_start, second_start)
    overlap_end = min(first_end, second_end)
    if overlap_start >= overlap_end:
        return (f"there is no overlap between {start_hour}:00 and {end_hour}:00 in "
                f"{'here' if first is None else first['name']} and {second['name']}")

    def local(minutes, offset):
        total = int(round(minutes + offset / 60)) % 1440
        return _clock(total // 60, total % 60)

    return (f"the best overlap is {local(overlap_start, offset_first)} to "
            f"{local(overlap_end, offset_first)} {'here' if first is None else 'in ' + first['name']}, "
            f"which is {local(overlap_start, offset_second)} to {local(overlap_end, offset_second)} "
            f"in {second['name']}")


# ---- tech and internet ------------------------------------------------------
def _dns_values(answers, kind):
    """Clean DNS answer data for speech."""
    values = []
    for answer in answers or []:
        raw = str(answer.get("data", "")).strip().strip('"')
        if not raw:
            continue
        if kind == "MX":
            parts = raw.split()
            host = parts[-1].rstrip(".") if parts else ""
            if not host or host == ".":
                continue
            raw = f"{parts[0]} {host}" if len(parts) > 1 else host
        elif kind in ("NS", "CNAME"):
            raw = raw.rstrip(".")
        values.append(raw)
    return values


def dns_records(domain: str = "", record_type: str = "") -> str:
    """MX, TXT and NS records for a domain."""
    name = re.sub(r"^https?://", "", str(domain or "").strip()).split("/")[0]
    if not name:
        return "Tell me the domain, like example.com"
    wanted = (record_type or "").upper().strip()
    types = [wanted] if wanted in ("MX", "TXT", "NS", "A", "AAAA", "CNAME") else ["MX", "TXT", "NS"]
    parts = []
    for kind in types:
        data = _get("https://cloudflare-dns.com/dns-query",
                    {"name": name, "type": kind}, headers={"Accept": "application/dns-json"})
        values = _dns_values((data or {}).get("Answer") or [], kind)
        if values:
            shown = values[:4]
            parts.append(f"{kind}: " + ", ".join(shown)
                         + (f", and {len(values) - 4} more" if len(values) > 4 else ""))
    if not parts:
        return f"I found no DNS records for {name}"
    return f"for {name}, " + "; ".join(parts)


def email_validator(email: str = "") -> str:
    """Check the syntax and mail server of an email address."""
    address = str(email or "").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
        return "that does not look like a valid email address"
    domain = address.rsplit("@", 1)[1]
    data = _get("https://cloudflare-dns.com/dns-query",
                {"name": domain, "type": "MX"}, headers={"Accept": "application/dns-json"})
    servers = [value.split()[-1] for value in _dns_values((data or {}).get("Answer") or [], "MX")]
    if servers:
        return f"{address} looks valid, and {domain} accepts mail through {servers[0]}"
    return f"{address} has valid syntax, but I found no mail server for {domain}"


def redirect_chain(url: str = "") -> str:
    """Where a web address redirects, and the final address."""
    target = _n_safe_url(url)
    if not target:
        return "Tell me a public web address, like example.com"
    try:
        response = _req("GET", target, allow_redirects=True, timeout=10, stream=True)
        history = response.history
        final = response.url
        status = response.status_code
        response.close()
    except requests.RequestException:
        return "Sorry, I could not reach that address"
    if not history:
        return f"{target} does not redirect, it answers with status {status}"
    return (f"{target} redirects {len(history)} {'time' if len(history) == 1 else 'times'} "
            f"and ends at {final} with status {status}")


_COMMON_PASSWORDS = {
    "password", "123456", "123456789", "qwerty", "abc123", "letmein", "monkey", "dragon",
    "111111", "iloveyou", "admin", "welcome", "football", "master", "sunshine", "princess",
    "login", "passw0rd", "starwars", "hello",
}


def password_strength(password: str = "") -> str:
    """Estimate password strength and crack time."""
    secret = str(password or "")
    if not secret:
        return "Tell me the password to check"
    if secret.lower() in _COMMON_PASSWORDS:
        return "that is one of the most common passwords, change it now"
    charset = (26 * bool(re.search(r"[a-z]", secret)) + 26 * bool(re.search(r"[A-Z]", secret))
               + 10 * bool(re.search(r"\d", secret)) + 33 * bool(re.search(r"[^A-Za-z0-9]", secret)))
    bits = len(secret) * math.log2(max(2, charset))
    seconds = float("inf") if bits > 128 else 2 ** bits / 1e10
    if seconds < 60:
        time_text = "less than a minute"
    elif seconds < 3600:
        time_text = f"{_num(round(seconds / 60))} minutes"
    elif seconds < 86400:
        time_text = f"{_num(round(seconds / 3600))} hours"
    elif seconds < 31536000:
        time_text = f"{_num(round(seconds / 86400))} days"
    elif seconds < 31536000 * 1000:
        time_text = f"{_num(round(seconds / 31536000))} years"
    else:
        time_text = "centuries"
    if bits < 40:
        label = "weak"
    elif bits < 60:
        label = "fair"
    elif bits < 80:
        label = "strong"
    else:
        label = "very strong"
    return (f"that is {label}, about {_num(round(bits))} bits of entropy, which would take about "
            f"{time_text} to crack at a billion guesses a second. Nothing left this device")


_CRON_MONTHS = {name: i + 1 for i, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
_CRON_DAYS = {name: i for i, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}


def _cron_values(field: str, low: int, high: int, names: dict = None):
    values = set()
    for part in str(field or "*").lower().split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            try:
                step = max(1, int(step_text))
            except ValueError:
                step = 1
        if part in ("*", "?"):
            start, end = low, high
        elif "-" in part:
            left, right = part.split("-", 1)
            start = names.get(left) if names else None
            if start is None:
                try:
                    start = int(left)
                except ValueError:
                    continue
            end = names.get(right) if names else None
            if end is None:
                try:
                    end = int(right)
                except ValueError:
                    continue
        else:
            value = names.get(part) if names else None
            if value is None:
                try:
                    value = int(part)
                except ValueError:
                    continue
            start = end = value
        if start < low or end > high or start > end:
            continue
        values.update(range(start, end + 1, step))
    return sorted(values) or list(range(low, high + 1))


def cron_next(expression: str = "", count: str = "3") -> str:
    """The next run times of a five-field cron expression."""
    fields = str(expression or "").split()
    if len(fields) != 5:
        return "Tell me a five field cron expression, like 0 7 * * 1"
    minutes = _cron_values(fields[0], 0, 59)
    hours = _cron_values(fields[1], 0, 23)
    days = _cron_values(fields[2], 1, 31)
    months = _cron_values(fields[3], 1, 12, _CRON_MONTHS)
    weekdays = _cron_values(fields[4], 0, 7, _CRON_DAYS)
    if 7 in weekdays:
        weekdays = sorted({0 if day == 7 else day for day in weekdays})
    weekday_numbers = {(day - 1) % 7 for day in weekdays}
    dom_restricted = fields[2] not in ("*", "?")
    dow_restricted = fields[4] not in ("*", "?")
    try:
        wanted = max(1, min(10, int(_first_float(count, 3))))
    except (TypeError, ValueError):
        wanted = 3
    current = datetime.now().replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = current + timedelta(days=366)
    found = []
    while current <= limit and len(found) < wanted:
        if current.month in months and current.hour in hours and current.minute in minutes:
            day_ok = current.day in days
            weekday_ok = current.weekday() in weekday_numbers
            date_ok = (day_ok or weekday_ok) if (dom_restricted and dow_restricted) else (day_ok and weekday_ok)
            if date_ok:
                found.append(current)
                current += timedelta(minutes=1)
                continue
        current += timedelta(minutes=1)
    if not found:
        return "I could not find a run time in the next year for that expression"
    return "next runs: " + ", ".join(
        f"{_fmt_date(moment, False)} at {_clock(moment.hour, moment.minute)}" for moment in found)


def mime_type(name: str = "") -> str:
    """MIME type for a file extension, or extensions for a MIME type."""
    text = str(name or "").strip()
    if not text:
        return "Tell me a file extension or MIME type, like .pdf or application/json"
    if "/" in text:
        extensions = mimetypes.guess_all_extensions(text)
        if not extensions:
            return f"I do not know the MIME type {text}"
        return f"{text} usually uses {', '.join(extensions[:5])}"
    extension = text if text.startswith(".") else "." + text
    kind, encoding = mimetypes.guess_type("file" + extension)
    if not kind:
        return f"I do not know a MIME type for {text}"
    return f"{text} is usually {kind}" + (f", {encoding} encoded" if encoding else "")


def chmod_calculator(value: str = "") -> str:
    """Convert between octal and symbolic file permissions."""
    text = str(value or "").strip().lower()
    if not text:
        return "Tell me permissions, like 755 or rwxr-xr-x"
    if re.fullmatch(r"[0-7]{3,4}", text):
        digits = text[-3:]
        parts = []
        for digit in digits:
            number = int(digit)
            parts.append(("r" if number & 4 else "-") + ("w" if number & 2 else "-")
                         + ("x" if number & 1 else "-"))
        special = f", with special bits {text[0]}" if len(text) == 4 and text[0] != "0" else ""
        return f"{text} is {''.join(parts)}{special}"
    symbolic = text.replace(" ", "")
    if re.fullmatch(r"[rwx-]{9}", symbolic):
        octal = ""
        for index in range(0, 9, 3):
            chunk = symbolic[index:index + 3]
            octal += str((4 if chunk[0] == "r" else 0) + (2 if chunk[1] == "w" else 0)
                         + (1 if chunk[2] == "x" else 0))
        return f"{symbolic} is {octal}"
    return "Tell me permissions, like 755 or rwxr-xr-x"


def user_agent_parse(user_agent: str = "") -> str:
    """Browser and operating system from a user agent string."""
    text = str(user_agent or "")
    if not text:
        return "Tell me the user agent string"
    browser = "an unknown browser"
    for pattern, name in ((r"Edg/([\d.]+)", "Edge"), (r"OPR/([\d.]+)", "Opera"),
                          (r"Chrome/([\d.]+)", "Chrome"), (r"Firefox/([\d.]+)", "Firefox"),
                          (r"Version/([\d.]+).*Safari", "Safari")):
        match = re.search(pattern, text)
        if match:
            browser = f"{name} {match.group(1).split('.')[0]}"
            break
    system = "an unknown system"
    if "Windows NT 10" in text:
        system = "Windows 10 or 11"
    elif "Windows NT 6.3" in text:
        system = "Windows 8.1"
    elif "Windows" in text:
        system = "Windows"
    elif "Android" in text:
        version = re.search(r"Android ([\d.]+)", text)
        system = f"Android {version.group(1)}" if version else "Android"
    elif "iPhone" in text or "iPad" in text:
        version = re.search(r"OS ([\d_]+)", text)
        system = "iOS " + version.group(1).replace("_", ".") if version else "iOS"
    elif "Mac OS X" in text:
        system = "macOS"
    elif "Linux" in text:
        system = "Linux"
    return f"{browser} on {system}"


def xml_format(text: str = "") -> str:
    """Check whether XML is valid and describe it."""
    raw = str(text or "").strip()
    if not raw:
        return "Tell me the XML to check"
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        return f"that is not valid XML: {exc}"
    elements = list(root.iter())
    return f"valid XML with root {root.tag} and {len(elements)} elements"


# ---- text and writing -------------------------------------------------------
def _syllables(word: str) -> int:
    word = re.sub(r"[^a-z]", "", word.lower())
    if not word:
        return 0
    count = len(re.findall(r"[aeiouy]+", word))
    if word.endswith("e") and count > 1 and not word.endswith(("le", "ee")):
        count -= 1
    return max(1, count)


def readability_score(text: str = "") -> str:
    """Reading ease and grade level of a text."""
    raw = str(text or "").strip()
    if not raw:
        return "Tell me the text to check"
    words = re.findall(r"[A-Za-z']+", raw)
    sentences = max(1, len(re.findall(r"[.!?]+", raw)))
    if not words:
        return "I found no words in that text"
    syllables = sum(_syllables(word) for word in words)
    ease = 206.835 - 1.015 * (len(words) / sentences) - 84.6 * (syllables / len(words))
    grade = 0.39 * (len(words) / sentences) + 11.8 * (syllables / len(words)) - 15.59
    ease = max(0, min(100, ease))
    label = ("very easy" if ease >= 80 else "easy" if ease >= 60 else
             "fairly hard" if ease >= 40 else "hard" if ease >= 20 else "very hard")
    return (f"reading ease {_num(round(ease))} out of 100, {label}, about grade "
            f"{_num(round(max(1, grade)))}, {_num(len(words))} words in {_num(sentences)} sentences")


def slugify(text: str = "") -> str:
    """A URL-friendly slug from a title."""
    raw = str(text or "").strip()
    if not raw:
        return "Tell me the title to turn into a slug"
    normalized = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    return slug or "nothing usable"


def anonymize_text(text: str = "") -> str:
    """Redact emails, phone numbers and links from a text."""
    raw = str(text or "")
    if not raw.strip():
        return "Tell me the text to redact"
    count = 0

    def redact(pattern, label, value):
        nonlocal count

        def replace(_match):
            nonlocal count
            count += 1
            return label

        return re.sub(pattern, replace, value)

    result = redact(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email]", raw)
    result = redact(r"https?://\S+|www\.\S+", "[link]", result)
    result = redact(r"\+?\d[\d\s().-]{6,}\d", "[phone]", result)
    return f"{result} ({count} items redacted)" if count else "I found nothing to redact"


def extract_entities(text: str = "") -> str:
    """Pull emails, links, phone numbers and dates from a text."""
    raw = str(text or "")
    if not raw.strip():
        return "Tell me the text to search"
    emails = sorted(set(re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", raw)))
    links = sorted({value.rstrip(".,;:!?)]}") for value in re.findall(r"https?://\S+|www\.\S+", raw)})
    phones = sorted(set(re.findall(r"\+?\d[\d\s().-]{6,}\d", raw)))
    dates = sorted(set(re.findall(
        r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b|"
        r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)"
        r"\s+\d{1,2}\b", raw, re.IGNORECASE)))
    parts = []
    if emails:
        parts.append("emails: " + ", ".join(emails[:3]))
    if links:
        parts.append("links: " + ", ".join(links[:3]))
    if phones:
        parts.append("phone numbers: " + ", ".join(phones[:3]))
    if dates:
        parts.append("dates: " + ", ".join(dates[:3]))
    return "; ".join(parts) if parts else "I found no emails, links, phone numbers or dates"


# ---- fun --------------------------------------------------------------------
_RIDDLES = [
    ("What has keys but cannot open locks?", "a piano"),
    ("What has hands but cannot clap?", "a clock"),
    ("What has a head and a tail but no body?", "a coin"),
    ("What gets wetter the more it dries?", "a towel"),
    ("What has many teeth but cannot bite?", "a comb"),
    ("What has one eye but cannot see?", "a needle"),
    ("What goes up but never comes down?", "your age"),
    ("What has a neck but no head?", "a bottle"),
    ("What has cities but no houses, forests but no trees, and water but no fish?", "a map"),
    ("What can travel around the world while staying in a corner?", "a stamp"),
    ("What is full of holes but still holds water?", "a sponge"),
    ("What belongs to you but other people use it more than you do?", "your name"),
    ("What has a bottom at the top?", "your legs"),
    ("What has four wheels and flies?", "a garbage truck"),
    ("What building has the most stories?", "a library"),
]
_LAST_RIDDLE = None


def riddle(action: str = "ask") -> str:
    """Ask a riddle, or reveal the answer to the last one."""
    global _LAST_RIDDLE
    if "answer" in (action or "").lower() or "solution" in (action or "").lower():
        if not _LAST_RIDDLE:
            return "I have not asked a riddle yet"
        return f"the answer is {_LAST_RIDDLE[1]}"
    _LAST_RIDDLE = random.choice(_RIDDLES)
    return _LAST_RIDDLE[0]


_WOULD_YOU = [
    ("be able to fly", "be able to turn invisible"),
    ("always be ten minutes late", "always be twenty minutes early"),
    ("have a pet dragon", "have a pet unicorn"),
    ("know every language", "play every instrument"),
    ("live by the sea", "live in the mountains"),
    ("never need sleep", "never need food"),
    ("travel to the past", "travel to the future"),
    ("have unlimited books", "have unlimited music"),
    ("be the funniest person in the room", "be the smartest person in the room"),
    ("have a house with a pool", "have a house with a huge garden"),
    ("only eat sweet food", "only eat salty food"),
    ("always have to sing instead of speak", "always have to dance instead of walk"),
]


def would_you_rather() -> str:
    """A random would-you-rather question."""
    first, second = random.choice(_WOULD_YOU)
    return f"would you rather {first} or {second}?"


_STORY_STARTERS = [
    "The last train was empty, except for one passenger who knew your name.",
    "You found a door in your house that was not there yesterday.",
    "The town clock stopped at exactly midnight, and nobody noticed but you.",
    "A letter arrived with your handwriting on the envelope, dated next year.",
    "The cat brought home a key instead of a mouse.",
    "Every mirror in the hotel showed the room as it was fifty years ago.",
    "You woke up with a map drawn on your arm and no memory of the night before.",
    "The library book had notes in the margin that answered your question.",
    "A stranger left a suitcase on your doorstep with a note that said, do not open until Sunday.",
    "The radio played a song that had not been written yet.",
    "You inherited a lighthouse, and the first night the light turned on by itself.",
    "The elevator stopped at a floor that was not on the panel.",
    "Your phone rang from your own number.",
    "The garden grew a plant nobody had planted, and it was already in bloom.",
    "A bird started repeating the last thing you said before you forgot it.",
]


def story_starter() -> str:
    """A creative writing prompt."""
    return random.choice(_STORY_STARTERS)


# ---- music and school -------------------------------------------------------
_NOTE_SHARP = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_NOTE_FLAT = {"Db": "C#", "Eb": "D#", "Gb": "F#", "Ab": "G#", "Bb": "A#", "Cb": "B", "Fb": "E"}
_CHORD_RE = re.compile(
    r"\b([A-G])([#b]?)"
    r"((?:maj|min|m|dim|aug|sus|add|M)?(?:7|9|11|13|6|5|4|2)?(?:sus[24])?(?:\([^)]*\))?)?"
    r"(?:/([A-G])([#b]?))?\b"
)


def _shift_note(note: str, semitones: int) -> str:
    letter = note[0].upper()
    accidental = note[1:2]
    base = _NOTE_FLAT.get(letter + accidental, letter + accidental)
    return _NOTE_SHARP[(_NOTE_SHARP.index(base) + semitones) % 12]


def transpose_chords(progression: str = "", semitones: str = "2") -> str:
    """Transpose a chord progression by a number of semitones."""
    text = str(progression or "").strip()
    if not text:
        return "Tell me the chords, like C G Am F"
    try:
        shift = int(_first_float(semitones, 2))
    except (TypeError, ValueError):
        shift = 2

    def replace(match):
        root = match.group(1) + (match.group(2) or "")
        quality = match.group(3) or ""
        bass = match.group(4)
        bass_accidental = match.group(5) or ""
        result = _shift_note(root, shift) + quality
        if bass:
            result += "/" + _shift_note(bass + bass_accidental, shift)
        return result

    return _CHORD_RE.sub(replace, text)


# ---- music playback and discovery ------------------------------------------
_ITUNES_SEARCH = "https://itunes.apple.com/search"
_MUSIC_ENTITY = {"song": "song", "album": "album", "artist": "musicArtist"}


def _music_kind(kind: str = "song") -> str:
    low = (kind or "song").strip().lower()
    if low.startswith(("album", "record", "lp", "ep")):
        return "album"
    if low.startswith(("artist", "band", "singer", "musician")):
        return "artist"
    return "song"


def _music_results(query: str, entity: str, count: int) -> list:
    """iTunes search results, or an empty list when the service is unreachable."""
    data = _get(_ITUNES_SEARCH, {"term": query, "entity": entity, "limit": count})
    if not isinstance(data, dict):
        return []
    return [item for item in (data.get("results") or []) if isinstance(item, dict)]


def _music_title(raw: str) -> str:
    """Decode a title taken from YouTube's JSON without trusting it."""
    try:
        return json.loads(f'"{raw}"')
    except (TypeError, ValueError):
        return _html.unescape(raw)


# The host chooses where "play music" comes out. The PC host opens the browser;
# the ESP32 bridge sets this to "esp32" and takes the queued job itself.
_AUDIO_TARGET = "pc"
_MUSIC_REQUESTS: "queue.Queue" = queue.Queue()


def set_audio_target(target: str) -> None:
    """Tell the tools whether the active host is the PC or the ESP32 speaker."""
    global _AUDIO_TARGET
    _AUDIO_TARGET = "esp32" if str(target or "").strip().lower() in {
        "esp32", "esp", "device", "speaker",
    } else "pc"


def take_music_request():
    """The next queued music job, or None. The ESP bridge calls this after a turn."""
    try:
        return _MUSIC_REQUESTS.get_nowait()
    except queue.Empty:
        return None


def clear_music_requests() -> None:
    """Drop stale jobs before a new turn (a failed turn must not play old music)."""
    while True:
        try:
            _MUSIC_REQUESTS.get_nowait()
        except queue.Empty:
            return


def play_music(query: str = "") -> str:
    """Play the best YouTube match for a song, artist or genre."""
    query = " ".join((query or "").split())
    if not query:
        return "Tell me what song, artist or genre to play"
    if _AUDIO_TARGET == "esp32":
        try:
            from .music import MusicError, MusicJob, available, display_title, search_music
        except ImportError:  # run directly: python LLM/tools.py
            from music import MusicError, MusicJob, available, display_title, search_music
        ok, reason = available()
        if not ok:
            return reason
        try:
            request = search_music(query)
            _MUSIC_REQUESTS.put(MusicJob(request).start())
        except MusicError as exc:
            return str(exc)
        return display_title(request.title)
    search = "https://www.youtube.com/results"
    try:
        response = _req("GET", search, params={"search_query": query}, headers=_BROWSER, timeout=10)
    except requests.RequestException:
        response = None
    video_id, title = "", ""
    if response is not None and response.status_code == 200:
        page = response.text
        match = re.search(r'"videoRenderer":\{"videoId":"([\w-]{11})"', page)
        if match:
            video_id = match.group(1)
            block = page[match.start():match.start() + 3000]
            found = re.search(r'"title":\{"runs":\[\{"text":"((?:\\.|[^"\\])*)"', block)
            if found:
                title = _music_title(found.group(1))
    if video_id:
        try:
            opened = webbrowser.open(f"https://www.youtube.com/watch?v={video_id}")
        except webbrowser.Error:
            opened = False
        if opened:
            return f"Playing {title}" if title else f"Playing {query}"
        return f"I found {title or query} but could not open a browser"
    try:
        opened = webbrowser.open(f"{search}?search_query={quote(query)}")
    except webbrowser.Error:
        opened = False
    return f"Opening YouTube search for {query}" if opened else "I could not open a browser"


def music_search(query: str = "", kind: str = "song", count: str = "5") -> str:
    """Find songs, albums or artists and describe the best matches."""
    query = " ".join((query or "").split())
    if not query:
        return "Tell me what music to search for"
    kind = _music_kind(kind)
    try:
        limit = int(min(8, max(1, _amount(count) or 5)))
    except (TypeError, ValueError):
        limit = 5
    results = _music_results(query, _MUSIC_ENTITY[kind], limit)
    lines = []
    for item in results[:limit]:
        if kind == "artist":
            name = str(item.get("artistName") or "").strip()
            genre = str(item.get("primaryGenreName") or "").strip()
            if name:
                lines.append(f"{name}, {genre}" if genre else name)
            continue
        name = str(item.get("trackName" if kind == "song" else "collectionName") or "").strip()
        artist = str(item.get("artistName") or "").strip()
        year = str(item.get("releaseDate") or "")[:4]
        details = [f"by {artist}"] if artist else []
        if kind == "song":
            album = str(item.get("collectionName") or "").strip()
            if album:
                details.append(f"from {album}")
        elif isinstance(item.get("trackCount"), int):
            details.append(f"{_num(item['trackCount'])} tracks")
        if year:
            details.append(year)
        if name:
            lines.append(f"{name}, {', '.join(details)}" if details else name)
    if not lines:
        return f"I could not find any {kind}s matching {query}"
    plural = {"song": "songs", "album": "albums", "artist": "artists"}[kind]
    return f"Top {plural} for {query}: " + "; ".join(f"{i}) {line}" for i, line in enumerate(lines, 1))


def music_lyrics(title: str = "", artist: str = "", lines: str = "8") -> str:
    """The first lines of a song's lyrics."""
    title = " ".join((title or "").split())
    artist = " ".join((artist or "").split())
    if not title:
        return "Tell me which song"
    try:
        limit = int(min(20, max(1, _amount(lines) or 8)))
    except (TypeError, ValueError):
        limit = 8
    results = _music_results(" ".join(x for x in (title, artist) if x), "song", 1)
    found_title, found_artist = title, artist
    if results:
        found_title = str(results[0].get("trackName") or title).strip()
        found_artist = str(results[0].get("artistName") or artist).strip()
    if not found_artist:
        match = re.match(r"(.+?)\s+by\s+(.+)", title, re.IGNORECASE)
        if match:
            found_title, found_artist = match.group(1).strip(), match.group(2).strip()
    if not found_artist:
        return f"I could not find the artist for {title}"
    data = _get(f"https://api.lyrics.ovh/v1/{quote(found_artist, safe='')}/{quote(found_title, safe='')}")
    text = data.get("lyrics") if isinstance(data, dict) else ""
    if not isinstance(text, str) or not text.strip():
        return f"I could not find the lyrics for {found_title} by {found_artist}"
    clean = [line.strip() for line in text.replace("\r", "").split("\n") if line.strip()]
    if not clean:
        return f"I could not find the lyrics for {found_title} by {found_artist}"
    snippet = ""
    for line in clean[:limit]:
        line = line.rstrip(".")
        if snippet:
            snippet += " " if snippet.endswith((".", "!", "?")) else ". "
        snippet += line
    return f"Lyrics for {found_title} by {found_artist}: {snippet}"


def _music_chart_results(code: str, count: int) -> list:
    data = _get(f"https://rss.applemarketingtools.com/api/v2/{code.lower()}/music/most-played/{count}/songs.json")
    feed = (data or {}).get("feed") if isinstance(data, dict) else {}
    return [item for item in ((feed or {}).get("results") or []) if isinstance(item, dict)]


def music_charts(country: str = "", count: str = "5") -> str:
    """The most-played songs in a country right now."""
    country = " ".join((country or "").split())
    country = re.sub(r"^(?:the|in)\s+", "", country, flags=re.IGNORECASE)
    code = _country_code(country)
    if not code:
        return f"I could not find music charts for {country}"
    try:
        limit = int(min(10, max(1, _amount(count) or 5)))
    except (TypeError, ValueError):
        limit = 5
    results = _music_chart_results(code, limit)
    label = country.upper() if len(country) <= 3 and country.isalpha() else country.title()
    if not results and code.upper() != "US":
        results = _music_chart_results("US", limit)
        label = "the US"
    songs = []
    for item in results[:limit]:
        name = str(item.get("name") or "").strip()
        artist = str(item.get("artistName") or "").strip()
        if name:
            songs.append(f"{name} by {artist}" if artist else name)
    if not songs:
        return "I could not read the music charts right now"
    where = f" in {label}" if label else " in your country"
    return f"Top songs{where}: " + "; ".join(f"{i}) {song}" for i, song in enumerate(songs, 1))


_GRADE_POINTS = {
    "A+": 4.0, "A": 4.0, "A-": 3.7, "B+": 3.3, "B": 3.0, "B-": 2.7,
    "C+": 2.3, "C": 2.0, "C-": 1.7, "D+": 1.3, "D": 1.0, "D-": 0.7, "F": 0.0,
}


def gpa_calculator(grades: str = "", credits: str = "") -> str:
    """GPA from letter grades and optional credits."""
    found = re.findall(r"\b([A-F])([+-]?)(?=[\s,;]|$)", str(grades or "").upper())
    if not found:
        return "Tell me the grades, like A, B+ and C"
    points = [_GRADE_POINTS.get(letter + sign, 0.0) for letter, sign in found]
    credit_values = _floats(credits)
    if credit_values and len(credit_values) >= len(points):
        weights = credit_values[:len(points)]
        gpa = sum(point * weight for point, weight in zip(points, weights)) / sum(weights)
        return f"your weighted GPA is {_num(round(gpa, 2))} over {_num(len(points))} grades"
    gpa = sum(points) / len(points)
    return f"your GPA is {_num(round(gpa, 2))} over {_num(len(points))} grades"


# ---- specs: how each tool is described to the model ------------------------
_MORE_SPECS5 = [
    _tool("remember_fact", "Remember any fact the user tells you so it can be recalled later. Use for 'remember that my passport is in the blue drawer', "
          "'remember I parked on level 3'.", {"fact": _text("The fact, as a short sentence, e.g. 'my passport is in the blue drawer'.")}, ["fact"]),
    _tool("recall_fact", "Recall something the user asked you to remember. Use for 'where is my passport', 'where did I park', 'what did I tell you about ...'.",
          {"query": _text("Keywords of what to find, e.g. 'passport'.")}, ["query"]),
    _tool("save_contact", "Save a person's phone number or email. Use for 'save Anna's number 123 456 789'.",
          {"name": _text("The person's name, e.g. 'Anna'."), "phone": _text("Phone number, e.g. '123 456 789'. Optional."),
           "email": _text("Email address. Optional.")}, ["name"]),
    _tool("get_contact", "Look up a saved contact. Use for 'what is Anna's number', 'what is Tom's email'.",
          {"name": _text("The person's name, e.g. 'Anna'.")}, ["name"]),
    _tool("log_mood", "Write down today's mood from 1 (awful) to 10 (great). Use for 'my mood is 7', 'I feel like a 4 today'.",
          {"mood": _text("A number from 1 to 10, e.g. '7'."), "note": _text("Optional short reason, e.g. 'stressful work day'.")}, ["mood"]),
    _tool("mood_trend", "How the logged mood went over the last week, month or year. Use for 'how has my mood been', 'mood this month'.",
          {"period": _text("'week', 'month' or 'year'. Default 'week'.")}),
    _tool("log_debt", "Track money lent or borrowed, or settle it. Use for 'Anna owes me 20', 'I owe Tom 15', 'Anna paid me back'.",
          {"who": _text("The other person, e.g. 'Anna'."), "amount": _text("Amount, e.g. '20'. Leave empty to settle everything."),
           "direction": _text("'owes me' (default), 'I owe', or 'paid back' to settle.")}, ["who"]),
    _tool("debts_summary", "Say who owes the user money and whom the user owes. Use for 'who owes me money', 'what do I owe Tom'.",
          {"who": _text("Optional person, e.g. 'Tom'. Leave empty for everybody.")}),
    _tool("add_subscription", "Save a recurring subscription with its price, or cancel one. Use for 'Netflix costs 13 a month', 'my gym is 300 a month', 'remove Netflix'.",
          {"name": _text("Service name, e.g. 'Netflix'."), "price": _text("Price, e.g. '13'. Use 'cancel' to remove it."),
           "cycle": _text("'monthly' (default), 'weekly', 'quarterly' or 'yearly'.")}, ["name", "price"]),
    _tool("subscriptions_total", "Total cost of all saved subscriptions per month and per year. Use for 'how much do I pay for subscriptions'."),
    _tool("set_budget", "Set a monthly spending budget, overall or for one category. Use for 'set my food budget to 400', 'my monthly budget is 2000'.",
          {"category": _text("Category like 'food'. Leave empty for the overall budget."), "amount": _text("Monthly amount, e.g. '400'.")}, ["amount"]),
    _tool("budget_status", "How much of the monthly budget is spent and left, based on logged expenses. Use for 'how is my budget', 'how much food budget is left'.",
          {"category": _text("Optional category like 'food'. Leave empty for all budgets.")}),
    _tool("media_control", "Control music or video playing on the PC. Use for 'pause the music', 'next song', 'previous track', 'mute the PC'.",
          {"action": _text("One of 'play', 'pause', 'next', 'previous', 'stop' or 'mute'.")}, ["action"]),
    _tool("open_website", "Open a website in the browser on the PC. Use for 'open YouTube', 'open my email', 'open GitHub'.",
          {"site": _text("A site name like 'youtube' or 'gmail'.")}, ["site"]),
    _tool("local_ip", "The local network address of the PC. Use for 'what is my local IP', 'what is the address of this computer'."),
    _tool("top_processes", "Which programs use the most memory or CPU on the PC. Use for 'what is slowing down my computer', 'what uses the most memory'.",
          {"by": _text("'memory' (default) or 'cpu'."), "count": _text("How many to name, 1 to 5. Default 3.")}),
    _tool("find_file", "Find a file on the PC by part of its name. Use for 'find my CV', 'where is the file invoice'.",
          {"name": _text("Part of the file name, e.g. 'invoice'."), "folder": _text("Optional folder in the home directory, e.g. 'documents'.")}, ["name"]),
    _tool("word_count", "Count words, characters and sentences of a text and the reading time. Use for 'how many words is this'.",
          {"text": _text("The text to count.")}, ["text"]),
    _tool("change_case", "Change the letter case of text. Use for 'make this uppercase', 'convert hello world to snake case', 'camel case my variable name'.",
          {"text": _text("The text, e.g. 'hello world'."), "style": _text("'upper', 'lower', 'title', 'sentence', 'snake', 'kebab', 'camel', 'pascal' or 'constant'.")}, ["text", "style"]),
    _tool("caesar_cipher", "Encode or decode a Caesar or ROT13 cipher. Use for 'rot13 hello', 'decode this with a shift of 5'.",
          {"text": _text("The text."), "shift": _text("Shift amount, e.g. '3', or 'rot13'. Default 13."), "mode": _text("'encode' (default) or 'decode'.")}, ["text"]),
    _tool("base64_tool", "Encode text to Base64 or decode Base64 back to text. Use for 'base64 encode hello', 'decode this base64'.",
          {"text": _text("The text or Base64 string."), "mode": _text("'encode' (default) or 'decode'.")}, ["text"]),
    _tool("hash_text", "Compute the MD5, SHA-1, SHA-256 or SHA-512 hash of a text. Use for 'sha256 of hello'.",
          {"text": _text("The text to hash."), "algorithm": _text("'md5', 'sha1', 'sha256' (default) or 'sha512'.")}, ["text"]),
    _tool("uuid_generator", "Generate random UUIDs. Use for 'give me a UUID', 'generate a unique id'.", {"count": _text("How many, 1 to 3. Default 1.")}),
    _tool("color_converter", "Convert a color between name, hex, RGB and HSL and name the closest color. Use for 'what is ff8800 in RGB', 'hex for orange'.",
          {"color": _text("A color: name 'orange', hex 'ff8800', RGB '255 136 0' or 'hsl 32 100 50'.")}, ["color"]),
    _tool("http_status_info", "Explain an HTTP status code. Use for 'what does error 404 mean', 'what is HTTP 503'.",
          {"code": _text("The code, e.g. '404'.")}, ["code"]),
    _tool("port_info", "Say which service uses a network port, or which port a service uses. Use for 'what runs on port 443', 'which port does SSH use'.",
          {"port": _text("A port number like '443' or a service name like 'ssh'.")}, ["port"]),
    _tool("cron_explain", "Explain a cron schedule expression in plain words. Use for 'what does 0 9 * * 1-5 mean in cron'.",
          {"expression": _text("The five-field cron expression, e.g. '0 9 * * 1-5'.")}, ["expression"]),
    _tool("periodic_element", "Facts about a chemical element: symbol, atomic number, mass and group. Use for 'what is element 26', 'atomic mass of gold', 'what does Fe stand for'.",
          {"element": _text("Name, symbol or atomic number, e.g. 'gold', 'Fe' or '26'.")}, ["element"]),
    _tool("planet_info", "Facts about a planet: distance, size, day, year, moons, gravity, and the user's weight there. Use for 'how long is a day on Mars', 'what would I weigh on Jupiter'.",
          {"planet": _text("The planet, e.g. 'Mars'."), "weight": _text("Optional body weight, e.g. '80 kg'.")}, ["planet"]),
    _tool("triangle_solver", "Solve a triangle: hypotenuse, a missing leg, area and angles from two legs, a leg and the hypotenuse, or three sides. Use for 'legs 3 and 4', 'hypotenuse 13 and leg 5', 'sides 5 6 7'.",
          {"known": _text("The known sides, e.g. 'legs 3 and 4' or 'hypotenuse 13 and leg 5' or 'sides 5 6 7'.")}, ["known"]),
    _tool("combinatorics", "Factorials, permutations and combinations. Use for 'what is 10 factorial', '10 choose 3', 'how many ways to arrange 3 of 8'.",
          {"n": _text("The total count n, e.g. '10'."), "r": _text("How many are picked, e.g. '3'. Leave empty for a factorial."),
           "kind": _text("'combinations' (default), 'permutations' or 'factorial'.")}, ["n"]),
    _tool("sequence_calc", "Fibonacci numbers and arithmetic or geometric sequences: the nth term and the sum. Use for 'the 20th Fibonacci number', 'sequence starting 2 step 3, the 10th term'.",
          {"sequence": _text("'fibonacci', 'arithmetic' or 'geometric'."), "first": _text("First term for arithmetic or geometric, e.g. '2'."),
           "step": _text("Difference (arithmetic) or ratio (geometric), e.g. '3'."), "n": _text("Which term, e.g. '10'.")}, ["sequence"]),
    _tool("light_travel_time", "How long light, or a car or probe, takes to reach a place in space or cover a distance. Use for 'how long does light take from the Sun', 'how far is Proxima Centauri in travel time'.",
          {"destination": _text("A place like 'moon', 'mars', 'proxima centauri', or a distance like '1000000 km'."),
           "speed": _text("Optional travel speed, e.g. '58000 km/h'. Default a car at 100 km/h.")}, ["destination"]),
    _tool("rule_of_72", "How long money takes to double at an interest rate, or the rate needed to double in some years. Use for 'when does my money double at 6 percent'.",
          {"rate": _text("Yearly interest rate in percent, e.g. '6'."), "years": _text("Years to double, e.g. '10'. Use instead of the rate.")}),
    _tool("profit_margin", "Profit, margin and markup from a cost and a selling price, or the price needed for a target margin. Use for 'cost 40 sells for 60', 'price for a 30 percent margin on 70'.",
          {"cost": _text("What it costs, e.g. '40'."), "price": _text("Selling price, e.g. '60'."), "margin": _text("Target margin in percent, e.g. '30'.")}, ["cost"]),
    _tool("loan_payoff", "Monthly payment and total interest of a loan, and how much sooner extra monthly payments finish it. Use for 'what if I pay 100 extra on my mortgage'.",
          {"principal": _text("Loan amount, e.g. '200000'."), "rate": _text("Yearly interest rate in percent, e.g. '5'."),
           "years": _text("Loan length in years, e.g. '20'."), "extra": _text("Extra payment per month, e.g. '100'. Optional.")}, ["principal", "rate", "years"]),
    _tool("body_fat", "Estimate body fat percentage from tape measurements (US Navy method). Use for 'estimate my body fat'.",
          {"gender": _text("'male' or 'female'."), "height": _text("Height, e.g. '180 cm' or '5 ft 10'."), "waist": _text("Waist at the navel, e.g. '85 cm'."),
           "neck": _text("Neck, e.g. '38 cm'."), "hip": _text("Hip, only for women, e.g. '98 cm'.")}, ["gender", "height", "waist", "neck"]),
    _tool("macro_split", "Split daily calories into grams of carbs, protein and fat for a goal. Use for 'macros for 2200 calories', 'protein for muscle gain on 2800 calories'.",
          {"calories": _text("Daily calories, e.g. '2200'."), "goal": _text("'balanced' (default), 'fat loss', 'muscle gain', 'low carb' or 'keto'.")}, ["calories"]),
    _tool("breathing_exercise", "Guide a breathing exercise. Use for 'help me calm down', 'box breathing', '4 7 8 breathing'.",
          {"style": _text("'box' (default), '4-7-8', 'calm' or 'belly'.")}),
    _tool("coffee_ratio", "Coffee and water amounts for a brew method. Use for 'how much coffee for 500 ml pour over', 'french press for 2 cups'.",
          {"method": _text("'pour over', 'french press', 'espresso', 'aeropress', 'moka', 'cold brew' or 'drip'."),
           "amount": _text("Water like '500 ml' or '2 cups', or coffee like '20 g'. Default one cup.")}, ["method"]),
    _tool("oven_temperature", "Convert oven temperatures between Celsius, Fahrenheit, gas mark and fan oven. Use for '350 Fahrenheit in Celsius', 'gas mark 4', '180 C fan'.",
          {"temperature": _text("e.g. '180 C', '350 F' or 'gas mark 4'.")}, ["temperature"]),
    _tool("hacker_news", "Top stories on Hacker News. Use for 'what is on Hacker News', 'top tech stories for developers'.", {"count": _text("How many, 1 to 5. Default 3.")}),
    _tool("xkcd", "Read an xkcd comic by its caption. Use for 'tell me today's xkcd', 'a random xkcd'.", {"which": _text("'latest' (default), 'random' or a comic number.")}),
    _tool("people_in_space", "Who is in space right now and on which craft. Use for 'who is in space', 'how many astronauts are in orbit'."),
    _tool("read_rss", "Read the latest headlines from any RSS or Atom feed URL. Use for 'read me this feed', 'latest from <site feed>'.",
          {"url": _text("The feed URL, e.g. 'https://example.com/feed.xml'."), "count": _text("How many, 1 to 5. Default 3.")}, ["url"]),
    _tool("tv_next_episode", "When the next episode of a TV show airs. Use for 'when is the next episode of Severance', 'is there a new season of ...'.",
          {"show": _text("The show title, e.g. 'Severance'.")}, ["show"]),
    _tool("game_deals", "Current discounts on PC games, or the cheapest price of one game. Use for 'any good game deals', 'is Hades on sale'.",
          {"game": _text("Optional game title, e.g. 'Hades'. Leave empty for the best deals."), "count": _text("How many, 1 to 5. Default 3.")}),
    _tool("dnd_spell", "Rules of a Dungeons and Dragons 5e spell. Use for 'what does fireball do', 'how does Shield work in D and D'.",
          {"spell": _text("The spell name, e.g. 'fireball'.")}, ["spell"]),
    _tool("postal_code", "Find which town a postal code belongs to. Use for 'which town is postal code 11000', 'what is ZIP 90210'.",
          {"code": _text("The postal code, e.g. '11000'."), "country": _text("Optional country or two-letter code, e.g. 'CZ'. Default is the home country.")}, ["code"]),
    _tool("mac_vendor", "Find the manufacturer of a network device from its MAC address. Use for 'who made the device with MAC 3C:5A:B4:12:34:56'.",
          {"mac": _text("The MAC address, e.g. '3C:5A:B4:12:34:56'.")}, ["mac"]),
]
_EXTRA_SPECS.extend(_MORE_SPECS5)

_MORE_SPECS6 = [
    _tool("weather_on_date", "The weather a place had on a past date. Use for 'what was the weather like yesterday', "
          "'how hot was it in Prague last Friday', 'was it raining on October 12'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city."),
           "date_text": _text("The day, e.g. 'yesterday', 'last Friday', 'October 12'.")}, ["date_text"]),
    _tool("air_quality_forecast", "Air quality and pollen for today or tomorrow. Use for 'how is the air quality', "
          "'is there a lot of pollen tomorrow', 'should I run outside today'.",
          {"location": _text("The place, e.g. 'Brno'. Leave empty for the home city."),
           "day": _text("'today' normally, or 'tomorrow'.")}),
    _tool("golden_hour", "The morning and evening golden hour and blue hour for photography. Use for "
          "'when is golden hour', 'when should I shoot photos today', 'blue hour tomorrow'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city."),
           "date_text": _text("The day, e.g. 'today' or 'tomorrow'.")}),
    _tool("aurora_forecast", "The current Kp index and whether the northern or southern lights could be visible. "
          "Use for 'will there be aurora tonight', 'northern lights forecast', 'is the aurora strong now'.",
          {"location": _text("The place, e.g. 'Tromso'. Leave empty for the home city.")}),
    _tool("sky_tonight", "Which bright planets are visible tonight and where to look. Use for "
          "'what can I see in the sky tonight', 'which planets are visible', 'is Jupiter up tonight'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city.")}),
    _tool("meteor_shower", "The next meteor shower peak, where to look and how bright the moon will be. Use for "
          "'when is the next meteor shower', 'will the Perseids be good this year', 'any shooting stars soon'.",
          {"when": _text("'next' normally, or the shower name, e.g. 'Perseids'.")}),
    _tool("reddit_top", "The top posts in a subreddit today. Use for 'what is on reddit', 'top posts in r/technology', "
          "'what is popular on reddit right now'.",
          {"subreddit": _text("The subreddit, e.g. 'technology'. Leave empty for the front page."),
           "count": _text("How many posts, e.g. '5'. Up to 10.")}),
    _tool("arxiv_search", "Recent research papers on a topic from arXiv. Use for 'find papers about ...', "
          "'latest research on black holes', 'search arxiv for transformers'.",
          {"query": _text("The topic, e.g. 'black holes'."),
           "count": _text("How many papers, e.g. '3'. Up to 5.")}, ["query"]),
    _tool("trending_searches", "What people are searching for right now in a country. Use for 'what is trending', "
          "'trending in Germany', 'what is everyone googling today'.",
          {"country": _text("The country, e.g. 'Czech Republic'. Leave empty for the home country.")}),
    _tool("stackoverflow_search", "Top Stack Overflow answers for a programming problem. Use for "
          "'how do I fix this in Python, search stack overflow', 'stack overflow on async await'.",
          {"query": _text("The problem, e.g. 'python read json file'."),
           "count": _text("How many results, e.g. '3'. Up to 5.")}, ["query"]),
    _tool("github_user", "Profile facts for a GitHub user: repositories and followers. Use for "
          "'who is torvalds on github', 'how many followers does ... have', 'github profile of ...'.",
          {"username": _text("The GitHub username, e.g. 'torvalds'.")}, ["username"]),
    _tool("domain_info", "Who registered a domain, when, and when it expires. Use for "
          "'who owns example.com', 'when was this domain registered', 'when does my domain expire'.",
          {"domain": _text("The domain, e.g. 'example.com'.")}, ["domain"]),
    _tool("link_preview", "The title and description of a web page. Use for 'what is this link about', "
          "'summarize this page', 'preview example.com/article'.",
          {"url": _text("The web address, e.g. 'example.com/article'.")}, ["url"]),
    _tool("word_origin", "Where a word comes from. Use for 'where does the word ... come from', "
          "'etymology of salary', 'origin of the word ...'.",
          {"word": _text("The word, e.g. 'salary'.")}, ["word"]),
    _tool("pronounce_word", "How to pronounce a word, with syllables and phonetics. Use for "
          "'how do you pronounce ...', 'how many syllables in ...', 'pronunciation of ...'.",
          {"word": _text("The word, e.g. 'epitome'.")}, ["word"]),
    _tool("acronym_expand", "What an acronym usually stands for. Use for 'what does NASA stand for', "
          "'what is GDP', 'expand the acronym ...'.",
          {"acronym": _text("The acronym, e.g. 'NASA'.")}, ["acronym"]),
    _tool("city_info", "Population, elevation, timezone and coordinates of a city. Use for "
          "'tell me about Lisbon', 'how big is Berlin', 'where is Cusco'.",
          {"city": _text("The city, e.g. 'Lisbon'.")}, ["city"]),
    _tool("movie_info", "Year, director and a short plot of a film. Use for 'tell me about the film ...', "
          "'who directed ...', 'what is ... about'.",
          {"title": _text("The film title, e.g. 'Inception'.")}, ["title"]),
    _tool("food_safety_temp", "The safe internal temperature for meat, fish, eggs and leftovers. Use for "
          "'what temperature should chicken be', 'is this pork cooked enough', 'safe temperature for leftovers'.",
          {"food": _text("The food, e.g. 'chicken'.")}, ["food"]),
    _tool("defrost_time", "How long food takes to thaw in the fridge, in water or in the microwave. Use for "
          "'how long does a kilo of chicken take to defrost', 'thawing time for a turkey'.",
          {"food": _text("The food, e.g. 'chicken'."),
           "weight": _text("The weight, e.g. '1.5 kilos'."),
           "method": _text("'fridge' normally. Also 'water' or 'microwave'.")}, ["food"]),
    _tool("wine_pairing", "A wine for a dish, with a cheaper alternative. Use for 'what wine goes with steak', "
          "'wine with salmon', 'pairing for a spicy curry'.",
          {"dish": _text("The dish, e.g. 'steak'.")}, ["dish"]),
    _tool("tea_brew", "Water temperature and steeping time for a tea. Use for 'how do I brew green tea', "
          "'what temperature for oolong', 'how long to steep black tea'.",
          {"tea": _text("The tea, e.g. 'green'.")}, ["tea"]),
    _tool("blood_pressure_check", "The category for a blood pressure reading. Use for 'is 130 over 85 high', "
          "'what does 120 over 80 mean', 'check my blood pressure reading'.",
          {"systolic": _text("The top number, e.g. '130'."),
           "diastolic": _text("The bottom number, e.g. '85'.")}, ["systolic", "diastolic"]),
    _tool("pregnancy_due_date", "Estimated due date from the last period or the conception date. Use for "
          "'when is my baby due', 'due date from June 3', 'how far along am I'.",
          {"last_period": _text("First day of the last period, e.g. 'June 3'. Leave empty if a conception date is given."),
           "conception": _text("The conception date, e.g. 'June 17'. Leave empty when the last period is given.")}),
    _tool("pet_food", "How much to feed a dog or a cat each day. Use for 'how much should I feed my dog', "
          "'food for a 4 kilo cat', 'how many calories does my puppy need'.",
          {"species": _text("'dog' or 'cat'. Include 'puppy', 'kitten' or 'senior' if relevant."),
           "weight": _text("The pet's weight, e.g. '12 kilos'."),
           "age": _text("Optional age or life stage, e.g. 'puppy'."),
           "activity": _text("'normal' normally. Also 'active', 'senior', 'diet'.")}, ["species", "weight"]),
    _tool("tile_calculator", "How many tiles a floor needs, including waste. Use for 'how many tiles for a 3 by 4 meter room', "
          "'tiles for 20 square meters with 60 by 60 tiles'.",
          {"room": _text("The floor size, e.g. '3 by 4 meters'."),
           "tile": _text("The tile size, e.g. '30 by 30 centimeters'."),
           "waste": _text("Extra percent for cuts, e.g. '10'.")}, ["room", "tile"]),
    _tool("concrete_calculator", "Concrete volume and bags for a slab. Use for 'how much concrete for a 4 by 3 meter slab', "
          "'concrete for a shed base 10 centimeters thick'.",
          {"length": _text("The length, e.g. '4 meters'."),
           "width": _text("The width, e.g. '3 meters'."),
           "thickness": _text("The thickness, e.g. '10 centimeters'.")}, ["length", "width", "thickness"]),
    _tool("wire_gauge", "Wire diameter, cross section and rough current rating for an AWG size. Use for "
          "'how thick is 12 gauge wire', 'how many amps can 18 AWG take', 'wire size for 20 amps'.",
          {"gauge": _text("The gauge, e.g. '12' or '18 AWG'.")}, ["gauge"]),
    _tool("solar_panels", "Rough solar system size and panel count from a monthly electricity bill. Use for "
          "'how many solar panels do I need', 'size a solar system for 900 kilowatt hours a month'.",
          {"monthly_kwh": _text("Monthly use in kilowatt hours, e.g. '900'."),
           "sun_hours": _text("Peak sun hours a day, e.g. '4'. Leave empty to assume four."),
           "panel_watts": _text("Panel size in watts, e.g. '400'. Leave empty for 400.")}, ["monthly_kwh"]),
    _tool("fit_check", "A starting clothing size from height and weight. Use for 'what size am I', "
          "'will a medium fit me at 180 centimeters and 80 kilos', 'what size in a slim fit'.",
          {"height": _text("Height, e.g. '178 centimeters'."),
           "weight": _text("Weight, e.g. '75 kilos'."),
           "fit": _text("'regular' normally. Also 'slim' or 'loose'.")}, ["height", "weight"]),
    _tool("inflation_adjust", "What an amount of money from one year is worth in another. Use for "
          "'what is 100 from 1990 worth today', 'adjust 5000 for inflation since 2005'.",
          {"amount": _text("The amount, e.g. '100'."),
           "from_year": _text("The starting year, e.g. '1990'."),
           "to_year": _text("The target year, e.g. '2026'. Leave empty for this year."),
           "country": _text("Optional country for its price index, e.g. 'Germany'. Leave empty for the home country.")},
          ["amount", "from_year", "to_year"]),
    _tool("credit_payoff", "How long a credit card or loan takes to clear at a fixed payment. Use for "
          "'how long to pay off 12000 at 24 percent paying 500 a month', 'credit card payoff time'.",
          {"balance": _text("The amount owed, e.g. '12000'."),
           "apr": _text("The yearly interest rate, e.g. '24 percent'."),
           "payment": _text("The monthly payment, e.g. '500'.")}, ["balance", "apr", "payment"]),
    _tool("emergency_fund", "How big an emergency fund should be and how much is missing. Use for "
          "'how much emergency fund do I need', 'is 3 months of expenses enough', 'emergency savings for 20000 a month'.",
          {"monthly_expenses": _text("Essential monthly expenses, e.g. '20000'."),
           "months": _text("Months of cover, e.g. '6'. Default six."),
           "saved": _text("How much is already saved, e.g. '50000'. Optional.")}, ["monthly_expenses"]),
    _tool("rent_affordability", "How much of an income the rent takes and what is usually affordable. Use for "
          "'is 15000 rent too much on 40000', 'how much rent can I afford', 'rent to income ratio'.",
          {"income": _text("Monthly take-home income, e.g. '40000'."),
           "rent": _text("Monthly rent, e.g. '15000'.")}, ["income", "rent"]),
    _tool("flight_time", "Approximate flying time between two places. Use for 'how long is the flight from Prague to Tokyo', "
          "'flying time to Lisbon', 'how many hours in the air'.",
          {"from_place": _text("The departure place, e.g. 'Prague'."),
           "to_place": _text("The destination, e.g. 'Tokyo'."),
           "cruise": _text("Optional cruise speed in kilometers per hour, e.g. '850'.")},
          ["from_place", "to_place"]),
    _tool("jet_lag_plan", "A plan for shifting sleep before a flight across time zones. Use for "
          "'how do I avoid jet lag to New York', 'jet lag plan for Tokyo', 'when should I sleep before flying'.",
          {"from_place": _text("The departure place, e.g. 'Prague'. Leave empty for here."),
           "to_place": _text("The destination, e.g. 'Tokyo'."),
           "days": _text("Days before the flight, e.g. '3'.")}, ["to_place"]),
    _tool("packing_list", "A packing list that follows the forecast at the destination. Use for "
          "'what should I pack for Lisbon', 'packing list for five days in the mountains', 'what to take to the beach'.",
          {"place": _text("The destination, e.g. 'Lisbon'."),
           "days": _text("How many nights, e.g. '5'."),
           "trip": _text("Optional trip type: 'business', 'beach', 'hiking' or 'camping'.")}, ["place", "days"]),
    _tool("power_plug", "Plug type, voltage and frequency for a country. Use for 'what plug does Japan use', "
          "'do I need an adapter for the UK', 'voltage in Brazil'.",
          {"country": _text("The country, e.g. 'Japan'.")}, ["country"]),
    _tool("log_journal", "Write a dated journal entry. Use for 'journal that I ...', 'write in my diary', "
          "'note down how today went'.",
          {"entry": _text("What to write, as the user said it, e.g. 'I walked by the river after work'.")}, ["entry"]),
    _tool("read_journal", "Read back journal entries for a day, a week or everything. Use for "
          "'what did I write today', 'read my journal from yesterday', 'what did I write this week'.",
          {"period": _text("'today' normally. Also 'yesterday', 'this week', 'last week', 'this month', 'all'.")}),
    _tool("weekly_review", "A summary of the last seven days: journal, spending, habits and mood. Use for "
          "'how was my week', 'weekly review', 'what did I do this week'."),
    _tool("grade_needed", "The final exam score needed to reach a target grade. Use for "
          "'what do I need on the final to get 90', 'grade needed if I have 78 and the final is 30 percent'.",
          {"current": _text("Current grade as a percentage, e.g. '78'."),
           "target": _text("Wanted overall grade, e.g. '90'."),
           "final_weight": _text("How much the final is worth, e.g. '30 percent'.")},
          ["current", "target", "final_weight"]),
    _tool("json_format", "Check whether JSON is valid and describe its shape. Use for 'is this JSON valid', "
          "'check this JSON', 'why is my JSON broken'.",
          {"text": _text("The JSON to check, e.g. '{\"a\": 1}'.")}, ["text"]),
    _tool("regex_test", "Test a regular expression against a text. Use for 'does this regex match', "
          "'test this pattern on this text', 'what does this regex find'.",
          {"pattern": _text("The regular expression, e.g. '\\d+'."),
           "text": _text("The text to test it on, e.g. 'order 1234 shipped'.")}, ["pattern", "text"]),
    _tool("jwt_decode", "Read the header and claims of a JWT without verifying it. Use for "
          "'decode this token', 'what is in this JWT', 'when does my token expire'.",
          {"token": _text("The token, with or without the word Bearer, e.g. 'eyJhbGciOi...'.")}, ["token"]),
    _tool("text_diff", "What changed between two pieces of text. Use for 'what changed between these two versions', "
          "'compare these two paragraphs', 'diff these texts'.",
          {"first": _text("The original text, e.g. 'the cat sat here'."),
           "second": _text("The changed text, e.g. 'the dog sat there'.")}, ["first", "second"]),
    _tool("rock_paper_scissors", "Play rock, paper, scissors. Use for 'let's play rock paper scissors', "
          "'rock paper scissors, I pick rock'.",
          {"choice": _text("'rock', 'paper' or 'scissors'.")}, ["choice"]),
    _tool("fortune_cookie", "A short fortune, for fun. Use for 'fortune cookie', 'tell me my fortune', 'give me a fortune'."),
    _tool("tarot_card", "Draw one tarot card for a question. Use for 'draw a tarot card', 'give me a tarot reading', "
          "'what does the tarot say about my week'.",
          {"question": _text("Optional question to focus the reading, e.g. 'my week'.")}),
    _tool("lottery_numbers", "Random lottery numbers for a named game. Use for 'give me lottery numbers', "
          "'eurojackpot numbers', 'powerball picks', 'six numbers from 49'.",
          {"game": _text("The game, e.g. 'Eurojackpot', 'Powerball' or '6 from 49'.")}),
]
_EXTRA_SPECS.extend(_MORE_SPECS6)

# ---- specs for the newest fifty more tools (batch 3) ------------------------
_MORE_SPECS7 = [
    # weather and outdoors
    _tool("snow_report", "Expected snowfall and snow depth for today or tomorrow. Use for 'will it snow today', "
          "'how much snow is coming tomorrow', 'is there snow on the ground in Prague'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city."),
           "day": _text("'today' normally, or 'tomorrow'.")}),
    _tool("driving_conditions", "Visibility, rain, wind and ice risk on the roads for the next hours. Use for "
          "'how are the roads', 'is it foggy for driving', 'driving conditions to work'.",
          {"location": _text("The place, e.g. 'Brno'. Leave empty for the home city."),
           "hours": _text("How many hours ahead, e.g. '6'. Up to twelve.")}),
    _tool("surf_report", "Wave height, period, direction and sea temperature. Use for 'how are the waves', "
          "'surf report for Biarritz', 'is the sea warm in Lisbon'.",
          {"location": _text("The coastal place, e.g. 'Biarritz'. Leave empty for the home city.")}),
    _tool("frost_risk", "Overnight low and whether frost is likely. Use for 'will it freeze tonight', "
          "'is there frost tonight', 'should I cover the plants'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city.")}),
    _tool("plant_water", "Whether the garden needs watering from recent and forecast rain. Use for "
          "'do I need to water the garden', 'is the lawn dry', 'watering advice for this week'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city.")}),
    _tool("laundry_drying", "Whether laundry will dry outside today. Use for 'can I hang laundry outside', "
          "'will the washing dry today', 'is it a good drying day'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city.")}),
    _tool("stargazing_conditions", "Cloud cover, moon brightness and the dark window for stargazing tonight. Use for "
          "'is it a good night for stargazing', 'will the sky be clear tonight', 'can I see stars tonight'.",
          {"location": _text("The place, e.g. 'Prague'. Leave empty for the home city.")}),
    _tool("constellation_info", "Facts, brightest star and best months for a constellation. Use for "
          "'tell me about Orion', 'when can I see Cassiopeia', 'what is the brightest star in Lyra'.",
          {"name": _text("The constellation, e.g. 'Orion'.")}, ["name"]),
    # home and garden
    _tool("wallpaper_calculator", "How many rolls of wallpaper a room needs, with pattern repeat and openings. Use for "
          "'how much wallpaper for a 4 by 5 meter room', 'wallpaper rolls for a room 2.6 meters high'.",
          {"room": _text("The room size, e.g. '4 by 5 meters'."),
           "height": _text("Wall height, e.g. '2.6 meters'. Default two and a half."),
           "openings": _text("Total area of doors and windows, e.g. '4 square meters'. Optional."),
           "roll": _text("Roll size, e.g. '0.53 by 10 meters'. Optional."),
           "repeat": _text("Pattern repeat, e.g. '30 centimeters'. Optional.")}, ["room"]),
    _tool("board_foot", "Board feet and cost from lumber dimensions. Use for 'how many board feet in ten 2 by 4s eight feet long', "
          "'price of this lumber per board foot'.",
          {"thickness": _text("Thickness, e.g. '2 inches'."),
           "width": _text("Width, e.g. '4 inches'."),
           "length": _text("Length, e.g. '8 feet'."),
           "quantity": _text("How many pieces, e.g. '10'. Default one."),
           "price": _text("Optional price per board foot, e.g. '12'.")}, ["thickness", "width", "length"]),
    _tool("roof_pitch", "Pitch ratio, angle and slope from a roof pitch. Use for 'what angle is a 6/12 roof', "
          "'convert 30 degrees to roof pitch', 'roof slope multiplier'.",
          {"pitch": _text("The pitch, e.g. '6/12' or '30 degrees'.")}, ["pitch"]),
    _tool("stair_calculator", "Risers, riser height and tread depth for a staircase. Use for 'how many steps for a 2.7 meter rise', "
          "'stair dimensions for a 2.5 meter floor height'.",
          {"total_rise": _text("The total rise, e.g. '2.7 meters'."),
           "tread": _text("Optional tread depth, e.g. '25 centimeters'.")}, ["total_rise"]),
    _tool("mulch_calculator", "Mulch or soil volume and bags for a bed. Use for 'how much mulch for a 4 by 5 meter bed', "
          "'soil for 20 square meters 5 centimeters deep'.",
          {"area": _text("The bed area, e.g. '4 by 5 meters' or '20 square meters'."),
           "depth": _text("Depth, e.g. '5 centimeters'. Default five.")}, ["area"]),
    _tool("grass_seed", "Grass seed quantity for a lawn. Use for 'how much grass seed for 100 square meters', "
          "'seed a lawn of 200 square meters'.",
          {"area": _text("The lawn area, e.g. '100 square meters'."),
           "rate": _text("Seeding rate, e.g. '30 grams per square meter'. Optional.")}, ["area"]),
    _tool("fence_calculator", "Posts, panels and concrete for a fence run. Use for 'how many posts for 20 meters of fence', "
          "'materials for a 30 meter fence'.",
          {"length": _text("The fence length, e.g. '20 meters'."),
           "spacing": _text("Post spacing, e.g. '2.4 meters'. Optional."),
           "panel": _text("Panel width, e.g. '1.8 meters'. Optional."),
           "concrete": _text("Bags of concrete per post, e.g. '2'. Optional.")}, ["length"]),
    _tool("room_heating", "Heater or air conditioner size for a room. Use for 'what size heater for a 4 by 5 meter room', "
          "'how many BTU to cool this room', 'radiator size for a bedroom'.",
          {"room": _text("The room size, e.g. '4 by 5 meters'."),
           "height": _text("Ceiling height, e.g. '2.5 meters'. Optional."),
           "insulation": _text("'average' normally. Also 'poor' or 'good'.")}, ["room"]),
    # kitchen
    _tool("rice_ratio", "Water ratio and cooking time by rice type. Use for 'how much water for basmati rice', "
          "'how long to cook brown rice', 'rice to water ratio for two cups'.",
          {"rice": _text("The rice, e.g. 'basmati'. Also 'white', 'brown', 'jasmine', 'sushi', 'wild', 'risotto'."),
           "cups": _text("How many cups of rice, e.g. '2'. Default one.")}),
    _tool("pizza_dough", "Flour, water, yeast and salt for a number of pizzas. Use for 'pizza dough for four pizzas', "
          "'how much flour for six dough balls of 250 grams'.",
          {"count": _text("How many pizzas, e.g. '4'."),
           "ball_weight": _text("Dough per pizza in grams, e.g. '250'. Default 250.")}),
    _tool("brine_calculator", "Salt and water for wet or dry brining. Use for 'how much salt to brine a chicken', "
          "'dry brine for a 2 kilo pork roast', 'wet brine ratio'.",
          {"weight": _text("Weight of the meat, e.g. '2 kilos'."),
           "style": _text("'wet' normally, or 'dry'.")}, ["weight"]),
    _tool("cake_pan", "Convert a recipe between pan sizes. Use for 'batter for a 20 centimeter round pan in a square pan', "
          "'how to scale a cake recipe for a bigger tin'.",
          {"pan_from": _text("The original pan, e.g. '20 centimeter round pan'."),
           "pan_to": _text("The new pan, e.g. '20 centimeter square pan'.")}, ["pan_from", "pan_to"]),
    _tool("spice_substitute", "A substitute for a spice or herb. Use for 'what can I use instead of cumin', "
          "'substitute for fresh basil', 'no cinnamon what else'.",
          {"spice": _text("The spice or herb, e.g. 'cumin'.")}, ["spice"]),
    _tool("freezer_storage", "How long a food keeps in the fridge and freezer. Use for 'how long can I freeze chicken', "
          "'is this soup still good', 'fridge life of cooked rice'.",
          {"food": _text("The food, e.g. 'chicken'.")}, ["food"]),
    # health
    _tool("a1c_convert", "Convert HbA1c between percent and mmol/mol, with estimated average glucose. Use for "
          "'what is 5.7 percent in mmol', 'convert 39 mmol/mol to percent', 'average glucose from my A1c'.",
          {"value": _text("The HbA1c value, e.g. '5.7'."),
           "unit": _text("'percent' normally, or 'mmol/mol'. Optional.")}, ["value"]),
    _tool("cholesterol_ratio", "Total cholesterol to HDL ratio. Use for 'is 200 over 50 a good cholesterol ratio', "
          "'what is my cholesterol ratio', 'total to HDL ratio'.",
          {"total": _text("Total cholesterol, e.g. '200'."),
           "hdl": _text("HDL cholesterol, e.g. '50'.")}, ["total", "hdl"]),
    _tool("ideal_weight", "Healthy weight range and a rough ideal weight for a height. Use for 'what should I weigh at 175 centimeters', "
          "'healthy weight for my height', 'ideal weight for a woman'.",
          {"height": _text("The height, e.g. '175 centimeters'."),
           "sex": _text("Optional 'male' or 'female'.")}, ["height"]),
    _tool("protein_target", "Daily protein grams by weight and activity. Use for 'how much protein should I eat', "
          "'protein for 70 kilos and gym training', 'daily protein when losing weight'.",
          {"weight": _text("The body weight, e.g. '70 kilos'."),
           "activity": _text("Optional 'normal', 'active', 'athlete' or 'diet'.")}, ["weight"]),
    _tool("bac_estimate", "Rough blood alcohol estimate from standard drinks, weight and time. Use for "
          "'how drunk am I after three drinks', 'blood alcohol after two beers', 'am I okay to drive'. "
          "Always include the warning that this is only an estimate.",
          {"drinks": _text("Number of standard drinks, e.g. '3'."),
           "weight": _text("Body weight, e.g. '70 kilos'."),
           "hours": _text("Hours since the first drink, e.g. '1'. Optional."),
           "sex": _text("'male' normally, or 'female'.")}, ["drinks", "weight"]),
    # travel and everyday
    _tool("airport_lookup", "Airport name and city from an IATA code or city. Use for 'what airport is PRG', "
          "'airport in Lisbon', 'where is JFK'.",
          {"query": _text("The airport code or city, e.g. 'PRG' or 'Prague'.")}, ["query"]),
    _tool("emergency_numbers", "The emergency phone number for a country. Use for 'what is the emergency number in Japan', "
          "'do I call 911 in Spain', 'emergency number for the UK'.",
          {"country": _text("The country, e.g. 'Japan'.")}, ["country"]),
    _tool("shoe_size", "Convert a shoe size between EU, US, UK and centimetres. Use for 'what is EU 42 in US', "
          "'size 9 US in European shoes', 'shoe size conversion'.",
          {"size": _text("The size, e.g. '42'."),
           "system": _text("Optional 'EU', 'US', 'US women', 'UK' or 'cm'.")}, ["size"]),
    _tool("ring_size", "Convert a ring size between US, UK, EU, circumference and diameter. Use for "
          "'what is US 7 in UK ring size', 'ring size 54 millimeters around', 'convert ring size'.",
          {"size": _text("The size, e.g. '7' or '54 millimeters'."),
           "system": _text("Optional 'US', 'UK', 'EU', 'circumference' or 'diameter'.")}, ["size"]),
    _tool("meeting_time_overlap", "The best overlapping working hours between two places. Use for "
          "'when can I call Tokyo from Prague', 'best meeting time with New York', 'working hours overlap'.",
          {"from_place": _text("Your place, e.g. 'Prague'. Leave empty for here."),
           "to_place": _text("The other place, e.g. 'Tokyo'."),
           "start": _text("Start of the working day, e.g. '9'. Optional."),
           "end": _text("End of the working day, e.g. '17'. Optional.")}, ["to_place"]),
    # tech and internet
    _tool("dns_records", "MX, TXT and NS records for a domain. Use for 'what are the DNS records for example.com', "
          "'mail server for my domain', 'check the TXT records'.",
          {"domain": _text("The domain, e.g. 'example.com'."),
           "record_type": _text("Optional 'MX', 'TXT', 'NS', 'A', 'AAAA' or 'CNAME'.")}, ["domain"]),
    _tool("email_validator", "Check the syntax and mail server of an email address. Use for 'is this email valid', "
          "'does this address exist', 'check the email domain'.",
          {"email": _text("The address, e.g. 'name@example.com'.")}, ["email"]),
    _tool("redirect_chain", "Where a web address redirects, and the final address. Use for 'where does this link go', "
          "'does this URL redirect', 'follow this redirect'.",
          {"url": _text("The web address, e.g. 'example.com/old'.")}, ["url"]),
    _tool("password_strength", "Estimate password strength and crack time. Use for 'is this password strong', "
          "'how long to crack this password', 'check my password'. Nothing leaves the device.",
          {"password": _text("The password to check, e.g. 'Tr0ub4dor&3'.")}, ["password"]),
    _tool("cron_next", "The next run times of a five-field cron expression. Use for 'when does 0 7 * * 1 run next', "
          "'next runs of this cron schedule', 'explain when this cron fires'.",
          {"expression": _text("The cron expression, e.g. '0 7 * * 1'."),
           "count": _text("How many run times, e.g. '3'. Up to ten.")}, ["expression"]),
    _tool("mime_type", "MIME type for a file extension, or extensions for a MIME type. Use for 'what MIME type is a PDF', "
          "'what extension does application/json use', 'file type for .docx'.",
          {"name": _text("The extension or MIME type, e.g. '.pdf' or 'application/json'.")}, ["name"]),
    _tool("chmod_calculator", "Convert between octal and symbolic file permissions. Use for 'what does chmod 755 mean', "
          "'convert rwxr-xr-x to octal', 'file permissions 644'.",
          {"value": _text("The permissions, e.g. '755' or 'rwxr-xr-x'.")}, ["value"]),
    _tool("user_agent_parse", "Browser and operating system from a user agent string. Use for 'what browser is this user agent', "
          "'parse this user agent', 'which OS is this'.",
          {"user_agent": _text("The user agent string, e.g. 'Mozilla/5.0 ... Chrome/120.0 ...'.")}, ["user_agent"]),
    _tool("xml_format", "Check whether XML is valid and describe it. Use for 'is this XML valid', 'check this XML', "
          "'what is the root element of this XML'.",
          {"text": _text("The XML to check, e.g. '<note><to>Ada</to></note>'.")}, ["text"]),
    # text and writing
    _tool("readability_score", "Reading ease and grade level of a text. Use for 'how readable is this text', "
          "'what grade level is this', 'reading difficulty of this paragraph'.",
          {"text": _text("The text to check, e.g. 'The cat sat on the mat.'")}, ["text"]),
    _tool("slugify", "A URL-friendly slug from a title. Use for 'make a slug from this title', 'URL slug for a blog post', "
          "'turn this into a link name'.",
          {"text": _text("The title, e.g. 'Ten Easy Dinners for Autumn'.")}, ["text"]),
    _tool("anonymize_text", "Redact emails, phone numbers and links from a text. Use for 'remove personal details', "
          "'anonymize this text', 'hide the emails in this message'.",
          {"text": _text("The text to redact, e.g. 'mail me at ada@example.com'.")}, ["text"]),
    _tool("extract_entities", "Pull emails, links, phone numbers and dates from a text. Use for 'find the emails in this text', "
          "'extract the links', 'what dates are mentioned'.",
          {"text": _text("The text to search, e.g. 'write to ada@example.com by October 12'.")}, ["text"]),
    # fun
    _tool("riddle", "Ask a riddle, or reveal the answer to the last one. Use for 'tell me a riddle', "
          "'give me a riddle', 'what was the answer'.",
          {"action": _text("'ask' normally, or 'answer' to reveal the last one.")}),
    _tool("would_you_rather", "A random would-you-rather question, for fun. Use for 'would you rather', "
          "'give me a would you rather question', 'ask me a dilemma'."),
    _tool("story_starter", "A creative writing prompt, for fun. Use for 'give me a story starter', "
          "'a writing prompt', 'help me start a story'."),
    # music and school
    _tool("transpose_chords", "Transpose a chord progression by a number of semitones. Use for 'transpose C G Am F up two semitones', "
          "'change this chord progression to another key', 'what are these chords in D'.",
          {"progression": _text("The chords, e.g. 'C G Am F'."),
           "semitones": _text("How many semitones, e.g. '2'. Negative goes down.")}, ["progression"]),
    _tool("gpa_calculator", "GPA from letter grades and optional credits. Use for 'what is my GPA with A, B+ and C', "
          "'calculate GPA from grades and credits', 'weighted GPA'.",
          {"grades": _text("The grades, e.g. 'A, B+ and C'."),
           "credits": _text("Optional credits in the same order, e.g. '3, 4, 3'.")}, ["grades"]),
]
_EXTRA_SPECS.extend(_MORE_SPECS7)

# ---- specs for the music tools ---------------------------------------------
_MORE_SPECS8 = [
    _tool("play_music", "Play a song, artist or genre on the active speaker. Use for 'play Bohemian Rhapsody', "
          "'put on some jazz', 'play music by Queen'.",
          {"query": _text("What to play, e.g. 'Bohemian Rhapsody by Queen' or 'jazz'.")}, ["query"]),
    _tool("music_search", "Find songs, albums or artists and say what matches. Use for 'find the song ...', "
          "'what albums does Queen have', 'search for music by Dua Lipa'.",
          {"query": _text("What to search for, e.g. 'Queen' or 'Bohemian Rhapsody'."),
           "kind": _text("'song' normally. Also 'album' or 'artist'."),
           "count": _text("How many matches, e.g. '5'. Up to eight.")}, ["query"]),
    _tool("music_lyrics", "The first lines of a song's lyrics. Use for 'what are the lyrics to Bohemian Rhapsody', "
          "'sing Wonderwall', 'lyrics for ...'.",
          {"title": _text("The song, e.g. 'Bohemian Rhapsody'."),
           "artist": _text("The artist, e.g. 'Queen'. Optional."),
           "lines": _text("How many lines, e.g. '8'. Up to twenty.")}, ["title"]),
    _tool("music_charts", "The most-played songs in a country right now. Use for 'top songs', "
          "'what is number one', 'music charts in the UK'.",
          {"country": _text("The country, e.g. 'UK'. Leave empty for the home country."),
           "count": _text("How many songs, e.g. '5'. Up to ten.")}),
]
_EXTRA_SPECS.extend(_MORE_SPECS8)

# ---- specs for the automation message block ---------------------------------
_MORE_SPECS9 = [
    _tool("say", "Speak a short message aloud, mainly as the action in a recurring reminder automation. "
          "Use for 'remind me every Monday to take pills' as a repeating reminder.",
          {"message": _text("The message to say, e.g. 'take your pills'.")}, ["message"]),
]
_EXTRA_SPECS.extend(_MORE_SPECS9)



_DISABLED = {n.strip().lower() for n in _env("DISABLED_TOOLS").split(",") if n.strip()}
TOOLS.extend(s for s in _EXTRA_SPECS if s["function"]["name"] not in _DISABLED)

TOOL_FUNCTIONS = {
    "get_weather": get_weather,
    "get_time": get_time,
    "get_news": get_news,
    "set_timer": set_timer,
    "set_reminder": set_reminder,
    "list_timers": list_timers,
    "cancel_timer": cancel_timer,
    "stopwatch": stopwatch,
    "set_volume": set_volume,
    "get_volume": get_volume,
}

_EXTRA_FUNCS = {
    "say": say, "calculate": calculate, "convert_units": convert_units, "convert_currency": convert_currency,
    "get_crypto_price": get_crypto_price, "define_word": define_word, "wiki_summary": wiki_summary,
    "translate": translate, "spell_word": spell_word, "world_time": world_time,
    "get_forecast": get_forecast, "get_sun_times": get_sun_times, "get_air_quality": get_air_quality,
    "days_until": days_until, "next_holiday": next_holiday, "moon_phase": moon_phase,
    "flip_coin": flip_coin, "roll_dice": roll_dice, "random_number": random_number,
    "pick_random": pick_random, "tell_joke": tell_joke, "fun_fact": fun_fact,
    "add_note": add_note, "read_notes": read_notes, "clear_notes": clear_notes,
    "add_to_list": add_to_list, "read_list": read_list, "remove_from_list": remove_from_list,
    "clear_list": clear_list, "pc_status": pc_status,
    "set_home_location": set_home_location, "daily_briefing": daily_briefing, "rain_check": rain_check,
    "tip_split": tip_split, "date_math": date_math, "distance_between": distance_between,
    "news_details": news_details, "animal_sound": animal_sound, "recipe_search": recipe_search,
    "get_stock_price": get_stock_price, "today_in_history": today_in_history, "trivia": trivia,
    "add_birthday": add_birthday, "get_birthdays": get_birthdays, "remove_birthday": remove_birthday,
    "log_expense": log_expense, "spending_summary": spending_summary, "undo_last_expense": undo_last_expense,
    "sleep_calculator": sleep_calculator, "magic_8ball": magic_8ball, "word_finder": word_finder,
    "inspire_me": inspire_me,
}

_EXTRA_FUNCS.update({
    "get_earthquakes": get_earthquakes, "iss_location": iss_location, "country_info": country_info,
    "public_ip": public_ip, "website_status": website_status, "github_repo": github_repo,
    "package_info": package_info, "cocktail_recipe": cocktail_recipe, "book_search": book_search,
    "music_artist": music_artist, "anime_info": anime_info, "pokemon_info": pokemon_info,
    "number_fact": number_fact, "cat_fact": cat_fact, "random_wikipedia": random_wikipedia,
    "get_pollen": get_pollen, "bmi": bmi, "daily_calories": daily_calories,
    "pace_calculator": pace_calculator, "fuel_cost": fuel_cost,
})

_EXTRA_FUNCS.update({
    "add_event": add_event, "get_events": get_events, "cancel_event": cancel_event, "log_habit": log_habit,
    "habit_stats": habit_stats, "convert_time": convert_time, "compare_deals": compare_deals, "loan_payment": loan_payment,
    "compound_interest": compound_interest, "vat_calculator": vat_calculator, "sports_scores": sports_scores,
    "smart_home": smart_home, "home_status": home_status, "wake_on_lan": wake_on_lan, "cook_timer": cook_timer,
    "recipe_by_ingredient": recipe_by_ingredient, "nutrition_info": nutrition_info, "name_day": name_day,
    "quick_workout": quick_workout,
})
_EXTRA_FUNCS.update({
    "uv_index": uv_index, "wind_info": wind_info, "password_generator": password_generator,
    "roman_numerals": roman_numerals, "number_to_words": number_to_words, "base_converter": base_converter,
    "ohms_law": ohms_law, "paint_calculator": paint_calculator, "calendar_facts": calendar_facts,
    "morse_code": morse_code, "heart_rate_zones": heart_rate_zones, "water_intake": water_intake,
    "electricity_cost": electricity_cost, "discount_calculator": discount_calculator,
    "statistics_summary": statistics_summary, "zodiac_sign": zodiac_sign, "ping_host": ping_host,
    "cooking_measure": cooking_measure, "download_time": download_time, "hourly_wage": hourly_wage,
})
_EXTRA_FUNCS.update({
    "what_to_wear": what_to_wear,
    "clock_change": clock_change,
    "long_weekends": long_weekends,
    "time_until": time_until,
    "ip_lookup": ip_lookup,
    "dns_lookup": dns_lookup,
    "ssl_expiry": ssl_expiry,
    "next_launch": next_launch,
    "pomodoro": pomodoro,
    "log_weight": log_weight,
    "weight_trend": weight_trend,
    "nato_alphabet": nato_alphabet,
    "anagram_check": anagram_check,
    "recipe_scaler": recipe_scaler,
    "one_rep_max": one_rep_max,
    "calories_burned": calories_burned,
    "race_predictor": race_predictor,
    "percentage_change": percentage_change,
    "savings_goal": savings_goal,
    "fraction_tools": fraction_tools,
    "number_theory": number_theory,
    "quadratic_solver": quadratic_solver,
    "shape_calculator": shape_calculator,
    "working_days": working_days,
    "fuel_economy": fuel_economy,
    "subnet_calculator": subnet_calculator,
    "led_resistor": led_resistor,
    "resistor_code": resistor_code,
    "battery_life": battery_life,
    "unix_time": unix_time,
})
# ---- the fifty more tools ------------------------------------------------
_NEW_FUNCS = {f.__name__: f for f in (
    remember_fact, recall_fact, save_contact, get_contact, log_mood, mood_trend, log_debt, debts_summary,
    add_subscription, subscriptions_total, set_budget, budget_status, media_control, open_website, local_ip,
    top_processes, find_file, word_count, change_case, caesar_cipher, base64_tool, hash_text, uuid_generator,
    color_converter, http_status_info, port_info, cron_explain, periodic_element, planet_info, triangle_solver,
    combinatorics, sequence_calc, light_travel_time, rule_of_72, profit_margin, loan_payoff, body_fat,
    macro_split, breathing_exercise, coffee_ratio, oven_temperature, hacker_news, xkcd, people_in_space,
    read_rss, tv_next_episode, game_deals, dnd_spell, postal_code, mac_vendor)}

_NEW_EXCLUDED = {
    "remember_fact", "recall_fact", "save_contact", "get_contact", "log_mood", "log_debt", "add_subscription",
    "set_budget", "media_control", "open_website", "find_file", "word_count", "change_case", "caesar_cipher",
    "base64_tool", "hash_text", "uuid_generator", "color_converter", "http_status_info", "port_info", "cron_explain",
    "periodic_element", "planet_info", "triangle_solver", "combinatorics", "sequence_calc", "light_travel_time",
    "rule_of_72", "profit_margin", "loan_payoff", "body_fat", "macro_split", "breathing_exercise", "coffee_ratio",
    "oven_temperature", "dnd_spell", "postal_code", "mac_vendor",
}

_EXTRA_FUNCS.update(_NEW_FUNCS)

# ---- the newest fifty tools ----------------------------------------------
_NEW_FUNCS2 = {f.__name__: f for f in (
    weather_on_date, air_quality_forecast, golden_hour, aurora_forecast, sky_tonight, meteor_shower,
    reddit_top, arxiv_search, trending_searches, stackoverflow_search, github_user, domain_info,
    link_preview, word_origin, pronounce_word, acronym_expand, city_info, movie_info, food_safety_temp,
    defrost_time, wine_pairing, tea_brew, blood_pressure_check, pregnancy_due_date, pet_food,
    tile_calculator, concrete_calculator, wire_gauge, solar_panels, fit_check, inflation_adjust,
    credit_payoff, emergency_fund, rent_affordability, flight_time, jet_lag_plan, packing_list,
    power_plug, log_journal, read_journal, weekly_review, grade_needed, json_format, regex_test,
    jwt_decode, text_diff, rock_paper_scissors, fortune_cookie, tarot_card, lottery_numbers)}

_EXTRA_FUNCS.update(_NEW_FUNCS2)

# ---- the newest fifty more tools (batch 3) --------------------------------
_NEW_FUNCS3 = {f.__name__: f for f in (
    snow_report, driving_conditions, surf_report, frost_risk, plant_water, laundry_drying,
    stargazing_conditions, constellation_info, wallpaper_calculator, board_foot, roof_pitch,
    stair_calculator, mulch_calculator, grass_seed, fence_calculator, room_heating, rice_ratio,
    pizza_dough, brine_calculator, cake_pan, spice_substitute, freezer_storage, a1c_convert,
    cholesterol_ratio, ideal_weight, protein_target, bac_estimate, airport_lookup, emergency_numbers,
    shoe_size, ring_size, meeting_time_overlap, dns_records, email_validator, redirect_chain,
    password_strength, cron_next, mime_type, chmod_calculator, user_agent_parse, xml_format,
    readability_score, slugify, anonymize_text, extract_entities, riddle, would_you_rather,
    story_starter, transpose_chords, gpa_calculator)}

_EXTRA_FUNCS.update(_NEW_FUNCS3)

# ---- music tools -----------------------------------------------------------
_NEW_FUNCS4 = {
    "play_music": play_music,
    "music_search": music_search,
    "music_lyrics": music_lyrics,
    "music_charts": music_charts,
}
_EXTRA_FUNCS.update(_NEW_FUNCS4)

# Input-only, personal or side-effect tools are not automation blocks. The
# read-only weather tools above stay schedulable for morning briefings.
_NEW_EXCLUDED3 = {
    "constellation_info", "wallpaper_calculator", "board_foot", "roof_pitch", "stair_calculator",
    "mulch_calculator", "grass_seed", "fence_calculator", "room_heating", "rice_ratio",
    "pizza_dough", "brine_calculator", "cake_pan", "spice_substitute", "freezer_storage",
    "a1c_convert", "cholesterol_ratio", "ideal_weight", "protein_target", "bac_estimate",
    "airport_lookup", "emergency_numbers", "shoe_size", "ring_size", "meeting_time_overlap",
    "dns_records", "email_validator", "redirect_chain", "password_strength", "cron_next",
    "mime_type", "chmod_calculator", "user_agent_parse", "xml_format", "readability_score",
    "slugify", "anonymize_text", "extract_entities", "riddle", "would_you_rather",
    "story_starter", "transpose_chords", "gpa_calculator",
}

# Playback and lyric lookup need a live request; keep them out of the automation catalog.
_NEW_EXCLUDED4 = {"play_music", "music_search", "music_lyrics"}

_NEW_EXCLUDED2 = {
    "weather_on_date", "reddit_top", "arxiv_search", "stackoverflow_search", "github_user", "domain_info",
    "link_preview", "word_origin", "pronounce_word", "acronym_expand", "city_info", "movie_info",
    "food_safety_temp", "defrost_time", "wine_pairing", "tea_brew", "blood_pressure_check",
    "pregnancy_due_date", "pet_food", "tile_calculator", "concrete_calculator", "wire_gauge",
    "solar_panels", "fit_check", "inflation_adjust", "credit_payoff", "emergency_fund",
    "rent_affordability", "flight_time", "jet_lag_plan", "packing_list", "power_plug", "log_journal",
    "read_journal", "grade_needed", "json_format", "regex_test", "jwt_decode", "text_diff",
    "rock_paper_scissors", "fortune_cookie", "tarot_card", "lottery_numbers",
}
TOOL_FUNCTIONS.update({n: f for n, f in _EXTRA_FUNCS.items() if n not in _DISABLED})

# Tools that make no sense inside a scheduled automation (they are for live conversation).
# set_volume stays available: "every night at 10 PM turn the volume down" is a fine automation.
AUTOMATION_EXCLUDED = {"set_timer", "set_reminder", "list_timers", "cancel_timer", "stopwatch", "get_volume"}
# Meaningless or harmful inside a scheduled automation (they need live input or change the user's data).
# Kept: forecast, sun times, air quality, crypto, currency, holidays, days_until, moon, joke, fun fact,
# read_list, read_notes, world_time, pc_status.
_EXTRA_AUTOMATION_EXCLUDED = {
    "calculate", "convert_units", "define_word", "wiki_summary", "translate", "spell_word",
    "flip_coin", "roll_dice", "random_number", "pick_random",
    "add_note", "clear_notes", "add_to_list", "remove_from_list", "clear_list",
    "set_home_location", "tip_split", "date_math", "distance_between",
    "news_details", "trivia", "add_birthday", "remove_birthday", "log_expense", "undo_last_expense",
    "sleep_calculator", "magic_8ball", "word_finder", "recipe_search",
    "bmi", "daily_calories", "pace_calculator", "fuel_cost",
}
_EXTRA_AUTOMATION_EXCLUDED |= {"add_event", "cancel_event", "log_habit", "convert_time", "compare_deals", "loan_payment",
                               "compound_interest", "vat_calculator", "cook_timer", "recipe_by_ingredient", "nutrition_info"}
# Calculators and converters need live input; uv_index, wind_info, ping_host and calendar_facts stay schedulable.
_EXTRA_AUTOMATION_EXCLUDED |= {"password_generator", "roman_numerals", "number_to_words", "base_converter",
                               "ohms_law", "paint_calculator", "morse_code", "heart_rate_zones", "water_intake",
                               "electricity_cost", "discount_calculator", "statistics_summary", "zodiac_sign",
                               "cooking_measure", "download_time", "hourly_wage"}
# New tools: the ones that need live input or change data are not automation blocks; what_to_wear, clock_change,
# long_weekends, ssl_expiry, next_launch and weight_trend stay schedulable.
_EXTRA_AUTOMATION_EXCLUDED |= {
    "time_until",
    "ip_lookup",
    "dns_lookup",
    "pomodoro",
    "log_weight",
    "nato_alphabet",
    "anagram_check",
    "recipe_scaler",
    "one_rep_max",
    "calories_burned",
    "race_predictor",
    "percentage_change",
    "savings_goal",
    "fraction_tools",
    "number_theory",
    "quadratic_solver",
    "shape_calculator",
    "working_days",
    "fuel_economy",
    "subnet_calculator",
    "led_resistor",
    "resistor_code",
    "battery_life",
    "unix_time",
}
_EXTRA_AUTOMATION_EXCLUDED |= _NEW_EXCLUDED
_EXTRA_AUTOMATION_EXCLUDED |= _NEW_EXCLUDED2
_EXTRA_AUTOMATION_EXCLUDED |= _NEW_EXCLUDED3
_EXTRA_AUTOMATION_EXCLUDED |= _NEW_EXCLUDED4
AUTOMATION_EXCLUDED |= _EXTRA_AUTOMATION_EXCLUDED


TOOL_TAG_RE = re.compile(
    r"<\s*(" + "|".join(re.escape(n) for n in sorted(TOOL_FUNCTIONS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


def _parse_value(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    text = text.strip("\\")  # tolerate escaped quotes: \"Prague\"
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _split_args(raw: str) -> list:
    parts, buf, depth, quote = [], [], 0, None
    for ch in raw:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _parse_args(raw: str):
    """Parse the inside of a tool tag into (args, kwargs).

    Accepts <tool; "Prague"/>, <tool; location="Prague"/>,
    <tool; {"location": "Prague"/> and <tool/> / <tool; />
    """
    raw = (raw or "").strip()
    if not raw:
        return [], {}
    if raw[0] in "{[":		# noqa: W191
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return [raw], {}
        if isinstance(parsed, dict):
            return [], parsed
        if isinstance(parsed, list):
            return parsed, {}
        return [parsed], {}
    args, kwargs = [], {}
    for item in _split_args(raw):
        if "=" in item and not item.startswith(("\"", "'")):
            key, _, value = item.partition("=")
            kwargs[key.strip()] = _parse_value(value)
        else:
            args.append(_parse_value(item))
    return args, kwargs


# Common names small models use instead of the parameter names in the catalog.
# Each alias lists the catalog names it may stand for, best first; only a name
# the function really has can win.
_PARAM_ALIASES = {
    "city": ("location", "from_place", "to_place"),
    "place": ("location", "from_place", "to_place"),
    "town": ("location", "from_place", "to_place"),
    "where": ("location", "from_place", "to_place"),
    "query": ("topic", "search", "question", "text", "word", "target"),
    "q": ("topic", "query", "text", "word", "target"),
    "search": ("topic", "query", "text", "word", "target"),
    "subject": ("topic", "title"), "about": ("topic", "title"),
    "lang": ("language",), "target": ("language", "to"),
    "to": ("to_unit", "to_place", "to_currency", "language"),
    "source": ("from_language", "from_place", "from_unit", "from_currency", "from_base"),
    "from": ("from_language", "from_place", "from_unit", "from_currency", "from_base"),
    "from_lang": ("from_language",),
    "message": ("text", "message", "title"), "msg": ("text", "message"),
    "phrase": ("text", "word"), "sentence": ("text",),
    "event": ("title",), "name": ("title",),
    "time": ("when", "time_text", "duration"),
    "date": ("when", "date_text", "day"), "at": ("when", "time_text"),
    "number": ("value", "count", "number"),
    "num": ("number", "value", "count"), "n": ("number", "value", "count"),
    "count": ("count", "number", "value"),
    "amount": ("value", "amount", "number"), "value": ("number", "value", "amount"),
    "term": ("word", "text"), "link": ("url", "link"),
}


def _string_arg(value) -> str:
    """Turn a parsed tag value into the plain string the tools expect."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(_string_arg(item) for item in value)
    if isinstance(value, dict):
        return ", ".join(f"{key} {_string_arg(item)}" for key, item in value.items())
    return str(value)


def _prepare_arguments(function, args, kwargs) -> dict:
    """Fit tag arguments to the tool's real parameters.

    Positional arguments fill the parameters in order, common alternate names
    ("city" for "location") are translated, values become strings, and anything
    the function does not accept is dropped instead of raising TypeError.
    """
    try:
        parameters = [p for p in inspect.signature(function).parameters.values()
                      if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    except (TypeError, ValueError):
        return {str(key): _string_arg(value) for key, value in (kwargs or {}).items()}
    names = [p.name for p in parameters]
    prepared = {}
    for name, value in zip(names, args or ()):
        prepared[name] = _string_arg(value)
    for key, value in (kwargs or {}).items():
        key = str(key)
        if key not in names:
            alias = next((candidate for candidate in _PARAM_ALIASES.get(key.lower(), ())
                          if candidate in names and candidate not in prepared), "")
            if not alias:
                continue
            key = alias
        if key not in prepared:
            prepared[key] = _string_arg(value)
    return prepared


def _call_tool_function(name: str, args, kwargs):
    """Run one tool with forgiving arguments; return (text, error)."""
    function = TOOL_FUNCTIONS.get(name)
    if function is None:
        return None, f"no tool named {name}"
    try:
        return str(function(**_prepare_arguments(function, args, kwargs))), ""
    except Exception as exc:
        return None, str(exc) or exc.__class__.__name__


def _find_tool_tags(text: str) -> list:
    """Return (start, end, name, raw_arguments) for every tool tag in text.

    The model very often forgets the slash of the closing "/>" and writes the
    tag as <get_news; "topic">; that half-written tag used to be left in the
    answer and read out loud, character by character. Both closings are
    accepted now, and the body is scanned by hand so a quoted value may hold
    '>' without cutting the tag short. A tag that is never closed at all is
    not a tag and is left alone.
    """
    found, last = [], 0
    for match in TOOL_TAG_RE.finditer(text):
        if match.start() < last:  # inside a tag that was already consumed
            continue
        name = match.group(1).lower()
        i, quote, escaped, depth = match.end(), None, False, 0
        while i < len(text):
            ch = text[i]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif quote:
                if ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif depth == 0 and ch == ">":
                stop = i - 1 if i > match.end() and text[i - 1] == "/" else i
                found.append((match.start(), i + 1, name, text[match.end():stop]))
                last = i + 1
                break
            i += 1
    return found


def resolve_tool_tags(text: str) -> tuple:
    """Replace every <tool; args/> tag in text with the tool's result.

    Returns (resolved_text, number_of_tool_calls). Tags that name an unknown
    tool, and tags that are never closed, are left untouched.
    """
    calls = 0
    pieces, last = [], 0
    for start, end, name, raw in _find_tool_tags(text):
        function = TOOL_FUNCTIONS.get(name)
        if function is None:
            continue
        raw = re.sub(r"^[;,]\s*", "", raw.strip())  # the separator after the name
        args, kwargs = _parse_args(raw)
        calls += 1
        result, error = _call_tool_function(name, args, kwargs)
        if error:
            result = "Sorry, I couldn't do that right now."
        pieces.append(text[last:start])
        pieces.append(result)
        last = end
    pieces.append(text[last:])
    return "".join(pieces), calls


def example_value(prop: dict) -> str:
    """Best sample value for a prompt example: an explicit example, then the first e.g. 'sample'."""
    if "example" in prop:
        return prop["example"]
    text = prop.get("description", "")
    match = (re.search(r"e\.g\.\s*'([^']+)'", text)
             or re.search(r"e\.g\.\s*\"([^\"]+)\"", text)
             or re.search(r"'([^']+)'", text)
             or re.search(r"\"([^\"]+)\"", text))
    return match.group(1) if match else "value"


# ---- per-request tool routing ----------------------------------------------
# The catalog is large. Sending every description to a small local model on
# every turn makes the prompt huge and buries the tool the user actually
# needs. Each turn shortlists a few tools by matching the request against
# tool names and descriptions, plus a small core that common voice turns need.

TOOL_GROUPS = {
    "Time, weather & sky": (
        "get_time", "get_weather", "get_forecast", "rain_check", "get_sun_times",
        "get_air_quality", "uv_index", "wind_info", "get_pollen", "moon_phase", "world_time",
        "convert_time", "days_until", "calendar_facts", "next_holiday", "name_day",
        "daily_briefing", "what_to_wear", "clock_change", "long_weekends", "time_until",
        "weather_on_date", "air_quality_forecast", "golden_hour", "aurora_forecast", "sky_tonight",
        "meteor_shower", "snow_report", "driving_conditions", "surf_report", "frost_risk",
        "plant_water", "laundry_drying", "stargazing_conditions", "constellation_info",
    ),
    "Travel & places": (
        "flight_time", "jet_lag_plan", "packing_list", "power_plug", "airport_lookup",
        "emergency_numbers", "shoe_size", "ring_size", "meeting_time_overlap",
    ),
    "News & internet": (
        "get_news", "news_details", "public_ip", "website_status", "ping_host", "github_repo",
        "package_info", "get_earthquakes", "iss_location", "sports_scores", "get_stock_price",
        "get_crypto_price", "convert_currency", "country_info", "ip_lookup", "dns_lookup",
        "ssl_expiry", "next_launch", "hacker_news", "read_rss", "reddit_top", "arxiv_search",
        "trending_searches", "stackoverflow_search", "github_user", "domain_info", "link_preview",
    ),
    "Timers & device": (
        "set_timer", "set_reminder", "list_timers", "cancel_timer", "stopwatch", "cook_timer",
        "set_volume", "get_volume", "pc_status", "smart_home", "home_status", "wake_on_lan",
        "pomodoro", "media_control", "open_website", "local_ip", "top_processes", "find_file", "say",
    ),
    "Notes, lists & calendar": (
        "add_note", "read_notes", "clear_notes", "add_to_list", "read_list", "remove_from_list",
        "clear_list", "add_event", "get_events", "cancel_event",
    ),
    "Personal tracking": (
        "log_habit", "habit_stats", "add_birthday", "get_birthdays", "remove_birthday",
        "log_expense", "spending_summary", "undo_last_expense", "set_home_location", "log_weight",
        "weight_trend", "remember_fact", "recall_fact", "save_contact", "get_contact", "log_mood",
        "mood_trend", "log_debt", "debts_summary", "add_subscription", "subscriptions_total",
        "set_budget", "budget_status", "log_journal", "read_journal", "weekly_review",
    ),
    "Knowledge & language": (
        "define_word", "wiki_summary", "translate", "spell_word", "morse_code", "word_finder",
        "today_in_history", "book_search", "anime_info", "pokemon_info", "random_wikipedia",
        "animal_sound", "nato_alphabet", "anagram_check", "word_count", "change_case",
        "caesar_cipher", "periodic_element", "planet_info", "postal_code", "word_origin",
        "pronounce_word", "acronym_expand", "city_info", "movie_info", "readability_score",
        "slugify", "anonymize_text", "extract_entities",
    ),
    "Food, health & fitness": (
        "recipe_search", "recipe_by_ingredient", "cooking_measure", "nutrition_info",
        "cocktail_recipe", "bmi", "daily_calories", "heart_rate_zones", "water_intake",
        "pace_calculator", "quick_workout", "sleep_calculator", "fuel_cost", "recipe_scaler",
        "one_rep_max", "calories_burned", "race_predictor", "body_fat", "macro_split",
        "breathing_exercise", "coffee_ratio", "oven_temperature", "food_safety_temp",
        "defrost_time", "wine_pairing", "tea_brew", "blood_pressure_check", "pregnancy_due_date",
        "pet_food", "fit_check", "rice_ratio", "pizza_dough", "brine_calculator", "cake_pan",
        "spice_substitute", "freezer_storage", "a1c_convert", "cholesterol_ratio", "ideal_weight",
        "protein_target", "bac_estimate",
    ),
    "Math & money": (
        "calculate", "statistics_summary", "roman_numerals", "number_to_words", "base_converter",
        "convert_units", "tip_split", "date_math", "distance_between", "compare_deals",
        "loan_payment", "compound_interest", "vat_calculator", "discount_calculator",
        "electricity_cost", "hourly_wage", "percentage_change", "savings_goal", "fraction_tools",
        "number_theory", "quadratic_solver", "shape_calculator", "working_days", "fuel_economy",
        "triangle_solver", "combinatorics", "sequence_calc", "light_travel_time", "rule_of_72",
        "profit_margin", "loan_payoff", "inflation_adjust", "credit_payoff", "emergency_fund",
        "rent_affordability", "grade_needed",
    ),
    "Tech & DIY": (
        "password_generator", "ohms_law", "paint_calculator", "download_time", "subnet_calculator",
        "led_resistor", "resistor_code", "battery_life", "unix_time", "base64_tool", "hash_text",
        "uuid_generator", "color_converter", "http_status_info", "port_info", "cron_explain",
        "mac_vendor", "tile_calculator", "concrete_calculator", "wire_gauge", "solar_panels",
        "json_format", "regex_test", "jwt_decode", "text_diff", "wallpaper_calculator",
        "board_foot", "roof_pitch", "stair_calculator", "mulch_calculator", "grass_seed",
        "fence_calculator", "room_heating", "dns_records", "email_validator", "redirect_chain",
        "password_strength", "cron_next", "mime_type", "chmod_calculator", "user_agent_parse",
        "xml_format",
    ),
    "Fun & randomness": (
        "flip_coin", "roll_dice", "random_number", "pick_random", "tell_joke", "fun_fact",
        "magic_8ball", "inspire_me", "cat_fact", "number_fact", "trivia", "zodiac_sign", "xkcd",
        "people_in_space", "tv_next_episode", "game_deals", "dnd_spell", "rock_paper_scissors",
        "fortune_cookie", "tarot_card", "lottery_numbers", "riddle", "would_you_rather",
        "story_starter", "gpa_calculator",
    ),
    "Music": (
        "play_music", "music_search", "music_lyrics", "music_charts", "music_artist",
        "transpose_chords",
    ),
}

# Tools that almost every voice turn may need, even when the wording does not
# match their description (short follow-ups like "and tomorrow?").
CORE_TOOLS = (
    "get_time", "get_weather", "get_forecast", "get_news",
    "set_timer", "set_reminder", "cancel_timer", "list_timers", "wiki_summary",
)

try:
    TOOL_LIMIT = max(1, int(_env("KATE_TOOL_LIMIT", "20")))
except ValueError:
    TOOL_LIMIT = 20

_STOP_WORDS = frozenset("""a an the is are was were be been being am do does did have has had
i you he she it we they me him her us them my your his its our their this that these those
what which who whom whose when where why how can could should would will shall may might must
to of in on at by for with about from as into like through after before between out up down
off over under again then once here there all any both each few more most other some such no
nor not only own same so than too very just also please tell give show find let make get got
want need know say said really quite maybe thanks thank hey hi hello ok okay top best quick
every""".split())

# Plain-language words that should also look for the word a tool description
# uses ("schedule" -> "calendar", "headline" -> "news").
_QUERY_SYNONYMS = {
    "schedule": ("calendar",), "agenda": ("calendar",),
    "headline": ("news",), "news": ("headline",),
    "spend": ("expense",), "spent": ("expense",), "expenses": ("expense",),
    "song": ("music",), "songs": ("music",),
    "sunset": ("sun",), "sunrise": ("sun",),
    "salary": ("wage",), "wage": ("salary",),
    "mortgage": ("loan",), "translation": ("translate",),
    "km": ("kilometers",), "kilometre": ("kilometers",), "kilometer": ("kilometers",),
    "miles": ("mile",),
}


def _stem(word: str) -> str:
    word = (word or "").lower()
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 4 and word.endswith("ed"):
        return word[:-2]
    if len(word) > 3 and word.endswith("es"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s"):
        return word[:-1]
    return word


def _tokens(text: str) -> list:
    return [_stem(word) for word in re.findall(r"[a-z0-9]+", (text or "").lower())]


_TOOL_INDEX = None


def _tool_index() -> tuple:
    """Lazily index the catalog for lexical retrieval: (docs, df, total)."""
    global _TOOL_INDEX
    if _TOOL_INDEX is None:
        docs, df = {}, collections.Counter()
        for spec in TOOLS:
            fn = spec.get("function", {})
            name = fn.get("name", "")
            if not name:
                continue
            description = fn.get("description", "")
            props = fn.get("parameters", {}).get("properties", {}) or {}
            name_tokens = {_stem(w) for w in name.split("_") if _stem(w) not in _STOP_WORDS}
            desc_text = " ".join([description, *map(str, props.keys())])
            desc_tokens = {t for t in _tokens(desc_text) if t not in _STOP_WORDS}
            ordered = " ".join(t for t in _tokens(desc_text) if t not in _STOP_WORDS)
            docs[name] = (desc_tokens, name_tokens, ordered)
            df.update(name_tokens | desc_tokens)
        _TOOL_INDEX = (docs, df, len(docs))
    return _TOOL_INDEX


def select_tools(query: str, limit: int = None, include=()) -> list:
    """Pick the tool names worth showing to the model for one request.

    Scores tool names and descriptions against the request words (with a few
    synonyms and two-word phrase bonuses), keeps the core tools and tools used
    in the previous turn, and fills the remaining slots up to `limit`.
    """
    limit = TOOL_LIMIT if limit is None else max(1, int(limit))
    docs, df, total = _tool_index()
    chosen = [name for name in CORE_TOOLS if name in TOOL_FUNCTIONS]
    if not docs:
        return chosen
    raw_words = [
        word for word in re.findall(r"[a-z0-9]+", (query or "").lower())
        if len(word) > 1 and _stem(word) not in _STOP_WORDS
    ]
    query_tokens = [_stem(word) for word in raw_words]
    expanded = list(query_tokens)
    for token in query_tokens:
        for extra in _QUERY_SYNONYMS.get(token, ()):
            extra = _stem(extra)
            if extra not in expanded:
                expanded.append(extra)
    scores = {}
    for name, (desc_tokens, name_tokens, phrase_text) in docs.items():
        score = 0.0
        for i, token in enumerate(expanded):
            if token not in name_tokens and token not in desc_tokens:
                continue
            idf = math.log(1 + total / (1 + df[token]))
            weight = 0.6 if i >= len(query_tokens) else 1.0
            score += (1.75 if token in name_tokens else 1.0) * idf * weight
        for i in range(len(raw_words) - 1):
            phrase = _stem(raw_words[i]) + " " + _stem(raw_words[i + 1])
            if phrase in phrase_text:
                score += 2.0
        if score > 0:
            scores[name] = score
    ranked = sorted(scores, key=lambda name: (-scores[name], name))
    for name in ranked:
        if len(chosen) >= limit:
            break
        if name not in chosen:
            chosen.append(name)
    for name in include:
        if name in TOOL_FUNCTIONS and name not in chosen:
            chosen.append(name)
    return chosen


def used_tools(text: str) -> list:
    """Tool names that appear as tags in text, in order, for follow-up turns."""
    names = []
    for match in TOOL_TAG_RE.finditer(text or ""):
        name = match.group(1).lower()
        if name in TOOL_FUNCTIONS and name not in names:
            names.append(name)
    return names


_AUTOMATION_INTENT_RE = re.compile(
    r"\b(?:automations?|automate|scheduled|scheduling|recurring|\bdaily\b|\bweekly\b|\bmonthly\b|\bhourly\b|"
    r"every\s+(?:other\s+|single\s+)?(?:day|morning|evening|night|week|weekday|weekend|month|hour|minute|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|\d+)|"
    r"each\s+(?:day|morning|evening|night|week|weekday|weekend|month|hour|minute|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?|"
    r"on\s+(?:weekdays?|weekends?|(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)s))\b",
    re.IGNORECASE,
)


def wants_automation(text: str) -> bool:
    """Whether the request is about something recurring or scheduled."""
    return bool(_AUTOMATION_INTENT_RE.search(text or ""))


def capability_summary() -> str:
    """A short spoken answer to 'what can you do?', without tool-count boasting."""
    return (
        "I can check the weather, forecast and air quality, read the news, set timers and "
        "reminders, play music, and control smart-home devices. I can also keep notes, lists "
        "and your calendar, convert units and currencies, translate, look up facts, and help "
        "with cooking, workouts and travel. You can schedule recurring things too, like a "
        "morning briefing or a weekly reminder. Just ask in plain language."
    )


def _spec_prompt_line(spec: dict) -> str:
    fn = spec.get("function", {})
    name = fn.get("name", "")
    props = fn.get("parameters", {}).get("properties", {})
    if not props:
        return f"- {name}: {fn.get('description', '')} Call it as <{name}/>."
    if len(props) == 1:
        key = next(iter(props))
        call = f'<{name}; "{example_value(props[key])}"/>'
    else:
        joined = ", ".join(f'{key}="{example_value(props[key])}"' for key in props)
        call = f"<{name}; {joined}/>"
    return f"- {name}: {fn.get('description', '')} Call it as {call}."


def tool_prompt(names=None) -> str:
    """Describe the tag syntax and tool list for the system prompt.

    With `names`, only those tools are rendered and the model is told that the
    shortlist is request-specific. Without it, the full catalog is returned
    (used when tool routing is disabled or for documentation/tests).
    """
    lines = [
        "You can call tools by writing a tag inside your answer; the tag is "
        "replaced by the real tool result before the user sees your message.",
        "Tag format: <tool_name; argument=\"value\"/>  Always start with <, then the tool name, "
        "then a semicolon, and end with />.",
        "Examples:",
        'User: Weather in Prague? You: Right now in Prague it is <get_weather; "Prague"/>',
        'User: Who is Ada Lovelace? You: <wiki_summary; topic="Ada Lovelace"/>',
        'User: What is Meta Quest? You: <wiki_summary; topic="Meta Quest"/>',
        "These tags are the ONLY way to call a tool. Never write <tool_call>, <function=...>, "
        "<parameter=...> or [tool(...)]: those are not understood and would be read aloud.",
        "Write your whole answer as plain text with the tag exactly where the "
        "result belongs. Never guess tool data and never write a tool's result "
        "yourself. Whenever the user asks for the weather or the news, "
        "write a fresh tag, even if you did it earlier in this conversation: "
        "results from earlier messages are out of date, and without a tag you "
        "cannot know the answer. The current date and time is given in this "
        "prompt; use it for date and time questions, or write <get_time/> if "
        "you need to check it again. Timers, reminders, alarms, the stopwatch and the "
        "volume work only through tags too: you cannot set or change them any other "
        "way, so never say one is done unless you wrote its tag. When the user asks "
        "for a timer or reminder but gives no time, ask when instead of guessing. "
        "For anything recurring (every day, every Monday, weekdays, daily), use an "
        "automation tag described below, never a timer, reminder or calendar tag. "
        "Do not label your answer (no 'Sure:', no "
        "'Confirmation:') and never describe or repeat the tag in your own words, "
        "and never wrap your answer in tags like <answer>.",
    ]
    if names is None:
        specs = TOOLS
        lines += ["", "Available tools:"]
    else:
        wanted = list(dict.fromkeys(names))
        by_name = {spec.get("function", {}).get("name"): spec for spec in TOOLS}
        specs = [by_name[name] for name in wanted if name in by_name]
        lines += [
            "",
            "Tools available for this request (a shortlist chosen from the catalog):",
        ]
    lines += [_spec_prompt_line(spec) for spec in specs]
    if names is not None:
        lines += [
            "",
            "Other tool areas exist: " + " · ".join(TOOL_GROUPS) + ".",
            "Use only the tool names listed above; never invent a tool name. "
            "If none fits, answer briefly without calling a tool.",
        ]
    return "\n".join(lines)


def call_tool(name: str, arguments) -> str:
    """Run one tool call by name. Arguments may be a dict, a JSON string, or a value.

    Arguments are fitted to the tool's real parameters, so a common alternate
    name ("city" for "location") or an extra value does not break the call.
    Always returns a string so it can be sent straight back to the LLM.
    """
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            arguments = [arguments]
    if isinstance(arguments, dict):
        args, kwargs = [], arguments
    elif isinstance(arguments, (list, tuple)):
        args, kwargs = list(arguments), {}
    elif arguments is None:
        args, kwargs = [], {}
    else:
        args, kwargs = [arguments], {}
    if name not in TOOL_FUNCTIONS:
        return f"Error: no tool named '{name}' is available."
    result, error = _call_tool_function(name, args, kwargs)
    if error:
        return f"Error: {name} failed ({error})."
    return result


if __name__ == "__main__":
    print(get_time())
    print(get_weather("Prague"))
    print(resolve_tool_tags('Right now in Prague it is <get_weather; "Prague"/>')[0])