"""模型响应的严格合同与跨字段校验；非法响应不转换成低分。"""
import copy
import json
import math

DIMENSIONS = tuple(f"D{i}" for i in range(1, 13))
DIMENSION_WIRE_VERSION = "dimension_observation_v1"
GENRES = ("general", "portrait", "landscape", "street", "wildlife", "architecture",
          "sports", "abstract", "commercial", "travel", "wedding_family", "food")
TAGS = {"night", "black_white", "macro", "silhouette", "high_key", "low_key",
        "motion_blur", "underwater", "stage", "group_portrait"}
REGIONS = {"whole", "top_left", "top", "top_right", "left", "center", "right",
           "bottom_left", "bottom", "bottom_right"}
KINDS = {"focus", "motion", "exposure", "artifact", "color", "edge", "occlusion",
         "clutter", "perspective", "expression", "processing", "other"}
# 逐维请求无法看到其他维的缺陷，固定主要归属以避免同一问题重复扣分。
ISSUE_OWNERS = {"focus": "D9", "motion": "D9", "exposure": "D9", "artifact": "D10", "color": "D10",
                "edge": "D4", "occlusion": "D5", "clutter": "D1", "perspective": "D4",
                "expression": "D3", "processing": "D12"}
CORRECTION_RULES = {
    "global_exposure": {"retained_area_ratio": "null", "rotation_degrees": "null"},
    "white_balance": {"retained_area_ratio": "null", "rotation_degrees": "null"},
    "small_crop": {"retained_area_ratio": "required", "rotation_degrees": "null_or_zero"},
    "minor_rotation": {"retained_area_ratio": "required", "rotation_degrees": "required"},
}
OPERATIONS = set(CORRECTION_RULES)
CORRECTION_FIELDS = "operation evidence_ids preserves_core retained_area_ratio rotation_degrees"
STATES = ("y", "p", "n", "u")
SEVERITIES = ("minor", "moderate", "severe")
FIT_STATUSES = ("consistent", "uncertain", "mismatch")
OBSERVATION_FIELDS = "photo_id rubric_id observations dimensions issues genre_fit limitations"
EVIDENCE_FIELDS = "id region description"
DIMENSION_FIELDS = "id Q1 Q2 R"
CHECK_FIELDS = "state evidence_ids limitation"
ISSUE_FIELDS = "issue_id owner_dimension kind severity evidence_ids impact correction"
FIT_FIELDS = "status reason"
REGION_ALIASES = dict(zip(
    ("全图", "左上", "上方", "右上", "左侧", "中央", "右侧", "左下", "下方", "右下"),
    ("whole", "top_left", "top", "top_right", "left", "center", "right", "bottom_left", "bottom", "bottom_right")))
REGION_ALIASES.update({
    "upper_left": "top_left", "upper_center": "top", "upper_right": "top_right",
    "top_center": "top", "top_middle": "top", "middle_left": "left", "center_left": "left",
    "middle_center": "center", "middle": "center", "middle_right": "right", "center_right": "right",
    "lower_left": "bottom_left", "lower_center": "bottom", "lower_right": "bottom_right",
    "bottom_center": "bottom", "bottom_middle": "bottom", "full": "whole", "full_image": "whole",
    "center_top": "top", "center_upper": "top", "center_bottom": "bottom", "center_lower": "bottom",
    "left_top": "top_left", "left_upper": "top_left", "right_top": "top_right", "right_upper": "top_right",
    "left_bottom": "bottom_left", "left_lower": "bottom_left", "right_bottom": "bottom_right", "right_lower": "bottom_right",
    "left_center": "left", "left_middle": "left", "right_center": "right", "right_middle": "right",
    "center_center": "center", "center_middle": "center",
})


def observation_rules():
    """请求附录与本地校验共用枚举及后期操作的条件要求。"""
    return {
        "observations.region": sorted(REGIONS), "dimensions.id": list(DIMENSIONS),
        "dimensions.Q1/Q2/R.state": list(STATES), "issues.kind": sorted(KINDS),
        "issues.severity": list(SEVERITIES), "genre_fit.status": list(FIT_STATUSES),
        "issues.correction.operation": sorted(OPERATIONS),
        "issues.correction.fields": CORRECTION_FIELDS.split(),
        "issues.correction.numeric_rules": CORRECTION_RULES,
        "issues.correction.examples": [
            dict(operation=op, evidence_ids=["实际证据ID"], preserves_core=True,
                 retained_area_ratio=.95 if rule["retained_area_ratio"] == "required" else None,
                 rotation_degrees=1 if rule["rotation_degrees"] == "required" else None)
            for op, rule in CORRECTION_RULES.items()],
    }


def observation_template(dimension=None):
    """格式占位符故意不是有效判断，原样照抄不能通过本地校验。"""
    return {"results": [{
        "photo_id": "<manifest中的photo_id>", "rubric_id": "<该照片的rubric_id>",
        "observations": [{"id": "<证据ID>", "region": "<区域枚举或矩形>",
                          "description": "<位置＋元素或关系＋可见表现>"}],
        "dimensions": [{"id": dim, **{key: dict(zip(CHECK_FIELDS.split(), (
            "<state>", [], "<limitation>")), **({"reason": "<依据可见内容给出简短判据>"} if dimension else {}))
            for key in DIMENSION_FIELDS.split()[1:]}} for dim in ((dimension,) if dimension else DIMENSIONS)],
        "issues": [], "genre_fit": {"status": "<consistent|uncertain|mismatch>", "reason": "<核查说明>"},
        "limitations": [],
    }]}


def observation_schema(manifest, dimension=None):
    """约束输出形状；照片绑定、证据引用及条件语义仍由本地合同检查。"""
    def obj(names, values):
        return dict(type="object", properties=dict(zip(names.split(), values)),
                    required=names.split(), additionalProperties=False)

    def array(items, **limits):
        return dict(type="array", items=items, **limits)

    def enum(values):
        return dict(type="string", enum=list(values))

    text_schema = {"type": "string"}
    texts_schema = array(text_schema)
    refs_schema = array(text_schema)
    nullable_text = {"type": ["string", "null"]}
    nullable_number = {"type": ["number", "null"]}
    dims = (dimension,) if dimension else DIMENSIONS
    check = obj(CHECK_FIELDS + (" reason" if dimension else ""),
                [enum(STATES), refs_schema, nullable_text] + ([text_schema] if dimension else []))
    dimension_schema = obj(DIMENSION_FIELDS, [enum(dims), check, check, check])
    region = {"anyOf": [enum(sorted(REGIONS)), array(dict(type="number", minimum=0, maximum=1),
                                                   minItems=4, maxItems=4)]}
    evidence = obj(EVIDENCE_FIELDS, [text_schema, region, text_schema])
    correction_schema = obj(CORRECTION_FIELDS, [enum(sorted(OPERATIONS)), refs_schema,
        {"type":"boolean"}, nullable_number, nullable_number])
    kinds = {kind for kind in KINDS if not dimension or ISSUE_OWNERS.get(kind, dimension) == dimension}
    issue = obj(ISSUE_FIELDS, [text_schema, enum(dims), enum(sorted(kinds)), enum(SEVERITIES),
                             refs_schema, text_schema, {"anyOf": [correction_schema, {"type":"null"}]}])
    result = obj(OBSERVATION_FIELDS, [enum(manifest), enum(dict.fromkeys(manifest.values())),
        array(evidence), array(dimension_schema, minItems=len(dims), maxItems=len(dims)), array(issue),
        obj(FIT_FIELDS, [enum(FIT_STATUSES), text_schema]), texts_schema])
    return obj("results", [array(result, minItems=len(manifest), maxItems=len(manifest))])


class ContractError(ValueError):
    pass


def require(condition, message, path=""):
    if not condition:
        raise ContractError(f"{path}: {message}" if path else message)


def fields(obj, names, path=""):
    require(isinstance(obj, dict) and set(obj) == set(names.split()), f"字段应为 {names}", path)


def text(value, optional=False, path=""):
    require((optional and value is None) or (isinstance(value, str) and (optional or value.strip())), "需要非空文字", path)


def texts(value, path=""):
    require(isinstance(value, list), "需要文字数组", path)
    for index, x in enumerate(value):
        text(x, path=f"{path}[{index}]" if path else "")


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def valid_region(value):
    return ((isinstance(value, str) and value in REGIONS) or
            (isinstance(value, list) and len(value) == 4 and
             all(finite(v) and 0 <= v <= 1 for v in value) and
             value[0] < value[2] and value[1] < value[3]))


def refs(value, evidence, required=False, path=""):
    texts(value, path)
    require(not required or bool(value), "缺少证据引用", path)
    require(len(value) == len(set(value)) and set(value) <= evidence, "证据不存在或重复", path)


def correction(value, evidence):
    fields(value, CORRECTION_FIELDS)
    require(isinstance(value["operation"], str) and value["operation"] in OPERATIONS
            and type(value["preserves_core"]) is bool, "无效修正")
    refs(value["evidence_ids"], evidence, True)
    area, angle = value["retained_area_ratio"], value["rotation_degrees"]
    require(area is None or (finite(area) and 0 < area <= 1), "无效保留面积")
    require(angle is None or finite(angle), "无效角度")
    rule = CORRECTION_RULES[value["operation"]]
    if rule["retained_area_ratio"] == "required":
        require(area is not None, "裁切拉直需组合保留面积")
        require(rule["rotation_degrees"] != "required" or angle is not None, "拉直需角度")
        require(rule["rotation_degrees"] != "null_or_zero" or angle in (None, 0), "裁切角度需空或0")
    else:
        require(area is None and angle is None, "曝光白平衡不使用面积或角度")


def normalize_observation(obj):
    """只修正无歧义的序列化；无效辅助建议不获得宽容，核心字段仍须严格校验。"""
    value, diagnostics = copy.deepcopy(obj), []
    evidence = set()
    if isinstance(value.get("observations"), list):
        for index, item in enumerate(value["observations"]):
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("id"), str):
                evidence.add(item["id"])
            region = item.get("region")
            if isinstance(region, str):
                try:
                    coordinates = json.loads(region)
                except (ValueError, TypeError):
                    coordinates = None
                if isinstance(coordinates, list) and valid_region(coordinates):
                    item["region"] = coordinates
                    diagnostics.append(dict(path=f"observations[{index}].region", action="normalized",
                                            reason="合法JSON坐标字符串转换为数组"))
                alias = region.strip().lower().replace("-", "_").replace(" ", "_")
                canonical = REGION_ALIASES.get(alias, alias)
                if canonical in REGIONS and canonical != region:
                    item["region"] = canonical
                    diagnostics.append(dict(path=f"observations[{index}].region", action="normalized",
                                            reason="明确区域别名转换为合同枚举"))
            if "limitation" in item:
                limitation = item["limitation"]
                dimensions = value.get("dimensions") if isinstance(value.get("dimensions"), list) else []
                checks = [d[k] for d in dimensions if isinstance(d, dict)
                          for k in ("Q1", "Q2", "R") if isinstance(d.get(k), dict)
                          and isinstance(d[k].get("evidence_ids"), list) and item.get("id") in d[k]["evidence_ids"]]
                empty = limitation is None or (isinstance(limitation, str) and not limitation.strip())
                # 有实质限制时只迁移到已有p/u判断；不能用额外说明掩盖y判断的矛盾。
                if empty or (isinstance(limitation, str) and checks and
                             all(c.get("state") in ("p", "u") for c in checks) and
                             all(isinstance(c.get("limitation"), str) for c in checks)):
                    if not empty:
                        for check in checks:
                            check["limitation"] = "；".join(dict.fromkeys(filter(None, [check["limitation"], limitation])))
                    del item["limitation"]
                    diagnostics.append(dict(path=f"observations[{index}].limitation", action="normalized",
                                            reason="空辅助说明已移除" if empty else "限制说明迁移至引用该证据的p/u检查项"))
    if isinstance(value.get("issues"), list):
        for index, item in enumerate(value["issues"]):
            if not isinstance(item, dict):
                continue
            path = f"issues[{index}].correction"
            if "correction" not in item:
                item["correction"] = None
                diagnostics.append(dict(path=path, action="discarded", reason="缺少可选建议，按原缺陷全额扣分"))
                continue
            c = item["correction"]
            if c is None:
                continue
            changes = []
            try:
                fields(c, CORRECTION_FIELDS)
                if isinstance(c["operation"], str) and c["operation"] in OPERATIONS:
                    for key, rule in CORRECTION_RULES[c["operation"]].items():
                        if rule == "null" and finite(c[key]):
                            c[key] = None
                            changes.append(key)
                correction(c, evidence)
            except ContractError as exc:
                item["correction"] = None
                diagnostics.append(dict(path=path, action="discarded", reason=f"{exc}；保留缺陷及全额扣分"))
            else:
                for key in changes:
                    diagnostics.append(dict(path=f"{path}.{key}", action="normalized", reason="该操作不使用此数值，设为null"))
    return value, diagnostics


def results(payload, manifest):
    fields(payload, "results")
    require(isinstance(payload["results"], list), "results需要数组")
    ids = [x.get("photo_id") for x in payload["results"] if isinstance(x, dict)]
    require(all(isinstance(x, str) for x in ids) and len(ids) == len(manifest) == len(payload["results"]) and len(set(ids)) == len(ids)
            and set(ids) == set(manifest), "照片编号与manifest不一致")
    return payload["results"]


def classification(payload, manifest):
    output = {}
    for obj in results(payload, manifest):
        fields(obj, "photo_id candidates relation secondary_relation_evidence tags visibility needs_detail limitations")
        require(isinstance(obj["relation"], str) and obj["relation"] in {"single", "primary_led", "balanced", "uncertain"}, "无效分类关系")
        require(isinstance(obj["visibility"], str) and obj["visibility"] in {"adequate", "limited", "unreadable"}, "无效可见性")
        require(type(obj["needs_detail"]) is bool, "needs_detail需布尔")
        texts(obj["limitations"])
        texts(obj["tags"])
        require(set(obj["tags"]) <= TAGS and len(set(obj["tags"])) == len(obj["tags"]), "无效标签")
        text(obj["secondary_relation_evidence"], optional=obj["relation"] not in {"primary_led", "balanced"})
        candidates = obj["candidates"]
        require(isinstance(candidates, list) and 1 <= len(candidates) <= 3, "候选需1至3项")
        seen = set()
        for c in candidates:
            fields(c, "genre subject_support structure_support expression_support evidence")
            require(c["genre"] in GENRES and c["genre"] not in seen, "题材无效或重复")
            seen.add(c["genre"])
            text(c["evidence"])
            for key in ("subject_support", "structure_support", "expression_support"):
                require(type(c[key]) is int and 0 <= c[key] <= 2, "support必须为0/1/2整数")
        if obj["visibility"] != "adequate":
            require(bool(obj["limitations"]), "观察受限需说明")
        output[obj["photo_id"]] = obj
    return output


def observations(payload, manifest, dimension=None):
    output = {}
    for obj in results(payload, manifest):
        fields(obj, OBSERVATION_FIELDS)
        require(obj["rubric_id"] == manifest[obj["photo_id"]], "rubric_id与照片不匹配", "rubric_id")
        require(isinstance(obj["observations"], list), "observations需数组", "observations")
        evidence = set()
        for index, e in enumerate(obj["observations"]):
            path = f"observations[{index}]"
            fields(e, EVIDENCE_FIELDS, path)
            text(e["id"], path=path+".id")
            require(e["id"] not in evidence, "重复证据ID", path+".id")
            evidence.add(e["id"])
            text(e["description"], path=path+".description")
            region = e["region"]
            require(valid_region(region), f"observations[{index}].region: 无效证据区域")
        dims = obj["dimensions"]
        expected = (dimension,) if dimension else DIMENSIONS
        require(isinstance(dims, list) and len(dims) == len(expected),
                f"需要且只允许{dimension}一维" if dimension else "需要完整12维，不得多项或重复", "dimensions")
        seen = set()
        for index, d in enumerate(dims):
            fields(d, DIMENSION_FIELDS, f"dimensions[{index}]")
            require(isinstance(d["id"], str) and d["id"] in expected and d["id"] not in seen, "维度缺失、错配或重复", f"dimensions[{index}].id")
            seen.add(d["id"])
            for key in DIMENSION_FIELDS.split()[1:]:
                path = f"dimensions.{d['id']}.{key}"
                item = d[key]
                fields(item, CHECK_FIELDS + (" reason" if dimension or isinstance(item, dict) and "reason" in item else ""), path)
                if "reason" in item:
                    text(item["reason"], path=path+".reason")
                require(isinstance(item["state"], str) and item["state"] in STATES, "无效检查状态", path+".state")
                refs(item["evidence_ids"], evidence, item["state"] in {"y", "p"}, path+".evidence_ids")
                text(item["limitation"], optional=item["state"] not in {"p", "u"}, path=path+".limitation")
        fields(obj["genre_fit"], FIT_FIELDS, "genre_fit")
        require(isinstance(obj["genre_fit"]["status"], str) and obj["genre_fit"]["status"] in FIT_STATUSES, "无效题材核查", "genre_fit.status")
        text(obj["genre_fit"]["reason"], optional=obj["genre_fit"]["status"] == "consistent", path="genre_fit.reason")
        texts(obj["limitations"], "limitations")
        require(isinstance(obj["issues"], list), "issues需数组", "issues")
        seen = set()
        signatures = set()
        for index, issue in enumerate(obj["issues"]):
            path = f"issues[{index}]"
            fields(issue, ISSUE_FIELDS, path)
            text(issue["issue_id"], path=path+".issue_id")
            require(issue["issue_id"] not in seen, "缺陷ID重复", path+".issue_id")
            seen.add(issue["issue_id"])
            require(isinstance(issue["owner_dimension"], str) and issue["owner_dimension"] in expected and isinstance(issue["kind"], str) and issue["kind"] in KINDS
                    and isinstance(issue["severity"], str)
                    and issue["severity"] in SEVERITIES, "无效缺陷", path)
            if dimension:
                require(ISSUE_OWNERS.get(issue["kind"], dimension) == dimension, "缺陷须归属其主要维度，不能跨维重复记录", path)
            refs(issue["evidence_ids"], evidence, True, path+".evidence_ids")
            text(issue["impact"], path=path+".impact")
            sig = (issue["kind"], tuple(sorted(issue["evidence_ids"])), issue["impact"])
            require(sig not in signatures, "同一缺陷重复扣分", path)
            signatures.add(sig)
            c = issue["correction"]
            if c is not None:
                correction(c, evidence)
        output[obj["photo_id"]] = obj
    return output
