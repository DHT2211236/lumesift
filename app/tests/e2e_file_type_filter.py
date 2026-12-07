"""文件类型筛选 API 端到端冒烟测试（独立端口，不影响正在跑的主实例）。

用法：
    PYTHONPATH="$PWD" .venv/bin/python tests/e2e_file_type_filter.py

流程：造一个混合目录 → 用不同 file_types 组合跑 /api/start（mode=rate）→
从落盘的 state.json 读出实际参与处理的 primary 路径 → 校验筛选结果与打星结果。

注：RAW 用的是伪造字节（LibRaw 解不开），所以「只勾 RAW」那组 RAW 会被计入
skipped、只有 PNG 通过——这恰好也验证了筛选确实作用到了扫描阶段。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

PORT = int(os.environ.get("E2E_PORT", "5099"))
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parent.parent


def _api(path: str, payload: dict | None = None, timeout: float = 300.0):
    url = BASE + path
    if payload is None:
        req = urllib.request.Request(url)
    else:
        # 后端对 POST 有 Origin 校验（防 DNS rebinding），脚本访问需自带同源 Origin
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": BASE},
            method="POST",
        )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _make_photo(path: Path, color: tuple[int, int, int], shift: int = 0) -> None:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (320, 240), color)
    ImageDraw.Draw(img).ellipse((40 + shift, 30, 200 + shift, 190), fill=(255, 255, 255))
    img.save(path, "JPEG", quality=92)


def _make_hif(path: Path, color: tuple[int, int, int]) -> None:
    from PIL import Image
    from pillow_heif import register_heif_opener
    register_heif_opener()
    Image.new("RGB", (320, 240), color).save(path, "HEIF", quality=80)


def build_folder(tmp: Path) -> None:
    """A：JPG+RAW 双拍  B：HIF+RAW 双拍  C：纯 JPG  D：PNG（不在三档内，恒参与）"""
    from PIL import Image
    _make_photo(tmp / "A.jpg", (200, 70, 70))
    (tmp / "A.RAF").write_bytes(b"\x00" * 1024)
    _make_hif(tmp / "B.hif", (70, 130, 200))
    (tmp / "B.RAF").write_bytes(b"\x00" * 1024)
    _make_photo(tmp / "C.jpg", (90, 180, 110), shift=30)
    Image.new("RGB", (200, 150), (240, 220, 90)).save(tmp / "D.png")


def run_case(folder: str, file_types: list[str], prefer_preview: bool) -> dict:
    _api("/api/start", {
        "folder": folder,
        "dry_run": False,
        "wipe_cache": True,
        "mode": "rate",
        "engine": "fast",
        "runtime": "auto",
        "threshold_near": 10,
        "threshold_far": 6,
        "near_seconds": 300,
        "prescreen_enabled": False,
        "prescreen_strength": "standard",
        "face_aware": False,
        "llm_model": "",
        "file_types": file_types,
        "prefer_preview": prefer_preview,
    })
    for _ in range(600):
        j = _api("/api/job")
        if j.get("status") in ("done", "error", "cancelled"):
            break
        time.sleep(0.25)
    j = _api("/api/job")
    if j.get("status") != "done":
        raise RuntimeError(f"任务未成功: {j}")
    if sorted(j.get("file_types") or []) != sorted(file_types):
        raise RuntimeError(f"筛选回显不一致: {j.get('file_types')} != {file_types}")
    state = json.loads((Path(folder) / ".pic_selecter_state.json").read_text())
    primaries = sorted(Path(p).name for g in state["groups"] for p in g["images"])
    return {"primaries": primaries, "skipped": j.get("skipped_count", 0)}


def main() -> int:
    from PIL import Image
    tmp = Path(tempfile.mkdtemp(prefix="pianke_e2e_"))
    build_folder(tmp)

    env = dict(os.environ, PYTHONPATH=str(ROOT), PIC_SELECTER_RUNTIME="cpu")
    proc = subprocess.Popen(
        [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "app.py"),
         "--port", str(PORT), "--no-browser"],
        env=env, cwd=str(ROOT),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    rows: list[tuple[str, list[str], bool, list[str], str]] = []
    try:
        for _ in range(120):
            try:
                _api("/api/status", timeout=2.0)
                break
            except Exception:
                time.sleep(0.25)

        rows = [
            (["jpg", "hif", "raw"], False,
             ["A.RAF", "B.RAF", "C.jpg", "D.png"],
             "全选（RAW 优先当 primary）"),
            (["jpg", "hif"], False,
             ["A.jpg", "B.hif", "C.jpg", "D.png"],
             "只勾 JPG+HIF（RAW 完全不扫）"),
            (["raw"], False,
             ["D.png"],
             "只勾 RAW（假 RAW 解不开被 skip，只剩 PNG）"),
            (["jpg"], False,
             ["A.jpg", "C.jpg", "D.png"],
             "只勾 JPG"),
            (["jpg", "hif", "raw"], True,
             ["A.jpg", "B.hif", "C.jpg", "D.png"],
             "全选 + 只上成片（RAW 降级为伴随）"),
        ]
        ok = True
        for types, prefer, expect, desc in rows:
            for sub in ("winners", "losers", "_pic_selecter"):
                shutil.rmtree(tmp / sub, ignore_errors=True)
            got = run_case(str(tmp), types, prefer)
            good = got["primaries"] == expect
            ok = ok and good
            print(f"{'✓' if good else '✗'} {desc}")
            print(f"    期望: {expect}")
            print(f"    实际: {got['primaries']}  (skipped={got['skipped']})")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    # ---- 打星验证：上一次（prefer_preview）运行后，每个 primary 与其伴随文件都应有 5★ ----
    from pic_selecter.rater import read_rating
    pairs = [("A.jpg", "A.RAF"), ("B.hif", "B.RAF"), ("C.jpg", None), ("D.png", None)]
    for main, comp in pairs:
        r = read_rating(tmp / main)
        good = r == 5
        ok = ok and good
        print(f"{'✓' if good else '✗'} 打星 {main}: {r}★")
        if comp:
            rc = read_rating(tmp / comp)
            good = rc == 5
            ok = ok and good
            print(f"{'✓' if good else '✗'} 打星 {comp}（伴随）: {rc}★")

    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
