"""片刻 · 全功能端到端测试（独立端口，不影响 5057 主实例）。

用法：
    PYTHONPATH="$PWD" .venv/bin/python tests/e2e_all_features.py
    E2E_SKIP_HEAVY=1 ...   # 跳过 expert / tycoon（较慢）

覆盖：
  A 基础 API（peek_folder / llm_models / capabilities / 前端资源）
  B fast 引擎 + copy 模式：完整擂台决策 + undo 撤销
  C rate 打星模式：星级写入 + RAW 伴随同步 + reopen 反悔还原
  D move 移动模式：原片搬移到 winners/
  E 文件类型筛选（JPG / HIF / RAW 多选 + prefer_preview）
  F 隐藏文件 / AppleDouble 过滤
  G 只读卷自动 fallback
  H expert 引擎（含 MPS 串行化修复验证）
  I tycoon 引擎（智谱 LLM）
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PORT = int(os.environ.get("E2E_PORT", "5091"))
BASE = f"http://127.0.0.1:{PORT}"
ROOT = Path(__file__).resolve().parent.parent
SKIP_HEAVY = bool(os.environ.get("E2E_SKIP_HEAVY"))

# 本机有 HTTP 代理环境变量，访问 127.0.0.1 必须绕过
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
urllib.request.install_opener(_NO_PROXY_OPENER)

_RESULTS: list[tuple[bool, str, str]] = []


def check(ok: bool, name: str, detail: str = "") -> bool:
    _RESULTS.append((bool(ok), name, detail))
    print(f"{'✓' if ok else '✗'} {name}" + (f"  — {detail}" if detail else ""))
    return bool(ok)


def api(path: str, payload: dict | None = None, timeout: float = 120.0) -> dict:
    url = BASE + path
    if payload is None:
        req = urllib.request.Request(url)
    else:
        # 后端对 POST 做同源校验（防 DNS rebinding），脚本必须自带 Origin
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": BASE},
            method="POST",
        )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            d = json.loads(body)
            d["_http_error"] = e.code
            return d
        except Exception:
            return {"_http_error": e.code, "raw": body[:300]}
    except Exception as e:
        return {"_net_error": f"{type(e).__name__}: {e}"[:200]}


def wait_job(timeout_sec: float = 240.0) -> dict:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        j = api("/api/job")
        if j.get("_net_error"):
            time.sleep(0.5)
            continue
        if j.get("status") in ("done", "error", "cancelled"):
            return j
        time.sleep(0.4)
    return {"status": "timeout"}


def payload(folder: str, **over) -> dict:
    p = {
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
        "file_types": ["jpg", "hif", "raw"],
        "prefer_preview": False,
    }
    p.update(over)
    return p


def clean_run(tmp: Path) -> None:
    for sub in ("winners", "losers", "_pic_selecter"):
        shutil.rmtree(tmp / sub, ignore_errors=True)
    sp = tmp / ".pic_selecter_state.json"
    if sp.exists():
        sp.unlink()


# ---------------- 测试数据 ----------------

def _jpg(path: Path, color=(200, 70, 70), shift=0, size=(320, 240)):
    from PIL import Image, ImageDraw
    img = Image.new("RGB", size, color)
    ImageDraw.Draw(img).ellipse(
        (40 + shift, 30, 200 + shift, 190), fill=(255, 255, 255))
    img.save(path, "JPEG", quality=92)


def _hif(path: Path, color=(70, 130, 200)):
    from PIL import Image
    from pillow_heif import register_heif_opener
    register_heif_opener()
    Image.new("RGB", (320, 240), color).save(path, "HEIF", quality=80)


def build_dataset(tmp: Path, heavy: bool = False, fresh: bool = False) -> None:
    """标准集：3 JPG + 2 RAW（双拍）+ 1 HIF + 1 PNG + 2 个隐藏垃圾文件。
    heavy=True → 只留 IMG_001（1 JPG + 1 RAW），给 expert / tycoon 用。
    fresh=True → 先清空目录（move 模式会把原片搬走，下一节必须用干净数据）。
    """
    if fresh:
        for f in tmp.iterdir():
            try:
                if f.is_dir():
                    shutil.rmtree(f, ignore_errors=True)
                else:
                    f.unlink()
            except Exception:
                pass
    _jpg(tmp / "IMG_001.jpg", (200, 70, 70))
    (tmp / "IMG_001.RAF").write_bytes(b"\x00" * 1024)
    if heavy:
        return
    _jpg(tmp / "IMG_002.jpg", (205, 75, 75), shift=5)
    _jpg(tmp / "IMG_003.jpg", (60, 90, 180), shift=20)
    (tmp / "IMG_003.RAF").write_bytes(b"\x00" * 1024)
    _hif(tmp / "C.hif", (70, 130, 200))
    from PIL import Image
    Image.new("RGB", (200, 150), (240, 220, 90)).save(tmp / "D.png")
    (tmp / "._IMG_001.jpg").write_bytes(b"\x00" * 64)
    (tmp / ".DS_Store").write_bytes(b"\x00" * 32)


def state_of(folder: Path) -> dict:
    return json.loads((folder / ".pic_selecter_state.json").read_text())


def primaries(tmp: Path) -> list[str]:
    st = state_of(tmp)
    return sorted({Path(p).name for g in st["groups"] for p in g["images"]})


def drain_groups(max_steps: int = 80) -> None:
    """把剩下的组都决策掉（统一选 left 为 loser）。"""
    for _ in range(max_steps):
        g = api("/api/group")
        if g.get("done") or g.get("error"):
            return
        side = "left" if g.get("left") else "neither"
        r = api("/api/choose", {"loser": side})
        if r.get("error"):
            return


# ---------------- 各 Section ----------------

def section_a(tmp: Path) -> None:
    print("\n—— A 基础 API ——")
    r = api("/api/peek_folder", {"folder": str(tmp)})
    if r.get("error") or r.get("_http_error"):
        check(False, "A1 peek_folder", str(r)[:150])
    else:
        # 7 个非隐藏文件：IMG_001.jpg IMG_002.jpg IMG_003.jpg C.hif D.png IMG_001.RAF IMG_003.RAF
        check(r.get("count") == 7, "A1 peek_folder 过滤隐藏文件",
              f"count={r.get('count')}（期望 7）")
        tc = r.get("type_count") or {}
        check(tc.get("jpg") == 3 and tc.get("hif") == 1 and tc.get("raw") == 2,
              "A2 格式分布统计", f"type_count={tc}")
        check(r.get("primary_estimate") == 5, "A3 预估主图数",
              f"primary_estimate={r.get('primary_estimate')}（期望 5 组）")

    cap = api("/api/capabilities")
    check(not cap.get("_http_error") and isinstance(cap, dict),
          "A4 /api/capabilities", str(cap)[:100])

    m = api("/api/llm_models", timeout=120)
    ids = [x.get("id") for x in (m.get("models") or [])]
    vision = [i for i in ids if i and "v" in i.lower() and "vision" not in i.lower()]
    check(len(ids) > 0, "A5 /api/llm_models 返回模型",
          f"{len(ids)} 个；视觉候选 {vision[:4]}")


def section_b(tmp: Path) -> None:
    """用 3 张完全相同的图造出一个多图组，才能测到「组内撤销」。
    决策完一组后后端会自动前进到下一组，那时 undo 返回 undone=false 是设计行为
    （跨组反悔走 /api/reopen_group）。"""
    print("\n—— B fast 引擎 + copy 模式 ——")
    api("/api/reset_session", {})
    # 清空并造 3 张完全相同的图 → 必然合成一个 3 图组
    for f in list(tmp.iterdir()):
        try:
            shutil.rmtree(f) if f.is_dir() else f.unlink()
        except Exception:
            pass
    for i in (1, 2, 3):
        _jpg(tmp / f"T{i}.jpg", (200, 70, 70))
    r = api("/api/start", payload(str(tmp), mode="copy"))
    check(not r.get("error"), "B0 start 成功", str(r.get("error"))[:100])
    j = wait_job()
    check(j.get("status") == "done", "B1 任务跑完",
          f"status={j.get('status')} err={j.get('error')}")

    st = api("/api/status")
    check(st.get("ready") is True, "B2 session 建立",
          f"{st.get('total_groups')} 组 / {st.get('image_count')} 张")

    g = api("/api/group")
    grp = g.get("group") or {}
    if check(not g.get("done"), "B3 拿到待决策组",
             f"{grp.get('total_images')} 张 / need_decision={grp.get('remaining_in_group')}"):
        u0 = api("/api/undo", {})
        check(u0.get("undone") is False, "B4 无历史时 undo 返回 undone=false",
              str(u0)[:110])
        after = api("/api/choose", {"loser": "left"})
        a_grp = after.get("group") or {}
        check(not after.get("error"), "B5 choose 决策成功",
              f"之后剩余={a_grp.get('remaining_in_group')}")
        # 组内还有图 → undo 应当成功
        u1 = api("/api/undo", {})
        check(u1.get("undone") is True, "B6 组内 undo 撤销成功", str(u1)[:110])

    drain_groups()
    wdir = tmp / "winners"
    check(wdir.is_dir() and len(list(wdir.glob("*"))) > 0,
          "B7 生成 winners/ 副本",
          f"{len(list(wdir.glob('*'))) if wdir.is_dir() else 0} 个文件")
    check((tmp / "T1.jpg").exists() and (tmp / "T2.jpg").exists(),
          "B8 copy 模式原片保留")
    jb = api("/api/job")
    wd_ok = jb.get("work_dir") and \
        Path(jb["work_dir"]).resolve() == tmp.resolve()
    check(bool(wd_ok), "B9 可写目录 work_dir=原目录", str(jb.get("work_dir")))


def section_c(tmp: Path) -> None:
    print("\n—— C rate 打星 + 伴随同步 + reopen ——")
    from pic_selecter.rater import read_rating

    api("/api/reset_session", {})
    build_dataset(tmp, fresh=True)
    api("/api/start", payload(str(tmp), mode="rate", prefer_preview=True))
    j = wait_job()
    check(j.get("status") == "done", "C1 打星任务跑完", str(j.get("error"))[:100])

    g0 = api("/api/group")
    gid = g0.get("id")
    drain_groups()

    winners = [tmp / "IMG_001.jpg", tmp / "IMG_002.jpg", tmp / "IMG_003.jpg"]
    got = {p.name: read_rating(p) for p in winners}
    check(all(v == 5 for v in got.values()), "C2 胜者写入 5★", str(got))
    raf = read_rating(tmp / "IMG_001.RAF")
    check(raf == 5, "C3 RAW 伴随同步 5★", f"IMG_001.RAF={raf}★")
    check((tmp / "IMG_001.jpg").exists(), "C4 打星模式不移动原文件")
    check(not (tmp / "winners").exists(), "C5 打星模式不创建 winners/")

    if gid:
        r = api("/api/reopen_group", {"group_id": gid})
        check(not r.get("error"), "C6 reopen 反悔执行成功", str(r.get("error"))[:100])
        after = read_rating(tmp / "IMG_001.jpg")
        check(after is None, "C7 反悔后星级清空", f"IMG_001.jpg={after}")


def section_d(tmp: Path) -> None:
    print("\n—— D move 移动模式 ——")
    api("/api/reset_session", {})
    build_dataset(tmp, fresh=True)
    api("/api/start", payload(str(tmp), mode="move"))
    j = wait_job()
    check(j.get("status") == "done", "D1 move 任务跑完", str(j.get("error"))[:100])
    drain_groups()
    check(not (tmp / "IMG_001.jpg").exists(), "D2 原片离开根目录")
    wdir = tmp / "winners"
    jpgs = sorted(p.name for p in wdir.glob("*.jpg")) if wdir.is_dir() else []
    check(len(jpgs) > 0, "D3 winners/ 里有原片本体", str(jpgs))


def section_e(tmp: Path) -> None:
    print("\n—— E 文件类型筛选 ——")
    cases = [
        (["jpg", "hif", "raw"], False, "E1 全选 → RAW 优先当 primary", True),
        (["jpg", "hif"], False, "E2 只勾 JPG+HIF → RAW 不扫", False),
        (["jpg"], False, "E3 只勾 JPG", False),
        (["jpg", "hif", "raw"], True, "E4 全选 + 只上成片 → JPG/HIF 当 primary", False),
    ]
    for types, prefer, desc, expect_raw in cases:
        api("/api/reset_session", {})
        build_dataset(tmp, fresh=True)
        api("/api/start", payload(str(tmp), mode="rate",
                                  file_types=types, prefer_preview=prefer))
        j = wait_job()
        if j.get("status") != "done":
            check(False, desc, f"任务失败: {j.get('error')}")
            continue
        names = primaries(tmp)
        raw_in = [n for n in names if n.upper().endswith(".RAF")]
        has_raw = len(raw_in) > 0
        check(has_raw == expect_raw, desc, f"primary={names}")


def section_f() -> None:
    print("\n—— F 隐藏文件过滤 ——")
    tmp = Path(tempfile.mkdtemp(prefix="pianke_hidden_"))
    try:
        _jpg(tmp / "X.jpg")
        (tmp / "._X.jpg").write_bytes(b"\x00" * 64)
        (tmp / ".DS_Store").write_bytes(b"\x00" * 32)
        (tmp / ".hidden_dir").mkdir(exist_ok=True)
        _jpg(tmp / ".hidden_dir" / "Y.jpg")
        from pic_selecter import grouper
        pairs = grouper.scan_folder(str(tmp))
        names = sorted(Path(p).name for p, _ in pairs)
        check(names == ["X.jpg"], "F1 scan_folder 跳过隐藏文件", f"得到 {names}")
        r = api("/api/peek_folder", {"folder": str(tmp)})
        check(r.get("count") == 1, "F2 peek_folder 统计一致",
              f"count={r.get('count')}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def section_g() -> None:
    print("\n—— G 只读卷 fallback ——")
    from PIL import Image
    tmp = Path(tempfile.mkdtemp(prefix="pianke_ro_"))
    try:
        Image.new("RGB", (200, 150), (120, 90, 200)).save(tmp / "Z.jpg")
        Image.new("RGB", (200, 150), (90, 160, 110)).save(tmp / "Z2.jpg")
        os.chmod(tmp, stat.S_IRUSR | stat.S_IXUSR)

        api("/api/reset_session", {})
        r = api("/api/start", payload(str(tmp), mode="rate"))
        check(bool(r.get("need_write")), "G1 rate 在只读卷被前置拦截",
              str(r.get("error"))[:60])

        api("/api/reset_session", {})
        r2 = api("/api/start", payload(str(tmp), mode="copy"))
        check(not r2.get("error"), "G2 copy 在只读卷可启动", str(r2.get("error"))[:60])
        if not r2.get("error"):
            j = wait_job()
            check(j.get("status") == "done", "G3 copy 任务在只读卷跑完",
                  f"{j.get('status')} err={j.get('error')}")
            wd = j.get("work_dir") or api("/api/job").get("work_dir")
            check(bool(wd) and wd != str(tmp) and wd.startswith(str(Path.home())),
                  "G4 自动回退到本地 work_dir", str(wd))
            check(bool(wd) and Path(wd, ".pic_selecter_state.json").exists(),
                  "G5 状态写入本地 work_dir")
            check(j.get("original_writable") is False, "G6 original_writable=False")
    finally:
        os.chmod(tmp, stat.S_IRWXU)
        for f in tmp.rglob("*"):
            try:
                os.chmod(f, stat.S_IRWXU)
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)


def section_h(tmp: Path) -> None:
    print("\n—— H expert 引擎 ——")
    api("/api/reset_session", {})
    build_dataset(tmp, heavy=True, fresh=True)
    api("/api/start", payload(str(tmp), mode="rate", engine="expert",
                              prefer_preview=True))
    j = wait_job(400)
    if j.get("status") != "done":
        check(False, "H1 expert 任务跑完", f"{j.get('status')} {j.get('error')}")
        return
    check(True, "H1 expert 跑完（无 MPS 段错误）", f"skipped={j.get('skipped_count')}")
    st = api("/api/status")
    check(st.get("ready") is True, "H2 expert 产出 session",
          f"{st.get('total_groups')} 组 / {st.get('image_count')} 张")


def section_i(tmp: Path) -> None:
    print("\n—— I tycoon 引擎 ——")
    m = api("/api/llm_models", timeout=120)
    ids = [x.get("id") for x in (m.get("models") or [])]
    model = ("glm-4.6v-flash" if "glm-4.6v-flash" in ids
             else "glm-4.6v" if "glm-4.6v" in ids
             else (ids[0] if ids else None))
    if not model:
        check(False, "I0 无可用视觉模型")
        return
    api("/api/reset_session", {})
    build_dataset(tmp, heavy=True, fresh=True)
    api("/api/start", payload(str(tmp), mode="rate", engine="tycoon",
                              llm_model=model, prefer_preview=True))
    j = wait_job(400)
    if j.get("status") != "done":
        check(False, "I1 tycoon 任务跑完", str(j.get("error"))[:160])
        return
    check(True, "I1 tycoon 跑完", f"模型={model} skipped={j.get('skipped_count')}")
    st = api("/api/status")
    check(st.get("ready") is True, "I2 tycoon 产出 session",
          f"{st.get('total_groups')} 组 / {st.get('image_count')} 张")


def section_k(tmp: Path) -> None:
    """智能初筛流程：初筛淘汰列表 → 反悔恢复 → 确认进入分组。"""
    print("\n—— K 智能初筛 ——")
    api("/api/reset_session", {})
    build_dataset(tmp, fresh=True)
    r = api("/api/start", payload(str(tmp), mode="copy",
                                  prescreen_enabled=True,
                                  prescreen_strength="advanced"))
    check(not r.get("error"), "K0 start 成功", str(r.get("error"))[:100])
    j = wait_job()
    check(j.get("status") == "done", "K1 带初筛的任务跑完",
          f"{j.get('status')} err={j.get('error')}")

    ar = api("/api/auto_rejected")
    items = ar.get("items") if isinstance(ar, dict) else None
    check(isinstance(items, list), "K2 /api/auto_rejected 返回 items 数组",
          f"{len(items) if isinstance(items, list) else items} 项")

    if items:
        p = items[0].get("original_path") or items[0].get("path")
        rr = api("/api/restore_rejected",
                 {"group_id": "__prescreen__", "path": p})
        check(rr.get("restored") is True, "K3 restore_rejected 反悔恢复成功",
              str(rr)[:110])
        ar2 = api("/api/auto_rejected")
        cnt = sum(1 for i in ar2.get("items", [])
                  if not i.get("restored"))
        check(cnt < len(items), "K4 恢复后待确认数减少",
              f"{len(items)} → {cnt}")
    else:
        check(True, "K3/K4 本批无初筛淘汰项（跳过恢复校验）")

    cf = api("/api/confirm_prescreen", {})
    check(cf.get("ok") is True, "K5 confirm_prescreen 确认成功", str(cf)[:110])
    # 若 SESSION.groups 为空，后端走异步分组：轮询等它完成后再校验置位
    reviewed = False
    for _ in range(120):
        st = api("/api/status")
        if st.get("prescreen_reviewed"):
            reviewed = True
            break
        time.sleep(0.5)
    check(reviewed, "K6 prescreen_reviewed 已置位",
          "(异步分组已等待)")


def section_l(tmp: Path) -> None:
    """其余只读 / 幂等 API 冒烟。"""
    print("\n—— L 其它 API ——")
    jpg = next(tmp.glob("*.jpg"), None)
    if jpg:
        url = f"{BASE}/api/image?path={urllib.parse.quote(str(jpg))}&w=320"
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                ct = r.headers.get("Content-Type", "")
                data = r.read()
            check(len(data) > 1000 and "image" in ct,
                  "L1 /api/image 返回缩略图", f"{len(data)} 字节 {ct}")
        except Exception as e:
            check(False, "L1 /api/image", str(e)[:120])

        url2 = f"{BASE}/api/image_original?path={urllib.parse.quote(str(jpg))}"
        try:
            with urllib.request.urlopen(url2, timeout=60) as r:
                data2 = r.read()
            check(len(data2) > 1000, "L2 /api/image_original 返回原图",
                  f"{len(data2)} 字节")
        except Exception as e:
            check(False, "L2 /api/image_original", str(e)[:120])
    else:
        check(False, "L1/L2 找不到测试用 jpg")

    sk = api("/api/skipped")
    check(isinstance(sk.get("skipped"), list), "L3 /api/skipped 返回数组")

    jl = api("/api/job_log")
    check(isinstance(jl.get("logs"), list) or jl.get("_http_error") == 400,
          "L4 /api/job_log 正常响应", str(jl)[:110])

    pg = api("/api/preview_groups")
    check(isinstance(pg.get("groups"), list), "L5 /api/preview_groups 返回数组")

    cj = api("/api/cancel_job", {})
    check(not cj.get("error"), "L6 /api/cancel_job 幂等返回 ok", str(cj)[:110])

    # 注意：/api/browse_folder 会调起系统原生文件夹对话框（osascript 阻塞 120s），
    # 自动化环境里不调用。改为验证 /api/image 对无效路径的兜底：占位图而非 500。
    try:
        bad = (f"{BASE}/api/image?path="
               f"{urllib.parse.quote(str(tmp / 'no_such_file.jpg'))}&w=320")
        with urllib.request.urlopen(bad, timeout=30) as r:
            data3 = r.read()
            ct3 = r.headers.get("Content-Type", "")
        check(len(data3) > 0 and "svg" in ct3.lower(),
              "L7 /api/image 无效路径兜底为占位图", f"{len(data3)} 字节 {ct3}")
    except Exception as e:
        check(False, "L7 /api/image 无效路径兜底", str(e)[:120])


def section_j() -> None:
    print("\n—— J 前端资源完整性 ——")
    html = urllib.request.urlopen(BASE + "/", timeout=10).read().decode()
    js = urllib.request.urlopen(BASE + "/static/app.js", timeout=10).read().decode()
    css = urllib.request.urlopen(BASE + "/static/style.css", timeout=10).read().decode()

    need_html = [
        'value="rate" checked',
        'id="opt-prefer-preview" checked',
        'id="ft-jpg"', 'id="ft-hif"', 'id="ft-raw"',
        'id="proc-current-preview"',
        'id="snap-types"',
    ]
    miss = [n for n in need_html if n not in html]
    check(not miss, "J1 index.html 关键元素", f"缺失 {miss}" if miss else "全部命中")

    need_js = ["collectFileTypes", "syncFileTypeUI", "file_types, prefer_preview",
               "pic_selecter.prefer_preview.v2"]
    miss = [n for n in need_js if n not in js]
    check(not miss, "J2 app.js 新逻辑", f"缺失 {miss}" if miss else "全部命中")

    need_css = [".type-grid", ".check-sub", ".proc-current-preview",
                "max-height: 56vh"]
    miss = [n for n in need_css if n not in css]
    check(not miss, "J3 style.css 新样式", f"缺失 {miss}" if miss else "全部命中")

    import re
    o, c = len(re.findall(r"<div\b", html)), len(re.findall(r"</div>", html))
    check(o == c, "J4 div 标签配对", f"{o}/{c}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="pianke_all_"))
    tmp_heavy = Path(tempfile.mkdtemp(prefix="pianke_heavy_"))
    build_dataset(tmp)
    build_dataset(tmp_heavy, heavy=True)

    env = dict(os.environ, PYTHONPATH=str(ROOT))
    benv = ROOT / "backend.env"
    if benv.exists():
        for line in benv.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))

    proc = subprocess.Popen(
        [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "app.py"),
         "--port", str(PORT), "--no-browser"],
        env=env, cwd=str(ROOT),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        up = False
        for _ in range(160):
            r = api("/api/status", timeout=2.0)
            if not r.get("_net_error"):
                up = True
                break
            time.sleep(0.25)
        if not up:
            print("✗ 后端未能启动")
            return 1
        check(True, "S0 后端启动成功（独立端口）", BASE)

        section_a(tmp)
        section_b(tmp)
        section_c(tmp)
        section_d(tmp)
        section_e(tmp)
        section_f()
        section_g()
        section_k(tmp)
        section_l(tmp)
        if not SKIP_HEAVY:
            section_h(tmp_heavy)
            section_i(tmp_heavy)
        section_j()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmp_heavy, ignore_errors=True)

    passed = sum(1 for ok, _, _ in _RESULTS if ok)
    total = len(_RESULTS)
    print("\n" + "=" * 62)
    print(f"结果：{passed}/{total} 通过")
    failed = [(n, d) for ok, n, d in _RESULTS if not ok]
    if failed:
        print("\n失败项：")
        for n, d in failed:
            print(f"  ✗ {n}" + (f"  — {d}" if d else ""))
    print("=" * 62)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
