"""Portable contract tests. These do not validate Win32, WebView2 or real app.py."""

import contextlib
import ctypes
import importlib.metadata
import io
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

WINDOWS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WINDOWS))
import _job
import _backend
import desktop
import service


class Event(list):
    def __iadd__(self, callback):
        self.append(callback)
        return self


class ShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(os.environ.get("SHIGUANG_WINDOWS_TEST_WORK", WINDOWS.parents[1] / "work/windows-phase1-20261107"))
        cls.work.mkdir(parents=True, exist_ok=True)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="壳 测试 ", dir=self.work)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "拾光 项目"
        (self.root / "windows").mkdir(parents=True)
        (self.root / "static").mkdir()
        for name in ("app.py", "windows/_backend.py", "static/index.html"):
            (self.root / name).write_text("# fixture only", encoding="utf-8")
        self.backend = service.Backend(self.root, self.root / "隔离 数据", 5073)

    def start_patches(self, *, responses=None, process=None):
        process = process or Mock(pid=1234, stdin=io.StringIO())
        process.poll.return_value = None
        self.job = Mock()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(service, "check_port"))
        self.directory_lock = Mock()
        def acquire(directory):
            directory.mkdir(parents=True, exist_ok=True)
            return self.directory_lock
        stack.enter_context(patch.object(service, "DirectoryLock", side_effect=acquire))
        stack.enter_context(patch.object(service, "Job", return_value=self.job))
        spawn = stack.enter_context(patch.object(service.subprocess, "Popen", return_value=process))
        stack.enter_context(patch.object(service.subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True))
        stack.enter_context(patch.object(self.backend, "_request", side_effect=responses or [
            {"product": "拾光2.3", "version": "2.3.0", "data_root": str(self.backend.data_dir)}]))
        return spawn, process

    def test_command_uses_paths_without_shell_and_overrides_data_directory(self):
        with patch.dict(os.environ, {"PYTHONPATH": "unwanted", "SHIGUANG_DATA_DIR": "old-user-data"}):
            spawn, process = self.start_patches()
            self.backend.start()
        command = spawn.call_args.args[0]
        options = spawn.call_args.kwargs
        self.assertEqual(command[3], str(self.root / "windows/_backend.py"))
        self.assertIn("--no-browser", command)
        self.assertIn("127.0.0.1", command)
        self.assertFalse(options.get("shell", False))
        self.assertEqual(options["cwd"], str(self.root))
        self.assertEqual(options["env"]["SHIGUANG_DATA_DIR"], str(self.backend.data_dir))
        self.assertNotIn("PYTHONPATH", options["env"])
        self.assertEqual(options["encoding"], "utf-8")
        self.job.assign.assert_called_once_with(1234)
        self.assertEqual(json.loads(process.stdin.getvalue())["instance"], self.backend.instance)
        self.backend.stop()
        self.backend.stop()
        self.job.close.assert_called_once()

    def test_packaged_backend_uses_sibling_exe_and_release_marker(self):
        executable = Path(self.temp.name) / "Shiguang.exe"
        root = Path(self.temp.name) / "_internal"
        with patch.object(service.sys, "frozen", True, create=True), \
             patch.object(service.sys, "executable", str(executable)):
            command, resources = service.backend_launch(root)
        self.assertEqual(command, [str(executable.with_name("ShiguangBackend.exe")), "--shiguang-backend"])
        self.assertEqual(resources[1], root / "release.json")

    def test_failed_job_assignment_never_sends_start_handshake(self):
        _, process = self.start_patches()
        self.job.assign.side_effect = OSError("denied")
        with self.assertRaises(OSError):
            self.backend.start()
        self.assertTrue(process.stdin.closed)
        process.terminate.assert_called_once()
        self.job.close.assert_called_once()
        self.directory_lock.close.assert_called_once()

    def test_startup_identity_mismatch_cleans_only_owned_job(self):
        self.start_patches(responses=[{"product": "other", "data_root": str(self.backend.data_dir)}])
        with self.assertRaisesRegex(service.ShellError, "不匹配"):
            self.backend.start()
        self.job.close.assert_called_once()
        self.assertIsNone(self.backend.process)

    def test_wrong_data_directory_is_rejected(self):
        self.start_patches(responses=[{"product": "拾光2.3", "version": "2.3.0", "data_root": str(self.root)}])
        with self.assertRaisesRegex(service.ShellError, "不匹配"):
            self.backend.start()

    def test_timeout_cleans_owned_job(self):
        self.start_patches()
        with self.assertRaisesRegex(service.ShellError, "超时"):
            self.backend.start(timeout=0)
        self.job.close.assert_called_once()

    def test_prepare_success_is_required_and_idempotent(self):
        self.backend.process = Mock()
        self.backend.process.poll.return_value = None
        with patch.object(self.backend, "_request", return_value={"ok": True, "token": "saved"}) as request:
            self.backend.prepare_close()
            self.backend.prepare_close()
        self.assertEqual(request.call_args_list[0].args, ("/api/version",))
        self.assertEqual(request.call_args_list[1].args, (self.backend.control_path,))
        self.assertEqual(request.call_count, 2)
        self.assertTrue(self.backend.prepared)

    def test_prepare_failure_does_not_mark_saved(self):
        self.backend.process = Mock()
        self.backend.process.poll.return_value = None
        for result in ({"ok": False}, {"ok": True}, {}):
            with self.subTest(result=result), patch.object(self.backend, "_request", return_value=result):
                with self.assertRaises(service.ShellError):
                    self.backend.prepare_close()
                self.assertFalse(self.backend.prepared)

    def test_stop_closes_job_after_child_timeout(self):
        _, process = self.start_patches()
        self.backend.start()
        process.wait.side_effect = [subprocess.TimeoutExpired("fixture", 5), 0]
        self.backend.stop()
        self.job.close.assert_called_once()
        self.assertIsNone(self.backend.process)

    def test_foreign_port_is_never_reused(self):
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            self.backend.port = occupied.getsockname()[1]
            with patch.object(service, "Job") as job:
                with self.assertRaisesRegex(service.ShellError, "已占用"):
                    self.backend.start()
                job.assert_not_called()
        self.assertFalse(self.backend.data_dir.exists())

    def test_same_directory_different_ports_refused_before_spawning(self):
        # Simulated byte-range locks exercise DirectoryLock, not a Win32 claim.
        held = set()
        def locking(fd, mode, length):
            identity = (os.fstat(fd).st_dev, os.fstat(fd).st_ino)
            if identity in held:
                raise OSError("locked")
            held.add(identity)
        fake_msvcrt = SimpleNamespace(locking=locking, LK_NBLCK=1)
        other = service.Backend(self.root, self.backend.data_dir, 5074)
        with patch.dict(sys.modules, {"msvcrt": fake_msvcrt}), patch.object(service, "check_port"), \
                patch.object(service.subprocess, "Popen") as spawn:
            lock = service.DirectoryLock(self.backend.data_dir)
            try:
                with self.assertRaisesRegex(service.ShellError, "即使端口不同"):
                    other.start()
                spawn.assert_not_called()
            finally:
                lock.close()

    def test_inherited_logs_caches_and_credential_env_are_isolated(self):
        names = ["PIC_SELECTER_REQUEST_LOG", "PIC_SELECTER_SCORE_CACHE", "PIC_SELECTER_CONCURRENCY_HISTORY",
                 "SHIGUANG_SCHEDULER_HISTORY", "SHIGUANG_SCHEDULER_BUDGET", "HF_HOME", "TORCH_HOME", "TEMP"]
        sentinels = {name: "outside-fixture-only" for name in names}
        sentinels.update(ARK_API_KEY="fixture-not-a-secret", OPENAI_API_KEY="fixture-not-a-secret", PIC_SELECTER_NO_REGISTRY="1")
        with patch.dict(os.environ, sentinels):
            environment = service.child_environment(self.backend.data_dir)
        for name in names:
            self.assertTrue(Path(environment[name]).is_relative_to(self.backend.data_dir), name)
        for name in ("ARK_API_KEY", "OPENAI_API_KEY", "PIC_SELECTER_NO_REGISTRY"):
            self.assertNotIn(name, environment)

    def test_source_env_is_rejected_without_reading_it_or_starting_child(self):
        (self.root / "backend.env").touch()
        with patch.object(Path, "read_text", side_effect=AssertionError("must not read")), \
                patch.object(service.subprocess, "Popen") as spawn:
            with self.assertRaisesRegex(service.ShellError, "不读取或修改"):
                self.backend.start()
        spawn.assert_not_called()
        self.assertFalse(self.backend.data_dir.exists())

    def test_prepare_failure_keeps_backend_and_directory_lock_for_retry(self):
        self.backend.process = Mock()
        self.backend.process.poll.return_value = None
        self.backend.directory_lock = Mock()
        original_process = self.backend.process
        webview, window = self.fake_webview()
        with patch.object(self.backend, "_request", side_effect=[{}, TypeError("backend serialization"), {}, {"ok": True, "token": "saved"}]), \
                patch.object(desktop, "notify"):
            desktop.run_window(webview, self.backend)
            self.assertIs(self.close_result, False)
            self.assertFalse(self.backend.prepared)
            self.backend.directory_lock.close.assert_not_called()
            self.assertIs(self.backend.process, original_process)
            self.assertIsNone(window.events.closing[0]())
            self.assertTrue(self.backend.prepared)

    def test_foreign_replacement_is_rejected_before_prepare_post(self):
        self.backend.process = Mock()
        self.backend.process.poll.return_value = None
        with patch.object(self.backend, "_request", side_effect=service.ShellError("foreign")) as request:
            with self.assertRaises(service.ShellError):
                self.backend.prepare_close()
        request.assert_called_once_with("/api/version")

    def test_control_wrapper_checks_path_method_and_token_before_prepare(self):
        original = Mock(return_value=[b"prepared"])
        wrapped = _backend.owned_application(original, self.backend.instance, self.backend.control_token)
        valid = {"PATH_INFO": self.backend.control_path, "REQUEST_METHOD": "POST",
                 "HTTP_X_SHIGUANG_WINDOWS_CONTROL": self.backend.control_token}
        for changes, expected in (({"PATH_INFO": "/__shiguang_windows/other/prepare"}, "404"),
                                  ({"REQUEST_METHOD": "GET"}, "403"),
                                  ({"HTTP_X_SHIGUANG_WINDOWS_CONTROL": "wrong"}, "403"),
                                  ({"HTTP_X_SHIGUANG_WINDOWS_CONTROL": ""}, "403")):
            with self.subTest(changes=changes):
                respond = Mock()
                wrapped(dict(valid, **changes), respond)
                self.assertTrue(respond.call_args.args[0].startswith(expected))
                original.assert_not_called()
        wrapped(valid, Mock())
        original.assert_called_once()
        self.assertEqual(original.call_args.args[0]["PATH_INFO"], "/api/data_directory/prepare")
        self.assertEqual(valid["PATH_INFO"], self.backend.control_path)

    def test_modification_to_shared_prepare_path_is_rejected_without_connection(self):
        with patch.object(service.http.client, "HTTPConnection") as connection:
            with self.assertRaisesRegex(service.ShellError, "控制入口"):
                self.backend._request("/api/data_directory/prepare", method="POST")
        connection.assert_not_called()

    def test_port_replacement_after_owned_get_never_calls_foreign_prepare(self):
        self.backend.process = Mock()
        self.backend.process.poll.return_value = None
        self.race_evidence = []

        def business(prepare):
            def application(environ, respond):
                if environ["PATH_INFO"] == "/api/version":
                    status, payload = "200 OK", {}
                elif environ["PATH_INFO"] == "/api/data_directory/prepare":
                    prepare()
                    status, payload = "200 OK", {"ok": True, "token": "saved"}
                else:
                    status, payload = "404 Not Found", {"error": "not found"}
                respond(status, [("Content-Type", "application/json")])
                return [json.dumps(payload).encode()]
            return application

        for replacement in ("another-windows-instance", "legacy-backend"):
            with self.subTest(replacement=replacement):
                owned_prepare, foreign_prepare = Mock(), Mock()
                owned = _backend.owned_application(business(owned_prepare), self.backend.instance, self.backend.control_token)
                foreign = business(foreign_prepare)
                if replacement == "another-windows-instance":
                    foreign = _backend.owned_application(foreign, "f" * 32, "e" * 32)
                requests = []
                applications = iter((owned, foreign))

                def connect(*args, **kwargs):
                    application = next(applications)
                    connection, response = Mock(), Mock()
                    def request(method, path, body=None, headers=None):
                        requests.append({"method": method, "path": path})
                        environ = {"REQUEST_METHOD": method, "PATH_INFO": path,
                                   "HTTP_X_SHIGUANG_WINDOWS_CONTROL": headers.get("X-Shiguang-Windows-Control", "")}
                        respond = Mock()
                        payload = b"".join(application(environ, respond))
                        status, response_headers = respond.call_args.args[:2]
                        response.status = int(status.split()[0])
                        response.read.return_value = payload
                        response.getheader.side_effect = dict(response_headers).get
                    connection.request.side_effect = request
                    connection.getresponse.return_value = response
                    return connection

                with patch.object(service.http.client, "HTTPConnection", side_effect=connect):
                    with self.assertRaisesRegex(service.ShellError, "并非本次"):
                        self.backend.prepare_close()
                self.assertEqual(requests[0], {"method": "GET", "path": "/api/version"})
                self.assertEqual(requests[1], {"method": "POST", "path": self.backend.control_path})
                owned_prepare.assert_not_called()
                foreign_prepare.assert_not_called()
                self.assertFalse(self.backend.prepared)
                self.race_evidence.append({"replacement": replacement, "requests_sent": requests,
                                           "foreign_prepare_calls": foreign_prepare.call_count, "prepared": self.backend.prepared})

    def test_owned_control_endpoint_reaches_prepare_with_instance_response_header(self):
        original = Mock()
        def application(environ, respond):
            original(environ["PATH_INFO"])
            respond("200 OK", [("Content-Type", "application/json")])
            return [b'{"ok":true,"token":"saved"}']
        wrapped = _backend.owned_application(application, self.backend.instance, self.backend.control_token)
        respond = Mock()
        payload = b"".join(wrapped({"PATH_INFO": self.backend.control_path, "REQUEST_METHOD": "POST",
                                     "HTTP_X_SHIGUANG_WINDOWS_CONTROL": self.backend.control_token}, respond))
        self.assertTrue(json.loads(payload)["ok"])
        original.assert_called_once_with("/api/data_directory/prepare")
        self.assertIn(("X-Shiguang-Windows-Instance", self.backend.instance), respond.call_args.args[1])
        self.assertNotIn(self.backend.control_token, repr(respond.call_args))

    def test_request_rejects_foreign_service_and_has_no_proxy_or_redirect_handling(self):
        connection = Mock()
        response = connection.getresponse.return_value
        response.getheader.return_value = "foreign-instance"
        with patch.object(service.http.client, "HTTPConnection", return_value=connection) as connect:
            with self.assertRaisesRegex(service.ShellError, "并非本次"):
                self.backend._request("/api/version")
        connect.assert_called_once_with("127.0.0.1", 5073, timeout=1)
        response.read.assert_not_called()
        connection.close.assert_called_once()

    def test_prepare_http_conflict_and_bad_json_are_rejected(self):
        for status, raw in ((409, b'{"error":"busy"}'), (200, b"[]"), (200, b"x" * 65537)):
            with self.subTest(status=status, size=len(raw)):
                connection = Mock()
                response = connection.getresponse.return_value
                response.getheader.return_value = self.backend.instance
                response.status, response.read.return_value = status, raw
                with patch.object(service.http.client, "HTTPConnection", return_value=connection):
                    with self.assertRaises(service.ShellError):
                        self.backend._request(self.backend.control_path, method="POST")

    def fake_webview(self, renderer="edgechromium", close=True):
        window = SimpleNamespace(events=SimpleNamespace(initialized=Event(), closing=Event()))
        webview = Mock(settings={}, create_window=Mock(return_value=window))
        def start(**kwargs):
            self.initialized_result = window.events.initialized[0](renderer)
            if close and self.initialized_result is not False:
                self.close_result = window.events.closing[0]()
        webview.start.side_effect = start
        return webview, window

    def test_window_save_failure_vetoes_closing_and_allows_retry(self):
        webview, window = self.fake_webview()
        self.backend.prepare_close = Mock(side_effect=[service.ShellError("busy"), None])
        with patch.object(desktop, "notify") as notify:
            desktop.run_window(webview, self.backend)
        self.assertIs(self.close_result, False)
        notify.assert_called_once()
        self.assertIsNone(window.events.closing[0]())
        webview.start.assert_called_once_with(gui="edgechromium", private_mode=False,
                                              storage_path=str(self.backend.data_dir / "webview2"), debug=False)
        self.assertNotIn("js_api", webview.create_window.call_args.kwargs)
        self.assertTrue(webview.settings["ALLOW_DOWNLOADS"])

    def test_old_ie_renderer_is_vetoed(self):
        webview, _ = self.fake_webview(renderer="mshtml")
        with self.assertRaisesRegex(service.ShellError, "拒绝降级"):
            desktop.run_window(webview, self.backend)
        self.assertIs(self.initialized_result, False)

    def test_missing_pywebview_has_chinese_error(self):
        with patch.object(desktop.importlib.metadata, "version", side_effect=importlib.metadata.PackageNotFoundError):
            with self.assertRaisesRegex(service.ShellError, "缺少 pywebview"):
                desktop.load_webview()

    def test_missing_webview2_has_chinese_error_and_explicit_browser_choice(self):
        with patch.object(desktop.importlib.metadata, "version", return_value="6.2.1"), patch.object(desktop, "has_webview2", return_value=False):
            with self.assertRaisesRegex(service.ShellError, "未检测到.*WebView2.*") as error:
                desktop.load_webview()
            self.assertIn("--browser", str(error.exception))
            self.assertIn(desktop.WEBVIEW2_URL, str(error.exception))

    def test_native_gui_failure_has_chinese_dependency_message(self):
        webview, _ = self.fake_webview()
        webview.start.side_effect = ImportError("native dependency")
        with self.assertRaisesRegex(service.ShellError, "pythonnet 与 .NET Framework"):
            desktop.run_window(webview, self.backend)

    def test_registry_checks_machine_and_per_user_and_rejects_zero_version(self):
        registry = SimpleNamespace(HKEY_LOCAL_MACHINE=1, HKEY_CURRENT_USER=2,
                                   KEY_WOW64_32KEY=32, KEY_WOW64_64KEY=64, KEY_READ=8)
        registry.OpenKey = Mock(side_effect=lambda *args: contextlib.nullcontext(args))
        registry.QueryValueEx = Mock(side_effect=[("0.0.0.0", 1), ("130.0.1.2", 1)])
        self.assertTrue(desktop.has_webview2(registry))
        self.assertEqual([c.args[0] for c in registry.OpenKey.call_args_list], [1, 2])
        registry.QueryValueEx = Mock(return_value=("0.0.0.0", 1))
        self.assertFalse(desktop.has_webview2(registry))
        registry.OpenKey.side_effect = OSError("absent")
        self.assertFalse(desktop.has_webview2(registry))

    def test_main_browser_mode_never_imports_webview_and_always_stops_backend(self):
        fake_backend = Mock()
        with patch.object(desktop.sys, "platform", "win32"), patch.object(desktop.platform, "machine", return_value="AMD64"), \
                patch.object(desktop.sys, "version_info", (3, 11, 0)), \
                patch.object(desktop, "Backend", return_value=fake_backend), patch.object(desktop, "load_webview") as load, \
                patch.object(desktop, "run_browser", side_effect=service.ShellError("fixture")), patch.object(desktop, "notify"):
            self.assertEqual(desktop.main(["--data-dir", str(self.backend.data_dir), "--browser"]), 1)
        load.assert_not_called()
        fake_backend.stop.assert_called_once()

    def test_main_missing_runtime_never_starts_backend(self):
        with patch.object(desktop.sys, "platform", "win32"), patch.object(desktop.platform, "machine", return_value="AMD64"), \
                patch.object(desktop.sys, "version_info", (3, 11, 0)), \
                patch.object(desktop, "Backend") as backend, patch.object(desktop, "load_webview", side_effect=service.ShellError("缺少 WebView2")), \
                patch.object(desktop, "notify"):
            self.assertEqual(desktop.main(["--data-dir", str(self.backend.data_dir)]), 1)
        backend.assert_not_called()

    def test_child_parent_eof_never_imports_app(self):
        namespace = runpy.run_path(str(WINDOWS / "_backend.py"), run_name="contract_fixture")
        with patch.object(sys, "stdin", io.StringIO("")), patch.dict(sys.modules, {"app": Mock()}) as modules:
            namespace["main"]()
            modules["app"].main.assert_not_called()

    def test_child_reuses_app_main_and_adds_per_instance_identity(self):
        original = Mock(return_value=[b"fixture"])
        fake_app = SimpleNamespace(app=SimpleNamespace(wsgi_app=original), main=Mock())
        namespace = runpy.run_path(str(WINDOWS / "_backend.py"), run_name="contract_fixture")
        before_path = sys.path[:]
        try:
            with patch.object(sys, "stdin", io.StringIO(json.dumps({"instance": "a" * 32, "control_token": "b" * 32}) + "\n")), \
                    patch.dict(sys.modules, {"app": fake_app}), patch("threading.Thread"):
                namespace["main"]()
            fake_app.main.assert_called_once()
            responder = Mock()
            fake_app.app.wsgi_app({}, responder)
            original.call_args.args[1]("200 OK", [("Content-Type", "application/json")])
            self.assertIn(("X-Shiguang-Windows-Instance", "a" * 32), responder.call_args.args[1])
        finally:
            sys.path[:] = before_path

    def test_x64_job_structure_layout(self):
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            self.skipTest("x64 layout check requires a 64-bit host")
        self.assertEqual(ctypes.sizeof(_job._Limits), 64)
        self.assertEqual(ctypes.sizeof(_job._ExtendedLimits), 144)

    def test_cmd_uses_existing_python_without_installs_and_preserves_path_characters(self):
        script = (WINDOWS / "start-dev.cmd").read_text(encoding="utf-8")
        self.assertIn("DisableDelayedExpansion", script)
        self.assertIn('"%SHIGUANG_WINDOWS_PYTHON%" -B "%~dp0desktop.py" %*', script)
        for forbidden in ("pip install", "uv run", "launcher.py", "powershell", "start /b"):
            self.assertNotIn(forbidden, script.lower())


if __name__ == "__main__":
    unittest.main()
