"""Local backend lifetime; importing this module never imports Flask or app.py."""

import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

from _job import Job


class ShellError(RuntimeError):
    pass


class DirectoryLock:
    """Lock the data directory independently of the selected HTTP port."""

    def __init__(self, directory):
        import msvcrt
        directory.mkdir(parents=True, exist_ok=True)
        try:
            self.handle = (directory / "windows-shell.lock").open("a+b")
        except OSError as error:
            raise ShellError("开发数据目录不可写，无法建立 Windows 实例锁。请检查目录权限或换用独立目录。") from error
        try:
            if self.handle.seek(0, 2) == 0:
                self.handle.write(b"\0")
                self.handle.flush()
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            self.handle.close()
            raise ShellError("此数据目录已被另一 Windows 开发实例占用或无法加锁，即使端口不同也不能共用。请关闭该实例或选择独立测试目录。") from error

    def close(self):
        self.handle.close()  # Closing the handle releases the byte-range lock.


def child_environment(data_dir):
    excluded_prefixes = ("PIC_SELECTER_", "SHIGUANG_", "ARK_", "OPENAI_", "HF_", "HUGGINGFACE_", "TRANSFORMERS_")
    excluded_keys = {"PYTHONPATH", "PYTHONHOME", "__PYVENV_LAUNCHER__", "PYTHONPYCACHEPREFIX", "TORCH_HOME", "XDG_CACHE_HOME"}
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(excluded_prefixes) and key.upper() not in excluded_keys}
    paths = {
        "SHIGUANG_DATA_DIR": data_dir,
        "PIC_SELECTER_CONCURRENCY_HISTORY": data_dir / "config/concurrency.json",
        "PIC_SELECTER_SCORE_CACHE": data_dir / "scores",
        "PIC_SELECTER_REQUEST_LOG": data_dir / "logs/requests.jsonl",
        "SHIGUANG_SCHEDULER_HISTORY": data_dir / "config/scheduler.json",
        "SHIGUANG_SCHEDULER_BUDGET": data_dir / "config/api_budget.sqlite3",
        "HF_HOME": data_dir / "cache/huggingface",
        "HF_HUB_CACHE": data_dir / "cache/huggingface/hub",
        "HUGGINGFACE_HUB_CACHE": data_dir / "cache/huggingface/hub",
        "HUGGINGFACE_ASSETS_CACHE": data_dir / "cache/huggingface/assets",
        "HF_XET_CACHE": data_dir / "cache/huggingface/xet",
        "TRANSFORMERS_CACHE": data_dir / "cache/huggingface/hub",
        "TORCH_HOME": data_dir / "cache/torch",
        "XDG_CACHE_HOME": data_dir / "cache",
    }
    temporary = data_dir / "work/tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    paths.update(TEMP=temporary, TMP=temporary, TMPDIR=temporary)
    environment.update({key: str(value) for key, value in paths.items()})
    environment.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                       PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    return environment


def check_port(port):
    if not 1 <= port <= 65535:
        raise ShellError("端口必须在 1–65535 之间。")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            if os.name == "nt":
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", port))
    except OSError as error:
        raise ShellError(f"本机端口 {port} 已占用或不可用；请关闭其他实例或用 --port 指定空闲端口。") from error


def backend_launch(root):
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).with_name("ShiguangBackend.exe")
        return [str(executable), "--shiguang-backend"], (executable, root / "release.json")
    script = root / "windows/_backend.py"
    return [sys.executable, "-u", "-B", str(script)], (root / "app.py", script)


class Backend:
    def __init__(self, root, data_dir, port=5073):
        self.root = Path(root).resolve()
        self.data_dir = Path(data_dir).resolve()
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.instance = uuid.uuid4().hex
        self.control_token = uuid.uuid4().hex
        self.control_path = f"/__shiguang_windows/{self.instance}/prepare"
        self.process = self.job = self.log = None
        self.directory_lock = None
        self.assigned = False
        self.prepared = False

    def _request(self, path, *, method="GET", timeout=1):
        headers = {"Origin": self.url, "Content-Type": "application/json"}
        if method != "GET":
            if method != "POST" or path != self.control_path:
                raise ShellError("修改请求必须使用本次 Windows 实例的控制入口。")
            headers["X-Shiguang-Windows-Control"] = self.control_token
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            connection.request(method, path, body=b"{}" if method == "POST" else None,
                               headers=headers)
            response = connection.getresponse()
            if response.getheader("X-Shiguang-Windows-Instance") != self.instance:
                raise ShellError("端口服务并非本次启动的后端，已拒绝连接。")
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ShellError("后端响应过大。")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ShellError("后端响应格式无效。")
            if response.status != 200:
                raise ShellError("后端未允许此操作；请先在页面完成或停止写星、导出、分组及补评，再重试关闭。")
            return payload
        finally:
            connection.close()

    def start(self, timeout=60):
        command, resources = backend_launch(self.root)
        for resource in (*resources, self.root / "static/index.html"):
            if not resource.is_file():
                raise ShellError(f"缺少运行资源：{resource}")
        source_env = self.root / "backend.env"
        if source_env.exists() or source_env.is_symlink():
            raise ShellError("源码目录存在 backend.env，可能破坏开发数据隔离。请使用不含该文件的测试源码副本；本入口不读取或修改它。")
        check_port(self.port)
        try:
            self.directory_lock = DirectoryLock(self.data_dir)
            self.job = Job()
            self.log = (self.data_dir / "windows-backend.log").open("a", encoding="utf-8")
            environment = child_environment(self.data_dir)
            self.process = subprocess.Popen(
                [*command, "--host", "127.0.0.1", "--port", str(self.port), "--no-browser"],
                cwd=str(self.root), env=environment, stdin=subprocess.PIPE,
                stdout=self.log, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.job.assign(self.process.pid)
            self.assigned = True
            self.process.stdin.write(json.dumps({"instance": self.instance, "control_token": self.control_token}) + "\n")
            self.process.stdin.flush()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise ShellError(f"后端启动失败，请检查 {self.data_dir / 'windows-backend.log'}；本入口不会安装依赖。")
                try:
                    version = self._request("/api/version")
                except (OSError, http.client.HTTPException):
                    time.sleep(.1)
                    continue
                expected_data = os.path.normcase(str(self.data_dir))
                actual_data = os.path.normcase(str(Path(version.get("data_root", "")).resolve()))
                if (version.get("product") != "拾光2.3" or version.get("version") != "2.3.0"
                        or actual_data != expected_data):
                    raise ShellError("后端版本或数据目录不匹配，已拒绝连接。")
                return
            raise ShellError(f"后端启动超时；请检查 {self.data_dir / 'windows-backend.log'}。")
        except BaseException:
            self.stop()
            raise

    def prepare_close(self):
        if self.prepared or self.process is None or self.process.poll() is not None:
            return
        self._request("/api/version")
        result = self._request(self.control_path, method="POST", timeout=30)
        if result.get("ok") is not True or not result.get("token"):
            raise ShellError("断点尚未安全保存，请等待任务结束后再关闭。")
        self.prepared = True

    def stop(self):
        """Always release our own job, including partial startup and GUI failures."""
        try:
            if self.process is not None:
                if self.process.stdin is not None and not self.process.stdin.closed:
                    try:
                        if self.assigned:
                            self.process.stdin.write("stop\n")
                            self.process.stdin.flush()
                    except (BrokenPipeError, OSError):
                        pass
                    finally:
                        self.process.stdin.close()
                if not self.assigned and self.process.poll() is None:
                    self.process.terminate()  # Only the Popen child, still behind its import gate.
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # The gate ensures app.py never runs if job assignment failed.
                    if not self.assigned:
                        self.process.kill()
        finally:
            if self.job is not None:
                self.job.close()
                self.job = None
            if self.log is not None:
                self.log.close()
                self.log = None
            if self.process is not None:
                self.process.wait(timeout=5)
                self.process = None
            if self.directory_lock is not None:
                self.directory_lock.close()
                self.directory_lock = None
