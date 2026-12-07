"""CP15：R01 一键补评、R19 单张补评、R25 取消补评——真实路由＋真实 v42 工作流＋openai SDK HTTP 客户端＋回环服务。
独立进程运行：python rerate_http_scenario.py <夹具根>；输出 JSON。回包逻辑见 tests/helpers/loopback_llm.py（Chat 与 Responses）。
同步点：服务端 hold() 让请求停住，确认任务进行中后再做「重复提交」「取消」。"""
import json, os, runpy, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(APP / "tests" / "helpers"), str(APP / "tests"), str(APP)]
LLM = None  # 夹具初始化后创建（任何导入 app 的模块都必须在夹具初始化之后导入）


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        self._send(200, {"object": "list", "data": [{"id": "fixture-vision-1", "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        self._send(*LLM.reply(self.path.split("?")[0], body))

    def log_message(self, *a):
        pass


def main():
    global LLM
    fixture_root = Path(sys.argv[1]).resolve()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ.update(ARK_BASE_URL=f"http://127.0.0.1:{srv.server_port}/v1", ARK_API_KEY="loopback-test-only", PIC_SELECTER_LLM_PROVIDER="custom")
    os.chdir(APP)
    sys.argv = ["parity_fixture_server.py", "--root", str(fixture_root)]
    fx = runpy.run_path("scripts/parity_fixture_server.py")
    fx["build"](); fx["extras"](fx["NOW"] - 3600 * 4)
    server = fx["server"]
    assert Path(server.DATA).resolve().is_relative_to(fixture_root), f"数据目录必须在夹具内：{server.DATA}"
    from loopback_llm import LoopbackLLM
    import copy
    from pic_selecter import hybrid_pipeline, provider_pool, scoring_v42, selection
    if provider_pool.path().is_file():
        provider_pool.path().rename(provider_pool.path().with_suffix(".loopback-off"))
    JOB = "acc-review"
    job, state = server.JOBS[JOB], server.SESSIONS[JOB]
    job.llm_model = state.llm_model = "fixture-vision-1"
    state.selection_config = job.selection_config = selection.normalize(state.selection_config or {}, engine="tycoon")
    LLM = LoopbackLLM({scoring_v42.photo_id(p) for g in state.groups for p in g.images})
    failed = [p for g in state.groups for p in g.images if (g.ai_scores.get(p) or {}).get("score_status") == "failed"]
    failed += [g.images[0] for g in state.groups[:2]]

    def mark_failed(paths, keep_checkpoint=False):
        """把照片设为「评级失败、从未成功」。CP18：同时清除任务检查点中这些照片的 v42_stages／scores 旧成功记录，
        否则补评会按生产语义复用检查点里的旧结果而不发请求（夹具状态不一致，不是生产缺陷）。只改测试夹具。"""
        for g in server.SESSIONS[JOB].groups:
            for p in g.images:
                if p in paths:
                    g.ai_scores[p] = {"score_status": "failed", "error_kind": "timeout", "error": "请求超时"}
        server.save_state(server.SESSIONS[JOB])
        if keep_checkpoint:   # CP21-F1 回归 A：只把会话记录设为失败，断点中的有效阶段原样保留
            return None
        # CP19：断点真实结构为 data["checkpoint"]["v42_stages"／"scores"]，主文件与 .previous.json 都会被读取；
        # 只删目标照片的内层记录，并记录其他照片的阶段数以证明未误删。
        cp = server.job_checkpoint_path(server.SESSIONS[JOB].folder, JOB)
        others_before = others_after = 0
        for f in (cp, cp.with_suffix(".previous.json")):
            if not f.is_file():
                continue
            data = json.loads(f.read_text(encoding="utf-8"))
            inner = data.get("checkpoint") if isinstance(data.get("checkpoint"), dict) else {}
            others_before += sum(1 for k in (inner.get("v42_stages") or {}) if k not in paths)
            for key in ("v42_stages", "scores"):
                for p in paths:
                    (inner.get(key) or {}).pop(p, None)
            others_after += sum(1 for k in (inner.get("v42_stages") or {}) if k not in paths)
            tmp = f.with_suffix(".fixture-tmp"); tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8"); tmp.replace(f)
        assert others_before == others_after, "夹具不得删除非目标照片的断点记录"
        return others_after

    def checkpoint_stage(path):
        """CP21-F2：用生产读取函数 server._read_job_checkpoint（主文件有效即用主文件，否则整份用 previous），
        返回该照片的 v42 阶段；没有则 None。补评接口启动时读取的正是这一份。"""
        try:
            data = server._read_job_checkpoint(server.SESSIONS[JOB].folder, JOB)
        except (OSError, ValueError, TypeError):
            return None
        stage = ((data.get("checkpoint") or {}).get("v42_stages") or {}).get(path)
        return copy.deepcopy(stage) if isinstance(stage, dict) else None

    def stage_shape(stage):
        """按生产分支归类（hybrid_pipeline.initialize／next_stage）：
        result_scored → 直接沿用结果；dimensions_complete → 本地 finish（local_fn，无 HTTP）；partial／none → 需请求。
        身份是否一致不在此判断，由补评后 evaluation_id 是否沿用该阶段来实证（身份不符会新建阶段与新 evaluation_id）。"""
        if not stage:
            return "none"
        if (stage.get("result") or {}).get("score_status") == "scored":
            return "result_scored"
        if stage.get("profile") and all(d in (stage.get("dimensions") or {}) for d in hybrid_pipeline.ART):
            return "dimensions_complete"
        return "partial"

    def reusable(path):
        """生产复用条件（hybrid_pipeline.initialize）：阶段身份与当前配置／源文件一致且 result 为 scored。
        身份由同一会话、同一配置的上一次真实运行写入；这里核对 result 与 identity 字段存在，身份一致性由「零请求」反证。"""
        stage = checkpoint_stage(path) or {}
        return bool(stage.get("identity")) and (stage.get("result") or {}).get("score_status") == "scored"

    def checkpoint_has_stage(path):
        """CP19：查内层 data["checkpoint"]["v42_stages"]，主文件与 previous 副本都查。"""
        cp = server.job_checkpoint_path(server.SESSIONS[JOB].folder, JOB)
        for f in (cp, cp.with_suffix(".previous.json")):
            if f.is_file():
                inner = json.loads(f.read_text(encoding="utf-8")).get("checkpoint") or {}
                if path in (inner.get("v42_stages") or {}) or path in (inner.get("scores") or {}):
                    return True
        return False

    mark_failed(failed)
    origin = {"Origin": "http://localhost", "X-Task-ID": JOB}
    client = server.app.test_client()
    assert client.post("/api/activate", json={"job_id": JOB}, headers=origin).status_code == 200

    def post(path, **extra):
        r = client.post(path, json={"job_id": JOB, **extra}, headers=origin)
        return {"status": r.status_code, "body": r.get_json()}

    def task():
        return (client.get(f"/api/ai_review/rerate?job_id={JOB}").get_json() or {}).get("task") or {}

    def first_failure():
        bad = next((e for e in LLM.log if e["status"] != 200 or e["error"]), None)
        return bad and {"stage": bad["stage"], "ids": [i[:8] for i in bad["ids"]], "status": bad["status"], "error": bad["error"]}

    def wait_end(timeout=600, idle=60, local_idle=190):
        """CP17：任务进入错误状态立即返回；连续 idle 秒无新的成功回包也立即中止，并附回环记录的首个失败。
        G6：补评先在本地视觉进程补测缺本地测量的照片（生产语义，此时不发 HTTP）。该阶段以 local_done 推进计为进展，
        空闲上限取 local_idle（大于本地视觉单次 180 秒上限），并单独记录用时；本地阶段不计入 HTTP 空闲窗口。"""
        end, last_ok, seen = time.time() + timeout, time.time(), 0
        mark, local_from, local_seconds = None, None, 0.0
        while time.time() < end:
            t = task()
            now = time.time()
            if t.get("phase") == "local":
                local_from = local_from or now
            elif local_from is not None:
                local_seconds += now - local_from
                local_from, last_ok = None, now  # HTTP 空闲窗口从本地阶段结束起算
            extra = {"local_stage_seconds": round(local_seconds + (now - local_from if local_from else 0), 1),
                     "local_total": t.get("local_total"), "local_done": t.get("local_done")}
            if t.get("status") in {"done", "cancelled", "error", "failed"}:
                return {**t, **extra, "first_loopback_failure": first_failure()} if t.get("status") != "done" else {**t, **extra}
            ok = sum(1 for e in LLM.log if e["status"] == 200 and not e["error"])
            progress = (t.get("phase"), t.get("local_done"))
            if ok > seen or progress != mark:
                seen, mark, last_ok = max(ok, seen), progress, now
            elif now - last_ok > (local_idle if t.get("phase") == "local" else idle) and LLM.gate.is_set():
                stage = "local" if t.get("phase") == "local" else "http"
                return {**t, **extra, "status": "stalled", "stalled_in": stage, "first_loopback_failure": first_failure()}
            time.sleep(0.2)
        return {"status": "timeout", "first_loopback_failure": first_failure()}

    def wait_first_request(http_idle=60, local_idle=190):
        """G6：首个评分请求之前，生产先在本地视觉进程补测缺本地测量的照片（不发 HTTP）。
        本地阶段以 local_done 推进计为进展、单独计时；HTTP 的 60 秒窗口从本地阶段结束（或任务不需要本地阶段）起算。
        G5 把本地阶段算进这 60 秒，Mac 上真实模型加载时就会被判为「未发出 HTTP 请求」。"""
        started = last = time.monotonic()
        mark, local_end = None, None
        while True:
            if LLM.arrived.wait(0.2):
                now = time.monotonic()
                return {"arrived": True, "local_stage_seconds": round((local_end or now) - started, 1)
                        if mark and mark[0] is not None else 0.0, "seconds": round(now - started, 1)}
            t, now = task(), time.monotonic()
            progress = (t.get("phase"), t.get("local_done"))
            if progress != mark:
                mark, last = progress, now
                if t.get("phase") == "scoring" and local_end is None:
                    local_end = now
            if t.get("status") not in {"pending", "running"}:
                return {"arrived": False, "why": "任务未发请求就结束", "task": t}
            limit = local_idle if t.get("phase") == "local" else http_idle
            if now - last > limit:
                return {"arrived": False, "why": f"{'本地测量' if t.get('phase') == 'local' else 'HTTP'}阶段 {limit} 秒无进展",
                        "task": {k: t.get(k) for k in ("status", "phase", "local_done", "local_total", "current_photo")}}

    def status_of(paths):
        st = server.SESSIONS[JOB]
        return {Path(p).name: next((g.ai_scores.get(p) or {}).get("score_status") for g in st.groups if p in g.images) for p in paths}

    def log_view(entries):
        return [{"endpoint": e["endpoint"].split("/")[-1], "stage": e["stage"], "ids": [i[:8] for i in e["ids"]],
                 "status": e["status"], "error": e["error"]} for e in entries]

    out = {"failed_targets": [Path(p).name for p in failed]}
    # R01：挡住请求→开始补评→确认首个请求已到达（进行中）→第二次提交→放行；首个请求失败一次
    LLM.log.clear(); LLM.fail_times = 1; LLM.arrived.clear(); LLM.hold()
    out["r01_first"] = post("/api/ai_review/rerate")
    out["r01_first_request"] = wait_first_request()
    assert out["r01_first_request"]["arrived"], out["r01_first_request"]
    out["r01_running_when_duplicate"] = task().get("status")
    out["r01_duplicate"] = post("/api/ai_review/rerate")
    LLM.release()
    out["r01_task"] = wait_end()
    out["r01_status"] = status_of(failed)
    out["r01_counts"] = LLM.excess_requests()
    out["r01_failure_then_success"] = bool(LLM.log) and LLM.log[0]["status"] == 500 and any(e["status"] == 200 for e in LLM.log[1:])
    out["r01_log"] = log_view(LLM.log)
    # R19：单张
    one = failed[0]; mark_failed([one]); LLM.log.clear()
    out["r19_checkpoint_stage_cleared"] = not checkpoint_has_stage(one)
    out["r19_start"] = post("/api/ai_review/rerate", selected_photo_ids=[scoring_v42.photo_id(one)])
    out["r19_task"] = wait_end()
    out["r19_only_selected"] = bool(LLM.log) and all(set(e["ids"]) <= {scoring_v42.photo_id(one)} for e in LLM.log)
    out["r19_status"] = status_of([one]); out["r19_log"] = log_view(LLM.log)
    # R25（CP21）：每轮 8 张目标（多于一次批量请求）。逐个放行请求（turnstile）：测试线程每次只放行一个停住的请求，
    # 并在决定前读取已持久化的内存状态；确认本轮已有目标 scored 后不再放行，此时停住的请求即被服务端门闩扣住，
    # 再在真实运行态通过公开 HTTP 路由取消。统一单调时钟：取消发出前记 cancel_sent，之后到达的请求才计为取消后新请求。
    targets = [p for g in server.SESSIONS[JOB].groups for p in g.images][:8]
    rounds = []
    after = {}

    def group_of(path):
        return next(g for g in server.SESSIONS[JOB].groups if path in g.images)

    def progress_left(paths):
        return sorted(Path(p).name for p in paths if (group_of(p).ai_scores.get(p) or {}).get("dimension_active")
                      or (group_of(p).ai_scores.get(p) or {}).get("score_status") == "analyzing")

    def any_scored():
        return any(v == "scored" for v in status_of(targets).values())

    for round_no in range(3):
        mark_failed(targets); LLM.log.clear(); LLM.blocked.clear(); LLM.blocked_mono = None; LLM.block_when = None; LLM.release()
        LLM.turnstile_on()
        r = {"round": round_no + 1, "start": post("/api/ai_review/rerate")}
        scored_seen_mono, deadline = None, time.monotonic() + 180
        while time.monotonic() < deadline and not LLM.blocked.is_set():
            if not LLM.wait_for_waiting(0.5):
                if task().get("status") not in {"pending", "running"}:
                    break   # 任务未经门闩就结束：如实记为未阻挡
                continue
            logged = len(LLM.log)
            settle = time.monotonic() + 2.0   # 有界：等上一个已放行回包在应用内落入状态（单个请求在途，不是任意放长）
            while not any_scored() and time.monotonic() < settle:
                time.sleep(0.05)
            if any_scored():
                scored_seen_mono = time.monotonic()
                LLM.block_waiting()
                break
            LLM.admit_one()
            end = time.monotonic() + 60
            while len(LLM.log) <= logged and time.monotonic() < end:
                time.sleep(0.02)
        r["blocked_at_barrier"] = LLM.blocked.is_set()
        # 门闩只在确认出分之后才关；被扣住请求的到达时刻如实另记（可能早于确认，但从未被放行）
        r["block_decided_after_score"] = scored_seen_mono is not None and LLM.blocked.is_set()
        r["held_arrived_after_score"] = (LLM.blocked_mono is not None and scored_seen_mono is not None
                                         and LLM.blocked_mono > scored_seen_mono)
        r["admitted_before_block"] = LLM.admitted
        r["status_before_cancel"] = task().get("status")
        r["before"] = status_of(targets)
        cancel_sent = time.monotonic()
        r["cancel"] = post("/api/ai_review/rerate/cancel")
        LLM.turnstile_off(); LLM.release()
        r["task"] = wait_end()
        after = status_of(targets)
        r["after"] = after
        r["scored_before_cancel"] = sum(1 for v in r["before"].values() if v == "scored")
        r["kept_completed"] = all(after[k] == "scored" for k, v in r["before"].items() if v == "scored")
        r["blocked_requests"] = sum(1 for e in LLM.log if e.get("was_blocked"))
        r["new_requests_after_cancel"] = sum(1 for e in LLM.log if e["arrived_mono"] > cancel_sent)
        reloaded_round = server.load_state(state.folder, JOB)
        r["reload_matches_memory"] = {Path(p).name: next((g.ai_scores.get(p) or {}).get("score_status") for g in reloaded_round.groups if p in g.images) for p in targets} == after
        # CP21：取消后不再残留「分析中」；未完成项保留补评资格；重新读取同样没有残留
        r["progress_left"] = progress_left(targets)
        r["reload_progress_left"] = sorted(Path(p).name for g in reloaded_round.groups for p in g.images
                                           if p in targets and ((g.ai_scores.get(p) or {}).get("dimension_active")
                                                                or (g.ai_scores.get(p) or {}).get("score_status") == "analyzing"))
        r["unfinished_can_supplement"] = all(server._can_supplement(group_of(p), p) for p in targets if after[Path(p).name] != "scored")
        r["unfinished"] = (r["task"] or {}).get("unfinished")
        r["log_tail"] = log_view(LLM.log[-4:])
        rounds.append(r)
    out["r25_rounds"] = rounds
    # CP21-F1：取消后的补评按「每张待补项是否有可复用断点」分别预期，不再要求笼统的「至少一个 HTTP」，也不把零请求普遍视为通过。
    every = [p for g in server.SESSIONS[JOB].groups for p in g.images]
    pid = scoring_v42.photo_id
    known_ids = {pid(p) for p in every}

    def eligible():
        return sorted(p for p in every if server._can_supplement(group_of(p), p))

    def evals(paths):
        return {p: (group_of(p).ai_scores.get(p) or {}).get("evaluation_id") for p in paths}

    def reload_view(paths):
        st = server.load_state(state.folder, JOB)
        return {p: next((g.ai_scores.get(p) or {}) for g in st.groups if p in g.images) for p in paths}

    def run_supplement(pending):
        """补评 pending（须恰为全部可补项），按断点可复用性给出逐张预期并如实记录实际请求。"""
        others = [p for p in every if p not in pending]
        before_others = evals(others)
        cp_hit = {p: (checkpoint_stage(p) or {}).get("result", {}).get("evaluation_id") for p in pending if reusable(p)}
        pre_stage = {p: checkpoint_stage(p) for p in pending}
        pre_eval = {p: (pre_stage[p] or {}).get("evaluation_id") for p in pending}
        LLM.log.clear(); LLM.turnstile_off(); LLM.release()
        res = {"pending": [Path(p).name for p in pending], "eligible_matches_pending": eligible() == sorted(pending),
               "reusable": [Path(p).name for p in cp_hit], "start": post("/api/ai_review/rerate")}
        res["task"] = wait_end()
        requested = {i for e in LLM.log for i in e["ids"]}
        res["http_requests"] = len(LLM.log)
        res["http_ok"] = sum(1 for e in LLM.log if e["status"] == 200 and not e["error"])
        res["requested"] = sorted(Path(p).name for p in every if pid(p) in requested)
        res["requested_unknown_ids"] = sorted(i[:8] for i in requested - known_ids)
        res["requested_within_pending"] = requested <= {pid(p) for p in pending}
        res["requested_covers_non_reusable"] = {pid(p) for p in pending if p not in cp_hit} <= requested  # 夹具严格谓词，仅 A／B 断言
        res["reusable_not_requested"] = not ({pid(p) for p in cp_hit} & requested)
        res["checkpoint_hits"] = sum(1 for p, e in cp_hit.items() if e and evals([p])[p] == e)
        # CP21-F2：生产命中证据——补评前阶段形态、补评后会话 evaluation_id 是否沿用该阶段、该照片是否实际被请求
        res["per_photo"] = {Path(p).name: {"pre_shape": stage_shape(pre_stage[p]),
                                           "requested": pid(p) in requested,
                                           "evaluation_continued": bool(pre_eval[p]) and evals([p])[p] == pre_eval[p]}
                            for p in pending}
        no_request = {"result_scored", "dimensions_complete"}
        # 未被请求的每一张都必须有生产复用证据：阶段形态属于无请求分支，且 evaluation_id 沿用该阶段
        res["unrequested_explained_by_production_reuse"] = all(
            v["requested"] or (v["pre_shape"] in no_request and v["evaluation_continued"]) for v in res["per_photo"].values())
        res["production_reuse_count"] = sum(1 for v in res["per_photo"].values()
                                            if not v["requested"] and v["pre_shape"] in no_request and v["evaluation_continued"])
        res["status"] = status_of(pending)
        res["others_unchanged"] = evals(others) == before_others
        mem, disk = {p: group_of(p).ai_scores.get(p) or {} for p in pending}, reload_view(pending)
        res["reload_matches_memory"] = all((mem[p].get("score_status"), mem[p].get("evaluation_id")) ==
                                           (disk[p].get("score_status"), disk[p].get("evaluation_id")) for p in pending)
        res["first_loopback_failure"] = first_failure()
        return res

    # 1) 收尾补评：把第 3 轮取消留下的待补项补完（逐张预期：可复用者零请求、命中；不可复用者必有请求）
    pending = [p for p in targets if after[Path(p).name] != "scored"]
    kept_ids = evals([p for p in targets if p not in pending])
    fill = run_supplement(pending)
    fill["kept_evaluations"] = evals(list(kept_ids)) == kept_ids
    out["r25_resupplement"] = fill

    # 2) 回归 A：明确造出可完整复用的有效断点（上一轮真实运行写入、未被清除），会话记录设为失败
    a = targets[0]
    a_stage = checkpoint_stage(a) or {}
    a_old_eval = evals([a])[a]
    mark_failed([a], keep_checkpoint=True)
    out["r25_checkpoint_reuse"] = {"precondition_reusable": reusable(a),
                                   "checkpoint_eval_matches_prior": (a_stage.get("result") or {}).get("evaluation_id") == a_old_eval,
                                   **run_supplement([a])}

    # 3) 回归 B：明确造出无可复用断点的待补项（清除目标断点阶段），必须真实送评且只送这些照片
    b = targets[1:3]
    b_old = evals(b)
    mark_failed(b)
    out["r25_fresh_http"] = {"precondition_cleared": not any(checkpoint_has_stage(p) for p in b),
                             **run_supplement(b)}
    out["r25_fresh_http"]["new_evaluations"] = all(evals([p])[p] not in {None, b_old[p]} for p in b)
    after = status_of(targets)
    # 顶层落盘重读（CP20 键名保留）：目标照片状态；另核对整组每张照片的状态与 evaluation_id
    failed = targets
    reloaded = server.load_state(state.folder, JOB)
    out["reload_status"] = {Path(p).name: next((g.ai_scores.get(p) or {}).get("score_status") for g in reloaded.groups if p in g.images) for p in failed}
    disk_all = {p: ((g.ai_scores.get(p) or {}).get("score_status"), (g.ai_scores.get(p) or {}).get("evaluation_id"))
                for g in reloaded.groups for p in g.images}
    mem_all = {p: ((group_of(p).ai_scores.get(p) or {}).get("score_status"), (group_of(p).ai_scores.get(p) or {}).get("evaluation_id"))
               for p in every}
    out["reload_all_mismatch"] = sorted(Path(p).name for p in set(disk_all) | set(mem_all) if disk_all.get(p) != mem_all.get(p))
    out["reload_matches_memory"] = out["reload_status"] == after and not out["reload_all_mismatch"]
    srv.shutdown()
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
