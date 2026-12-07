"""任务独立的本地选片参数；缺失的测量不充当中等质量。"""
import math
import copy
from .image_work import bounded, budget

VERSION = "local-art-v2.1"
KEYS = ("sharpness", "aesthetic", "face", "exposure")
PRESETS = {
    "balanced": (40, 25, 20, 15), "sharp": (70, 10, 10, 10),
    "aesthetic": (20, 60, 10, 10), "portrait": (25, 15, 50, 10),
    "light": (75, 0, 0, 25),
}


def normalize(value=None, engine="fast"):
    value = value or {}
    if not isinstance(value, dict):
        raise ValueError("选片参数需要对象")
    preset = value.get("preset", "light" if engine == "fast" else "balanced")
    if preset not in {*PRESETS, "custom"}:
        raise ValueError("未知选片预设")
    raw = value.get("weights", {}) if preset == "custom" else dict(zip(KEYS, PRESETS[preset]))
    if not isinstance(raw, dict):
        raise ValueError("选片权重需要对象")
    weights = {}
    for key in KEYS:
        v = raw.get(key, 0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 100:
            raise ValueError("选片权重必须为0～100的有限数值")
        weights[key] = float(v)
    if not sum(weights.values()):
        raise ValueError("至少一个选片权重需要大于0")
    strictness = value.get("strictness", "standard")
    review = value.get("review", "format_only")
    if strictness not in {"loose", "standard", "strict"} or review not in {"format_only", "anomalies"}:
        raise ValueError("分组严格度或复核方式无效")
    from . import file_checks
    result = dict(file_check_mode=file_checks.saved(value, default=file_checks.DEFAULT_MODE), version=VERSION, preset=preset, strictness=strictness, review=review,
                  weights={k: v / sum(weights.values()) for k, v in weights.items()})
    for key, allowed in (("star_mapping", {"123", "345", "main_alt"}), ("rating_policy", {"preserve_manual", "use_ai", "original_5"}),
                         ("archive_layout", {"levels_0123"})):
        if key in value:
            if not isinstance(value[key], str) or value[key] not in allowed:
                raise ValueError("星级或归档设置无效")
            result[key] = value[key]
    if "rated_as_singles" in value:
        if type(value["rated_as_singles"]) is not bool:
            raise ValueError("已有星级独照选项无效")
        result["rated_as_singles"] = value["rated_as_singles"]
    if "burst_segment_limit" in value:
        limit = value["burst_segment_limit"]
        if type(limit) is not int or limit not in {3, 5, 12}:
            raise ValueError("长连拍每段请选择 3、5 或 12 张")
        result["burst_segment_limit"] = limit
    if "grouping_protocol" in value:
        from .grouping_v23 import PROTOCOL
        if value["grouping_protocol"] != PROTOCOL:
            raise ValueError("未知本地分组协议")
        result["grouping_protocol"] = PROTOCOL
    if "scoring_protocol" in value or "experiment_id" in value:
        from .scoring_ordinal import PROTOCOL, EXPERIMENTS
        if value.get("scoring_protocol", PROTOCOL) != PROTOCOL or value.get("experiment_id", "baseline") not in EXPERIMENTS:
            raise ValueError("无法识别所选评级方法，请重新选择")
        result.update(scoring_protocol=PROTOCOL, experiment_id=value.get("experiment_id", "baseline"))
        if "image_detail" in value:
            if value["image_detail"] not in {"low", "auto", "high"}:
                raise ValueError("图像细节参数无效")
            result["image_detail"] = value["image_detail"]
        if result["experiment_id"] == "references":
            from pathlib import Path
            refs = value.get("references", [])
            if not isinstance(refs, list) or not 1 <= len(refs) <= 6:
                raise ValueError("参考样片评级需要1至6张人工标注图片")
            for r in refs:
                if (not isinstance(r, dict) or set(r) != {"path", "prediction"} or not isinstance(r["path"], str)
                        or not Path(r["path"]).is_file() or type(r["prediction"]) is not int or r["prediction"] not in range(3)):
                    raise ValueError("参考样片需要有效图片路径和人工0/1/2标签")
            result["references"] = copy.deepcopy(refs)
    return result


def effective(weights, values):
    available = {k: w for k, w in weights.items() if w > 0 and values.get(k) is not None}
    total = sum(available.values())
    return {k: w / total for k, w in available.items()} if total else {}


def measured(info, config):
    q = info.quality or {}
    local = q.get("local_measurement") or {}
    lap = local.get("laplacian_variance")
    # 这些是未校准的测量映射；低纹理不能直接证明失焦，交给补测/兜底。
    sharp = min(10., max(0., 2.5 * math.log10(1 + lap))) if lap is not None and not local.get("needs_review") else None
    exposure = None
    if local:
        clip = max(local["highlight_clip_fraction"], local["shadow_clip_fraction"])
        exposure = max(0., 10 - 10 * clip)
    faces = q.get("faces_detail") or []
    eye = q.get("eyes_open_score")
    face = None
    if faces and eye is not None:
        face = min(10., max(0., eye / .25 * 10))
    values = dict(sharpness=sharp, exposure=exposure, face=face,
                  aesthetic=getattr(info, "aesthetic_score", None))
    weights = effective(config["weights"], values)
    recommendation = sum(values[k] * w for k, w in weights.items()) if weights else None
    technical_weights = effective({k: w for k, w in config["weights"].items() if k != "aesthetic"}, values)
    uncertain = any(config["weights"][k] > 0 and values[k] is None for k in ("sharpness", "exposure"))
    # 无脸时人脸项不适用；仅人脸/美学预设且无可用技术测量也须明确兜底。
    fallback = uncertain or not technical_weights or bool(q.get("face_count") and config["weights"]["face"] > 0 and face is None)
    execution = 5. if fallback else sum(values[k] * w for k, w in technical_weights.items())
    noise = local.get("noise_residual_mad")
    interference = 5. if fallback or noise is None else max(0., min(10., 10 - noise / 3))
    return dict(values=values, effective_weights=weights, recommendation=recommendation,
                technical_weights=technical_weights, D9=execution, D10=interference,
                technical_score=.6 * execution + .4 * interference,
                fallback=fallback, measurement=local,
                note="本地补测后仍不确定，技术部分按5/10规则兜底" if fallback else "本地技术测量，未经人工校准")


def recommend(group, config):
    from . import grouping_v23
    if grouping_v23.active(config):
        return grouping_v23.recommend(group, config)
    ranked = [(info, measured(info, config)) for info in group]
    valid = [(info, result) for info, result in ranked if result["recommendation"] is not None]
    valid.sort(key=lambda item: (-item[1]["recommendation"], item[0].path))
    if len(group) == 1:
        chosen = [group[0].path]
    else:
        # Missing local measures are not scores; readable photos can still receive an API rating.
        ordered = [info.path for info, _ in valid]
        measured_paths = set(ordered)
        ordered.extend(sorted(info.path for info in group if info.path not in measured_paths))
        chosen = list(dict.fromkeys(ordered))[:2]
    return dict(images=[i.path for i in group], best=chosen[0] if chosen else None,
                runner_up=chosen[1] if len(chosen) > 1 else None, selected=chosen,
                recommendation_status="single" if len(group) == 1 else "recommended" if chosen else "unknown",
                pick_reason=("本地组选优：首选与次选分别评级" if len(valid) >= 2 else
                             "有效本地测量不足，未测候选按固定顺序补足") if len(group) > 1 else "独照直接进入评级",
                local_results={info.path: result for info, result in ranked}, scores={}, losers={})


@bounded('local_features')
def enrich(info, config, *, expert=True, cancel_check=None):
    from . import file_checks
    info.file_check_mode = file_checks.saved(config)
    file_checks.bind(info.file_check_mode)
    from . import grouper, photo_cache
    from .grouping_v23 import active
    modern = active(config)
    signature = dict(version="local-features-2", expert=bool(expert or modern),
        aesthetic=not modern and config["weights"]["aesthetic"] > 0,
        face=modern or config["weights"]["face"] > 0)
    cached = photo_cache.lookup(info.path, info.companions)
    data = (cached or {}).get("info") or {}
    previous = (data.get("quality") or {}).get("feature_cache") or {}
    if (previous.get("version") == signature["version"]
            and (not signature["expert"] or data.get("dinov2") is not None and len(data["dinov2"]) > 0)
            and all(not signature[k] or previous.get(k) for k in ("expert", "aesthetic", "face"))):
        saved = grouper.ImageInfo(**data)
        with budget('local_features_hit'):
            pass
        for field in ("quality", "dinov2", "aesthetic_score", "face_embeddings"):
            setattr(info, field, copy.deepcopy(getattr(saved, field)))
        info.quality["selection_result"] = measured(info, config)
        return info
    if expert or signature["aesthetic"] or signature["face"]:
        from . import vision
        local_config = copy.deepcopy(config)
        if modern:
            local_config["weights"].update(aesthetic=0, face=1)
        # G6：取消须能打断本地推理（补评 R25），否则要等本地视觉进程返回（最长 180 秒）
        extra = {"cancel_check": cancel_check} if cancel_check is not None else {}  # 未给取消检查时调用方式与 G5 相同
        saved = vision.enrich_isolated(info, local_config, expert=signature["expert"], **extra)
        for field in ("quality", "dinov2", "aesthetic_score", "face_embeddings"):
            setattr(info, field, getattr(saved, field))
    else:
        _enrich_local(info, config, expert=expert)
    info.quality["feature_cache"] = signature
    from dataclasses import asdict
    photo_cache.ensure(info.path, info.companions, info=asdict(info))
    return info


def _enrich_local(info, config, *, expert=True):
    from . import file_checks
    info.file_check_mode = file_checks.saved(config)
    file_checks.bind(info.file_check_mode)
    from . import grouper, local_technical, quality, vision
    from PIL import ImageOps
    from . import photo_cache
    cached = photo_cache.lookup(info.path, info.companions)
    if not cached:
        from dataclasses import asdict
        photo_cache.ensure(info.path, info.companions, info=asdict(info))
    image = grouper._load_image_for_analysis(info.path, info.companions, prefer_cache=True)
    img = None
    oriented = None
    try:
        oriented = ImageOps.exif_transpose(image)
        img = oriented.convert("RGB")
        img.thumbnail((2048, 2048))
        info.quality = copy.deepcopy(info.quality or {})
        measurement = local_technical.analyze(img)
        if measurement["needs_review"]:
            # 再测原始缓存的局部，不能以API上传缩略图代替。
            w, h = img.size
            detail = img.crop((w//4, h//4, 3*w//4, 3*h//4))
            try:
                second = local_technical.analyze(detail)
                measurement["remeasurement"] = second
                # 只有两次均支持可观察清晰度才采用，冲突保留不确定。
            finally:
                detail.close()
        info.quality["local_measurement"] = measurement
        if expert:
            info.dinov2 = vision.extract_dinov2(img)
        if config["weights"]["aesthetic"] > 0:
            info.aesthetic_score = vision.extract_aesthetic_score(img)
        if config["weights"]["face"] > 0:
            faces = vision.extract_faces(img)
            info.face_embeddings = [f["embedding"] for f in faces]
            signals = quality._face_signals_from_data(faces, img)
            info.quality.update(signals)
        info.quality["selection_result"] = measured(info, config)
        return info
    finally:
        if img is not None:
            img.close()
        if oriented is not None and oriented is not image:
            oriented.close()
        image.close()
