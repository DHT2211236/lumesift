"""2.3 的独立持久化空间。"""
import os
import json
import sys
import shutil
import subprocess
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE_INFO = ROOT / "release.json"
PACKAGED = RELEASE_INFO.is_file()


def default_data_directory():
    if not PACKAGED:
        return ROOT / "var"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/拾光"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "Shiguang"
    return Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))) / "shiguang"


DATA = Path(os.environ.get("SHIGUANG_DATA_DIR", str(default_data_directory())))
CONFIG = DATA / "config"
LOCAL_MODEL_DIR = DATA / "local_models" if PACKAGED and os.name == "nt" else ROOT / (
    "model_assets/local_models" if PACKAGED else "var/local_models")
VENDOR_DIR = ROOT / ("vendor" if PACKAGED else "var/vendor")


def model_directory():
    if not PACKAGED:
        return ROOT / "models"
    target = DATA / "models"
    if os.name == "nt" and not (ROOT / "models").is_dir():
        return target  # Windows candidate provisions models separately in its local data directory.
    if not (target / ".bundled-models-ready").is_file():
        def copy(source, destination):
            source, destination = Path(source), Path(destination)
            if source.is_symlink():
                resolved = source.resolve(strict=True)
                if not resolved.is_relative_to((ROOT / "models").resolve()):
                    raise RuntimeError("内置模型链接无效")
                link = os.path.relpath(target / resolved.relative_to((ROOT / "models").resolve()), destination.parent)
                if destination.is_symlink() and os.readlink(destination) == link:
                    return str(destination)
            elif destination.is_file() and not destination.is_symlink() and destination.stat().st_size == source.stat().st_size:
                return destination
            temporary = str(destination) + "." + uuid.uuid4().hex + ".tmp"
            try:
                if source.is_symlink():
                    Path(temporary).symlink_to(link)
                elif sys.platform != "darwin" or subprocess.run(["/bin/cp", "-cL", source, temporary], stderr=subprocess.DEVNULL).returncode != 0:
                    shutil.copy2(source, temporary)
                os.replace(temporary, destination)
                return destination
            finally:
                Path(temporary).unlink(missing_ok=True)
        shutil.copytree(ROOT / "models", target, dirs_exist_ok=True, copy_function=copy)
        (target / ".bundled-models-ready").touch()
    return target
# The macOS packager stamps this file from Info.plist. The Windows validation shell has its own version handshake.
_MAC_RELEASE = json.loads(RELEASE_INFO.read_text(encoding="utf-8")) if PACKAGED and sys.platform == "darwin" else {}
VERSION = _MAC_RELEASE.get("version", "2.3.0")
BUILD_NUMBER = _MAC_RELEASE.get("build")
EDITION = "2.3"
os.environ.setdefault("PIC_SELECTER_CONCURRENCY_HISTORY", str(CONFIG / "concurrency.json"))
os.environ.setdefault("PIC_SELECTER_SCORE_CACHE", str(DATA / "scores"))
os.environ.setdefault("PIC_SELECTER_REQUEST_LOG", str(DATA / "logs" / "requests.jsonl"))

LEGACY_REGISTRY = Path.home() / ".local/share/pic_selecter/jobs_registry.json"


def assert_no_legacy_conflict(folder):
    """只读核查1.0的已知运行任务，重叠目录禁止文件修改。"""
    try:
        payload = json.loads(LEGACY_REGISTRY.read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        raise ValueError("无法核查1.0任务状态，请先关闭1.0并检查任务注册表") from exc
    target = Path(folder).resolve()
    for job in payload.get("jobs", []):
        if str(job.get("status", "")).startswith("done") or job.get("status") in {"error", "cancelled", "canceled", "stopped", "deleted"}:
            continue
        if not job.get("folder"):
            continue
        other = Path(job["folder"]).resolve()
        if target == other or target in other.parents or other in target.parents:
            raise ValueError("1.0在相同或重叠目录有未结束任务，请先结束该任务，再写星、撤销或归档")
