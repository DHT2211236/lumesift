"""2.1：可核验优缺点、半分步长子项、确定性不等权计分。"""
import base64
import copy
import hashlib
import io
import json
import secrets
import time
import uuid
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import scoring_contracts_v42 as contract, scoring_v42 as scoring, llm_runtime

VERSION = "art-evidence-2.1-v2"
KEYS = ("Q1", "Q2", "R")
# 试运行参数；按维度固定，不由模型针对单张照片改权重。
RUBRIC = {
    "D1": ((45, 35, 20), ("观看重心或多中心关系成立", "明暗、色彩与位置的层级组织", "观看落点之间的整体关系")),
    "D2": ((35, 40, 25), ("细节提供有意义的信息", "元素间关联、对比或呼应", "内容或纯形式的观看价值")),
    "D3": ((35, 40, 25), ("情绪、状态或表达方向可读", "画面元素支持表达", "表达的完整度与感染力")),
    "D4": ((40, 40, 20), ("取景比例、尺度和位置", "边缘、裁切和留白", "整体平衡或有组织的失衡")),
    "D5": ((40, 35, 25), ("纵深或平面图底组织", "遮挡、尺度及负空间关系", "整体空间阅读体验")),
    "D6": ((40, 35, 25), ("观看路径或有效停留", "重复、间隔、对比及节奏", "引导和节奏对整体的作用")),
    "D7": ((35, 45, 20), ("光线对形态和关系的塑造", "光质、方向对表达的作用", "光影的整体协调")),
    "D8": ((40, 35, 25), ("明暗与色彩/灰阶层次组织", "对比及调性对氛围的支持", "影调、色彩与内容的协同")),
    "D11": ((40, 35, 25), ("角度、时机或取景揭示的关系", "选择对内容的实际作用", "整体观察的有效性与辨识度")),
    "D12": ((40, 35, 25), ("全图色彩/灰阶处理的协调", "处理语言对主题的支持", "形式与内容的一致性")),
}
SYSTEM = """你是严格、稳定、重视画面证据的摄影质量评估器。逐张独立进行绝对评价，不比较、不排名、不强行拉分。
你不是选片决策者：不得选择winner或runner-up，不决定保留、淘汰、删除、分组或归档，不因连拍或邻图改变本图分数。
本请求只评指定艺术维度。输出优点、缺点、画面证据和三个子项分数，程序负责算维度分、总分及星级。不得为目标总分反推子项分数。
优点和缺点两栏必须存在，至少一栏有真实内容；允许只有优点或只有缺点，不为凑数编造。
每条证据写位置＋具体元素或关系＋可见效果；每条优缺点说明影响哪个子项及其实际作用。
每项按0—10分、0.5分步长评价：0—3.9关键关系失效；4—5.9部分成立且有明显干扰；
6—6.9基本有效但普通；7—8.4明确出色；8.5—10突出且完整，有充分画面依据。
没有突出优点不等于存在缺陷，没有明显缺点不等于满分。普通完整表现约6分。
分数必须符合证据；重要问题要反映在主要子项中。缺陷已经体现在子项分数，不再重复扣分。
同一问题不在不同子项或不同维度重复扣分。缺点多不代表一定低分，优点多也不代表一定高分。
传统手法、纯形式美同样可以高分，不要求故事复杂或手法新奇，不猜作者意图、身份或私人价值。
仅评本格照片；编号条、VERIFY验证区、空格和邻图不是照片内容，不作为优缺点。每个照片ID恰好一次；编号或边界不明确时不得猜图。
没有人物、故事、引导线、前中后景或互补色不自动扣分；按当前题材可见的形式关系判断。黑白按灰阶判断，不要求彩色。
对焦、抖动、闭眼、曝光执行、噪点及压缩由本地评估，不在艺术维度重复扣分。
看不到照片不能猜：visibility=unreadable、子项score=null，说明缺少什么。单项看不清也用null。
visibility只允许adequate、limited、unreadable，不得改写成visible或中文。
genre_fit必须是含status和reason的对象，不得返回一段字符串。
严重、普通、可调整问题仅记录明确可见事实；不从预览推测RAW可恢复性，不猜作者意图。不把普通瑕疵夸成严重硬伤。
严格返回合同JSON，不输出内部思维过程、总分、星级、相对比较或保留淘汰建议。"""
# 将请求模板、输出合同与校验一起纳入断点身份，防止模板变更复用旧评分。
PROMPT_HASH = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def schema(manifest, dimension):
    def obj(properties):
        return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)
    text = dict(type="string")
    refs = dict(type="array", items=text)
    evidence = obj(dict(id=text, region=dict(type="string", enum=sorted(contract.REGIONS)), description=text))
    comment = obj(dict(criterion=dict(type="string", enum=list(KEYS)), evidence_ids=refs, impact=text))
    check = obj(dict(score=dict(type=["number", "null"], minimum=0, maximum=10, multipleOf=.5),
                     evidence_ids=refs, reason=text, limitation=text))
    record = obj(dict(photo_id=dict(type="string", enum=list(manifest)),
        rubric_id=dict(type="string", enum=list(dict.fromkeys(manifest.values()))),
        dimension_id=dict(type="string", enum=[dimension]),
        visibility=dict(type="string", enum=["adequate", "limited", "unreadable"]),
        observations=dict(type="array", items=evidence),
        strengths=dict(type="array", items=comment, maxItems=3),
        weaknesses=dict(type="array", items=comment, maxItems=3), absence_reason=text,
        checks=obj({key: check for key in KEYS}),
        genre_fit=obj(dict(status=dict(type="string", enum=contract.FIT_STATUSES), reason=text))))
    return obj(dict(results=dict(type="array", items=record, minItems=len(manifest), maxItems=len(manifest))))


def validate(value, pid, profile, dimension):
    expected = "photo_id rubric_id dimension_id visibility observations strengths weaknesses absence_reason checks genre_fit"
    contract.fields(value, expected)
    contract.require(value["photo_id"] == pid and value["rubric_id"] == profile and value["dimension_id"] == dimension,
                     "照片、题材或维度错配")
    contract.require(value["visibility"] in ("adequate", "limited", "unreadable"), "无效可见性")
    contract.require(isinstance(value["observations"], list), "observations需要数组")
    evidence = set()
    for item in value["observations"]:
        contract.fields(item, "id region description")
        contract.text(item["id"])
        contract.require(item["id"] not in evidence and contract.valid_region(item["region"]), "证据重复或区域错误")
        evidence.add(item["id"])
        contract.text(item["description"])
    for field in ("strengths", "weaknesses"):
        contract.require(isinstance(value[field], list) and len(value[field]) <= 3, "优缺点每栏至多三条")
        seen = set()
        for comment in value[field]:
            contract.fields(comment, "criterion evidence_ids impact")
            contract.require(comment["criterion"] in KEYS, "优缺点子项错误")
            contract.refs(comment["evidence_ids"], evidence, True)
            contract.text(comment["impact"])
            signature = (tuple(sorted(comment["evidence_ids"])), comment["impact"])
            contract.require(signature not in seen, "重复优缺点")
            seen.add(signature)
    contract.text(value["absence_reason"], optional=True)
    if not value["strengths"] or not value["weaknesses"]:
        contract.text(value["absence_reason"])
    if value["visibility"] == "adequate":
        contract.require(bool(value["strengths"] or value["weaknesses"]), "有可见画面时至少需一条真实优点或缺点")
    contract.fields(value["checks"], "Q1 Q2 R")
    for key, check in value["checks"].items():
        contract.fields(check, "score evidence_ids reason limitation")
        score = check["score"]
        contract.require(score is None or (contract.finite(score) and 0 <= score <= 10 and score * 2 == int(score * 2)),
                         "子项分数需0至10的半分步长，布尔及非有限数无效")
        contract.refs(check["evidence_ids"], evidence, score is not None)
        contract.text(check["reason"])
        contract.text(check["limitation"], optional=score is not None)
        if value["visibility"] == "unreadable":
            contract.require(score is None, "无法读图不得给分")
    contract.fields(value["genre_fit"], "status reason")
    contract.require(value["genre_fit"]["status"] in contract.FIT_STATUSES, "无效题材核查")
    contract.text(value["genre_fit"]["reason"], optional=True)
    return value


def dimension_score(assessment):
    values = [assessment["checks"][key]["score"] for key in KEYS]
    if any(v is None for v in values):
        return None
    return float(sum(Decimal(str(v)) * Decimal(w) / 100 for v, w in zip(values, RUBRIC[assessment["dimension_id"]][0])))


def fragment(value):
    checks = {}
    for key, item in value["checks"].items():
        score = item["score"]
        state = "u" if score is None else "y" if score >= 7.5 else "p" if score >= 5 else "n"
        checks[key] = dict(state=state, evidence_ids=item["evidence_ids"], reason=item["reason"],
                           limitation=item["limitation"] or ("未达到突出水平" if state == "p" else ""))
    return dict(photo_id=value["photo_id"], rubric_id=value["rubric_id"], observations=value["observations"],
        dimensions=[dict(id=value["dimension_id"], **checks, assessment=copy.deepcopy(value))],
        issues=[], genre_fit=value["genre_fit"], limitations=[value["absence_reason"]] if value["visibility"] != "adequate" else [])


def calculate(observation, profile, technical):
    contract.require({d["id"] for d in observation["dimensions"]} == set(RUBRIC), "艺术评分未包含完整十维")
    dimensions = {d["id"]: dimension_score(d["assessment"]) for d in observation["dimensions"]}
    dimensions.update({d: technical[d] for d in ("D9", "D10")})
    weights = scoring.weights(profile)
    known = sum(Decimal(str(v)) * weights[d] / 10 for d, v in dimensions.items() if v is not None)
    unknown = [d for d, v in dimensions.items() if v is None]
    upper = known + sum(weights[d] for d in unknown)
    return dict(raw_score=None if unknown else float(known), display_score=None if unknown else scoring.displayed(known),
        raw_dimension_scores=dimensions, current_score=None if unknown else float(known), tolerance_credit=0,
        effective_issue_penalties={}, score_range=[scoring.displayed(known), scoring.displayed(upper)] if unknown else None)


def batch_schema(manifest, dimensions):
    def obj(properties):
        return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)
    text = dict(type="string")
    check = obj(dict(score=dict(type=["number", "null"], minimum=0, maximum=10, multipleOf=.5), reason=text))
    comment = obj(dict(criterion=dict(type="string", enum=list(KEYS)), impact=text))
    dim = obj(dict(visibility=dict(type="string", enum=["adequate", "limited", "unreadable"]),
        evidence=obj(dict(region=dict(type="string", enum=sorted(contract.REGIONS)), description=text)),
        strengths=dict(type="array", items=comment, maxItems=3), weaknesses=dict(type="array", items=comment, maxItems=3),
        absence_reason=text, checks=obj({k:check for k in KEYS})))
    issue = obj(dict(id=text, dimension_id=dict(type="string", enum=list(dimensions)),
        severity=dict(type="string", enum=["minor", "moderate", "severe"]), evidence=text, fixable=text))
    record = obj(dict(photo_id=dict(type="string", enum=list(manifest)),
        rubric_id=dict(type="string", enum=list(dict.fromkeys(manifest.values()))),
        index=dict(type="integer", minimum=1, maximum=len(manifest)),
        genre_fit=obj(dict(status=dict(type="string", enum=contract.FIT_STATUSES), reason=text)),
        dimensions=obj({d:dim for d in dimensions}), issues=dict(type="array", items=issue, maxItems=5)))
    return obj(dict(results=dict(type="array", items=record, minItems=len(manifest), maxItems=len(manifest))))


def expand_dimension(row, dimension):
    """Compact wire format expands into the existing evidence/score contract."""
    item = copy.deepcopy(row["dimensions"][dimension])
    # Some compatible endpoints emit an empty per-dimension issues list despite the schema.
    # Only the empty, semantically neutral field is accepted; never discard a real problem.
    if item.get("issues") == []:
        item.pop("issues")
    contract.fields(item, "visibility evidence strengths weaknesses absence_reason checks")
    contract.fields(item["evidence"], "region description")
    contract.fields(item["checks"], "Q1 Q2 R")
    evidence = item["evidence"]
    readable = item["visibility"] != "unreadable"
    observations = [dict(id="e1", **evidence)] if evidence["description"] else []
    comments = {}
    for name in ("strengths", "weaknesses"):
        contract.require(isinstance(item[name], list) and len(item[name]) <= 3, "优缺点至多三条")
        for comment in item[name]:
            contract.fields(comment, "criterion impact")
            contract.text(comment["impact"])
        comments[name] = [dict(**comment, evidence_ids=["e1"]) for comment in item[name]]
    checks = {}
    for key, check in item["checks"].items():
        contract.fields(check, "score reason")
        checks[key] = dict(score=check["score"], reason=check["reason"],
            evidence_ids=["e1"] if check["score"] is not None and observations else [],
            limitation=item["absence_reason"] if check["score"] is None or not readable else "")
    result = dict(photo_id=row["photo_id"], rubric_id=row["rubric_id"], dimension_id=dimension,
        visibility=item["visibility"], observations=observations, absence_reason=item["absence_reason"],
        checks=checks, genre_fit=row["genre_fit"], **comments)
    validate(result, row["photo_id"], row["rubric_id"], dimension)
    return result


def request_all(infos, model, profiles, *, dimensions=None, side=512, granularity="grid_2x2", output_attempt=0):
    """One image-bearing request, independent per-photo/per-dimension validation."""
    from . import scoring_pipeline_v42 as wire
    dimensions = tuple(dimensions or RUBRIC)
    contract.require(bool(dimensions) and len(set(dimensions)) == len(dimensions) and set(dimensions) <= RUBRIC.keys(),
                     "只允许请求有效且不重复的艺术维度")
    manifest, content, image_size, _ = wire.prepare_images(infos, profiles, "observe", side, granularity)
    for index, entry in enumerate(manifest, 1):
        entry["index"] = index
    mapping = {entry["photo_id"]: p["profile_id"] for entry, p in zip(manifest, profiles)}
    rubric = {d:dict(name=scoring.LABELS[d], checks={key:dict(description=label, weight=weight)
        for key, label, weight in zip(KEYS, RUBRIC[d][1], RUBRIC[d][0])}) for d in dimensions}
    genres = dict.fromkeys(g for p in profiles for g in (p["primary"], p.get("secondary")) if g)
    lenses = "\n".join(wire.dimension_text(wire.lens(g), d) for g in genres for d in dimensions)
    prompt = ("逐张独立评价；同题材拼图不代表排名。只看编号本格；单图index=1。"
        "照片、index、rubric_id严格对应manifest，每张恰好一次。空格不输出，证据相对于本格。\n"
        "按下面维度顺序逐维判断，一次返回所有指定维度；补评只返回本次指定项。"
        "每维先提供一条位置＋元素/关系＋可见效果的evidence，再写真实优点/缺点，最后为Q1/Q2/R分别给分和一句理由。"
        "证据、每条优缺点及每项理由简短具体，不复述整张图；至少一栏优缺点有内容，另一栏为空须解释absence_reason。\n"
        "visibility只允许adequate/limited/unreadable；evidence.region只允许" + json.dumps(sorted(contract.REGIONS)) +
        "；观察不足对应score=null并写限制，绝不填默认分。"
        "genre_fit是{status,reason}对象，status只允许" + json.dumps(sorted(contract.FIT_STATUSES)) + "。\n"
        "issues仅记录有证据的不同实际问题，每个只分配一个主要dimension_id，severity为minor/moderate/severe；"
        "fixable只写合理修正方向或空字符串，不推测原片可恢复性。缺陷已计入子项分数，程序不再扣一次。"
        "没有问题issues=[]。issues只能放在每张照片顶层，禁止在每个维度里面增加issues或其它字段。"
        "不记录本地负责的失焦、抖动、噪点、闭眼及曝光执行。\n"
        "固定结构：{results:[{photo_id,rubric_id,index,genre_fit:{status,reason},dimensions:{维度ID:"
        "{visibility,evidence:{region,description},strengths:[{criterion:Q1或Q2或R,impact:短句}],weaknesses:[同样结构],absence_reason,"
        "checks:{Q1:{score,reason},Q2:{score,reason},R:{score,reason}}}},"
        "issues:[{id,dimension_id,severity,evidence,fixable}]}]}。分数是0至10的数字、0.5步长或null。\n"
        "检查项及固定权重：" + json.dumps(rubric, ensure_ascii=False) + "\n题材解释：\n" + lenses +
        "\nmanifest：" + json.dumps(manifest, ensure_ascii=False) +
        "\n最后核对：每图独立、维度完整、证据对应本格；不比较、不排名、不输出总分或星级。只输出紧凑JSON。")
    llm_runtime.LOCAL.statistics_image_side = side
    llm_runtime.LOCAL.statistics_image_layout = granularity
    llm_runtime.LOCAL.statistics_image_size = image_size
    llm_runtime.LOCAL.statistics_image_count = len(infos)
    response = wire.judge._chat_once_request(wire.judge._client(), model,
        [dict(role="system", content=SYSTEM), dict(role="user", content=[dict(type="text", text=prompt), *content])],
        base_max_tokens=min(32000, max(8192, 1400 * len(dimensions) * len(infos)) * 2 ** min(output_attempt, 1)),
        request_timeout=240, task_type="observation_v42", defer_rate_limit=True,
        response_schema=batch_schema(mapping, dimensions))
    meta = dict(getattr(llm_runtime.LOCAL, "last_response", {}), image_side=side, image_layout=granularity,
        image_size=image_size, image_count=len(infos), image_payload_count=sum(c["type"] == "image_url" for c in content),
        requested_dimensions=list(dimensions), rubric_version=VERSION, submission="all_art_dimensions")
    choices = getattr(response, "choices", [])
    raw = choices[0].message.content if choices else None
    audit = dict(version=VERSION, dimensions=dimensions, manifest=manifest, raw_response=raw, meta=meta, errors={})
    values = {}
    try:
        contract.require(choices and choices[0].finish_reason == "stop" and isinstance(raw, str) and raw.strip(),
                         "评分输出为空、拒绝或截断，需要拆小批次补评")
        try:
            payload = wire.strict_json(raw)
        except (ValueError, contract.ContractError):
            normalized, positions = close_dimensions_before_issues(raw)
            if not positions:
                raise
            payload = wire.strict_json(normalized)
            audit.setdefault("normalizations", []).append(dict(kind="close_dimensions_before_issues", positions=positions))
        contract.fields(payload, "results")
        contract.require(isinstance(payload["results"], list), "results需要数组")
        # Unknown photos invalidate the response; missing/duplicate known photos are isolated.
        contract.require(all(isinstance(row, dict) and row.get("photo_id") in mapping for row in payload["results"]),
                         "返回了未请求的照片编号")
        for index, (pid, profile) in enumerate(mapping.items(), 1):
            per_dimension = {}
            try:
                rows = [r for r in payload["results"] if r.get("photo_id") == pid]
                contract.require(len(rows) == 1, "照片编号遗漏或重复")
                row = rows[0]
                contract.fields(row, "photo_id rubric_id index genre_fit dimensions issues")
                contract.require(row["rubric_id"] == profile and type(row["index"]) is int and row["index"] == index,
                                 "照片、格子编号或题材错配")
                contract.require(isinstance(row["dimensions"], dict) and set(row["dimensions"]) <= set(dimensions),
                                 "返回了未请求的维度")
                contract.require(isinstance(row["issues"], list) and len(row["issues"]) <= 5, "问题记录需要数组且至多五条")
                seen = set()
                for issue in row["issues"]:
                    contract.fields(issue, "id dimension_id severity evidence fixable")
                    contract.text(issue["id"])
                    contract.text(issue["evidence"])
                    contract.text(issue["fixable"], optional=True)
                    contract.require(issue["id"] not in seen and issue["dimension_id"] in dimensions and
                        issue["severity"] in {"minor", "moderate", "severe"}, "问题编号重复、所属维度或严重度错误")
                    seen.add(issue["id"])
                for d in dimensions:
                    try:
                        contract.require(d in row["dimensions"], "缺少维度" + d)
                        value = expand_dimension(row, d)
                        if row["dimensions"][d].get("issues") == []:
                            audit.setdefault("normalizations", []).append(dict(photo_id=pid, dimension=d, removed="empty_dimension_issues"))
                        value["problem_records"] = [copy.deepcopy(i) for i in row["issues"] if i["dimension_id"] == d]
                        per_dimension[d] = fragment(value)
                    except contract.ContractError as exc:
                        per_dimension[d] = exc
                        audit["errors"][pid + ":" + d] = str(exc)
            except contract.ContractError as exc:
                per_dimension = {d:exc for d in dimensions}
                audit["errors"][pid] = str(exc)
            values[pid] = per_dimension
    except Exception as exc:
        audit["error"] = wire.judge.safe_error(exc)
        raise
    finally:
        wire.atomic(wire.DATA / "logs/scoring_contract" / (uuid.uuid4().hex + ".json"), audit)
    return values, meta


def close_dimensions_before_issues(raw):
    """Only insert a missing object delimiter at the known dimensions→issues boundary.

    No values, field names or existing characters are changed. The caller must
    still parse the whole document and validate every result against the contract.
    """
    decoder = json.JSONDecoder()
    stack, positions = [], []
    key, index = None, 0
    while index < len(raw):
        char = raw[index]
        if char == '"':
            try:
                value, end = decoder.raw_decode(raw, index)
            except ValueError:
                return raw, []
            after = end
            while after < len(raw) and raw[after].isspace():
                after += 1
            if after < len(raw) and raw[after] == ":":
                key = value
                if value == "issues" and stack and stack[-1] == ("{", "dimensions"):
                    comma = index - 1
                    while comma >= 0 and raw[comma].isspace():
                        comma -= 1
                    if comma < 0 or raw[comma] != ",":
                        return raw, []
                    positions.append(comma)
                    stack.pop()
            index = end
            continue
        if char in "{[":
            stack.append((char, key))
            key = None
        elif char in "}]":
            if not stack or stack[-1][0] != ("{" if char == "}" else "["):
                return raw, []
            stack.pop()
        index += 1
    if stack or not positions:
        return raw, []
    for position in reversed(positions):
        raw = raw[:position] + "}" + raw[position:]
    return raw, positions


def request(infos, model, profiles, *, dimension, side, granularity, image_session=None, output_attempt=0):
    from . import scoring_pipeline_v42 as wire
    contract.require(dimension in RUBRIC, "2.1艺术请求不得包含技术维度")
    if image_session:
        contract.require(wire.image_session_valid(image_session, model, side, granularity, image_session.get("round_index")),
                         "图片会话无效")
        indexed = {item["photo_id"]: item for item in image_session["manifest"]}
        manifest = [copy.deepcopy(indexed[scoring.photo_id(i.path)]) for i in infos]
        contract.require(all(item["rubric_id"] == p["profile_id"] for item, p in zip(manifest, profiles)), "图片会话题材不一致")
        content, image_size = [], image_session["image_size"]
    else:
        manifest, content, image_size, _ = wire.prepare_images(infos, profiles, "observe", side, granularity, dimension)
    mapping = {item["photo_id"]: p["profile_id"] for item, p in zip(manifest, profiles)}
    weights, labels = RUBRIC[dimension]
    rubric = {key: dict(description=label, weight=weight) for key, label, weight in zip(KEYS, labels, weights)}
    genres = dict.fromkeys(g for p in profiles for g in (p["primary"], p.get("secondary")) if g)
    lenses = "\n".join(wire.dimension_text(wire.lens(g), dimension) for g in genres)
    prompt = (f"本次维度：{dimension} {scoring.LABELS[dimension]}。每个photo_id恰好一次。\n"
        "同一拼图按manifest的grid_index从左至右、从上至下对应；只看本格，空白与VERIFY条忽略。\n"
        "本维三个判断项（权重固定，不得改写）：" + json.dumps(rubric, ensure_ascii=False) +
        "\n题材解释：\n" + lenses + "\n照片与题材绑定：" + json.dumps(manifest, ensure_ascii=False) +
        "\n优缺点各最多三条，对应Q1/Q2/R，不重复列同一个实际问题。每个子项reason一两句话。每个已知分数引用真实证据；缺陷已计入分数，不另列扣分。\n"
        "没有明确缺点允许weaknesses=[]，absence_reason解释原因；优点同理。看不到图用null，不猜。\n"
        "返回results数组，每项包含photo_id,rubric_id,dimension_id,visibility,observations,strengths,weaknesses,absence_reason,checks,genre_fit。\n"
        'observations=[{"id":"e1","region":"center","description":"位置＋元素＋可见效果"}]；'
        'strengths/weaknesses=[{"criterion":"Q1","evidence_ids":["e1"],"impact":"实际影响"}]；'
        'checks的Q1/Q2/R各含{"score":0到10或null,"evidence_ids":[],"reason":"判据","limitation":"限制或空字符串"}。\n'
        "visibility只允许adequate/limited/unreadable。observations.region只能填写下列固定ID：" +
        json.dumps(sorted(contract.REGIONS), ensure_ascii=False) + "，具体中文位置写在description里。\n" +
        'genre_fit={"status":"' + '/'.join(sorted(contract.FIT_STATUSES)) + '","reason":"本题材是否适用及画面依据"}；status只选一个固定值，不把整个对象改成字符串。\n'
        "分数与证据一致，逐张独立，不比较不拉分；只输出JSON。")
    if image_session:
        prompt += "\n使用原图片会话；本请求不重传图片。"
    llm_runtime.LOCAL.statistics_image_side = side
    llm_runtime.LOCAL.statistics_image_layout = granularity
    llm_runtime.LOCAL.statistics_image_size = image_size
    llm_runtime.LOCAL.statistics_image_count = len(infos)
    response = wire.judge._chat_once_request(wire.judge._client(), model,
        [dict(role="system", content=SYSTEM), dict(role="user", content=[dict(type="text", text=prompt), *content])],
        base_max_tokens=min(32000, 3200 * len(infos) * 2 ** min(output_attempt, 1)), request_timeout=120,
        task_type="observation_v42", defer_rate_limit=True, response_schema=schema(mapping, dimension),
        responses_mode=bool(image_session), previous_response_id=image_session["response_id"] if image_session else None)
    meta = dict(getattr(llm_runtime.LOCAL, "last_response", {}), image_side=side, image_layout=granularity,
                image_size=image_size, image_count=len(infos), image_payload_count=sum(c["type"] == "image_url" for c in content), rubric_version=VERSION)
    choices = getattr(response, "choices", [])
    raw = choices[0].message.content if choices else None
    audit = dict(version=VERSION, dimension=dimension, manifest=manifest, raw_response=raw, meta=meta, errors={})
    values = {}
    try:
        contract.require(choices and choices[0].finish_reason == "stop" and isinstance(raw, str) and raw.strip(),
                         "2.1评分输出为空、拒绝或截断，未计分")
        payload = wire.strict_json(raw)
        contract.fields(payload, "results")
        contract.require(isinstance(payload["results"], list), "results需要数组")
        for pid, profile in mapping.items():
            rows = [v for v in payload["results"] if isinstance(v, dict) and v.get("photo_id") == pid]
            try:
                contract.require(len(rows) == 1, "照片编号遗漏或重复")
                value = validate(rows[0], pid, profile, dimension)
                if value["visibility"] == "unreadable" and image_session:
                    raise wire.judge.RequestConfigurationError("图片会话无法读取照片，已保存进度；不再继续无效维度请求，请检查接口的图片续接能力")
                values[pid] = fragment(value)
            except contract.ContractError as exc:
                values[pid] = exc
                audit["errors"][pid] = str(exc)
        contract.require(all(isinstance(v, dict) and v.get("photo_id") in mapping for v in payload["results"]), "存在未请求的照片编号")
    except Exception as exc:
        audit["error"] = wire.judge.safe_error(exc)
        raise
    finally:
        wire.atomic(wire.DATA / "logs/scoring_contract" / (uuid.uuid4().hex + ".json"), audit)
    return values, meta


def verified_session(infos, model, profiles, *, side, granularity, round_index):
    """随机验证码只放在图片像素里，防止继承文字就被误判为继承图片。"""
    from . import scoring_pipeline_v42 as wire, scheduler_v2
    manifest, content, image_size, _ = wire.prepare_images(infos, profiles, "observe", side, granularity)
    content = [c for c in content if c["type"] == "image_url"]
    code = str(secrets.randbelow(900000) + 100000)
    contract.require(len(content) == 1, "图片会话需一个拼图或单图载荷")
    url = content[0]["image_url"]["url"]
    with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as original:
        canvas = Image.new("RGB", (original.width, original.height + 48), "white")
        canvas.paste(original, (0, 0))
        ImageDraw.Draw(canvas).text((12, original.height + 7), "VERIFY " + code,
                                   fill="black", font=ImageFont.load_default(size=28))
        stream = io.BytesIO()
        canvas.save(stream, "JPEG", quality=90)
        image_size = list(canvas.size)
        canvas.close()
    content = [dict(type="image_url", image_url=dict(url="data:image/jpeg;base64," + base64.b64encode(stream.getvalue()).decode()))]
    llm_runtime.LOCAL.statistics_image_side = side
    llm_runtime.LOCAL.statistics_image_layout = granularity
    llm_runtime.LOCAL.statistics_image_size = image_size
    llm_runtime.LOCAL.statistics_image_count = len(infos)
    root = wire.judge._chat_once_request(wire.judge._client(), model,
        [dict(role="system", content="保存照片用于后续独立观察。这次只回复OK，不输出验证码、画面摘要或分析。"),
         dict(role="user", content=[dict(type="text", text=json.dumps(manifest, ensure_ascii=False)), *content])],
        base_max_tokens=1024, request_timeout=120, task_type="observation_v42", responses_mode=True, defer_rate_limit=True)
    root_id = getattr(root, "id", None)
    root_text = root.choices[0].message.content if getattr(root, "choices", None) else ""
    if not root_id or not getattr(root, "choices", None) or root.choices[0].finish_reason != "stop" or code in (root_text or ""):
        raise wire.judge.RequestConfigurationError("图片会话未能建立可独立验证的上下文，已保留分类进度")
    root_meta = copy.deepcopy(getattr(llm_runtime.LOCAL, "last_response", {}))
    previous_phase = getattr(llm_runtime.LOCAL, "statistics_phase", None)
    llm_runtime.LOCAL.statistics_phase = "image_context_probe"
    try:
        probe = wire.judge._chat_once_request(wire.judge._client(), model,
            [dict(role="system", content='检查图片上下文。只返回JSON对象{"code":"图片中的六位数字"}，看不到图片则code为空字符串。'),
             dict(role="user", content="读取先前图片底部VERIFY后面的六位数字。不要猜测，不要复述照片ID。")],
            base_max_tokens=2048, request_timeout=120, task_type="observation_v42", responses_mode=True,
            previous_response_id=root_id, defer_rate_limit=True)
        text = probe.choices[0].message.content if getattr(probe, "choices", None) else ""
        value = wire.strict_json(text)
        if probe.choices[0].finish_reason != "stop" or value.get("code") != code:
            raise wire.judge.RequestConfigurationError("图片会话续接验证失败：接口返回ID但不能读取先前图片，已保存分类进度；未重传图片或切换模型")
    except (contract.ContractError, wire.judge.LLMJudgeError) as exc:
        raise wire.judge.RequestConfigurationError("图片会话续接验证未通过，已保存分类进度：" + wire.judge.safe_error(exc)) from None
    finally:
        llm_runtime.LOCAL.statistics_phase = previous_phase
    session = dict(response_id=root_id, scope=scheduler_v2.account_identity(), model=model, side=side,
        granularity=granularity, round_index=round_index, manifest=manifest, image_size=image_size,
        created_at=time.time(), verified=True, rubric_version=VERSION)
    return session, dict(root_meta, image_payload_count=1, image_session_id=root_id,
                         image_context_verified=True, rubric_version=VERSION)
