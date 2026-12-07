"""Paper GIAA baseline; experimental protocols are explicitly identified and isolated."""
import copy
import hashlib
import json
import math
import time
import uuid

from . import scoring_pipeline_v42 as wire, scoring_v42, scheduler_v2, llm_runtime

PROTOCOL = "paper-giaa-single-v1"
SOURCE = "https://arxiv.org/html/2403.03594v1#S4"
SYSTEM = """You will be asked to provide an aesthetic evaluation of the image that will be presented to you.
The aesthetic evaluation of the image will be conducted in three levels: 0: low, 1: middle, 2: high.
First, the image will be presented, followed by a question. Provide your answer after the question is presented.
When answering, output only in JSON format. Refrain from outputting anything other than JSON format."""
QUESTION = """Predict the aesthetic evaluation of the image by choosing from three classes (0: low, 1: middle, 2: high) as an integer value (0,1,2), and explain the reason and your confidence level (as a floating-point number ranging from 0 to 1).

Note:
- Answer in English.
- Answer from the perspective of your position.
- Ensure that your output is strictly in JSON format without any additional characters or formatting symbols such as ``` before and after the JSON object.
- Strictly adhere to the example format provided below:
{"reason": "~~~", "prediction": 0, "confidence": 0.5}"""
PROMPT_HASH = hashlib.sha256((SYSTEM + "\n" + QUESTION).encode()).hexdigest()
CHINESE_APPENDIX = """\n\nAfter completing the original evaluation in English, add one final field,
"reason_zh", to the same JSON object. It must be a faithful Simplified
Chinese translation of "reason". Do not add new judgments or revise
reason, prediction, or confidence. Output only the JSON object."""
BILINGUAL_PROMPT_HASH = hashlib.sha256((SYSTEM + "\n" + QUESTION + CHINESE_APPENDIX).encode()).hexdigest()
LEVEL_GUIDANCE = """\nUse these whole-image aesthetic anchors:
0 (low): weak overall visual effect; distracting elements or disconnected relationships substantially reduce the viewing experience.
1 (middle): coherent and readable, with some visual appeal, but relatively ordinary overall organization or expression.
2 (high): clearly engaging overall; subject, composition, light, color, or the captured moment work together effectively.
Judge the visible photograph as a whole. Technical cleanliness alone does not establish high aesthetic quality.
Do not require every technique to be outstanding, invent defects, infer private sentimental value, or force class proportions."""
EXPERIMENTS = {
    "baseline": "B0 · 论文单图三档",
    "level_anchors": "B7 · 明确三档标准",
    "genre": "B1 · 题材提示＋单图三档",
    "bilingual_reason": "B2 · 英文原评判＋末尾中文翻译",
    "grid_2x2": "合批 · 同题材2×2三档",
    "grid_3x3": "合批 · 同题材3×3三档",
    "multi_image": "合批 · 同题材多图三档",
    "chinese": "B3 · 中文任务与理由",
    "chinese_reason": "B3 · 仅中文理由",
    "references": "B4 · 人工参考样片",
    "review": "B5 · 低置信度独立复核一次",
    "four_gates": "B6 · 四门槛五档（独立尺度）",
    "five_grade": "B6 · 整体0—4五档（独立尺度）",
    "dimensions": "B6 · 原2.1题材逐维评分（独立尺度）",
}
GENRE_EXPERIMENTS = {"genre", "grid_2x2", "grid_3x3", "multi_image"}
FIVE_EXPERIMENTS = {"four_gates", "five_grade"}
GENRE_CONTEXT = {
    "general":"Judge the visible integration of the entire photograph.",
    "portrait":"Consider the visible human presence and its relationship to the setting; do not infer identity or intent.",
    "landscape":"Consider spatial relationships, light and the overall visual experience of the scene.",
    "street":"Consider visible gestures, relationships and the captured moment without inventing a story.",
    "wildlife":"Consider the animal's visible behavior, placement and relationship to its environment.",
    "architecture":"Consider form, space, perspective and the expressive use of built structures.",
    "sports":"Consider the captured gesture, spatial organization and visual energy of action.",
    "abstract":"Consider visual form, rhythm and relationships without requiring a recognizable narrative.",
    "commercial":"Consider clear visual communication and the integration of subject, light and setting.",
    "travel":"Consider the specific visual experience of a place without rewarding fame or presumed rarity.",
    "wedding_family":"Consider visible relationships and expression; do not reward presumed private sentimental value.",
    "food":"Consider the visual integration of the food, light, texture and presentation.",
}


def protocol(experiment):
    return PROTOCOL if experiment == "baseline" else "ordinal-experiment-v1:" + experiment


def validate(value, *, five=False, gates=False, bilingual=False):
    fields = {"reason", "prediction", "confidence"} | ({"gates"} if gates else set())
    if not isinstance(value, dict) or set(value) - ({"reason_zh"} if bilingual else set()) != fields:
        raise ValueError("评级必须严格返回约定字段")
    if type(value["prediction"]) is not int or value["prediction"] not in range(5 if five else 3):
        raise ValueError("prediction必须是合法整数；不能用布尔、小数或缺失值替代")
    if not isinstance(value["reason"], str) or not value["reason"].strip():
        raise ValueError("缺少评级理由")
    c = value["confidence"]
    if type(c) not in (int, float) or not math.isfinite(c) or not 0 <= c <= 1:
        raise ValueError("confidence必须是0到1的有限数字")
    if gates:
        gs = value["gates"]
        if not isinstance(gs, list) or len(gs) != 4:
            raise ValueError("四门槛结果缺失")
        for g in gs:
            if (not isinstance(g, dict) or set(g) != {"pass", "evidence"}
                    or type(g["pass"]) is not bool or not isinstance(g["evidence"], str) or not g["evidence"].strip()):
                raise ValueError("每道门槛必须给出通过状态和可见依据")
        passes = [g["pass"] for g in gs]
        if passes != sorted(passes, reverse=True) or value["prediction"] != sum(passes):
            raise ValueError("门槛必须逐级通过，等级须等于连续通过数量")
    # Translation failures must not discard an otherwise valid English rating.
    if bilingual and "reason_zh" in value and (not isinstance(value["reason_zh"], str) or not value["reason_zh"].strip()):
        return {k: v for k, v in value.items() if k != "reason_zh"}
    return value


def valid_record(record):
    from .star_rules import stars_for
    if not isinstance(record, dict) or record.get("score_status") != "scored" or record.get("review_required"):
        return False
    experiment = record.get("experiment_id", "baseline")
    if record.get("scoring_protocol") != protocol(experiment) or experiment not in EXPERIMENTS or experiment == "dimensions":
        return False
    try:
        validate(record["ordinal_result"], five=experiment in FIVE_EXPERIMENTS, gates=experiment == "four_gates",
                 bilingual=experiment == "bilingual_reason")
    except (KeyError, TypeError, ValueError):
        return False
    prediction = record["ordinal_result"]["prediction"]
    return (bool(record.get("evaluation_id")) and record.get("total_score") is None
            and type(record.get("stars")) is int
            and record.get("star_mapping", "123") in {"123", "345", "main_alt"}
            and record["stars"] == stars_for(prediction, record.get("star_mapping", "123"),
                five=experiment in FIVE_EXPERIMENTS, alternate=record.get("same_tier_alternate") is True))


def _json(raw):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ValueError("JSON字段重复：" + k)
            out[k] = v
        return out
    return json.loads(raw, object_pairs_hook=pairs,
                      parse_constant=lambda x: (_ for _ in ()).throw(ValueError("非法JSON数字")))


def request(infos, model, profiles, experiment="baseline", side=512, references=(), *, image_detail=None):
    if type(side) is not int or side not in (256, 384, 512):
        raise ValueError("评分尺寸必须为256、384或512")
    if image_detail not in {None, "low", "auto", "high"}:
        raise ValueError("图像细节参数无效")
    layout = experiment if experiment in {"grid_2x2", "grid_3x3"} else "single"
    manifest, content, image_size, _ = wire.prepare_images(infos, profiles, "observe", side, layout)
    # Baseline input contains only the image, followed by the unmodified question.
    if experiment == "baseline" or experiment in {"bilingual_reason", "level_anchors", "chinese", "chinese_reason", "review", "references", "five_grade", "four_gates"}:
        content = [c for c in content if c["type"] == "image_url"]
    for c in content:
        if c["type"] == "image_url":
            c["image_url"]["detail"] = image_detail or ("low" if experiment in {"baseline", "bilingual_reason"} else "auto")
    question, system = QUESTION, SYSTEM
    if experiment == "level_anchors":
        question += LEVEL_GUIDANCE
    if experiment == "chinese_reason":
        question = question.replace("Answer in English.", "Answer the reason in Chinese.")
    if experiment == "chinese":
        system = "对输入照片进行整体美学评价，分为0低、1中、2高。先看图片再回答问题。只输出JSON。"
        question = ('独立评价这张照片的整体美学水平，返回整数prediction（0低、1中、2高）、'
                    '中文reason和0到1的confidence。只输出JSON：{"reason":"理由","prediction":0,"confidence":0.5}')
    if experiment in GENRE_EXPERIMENTS:
        contexts = [{"photo_id": m["photo_id"], "genre": p["primary"], "context": GENRE_CONTEXT[p["primary"]]}
                    for m, p in zip(manifest, profiles)]
        question += "\nGenre context (interpret the whole photograph; do not reward mere genre membership): " + json.dumps(contexts, ensure_ascii=False)
    if experiment == "references":
        if not references:
            raise ValueError("参考样片评级需要人工标注的独立参考集")
        from pathlib import Path
        if {Path(r["path"]).resolve() for r in references} & {Path(i.path).resolve() for i in infos}:
            raise ValueError("目标照片不能同时作为已标注参考样片")
        reference_content = []
        from .grouper import ImageInfo
        for r in references:
            preview = wire.prepare_images([ImageInfo(path=r["path"], phash="")], [profiles[0]], "observe", side, "single")[1]
            reference_content += [dict(type="text", text="Reference label=" + str(r["prediction"]))] + [c for c in preview if c["type"] == "image_url"]
        content = reference_content + [dict(type="text", text="Target image (rate only this image):")] + content
        question += "\nUse the labeled references as aesthetic anchors; evaluate only the target, never copy their content."
    if experiment in FIVE_EXPERIMENTS:
        system = "Evaluate each photograph independently by visible aesthetic quality. Output only JSON."
        question = ('Assign prediction 0=poor, 1=ordinary record, 2=competent and pleasing, 3=excellent, 4=exceptional. '
                    'Do not force a distribution. Give reason with visible evidence and confidence 0..1. '
                    'Return exactly {"reason":"...","prediction":0,"confidence":0.5}.')
        if experiment == "four_gates":
            question += ('\nEvaluate four sequential gates: (1) legible coherent visual core, (2) pleasing organized composition/light, '
                         '(3) distinctive expressive impact, (4) exceptional sustained integration. Each higher gate requires all earlier gates. '
                         'Add gates:[{pass:boolean,evidence:string}, ...] in that order. prediction equals consecutive passed gates (0..4).')
    if len(infos) > 1:
        question += ('\nEvaluate every manifest photo independently, not comparatively; preserve photo_id and grid position. '
                     'Do not rank or enforce grade proportions. Return {"results":[{"photo_id":"...","reason":"...",'
                     '"prediction":0,"confidence":0.5}]}. Manifest: ' + json.dumps(manifest))
    if experiment == "bilingual_reason":
        question += CHINESE_APPENDIX
    # Reference payloads use exactly the same image-detail setting as the target.
    detail = image_detail or ("low" if experiment in {"baseline", "bilingual_reason"} else "auto")
    for c in content:
        if c["type"] == "image_url":
            c["image_url"]["detail"] = detail
    llm_runtime.LOCAL.statistics_phase = "observe"
    llm_runtime.LOCAL.statistics_image_side = side
    llm_runtime.LOCAL.statistics_image_layout = layout if experiment != "multi_image" else "separate_images"
    llm_runtime.LOCAL.statistics_image_size = image_size
    llm_runtime.LOCAL.statistics_image_count = len(infos)
    response = wire.judge._chat_once_request(wire.judge._client(), model,
        [dict(role="system", content=system), dict(role="user", content=content + [dict(type="text", text=question)])],
        base_max_tokens=max(1024, 600 * len(infos)), request_timeout=120, task_type="observation_v42", defer_rate_limit=True)
    meta = dict(getattr(llm_runtime.LOCAL, "last_response", {}), model=model, image_side=side,
                image_layout=llm_runtime.LOCAL.statistics_image_layout, image_size=image_size,
                image_count=len(infos), image_detail=detail,
                image_payload_count=sum(c["type"] == "image_url" for c in content),
                scoring_protocol=protocol(experiment), experiment_id=experiment,
                prompt_hash=BILINGUAL_PROMPT_HASH if experiment == "bilingual_reason" else PROMPT_HASH,
                actual_prompt_hash=hashlib.sha256((system + question).encode()).hexdigest())
    raw = response.choices[0].message.content if getattr(response, "choices", []) else None
    audit = dict(meta=meta, manifest=manifest, raw_response=raw)
    try:
        if not isinstance(raw, str) or response.choices[0].finish_reason != "stop":
            raise ValueError("评级响应为空、拒绝或截断")
        payload = _json(raw)
        if len(infos) == 1:
            return {manifest[0]["photo_id"]: validate(payload, five=experiment in FIVE_EXPERIMENTS, gates=experiment == "four_gates",
                                                   bilingual=experiment == "bilingual_reason")}, meta
        if not isinstance(payload, dict) or set(payload) != {"results"} or not isinstance(payload["results"], list):
            raise ValueError("合批评级结构错误")
        ids = [m["photo_id"] for m in manifest]
        if any(not isinstance(r, dict) or r.get("photo_id") not in ids for r in payload["results"]):
            raise ValueError("合批返回了未知照片")
        values = {}
        for pid in ids:
            try:
                rows = [r for r in payload["results"] if r.get("photo_id") == pid]
                if len(rows) != 1:
                    raise ValueError("合批遗漏或重复照片")
                values[pid] = validate({k:v for k,v in rows[0].items() if k != "photo_id"}, bilingual=experiment == "bilingual_reason")
            except ValueError as exc:
                values[pid] = exc
        return values, meta
    except Exception as exc:
        audit["error"] = wire.judge.safe_error(exc)
        raise
    finally:
        try:
            wire.atomic(wire.DATA / "logs/ordinal_contract" / (uuid.uuid4().hex + ".json"), audit)
        except OSError:
            import logging
            logging.getLogger(__name__).warning("评级审计日志未保存，保留原请求结果")


def score_paths(infos, paths, model, *, config, checkpoint=None, checkpoint_cb=None, progress_cb=None,
                control=None, cancel_check=None, image_side=512, poll_paths=None, workers=None, **unused):
    from .star_rules import stars_for
    experiment = config.get("experiment_id", "baseline")
    if type(image_side) is not int or image_side not in (256, 384, 512):
        raise ValueError("评分尺寸必须为256、384或512")
    proto = protocol(experiment)
    states = copy.deepcopy((checkpoint or {}).get("v42_stages", {}))
    by_path = {i.path:i for i in infos}
    targets, results = [], {}
    # A model switch changes only pending work; completed observations keep provenance.
    prompt_hash = BILINGUAL_PROMPT_HASH if experiment == "bilingual_reason" else PROMPT_HASH
    observation_config = {k:v for k,v in config.items() if k not in {
        "star_mapping", "rating_policy", "archive_layout", "rated_as_singles", "burst_segment_limit"}}
    if observation_config.get("file_check_mode") == "content":
        observation_config.pop("file_check_mode")
    settings_hash = hashlib.sha256(json.dumps([proto, prompt_hash, image_side, observation_config], sort_keys=True).encode()).hexdigest()

    def commit():
        if checkpoint_cb:
            values = dict(v42_targets=targets, v42_image_settings=dict(scoring_protocol=proto,
                experiment_id=experiment, image_side=image_side,
                granularity=experiment if experiment.startswith("grid_") else "single"))
            batch = getattr(checkpoint_cb, "batch", None)
            if batch:
                batch({**values, "v42_stages": states})
                return
            for key, value in values.items():
                checkpoint_cb(key, value)
            checkpoint_cb("v42_stages", states)

    def report(path=None):
        if not progress_cb:
            return
        detail = dict(progress_only=True, scoring_progress=dict(targets=len(targets), processed=len(results),
            scored=sum(valid_record(r) for r in results.values()), classified=0, provisional=0,
            retrying=sum(bool(states[p].get("retry_due_at")) and p not in results for p in targets), waiting_source=0,
            classification_required=experiment in GENRE_EXPERIMENTS, scoring_protocol=proto))
        if path:
            detail.update(results.get(path) or dict(score_status="analyzing", total_score=None, stars=None, scoring_protocol=proto))
            detail.update(path=path, name=path.rsplit("/",1)[-1], photo_id=scoring_v42.photo_id(path))
            detail["original_stars"] = states[path].get("original_stars")
            detail.pop("progress_only", None)
        progress_cb("scoring", len(results), len(targets), f"整体评级 {len(results)}/{len(targets)} · 低／中／高" if experiment not in FIVE_EXPERIMENTS else f"五档评级 {len(results)}/{len(targets)}", detail)

    def exhausted(state, phase):
        limit = (control.rate_limit_retries if control else 5) if state.get("transient_error") else 2
        return bool(limit or not state.get("transient_error")) and state["attempts"].get(phase, 0) >= limit+1

    def initialize(path):
        if path not in by_path or path in targets:
            return []
        targets.append(path)
        identity = hashlib.sha256(json.dumps([settings_hash, wire.fingerprint(by_path[path])], sort_keys=True).encode()).hexdigest()
        if states.get(path, {}).get("identity") != identity:
            states[path] = dict(identity=identity, evaluation_id=uuid.uuid4().hex, attempts={}, request_meta=[], rounds=[], profile=None)
        s = states[path]
        if "original_ratings" not in s:
            from .rating_decisions_v2 import original_ratings
            s["original_ratings"] = original_ratings(path, by_path[path].companions)
        if "original_stars" not in s:
            s["original_stars"] = max((v or 0 for v in s["original_ratings"].values()), default=0)
        if valid_record(s.get("result")):
            record = copy.deepcopy(s["result"])
            prediction = record["ordinal_result"]["prediction"]
            record["star_mapping"] = config.get("star_mapping", "123")
            record["original_stars"] = s["original_stars"]
            record["original_ratings"] = dict(s["original_ratings"])
            record.pop("same_tier_alternate", None)
            record["stars"] = stars_for(prediction, record["star_mapping"], five=experiment in FIVE_EXPERIMENTS)
            s["result"] = record
            results[path] = record
            report(path)
            return []
        phase = "classify" if experiment in GENRE_EXPERIMENTS and not s.get("profile") else "observe"
        if exhausted(s, phase):
            return complete(path, error=s.get("last_error", "本项重试预算已用尽"))
        return [(path, phase)]

    def complete(path, value=None, error=None):
        s = states[path]
        record = dict(photo_id=scoring_v42.photo_id(path), evaluation_id=s["evaluation_id"], scoring_protocol=proto,
            experiment_id=experiment, rubric_version=proto, total_score=None, final_score=None, stars=None,
            review_required=bool(error), score_status="failed" if error else "scored", status="failed" if error else "final",
            reason=error or value["reason"], model=s.get("model", model), source_hash=wire.fingerprint(by_path[path]),
            request_meta=copy.deepcopy(s["request_meta"]), config_hash=settings_hash, prompt_hash=prompt_hash,
            image_side=image_side, candidate_memberships=[], ranking_scope="absolute", rounds=copy.deepcopy(s["rounds"]),
            original_stars=s.get("original_stars"), original_ratings=dict(s.get("original_ratings", {})),
            connection_id=s.get("connection_id"),
            connection_name=(s.get("request_meta") or [{}])[-1].get("connection_name"))
        if not error:
            prediction = value["prediction"]
            record.update(ordinal_result=copy.deepcopy(value), prediction=prediction, confidence=value["confidence"],
                          star_mapping=config.get("star_mapping", "123"),
                          stars=stars_for(prediction, config.get("star_mapping", "123"), five=experiment in FIVE_EXPERIMENTS),
                          aesthetic_level=("poor", "ordinary", "pleasing", "excellent", "exceptional")[prediction]
                          if experiment in FIVE_EXPERIMENTS else ("low", "middle", "high")[prediction])
            if experiment == "bilingual_reason" and isinstance(value.get("reason_zh"), str) and value["reason_zh"].strip():
                record["reason_zh"] = value["reason_zh"]
            if experiment == "review" and len(s["rounds"]) > 1 and s["rounds"][0]["prediction"] != prediction:
                record.update(review_required=True, score_status="disputed", status="disputed", candidate_memberships=["disputed"])
        if s.get("profile"):
            record.update(wire.genre_fields(s["profile"]))
        s["result"] = record
        results[path] = record
        commit()
        report(path)
        return []

    def work_batch(items):
        phase = items[0][1]
        request_config = wire.judge.active_config()
        current_model = request_config["model"] if request_config.get("connection_id") else control.model if control else model
        generation = control.generation if control else 0
        for path, _ in items:
            report(path)
        try:
            images = [by_path[p] for p,_ in items]
            if phase == "classify":
                llm_runtime.LOCAL.statistics_phase = "classify"
                values, meta = wire.request_batch(images, current_model, "classify", [None]*len(images),
                                                 side=states[items[0][0]].get("classification_side",256), granularity="single")
            else:
                profiles = [states[p].get("profile") or dict(profile_id="general", primary="general", tags=[]) for p,_ in items]
                detail_kw = {"image_detail": config["image_detail"]} if "image_detail" in config else {}
                values, meta = request(images, current_model, profiles, experiment, image_side, config.get("references", []), **detail_kw)
            if control and generation != control.generation:
                return [dict(changed=True) for _ in items]
            return [dict(value=values[scoring_v42.photo_id(p)], meta={**meta, "model":current_model, "phase":phase}) for p,_ in items]
        except (ValueError, wire.contract.ContractError, wire.judge.ImageSizeTooSmallError) as exc:
            return [dict(value=exc, invalid=True) for _ in items]

    def advance(item, outcome):
        path, phase = item
        s = states[path]
        if isinstance(outcome, dict) and outcome.get("changed"):
            return [item]
        value = outcome.get("value") if isinstance(outcome, dict) else outcome
        if isinstance(value, BaseException):
            s["attempts"][phase] = s["attempts"].get(phase, 0) + 1
            s["last_error"] = wire.judge.safe_error(value)
            s["transient_error"] = isinstance(value, wire.judge.RateLimitError) or bool(getattr(value, "transient", False))
            if not s["transient_error"]:
                s["single_only"] = True
            if isinstance(value, wire.judge.ImageSizeTooSmallError) and phase == "classify":
                s["classification_side"] = min(512, s.get("classification_side",256)*2)
            if exhausted(s, phase):
                s.pop("retry_due_at", None)
                return complete(path, error=s["last_error"])
            attempt = s["attempts"][phase]
            delay = wire.judge.retry_delay(attempt-1, value, base=min(120, 2**min(attempt, 7)))
            s["retry_due_at"] = time.time()+delay
            s.pop("retry_at", None)
            commit()
            report()
            return [item]
        s.pop("retry_at", None)
        s.pop("retry_due_at", None)
        s.pop("transient_error", None)
        s["request_meta"].append(outcome["meta"])
        s["model"] = outcome["meta"]["model"]
        s["connection_id"] = outcome["meta"].get("connection_id")
        if phase == "classify":
            s["profile"] = scoring_v42.route(value, reviewed=True)
            s["classification"] = value
            commit()
            return [(path,"observe")]
        s["rounds"].append(value)
        if experiment == "review" and value["confidence"] < .6 and len(s["rounds"]) == 1:
            commit()
            return [item]
        return complete(path, value)

    def poll():
        additions, done = poll_paths()
        return [item for path in additions for item in initialize(path)], done

    initial = [item for path in paths for item in initialize(path)]
    commit()
    def ready_at(item):
        state = states[item[0]]
        due = state.get("retry_due_at")
        if due:
            return time.monotonic()+max(0, due-time.time())
        # 旧断点保存的是单调时钟，重启系统后不能沿用绝对值。
        return min(state.get("retry_at", 0), time.monotonic()+8)

    scheduler_v2.run(initial, lambda item:None, advance, model=model, control=control, cancel_check=cancel_check,
        workers=workers, batch_work=work_batch, poll_items=poll if poll_paths else None,
        batch_limit=lambda item:1 if item[1] == "classify" or states[item[0]].get("single_only") else
            {"grid_2x2":4, "grid_3x3":9, "multi_image":4}.get(experiment,1),
        batch_key=lambda item:(item[1], (states[item[0]].get("profile") or {}).get("profile_id"), bool(states[item[0]].get("single_only"))),
        key_fn=lambda item:(proto, states[item[0]]["identity"], states[item[0]]["evaluation_id"], item[1], len(states[item[0]]["rounds"])),
        ready_at_fn=ready_at, batch_wait=.5, defer_transient=True,
        retry_fn=lambda item:states[item[0]]["attempts"].get(item[1], 0),
        request_context_fn=lambda items:dict(protocol=proto, experiment=experiment, phase=items[0][1],
            image_side=image_side if items[0][1] != "classify" else states[items[0][0]].get("classification_side",256),
            image_detail=config.get("image_detail"), image_count=len(items)))
    commit()
    return results
