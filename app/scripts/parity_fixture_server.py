"""隔离夹具服务：真实后端路由 + 真实前端，只把合成任务放进内存和临时数据目录。

用途：让 lumesift-parity-kit 的 parity_check / ui_inventory 能进入真实应用的各个状态。
- 所有照片都是程序生成的合成 JPEG，写在临时目录，不碰任何原片库。
- 数据目录使用 SHIGUANG_DATA_DIR 指向的临时目录；不读写任务注册表。
- 不改应用代码、不拦截请求；任务状态用应用自己的 JobState / SessionState / GroupState 构造，
  与 tests/ 里的做法一致。

运行：
    python scripts/parity_fixture_server.py --root /tmp/lumesift-fixture --port 5080
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _parse():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="/tmp/lumesift-fixture")
    ap.add_argument("--port", type=int, default=5080)
    ap.add_argument("--keep", action="store_true", help="保留上一次生成的数据目录")
    return ap.parse_args()


ARGS = _parse()
# CP12：入口统一规范化（展开 ~、消除 ..、转为绝对路径）。含 '..' 的根目录会让任务目录与应用 archive_paths
# 记录的已解析路径不一致，归档复制报归属不匹配。只规范化夹具自己的根目录，不改正式路径的归属检查。
FIX = Path(ARGS.root).expanduser().resolve()
if not ARGS.keep and FIX.exists():
    shutil.rmtree(FIX)
(FIX / "data").mkdir(parents=True, exist_ok=True)
(FIX / "photos").mkdir(parents=True, exist_ok=True)
(FIX / "archive").mkdir(parents=True, exist_ok=True)
os.environ["SHIGUANG_DATA_DIR"] = str(FIX / "data")
os.environ["PIC_SELECTER_NO_REGISTRY"] = "1"
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw  # noqa: E402

import app as server  # noqa: E402
from pic_selecter import selection  # noqa: E402
from pic_selecter import scoring_ordinal as ordinal  # noqa: E402
from pic_selecter.quality import REASON_LABELS  # noqa: E402  初筛／技术检查原因用引擎真实文案
import contextlib  # noqa: E402


@contextlib.contextmanager
def bound_job(job_id):
    """CP11：夹具生成时按应用约定把真正的 JobState 绑到当前线程，结束后恢复原绑定。
    （此前传字符串且不恢复，同线程随后的测试客户端 /api/status 在 _task_dir 访问 .folder 时 500。）"""
    previous = getattr(server._THREAD_JOB, "job", None)
    server._bind_thread_job(server.JOBS[job_id])
    try:
        yield
    finally:
        server._bind_thread_job(previous)

NOW = time.time()
_COUNTER = [6300]


def photo(folder: Path, hue: int, *, name: str | None = None, size=(900, 600)) -> str:
    """合成一张 JPEG：渐变底 + 几何块，同组照片色调相近。"""
    folder.mkdir(parents=True, exist_ok=True)
    _COUNTER[0] += 1
    name = name or f"_DSF{_COUNTER[0]}.JPG"
    p = folder / name
    w, h = size
    im = Image.new("RGB", size)
    d = ImageDraw.Draw(im)
    for y in range(h):
        t = y / h
        d.line([(0, y), (w, y)], fill=(int(40 + 120 * t + hue) % 256, int(70 + hue * 0.6) % 256, int(150 - 80 * t + hue * 0.3) % 256))
    d.ellipse([w * 0.3, h * 0.25, w * 0.62, h * 0.75], fill=((hue * 3) % 256, 200, 120))
    im.save(p, quality=82)
    return str(p)


def score(prediction: int, reason: str = "主体清晰，光线自然。", mapping: str = "345") -> dict:
    return dict(evaluation_id=f"fx-{prediction}-{_COUNTER[0]}", score_status="scored", review_required=False,
                total_score=None, scoring_protocol=ordinal.PROTOCOL, experiment_id="baseline",
                ordinal_result=dict(reason=reason, prediction=prediction, confidence=.8),
                star_mapping=mapping, stars=prediction + (3 if mapping == "345" else 1))


def add_job(job_id, folder, *, created, **kw):
    job = server.JobState(folder=str(folder), dry_run=False, job_id=job_id, created_at=created,
                          started_at=created, **kw)
    server.JOBS[job_id] = job
    return job


def review_task(name: str, created: float, *, accepted: bool = False,
                sizes=((10, 3), (60, 2), (110, 4), (170, 2)), solos: int = 3):
    """深度评级结果：4 组（含首选/次选）+ 3 张独照，均未接受。"""
    folder = FIX / "photos" / name
    groups, items, manifest = [], [], []
    for gi, (hue, size) in enumerate(sizes):
        imgs = [photo(folder, hue + k * 4) for k in range(size)]
        first, second = imgs[0], imgs[1]
        g = server.GroupState(images=imgs, ai_picked=True, recommendation_status="recommended",
                              ai_suggested_winner=first, ai_suggested_runner_up=second,
                              ai_scores={first: score(2), second: score(1)})
        groups.append(g)
    for k in range(solos):
        p = photo(folder, 220 + k * 9)
        groups.append(server.GroupState(images=[p], ai_picked=True, recommendation_status="single",
                                        ai_scores={p: score(k % 3)}))
    for g in groups:
        for p in g.images:
            items.append(dict(path=p, name=Path(p).name))
            manifest.append(server._input_record(p, []))
    job = add_job(name, folder, created=created, engine="tycoon", mode="rate", status="done(ai-review)",
                  input_manifest=manifest, total=len(manifest), done=len(manifest), finished_at=created + 60)
    state = server.SessionState(folder=str(folder), job_id=name, dry_run=False, engine="tycoon", mode="rate",
                                tycoon_ai=True, prescreen_reviewed=True, groups=groups,
                                pipeline_version=selection.VERSION,
                                selection_config={"archive_layout": "levels_0123", "star_mapping": "345"},
                                photo_items=items)
    server.SESSIONS[name] = state
    server.save_state(state)
    return job


def scoring_event(job, detail):
    """与 app.py 中 _ai_detail_event 相同的事件结构（scoring 阶段）。"""
    job.event_seq += 1
    server._remember_scoring_result(job, detail, seq=job.event_seq)
    job.recent_events.append({"seq": job.event_seq, "kind": "ai", "ai_stage": "scoring", "engine": "tycoon",
                              "name": detail.get("name", ""), "path": detail["path"], "ok": True, "reject": False,
                              "ai": detail, "signals": [], "group_paths": [], "batch_paths": [], "groups": [],
                              "verdict": ""})


def legacy_written_first_of(state, group_index: int):
    """组 group_index 的首选已在旧版本里写过星：用应用自己的接受和写星流程真实写入合成 JPEG，
    再去掉这两条记录的 operation_id —— 旧版本的记录没有操作编号，因此不提供撤销（历史数据兼容）。"""
    from pic_selecter import rating_decisions_v2 as ratings
    with bound_job(state.job_id):
        _legacy_written_first_of(state, group_index, ratings)


def _legacy_written_first_of(state, group_index, ratings):
    group = state.groups[group_index]
    first = group.ai_suggested_winner
    ratings.accept(state, "preserve_manual", [], only_ids={ratings.photo_id(first)})
    decision = group.rating_decisions[first]
    result = ratings.write(state, server.save_state, {ratings.photo_id(first): decision["version"]})
    if result.get("failed") or result.get("blocked") or group.rating_writes.get(first, {}).get("status") != "written":
        raise RuntimeError(f"夹具写星失败：{result}")
    decision.pop("operation_id", None)
    decision.pop("operation_at", None)
    group.rating_writes[first].pop("operation_id", None)
    server.save_state(state)


def accept_rest(state):
    """其余照片已在旧版本里接受：用应用自己的 accept，不带操作编号（旧记录没有可撤销的操作范围）。
    对应预览 drawer 状态：已接受、没有可撤销的最近操作、没有上次操作记录。"""
    from pic_selecter import rating_decisions_v2 as ratings
    with bound_job(state.job_id):
        result = ratings.accept(state, "preserve_manual", [])
    server.save_state(state)
    return result


def running_project(name: str, created: float, key: str = "sea"):
    """分成 3 个部分的深度任务：第一部分已完成待确认，第二部分正在评级，第三部分排队。"""
    folder = FIX / "photos" / name
    jobs = []
    for part in range(3):
        sub = folder / f"part{part + 1}"
        # CP11：PARITY_ALIGN=1 时，正在评级的第 2 部分与预览 processing 同规模（100 张，已评 64 张，31 组，明细 24 条）
        align_big = os.environ.get("PARITY_ALIGN") == "1" and part == 1
        # CP12：PARITY_ALIGN_WALL_N 指定该部分照片数（默认 100；数千张时用小尺寸合成图以加快生成）
        wall_n = int(os.environ.get("PARITY_ALIGN_WALL_N", "100")) if align_big else 8
        paths = [photo(sub, (30 * part + k * 3) % 300, **({"size": (120, 80)} if wall_n > 100 else {})) for k in range(wall_n)]
        cur = int(wall_n * 0.64) if align_big else 3
        manifest = [server._input_record(p, []) for p in paths]
        jid = f"{key}-p{part + 1}"  # 真实任务 id 为 ASCII（X-Task-ID 请求头）
        common = dict(engine="tycoon", mode="rate", project_id=key, part_index=part + 1, part_count=3,
                      part_size=100, input_manifest=manifest, total=len(paths), scan_done=len(paths),
                      scan_total=len(paths))
        if part == 0:
            # 已完成的部分：旧格式（无 levels_0123）的已应用会话，由 _sync_session_phase 推导为 complete。
            job = add_job(jid, folder, created=created + part, status="done", done=len(paths),
                          finished_at=created + 30, **common)
            groups = [server.GroupState(images=paths[:3], winner=paths[0], losers=paths[1:3], finished=True,
                                        applied=True, review_status="confirmed", decision_source="manual_confirm")]
            groups += [server.GroupState(images=[p], winner=p, finished=True, applied=True, review_status="confirmed",
                                         decision_source="auto_solo") for p in paths[3:]]
            state = server.SessionState(folder=str(folder), job_id=jid, dry_run=False, engine="tycoon", mode="rate",
                                        tycoon_ai=True, ai_reviewed=True, prescreen_reviewed=True, groups=groups,
                                        photo_items=[dict(path=p, name=Path(p).name) for p in paths])
            server.SESSIONS[jid] = state
            server.save_state(state)
        elif part == 1:
            job = add_job(jid, folder, created=created + part, status="grouping", done=cur, worker_active=True,
                          ai_stage="scoring", ai_done=cur, ai_total=len(paths), ai_stage_started=NOW - 90, **common)
            job.photo_items = [dict(path=p, name=Path(p).name, thumb_ready=True) for p in paths]
            # 分组发现顺序不固定：后面的组先被发现，编号为 1；前面的组编号为 2。
            groups = [paths[3:5], paths[:3], paths[6:8]]
            if align_big:
                groups = [paths[i:i + (3 if k % 2 else 2)] for k, i in enumerate(range(0, 80, 3))][:31]
                server._remember_grouping_display(job, "grouping", len(paths), len(paths), "分组完成",
                                                  {"groups": groups, "local_phase": "grouped"})
                for k in range(24):
                    scoring_event(job, dict(score(k % 3), path=paths[cur - 24 + k], name=Path(paths[cur - 24 + k]).name))
                scoring_event(job, {"path": paths[cur], "name": Path(paths[cur]).name, "score_status": "analyzing"})
                jobs.append(job)
                continue
            two_details = os.environ.get("PARITY_P05_TWO_DETAILS") == "1"
            if two_details:
                groups.pop()
            server._remember_grouping_display(job, "grouping", 8, 8, "分组完成",
                                              {"groups": groups, "local_phase": "grouped"})
            for p, pred in ((paths[0], 2), (paths[3], 1), (paths[5], 0)):
                scoring_event(job, dict(score(pred), path=p, name=Path(p).name))
            scoring_event(job, {"path": paths[6], "name": Path(paths[6]).name, "score_status": "analyzing"})
            if two_details:
                scoring_event(job, dict(score(1), path=paths[7], name=Path(paths[7]).name))
        else:
            job = add_job(jid, folder, created=created + part, status="queued", part_hold=False, **common)
        jobs.append(job)
    return jobs


def onboarding_done():
    """真实用户已经看过各阶段教程；教程状态自身另有 tour 视图验证。"""
    from pic_selecter.ui_preferences import ONBOARDING_PHASES
    cfg = FIX / "data" / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "ui_preferences.json").write_text(json.dumps(
        {"onboarding": {"seen": sorted(ONBOARDING_PHASES), "dismissed": False},
         # 用户上次选的是深度模式（首页模式会被记住，见 static/preferences.js）
         "controls": {"engine:fast": False, "engine:expert": False, "engine:tycoon": True},
         "updated_at": int(NOW * 1000)}, ensure_ascii=False), encoding="utf-8")


def basic_task(name: str, created: float, *, decided: int = 0, job_id: str | None = None, rejected: int = 0):
    """基础模式任务：4 个多图组 + 2 张独照；前 decided 个多图组已决出并已复制。"""
    folder = FIX / "photos" / name
    groups, items, manifest = [], [], []
    for gi, (hue, size) in enumerate([(20, 3), (80, 2), (140, 4), (200, 3)]):
        imgs = [photo(folder, hue + k * 5) for k in range(size)]
        g = server.GroupState(images=imgs)
        server.reset_group_for_manual(g)  # 应用自己的擂台初始态：左右两张 + 待比较队列
        if gi < decided:
            g.winner, g.losers, g.left, g.right, g.pending = imgs[0], imgs[1:], None, None, []
            g.finished = g.applied = True
            g.review_status, g.decision_source = "confirmed", "manual_arena"
        groups.append(g)
    for k in range(2):
        g = server.GroupState(images=[photo(folder, 240 + k * 7)])
        server.reset_group_for_manual(g)
        if decided:
            g.applied = True
        groups.append(g)
    for g in groups:
        for p in g.images:
            items.append(dict(path=p, name=Path(p).name))
            manifest.append(server._input_record(p, []))
    for k in range(rejected):  # 本地技术检查自动淘汰的照片（完成页可「找回」）
        p = photo(folder, 300 + k * 11)
        groups[k % len(groups)].images.append(p)
        groups[k % len(groups)].auto_rejected.append(p)
        # 原因取本地分析引擎的真实文案（quality.REASON_LABELS），不用预览示例词。
        groups[k % len(groups)].auto_reject_reasons[p] = REASON_LABELS[("very_blurry", "overexposed", "eyes_closed")[k % 3]]
        items.append(dict(path=p, name=Path(p).name))
        manifest.append(server._input_record(p, []))
    archive = FIX / "archive" / name
    archive.mkdir(parents=True, exist_ok=True)
    job_id = job_id or name
    add_job(job_id, folder, created=created, engine="fast", mode="copy", status="done",
            input_manifest=manifest, total=len(manifest), done=len(manifest), finished_at=created + 40,
            archive_root=str(archive))
    state = server.SessionState(folder=str(folder), job_id=job_id, dry_run=False, engine="fast", mode="copy",
                                prescreen_reviewed=True, groups=groups, photo_items=items,
                                current_group=decided, archive_root=str(archive))
    server.SESSIONS[job_id] = state
    server.save_state(state)


def provider():
    """一个已保存的供应商（不联网；地址为保留的 .invalid 域名，密钥为假值）。"""
    from pic_selecter import provider_pool
    provider_pool.save({"name": "夹具供应商"}, config={"provider": "openai_compatible",
        "base_url": "https://fixture.invalid/v1", "api_key": "sk-fixture-not-a-real-key", "model": "fixture-vision-1"},
        models=[{"id": "fixture-vision-1", "vision": "supported"}])


def build():
    # PARITY_FIXTURE_FRESH_USER=1：全新用户，不标记已看过教程（首次自动入门，G14「跳过入门」）；parity／ui_inventory 不设置
    if os.environ.get("PARITY_FIXTURE_FRESH_USER") != "1":
        onboarding_done()
    provider()
    t = NOW - 3600 * 5
    for name, at in (("pending", t), ("stage4-unaccepted", t + 60), ("drawer-inventory", t + 120)):
        review_task(name, at)
        legacy_written_first_of(server.SESSIONS[name], 2)
    accept_rest(server.SESSIONS["drawer-inventory"])
    basic_task("arena-inventory", t + 300)
    basic_task("done-inventory", t + 310, decided=2, job_id="city", rejected=3)
    for n in range(8):
        review_task(f"toast-{n:02d}", t + 180 + n)
        legacy_written_first_of(server.SESSIONS[f"toast-{n:02d}"], 2)
    running_project("海边漫步", NOW - 600)
    first = server.JOBS["sea-p2"]
    server.ACTIVE_JOB, server.JOB = first.job_id, first


# ---------------------------------------------------------------------------
# 隔离验收补充状态（仅当 PARITY_FIXTURE_EXTRAS=1；parity / ui_inventory 不加载，以免改变 14 个视图）。
# 全部是合成照片和临时目录；用应用自己的数据结构与函数构造，不改应用代码。
def _job_for(state_job_id):
    return server.JOBS[state_job_id]


def extras(t):
    import threading, uuid
    from pic_selecter import rating_decisions_v2 as ratings
    made = []
    # 1) 已中止、有断点的深度任务：任务页「继续任务」弹窗（T35–T38）、「删除任务记录」（T15）
    job = review_task("acc-stopped", t + 400)
    job.status, job.autosave_at, job.autosave_status = "interrupted", NOW - 300, "已保存"
    job.finished_at = NOW - 300
    made.append("acc-stopped")
    # 2) API 密钥无效而暂停的评级任务：处理中「恢复…」与恢复评级弹窗（P18–P23）
    job = review_task("acc-api", t + 410)
    job.status, job.api_popup, job.api_error, job.error_kind = "paused", True, True, "api_authentication"
    job.error, job.ai_stage, job.ai_done, job.ai_total, job.worker_active = "API 返回 401：密钥无效", "scoring", 3, 12, False
    made.append("acc-api")
    # 3) 评级途中被中止的处理中任务：「继续任务」（P11）
    folder = FIX / "photos" / "acc-proc-stopped"
    paths = [photo(folder, 400 + k * 6) for k in range(6)]
    job = add_job("acc-proc-stopped", folder, created=t + 420, engine="tycoon", mode="rate", status="interrupted",
                  input_manifest=[server._input_record(p, []) for p in paths], total=6, done=6, scan_done=6, scan_total=6,
                  ai_stage="scoring", ai_done=2, ai_total=6, autosave_at=NOW - 200, autosave_status="已保存")
    job.photo_items = [dict(path=p, name=Path(p).name, thumb_ready=True) for p in paths]
    made.append("acc-proc-stopped")
    # 4) 基础模式「移动」归档未完成、目标盘缺失：归档受阻页（E01、E02）
    basic_task("acc-archive", t + 430, decided=2)
    state, job = server.SESSIONS["acc-archive"], server.JOBS["acc-archive"]
    missing = "/Volumes/lumesift-验收-已断开/2026/acc-archive"
    state.mode = job.mode = "move"
    state.archive_root = job.archive_root = missing
    for g in state.groups:
        if not g.finished:
            imgs = [p for p in g.images if p not in g.auto_rejected]
            g.winner, g.losers, g.left, g.right, g.pending = imgs[0], imgs[1:], None, None, []
            g.finished, g.applied = True, False
            g.review_status, g.decision_source = "confirmed", "manual_arena"
        elif g.applied:
            g.move_log = [dict(src=g.winner, dst=f"{missing}/winners/{Path(g.winner).name}", kind="winner")] + \
                         [dict(src=p, dst=f"{missing}/losers/{Path(p).name}", kind="loser") for p in g.losers]
    state.current_group = len(state.groups)
    server.save_state(state)
    made.append("acc-archive")
    # 5) 基础模式待复核初筛：初筛页筛选与「确认其余…放手」（S03–S07；S08「构图重复」为预览样例原因）
    basic_task("acc-prescreen", t + 440)  # 初筛淘汰在下方按真实结构写入 prescreen_rejected，不放进组内 auto_rejected
    state = server.SESSIONS["acc-prescreen"]
    state.prescreen_enabled, state.prescreen_reviewed = True, False
    # 初筛待复核照片：与应用 build_prescreen_session_from_infos 相同的两个字段，原因取引擎真实文案，
    # 数量按原因动态分桶（S03–S08 验证筛选随数据变化，不依赖预览示例原因）。
    prescreen_folder = FIX / "photos" / "acc-prescreen"
    for k, key in enumerate(("very_blurry",) * 4 + ("eyes_closed",) * 3 + ("overexposed",) * 2):
        p = photo(prescreen_folder, 400 + k * 13)
        state.prescreen_rejected.append(p)
        state.prescreen_reject_reasons[p] = REASON_LABELS[key]
        server.JOBS["acc-prescreen"].input_manifest.append(server._input_record(p, []))
    server.JOBS["acc-prescreen"].status = "done"
    # 阶段在 basic_task 建会话时已按「已复核」算好；设完初筛标志后按应用自己的规则重新推导，否则停在选片阶段
    server.JOBS["acc-prescreen"].session_phase = ""
    server._sync_session_phase(server.JOBS["acc-prescreen"], state)
    server.save_state(state)
    made.append("acc-prescreen")
    # 6) 深度结果：一张评级超时失败的独照（R01、R19）
    job = review_task("acc-review", t + 450)
    state = server.SESSIONS["acc-review"]
    if os.environ.get("PARITY_R20_CACHED_PAIR") == "1":
        pair = set(state.groups[1].images)
        thumb_dir = server.DATA / "work" / "r20-thumbs"
        thumb_dir.mkdir(parents=True, exist_ok=True)
        for item in state.photo_items:
            if item["path"] in pair:
                thumb = thumb_dir / item["name"]
                with Image.open(item["path"]) as original:
                    original.thumbnail((512, 512))
                    original.save(thumb, "JPEG", quality=85)
                item["thumb"] = str(thumb)
    solo = state.groups[-1]
    p = solo.images[0]
    solo.ai_scores[p] = {"score_status": "failed", "error_kind": "timeout", "error": "请求超时"}
    server.save_state(state)
    made.append("acc-review")
    # 7) 有可撤销的最近写星记录（保留操作编号）：抽屉「上次操作记录」（W23、W24）
    job = review_task("acc-lastop", t + 460)
    state = server.SESSIONS["acc-lastop"]
    with bound_job("acc-lastop"):
        ratings.accept(state, "preserve_manual", [])
        state._rating_operation_id = uuid.uuid4().hex
        first = state.groups[0].ai_suggested_winner
        ratings.write(state, server.save_state, {ratings.photo_id(first): state.groups[0].rating_decisions[first]["version"]})
    server.save_state(state)
    root = FIX / "archive" / "acc-lastop"; root.mkdir(parents=True, exist_ok=True)
    state.archive_root = server.JOBS["acc-lastop"].archive_root = str(root)  # 抽屉「复制路径」需要目标目录
    server.JOBS["acc-lastop"].archive_parent = str(root.parent)
    server.save_state(state)
    made.append("acc-lastop")
    # 8) 原片目录被移走（原片离线／缺失）：抽屉「重新定位原片…」（W22）
    job = review_task("acc-offline", t + 470)
    state = server.SESSIONS["acc-offline"]
    with bound_job("acc-offline"):
        ratings.accept(state, "preserve_manual", [])
    server.save_state(state)
    src = Path(state.folder)
    src.rename(src.with_name(src.name + "-已移走"))
    made.append("acc-offline")
    # 9) 擂台：只剩一张的组（A20、A21）；预览读不出的照片（A22）
    for name, broken in (("acc-arena-single", False), ("acc-arena-broken", True)):
        folder = FIX / "photos" / name
        imgs = [photo(folder, 500 + (30 if broken else 0))]
        if broken:
            bad = folder / "BROKEN_0001.jpg"; bad.write_bytes(b"not a jpeg, synthetic broken file")
            imgs = [str(bad)]
        g = server.GroupState(images=imgs); server.reset_group_for_manual(g)
        add_job(name, folder, created=t + 480 + (5 if broken else 0), engine="fast", mode="copy", status="done",
                input_manifest=[server._input_record(i, []) for i in imgs], total=1, done=1, finished_at=t + 490,
                archive_root=str(FIX / "archive" / name))
        state = server.SessionState(folder=str(folder), job_id=name, dry_run=False, engine="fast", mode="copy",
                                    prescreen_reviewed=True, groups=[g], photo_items=[dict(path=i, name=Path(i).name) for i in imgs],
                                    archive_root=str(FIX / "archive" / name))
        server.SESSIONS[name] = state; server.save_state(state)
        made.append(name)
    # 10) 后台开始的任务（横幅 G10、G11）：由测试专用路由把排队任务改为开始分析
    folder = FIX / "photos" / "acc-bg"
    imgs = [photo(folder, 560 + k * 5) for k in range(3)]
    add_job("acc-bg", folder, created=t + 500, engine="fast", mode="copy", status="queued", total=3,
            input_manifest=[server._input_record(i, []) for i in imgs])

    @server.app.post("/__fixture/start-bg")
    def _fixture_start_bg():  # 仅夹具服务存在；模拟后台排队任务开始分析
        j = server.JOBS["acc-bg"]
        j.status, j.worker_active = "scanning", True
        return {"ok": True}
    made.append("acc-bg")
    # 11) 首页分割（H30、H31、H48–H50）：照片多于一部分（默认每部分 100 张）且还没有任务的文件夹。
    #     task-parts.js 只在分割计划有 2 个以上部分、且该文件夹不是已有分割任务时生成「确认分割… / 调整分割」。
    split = (FIX / "photos" / "acc-split").resolve()
    for k in range(120):
        photo(split, (k * 7) % 240, size=(240, 160))
    # 12) 首页「发现可恢复的任务」（H52、H54）：同文件夹、同为深度模式、不分割的旧任务（app.py 启动时按此判断）。
    #     done(ai-review) 状态让「使用断点」直接进入任务（不再弹继续确认），随后提示「已找到断点…」。
    #     后端比较前会解析路径；macOS 上 /tmp 是 /private/tmp 的链接，所以任务里存解析后的路径，否则永远对不上。
    job = review_task("acc-history", t + 520)
    job.folder = str(Path(job.folder).resolve())
    made.append("acc-history")

    @server.app.get("/__fixture/paths")
    def _fixture_paths():  # 仅夹具服务存在；告诉验收脚本测试文件夹在哪（等同用户知道自己的文件夹路径）
        return {"split": str(split), "history": server.JOBS["acc-history"].folder}
    return made


def align_tasks(t):
    """PARITY_ALIGN=1：与预览参考状态可比的隔离任务（全尺寸对照补验专用；parity／ui_inventory 不加载）。
    done-align「城市夜景」：基础模式复制，9 组已决出并复制（胜出 9 张），1 组 3 张待决（对应预览「组 12（3 张）」），归档目录短路径。"""
    name = "城市夜景"
    folder = FIX / "photos" / name
    groups, items, manifest = [], [], []
    folder.mkdir(parents=True, exist_ok=True)
    import uuid
    from pic_selecter import archive_paths
    owner = uuid.uuid4().hex  # 与 api_start 相同：新建任务时以任务编号为归档身份，在父目录下建「拾光归档-〈编号〉」
    for gi in range(10):
        size = 3 if gi == 9 else 2
        imgs = [photo(folder, (gi * 23 + k * 5) % 300) for k in range(size)]
        g = server.GroupState(images=imgs)
        server.reset_group_for_manual(g)
        if gi < 9:
            g.winner, g.losers, g.left, g.right, g.pending = imgs[0], imgs[1:], None, None, []
            g.finished = True  # applied 由下方应用自己的 apply_group 真实复制后写入
            g.review_status, g.decision_source = "confirmed", "manual_arena"
        groups.append(g)
    for g in groups:
        for p in g.images:
            items.append(dict(path=p, name=Path(p).name)); manifest.append(server._input_record(p, []))
    # 归档父目录（相当于用户在设置里选的目录）；任务按应用 task_root_v2 布局写入目标根目录 〈父目录〉/2026/〈任务名〉
    parent = FIX / "归档盘" / "摄影作品"
    parent.mkdir(parents=True, exist_ok=True)
    archive = Path(archive_paths.create(str(folder), str(parent), owner))
    add_job("done-align", folder, created=t + 600, engine="fast", mode="copy", status="done",
            input_manifest=manifest, total=len(manifest), done=len(manifest), finished_at=t + 640, archive_root=str(archive))
    state = server.SessionState(folder=str(folder), job_id="done-align", dry_run=False, engine="fast", mode="copy",
                                prescreen_reviewed=True, groups=groups, photo_items=items, current_group=9,
                                archive_root=str(archive))
    state.archive_parent, state.archive_layout, state.archive_owner = str(parent), "task_root_v2", owner
    job = server.JOBS["done-align"]
    job.archive_parent, job.archive_root, job.archive_layout, job.archive_owner = str(parent), str(archive), "task_root_v2", owner
    server.SESSIONS["done-align"] = state
    # 用应用自己的复制流程把 9 张胜出照片真实复制到归档目录（合成照片；生成 move_log 与实际结果目录）
    with bound_job("done-align"):
        for g in groups[:9]:
            result = server.apply_group(g, str(folder), False, "copy", state)
            if result.get("failed") or result.get("skipped") or not g.applied:
                raise RuntimeError(f"对齐夹具复制失败：{result}")
    server.save_state(state)
    return ["done-align"] + align_review(t) + align_home_history_route()


def align_home_history_route():
    """首页估算的真实历史样本（R-01，三种模式）。PARITY_ALIGN=1 时注册 /__fixture/home_history：
    接收首页实际发出的 /api/home_estimates 参数，用统计模块自己的 begin()／request_record() 为 fast、expert、tycoon
    各写入一个已完成、可比的历史任务（100 张，分析耗时 150 秒；深度模式请求身份取当前供应商配置，带 token 用量）。"""
    import json as _json, uuid as _uuid
    from pic_selecter import task_statistics as stats, selection, grouper, provider_pool

    @server.app.post("/__fixture/home_history")
    def _fixture_home_history():
        body = server.request.get_json(silent=True) or {}
        made, now = [], time.time()
        configs = provider_pool.configs() if provider_pool.path().is_file() else []
        keys = ("connection_id", "revision", "model", "provider", "base_url")
        for mode in ("fast", "expert", "tycoon"):
            jid = f"history-{mode}"
            folder = FIX / "photos" / jid
            job = add_job(jid, folder, created=now - 7200, engine=mode, mode="rate" if mode == "tycoon" else "copy",
                          status="done", total=100, done=100, scan_total=100, finished_at=now - 3600)
            job.pipeline_version = selection.VERSION
            job.performance_profile = body.get("profile")
            job.file_types = grouper.normalize_file_types(body.get("file_types") or [])
            job.score_image_side = body.get("score_side")
            # 文件检查方式是只读属性，读自 selection_config（file_checks.saved）
            job.selection_config = {**(job.selection_config or {}), "experiment_id": body.get("experiment") or "baseline",
                                    "file_check_mode": body.get("file_check_mode")}
            run = stats.begin(job)
            with stats.LOCK, stats.connect() as db:
                db.execute("UPDATE runs SET active=?, active_since=NULL, ended=? WHERE id=?", (150.0, now - 3600, run))
            if mode == "tycoon":
                for k, config in enumerate(configs[:1] * 10):
                    record = {key: config.get(key) for key in keys}
                    record.update(attempt_id=_uuid.uuid4().hex, job_id=jid, run_id=run, timestamp=now - 3700 + k,
                                  usage={"prompt_tokens": 2400 + 40 * k, "completion_tokens": 300})
                    stats.request_record(record)
            made.append(jid)
        server.save_jobs_registry(force=True)
        return {"ok": True, "jobs": made, "tycoon_identities": len(configs)}
    return []


def align_review(t):
    """review-align：两部分项目「海边漫步·对齐」的第 2 部分，统计与预览 review 参考状态相同：
    14 张；已写入 1（组 3 首选，按应用自己的接受与写星流程真实写入）· 已接受 0 · 待接受 8 · 未送评/保护/失败 5
    （3 张未送评组员＋2 张评级失败独照）；没有进行中或待确认的文件操作。"""
    key, name = "align", "海边漫步·对齐"
    folder = FIX / "photos" / name
    p1 = [photo(folder / "part1", 400 + k * 3) for k in range(4)]
    add_job("align-p1", folder, created=t + 700, engine="tycoon", mode="rate", status="done", done=len(p1),
            finished_at=t + 720, project_id=key, part_index=1, part_count=2, part_size=100,
            input_manifest=[server._input_record(p, []) for p in p1], total=len(p1))
    groups = [server.GroupState(images=[p], winner=p, finished=True, applied=True, review_status="confirmed",
                                decision_source="auto_solo") for p in p1]
    st1 = server.SessionState(folder=str(folder), job_id="align-p1", dry_run=False, engine="tycoon", mode="rate",
                              tycoon_ai=True, ai_reviewed=True, prescreen_reviewed=True, groups=groups,
                              photo_items=[dict(path=p, name=Path(p).name) for p in p1])
    server.SESSIONS["align-p1"] = st1; server.save_state(st1)
    # CP10：与预览 review 参考状态同组规模与顺序（组 4 张、3 张、2 张，独照 5 张；首组首选为已写入）
    job = review_task("align-p2", t + 730, sizes=((10, 4), (60, 3), (110, 2)), solos=5)
    job.folder = str(folder)
    job.project_id, job.part_index, job.part_count, job.part_size = key, 2, 2, 100
    state = server.SESSIONS["align-p2"]
    state.folder = str(folder)
    legacy_written_first_of(state, 0)
    for g in state.groups[-2:]:  # 两张独照评级失败（超时）
        p = g.images[0]
        g.ai_scores[p] = {"score_status": "failed", "error_kind": "timeout", "error": "请求超时"}
    server.save_state(state)
    return ["align-p1", "align-p2"]


def simulate_worker_exit(delay: float = 0.5):
    """夹具里「运行中」的任务没有真实后台线程（worker_active=True 只是状态）。真实应用中，收到停止请求后
    后台线程会在 finally 里收尾退出（app.py 线程收尾：status 改为 cancelled／part-paused、写标签、
    清 worker_active、_repair_terminal_job、保存）。没有这一步，清空列表与取消全部会永远等待
    （/api/delete_jobs 一直回 202 pending，前端每 750ms 重发）。这里只对已请求停止的任务照真实收尾做一遍；
    parity／ui_inventory 不会请求停止，不受影响。"""
    import threading

    def loop():
        seen = {}
        while True:
            time.sleep(0.1)
            try:
                with server._state_lock():
                    for jid, job in list(server.JOBS.items()):
                        if not (job.worker_active and job.cancel_requested):
                            seen.pop(jid, None); continue
                        first = seen.setdefault(jid, time.monotonic())
                        if time.monotonic() - first < delay:
                            continue
                        job.status = "part-paused" if job.part_hold else "cancelled"
                        job.label = "已暂停" if job.part_hold else "已取消"
                        job.finished_at = job.finished_at or time.time()
                        job.worker_active = False
                        server._repair_terminal_job(job)
                        server.save_jobs_registry(force=True)
                        seen.pop(jid, None)
            except Exception as exc:  # 夹具辅助线程不能让服务退出
                print("simulate_worker_exit:", exc, flush=True)

    threading.Thread(target=loop, name="fixture-worker-exit", daemon=True).start()


if __name__ == "__main__":
    server.setup_logger(None)
    build()
    simulate_worker_exit()
    if os.environ.get("PARITY_ALIGN") == "1":
        print("fixture align:", align_tasks(NOW - 3600 * 3), flush=True)
    if os.environ.get("PARITY_FIXTURE_EXTRAS") == "1":
        print("fixture extras:", extras(NOW - 3600 * 4), flush=True)
    print(f"fixture ready: {len(server.JOBS)} jobs at {FIX}", flush=True)
    server.app.config["LOCAL_PORT"] = ARGS.port
    server.app.run(host="127.0.0.1", port=ARGS.port, debug=False, use_reloader=False)
