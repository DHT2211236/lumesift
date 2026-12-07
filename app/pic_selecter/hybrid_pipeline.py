"""本地稳定分组与一次带图艺术评分；逐维落盘，异常只补缺口。"""
import copy
import hashlib
import json
import queue
import threading
import time
import uuid

from . import scoring_pipeline_v42 as wire, scoring_v42 as scoring
from . import scoring_contracts_v42 as contract, selection, scheduler_v2, llm_runtime
from . import grouper, clustering
from . import scoring_art_v21 as numeric

ART = tuple(d for d in contract.DIMENSIONS if d not in {"D9", "D10"})
GENERAL = dict(primary="general", secondary=None, blend_kind="single", blend_ratio=1,
               profile_id="general", classification_status="ready", tags=[])
CLASSIFICATION_SIDES = (256, 384, 512)


def calculate(observation, profile, technical):
    if observation["dimensions"] and all("assessment" in d for d in observation["dimensions"]):
        return numeric.calculate(observation, profile, technical)
    value = copy.deepcopy(observation)
    for dim in ("D9", "D10"):
        value["dimensions"].append(dict(id=dim, **{k:dict(state="n", evidence_ids=[], limitation="") for k in ("Q1","Q2","R")}))
    calc = scoring.calculate(value, profile)
    w = scoring.weights(profile)
    delta = sum(float(w[d]) * (technical[d] - 6) / 10 for d in ("D9", "D10"))
    calc["raw_dimension_scores"].update({d: technical[d] for d in ("D9", "D10")})
    for key in ("raw_score", "current_score"):
        if calc[key] is not None:
            calc[key] += delta
    calc["display_score"] = scoring.displayed(calc["raw_score"]) if calc["raw_score"] is not None else None
    if calc["score_range"]:
        calc["score_range"] = [scoring.displayed(x+delta) for x in calc["score_range"]]
    return calc


def assemble(fragments, profile):
    result = dict(photo_id=next(iter(fragments.values()))["photo_id"], rubric_id=profile["profile_id"],
                  observations=[], dimensions=[], issues=[], genre_fit=dict(status="consistent", reason=""), limitations=[])
    for dim in ART:
        item = copy.deepcopy(fragments[dim])
        for e in item["observations"]:
            e["id"] = dim + ":" + e["id"]
        for check in ("Q1", "Q2", "R"):
            item["dimensions"][0][check]["evidence_ids"] = [dim+":"+e for e in item["dimensions"][0][check]["evidence_ids"]]
        for issue in item["issues"]:
            issue["issue_id"] = dim + ":" + issue["issue_id"]
            issue["evidence_ids"] = [dim+":"+e for e in issue["evidence_ids"]]
            if issue.get("correction"):
                issue["correction"]["evidence_ids"] = [dim+":"+e for e in issue["correction"]["evidence_ids"]]
        for key in ("observations", "dimensions", "issues", "limitations"):
            result[key].extend(item[key])
        if item["genre_fit"]["status"] != "consistent":
            result["genre_fit"] = item["genre_fit"]
    return result


def score_paths(infos, paths, model, *, config, checkpoint=None, checkpoint_cb=None, progress_cb=None,
                control=None, cancel_check=None, granularity="grid_2x2", image_side=512,
                poll_paths=None, workers=None, strength="standard", raw_relax=True, genre_hint="", **unused):
    if config.get("scoring_protocol") == "paper-giaa-single-v1" and config.get("experiment_id") != "dimensions":
        from .scoring_ordinal import score_paths as ordinal_score_paths
        return ordinal_score_paths(infos, paths, model, config=config, checkpoint=checkpoint,
            checkpoint_cb=checkpoint_cb, progress_cb=progress_cb, control=control,
            cancel_check=cancel_check, image_side=image_side, poll_paths=poll_paths, workers=workers)
    checkpoint = checkpoint if checkpoint is not None else {}
    states = copy.deepcopy(checkpoint.get("v42_stages", {}))
    by_path = {i.path:i for i in infos}
    targets, results = [], {}
    source_open = poll_paths is not None
    classification_minimums=copy.deepcopy(checkpoint.get("v42_image_settings",{}).get("classification_minimums",{}))
    identity_config = {k: v for k, v in config.items() if k != "file_check_mode" or v != "content"}
    config_hash = hashlib.sha256(json.dumps([selection.VERSION, identity_config, granularity, image_side,
                scoring.PROMPT_HASH, wire.CLASSIFICATION_GUARD_HASH, numeric.PROMPT_HASH, bool(raw_relax), genre_hint], sort_keys=True).encode()).hexdigest()

    def commit():
        if checkpoint_cb:
            checkpoint_cb("v42_targets", targets)
            checkpoint_cb("v42_image_settings", dict(version=selection.VERSION, image_side=image_side, granularity=granularity,
                classification_side=CLASSIFICATION_SIDES[0],classification_minimums=classification_minimums))
            checkpoint_cb("v42_stages", states)

    def classification_scope():
        return scheduler_v2.account_identity()+":"+(control.model if control else model)

    def classification_side(path):
        return max(states[path]["classification_side"],classification_minimums.get(classification_scope(),CLASSIFICATION_SIDES[0]))

    def report(path=None):
        if not progress_cb:
            return
        detail = dict(progress_only=True, scoring_progress=dict(targets=len(targets), processed=len(results),
            classified=sum(bool(states[p].get("classification")) for p in targets),
            scored=sum(r.get("score_status")=="scored" for r in results.values()), provisional=0,
            retrying=sum(bool(states[p].get("attempts")) and p not in results for p in targets), waiting_source=0))
        if path:
            s = states[path]
            done = [d for d in ART if d in s["dimensions"]]
            detail.update(dict(path=path, name=by_path[path].name if hasattr(by_path[path], "name") else path.rsplit("/",1)[-1],
                photo_id=scoring.photo_id(path)))
            detail.update(wire.genre_fields(s.get("profile")))
            detail.update(results[path] if path in results else dict(score_status="analyzing", dimension_active=True,
                    dimension_progress=dict(completed=len(done),total=10,completed_ids=done,failed_ids=[],round=len(s["rounds"])+1,
                        phase="classify" if not s.get("profile") else "observe"),
                    partial_observations=copy.deepcopy(s["dimensions"])))
            detail.pop("progress_only", None)
        classified=detail["scoring_progress"]["classified"]
        progress_cb("scoring",len(results),len(targets),f"题材 {classified}/{len(targets)} · 艺术评分 {len(results)}/{len(targets)} · 本地技术已测量",detail)

    def next_stage(path):
        s=states[path]
        if not s.get("profile"):
            return [(path,"classify")]
        missing=[d for d in ART if d not in s["dimensions"]]
        if not missing:
            return [(path,"finish")]
        return [(path,"art:" + ",".join(missing))]

    def initialize(path):
        if path not in by_path or path in targets:
            return []
        targets.append(path)
        identity = hashlib.sha256(json.dumps([config_hash, wire.fingerprint(by_path[path])],sort_keys=True).encode()).hexdigest()
        classification_identity = hashlib.sha256(json.dumps([wire.fingerprint(by_path[path]), scoring.PROMPT_HASH, wire.CLASSIFICATION_GUARD_HASH,
            genre_hint],sort_keys=True).encode()).hexdigest()
        s = states.get(path, {})
        if s.get("identity") != identity:
            old = s
            s = dict(identity=identity, cache_key=identity, config_hash=config_hash, model=control.model if control else model,
                     evaluation_id=uuid.uuid4().hex, profile=None, classification=None, dimensions={}, rounds=[], attempts={}, request_meta=[])
            # Prompt changes invalidate scores, but not an unchanged source's confirmed classification.
            same_source = old.get("classification_identity") == classification_identity
            if not old.get("classification_identity") and old.get("config_hash"):
                previous_identity = hashlib.sha256(json.dumps([old["config_hash"], wire.fingerprint(by_path[path])],sort_keys=True).encode()).hexdigest()
                same_source = previous_identity == old.get("identity")
            if same_source and old.get("classification") and old.get("profile"):
                s.update(classification=copy.deepcopy(old["classification"]),
                    profile=scoring.route(old["classification"], reviewed=True, override=genre_hint),
                    classification_history=copy.deepcopy(old.get("classification_history", [])))
                s["profile"].update(tags=old["classification"].get("tags", []), allow_tolerance=bool(raw_relax))
            states[path] = s
        s["classification_identity"] = classification_identity
        # 已确认的结果和维度沿用；换模型只影响尚未完成的请求。
        if s.get("result",{}).get("score_status")=="scored":
            results[path]=s["result"]
            report(path)
            return []
        s.pop("result",None)
        s["attempts"] = {}
        s.setdefault("output_attempts", {})
        s.setdefault("classification_side",CLASSIFICATION_SIDES[0])
        s.setdefault("classification_history",[])
        if not (by_path[path].quality or {}).get("local_measurement"):
            raise ValueError("缺少本地技术测量，不能沿用其他任务的技术分")
        return next_stage(path)

    def finish(path, failed=None):
        s = states[path]
        technical = selection.measured(by_path[path],config)
        if failed:
            record=dict(photo_id=scoring.photo_id(path), evaluation_id=s["evaluation_id"], rubric_version=selection.VERSION,
                        score_status="failed", status="failed", total_score=None, final_score=None, stars=None,
                        review_required=True, reason=failed, model=s["model"], calibration_status="uncalibrated")
        else:
            obs = assemble(s["dimensions"],s["profile"])
            s["rounds"].append(obs)
            calc = calculate(obs,s["profile"],technical)
            problem_records = [i for d in obs["dimensions"] for i in d.get("assessment",{}).get("problem_records",[])]
            conflict = any(i["severity"] == "severe" and calc["raw_dimension_scores"].get(i["dimension_id"], 0) >= 8.5 for i in problem_records)
            abnormal = calc["raw_score"] is None or obs["genre_fit"]["status"]!="consistent" or s["profile"]["classification_status"]!="ready" or conflict
            if config["review"]=="anomalies" and abnormal and len(s["rounds"])<3:
                s["dimensions"]={}
                s["attempts"]={}
                s["reviewing"]=True
                s.pop("image_session",None)
                commit()
                return next_stage(path)
            disputed = False
            if len(s["rounds"])>1:
                previous = calculate(s["rounds"][-2],s["profile"],technical)
                disputed = (calc["raw_score"] is not None and previous["raw_score"] is not None and
                            abs(calc["raw_score"]-previous["raw_score"])>3)
                disputed |= any(a[k]["state"] != b[k]["state"] for a,b in zip(s["rounds"][-2]["dimensions"],obs["dimensions"]) for k in ("Q1","Q2","R"))
            status = "unresolved" if abnormal else "disputed" if disputed else "final"
            record = scoring.make_record(path,s["profile"],s["rounds"],s["model"],s["evaluation_id"],status=status,
                review_status="reviewed" if len(s["rounds"])>1 else "not_sampled",merged=calc)
            record.update(wire.genre_fields(s["profile"]))
            assessments = {d["id"]: d["assessment"] for d in obs["dimensions"] if "assessment" in d}
            if assessments:
                record.update(art_assessments=assessments, prompt_hash=numeric.PROMPT_HASH,
                    scoring_protocol=numeric.VERSION,
                    highlights=[x["impact"] for a in assessments.values() for x in a["strengths"]],
                    flaws=[x["impact"] for a in assessments.values() for x in a["weaknesses"]],
                    reason="2.1按证据及子项不等权计分 · 未经人工校准")
                record.update(problem_records=problem_records,
                    skeleton_hits=[i["evidence"] for i in problem_records if i["severity"] == "severe"],
                    adjustable=[i["evidence"] for i in problem_records if i["fixable"]],
                    fixable=list(dict.fromkeys(i["fixable"] for i in problem_records if i["fixable"])))
            record.update(rubric_version=selection.VERSION, local_technical=technical,
                          technical_score=technical["technical_score"], art_score=None if calc["raw_score"] is None else (calc["raw_score"]-technical["technical_score"])/.9,
                          dimension_sources={d:"local" if d in {"D9","D10"} else "api" for d in contract.DIMENSIONS})
            record["dimension_evidence"].update({d:technical["note"] for d in ("D9","D10")})
            record.update(pass_line=78 if strength=="advanced" else 65,score_profile=strength)
            if record.get("total_score") is not None and record["total_score"]<record["pass_line"]:
                record["decision_reason"]="推荐进入擂台，由人工筛选；仍可接受分数和写星"
        record.update(image_side=image_side, image_layout=granularity, config_hash=config_hash,
                      source_hash=wire.fingerprint(by_path[path]), request_meta=s["request_meta"],
                      source_models=list(dict.fromkeys(m.get("model") for m in s["request_meta"] if m.get("model"))))
        if config.get("experiment_id"):
            record["experiment_id"] = config["experiment_id"]
        s["result"]=record
        results[path]=record
        commit()
        report(path)
        return []

    def work_batch(items):
        dim=items[0][1]
        current_model=control.model if control else model
        generation=control.generation if control else 0
        profiles=[states[p].get("profile") or GENERAL for p,_ in items]
        llm_runtime.LOCAL.statistics_phase=("classify" if dim=="classify" else
            "review" if states[items[0][0]].get("reviewing") else "observe")
        for path,_ in items:
            report(path)
        try:
            batch_infos=[by_path[p] for p,_ in items]
            if dim=="classify":
                values,meta=wire.request_batch(batch_infos,current_model,"classify",[None]*len(items),
                    side=classification_side(items[0][0]),granularity="separate_images",
                    output_attempt=max(states[p]["output_attempts"].get(dim,0) for p,_ in items))
            else:
                values,meta=numeric.request_all(batch_infos,current_model,profiles,
                    side=image_side,dimensions=dim.removeprefix("art:").split(","),granularity=granularity,
                    output_attempt=max(states[p]["output_attempts"].get(dim,0) for p,_ in items))
            if control and generation != control.generation:
                return [dict(changed=True) for _ in items]
            return [dict(value=values[scoring.photo_id(p)],meta={**meta,"model":current_model,"phase":dim},batch_size=len(items)) for p,_ in items]
        except (contract.ContractError, ValueError, wire.judge.ImageSizeTooSmallError) as exc:
            return [dict(value=exc,batch_size=len(items),classification_side=classification_side(p)) for p,_ in items]

    def advance(item,outcome):
        path,dim=item
        s=states[path]
        if dim=="finish":
            return finish(path)
        if isinstance(outcome,dict) and outcome.get("changed"):
            return next_stage(path)
        value=outcome.get("value") if isinstance(outcome,dict) else outcome
        if dim=="classify" and isinstance(value,wire.judge.ImageSizeTooSmallError):
            side=outcome.get("classification_side",classification_side(path)) if isinstance(outcome,dict) else classification_side(path)
            if side>=CLASSIFICATION_SIDES[-1]:
                return finish(path,"分类图放大至512px仍不符合接口最低尺寸要求，已保存进度")
            s["classification_side"]=next(n for n in CLASSIFICATION_SIDES if n>side)
            classification_minimums[classification_scope()]=s["classification_side"]
            s["last_error"]=wire.judge.safe_error(value)
            commit()
            return [(path,"classify")]
        if isinstance(value,wire.judge.ImageSessionExpiredError):
            root=(s.get("image_session") or {}).get("response_id")
            for other in states.values():
                if root and (other.get("image_session") or {}).get("response_id")==root:
                    other.pop("image_session",None)
            s["session_rebuilds"]=s.get("session_rebuilds",0)+1
            if s["session_rebuilds"]>=3:
                return finish(path,"服务端图片会话反复失效，已保存分类和成功维度，请检查接口的会话续接支持")
            commit()
            return next_stage(path)
        if isinstance(value,BaseException):
            s["output_attempts"][dim]=s["output_attempts"].get(dim,0)+1
            batch=outcome.get("batch_size",1) if isinstance(outcome,dict) else s.get("limit",9)
            if batch>1:
                s["limit"]=4 if batch>4 else 1
            else:
                s["limit"]=1
                s["attempts"][dim]=s["attempts"].get(dim,0)+1
            s["last_error"]=wire.judge.safe_error(value)
            if s["attempts"].get(dim,0)>=3:
                return finish(path,"当前请求未完成，已保存成功维度，可单独补评："+s["last_error"])
            s["retry_at"]=time.monotonic()+min(8,2**s["attempts"].get(dim,0))
            commit()
            report(path)
            return [item]
        s.pop("retry_at",None)
        s["request_meta"].append(outcome["meta"])
        s["model"]=outcome["meta"]["model"]
        if dim=="classify":
            side=outcome["meta"].get("image_side",classification_side(path))
            s["classification_side"]=side
            s["classification_history"].append(dict(side=side,value=copy.deepcopy(value),model=s["model"]))
            profile=scoring.route(value,override=genre_hint)
            if profile["classification_status"]=="needs_review" and side<CLASSIFICATION_SIDES[-1]:
                s["classification_side"]=next(n for n in CLASSIFICATION_SIDES if n>side)
                s["attempts"].pop(dim,None)
                s["output_attempts"].pop(dim,None)
                commit()
                return [(path,"classify")]
            if profile["classification_status"]=="needs_review":
                profile=scoring.route(value,reviewed=True,override=genre_hint)
            s["classification"]=value
            profile.update(tags=value["tags"],allow_tolerance=bool(raw_relax))
            s["profile"]=profile
            s.pop("limit",None)
            commit()
            report(path)
            return next_stage(path)
        failed=[]
        for dimension in dim.removeprefix("art:").split(","):
            fragment=value.get(dimension,contract.ContractError("缺少维度"+dimension))
            if not isinstance(fragment,BaseException):
                assessment=fragment["dimensions"][0].get("assessment")
                if assessment and numeric.dimension_score(assessment) is None:
                    fragment=contract.ContractError("本维观察不足，需要更清楚的图片：" + dimension)
            if isinstance(fragment,BaseException):
                failed.append((dimension,fragment))
            else:
                s["dimensions"][dimension]=fragment
                s["attempts"].pop(dimension,None)
        for dimension,error in failed:
            s["attempts"][dimension]=s["attempts"].get(dimension,0)+(outcome.get("batch_size",1)==1)
            s["last_error"]=wire.judge.safe_error(error)
        if failed:
            batch=outcome.get("batch_size",1)
            s["limit"]=4 if batch>4 else 1
            s["output_attempts"]["art:"+",".join(d for d,_ in failed)]=max(s["attempts"][d] for d,_ in failed)
        commit()
        report(path)
        if failed and any(s["attempts"][d]>=3 for d,_ in failed):
            return finish(path,"当前照片的部分维度未完成，已保存成功维度，可单独补评："+s["last_error"])
        return next_stage(path)

    def batch_key(item):
        path,phase=item
        s=states[path]
        return (phase,classification_side(path) if phase=="classify" else
                s.get("profile",{}).get("profile_id"),len(s["rounds"]),s.get("limit",9))

    def poll():
        nonlocal source_open
        additions,done=poll_paths()
        source_open=not done
        items=[]
        for path in additions:
            items.extend(initialize(path))
        return items,done

    initial=[]
    for path in paths:
        initial.extend(initialize(path))
    commit()
    scheduler_v2.run(initial,lambda item:None,advance,model=model,control=control,cancel_check=cancel_check,
        workers=workers,batch_work=work_batch,poll_items=poll if poll_paths else None,
        batch_wait=1.,batch_limit=lambda item:min(9 if item[1]=="classify" else {"single":1,"grid_2x2":4,"grid_3x3":9}[granularity],states[item[0]].get("limit",9)),
        batch_key=batch_key,
        key_fn=lambda item:(states[item[0]]["identity"], states[item[0]]["evaluation_id"], item[0],item[1],len(states[item[0]]["rounds"])),
        ready_at_fn=lambda item:states[item[0]].get("retry_at",0),defer_transient=True,
        request_context_fn=lambda items:dict(protocol="dimensions", phase=items[0][1], image_side=image_side,
                                             granularity=granularity, image_count=len(items)),
        local_fn=lambda item:item[1]=="finish")
    scoring.memberships(list(results.values()),len(infos))
    for record in results.values():
        if record.get("total_score") is not None and record["total_score"]>=85 and "boutique" not in record["candidate_memberships"]:
            record["candidate_memberships"].append("boutique")
    commit()
    return results


def run(infos, model, *, config, checkpoint=None, checkpoint_cb=None, progress_cb=None,
        cancel_check=None, control=None, score_granularity="grid_2x2", score_image_side=512,
        score_scope="selected_only", local_finished=None, **unused):
    from . import star_rules
    if score_scope not in {"selected_only", "all_images"}:
        raise ValueError("评分范围无效")
    checkpoint=checkpoint if checkpoint is not None else {}
    messages=queue.Queue(maxsize=32)
    stopped=threading.Event()
    groups=[]
    errors=[]
    saved=copy.deepcopy(checkpoint.get("local_groups",{}))

    def cancelled():
        return stopped.is_set() or bool(cancel_check and cancel_check())

    def send(value):
        while not cancelled():
            try:
                messages.put(value,timeout=.1)
                return
            except queue.Full:
                pass
        raise llm_runtime.TaskStopped("本地分组已取消")

    def produce():
        from . import vision
        try:
            with vision.model_session():
                # 只在既有硬时间边界发布；同一连续拍摄段必须整体聚类完毕。
                from . import grouping_v23
                modern = grouping_v23.active(config)
                segments = [list(range(len(infos)))] if modern else clustering._split_by_time_gaps(infos)
                for segment in segments:
                    if cancelled():
                        raise llm_runtime.TaskStopped("任务已取消")
                    source=[infos[i] for i in segment]
                    identity=hashlib.sha256(json.dumps([config,[(i.path,wire.fingerprint(i)) for i in source]],sort_keys=True).encode()).hexdigest()
                    cached=saved.get(identity)
                    if cached:
                        for i in source:
                            i.quality=copy.deepcopy(cached["qualities"][i.path])
                            i.aesthetic_score=cached["aesthetics"].get(i.path)
                    else:
                        failed=[]
                        for n,i in enumerate(source):
                            if cancelled():
                                raise llm_runtime.TaskStopped("任务已取消")
                            if progress_cb:
                                progress_cb("grouping",n,len(source),"本地特征与技术测量",dict(
                                    progress_only=True, local_phase="features", unit="张", path=i.path))
                            try:
                                selection.enrich(i,config)
                            except OSError:
                                failed.append(i)
                            if progress_cb:
                                progress_cb("grouping",n+1,len(source),"本地特征与技术测量",dict(
                                    progress_only=True, local_phase="features", unit="张", path=i.path))
                        failed_paths={i.path for i in failed}
                        valid=[i for i in source if i.path not in failed_paths]
                        kwargs = dict(selection_config=config, cancel_check=cancelled,
                            progress=lambda done, total, label: progress_cb and progress_cb("grouping", done, max(done, total), label,
                                dict(progress_only=True, local_phase="matching", unit="对"))) if modern else {}
                        protected = []
                        originals_5 = {}
                        if config.get("rated_as_singles") or config.get("rating_policy") == star_rules.ORIGINAL_5:
                            from .rating_decisions_v2 import original_ratings
                            for i in valid:
                                originals = original_ratings(i.path, i.companions)
                                if star_rules.known_stars(originals):
                                    protected.append(i)
                                    if config.get("rating_policy") == star_rules.ORIGINAL_5:
                                        originals_5[i.path] = star_rules.original_record(i.path, originals)
                        protected_paths = {i.path for i in protected}
                        raw_groups = grouper.group_infos([i for i in valid if i.path not in protected_paths],engine="expert",strictness=config["strictness"], **kwargs)
                        raw_groups.extend([[i] for i in protected])
                        limit = config.get("burst_segment_limit", grouping_v23.MAX_SEGMENT_PHOTOS)
                        paths = [[i.path for i in g] for g in grouping_v23.split_long_groups(raw_groups, limit)]
                        cached = saved[identity] = dict(layout=paths, unreadable=[i.path for i in failed], groups=[],
                            qualities={i.path:i.quality for i in source}, aesthetics={i.path:i.aesthetic_score for i in source},
                            originals_5=originals_5)
                        if checkpoint_cb:
                            checkpoint_cb("local_groups", saved)
                    current = cached["groups"]
                    layout = cached.get("layout", [g["images"] for g in current if g.get("best")])
                    if progress_cb:
                        progress_cb("grouping", len(layout), len(layout), "本地相似分组完成", dict(
                            local_phase="grouped", unit="组", groups=layout,
                            found_groups=sum(len(g) > 1 for g in layout)))

                    def publish(result, number, total, restored=False):
                        if progress_cb:
                            progress_cb("picking", number, total, "已恢复本地推荐" if restored else "本地组选优", dict(
                                local_phase="picking", unit="组", group_paths=result["images"],
                                group_size=len(result["images"]), best=result["best"], path=result["best"],
                                runner_up=result.get("runner_up"), selected=result["selected"], pick_reason=result["pick_reason"]))
                        for path in result["images"] if score_scope == "all_images" else result["selected"]:
                            original = cached.get("originals_5", {}).get(path)
                            if original:
                                result["original_5"] = original
                            else:
                                send(path)

                    for number, result in enumerate(current, 1):
                        publish(result, number, max(len(layout), len(current)), restored=True)
                    by_path = {i.path: i for i in source}
                    for number, paths in enumerate(layout[len(current):], len(current) + 1):
                        if cancelled():
                            raise llm_runtime.TaskStopped("任务已取消")
                        if progress_cb:
                            progress_cb("picking", number-1, len(layout), "本地组选优", dict(
                                progress_only=True, local_phase="picking", unit="组"))
                        group = [by_path[p] for p in paths]
                        result = grouping_v23.recommend(group, config, cancelled) if modern else selection.recommend(group, config)
                        current.append(result)
                        # Save the candidate identities before letting the score queue consume them.
                        if checkpoint_cb:
                            checkpoint_cb("local_groups", saved)
                        publish(result, number, len(layout))
                    groups.extend(current)
                    groups.extend(dict(images=[p], best=None, runner_up=None, selected=[],
                        recommendation_status="unknown", pick_reason="本地图片读取失败，等待重新连接磁盘或人工确认", scores={}, losers={})
                        for p in cached.get("unreadable", []))
                if progress_cb:
                    progress_cb("picking", len(groups), len(groups), "本地分组与推荐完成", dict(
                        progress_only=True, local_phase="completed", unit="组"))
        except BaseException as exc:
            errors.append(exc)
        finally:
            stopped.set()
            if local_finished:
                local_finished()

    thread=threading.Thread(target=produce,name="local-recommendations",daemon=True)
    thread.start()
    def poll():
        additions=[]
        while True:
            try:
                additions.append(messages.get_nowait())
            except queue.Empty:
                break
        return additions,stopped.is_set() and messages.empty()
    try:
        scores=score_paths(infos,[],model,config=config,checkpoint=checkpoint,checkpoint_cb=checkpoint_cb,
            progress_cb=progress_cb,control=control,cancel_check=cancel_check,poll_paths=poll,
            granularity=score_granularity,image_side=score_image_side,**unused)
        if errors:
            raise errors[0]
        for group in groups:
            group["scores"]={p:scores[p] for p in group["images"] if p in scores}
            if group.get("original_5"):
                group["scores"][group["best"]] = group["original_5"]
            if config.get("star_mapping") == star_rules.MAIN_ALT and len(group["selected"]) == 2:
                group["best"], group["runner_up"] = star_rules.rank_group(group["scores"], group["selected"])
        return groups
    finally:
        stopped.set()
        thread.join()
