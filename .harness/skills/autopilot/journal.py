"""Everything the autopilot writes down or shows goes through here: secrets are taken out, one event is one short line, and
the files are private and limited in size, number and age. Python 3.9+, standard library only."""
from __future__ import annotations

import base64
import json
import math
import os
import re
import stat
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import common  # noqa: E402

LIMITS = {"mb": 5, "files": 3, "days": 30, "transcript": False}
RANGE = {"mb": (0.01, 1000), "files": (0, 100), "days": (1, 3650)}
SHORT, LONG = 500, 100_000  # characters in a line: an event, and a line of a transcript
SECRET_NAME = re.compile(r"(?i)token|secret|passw|passphrase|(?:api|access|private|account)_?key|credential|(?<!config)_key(?:_|$)|_pat(?:_|$)|auth(?!or)|(?:^|_)(?:pass|pwd)(?:_|$)")
# In a line for a person: what may announce a secret, up to the end of the line.
ANNOUNCED = re.compile(r"((?:" + common.NAME + r"|authorization|cookie)[\w.-]{0,60}(?:\s{0,3}[:=>\"'()\[\]{,|]|\s{0,3}->|\s-)).+", re.I)
CUT = 4096                  # longer than the longest usual secret, a private key
KNOWN: set = set()  # secrets this process has read


class Unwritable(Exception):
    """The log cannot be written, so the autopilot must not act."""


def remember(value: str) -> str:
    KNOWN.add(value)
    return value


def spaced(form: str) -> str:
    """A pattern for a value with spaces, where each of them may have become something else, such as a line break."""
    return r"(?:\s|\\{1,8}[nrt]){1,40}".join(common.BREAK.join(map(re.escape, word)) for word in form.split())


class Redactor:
    """Takes out what looks like a secret, and every value known to be one, also when it is split over lines or encoded."""

    def __init__(self, values=()):
        named = [v for k, v in os.environ.items() if SECRET_NAME.search(k) and not (v.startswith("/") and os.path.exists(v))]
        forms, encoded = set(), set()
        for value in {v.strip() for v in (*values, *KNOWN, *named)}:
            if len(value) < 8:
                continue  # such as 'on' or 'true': it would take ordinary words out
            quoted, raw = urllib.parse.quote(value, safe=""), value.encode("utf-8", "replace")
            forms |= {value, json.dumps(value)[1:-1], quoted, urllib.parse.quote(value), urllib.parse.quote_plus(value), re.sub("%..", lambda m: m.group().lower(), quoted)}
            for shift in range(3):  # Base64 looks different for each of the three places where the value can begin
                whole = base64.b64encode(b"\0" * shift + raw).decode().rstrip("=")
                text = whole[(0, 2, 3)[shift]:len(whole) - (1 if (shift + len(raw)) % 3 else 0)]
                encoded |= {text, text.replace("+", "-").replace("/", "_")}
        self.known = [re.compile(spaced(form) + (r"(?:[\w+/-]?={1,2})?" if form in encoded else "")) for form in sorted(forms | encoded, key=len, reverse=True)]

    def known_out(self, text: str) -> str:
        for pattern in self.known:
            text = pattern.sub("[REDACTED]", text)
        return text

    def clean(self, text: str) -> str:
        return common.redact(self.known_out(common.plain(text)))


def clean(text) -> str:
    return Redactor().clean(str(text))


def ending(text: str, looked_at: int = 2_000_000) -> str:
    """The end of a long text. Where the text was cut, half a secret may stand that nothing recognises, so that part goes."""
    cleaned = clean(text[-looked_at:])
    return cleaned[CUT:] if len(text) > looked_at else cleaned


def one_line(text: str) -> str:
    """Without characters that move the cursor, change colours or hide text."""
    return re.sub(" {2,}", " ", "".join(c if c.isprintable() else " " for c in text)).strip()


def brief(text) -> str:
    """One line for a person. After a word such as 'password:' nothing more is shown: it need not be exact, so it is careful."""
    return ANNOUNCED.sub(r"\1 [REDACTED]", one_line(clean(text)))


def number(value) -> bool:
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:  # a whole number with hundreds of digits
        return False


def checked(limits: dict) -> dict:
    limits = {**LIMITS, **limits}
    for name, value in limits.items():
        if name == "transcript":
            if not isinstance(value, bool):
                raise ValueError("log: transcript must be true or false")
        elif name not in RANGE:
            raise ValueError(f"log: unknown setting '{name}'")
        elif not number(value) or not RANGE[name][0] <= value <= RANGE[name][1] or name != "mb" and value != int(value):
            raise ValueError(f"log: {name} must be a {'' if name == 'mb' else 'whole '}number from {RANGE[name][0]} to {RANGE[name][1]}")
    return limits


class Journal:
    def __init__(self, folder: Path, limits: dict | None = None):
        self.dir, self.limits = folder, checked(limits or {})

    def write(self, name: str, text: str, longest: int = SHORT) -> str:
        """Add one line and return it. Raises Unwritable, and then nothing was written anywhere."""
        raw = str(text)
        text = clean(raw[:2 * LONG])
        if len(raw) > 2 * LONG:
            text = text[:-CUT]  # a secret that was cut in two is not recognised
        text = one_line(text) if longest > SHORT else brief(text)
        text = text if len(text) <= longest else text[:longest] + " ..."
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time()))}  {text}"
        data = (line + "\n").encode("utf-8", "replace")
        try:
            os.chmod(self.dir, 0o700)
            self.tidy(name, len(data))
            file = self.open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            try:
                while data:
                    data = data[os.write(file, data):]
            finally:
                os.close(file)
        except OSError as exc:
            raise Unwritable(f"cannot write the log {self.dir / name}: {exc.strerror or type(exc).__name__}") from None
        return line

    def open(self, name: str, flags: int) -> int:
        """Only an ordinary file, never a link to one. O_NONBLOCK: a pipe must not hold everything up."""
        file = os.open(self.dir / name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        if not stat.S_ISREG(os.fstat(file).st_mode):
            os.close(file)
            raise OSError(0, "not an ordinary file")
        os.fchmod(file, 0o600)
        return file

    def begin(self, name: str) -> float | None:
        """When the first line was written. None when this is no log of ours, such as the transcript of an older version."""
        file = self.open(name, os.O_RDONLY)
        try:
            return time.mktime(time.strptime(os.read(file, 19).decode("ascii"), "%Y-%m-%d %H:%M:%S"))
        except (ValueError, OverflowError):
            return None
        finally:
            os.close(file)

    def tidy(self, name: str, more: int = 0) -> None:
        """Start a new file when this one is full or half as old as allowed. Drop what is too much or too old: a file spans at
        most half the allowed time, so it goes when its last line is older than the other half."""
        size, half = self.limits["mb"] * 1_000_000, self.limits["days"] * 86400 / 2
        path, keep = self.dir / name, int(self.limits["files"])
        old = {int(p.name[len(name) + 1:]): p for p in self.dir.glob(name + ".*") if re.fullmatch(r"[1-9]\d{0,8}", p.name[len(name) + 1:])}
        for n, file in sorted(old.items()):
            info = file.lstat()
            if n > keep or info.st_size > size or abs(time.time() - info.st_mtime) > half or not stat.S_ISREG(info.st_mode):
                file.unlink()
                del old[n]
            else:
                file.chmod(0o600)
        if not os.path.lexists(path):
            return
        begin, length = self.begin(name), path.stat().st_size
        if begin is None and length or length > size:
            path.unlink()
        elif length and (length + more > size or abs(time.time() - begin) >= half):
            for n in sorted(old, reverse=True):
                os.replace(old[n], self.dir / f"{name}.{n + 1}")
            os.replace(path, self.dir / f"{name}.1")
            (self.dir / f"{name}.{keep + 1}").unlink(missing_ok=True)

    def tidy_all(self) -> None:
        """Also when nothing is written for weeks. crash.log belongs to launchd and holds what Python says when it cannot start."""
        try:
            for name in ("autopilot.log", "agent.log"):
                self.tidy(name)
            crash = self.dir / "crash.log"
            if os.path.lexists(crash) and (crash.lstat().st_size > self.limits["mb"] * 1_000_000 or
                                           time.time() - crash.lstat().st_mtime > self.limits["days"] * 86400):
                crash.unlink()
        except OSError as exc:
            raise Unwritable(f"cannot write the log in {self.dir}: {exc.strerror or type(exc).__name__}") from None

    def last(self, lines: int) -> list:
        """The newest lines for 'status'. Cleaned again: an older version may have written them."""
        text = ""
        for name in ("autopilot.log.1", "autopilot.log"):
            if (self.dir / name).is_file():
                text += (self.dir / name).read_text(encoding="utf-8", errors="replace")[-LONG:]
        return [brief(line) for line in clean(text).splitlines()[-lines:]]


def describe(event) -> str:
    """What happened, without what was said. The event comes from the agent, so any part of it can be anything."""
    def size(content) -> int:
        if isinstance(content, str):
            return len(content)
        return sum(len(p["text"]) for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)) if isinstance(content, list) else 0

    def word(value, otherwise: str) -> str:
        return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z][\w.-]{0,60}", value) else otherwise

    if not isinstance(event, dict):
        return "something unknown"
    kind = word(event.get("type"), "something unknown")
    if kind in ("assistant", "user"):
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        parts = []
        for part in content if isinstance(content, list) else []:
            what = part.get("type") if isinstance(part, dict) else None
            if what == "text":
                parts.append(f"{'writes' if kind == 'assistant' else 'gets'} {size(part.get('text'))} characters")
            elif what == "thinking":
                parts.append("thinks")
            elif what == "tool_use":
                parts.append("uses " + word(part.get("name"), "a tool"))
            elif what == "tool_result":
                parts.append(f"gets an {'error' if part.get('is_error') is True else 'answer'}, {size(part.get('content'))} characters")
        return "; ".join(parts) or f"{kind}: something else"
    if kind == "result":
        parts = [word(event.get("subtype"), "without a reason")]
        for key, form in (("num_turns", "{:.0f} turns"), ("duration_ms", "{:.0f} s"), ("total_cost_usd", "${:.2f}")):
            if number(event.get(key)):
                parts.append(form.format(event[key] / 1000 if key == "duration_ms" else event[key]))
        return "ends: " + ", ".join(parts)
    return kind + (f": {word(event['subtype'], 'something else')}" if "subtype" in event else "")
