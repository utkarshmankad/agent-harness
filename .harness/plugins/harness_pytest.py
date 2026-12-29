"""Loaded into pytest by the gate. Writes down which tests pytest found and which of them ran."""
import inspect
import json
import os
from pathlib import Path

found: dict = {}
ran: set = set()
again: set = set()


def pytest_itemcollected(item):
    function = getattr(item, "function", None)
    code = getattr(inspect.unwrap(function), "__code__", None) if function else None
    owner = getattr(item, "cls", None)
    found[item.nodeid] = {
        "file": code.co_filename if code else str(item.path), "line": code.co_firstlineno if code else 0,
        "in": str(item.path), "name": ".".join([*([owner.__name__] if owner else []), getattr(item, "originalname", None) or item.name])}


def pytest_runtest_logreport(report):
    if report.outcome == "rerun":  # pytest-rerunfailures
        again.add(report.nodeid)
    if report.when == "call" or report.outcome != "passed":  # a test that fails or skips in its setup has had its turn
        ran.add(report.nodeid)


def pytest_sessionfinish():
    out = Path(os.environ["HARNESS_PYTEST"]) / f"ran-{os.getpid()}.json"  # pytest-xdist runs several of us
    out.write_text(json.dumps({"found": found, "ran": sorted(ran), "again": sorted(again)}), encoding="utf-8")
