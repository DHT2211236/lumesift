"""v4.2.1 确定性计分；独立观察保留原文，合并只发生在程序侧。"""
import copy
import hashlib
import json
import math
import statistics
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from .scoring_contracts_v42 import DIMENSIONS, GENRES

VERSION = "photo_checks_v4_2_1-product1"
RESOURCE = Path(__file__).parent / "resources" / "scoring_v42"
PROMPT_TEXT = (RESOURCE / "photo_scoring_v4_2_api_prompts.md").read_text(encoding="utf-8")
PROMPT_HASH = hashlib.sha256(PROMPT_TEXT.encode()).hexdigest()
WEIGHTS = dict(zip(GENRES, (
    (9,8,14,15,8,8,9,9,6,4,6,4), (10,8,20,14,6,6,9,7,6,4,6,4),
    (8,8,9,16,13,9,11,9,6,4,4,3), (10,13,22,13,5,8,5,5,6,4,6,3),
    (10,12,19,14,9,5,8,6,6,4,4,3), (8,6,6,20,17,12,8,6,6,4,4,3),
    (11,10,23,14,6,8,6,5,6,4,4,3), (7,7,9,15,8,12,7,9,6,4,11,5),
    (12,14,8,16,7,6,11,8,6,4,4,4), (10,14,17,13,10,7,7,6,6,4,3,3),
    (10,12,24,13,6,6,6,5,6,4,4,4), (11,13,9,16,7,7,11,8,6,4,4,4))))
LABELS = dict(zip(DIMENSIONS, ("视觉重心与层级", "内容价值与关系", "表达、瞬间与情绪", "构图与边界",
    "空间与图底关系", "视觉引导与节奏", "光线表现", "影调与氛围", "对焦、运动与曝光执行",
    "色彩/灰阶与成像干扰", "视角与视觉发现", "整体处理一致性")))
D = lambda v: Decimal(str(v))
VALUES = {"y": D(1), "p": D(.5), "n": D(0)}
PENALTIES = {"minor": D(.5), "moderate": D(1.5), "severe": D(3)}


def displayed(value):
    return float(D(value).quantize(D("0.1"), rounding=ROUND_HALF_UP))


def stars(value):
    value = displayed(value)
    return 4 if value >= 80 else 3 if value >= 65 else 2 if value >= 50 else 1


def photo_id(path):
    from .source_relocation import logical
    return hashlib.sha256(logical(str(Path(path).resolve())).encode()).hexdigest()[:24]


def route(classified, reviewed=False, override=""):
    def make(primary="general", secondary=None, kind="single", reason="", status="ready"):
        ratio = .75 if kind == "primary_led" else .5 if kind == "balanced" else 1
        if kind == "balanced":
            primary, secondary = sorted((primary, secondary))
        ident = primary if not secondary else f"{primary}_{secondary}_{int(ratio * 100)}"
        return dict(primary=primary, secondary=secondary, blend_kind=kind, blend_ratio=ratio,
                    profile_id=ident, classification_status=status, route_reason=reason)
    if override in GENRES:
        return make(override, reason="用户明确指定题材")
    cs = classified["candidates"]
    scores = [sum(c[x] for x in ("subject_support", "structure_support", "expression_support")) for c in cs]
    relation = classified["relation"]
    mixed = relation in {"primary_led", "balanced"}
    limited = classified["visibility"] != "adequate" or classified["needs_detail"]
    needs = limited or relation == "uncertain" or scores[0] <= 3 or scores != sorted(scores, reverse=True)
    needs |= (not mixed and len(scores) > 1 and scores[0] - scores[1] <= 1)
    needs |= mixed and (len(scores) < 2 or min(scores[:2]) < 4 or not classified["secondary_relation_evidence"])
    needs |= relation == "primary_led" and len(scores) > 1 and scores[0] == scores[1]
    if needs:
        return make(reason="分类观察受限或归属冲突", status="unresolved" if reviewed and limited else "ready" if reviewed else "needs_review")
    if len(scores) == 3 and scores[2] >= 4 and scores[2] >= scores[1]:
        return make(reason="三个候选均参与核心，使用通用标准")
    return make(cs[0]["genre"], cs[1]["genre"] if mixed else None,
                relation if mixed else "single", "可见关系支持分类")


def weights(profile):
    a = D(profile["blend_ratio"])
    primary = WEIGHTS[profile["primary"]]
    secondary = WEIGHTS[profile["secondary"]] if profile["secondary"] else primary
    return {d: a * D(p) + (1-a) * D(s) for d, p, s in zip(DIMENSIONS, primary, secondary)}


def correction_allowed(issue):
    c = issue.get("correction")
    if not c or issue["severity"] != "minor" or c["preserves_core"] is not True or not c["evidence_ids"]:
        return False
    compatible = {"global_exposure": {"exposure"}, "white_balance": {"color"},
                  "small_crop": {"edge", "clutter"}, "minor_rotation": {"perspective"}}
    if issue["kind"] not in compatible[c["operation"]]:
        return False
    if c["operation"] in {"small_crop", "minor_rotation"}:
        if c["retained_area_ratio"] < .9 or abs(c["rotation_degrees"] or 0) > 2:
            return False
    return True


def calculate(observation, profile, *, coefficients=None):
    w = weights(profile)
    penalties = {d: D(0) for d in DIMENSIONS}
    discounts = {d: D(0) for d in DIMENSIONS}
    effective = {}
    seen = set()
    for issue in observation["issues"]:
        if issue["issue_id"] in seen:
            continue
        seen.add(issue["issue_id"])
        dim = issue["owner_dimension"]
        penalty = PENALTIES[issue["severity"]]
        discount = D(.25) if profile.get("allow_tolerance", True) and correction_allowed(issue) and discounts[dim] == 0 else D(0)
        penalties[dim] += penalty
        discounts[dim] += discount
        effective[issue["issue_id"]] = {"dimension": dim, "base": float(penalty), "allowed": float(penalty-discount)}
    current, allowed, upper = {}, {}, {}
    unknown = False
    for item in observation["dimensions"]:
        dim = item["id"]
        base, high = D(6), D(6)
        for key, multiplier in (("Q1", D(1.2)), ("Q2", D(1.2)), ("R", D(1.6))):
            state = item[key]["state"]
            if coefficients is not None:
                value = coefficients[(dim, key)]
            else:
                value = VALUES.get(state)
            if value is None:
                unknown = True
            base += multiplier * (value if value is not None else D(0))
            high += multiplier * (value if value is not None else D(1))
        p = min(D(6), penalties[dim])
        pa = min(D(6), max(D(0), penalties[dim]-discounts[dim]))
        current[dim] = max(D(0), min(D(10), base-p))
        allowed[dim] = max(D(0), min(D(10), base-pa))
        upper[dim] = max(D(0), min(D(10), high-pa))
    total = lambda ds: sum(w[d]*ds[d]/10 for d in DIMENSIONS)
    tc, ta = total(current), total(allowed)
    credit = ta-tc
    k = min(D(1), 1/credit) if credit else D(1)
    final = {d: current[d]+k*(allowed[d]-current[d]) for d in DIMENSIONS}
    precise = total(final)
    for value in effective.values():
        value["effective"] = float(D(value["base"])-k*(D(value["base"])-D(value["allowed"])))
    return {"raw_score": None if unknown else float(precise),
            "display_score": None if unknown else displayed(precise),
            "raw_dimension_scores": {d: float(final[d]) for d in DIMENSIONS},
            "current_score": float(tc), "tolerance_credit": float(min(credit, D(1))),
            "effective_issue_penalties": effective,
            "score_range": [displayed(precise), displayed(total(upper))] if unknown else None}


def best_k(n):
    return min(n, 20, max(1, math.ceil(.05*n))) if n else 0


def review_reasons(record, top_ids=()):
    reasons = []
    number = record.get("provisional_score")
    if number is None or record.get("genre_conflict"):
        reasons.append("观察受限或题材异议")
    if number is not None and displayed(number) >= 82:
        reasons.append("精品及门槛复核")
    if record["photo_id"] in top_ids:
        reasons.append("首轮本批最佳复核")
    if int(hashlib.sha256(record["photo_id"].encode()).hexdigest()[:8], 16) % 100 < 5:
        reasons.append("固定抽查")
    return reasons


def _issue_key(issue, observation):
    evidence = {e["id"]: e for e in observation["observations"]}
    # 不以相似词强行认定同一缺陷；描述无法可靠匹配时保留争议。
    visible = sorted((json.dumps(evidence[e]["region"], ensure_ascii=False), evidence[e]["description"].strip())
                     for e in issue["evidence_ids"])
    return (issue["owner_dimension"], issue["kind"], tuple(visible))


def merge(rounds, profile):
    calculated = [calculate(x, profile) for x in rounds]
    conflicts = []
    if any(x["genre_fit"]["status"] != "consistent" for x in rounds):
        conflicts.append("题材核查有异议")
    known = [x["raw_score"] for x in calculated if x["raw_score"] is not None]
    if len(known) < 2:
        conflicts.append("可观察轮次不足")
    elif (max(known)-min(known) > 3 if len(rounds) == 2 else min(b-a for a, b in zip(sorted(known), sorted(known)[1:])) > 3):
        conflicts.append("独立评分差异超过3分")
    if len(rounds) == 2 and any(abs(calculated[0]["raw_dimension_scores"][d]-calculated[1]["raw_dimension_scores"][d]) > 2 for d in DIMENSIONS):
        conflicts.append("单维差异超过2分")
    coefficients = {}
    for d in DIMENSIONS:
        for key in ("Q1", "Q2", "R"):
            vals = [VALUES[item[key]["state"]] for obs in rounds for item in obs["dimensions"]
                    if item["id"] == d and item[key]["state"] != "u"]
            coefficients[(d, key)] = statistics.median(vals) if len(vals) >= 2 else None
            if len(vals) < 2:
                conflicts.append(f"{d}/{key}仍无法观察")
    merged = copy.deepcopy(rounds[0])
    merged["issues"] = []
    buckets = {}
    for index, obs in enumerate(rounds):
        for issue in obs["issues"]:
            buckets.setdefault(_issue_key(issue, obs), []).append((index, issue))
    for occurrences in buckets.values():
        if len({i for i, _ in occurrences}) < 2:
            conflicts.append("缺陷证据未获得独立一致支持")
            continue
        if any(x["severity"] == "severe" for _, x in occurrences) and len(occurrences) != len(rounds):
            conflicts.append("严重缺陷存在分歧")
        item = copy.deepcopy(occurrences[0][1])
        severities = [PENALTIES[x["severity"]] for _, x in occurrences]
        med = statistics.median(severities)
        item["severity"] = min(PENALTIES, key=lambda s: (abs(PENALTIES[s]-med), -PENALTIES[s]))
        corrections = [x.get("correction") for _, x in occurrences]
        ckeys = [json.dumps({k: v for k, v in (c or {}).items() if k != "evidence_ids"}, sort_keys=True) for c in corrections]
        if not corrections[0] or ckeys.count(ckeys[0]) < 2:
            item["correction"] = None
            if any(corrections):
                conflicts.append("修正可行性存在分歧")
        merged["issues"].append(item)
    if conflicts:
        return None, list(dict.fromkeys(conflicts))
    return calculate(merged, profile, coefficients=coefficients), []


def make_record(path, profile, rounds, model, evaluation_id, *, status="needs_review", review_status="pending", merged=None, reasons=()):
    calc = merged or calculate(rounds[-1], profile)
    formal = status == "final" and calc["raw_score"] is not None
    total = displayed(calc["raw_score"]) if formal else None
    evidence = {e["id"]: e for e in rounds[-1]["observations"]}
    dim_evidence = {d["id"]: "；".join(dict.fromkeys(evidence[e]["description"] for k in ("Q1", "Q2", "R") for e in d[k]["evidence_ids"])) for d in rounds[-1]["dimensions"]}
    return {**calc, **profile, "photo_id": photo_id(path), "evaluation_id": evaluation_id,
            "status": status, "review_status": review_status, "model": model, "model_id": model,
            "prompt_hash": PROMPT_HASH, "rubric_version": VERSION, "calibration_status": "uncalibrated",
            "image_profile_version": "srgb-orientation-1280-v1", "rounds": rounds,
            "genre": profile["primary"], "genre_conflict": any(r["genre_fit"]["status"] != "consistent" for r in rounds),
            "total_score": total, "final_score": total, "provisional_score": calc["display_score"] if not formal else None,
            "score_status": "scored" if formal else status, "stars": stars(total) if formal else None,
            "review_required": not formal, "review_reasons": list(reasons),
            "scores": calc["raw_dimension_scores"], "dimension_evidence": dim_evidence,
            "reason": "；".join(reasons) or "按12维检查项计分 · 未经人工校准",
            "verdict": "pass" if formal else "review", "calibration": "试运行·未经人工校准",
            "image_side": 1280, "candidate_memberships": [],
            "flaws": [x["impact"] for x in rounds[-1]["issues"]], "adjustable": [], "highlights": []}


def memberships(records, input_count):
    formal = sorted((r for r in records if r.get("total_score") is not None and r.get("score_status") == "scored"),
                    key=lambda r: (-r["total_score"], r["photo_id"]))
    best = {r["photo_id"] for r in formal[:best_k(input_count)]}
    for r in records:
        tags = []
        if r.get("total_score") is not None and r["total_score"] >= 85 and r.get("review_status") == "reviewed":
            tags.append("boutique")
        if r["photo_id"] in best:
            tags.append("best")
        if r.get("status") in {"needs_review", "unresolved", "disputed", "failed"}:
            tags.append("disputed")
        r["candidate_memberships"] = tags
        r["ranking_scope"] = {"input_count": input_count, "scoring_target_count": len(records), "formal_count": len(formal), "label": "已评分范围内最佳"}
