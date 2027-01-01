"""How well the autopilot works: events in one local file, and a report about them. Nothing is sent anywhere.

One event is one line of JSON in metrics.jsonl, described by EVENTS and FIELDS below. Each has an id made of what happened,
not of when it was written down, so the same thing counts once however often it is written. Only numbers, ids and words from
fixed lists are kept: no text of the agent, no names of branches or files. Standard library only, Python 3.9+."""
from __future__ import annotations

import errno
import json
import os
import re
import statistics
import time
from pathlib import Path

import journal

SCHEMA = 1
NAME = "metrics.jsonl"
DAYS, SIZE = 365, 5_000_000
ROLES, OUTCOMES, VERDICTS = ("author", "reviewer"), ("done", "limit", "error"), ("passed", "failed", "cancelled")
# The names of the gate's checks without the folder in front, which the project chooses.
CHECKS = ("pull request rules", "format", "lint", "types", "tests", "coverage", "bugs", "setup", "build", "settings", "starts and answers", "vulnerable dependencies",
          "vulnerabilities and secrets", "secrets", "personal data", "forbidden files", "workflows", "dependency updates", "accepted vulnerabilities", "no repository inside the repository", "every source file has a test profile", "Docker images", "plan.md", "harness.yaml", "constitution and design")
# Why work was not published, as the autopilot says it, and the word for it. The first match counts.
REFUSED = (("touch the gate", "gate files"), ("looks like a secret", "secret"), ("makes GitHub skip", "skipped run"), ("is not allowed", "branch name"),
           ("belongs to someone else|is not yours", "foreign branch"))
TOKENS = {"input": "inputTokens", "output": "outputTokens", "cache_read": "cacheReadInputTokens", "cache_write": "cacheCreationInputTokens"}


def whole(longest: int):
    return lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= longest


def one_of(*words: str):
    return lambda v: v in words


def form(pattern: str):
    return lambda v: isinstance(v, str) and bool(re.fullmatch(pattern, v))


def amount(longest: float):
    return lambda v: journal.number(v) and 0 <= v <= longest


FIELDS = {
    "project": form(r"[\w.-]{1,100}/[\w.-]{1,100}"), "milestone": form(r"M\d\d"), "session": form(r"[0-9a-f-]{8,64}"), "turn": whole(10**6), "pr": whole(10**9),
    "commit": form(r"[0-9a-f]{40}"), "run": whole(10**15), "attempt": whole(10**4), "role": one_of(*ROLES), "outcome": one_of(*OUTCOMES), "verdict": one_of(*VERDICTS),
    "seconds": amount(10**9), "usd": amount(10**6), **{f"tokens_{name}": whole(10**13) for name in TOKENS},
    "checks": lambda v: isinstance(v, list) and all(c in (*CHECKS, "other") for c in v), "result": one_of("accepted", "rejected", "unclear", "limit"),
    "order": form(r"[0-9a-f]{32}"), "merged_at": amount(10**11), "how": one_of("review", "tests"), "isolation": one_of("container", "none"),
    "by": one_of("autopilot", "owner"), "why": one_of(*(word for _, word in REFUSED), "other"), "what": one_of("start", "resume"), "state": one_of("waits", "stopped"),
    **{name: whole(10**9) for name in ("failed", "repeated", "limited", "rounds")},
}
ABOUT = ("project", "milestone", "session", "turn", "pr", "commit", "run")  # which project, milestone, session, pull request, commit and gate run
EVENTS = {
    "milestone_started": (), "session_started": ("role", "isolation"), "session_ended": ("role", "outcome", "seconds", "usd", *(f"tokens_{name}" for name in TOKENS)),
    "work_refused": ("why",), "gate_ended": ("attempt", "verdict"), "gate_failed": ("attempt", "checks"), "review_ended": ("how", "result"), "merge_ordered": ("order",), "merge_refused": ("order",),
    "merged": ("by", "seconds", "merged_at"), "closed": (),
    "owner_asked": ("state",), "owner_acted": ("what",), "github_trouble": ("failed", "repeated", "limited"), "recovered": ("rounds",),
}


def event(kind: str, key: str, project: str, **fields) -> dict:
    """What does not fit its description is left out: parts of it come from the agent."""
    allowed = (*ABOUT, *EVENTS[kind])
    return {"v": SCHEMA, "id": f"{kind}:{key}", "at": round(time.time(), 3), "event": kind,
            **{name: value for name, value in {"project": project, **fields}.items() if name in allowed and FIELDS[name](value)}}


def usage(result) -> dict:
    """What Claude Code says about a session: all tokens of the session so far, with subagents, and its guess of their price.
    The top-level `usage` is not used, because it leaves subagents out. After a crash everything can be 0."""
    models = result.get("modelUsage") if isinstance(result, dict) else None
    rows = [m for m in models.values() if isinstance(m, dict)] if isinstance(models, dict) else []
    found = {f"tokens_{name}": sum(m[key] for m in rows if FIELDS["tokens_input"](m.get(key))) for name, key in TOKENS.items()}
    if not any(found.values()):
        return {}
    return {**found, "usd": result.get("total_cost_usd")}


def failed_checks(log: str) -> list:
    """Which checks the log of a failed gate run names. 'all CI jobs' only repeats that one failed."""
    line = r"^(?:[^\t\n]*\t[^\t\n]*\t\S+ )?FAIL  (.{1,200})"  # job, step and time come from GitHub. Output of a tool is indented
    names = {m[1].strip().split("  (")[0] for m in re.finditer(line, log, re.M)} - {"all CI jobs"}
    return sorted({next((c for c in CHECKS if name == c or name.endswith(": " + c)), "other") for name in names})


def why_refused(text: str) -> str:
    return next((word for pattern, word in REFUSED if re.search(pattern, text)), "other")


class Metrics:
    def __init__(self, folder: Path, project: str):
        self.dir, self.project, self.broken = folder, project, ""
        self.seen: dict | None = None
        self.wrote = False

    def read(self) -> list:
        """Every event once, in the order of time. A line that was cut off by a crash, or of a newer version, is passed over."""
        try:
            file = journal.Journal(self.dir).open(NAME, os.O_RDONLY)
        except FileNotFoundError:
            return []
        with os.fdopen(file, "rb") as lines:
            text = lines.read(3 * SIZE).decode("utf-8", "replace")
        found = {}
        for line in text.split("\n"):
            try:
                row = json.loads(line)
                if row["v"] == SCHEMA and row["event"] in EVENTS and isinstance(row["id"], str) and journal.number(row["at"]):
                    fields = {k: v for k, v in row.items() if k in (*ABOUT, *EVENTS[row["event"]]) and FIELDS[k](v)}
                    found.setdefault(row["id"], {"v": SCHEMA, "id": row["id"], "at": row["at"], "event": row["event"], **fields})
            except (ValueError, KeyError, TypeError, RecursionError):
                continue
        return sorted(found.values(), key=lambda e: e["at"])

    def known(self) -> dict:
        """The events by id, read once in a round. Empty when they cannot be read, and `broken` says so."""
        if self.seen is None:
            try:
                self.seen = {e["id"]: e for e in self.read()}
            except OSError as exc:
                self.broken = exc.strerror or type(exc).__name__
        return self.seen or {}

    def ordered(self, number: int, commit) -> bool:
        """Whether the last order to merge this pull request was for this commit and got no clear no. Then a merge is ours, though its answer was lost."""
        orders = [e for e in self.known().values() if e["event"] == "merge_ordered" and e.get("pr") == number]
        return bool(orders) and orders[-1].get("commit") == commit and f"merge_refused:{orders[-1].get('order')}" not in self.known()

    def unsettled(self) -> set:
        """Pull requests that were judged here and of which no end is known."""
        last = {e["pr"]: e["event"] for e in self.known().values() if e.get("pr") and e["event"] in ("gate_ended", "merge_ordered", "merged", "closed")}
        return {number for number, event in last.items() if event not in ("merged", "closed")}

    def record(self, kind: str, key: str, **fields) -> None:
        """Never stops the autopilot: a missing number is no reason to leave work undone. `broken` says that one is missing."""
        try:
            if f"{kind}:{key}" in self.known() or self.seen is None:
                return
            row = event(kind, key, self.project, **fields)
            file = journal.Journal(self.dir).open(NAME, os.O_RDWR | os.O_APPEND | os.O_CREAT)
            try:
                size = os.fstat(file).st_size
                torn = size and os.pread(file, 1, size - 1) != b"\n"  # a crash cut the last line off
                line = (b"\n" if torn else b"") + json.dumps(row).encode() + b"\n"
                if os.write(file, line) != len(line):
                    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            finally:
                os.close(file)
            self.seen[row["id"]], self.wrote = row, True
        except OSError as exc:
            self.broken = exc.strerror or type(exc).__name__

    def tidy(self, replace) -> None:
        """Drop what is older than a year, and the oldest half when the file is too large. Only during a round, which is alone."""
        try:
            path = self.dir / NAME
            if not os.path.lexists(path):
                return
            events, oldest = self.read(), time.time() - DAYS * 86400
            keep = [e for e in events if e["at"] >= oldest]
            if path.lstat().st_size > SIZE:
                keep = keep[len(keep) // 2:]
            merged, ids = {e.get("milestone") for e in events if e["event"] == "merged"}, {e["id"] for e in keep}
            keep = [e for e in events if (e["id"] in ids and not any(  # no end without its start, and no start twice
                e["event"] == end and e["id"].replace(end, start, 1) not in ids for end, start in (("session_ended", "session_started"), ("gate_failed", "gate_ended"))))
                or e["event"] == "milestone_started" and e.get("milestone") not in merged]
            if len(keep) < len(events) or path.lstat().st_size > SIZE:
                replace(path, "".join(json.dumps(e) + "\n" for e in keep))
                self.seen = None
        except OSError as exc:
            self.broken = exc.strerror or type(exc).__name__


# --------------------------------------------------------------------------- the report

def report(events: list, project: str) -> dict:
    """Each value with how it is known: measured, estimated or unavailable."""
    of = {kind: [e for e in events if e["event"] == kind] for kind in EVENTS}
    values: dict = {}

    def add(name: str, value, unit: str, note: str = "", status: str = "measured") -> None:
        if not events:
            value, note = None, "nothing was recorded yet"
        values[name] = {"value": value, "status": "unavailable" if value is None else status, "unit": unit, **({"note": note} if note else {})}

    def count(name: str, rows: list, note: str = "") -> None:
        add(name, len(rows), "count", note)

    def middle(rows: list):
        return round(statistics.median(rows)) if rows else None

    def each(rows: list) -> dict:
        return {word: rows.count(word) for word in sorted(set(rows))}

    # milestones
    starts = {e["milestone"]: e["at"] for e in reversed(of["milestone_started"]) if "milestone" in e}
    ends = {e["milestone"]: e for e in of["merged"] if "milestone" in e}
    helped = [e["at"] for e in of["owner_acted"]]
    milestones = []
    for name in sorted({*starts, *ends}):
        begin, end = starts.get(name), ends.get(name)
        until = end.get("merged_at", end["at"]) if end else 0  # not when it was noticed
        whole_way = bool(end) and begin is not None and begin <= until  # a clock that was set back gives no answer
        alone = end.get("by") == "autopilot" and not any(begin <= at <= until for at in helped) if whole_way else None
        milestones.append({"milestone": name, "pr": (end or {}).get("pr"), "merged": bool(end), "seconds": round(until - begin) if whole_way else None, "without_the_owner": alone})
    known = [m for m in milestones if m["without_the_owner"] is not None]
    count("milestones_started", list(starts))
    count("milestones_merged", list(ends))
    add("milestones_without_the_owner", sum(m["without_the_owner"] for m in known) if known else None, "count", f"of {len(known)} whose start and end were recorded" if known else "no milestone was recorded from its start to its end")
    add("milestone_seconds", middle([m["seconds"] for m in milestones if m["seconds"] is not None]), "seconds, median", "" if known else "no milestone was recorded from its start to its end")

    # sessions
    ended = {e["id"].partition(":")[2] for e in of["session_ended"]}
    last = [e for e in events if e["event"] != "owner_acted"][-1:]  # only the owner does something while a session runs
    begun = [e for e in of["session_started"] if e["id"].partition(":")[2] in ended or e not in last]
    cut = [e for e in begun if e["id"].partition(":")[2] not in ended]
    count("sessions", of["session_started"])
    count("sessions_that_finished_normally", [e for e in of["session_ended"] if e.get("outcome") == "done"])
    count("sessions_with_an_error", [e for e in of["session_ended"] if e.get("outcome") == "error"])
    count("sessions_stopped_by_a_usage_limit", [e for e in of["session_ended"] if e.get("outcome") == "limit"])
    count("sessions_cut_off", cut, "by a crash, a restart or a kill")
    for role in ROLES:
        times = [e["seconds"] for e in of["session_ended"] if e.get("role") == role and "seconds" in e]
        missing = sum(e.get("role") == role for e in cut)
        add(f"{role}_seconds", round(sum(times)) if times else None, "seconds", f"without {missing} session(s) that were cut off" if missing else "" if times else f"no session of the {role} has ended")

    # Claude Code gives the sum of a session so far, so the largest answer of each session counts, not their sum.
    sessions: dict = {}
    for e in of["session_started"]:
        sessions.setdefault(e.get("session"), {})
    for e in of["session_ended"]:
        best = sessions.setdefault(e.get("session"), {})
        for name in ("usd", *(f"tokens_{t}" for t in TOKENS)):
            if name in e:
                best[name] = max(best.get(name, 0), e[name])
                best["turn"] = max(best.get("turn", 0), e.get("turn", 0))
    short = {e.get("session") for e in begun if 0 < sessions[e.get("session")].get("turn", 0) < e.get("turn", 0)}
    for name in (*(f"tokens_{t}" for t in TOKENS), "usd"):
        told = [s[name] for s in sessions.values() if name in s]
        silent = len(sessions) - len(told)
        note = [f"without {silent} of {len(sessions)} session(s) that reported nothing"] if silent and told else [] if told else ["no session reported it"]
        if told and short:
            note.append(f"without the end of {len(short)} session(s) that was cut off")
        if name == "usd" and told:
            note.insert(0, "Claude Code's own guess at the prices of the API; a subscription is billed differently")
        add(name if name != "usd" else "cost_usd", (round(sum(told), 4) if name == "usd" else sum(told)) if told else None, "US dollars" if name == "usd" else "tokens", "; ".join(note),
            "estimated" if name == "usd" else "measured")

    # judgements
    failures = [e for e in of["gate_ended"] if e.get("verdict") == "failed"]
    named = {e["id"].partition(":")[2]: e.get("checks", []) for e in of["gate_failed"]}
    unnamed = sum(not named.get(e["id"].partition(":")[2]) for e in failures)
    count("gate_runs", of["gate_ended"])
    count("gate_failures", failures)
    add("gate_failures_by_check", each([c for checks in named.values() for c in checks]) if not failures or unnamed < len(failures) else None, "count for each check",
        f"without {unnamed} run(s) whose log names no check or was not read" if unnamed else "")
    for how, who in (("review", "reviews"), ("tests", "your_tests")):
        rows = [e.get("result") for e in of["review_ended"] if e.get("how") == how]
        for name, words in (("accepted", ("accepted",)), ("rejected", ("rejected",)), ("without_an_answer", ("unclear", "limit"))):
            if how == "review" or name != "without_an_answer":
                add(f"{who}_{name}", sum(r in words for r in rows) if rows else None, "count", "" if rows else "no review was recorded" if how == "review" else "only counted when they decide without a reviewer")
    refused = [e.get("why", "other") for e in of["work_refused"]]
    loose = sum(e.get("isolation") == "none" for e in of["session_started"])  # there the agent publishes by itself
    blind = loose and loose == len(of["session_started"]) and not refused
    note = f"without {loose} session(s) with isolation: none, which publish by themselves" if loose else ""
    add("work_not_published", None if blind else len(refused), "count", note)
    add("security_rules_broken", None if blind else each([w for w in refused if w != "other"]), "count for each rule", note or "by work that was stopped before it reached GitHub")
    add("blocked_network_requests", None, "count", "the proxy beside the agent does not report them")

    # merges, the owner, and trouble
    count("merges_by_the_autopilot", [e for e in of["merged"] if e.get("by") == "autopilot"])
    count("merges_by_the_owner", [e for e in of["merged"] if e.get("by") == "owner"])
    waits = [e["seconds"] for e in of["merged"] if "seconds" in e]
    add("merge_seconds", middle(waits), "seconds from opening to merging, median", "" if waits else "nothing was merged")
    count("owner_was_asked", of["owner_asked"])
    count("owner_helped", [*of["owner_acted"], *(e for e in of["merged"] if e.get("by") == "owner")], "starts, resumes and merges by hand")
    for name, key in (("github_calls_failed", "failed"), ("github_calls_repeated", "repeated"), ("github_limits_reached", "limited")):
        add(name, sum(e.get(key, 0) for e in of["github_trouble"]), "count", "at least: a round that is killed does not report them")
    count("recoveries_from_failed_rounds", of["recovered"])
    return {"schema": SCHEMA, "project": project, "from": events[0]["at"] if events else None, "to": events[-1]["at"] if events else None, "kept_days": DAYS, "values": values, "milestones": milestones}


PARTS = {"milestones_started": "Milestones", "sessions": "Sessions", "tokens_input": "Tokens and cost", "gate_runs": "Checks and reviews", "merges_by_the_autopilot": "Merges and you",
         "github_calls_failed": "Trouble with GitHub"}


def shown(data: dict) -> str:
    """The report for a person."""
    def span(seconds) -> str:
        return "-" if seconds is None else f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{seconds / 60:.0f} min" if seconds >= 60 else f"{seconds:.0f} s"

    def text(row: dict) -> str:
        value = row["value"]
        if value is None:
            return "-"
        if isinstance(value, dict):
            return ", ".join(f"{k} {n}" for k, n in value.items()) or "none"
        return span(value) if row["unit"].startswith("seconds") else f"${value:,.2f}" if row["unit"] == "US dollars" else f"{value:,}"
    day = (lambda at: time.strftime("%Y-%m-%d %H:%M", time.localtime(at)))
    lines = [f"{data['project']}: " + (f"{day(data['from'])} to {day(data['to'])}" if data["from"] is not None else "nothing was recorded yet")]
    for name, row in data["values"].items():
        lines += ["", PARTS[name]] if name in PARTS else []
        label = name.replace("_usd", "").replace("_seconds", "_time").replace("_", " ")
        lines.append(f"  {label:36} {text(row):>12}  {row['status']:11} {row.get('note', '')}".rstrip())
    lines += ["", "Each milestone"] if data["milestones"] else []
    for m in data["milestones"]:
        alone = {True: "without you", False: "with your help", None: ""}[m["without_the_owner"]]
        lines.append(f"  {m['milestone']}  {'merged' if m['merged'] else 'open':7} {span(m['seconds']):>8}  {alone}".rstrip())
    return "\n".join(lines)
