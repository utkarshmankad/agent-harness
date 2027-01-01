"""What the autopilot needs to know about GitHub's answers: whether they are complete, when to ask again, and what makes
GitHub skip a run. Standard library only, Python 3.9+. Nothing here talks to GitHub itself."""
from __future__ import annotations

import calendar
import random
import re
import time

PAGE = 100
MAX_PAGES = 100             # 10,000 entries; GitHub gives no more runs than 1,000 for one question
TRIES = 3                   # for a question that changes nothing
PAUSE = 2                   # seconds before the second try, then four times as long
LONGEST = 2 * 60 * 60       # GitHub's own limits end within an hour
ROUND = 60 * 60             # the longest pause between two rounds that fail
TRANSIENT = re.compile(r"HTTP 5\d\d|time(d ?| ?-?)out|connection (was )?(reset|refused|closed|aborted)|could ?n[o']t (resolve|connect)|could not (resolve|connect)|"
                       r"error connecting|TLS handshake|\bEOF\b|temporary failure|hung up|RPC failed|network is (unreachable|down)|no such host", re.I)


class Incomplete(Exception):
    """An answer that does not show everything. Nothing may be decided on it."""


def parse(text: str) -> tuple:
    """(status or None, headers, body) of what 'gh api -i' prints."""
    head, _, body = text.replace("\r\n", "\n").partition("\n\n")
    first, *rows = head.split("\n")
    status = re.match(r"HTTP/[\d.]+ (\d{3})\b", first)
    if not status:
        return None, {}, text
    return int(status[1]), {k.strip().lower(): v.strip() for k, _, v in (row.partition(":") for row in rows)}, body


def wait_until(status: int | None, headers: dict, said: str, now: float) -> float | None:
    """When GitHub wants to be asked again, if it refused because of a limit."""
    limited = "rate limit" in said.lower() or "abuse detection" in said.lower()
    if status not in (403, 429, None) or not (limited or status == 429 or "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"):
        return None
    after, reset = headers.get("retry-after", ""), headers.get("x-ratelimit-reset", "")
    if re.fullmatch(r"[0-9]{1,9}", after):
        then = now + int(after)
    elif headers.get("x-ratelimit-remaining") == "0" and re.fullmatch(r"[0-9]{1,12}", reset):
        then = int(reset) + 5
    else:
        then = now + 60  # what GitHub asks for when it names no time
    return min(max(then, now + 5), now + LONGEST)


def pause(tries: int) -> float:
    """Seconds before the next try of one question. Slightly random, so that several autopilots do not ask at the same time."""
    return PAUSE * 4 ** (tries - 1) * random.uniform(0.75, 1.25)


def round_pause(failures: int, every: int) -> float:
    """Seconds before the next round, after so many that failed in a row. The first one costs nothing extra."""
    return 0 if failures < 2 else min(every * 2 ** min(failures - 1, 20), ROUND) * random.uniform(0.75, 1.25)


def collect(ask, key: str | None = None) -> list:
    """Every entry of a list. `ask(page)` gives (headers, answer). Entries can move to another page between two questions, so
    a list of several pages is read until it looks the same twice."""
    before = None
    for _ in range(4):
        found, pages, total = {}, 0, 0
        while True:
            pages += 1
            if pages > MAX_PAGES:
                raise Incomplete(f"GitHub's list has more than {MAX_PAGES} pages")
            headers, answer = ask(pages)
            entries = answer[key] if key else answer
            total = answer.get("total_count", 0) if key else 0
            found.update({entry["id"]: entry for entry in entries})
            if 'rel="next"' not in headers.get("link", ""):
                break
        if len(found) >= total and (pages == 1 or before == set(found)):
            return list(found.values())
        before = set(found)
    raise Incomplete("GitHub's list changed while it was read, or GitHub shows only a part of it")


def age(moment: str | None) -> float:
    """Seconds since a time that GitHub wrote. Very long when it cannot be read."""
    try:
        return time.time() - calendar.timegm(time.strptime(moment or "", "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return float("inf")
