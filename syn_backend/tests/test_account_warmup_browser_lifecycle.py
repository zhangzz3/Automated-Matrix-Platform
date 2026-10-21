"""Lifecycle diagnostics without launching a browser or reading account data."""
import ast
import logging
import time
import unittest
from pathlib import Path
from unittest.mock import patch


def load_observer():
    source = Path(__file__).resolve().parents[1] / "fastapi_app/api/v1/account_warmup/router.py"
    tree = ast.parse(source.read_text(encoding="utf-8-sig"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_observe_warmup_browser_lifecycle"
    )
    namespace = {"time": time, "logger": logging.getLogger("warmup-lifecycle-test")}
    code = "from __future__ import annotations\n" + ast.unparse(function)
    exec(compile(code, str(source), "exec"), namespace)
    return namespace[function.name]


class EventSource:
    def __init__(self):
        self.callbacks = {}

    def on(self, event, callback):
        self.callbacks[event] = callback

    def emit(self, event):
        self.callbacks[event](self)


class WarmupBrowserLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.browser, self.context, self.page = EventSource(), EventSource(), EventSource()
        self.observe = load_observer()

    def test_unexpected_events_include_record_event_and_elapsed_time(self):
        with patch.object(time, "monotonic", return_value=10):
            self.observe(self.browser, self.context, self.page, "test-record")
        with (
            patch.object(time, "monotonic", return_value=13.5),
            self.assertLogs("warmup-lifecycle-test", level="WARNING") as captured,
        ):
            self.page.emit("crash")
            self.page.emit("close")
            self.context.emit("close")
            self.browser.emit("disconnected")
        for event, message in zip(
            ("page_crashed", "page_closed", "context_closed", "browser_disconnected"), captured.output
        ):
            self.assertIn(f"event={event}", message)
            self.assertIn("record=test-record", message)
            self.assertIn("elapsed=3.5s", message)

    def test_expected_cleanup_is_not_reported_as_browser_failure(self):
        state = self.observe(self.browser, self.context, self.page, "test-record")
        state["closing"] = True
        with self.assertNoLogs("warmup-lifecycle-test", level="WARNING"):
            self.page.emit("close")
            self.context.emit("close")
            self.browser.emit("disconnected")
