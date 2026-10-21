"""Exercise supervisor classes without starting processes or runtime loggers."""
import ast
import json
import logging
import socket
import sys
import threading
import time
import types
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[2]


def load_classes(relative, names):
    path = ROOT / relative
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name in names]
    namespace = {
        "threading": threading, "json": json, "urllib": urllib,
        "socket": socket, "sys": sys, "time": time,
        "logger": logging.getLogger("supervisor-test"), "SUPERVISOR_PORT": 7002,
    }
    code = "from __future__ import annotations\n" + "\n".join(ast.unparse(node) for node in classes)
    exec(compile(code, str(path), "exec"), namespace)
    return namespace


Supervisor = load_classes(
    "desktop-electron/resources/supervisor/supervisor.py", {"Supervisor"}
)["Supervisor"]


class SupervisorLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.supervisor = Supervisor.__new__(Supervisor)
        self.supervisor.manager = MagicMock()
        self.supervisor.manager.processes = {}
        self.supervisor.manager.is_running.return_value = False
        self.supervisor.lifecycle_lock = threading.RLock()
        self.supervisor._health_failure_started = {}
        self.supervisor.service_ports = {"backend": 7000, "playwright-worker": 7001}
        self.supervisor.preferred_service_ports = dict(self.supervisor.service_ports)
        self.supervisor.external_services = {}

    def test_allocator_reserves_control_port(self):
        self.supervisor._can_bind_port = lambda port, host="127.0.0.1": port not in {7000, 7001}
        self.supervisor._refresh_dynamic_service_ports()
        self.assertEqual(self.supervisor.service_ports, {"backend": 7003, "playwright-worker": 7004})
        self.assertIn(7002, self.supervisor._get_reserved_dynamic_ports("backend"))

    @unittest.skipUnless(sys.platform == "win32", "Windows exclusive port allocation")
    def test_allocator_does_not_reuse_an_existing_windows_listener(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            self.assertFalse(self.supervisor._can_bind_port(port))
        self.assertTrue(self.supervisor._can_bind_port(port))

    def test_unrelated_open_port_is_not_a_running_backend(self):
        self.supervisor.is_port_in_use = MagicMock(return_value=True)
        self.supervisor._http_ok = MagicMock(return_value=False)
        self.supervisor.external_services["backend"] = True
        status = self.supervisor.get_service_status("backend")
        self.assertFalse(status["running"])
        self.assertFalse(status["external"])
        self.assertEqual(status["source"], "stopped")

    def test_verified_external_backend_can_be_reused(self):
        self.supervisor.is_port_in_use = MagicMock(return_value=True)
        self.supervisor._http_ok = MagicMock(return_value=True)
        status = self.supervisor.get_service_status("backend")
        self.assertTrue(status["running"])
        self.assertTrue(status["external"])
        self.supervisor._http_ok.assert_called_once_with(
            "http://127.0.0.1:7000/health", service="backend"
        )

    def test_managed_unhealthy_service_is_not_masked_by_stale_external_status(self):
        self.supervisor.manager.is_running.return_value = True
        self.supervisor._is_service_ready = MagicMock(return_value=False)
        self.supervisor.external_services["backend"] = True
        status = self.supervisor.get_service_status("backend")
        self.assertFalse(status["running"])
        self.assertEqual(status["source"], "unhealthy")

    def test_health_requires_expected_service_identity(self):
        for payload, service, expected in [
            ({"status": "ok", "message": "Supervisor is running"}, "backend", False),
            ({"status": "healthy", "version": "2.0"}, "backend", True),
            ({"status": "ok", "service": "playwright-worker"}, "playwright-worker", True),
            ({"status": "healthy", "version": "2.0"}, "playwright-worker", False),
        ]:
            with self.subTest(payload=payload):
                response = MagicMock()
                response.status = 200
                response.read.return_value = json.dumps(payload).encode()
                response.__enter__.return_value = response
                with patch.object(urllib.request, "urlopen", return_value=response):
                    self.assertEqual(
                        self.supervisor._http_ok("http://127.0.0.1:1/health", service=service),
                        expected,
                    )

    def test_service_env_uses_latest_port_not_stale_parent_env(self):
        self.supervisor.service_ports["backend"] = 7004
        env = self.supervisor.get_service_env(
            "backend", {"BACKEND_PORT": "7000", "SYN_BACKEND_PORT": "7000"}
        )
        self.assertEqual({env[key] for key in ("PORT", "BACKEND_PORT", "SYN_BACKEND_PORT")}, {"7004"})
        self.supervisor.service_ports["playwright-worker"] = 7005
        env = self.supervisor.get_service_env("playwright-worker", {"PLAYWRIGHT_WORKER_PORT": "7001"})
        self.assertEqual(env["PLAYWRIGHT_WORKER_PORT"], "7005")

    def monitor_backend(self):
        process = MagicMock(pid=101)
        process.poll.return_value = None
        self.supervisor.manager.processes = {"backend": process}
        self.supervisor._is_service_ready = MagicMock(return_value=False)
        self.supervisor.start_named_service = MagicMock(return_value=True)
        return process, {"backend": 0}

    def test_short_health_failure_does_not_kill_live_browser_process_tree(self):
        _, failures = self.monitor_backend()
        with patch.object(time, "monotonic", side_effect=[0, 7, 14, 35, 70, 119]):
            for _ in range(6):
                self.supervisor._monitor_services_once(failures)
        self.assertEqual(failures["backend"], 6)
        self.supervisor.manager.stop_process.assert_not_called()
        self.supervisor.start_named_service.assert_not_called()

    def test_recovery_resets_failure_window(self):
        _, failures = self.monitor_backend()
        with patch.object(time, "monotonic", return_value=0):
            self.supervisor._monitor_services_once(failures)
        self.supervisor._is_service_ready.return_value = True
        self.supervisor._monitor_services_once(failures)
        self.assertEqual(failures["backend"], 0)
        self.assertEqual(self.supervisor._health_failure_started, {})
        self.supervisor._is_service_ready.return_value = False
        with patch.object(time, "monotonic", return_value=300):
            self.supervisor._monitor_services_once(failures)
        self.supervisor.manager.stop_process.assert_not_called()
        self.assertEqual(failures["backend"], 1)

    def test_longer_confirmation_can_save_slow_backend(self):
        process, failures = self.monitor_backend()
        failures["backend"] = 3
        self.supervisor._health_failure_started["backend"] = (process, 0)
        self.supervisor._is_service_ready.side_effect = [False, True]
        with patch.object(time, "monotonic", return_value=121):
            self.supervisor._monitor_services_once(failures)
        self.supervisor._is_service_ready.assert_any_call("backend", timeout=10.0)
        self.supervisor.manager.stop_process.assert_not_called()
        self.assertEqual(failures["backend"], 0)
        self.assertEqual(self.supervisor._health_failure_started, {})

    def test_persistent_hang_still_restarts_after_grace_and_confirmation(self):
        process, failures = self.monitor_backend()
        failures["backend"] = 3
        self.supervisor._health_failure_started["backend"] = (process, 0)
        with patch.object(time, "monotonic", return_value=121):
            self.supervisor._monitor_services_once(failures)
        self.supervisor._is_service_ready.assert_any_call("backend", timeout=10.0)
        self.supervisor.manager.stop_process.assert_called_once_with("backend")
        self.supervisor.start_named_service.assert_called_once_with("backend")
        self.assertEqual(failures["backend"], 0)
        self.assertEqual(self.supervisor._health_failure_started, {})

    def test_three_failures_are_required_even_after_long_pause(self):
        _, failures = self.monitor_backend()
        with patch.object(time, "monotonic", side_effect=[0, 121]):
            self.supervisor._monitor_services_once(failures)
            self.supervisor._monitor_services_once(failures)
        self.supervisor.manager.stop_process.assert_not_called()
        with patch.object(time, "monotonic", return_value=122):
            self.supervisor._monitor_services_once(failures)
        self.supervisor.manager.stop_process.assert_called_once_with("backend")

    def test_worker_failure_window_is_independent_of_healthy_backend(self):
        backend, failures = self.monitor_backend()
        worker = MagicMock(pid=102)
        worker.poll.return_value = None
        self.supervisor.manager.processes["playwright-worker"] = worker
        failures["playwright-worker"] = 5
        self.supervisor._health_failure_started["playwright-worker"] = (worker, 0)
        self.supervisor._is_service_ready.side_effect = lambda name, **_: name == "backend"
        with patch.object(time, "monotonic", return_value=121):
            self.supervisor._monitor_services_once(failures)
        self.supervisor.manager.stop_process.assert_called_once_with("playwright-worker")
        self.assertIs(self.supervisor.manager.processes["backend"], backend)

    def test_new_process_does_not_inherit_old_process_failures(self):
        _, failures = self.monitor_backend()
        failures["backend"] = 10
        self.supervisor._health_failure_started["backend"] = (object(), 0)
        with patch.object(time, "monotonic", return_value=300):
            self.supervisor._monitor_services_once(failures)
        self.supervisor.manager.stop_process.assert_not_called()
        self.assertEqual(failures["backend"], 1)

    def test_exited_backend_recovers_without_waiting_for_health_grace(self):
        process, failures = self.monitor_backend()
        process.poll.return_value = 1
        process.returncode = 1
        self.supervisor._monitor_services_once(failures)
        self.supervisor.manager.stop_process.assert_called_once_with("backend")
        self.supervisor.start_named_service.assert_called_once_with("backend")
        self.supervisor._is_service_ready.assert_not_called()

    def test_health_probe_failure_logs_reason_and_elapsed_time(self):
        with (
            patch.object(urllib.request, "urlopen", side_effect=TimeoutError("timed out")),
            self.assertLogs("supervisor-test", level="WARNING") as captured,
        ):
            self.assertFalse(self.supervisor._http_ok("http://127.0.0.1:7000/health", service="backend"))
        message = "\n".join(captured.output)
        self.assertIn("TimeoutError: timed out", message)
        self.assertIn("elapsed=", message)
        self.assertIn("timeout=2.0s", message)

    def test_confirmation_timeout_is_passed_to_http_probe(self):
        self.supervisor.manager.is_running.return_value = True
        self.supervisor.is_port_in_use = MagicMock(return_value=True)
        self.supervisor._http_ok = MagicMock(return_value=True)
        self.assertTrue(self.supervisor._is_service_ready("backend", timeout=10.0))
        self.supervisor._http_ok.assert_called_once_with(
            "http://127.0.0.1:7000/health", timeout=10.0, service="backend"
        )

    def test_real_slow_http_response_can_recover_on_longer_probe(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(0.1)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"healthy","version":"test"}')
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass  # The first probe intentionally disconnects early.

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/health"
            self.assertFalse(self.supervisor._http_ok(url, timeout=0.01, service="backend"))
            self.assertTrue(self.supervisor._http_ok(url, timeout=2, service="backend"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_restart_calls_are_serialized(self):
        entered = threading.Event()
        release = threading.Event()
        active = 0
        maximum = 0
        count = 0

        def start(name):
            nonlocal active, maximum, count
            active += 1
            maximum = max(maximum, active)
            count += 1
            entered.set()
            release.wait(2)
            active -= 1
            return True

        self.supervisor.start_named_service = start
        first = threading.Thread(target=self.supervisor.restart_service, args=("backend",))
        second = threading.Thread(target=self.supervisor.restart_service, args=("backend",))
        first.start()
        self.assertTrue(entered.wait(2))
        second.start()
        release.set()
        first.join(2)
        second.join(2)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(count, 2)
        self.assertEqual(maximum, 1)

    def test_control_api_bind_failure_does_not_start_children(self):
        api = types.ModuleType("api_server")
        api.SupervisorHTTPServer = MagicMock()
        api.SupervisorHTTPServer.return_value.start.return_value = False
        self.supervisor.start_services = MagicMock()
        self.supervisor.monitor_loop = MagicMock()
        self.supervisor.stop_all = MagicMock()
        with patch.dict(sys.modules, {"api_server": api}):
            self.supervisor.run()
        self.supervisor.start_services.assert_not_called()
        self.supervisor.monitor_loop.assert_not_called()
        self.supervisor.stop_all.assert_called_once()
