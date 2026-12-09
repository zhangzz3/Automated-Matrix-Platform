"""Development tests; the delivered recorder itself requires no Python."""
import base64
import contextlib
import http.server
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1] / "warmup-recorder"
POWERSHELL = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"


def run_ps(source, *, env=None, timeout=40):
    encoded = base64.b64encode(source.encode("utf-16-le")).decode("ascii")
    result = subprocess.run(
        [str(POWERSHELL), "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        capture_output=True, timeout=timeout, env=env,
    )
    if result.returncode:
        raise AssertionError(result.stdout.decode("utf-8", "replace") + result.stderr.decode("utf-8", "replace"))
    return result.stdout.decode("utf-8-sig", "replace").strip()


@contextlib.contextmanager
def endpoint(mode="ok"):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                if mode == "slow":
                    time.sleep(0.5)
                if mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/private")
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                if mode == "drip":
                    self.wfile.write(b'{"status":')
                    self.wfile.flush()
                    time.sleep(0.7)
                    self.wfile.write(b'"healthy"}')
                elif mode == "oversized":
                    self.wfile.write(b"x" * 10000)
                elif mode == "wrong":
                    self.wfile.write(b'{"status":"ok","message":"Unrelated app"}')
                else:
                    self.wfile.write(b'{"status":"healthy","version":"1.2.0","private":"password-test-secret"}')
            except (ConnectionError, OSError):
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


@unittest.skipUnless(POWERSHELL.exists(), "Windows PowerShell required")
class RecorderTests(unittest.TestCase):
    def test_launcher_reads_local_options_and_stops_cleanly(self):
        with tempfile.TemporaryDirectory(prefix="recorder-launch-test-") as directory:
            session = Path(directory)
            (session / "session.token").touch()
            (session / "stop.signal").touch()
            options = session / "local-options.json"
            options.write_text(json.dumps({"session_directory": str(session), "duration_minutes": 1,
                                          "backend_port": 0, "install_root": "", "data_root": ""}), encoding="utf-8")
            env = dict(os.environ, RECORDER_SOURCE=str(ROOT), RECORDER_OPTIONS=str(options))
            run_ps("""
                & (Join-Path $env:RECORDER_SOURCE 'RunCollector.ps1') -OptionsPath $env:RECORDER_OPTIONS
            """, env=env)
            result = json.loads((session / "finished.json").read_text(encoding="utf-8-sig"))
            self.assertEqual(result["reason"], "user_stop")

    def test_archive_allowlist_and_hash_without_module_autoload(self):
        with tempfile.TemporaryDirectory(prefix="recorder-export-test-") as directory:
            session = Path(directory) / "session"
            session.mkdir()
            (session / "SUMMARY.txt").write_text("test summary", encoding="utf-8")
            (session / "events.jsonl").write_text('{}\n', encoding="utf-8")
            for name in ("local-options.json", "session.token", "cookie.db", "mark.signal"):
                (session / name).write_text("DO_NOT_EXPORT", encoding="utf-8")
            env = dict(os.environ, RECORDER_SOURCE=str(ROOT), RECORDER_SESSION=str(session))
            result = json.loads(run_ps("""
                . (Join-Path $env:RECORDER_SOURCE 'Core.ps1')
                $hash=Get-SafeHash (Join-Path $env:RECORDER_SESSION 'SUMMARY.txt')
                $zip=Export-RecorderSession $env:RECORDER_SESSION
                $refused=$false
                try { Export-RecorderSession $env:RECORDER_SESSION } catch { $refused=$true }
                @{hash=$hash; overwrite_refused=$refused} | ConvertTo-Json -Compress
            """, env=env))
            import hashlib
            self.assertEqual(result["hash"], hashlib.sha256(b"test summary").hexdigest().upper())
            self.assertTrue(result["overwrite_refused"])
            with zipfile.ZipFile(str(session) + ".zip") as archive:
                self.assertEqual(set(archive.namelist()), {"SUMMARY.txt", "events.jsonl"})
                self.assertNotIn(b"DO_NOT_EXPORT", b"".join(archive.read(name) for name in archive.namelist()))

    def test_process_ownership_and_pid_reuse_filter(self):
        env = dict(os.environ, RECORDER_SOURCE=str(ROOT))
        result = json.loads(run_ps("""
            . (Join-Path $env:RECORDER_SOURCE 'Core.ps1')
            $items=@(
                @{Id=1;ParentId=0;Path='C:\\fixture\\app\\python.exe';StartedUtc='2026-10-16T10:00:00Z'},
                @{Id=2;ParentId=1;Path='C:\\Chrome\\chrome.exe';StartedUtc='2026-10-16T10:01:00Z'},
                @{Id=3;ParentId=0;Path='C:\\Chrome\\chrome.exe';StartedUtc='2026-10-16T10:01:00Z'},
                @{Id=4;ParentId=1;Path='C:\\Chrome\\chrome.exe';StartedUtc='2026-10-16T09:00:00Z'},
                @{Id=5;ParentId=0;Path='C:\\fixture\\app-other\\python.exe';StartedUtc='2026-10-16T10:00:00Z'}
            )
            @(Get-AppProcesses $items 'C:\\fixture\\app' | ForEach-Object { $_.Id } | Sort-Object) | ConvertTo-Json -Compress
        """, env=env))
        self.assertEqual(result, [1, 2])

    def test_collector_duration_and_size_stop(self):
        for mode, expected in (("duration", "duration_limit"), ("size", "size_limit")):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="recorder-limit-test-") as directory:
                session = Path(directory)
                (session / "session.token").touch()
                if mode == "size":
                    (session / "padding.test").write_bytes(b"x" * (1024 * 1024))
                env = dict(os.environ, RECORDER_SOURCE=str(ROOT), RECORDER_SESSION=str(session))
                run_ps("""
                    & (Join-Path $env:RECORDER_SOURCE 'Collect.ps1') -SessionDirectory $env:RECORDER_SESSION -DurationSeconds 5 -MaxMegabytes 1
                """, env=env)
                result = json.loads((session / "finished.json").read_text(encoding="utf-8-sig"))
                self.assertEqual(result["reason"], expected)

    def test_ps51_parser_and_ui_construction(self):
        env = dict(os.environ, RECORDER_SOURCE=str(ROOT))
        output = run_ps("""
            $ErrorActionPreference='Stop'
            Get-ChildItem -LiteralPath $env:RECORDER_SOURCE -Filter '*.ps1' | ForEach-Object {
                $tokens=$null; $errors=$null
                [void][Management.Automation.Language.Parser]::ParseFile($_.FullName,[ref]$tokens,[ref]$errors)
                if ($errors.Count) { throw ($errors | Out-String) }
            }
            & (Join-Path $env:RECORDER_SOURCE 'Recorder.ps1') -SmokeTest
        """, env=env)
        self.assertIn("WinForms construction OK", output)

    def test_log_allowlist_drops_all_original_fields(self):
        env = dict(os.environ, RECORDER_SOURCE=str(ROOT))
        result = json.loads(run_ps("""
            . (Join-Path $env:RECORDER_SOURCE 'Core.ps1')
            $line='2026-10-16 18:58:51 [AccountWarmup] auto assist failed account=account_SECRET name=private-name password=pass_SECRET proxy=203.0.113.9 cookie=token_SECRET: Target page, context or browser has been closed'
            $event=Get-LogEvent $line
            $ignored=Get-LogEvent 'cookie=token_SECRET password=pass_SECRET'
            @{event=$event; ignored=$ignored} | ConvertTo-Json -Depth 5 -Compress
        """, env=env))
        self.assertEqual(result["event"]["event"], "warmup_target_closed")
        self.assertEqual(result["event"]["source_time_as_logged"], "2026-10-16 18:58:51")
        self.assertIsNone(result["ignored"])
        text = json.dumps(result)
        for secret in ("SECRET", "private-name", "203.0.113.9"):
            self.assertNotIn(secret, text)

    def test_log_tail_rotation_split_lines_and_source_preservation(self):
        with tempfile.TemporaryDirectory(prefix="recorder-log-test-") as directory:
            fixture = Path(directory)
            logs = fixture / "logs" / "supervisor"
            logs.mkdir(parents=True)
            log = logs / "supervisor.log"
            log.write_text("2026-10-16 18:58:19 backend health check failed (1/3) secret_INITIAL\n", encoding="utf-8")
            env = dict(os.environ, RECORDER_SOURCE=str(ROOT), RECORDER_FIXTURE=directory)
            run_ps("""
                . (Join-Path $env:RECORDER_SOURCE 'Core.ps1')
                $root=$env:RECORDER_FIXTURE; $offsets=@{}
                $logs=Join-Path $root 'logs'; $file=Join-Path $logs 'supervisor\\supervisor.log'
                Read-LogEvents $root @($logs) $offsets
                [IO.File]::AppendAllText($file, '2026-10-16 18:58:33 Stopping back')
                Read-LogEvents $root @($logs) $offsets
                [IO.File]::AppendAllText($file, "end... secret_SPLIT`n")
                Read-LogEvents $root @($logs) $offsets
                [IO.File]::WriteAllText($file, "2026-10-16 18:58:54 backend started successfully secret_ROTATED`n")
                Read-LogEvents $root @($logs) $offsets
            """, env=env)
            events = [json.loads(line) for line in (fixture / "events.jsonl").read_text().splitlines()]
            self.assertEqual([event["event"] for event in events], ["backend_health_failed", "backend_stopping", "backend_started"])
            self.assertNotIn("secret_", (fixture / "events.jsonl").read_text())
            self.assertIn("secret_ROTATED", log.read_text())

    def probe(self, port, timeout=1500, kind="service"):
        env = dict(os.environ, RECORDER_SOURCE=str(ROOT), RECORDER_PORT=str(port), RECORDER_TIMEOUT=str(timeout), RECORDER_KIND=kind)
        return json.loads(run_ps("""
            . (Join-Path $env:RECORDER_SOURCE 'Core.ps1')
            $probe=Start-LocalProbe ([int]$env:RECORDER_PORT) $env:RECORDER_KIND ([int]$env:RECORDER_TIMEOUT)
            do { $result=Complete-LocalProbe $probe; if (!$result) { Start-Sleep -Milliseconds 25 } } while (!$result)
            $result | ConvertTo-Json -Compress
        """, env=env, timeout=15))

    def test_probe_identity_privacy_redirects_size_and_deadline(self):
        for mode, expected in (("ok", "ok"), ("slow", "timeout"), ("drip", "timeout"), ("wrong", "identity_mismatch"), ("redirect", "http_error")):
            with self.subTest(mode=mode), endpoint(mode) as port:
                result = self.probe(port, timeout=200 if mode in {"slow", "drip"} else 1500)
                self.assertEqual(result["state"], expected, result)
                self.assertNotIn("password-test-secret", json.dumps(result))
                if expected == "timeout":
                    self.assertLess(result["elapsed_ms"], 1500)
        with endpoint("oversized") as port:
            self.assertNotEqual(self.probe(port)["state"], "ok")
        with endpoint() as port:
            self.assertNotEqual(self.probe(port, kind="supervisor")["state"], "ok")

    def test_native_metrics_without_cim(self):
        env = dict(os.environ, RECORDER_SOURCE=str(ROOT))
        result = json.loads(run_ps("""
            Add-Type -Path (Join-Path $env:RECORDER_SOURCE 'NativeMetrics.cs')
            $first=[SynapseRecorder.NativeMetrics]::System()
            Start-Sleep -Milliseconds 150
            $second=[SynapseRecorder.NativeMetrics]::System()
            @{system=$second; processes=[SynapseRecorder.NativeMetrics]::Processes().Count; listeners=[SynapseRecorder.NativeMetrics]::Listeners().Count} | ConvertTo-Json -Depth 4 -Compress
            [SynapseRecorder.NativeMetrics]::Close()
        """, env=env))
        self.assertGreater(result["system"]["TotalMemory"], 0)
        self.assertGreaterEqual(result["system"]["CpuPercent"], 0)
        self.assertLessEqual(result["system"]["CpuPercent"], 100)
        self.assertGreater(result["processes"], 0)

    def test_collector_stop_marker_and_sensitive_fixture_unchanged(self):
        with tempfile.TemporaryDirectory(prefix="recorder-full-test-") as directory, endpoint() as port:
            fixture = Path(directory)
            session = fixture / "session"
            session.mkdir()
            (session / "session.token").touch()
            data = fixture / "data"
            logs = data / "logs" / "supervisor"
            logs.mkdir(parents=True)
            private = data / "db" / "account_warmup.json"
            private.parent.mkdir()
            original = b'{"personas":[{"name":"private-persona-secret"}]}'
            private.write_bytes(original)
            log = logs / "supervisor.log"
            log.write_text("2026-10-16 18:58:33 Restarting unhealthy service: backend password=pass_SECRET\n", encoding="utf-8")
            env = dict(os.environ, RECORDER_SOURCE=str(ROOT), RECORDER_SESSION=str(session), RECORDER_DATA=str(data), RECORDER_PORT=str(port))
            source = """
                & (Join-Path $env:RECORDER_SOURCE 'Collect.ps1') -SessionDirectory $env:RECORDER_SESSION -DataRoot $env:RECORDER_DATA -BackendPort ([int]$env:RECORDER_PORT) -DurationSeconds 20
            """
            encoded = base64.b64encode(source.encode("utf-16-le")).decode("ascii")
            proc = subprocess.Popen([str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 25
                while time.monotonic() < deadline:
                    if (session / "samples.jsonl").exists() and (session / "probes.jsonl").exists():
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.2)
                debug_events = (session / "events.jsonl").read_text(encoding="utf-8-sig") if (session / "events.jsonl").exists() else "no events"
                self.assertIsNone(proc.poll(), debug_events)
                (session / "mark.signal").touch()
                marker_deadline = time.monotonic() + 10
                while (session / "mark.signal").exists() and time.monotonic() < marker_deadline:
                    if proc.poll() is not None:
                        break
                    time.sleep(0.1)
                self.assertFalse((session / "mark.signal").exists(), "collector did not acknowledge marker")
                (session / "stop.signal").touch()
                stdout, stderr = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, stdout.decode(errors="replace") + stderr.decode(errors="replace"))
                status = json.loads((session / "status.json").read_text(encoding="utf-8-sig"))
                self.assertEqual(status["state"], "finished")
                self.assertEqual(status["stop_reason"], "user_stop")
                self.assertGreaterEqual(status["samples"], 1)
                self.assertEqual(status["markers"], 1)
                self.assertEqual(private.read_bytes(), original)
                events = (session / "events.jsonl").read_text(encoding="utf-8-sig")
                self.assertIn("backend_health_restart", events)
                self.assertIn("user_fault_marker", events)
                exported = "".join(path.read_text(encoding="utf-8-sig") for path in session.glob("*.json*"))
                self.assertNotIn("private-persona-secret", exported)
                self.assertNotIn("pass_SECRET", exported)
                self.assertNotIn(str(data), exported)
                self.assertTrue((session / "SUMMARY.txt").exists())
            finally:
                if proc.poll() is None:
                    # Test-owned collector only; never terminate application PIDs.
                    (session / "stop.signal").touch()
                    proc.communicate(timeout=20)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
