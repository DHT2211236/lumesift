"""分类、观察、独立复核及逐照片持久化。沿用原供应商客户端和解码器。"""
import copy
import hashlib
import json
import re
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path

from PIL import ImageOps, ImageCms

from . import llm_judge as judge, llm_runtime, scoring_contracts_v42 as contract
from . import scoring_v42 as scoring
from . import scheduler_v2
from .edition import DATA


# 强化后续请求，不让已完成的分维断点因措辞调整而整批失效。
PROMPT_GUARD_VERSION = "independent-evidence-v1"
CLASSIFICATION_GUARD = """题材边界补充：按主导的可见关系分类，不因出现人物、房屋、电杆、线缆就认定人像、建筑或抽象。
整体环境、天空、天气与地貌关系主导时用landscape；建筑的结构、材料、室内或透视关系主导时用architecture；
只有形状、色块、纹理、轨迹及其形式关系本身主导时用abstract。对象可辨认不妨碍抽象，但仅有线条不足以认定抽象。
这是边界解释而非固定优先顺序。拿不准属于两类用uncertain，不伪装成balanced；两套视角共同构成核心才判混合。
保持证据简短具体，只提供能确认的候选，不凑满三个。夜景、黑白、剪影是tags，不因此改变主题材。"""
CLASSIFICATION_GUARD_HASH = hashlib.sha256(CLASSIFICATION_GUARD.encode()).hexdigest()
SCORING_GUARD_SYSTEM = """【必须遵守的评分边界】
逐张独立；不比较、不排名、不拉分。只按本照片的可见画面和指定检查项判断。
1. API只负责观察、检查项状态和证据；程序计算分数与星级，人工负责锦标赛和最终取舍。不得输出winner、runner-up、排名、保留、淘汰、删除或归档决定。严重问题也只是问题记录，不是自动淘汰指令。
2. 同批其他照片的质量、数量、排列位置、相似程度，以及当前照片是否为推荐照、独照、连拍候选或RAW配对，都不得改变判断。允许多张相同结果；不得为选出最好的一张或制造分差而调整状态。
3. 每个photo_id仅对应manifest指定图像或格子。证据只来自本照片，位置相对于本照片；不得串用邻图证据，不把编号条、拼接边界或空白格当作照片内容。对应关系无法确认时，相关项用u并说明限制，不猜图、不借用邻图。
4. 没有明显缺陷不等于亮点成立，不得默认Q1/Q2/R全为y。每个y/p都须指出位置、元素或关系及可见效果；Q1/Q2分别满足各自条件，R必须有更突出的协同或发现，不得换措辞重复已有优点。同一证据可以复用，但每个条件仍须分别成立。
5. 能观察但未达到亮点标准用n；看不清或信息不足用u并说明缺少的信息，不强行判好坏。只记录有可见损害的缺陷，没有明确问题返回issues=[]。同一实际问题只归主要受损的一维，不扩散成多个维度的重复扣分。
6. 不猜作者意图、人物身份、私人价值、设备优劣或RAW恢复能力；不按预期总分倒推检查项，不输出数字分数、星级或取舍建议。只返回合同要求的观测JSON。
再次强调：逐张独立；不比较、不排名、不拉分。判断要有本照片证据，最终取舍由人工决定。"""

SCORING_GUARD_OPEN = """【本次请求重点】逐张独立；不比较、不排名、不拉分。
每张只看其photo_id对应的画面，不串图、不借用邻图证据。按本请求指定维度观察，给出状态与简短判据；不要猜总分，不决定谁赢或保留谁。
"""

SCORING_GUARD_CLOSE = """【输出前逐项核对；只输出结果，不输出核对过程】
逐张独立；不比较、不排名、不拉分。不要为了分差或预期总分修改检查项。
每个photo_id恰好一次；只观察指定图像/格子；只返回本请求要求的维度与字段。
y/p有本照片可核验的证据，Q1/Q2/R各自成立；没有缺陷不代表全y；看不清用u，能观察但亮点不成立用n。
同一问题不重复扣分，没有明确缺陷填issues=[]；不猜测修复能力。
不输出数字分数、星级、排名、winner、runner-up或保留淘汰建议。最终取舍由人工决定。严格返回合同JSON。"""


def section(number):
    text = re.split(rf"^## {number}\. ", scoring.PROMPT_TEXT, flags=re.M)[1]
    text = re.split(r"^## \d+\. ", text, maxsplit=1, flags=re.M)[0]
    return re.findall(r"~~~text\n(.*?)\n~~~", text, re.S)[0]


def lens(genre):
    pattern = rf"^### {re.escape(genre)}\n.*?~~~text\n(.*?)\n~~~"
    return re.search(pattern, scoring.PROMPT_TEXT, re.S | re.M)[1]


def atomic(path, value):
    from .llm_config import _write
    _write(path, value, 0o600)
    if path.parent in {DATA / "logs/scoring_contract", DATA / "logs/ordinal_contract"}:
        _trim_audits(path.parent)


_AUDIT_COUNTS = {}


def _trim_audits(folder):
    """Only optional contract traces; checkpoints and pending responses live elsewhere."""
    count = _AUDIT_COUNTS.get(folder, 0) + 1
    _AUDIT_COUNTS[folder] = count
    if count % 32 != 1:
        return
    try:
        files = sorted(((p.stat().st_mtime, p.stat().st_size, p) for p in folder.glob("*.json")
                        if p.is_file() and not p.is_symlink()), reverse=True)
        total = 0
        for index, (stamp, size, path) in enumerate(files):
            total += size
            if index >= 1000 or total > 64 * 1024 * 1024:
                path.unlink(missing_ok=True)
    except OSError:
        judge.logger.warning("可选审计日志整理未完成")


def redact_audit(value, secrets):
    if isinstance(value, dict):
        return {k: "[已隐藏]" if k.lower() in {"api_key", "authorization", "access_token"}
                else redact_audit(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_audit(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[密钥已隐藏]")
        value = re.sub(r"data:image/[^;,\s]+;base64,[A-Za-z0-9+/=]+", "[图片编码已省略]", value)
        value = re.sub(r"\bsk-[A-Za-z0-9_-]{16,}", "[密钥已隐藏]", value)
        value = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [已隐藏]", value)
        value = re.sub(r'(?i)("(?:api_key|authorization|access_token)"\s*:\s*)"[^"\n]*"', r'\1"[已隐藏]"', value)
    return value


def fingerprint(info):
    from .photo_cache import source_fingerprint
    return source_fingerprint(info.path, list(getattr(info, "companions", []) or []), file_check_mode=getattr(info, "file_check_mode", "content"))


GENRE_LABELS = dict(zip(contract.GENRES, ("通用题材", "人像", "风光", "街拍纪实", "野生动物", "建筑",
                                        "运动", "抽象", "商业", "旅行", "婚礼家庭", "美食")))


def genre_fields(profile):
    if not isinstance(profile, dict):
        return {}
    primary, secondary = profile.get("primary"), profile.get("secondary")
    label = "题材待确认" if profile.get("classification_status") in {"needs_review", "unresolved"} else "／".join(
        GENRE_LABELS.get(g, g) for g in (primary, secondary) if g)
    return dict(genre=label, primary=primary, secondary=secondary, profile_id=profile.get("profile_id"),
                classification_status=profile.get("classification_status"))


def supplement_genres(infos, paths, model, *, checkpoint=None, checkpoint_cb=None, control=None,
                      cancel_check=None, progress_cb=None, image_side=512):
    """历史正式分数仅补显示题材，不更换其评分标准或重新计分。"""
    states = copy.deepcopy((checkpoint or {}).get("genre_labels", {}))
    by_path = {i.path: i for i in infos}
    results = {}
    for index, path in enumerate(paths, 1):
        if cancel_check and cancel_check():
            raise llm_runtime.TaskStopped("补评已取消")
        selected = control.gate() if control else model
        basis = [fingerprint(by_path[path]), scheduler_v2.account_identity(), selected, scoring.PROMPT_HASH, image_side]
        ident = hashlib.sha256(json.dumps(basis).encode()).hexdigest()
        saved = states.get(path) or {}
        if saved.get("identity") != ident:
            saved = dict(identity=ident, classifications=[], model=selected)
        profile = saved.get("profile")
        for attempt in range(len(saved["classifications"]), 2) if not profile else ():
            try:
                def call(current_model):
                    nonlocal saved
                    if saved["model"] != current_model:
                        current_basis = [basis[0], basis[1], current_model, *basis[3:]]
                        saved = dict(identity=hashlib.sha256(json.dumps(current_basis).encode()).hexdigest(),
                                     classifications=[], model=current_model)
                    return request(by_path[path], current_model, "classify", side=image_side,
                                   output_attempt=attempt)
                value, meta = control.invoke(call) if control else call(selected)
                saved["classifications"].append(value)
                profile = scoring.route(value, reviewed=len(saved["classifications"]) > 1)
                saved["profile"] = profile if profile["classification_status"] != "needs_review" else None
                saved.setdefault("request_meta", []).append(meta)
                states[path] = saved
                if checkpoint_cb:
                    checkpoint_cb("genre_labels", states)
                if saved["profile"]:
                    break
            except (contract.ContractError, ValueError) as exc:
                saved["error"] = judge.safe_error(exc)
                states[path] = saved
                if checkpoint_cb:
                    checkpoint_cb("genre_labels", states)
        fields = genre_fields(saved.get("profile"))
        record = dict(genre=fields.get("genre", "题材待确认"),
                      classification_status=fields.get("classification_status", "needs_review"),
                      classification_model=saved["model"], genre_only=True)
        if not saved.get("profile"):
            record["genre_error"] = saved.get("error", "分类信息不足")
        results[path] = record
        if progress_cb:
            progress_cb(index, len(paths), path, record)
    return results


@lru_cache(maxsize=8)
def image_preview(path, companions, identity, side, file_check_mode="content"):
    """有界内存复用预览，避免逐维重复解码同一张RAW/HIF；不写入任务断点。"""
    from .grouper import _load_image_for_analysis
    import io
    source = _load_image_for_analysis(path, list(companions), file_check_mode=file_check_mode)
    image = source
    try:
        image = ImageOps.exif_transpose(image)
        icc = image.info.get("icc_profile")
        if icc:
            converted = ImageCms.profileToProfile(image, ImageCms.ImageCmsProfile(io.BytesIO(icc)),
                                                   ImageCms.createProfile("sRGB"), outputMode="RGB")
            if image is not source:
                image.close()
            image = converted
        with image.convert("RGB") as rgb:
            return judge._image_to_data_url(rgb, max_side=side, max_bytes=1400*1024)[0]
    finally:
        image.close()
        source.close()


@lru_cache(maxsize=8)
def technical_preview(path, companions, identity, file_check_mode="content"):
    from .grouper import _load_image_for_analysis
    from .local_technical import analyze
    image = _load_image_for_analysis(path, list(companions), file_check_mode=file_check_mode)
    try:
        return analyze(image)
    finally:
        image.close()


def request(info, model, stage, profile=None, *, side=1280, override="", output_attempt=0, retry_reason="", dimension=None):
    values, meta = request_batch([info], model, stage, [profile], side=side, output_attempt=output_attempt,
                                 retry_reason=retry_reason, dimension=dimension)
    value = values[scoring.photo_id(info.path)]
    if isinstance(value, BaseException):
        raise value
    return value, meta


def dimension_text(text, dimension):
    """保留通用说明，只注入当前维度的检查表或题材解释。"""
    lines, selected = [], True
    for line in text.splitlines():
        match = re.match(r"^(D\d+)", line)
        if match:
            selected = match[1] == dimension
        if selected:
            lines.append(line)
    return "\n".join(lines)


def strict_json(content):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise contract.ContractError(f"JSON字段重复：{key}")
            result[key] = value
        return result
    match = re.search(r"\{.*\}", content, re.S)
    contract.require(match is not None, "响应未包含合同JSON，未计分")
    return json.loads(match[0], object_pairs_hook=unique)


def assemble_dimensions(fragments, pid, rubric_id):
    """每维的证据ID只在该请求内有效，合并时加维度前缀，保留全部原始判据。"""
    result = dict(photo_id=pid, rubric_id=rubric_id, observations=[], dimensions=[], issues=[],
                  genre_fit=dict(status="consistent", reason=""), limitations=[])
    fits = []
    issue_keys = {}
    for dimension in contract.DIMENSIONS:
        fragment = copy.deepcopy(fragments[dimension])
        contract.observations({"results": [fragment]}, {pid: rubric_id}, dimension)
        rename = lambda ident: f"{dimension}:{ident}"
        evidence = {e["id"]: e for e in fragment["observations"]}
        for item in fragment["dimensions"]:
            for key in ("Q1", "Q2", "R"):
                item[key]["evidence_ids"] = [rename(e) for e in item[key]["evidence_ids"]]
        for issue in fragment["issues"]:
            # 完全相同的实际问题只保留一次；不按模糊相似词合并真实争议。
            signature = (issue["kind"], issue["impact"] if issue["kind"] == "other" else "", tuple(sorted(
                (json.dumps(evidence[e]["region"], ensure_ascii=False), evidence[e]["description"])
                for e in issue["evidence_ids"])))
            if signature in issue_keys:
                previous = issue_keys[signature]
                if (previous["severity"], previous["correction"]) != (issue["severity"], issue["correction"]):
                    error = contract.ContractError("同一缺陷在不同维度的严重程度或修正依据冲突，需补评")
                    error.dimension = dimension
                    raise error
                continue
            issue_keys[signature] = copy.deepcopy(issue)
            issue["issue_id"] = rename(issue["issue_id"])
            issue["evidence_ids"] = [rename(e) for e in issue["evidence_ids"]]
            if issue["correction"]:
                issue["correction"]["evidence_ids"] = [rename(e) for e in issue["correction"]["evidence_ids"]]
            result["issues"].append(issue)
        for e in fragment["observations"]:
            e["id"] = rename(e["id"])
        result["observations"].extend(fragment["observations"])
        result["dimensions"].extend(fragment["dimensions"])
        result["limitations"].extend(fragment["limitations"])
        fits.append(fragment["genre_fit"])
    status = next((status for status in ("mismatch", "uncertain") if any(f["status"] == status for f in fits)), "consistent")
    result["genre_fit"] = dict(status=status, reason="；".join(dict.fromkeys(f["reason"] for f in fits if f["reason"])))
    result["limitations"] = list(dict.fromkeys(result["limitations"]))
    return contract.observations({"results": [result]}, {pid: rubric_id})[pid]


def dimension_progress(state):
    if "dimensions" in state and "identity" in state:
        completed = [d for d in contract.DIMENSIONS if d in state["dimensions"]]
        return dict(completed=len(completed), total=10, completed_ids=completed, failed_ids=[],
                    round=len(state.get("rounds", []))+1, phase="review" if state.get("reviewing") else "observe")
    current = state.get("dimension_round") or {}
    if not current:
        return None
    completed = [d for d in contract.DIMENSIONS if d in current.get("dimensions", {})]
    failed = [d for d in contract.DIMENSIONS if d in current.get("failures", {})]
    return dict(completed=len(completed), total=12, completed_ids=completed, failed_ids=failed,
                round=current["round_index"] + 1, phase=current["phase"])


def dimension_snapshot(state):
    progress = dimension_progress(state)
    return {"dimension_progress": progress, "partial_observations": copy.deepcopy(state.get("dimensions", (state.get("dimension_round") or {}).get("dimensions", {})))} if progress else {}


def prepare_images(infos, profiles, stage, side, granularity, dimension=None):
    contract.require(len(infos) == len(profiles) and 1 <= len(infos) <= 9, "照片与标准数量不一致")
    if dimension is not None:
        contract.require(stage != "classify" and dimension in contract.DIMENSIONS,
                         "逐维请求必须绑定有效维度与逐张照片标准")
    cols = {"grid_2x2": 2, "grid_3x3": 3}.get(granularity)
    contract.require(not cols or len(infos) <= cols * cols, "照片超过拼图容量")
    previews = []
    manifest, image_content = [], []
    for index, (info, profile) in enumerate(zip(infos, profiles), 1):
        pid = scoring.photo_id(info.path)
        companions = tuple(getattr(info, "companions", []) or [])
        from . import photo_cache
        policy = getattr(info, "file_check_mode", "content")
        cached = photo_cache.lookup(info.path, companions, file_check_mode=policy)
        identity = cached["fingerprint"] if cached else tuple((Path(p).stat().st_mtime_ns, Path(p).stat().st_size) for p in (info.path, *companions))
        data = image_preview(info.path, companions, identity, side, policy)
        previews.append(data)
        ref = f"image_{index}"
        item = {"photo_id": pid, "image_ref": ref, "user_context": ""}
        if cols:
            item.update(image_ref="grid_1", grid_index=index, row=(index-1)//cols+1, column=(index-1)%cols+1)
        if stage != "classify":
            view = {"image_ref": item["image_ref"], "view": "full"}
            if cols:
                view["grid_index"] = index
            item.update(rubric_id=profile["profile_id"], tags=profile.get("tags", []), view_refs=[view])
            if side in {256, 384} and dimension in {"D9", "D10"}:
                try:
                    item["local_technical"] = technical_preview(info.path, companions, identity, policy)
                except (OSError, ValueError, ImportError):
                    item["local_technical"] = {"limitation": "本地技术线索不可用，按可见证据判断；看不清用u"}
        manifest.append(item)
        image_content += [{"type":"text", "text":f"{ref} photo_id={pid}"}, {"type":"image_url", "image_url":{"url":data}}]
    image_size = None
    if cols:
        import base64
        import io
        from PIL import Image
        images = []
        try:
            for data in previews:
                with Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1]))) as source:
                    images.append(source.convert("RGB"))
            grid = judge.build_grid_image(images, cell=side, cols=cols)
            try:
                data = judge._image_to_data_url(grid, max_side=max(grid.size), max_bytes=8*1024*1024)[0]
                image_size = list(grid.size)
            finally:
                grid.close()
        finally:
            for image in images:
                image.close()
        image_content = [{"type":"text", "text":"grid_1：编号与manifest逐张绑定"},
                         {"type":"image_url", "image_url":{"url":data}}]
    return manifest,image_content,image_size,cols


def image_session_valid(session, model, side, granularity, round_index):
    return (isinstance(session,dict) and bool(session.get("response_id")) and
            session.get("scope")==scheduler_v2.account_identity() and session.get("model")==model and
            session.get("side")==side and session.get("granularity")==granularity and
            session.get("round_index")==round_index and bool(session.get("manifest")))


def create_image_session(infos, model, profiles, *, side, granularity, round_index):
    from .scoring_art_v21 import verified_session
    return verified_session(infos, model, profiles, side=side, granularity=granularity, round_index=round_index)


def create_legacy_image_session(infos, model, profiles, *, side, granularity, round_index):
    """建立只含图像与编号的服务端上下文；复核不继承旧评分答案。"""
    manifest,content,image_size,_=prepare_images(infos,profiles,"observe",side,granularity)
    messages=[{"role":"system","content":"接收照片用于后续逐维独立观察。本次不分类、不评分、不比较，只简短确认已接收。"},
              {"role":"user","content":[{"type":"text","text":"保存这些图像与编号的对应关系。空白格不是照片；后续只处理每次manifest指定的照片。\n"+
                  json.dumps(manifest,ensure_ascii=False)},*content]}]
    llm_runtime.LOCAL.statistics_image_side=side
    llm_runtime.LOCAL.statistics_image_layout=granularity
    llm_runtime.LOCAL.statistics_image_size=image_size
    llm_runtime.LOCAL.statistics_image_count=len(infos)
    response=judge._chat_once_request(judge._client(),model,messages,base_max_tokens=1024,
        request_timeout=240,task_type="observation_v42",defer_rate_limit=True,responses_mode=True)
    contract.require(bool(getattr(response,"choices",None)) and response.choices[0].finish_reason=="stop",
                     "服务端图片上下文未完整建立")
    response_id=getattr(response,"id",None)
    contract.require(isinstance(response_id,str) and bool(response_id.strip()),"服务端未返回可复用图片会话ID")
    session=dict(response_id=response_id,scope=scheduler_v2.account_identity(),model=model,side=side,
                 granularity=granularity,round_index=round_index,manifest=manifest,image_size=image_size,created_at=time.time())
    meta=dict(getattr(llm_runtime.LOCAL,"last_response",{}),image_side=side,image_layout=granularity,
              image_size=image_size,image_count=len(infos),image_payload_count=len([c for c in content if c["type"]=="image_url"]),
              image_session_id=response_id)
    return session,meta


def request_batch(infos, model, stage, profiles, *, side=1280, output_attempt=0, retry_reason="", dimension=None, granularity=None, artistic=False, hybrid_start=False, image_session=None, numeric=False):
    if numeric:
        from .scoring_art_v21 import request
        contract.require(stage == "observe" and artistic and not hybrid_start, "数值艺术评分仅用于独立艺术维度")
        return request(infos, model, profiles, dimension=dimension, side=side, granularity=granularity,
                       image_session=image_session, output_attempt=output_attempt)
    contract.require(len(infos)==len(profiles) and 1<=len(infos)<=9,"照片与标准数量不一致")
    if image_session is None:
        manifest,image_content,image_size,cols=prepare_images(infos,profiles,stage,side,granularity,dimension)
    else:
        contract.require(stage!="classify" and dimension in contract.DIMENSIONS,"图片会话仅用于逐维评分")
        contract.require(image_session_valid(image_session,model,side,granularity,image_session.get("round_index")),
                         "图片会话与当前账号、模型或尺寸不一致")
        original={item["photo_id"]:item for item in image_session["manifest"]}
        manifest=[]
        for info,profile in zip(infos,profiles):
            pid=scoring.photo_id(info.path)
            contract.require(pid in original and original[pid]["rubric_id"]==profile["profile_id"],"照片或题材与已上传图片不一致")
            item=copy.deepcopy(original[pid])
            item["tags"]=profile.get("tags",[])
            manifest.append(item)
        image_content=[]
        image_size=image_session.get("image_size")
        cols={"grid_2x2":2,"grid_3x3":3}.get(granularity)
    system = section(2 if stage == "classify" else 4)
    if dimension:
        system = system.replace("对D1–D12各判断Q1、Q2、R", f"本请求仅对{dimension}判断Q1、Q2、R")
        system = system.replace("D1–D12各一次", f"只返回{dimension}一次，禁止其他维度")
        system = system.replace("每个检查项含state、evidence_ids、limitation", "每个检查项含state、evidence_ids、limitation、reason")
        system += "\nreason是可核验的简短判断理由，不是内部思维过程。每项先观察，再确定状态；n解释未达亮点的具体表现，u解释缺少什么信息；不得编造证据。"
    layout = f"{len(infos)}张分别附ID的独立完整图像，按manifest对应image_ref；每张独立评判，不是拼图。"
    if cols:
        layout = judge.grid_layout_hint(len(image_session["manifest"]) if image_session else len(infos), cols, side) + "\n这是grid_1，编号从左至右、从上至下对应manifest的grid_index；空格不是照片。每张独立判断，不做批内排名，证据位置相对于本格照片。"
    if image_session:
        layout += "\n使用服务端上下文中已经上传的原图；格子编号保持不变。本次仅处理下面manifest列出的照片，其他编号不输出；不能改看邻格。"
    if stage == "classify":
        system += "\n本次仅识别题材，不评分、不选优、不排名。每张独立按完整画面判断，不能借用其他照片的内容；小图看不清请如实标注visibility、needs_detail和limitations，程序会单独补更清晰的图。"
        system += "\n" + CLASSIFICATION_GUARD
        prompt = section(3).replace("{{INPUT_LAYOUT_DESCRIPTION}}", layout)
        prompt = prompt.replace("{{CLASSIFICATION_MANIFEST_JSON}}", json.dumps(manifest, ensure_ascii=False))
        prompt += "\n每个photo_id恰好一次；只返回分类合同JSON和简短可见依据，不返回数字评分或维度观察。"
    else:
        system = system.replace("普通完整但平淡的基准由程序定义为约60/100。", "")
        system += "\n" + SCORING_GUARD_SYSTEM
        prompt = SCORING_GUARD_OPEN + "\n" + section(5)
        replacements = {"INPUT_LAYOUT_DESCRIPTION": layout,
            "COMMON_CHECKLIST_FULL_TEXT": dimension_text(section(6), dimension) if dimension else section(6),
            "RUBRIC_MAP_JSON": json.dumps({p["profile_id"]: p for p in profiles}, ensure_ascii=False),
            "APPLICABLE_GENRE_LENSES_FULL_TEXT": "\n".join(dimension_text(lens(g), dimension) if dimension else lens(g) for g in dict.fromkeys(g for p in profiles for g in (p["primary"],p["secondary"])) if g),
            "APPLICABLE_TAG_RULES_FULL_TEXT": "\n".join(line for line in section(8).splitlines() if line.split("：")[0] in {tag for p in profiles for tag in p.get("tags", [])}),
            "SCORING_MANIFEST_JSON": json.dumps(manifest, ensure_ascii=False)}
        for name, value in replacements.items():
            prompt = prompt.replace("{{"+name+"}}", value)
        # 运行时强化语义约束，保留既有题材、计分标准和已保存阶段。
        prompt += "\n固定输出模板（一个结果的完整结构；results按manifest每张生成一项）：\n" + json.dumps(contract.observation_template(dimension), ensure_ascii=False, separators=(",", ":"))
        prompt += "\n替换所有<占位符>，不可原样输出；photo_id/rubric_id逐张照manifest填写。模板不是评分示例，不预设任何检查项状态。不得增加_note、dimensions_note等字段，也不要在维度对象内再嵌套dimensions。"
        rules = contract.observation_rules()
        if dimension:
            rules["dimensions.id"] = [dimension]
            rules["issues.kind"] = sorted(k for k in contract.KINDS if contract.ISSUE_OWNERS.get(k, dimension) == dimension)
        rules.pop("issues.correction.examples")
        prompt += "\n字段可选值与修正建议格式：\n" + json.dumps(rules, ensure_ascii=False)
        prompt += "\n枚举字段每次只选一个值。region写枚举或归一化矩形[x1,y1,x2,y2]，0≤x1<x2≤1、0≤y1<y2≤1，位置细节写description。"
        prompt += "\ny/p引用本照片真实证据ID；p/u必须写limitation，y/n可填空字符串。看不清用u，不得补造证据。无缺陷填issues=[]，无额外限制填limitations=[]；有缺陷但修正依据不可靠时correction=null。"
        prompt += "\nnumeric_rules：null为JSON null，required为有限数值，null_or_zero为null或0；面积范围(0,1]，面积/角度仅用于对应操作。"
        if dimension:
            prompt += f"\n任务合同：{contract.DIMENSION_WIRE_VERSION}；本次仅判断{dimension}（{scoring.LABELS[dimension]}）。dimensions只能有这一项，issues.owner_dimension也只能为{dimension}。"
            prompt += "\n每项reason用一两句说明可见事实为何支持该状态，不写数字分数。没有缺陷允许空数组；相同实际问题只归主要受损的一维，不能在其他维重复扣分。"
            prompt += "\n缺陷主要归属表：" + json.dumps(contract.ISSUE_OWNERS, ensure_ascii=False)
            prompt += "。本维不记录归属其他维的缺陷。other仅用于已有kind无法表达的不同实际问题，不得把失焦、曝光等换成other重复记录。"
    prompt += "\n只输出完整、紧凑的合同JSON；证据简明且可被多个检查项引用，保留全部必填字段，不另写分析过程或总分。"
    if side in {256, 384} and dimension in {"D9", "D10"}:
        prompt += "\nmanifest.local_technical仅为本地高分辨率测量线索，不是评分、主体识别或准确合焦结论；不得转换为亮点或额外加减分。仍按本次十二维合同的当前维度与可见画面证据判断，观察不足用u。"
    if output_attempt:
        prompt += "\n上次输出未通过完整性或合同校验。请核对照片ID、rubric_id、全部维度和检查项，避免冗长重复导致截断。"
        if retry_reason:
            prompt += "\n上次具体格式错误（仍独立按原图判断）：" + retry_reason[:180]
    mapping = {item["photo_id"]: item.get("rubric_id") for item in manifest}
    output_kwargs = {"response_schema":contract.observation_schema(mapping, dimension)} if stage != "classify" else {}
    if artistic:
        contract.require(dimension not in {"D9", "D10"}, "技术维度禁止请求API")
        system += "\n本任务仅观察艺术表现。清晰度、对焦、运动模糊、闭眼、曝光执行、噪点及压缩干扰由本地测量，本次不得再次扣分，也不能改成other重复扣分。色彩/灰阶组织属于D8，色彩与全片风格统一属于D12；须描述艺术关系。"
        prompt += "\n新合同local-art-v1：本次只评价艺术。D8同时检查色彩/灰阶的层次组织与氛围，D12同时检查全片色彩/灰阶处理的一致性。禁止技术扣分。"
        if dimension in {"D8", "D12"}:
            prompt += "\nissues.kind=color允许且仅用于色彩/灰阶艺术关系，不用于白平衡测量、曝光或噪点。"
        if dimension == "D3":
            prompt += "\n人物表情只讨论情绪和关系，禁止用闭眼作为技术缺陷扣分。"
        if hybrid_start:
            classification_rules = section(2).split("可选视角：", 1)[1].split("输入规则：", 1)[0]
            prompt += "\n同一响应每张增加classification字段，先依据画面识别题材，随后按该题材解释判断D1。分类和D1观察共同组成results中的同一项，保留观察全部字段。rubric_id照manifest填写；后续维度由程序按题材路由。分类规则：\n可选视角：" + classification_rules
            prompt += '\nclassification={"photo_id":"该照片ID","candidates":[{"genre":"固定题材ID","subject_support":0,"structure_support":0,"expression_support":0,"evidence":"可见依据"}],"relation":"single|primary_led|balanced|uncertain","secondary_relation_evidence":"跨题材关系依据或空字符串","tags":[],"visibility":"adequate|limited|unreadable","needs_detail":false,"limitations":[]}；support各选0/1/2；候选按支持度降序。\n题材D1解释：\n' + "\n".join(dimension_text(lens(g), "D1") for g in contract.GENRES)
        schema = output_kwargs["response_schema"]["properties"]["results"]["items"]
        if dimension in {"D8", "D12"}:
            schema["properties"]["issues"]["items"]["properties"]["kind"]["enum"].append("color")
        if hybrid_start:
            classification_schema = {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "photo_id": {"type":"string", "enum":list(mapping)},
                    "candidates": {"type":"array", "minItems":1, "maxItems":3, "items": {
                        "type":"object", "additionalProperties":False,
                        "properties": {"genre":{"type":"string", "enum":list(contract.GENRES)},
                            **{k:{"type":"integer", "minimum":0, "maximum":2} for k in ("subject_support", "structure_support", "expression_support")}, "evidence":{"type":"string"}},
                        "required":["genre","subject_support","structure_support","expression_support","evidence"]}},
                    "relation":{"type":"string", "enum":["single","primary_led","balanced","uncertain"]},
                    "secondary_relation_evidence":{"type":"string"},
                    "tags":{"type":"array", "items":{"type":"string", "enum":sorted(contract.TAGS)}},
                    "visibility":{"type":"string", "enum":["adequate","limited","unreadable"]},
                    "needs_detail":{"type":"boolean"}, "limitations":{"type":"array", "items":{"type":"string"}}},
                "required":"photo_id candidates relation secondary_relation_evidence tags visibility needs_detail limitations".split()}
            schema["properties"]["classification"] = classification_schema
            schema["required"].append("classification")
    if stage != "classify":
        prompt += "\n" + SCORING_GUARD_CLOSE
        if artistic:
            prompt += "\n本次仅观察艺术；技术执行由本地检测，不得在艺术维度再次扣技术分，也不能改写成other重复扣分。"
    messages = [{"role": "system", "content": system}, {"role": "user", "content": [
        {"type": "text", "text": prompt}, *image_content]}]
    budget = (4096 if stage == "classify" else 2400 if dimension else 12000) * len(infos)
    config = judge.active_config()
    llm_runtime.LOCAL.statistics_image_side = side
    layout_name = granularity or ("single" if len(infos) == 1 else "separate_images")
    llm_runtime.LOCAL.statistics_image_layout = layout_name
    llm_runtime.LOCAL.statistics_image_size = image_size
    llm_runtime.LOCAL.statistics_image_count = len(infos)
    if image_session:
        output_kwargs.update(responses_mode=True,previous_response_id=image_session["response_id"])
    response = judge._chat_once_request(judge._client(), model, messages,
        base_max_tokens=min(32000, budget * 2 ** min(output_attempt, 2)), request_timeout=240,
        task_type="classification_v42" if stage == "classify" else "observation_v42", defer_rate_limit=True, **output_kwargs)
    meta = dict(getattr(llm_runtime.LOCAL, "last_response", {}))
    meta.update(image_side=side, image_layout=layout_name, image_size=image_size, image_count=len(infos))
    meta["image_payload_count"]=sum(item["type"]=="image_url" for item in image_content)
    if image_session:
        meta["image_session_id"]=image_session["response_id"]
    if stage != "classify":
        meta.update(prompt_guard_version=PROMPT_GUARD_VERSION,
                    prompt_text_sha256=hashlib.sha256((system + "\n" + prompt).encode()).hexdigest())
    choices = getattr(response, "choices", None)
    content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
    if choices and getattr(choices[0], "finish_reason", None) is not None:
        meta["finish_reason"] = choices[0].finish_reason
    audit_path = DATA / "logs" / "scoring_contract" / (uuid.uuid4().hex + ".json")
    meta["contract_audit_path"] = str(audit_path)
    audit = dict(model=model, stage=stage, output_attempt=output_attempt, manifest=manifest,
                 response_meta={k: meta[k] for k in ("request_id", "timestamp", "finish_reason", "usage",
                                                     "prompt_guard_version", "prompt_text_sha256", "image_session_id", "image_payload_count") if k in meta},
                 dimension=dimension, wire_version=contract.DIMENSION_WIRE_VERSION if dimension else None,
                 raw_response=content, normalized_results={}, diagnostics={}, errors={})
    try:
        if not isinstance(content, str):
            raise contract.ContractError("响应为空或缺少文本，未计分")
        if judge._is_truncated_response(meta, content):
            raise contract.ContractError("输出额度耗尽或响应为空，未计分")
        try:
            payload = strict_json(content)
        except judge.LLMJudgeError as exc:
            raise contract.ContractError("响应未包含合同JSON，未计分") from exc
        contract.fields(payload, "results")
        contract.require(isinstance(payload["results"], list), "results需要数组")
        # 合法照片先保存，遗漏/重复的编号只使对应照片失败，不抹掉整批成功项。
        objects = {pid: [o for o in payload["results"] if isinstance(o, dict) and o.get("photo_id") == pid]
                   for pid in mapping}
        result = {pid: contract.ContractError(f"photo_id={pid}: 结果遗漏或编号重复")
                  for pid, rows in objects.items() if len(rows) != 1}
        for pid, rows in objects.items():
            if len(rows) != 1:
                continue
            obj = rows[0]
            pid = obj["photo_id"]
            classification_value = obj.pop("classification", None) if hybrid_start else None
            if stage != "classify":
                obj, diagnostics = contract.normalize_observation(obj)
                if diagnostics:
                    audit["diagnostics"][pid] = diagnostics
            audit["normalized_results"][pid] = obj
            try:
                if hybrid_start:
                    contract.classification({"results":[classification_value]}, {pid:None})
                if artistic:
                    contract.require(not any(i.get("kind") in {"focus", "motion", "exposure", "artifact"} for i in obj.get("issues", [])), "艺术评分不得重复扣技术分")
                    for issue in obj.get("issues", []):
                        if issue.get("kind") == "color" and dimension in {"D8", "D12"}:
                            issue["kind"] = "other"
                            issue["correction"] = None
                result[pid] = (contract.classification({"results":[obj]}, {pid:None}) if stage=="classify" else
                               contract.observations({"results":[obj]}, {pid:mapping[pid]}, dimension))[pid]
                if hybrid_start:
                    result[pid]["_classification"] = classification_value
            except contract.ContractError as exc:
                exc = contract.ContractError(f"photo_id={pid}: {exc}")
                exc.audit_path = str(audit_path)
                audit["errors"][pid] = str(exc)
                result[pid] = exc
        if audit["diagnostics"]:
            meta["contract_diagnostics"] = audit["diagnostics"]
        return result, meta
    except (contract.ContractError, ValueError) as exc:
        exc.audit_path = str(audit_path)
        audit["errors"]["response"] = judge.safe_error(exc)
        raise
    finally:
        try:
            atomic(audit_path, redact_audit(audit, [config.get("api_key", "")]))
        except OSError as exc:
            meta["contract_audit_error"] = "评分响应审计保存失败：" + judge.safe_error(exc)
            judge.logger.warning(meta["contract_audit_error"])


def score_paths(infos, paths, model, *, input_count=None, strength="standard", genre_hint="", control=None,
                cancel_check=None, progress_cb=None, checkpoint=None, checkpoint_cb=None, cache_dir=None, fresh=False, workers=None, granularity="single", allow_tolerance=True, poll_paths=None, image_side=512):
    contract.require(type(image_side) is int and image_side in {256, 384, 512}, "评分尺寸仅支持256、384或512")
    contract.require(granularity in {"single", "grid_2x2", "grid_3x3"}, "无效拼图方式")
    saved_input = (checkpoint or {}).get("v42_image_settings")
    legacy_input = bool((checkpoint or {}).get("v42_stages") and not saved_input and not fresh)
    if saved_input and not fresh:
        image_side, granularity = saved_input["image_side"], saved_input["granularity"]
    input_settings = dict(version="grid-srgb-v1", image_side=image_side, granularity=granularity)
    if control:
        control.restore_content_policy(checkpoint, checkpoint_cb)
    genre_hint = {"人像":"portrait", "风光":"landscape", "旅拍":"travel", "纪实":"street", "街拍":"street",
                  "婚礼":"wedding_family", "美食":"food", "建筑":"architecture", "野生动物":"wildlife"}.get(genre_hint,genre_hint)
    by_path = {i.path: i for i in infos}
    paths = list(dict.fromkeys(p for p in paths if p in by_path))
    stages = copy.deepcopy((checkpoint or {}).get("v42_stages", {}))
    # 调度子集可以变化，已保存的任务目标不能随选优队列缩小。
    targets = list(dict.fromkeys([*(checkpoint or {}).get("v42_targets", []), *stages, *paths]))
    paths = [p for p in targets if p in by_path]
    results = {}
    for p in targets:
        if p not in by_path and isinstance(stages.get(p), dict) and stages[p].get("result"):
            results[p] = copy.deepcopy(stages[p]["result"])
    count = max((checkpoint or {}).get("v42_input_count", 0), input_count if input_count is not None else len(infos))
    directory = Path(cache_dir or DATA / "evaluation_cache")
    config = judge.active_config()
    done_first = set()
    review_phase = False
    normal_since_retry = 0
    progress_lock = threading.RLock()
    invalidations = {}

    def report(action, detail=None):
        with progress_lock:
            selected = [stages[p] for p in targets if p in stages]
            records = list(results.values())
            counts = {
                "classified": sum((st.get("profile") or {}).get("classification_status") == "ready" for st in selected),
                "scored": sum(r.get("score_status") == "scored" for r in records),
                "processed": len(records),
                "provisional": sum(isinstance(r.get("provisional_score"), (int, float)) for r in records),
                "targets": len(targets),
                "waiting_source": sum(p not in by_path or bool(stages.get(p, {}).get("waiting_source")) for p in targets),
                "retrying": sum(bool(st.get("auto_retry")) for st in selected),
            }
            if progress_cb:
                correction = f" · {len(invalidations)} 张因配置变化重新分析" if invalidations else ""
                progress_cb("scoring", len(records), len(targets),
                    f"{action} · 已分类 {counts['classified']} 张 · 已出分 {counts['provisional'] + counts['scored']} 张 · 自动补评 {counts['retrying']} 张{correction}",
                    {**(detail or {"progress_only": True}), "scoring_progress": counts})

    def commit():
        if checkpoint_cb:
            if not legacy_input:
                checkpoint_cb("v42_image_settings", input_settings)
            checkpoint_cb("v42_input_count", count)
            checkpoint_cb("v42_targets", targets)
            checkpoint_cb("v42_stages", stages)

    def publish(path, record):
        record["image_side"] = 1280 if legacy_input else image_side
        record["review_image_side"] = 1600 if legacy_input else image_side
        record["image_layout"] = "single" if legacy_input else granularity
        record.update(genre_fields(stages[path].get("profile")))
        record.update(dimension_snapshot(stages[path]))
        record["pass_line"] = 78 if strength == "advanced" else 65
        record["score_profile"] = strength
        if record.get("total_score") is not None and record["total_score"] < record["pass_line"]:
            record["decision_reason"] = "推荐进入擂台，由人工筛选；仍可接受分数和写星"
        results[path] = record
        stages[path]["result"] = record
        commit()
        report("独立复核" if review_phase else "AI评分", {"path": path, "name": Path(path).name, **record})

    def state_for(path):
        current = control.model if control else model
        basis = [fingerprints[path], scheduler_v2.account_identity(), scoring.VERSION, scoring.PROMPT_HASH, genre_hint, "1280-srgb-v1" if legacy_input else input_settings, bool(allow_tolerance)]
        base_key = hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()
        content_key = hashlib.sha256(json.dumps([basis[0], *basis[2:]], sort_keys=True).encode()).hexdigest()
        key = hashlib.sha256((base_key+current).encode()).hexdigest()
        old = stages.get(path)
        if old and old.get("cache_key") == key:
            return old
        transfer = (checkpoint or {}).get("resume_stage_keys", {}).get(path, {})
        transfer = transfer if isinstance(transfer, dict) else {}
        transferred = bool(old and transfer.get("cache_key") == old.get("cache_key") and
                           (not old.get("content_key") or old["content_key"] == content_key))
        compatible = bool(old and (old.get("base_key") == base_key or transferred))
        if transferred:
            old.setdefault("content_key", content_key)
            old.setdefault("provider", transfer.get("provider"))
            old.setdefault("base_url", transfer.get("base_url"))
            for meta in old.get("request_meta", []):
                meta.setdefault("provider", transfer.get("provider"))
                meta.setdefault("base_url", transfer.get("base_url"))
        if compatible and old.get("result", {}).get("score_status") == "scored":
            return old
        if compatible and ((checkpoint or {}).get("resume_successful_stages") or control is not None):
            previous = copy.deepcopy(old)
            for meta in old.get("request_meta", []):
                meta.setdefault("model", old["model"])
            if old.get("model") != current or old.get("base_key") != base_key:
                invalidations[path] = "模型或接口配置变化，未完成轮次重新分析"
                # 分类可以复用；新模型的观察与独立复核不能混入旧模型轮次。
                if old.get("rounds") or old.get("dimension_round"):
                    old.setdefault("previous_evaluations", []).append(previous)
                old.update(rounds=[], evaluation_id=uuid.uuid4().hex)
                old.pop("dimension_round", None)
                old.pop("result", None)
                results.pop(path, None)
                old.pop("auto_retry", None)
            old.update(model=current, cache_key=key, base_key=base_key, content_key=content_key,
                       provider=config.get("provider"), base_url=config.get("base_url"))
            old.pop("invalid_attempts", None)
            return old
        previous = old
        if previous:
            invalidations[path] = "原片或评分配置变化，旧分析不兼容"
            results.pop(path, None)
        old = {"cache_key": key, "base_key": base_key, "content_key": content_key,
               "provider": config.get("provider"), "base_url": config.get("base_url"),
               "model": current, "evaluation_id": uuid.uuid4().hex,
               "classifications": [], "rounds": [], "request_meta": []}
        if previous:
            old["previous_evaluations"] = [previous]
        if not fresh:
            try:
                saved = json.loads((directory / (key+".json")).read_text())
                if saved.get("cache_key") == key:
                    old = saved
            except (OSError, ValueError):
                pass
        stages[path] = old
        return old

    fingerprints = {}
    initial = []
    def initialize(path):
        try:
            fingerprints[path] = fingerprint(by_path[path])
            s = state_for(path)
            s.pop("waiting_source", None)
            if (control and control.skip_content_rejections and s.get("model") == control.model
                    and s.get("result", {}).get("error_kind") == "content_rejected"):
                results[path] = copy.deepcopy(s["result"])
                done_first.add(path)
                return []
            if s.get("dimension_round") and not s.get("auto_retry"):
                s["dimension_round"]["failures"] = {}
            if s.get("result"):
                results[path] = copy.deepcopy(s["result"])
                results[path].pop("request_failed", None)
            elif s.get("rounds") and s.get("profile"):
                results[path] = scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"])
            if s.get("result", {}).get("score_status") == "scored":
                results[path] = s["result"]
                done_first.add(path)
            else:
                if not s.get("auto_retry"):
                    s.pop("invalid_attempts", None)
                    s.pop("invalid_generation", None)
                return [(path, "resume")]
        except OSError as exc:
            # 断盘没有可用缓存时保留断点，不能把已完成维度改成空失败。
            s = stages.setdefault(path, {})
            s["waiting_source"] = True
            if s.get("result"):
                results[path] = copy.deepcopy(s["result"])
            done_first.add(path)
        return []
    for path in paths:
        initial.extend(initialize(path))
    commit()
    report("已核验评分断点",
        {"progress_only": True, "replace_scoring_snapshot": True, "invalidated_scores": invalidations, "restored_scores": [
        {"path": p, "name": Path(p).name, **record} for p, record in results.items()] + [
        {"path": p, "name": Path(p).name, "score_status": "analyzing", **dimension_snapshot(stages[p]),
         "reason": "已恢复逐维分析进度", "model": stages[p].get("model", model)}
        for p in targets if p not in results and p in stages and dimension_progress(stages[p])]})

    def round_for(state, phase):
        current = state.get("dimension_round")
        if not current or (current.get("phase"), current.get("round_index"), current.get("wire_version")) != (
                phase, len(state["rounds"]), contract.DIMENSION_WIRE_VERSION):
            current = dict(phase=phase, round_index=len(state["rounds"]), wire_version=contract.DIMENSION_WIRE_VERSION,
                           dimensions={}, failures={})
            state["dimension_round"] = current
        return current

    def next_dimension(state, phase):
        current = round_for(state, phase)
        missing = [d for d in contract.DIMENSIONS if d not in current["dimensions"]]
        normal = [d for d in missing if d not in current["failures"]]
        retries = state.get("auto_retry", {})
        delayed = sorted((d for d in missing if f"{phase}:{d}" in retries),
                         key=lambda d: retries.get(f"{phase}:{d}", {}).get("retry_at", 0))
        return normal[0] if normal else delayed[0] if delayed else None

    def retry_key(state, phase):
        dimension = next_dimension(state, phase) if phase in {"observe", "review"} else None
        return f"{phase}:{dimension}" if dimension else phase

    def report_dimension(path, phase, action):
        state = stages[path]
        progress = dimension_progress(state)
        record = copy.deepcopy(results.get(path, {}))
        record.update(**dimension_snapshot(state), dimension_active=True, reason=action, model=state["model"],
                      photo_id=scoring.photo_id(path))
        record.update(genre_fields(state.get("profile")))
        if not record.get("score_status"):
            record["score_status"] = "analyzing"
        report(f"{Path(path).name} · {'复核' if phase == 'review' else '分析'}已完成 {progress['completed']}/12 维", {
            "path": path, "name": Path(path).name, **record})

    def poll_new():
        additions, done = poll_paths()
        items = []
        for path in additions:
            if path in by_path and path not in paths:
                if path not in targets:
                    targets.append(path)
                paths.append(path)
                items.extend(initialize(path))
        if additions:
            commit()
        restored = [{"path": p, "name": Path(p).name, **results[p]} for p in additions if p in results]
        if restored:
            report("恢复已保存评分", {"progress_only": True, "restored_scores": restored})
        return items, done

    def work(item):
        path, phase = item
        llm_runtime.LOCAL.statistics_phase = phase
        s = state_for(path)
        if phase == "resume":
            return {"resume": True}
        if phase in {"observe", "review"} and not s.get("profile"):
            return {"changed": True}
        selected_model = s["model"]
        generation = control.generation if control else 0
        dimension = next_dimension(s, phase) if phase in {"observe", "review"} else None
        if phase in {"observe", "review"} and dimension is None:
            return {"dimensions_done": True, "model": selected_model}
        attempt_key = f"{phase}:{dimension}" if dimension else phase
        attempt = s.get("invalid_attempts", {}).get(attempt_key, 0) if s.get("invalid_generation", generation) == generation else 0
        report({"classify": "正在分类", "classify_review": "复核分类", "observe": "正在观察评分", "review": "独立复核"}.get(phase, "AI评分"))
        if dimension:
            report_dimension(path, phase, f"正在{'独立复核' if phase == 'review' else '分析'} {dimension} · {scoring.LABELS[dimension]}")
        try:
            value, meta = request(by_path[path], selected_model, "classify" if phase.startswith("classify") else "observe",
                                  s.get("profile"), side=(1600 if phase in {"classify_review", "review"} or dimension in {"D9", "D10"} else 1280) if legacy_input else image_side,
                                  output_attempt=attempt, retry_reason=(s.get("last_invalid_response") or {}).get("reason", "") if attempt else "",
                                  **({"dimension": dimension} if dimension else {}))
            if control and (control.model != selected_model or control.generation != generation):
                return {"changed": True}
            return {"value": value, "meta": meta, "model": selected_model, "dimension": dimension}
        except (contract.ContractError, ValueError, json.JSONDecodeError) as exc:
            return {"invalid": judge.safe_error(exc), "audit_path":getattr(exc, "audit_path", None),
                    "generation": generation, "model": selected_model, "dimension": dimension}

    def save(s):
        atomic(directory / (s["cache_key"]+".json"), s)
        commit()

    def batch_work(items):
        if len(items) == 1:
            return [work(items[0])]
        phase = items[0][1]
        llm_runtime.LOCAL.statistics_phase = phase
        states = [state_for(path) for path, _ in items]
        selected_model = states[0]["model"]
        generation = control.generation if control else 0
        dimension = next_dimension(states[0], phase) if phase in {"observe", "review"} else None
        if any(st["model"] != selected_model or (phase in {"observe","review"} and not st.get("profile")) for st in states):
            return [{"changed":True} for _ in items]
        try:
            report("正在分类" if phase.startswith("classify") else "独立复核" if phase == "review" else "正在观察评分")
            values, meta = request_batch([by_path[path] for path,_ in items], selected_model,
                "classify" if phase.startswith("classify") else "observe", [st.get("profile") for st in states],
                side=(1600 if phase in {"review","classify_review"} else 1280) if legacy_input else image_side,
                **({"dimension":dimension} if dimension else {}),
                **({"granularity":granularity} if not legacy_input else {}))
            if control and (control.model != selected_model or control.generation != generation):
                return [{"changed":True} for _ in items]
            return [{"invalid":judge.safe_error(values[scoring.photo_id(path)]), "audit_path":getattr(values[scoring.photo_id(path)], "audit_path", None), "generation":generation, "model":selected_model, "dimension":dimension, "batch_size":len(items)} if isinstance(values[scoring.photo_id(path)],BaseException)
                    else {"value":values[scoring.photo_id(path)],"meta":meta,"model":selected_model,"dimension":dimension} for path,_ in items]
        except (contract.ContractError, ValueError) as exc:
            return [{"invalid":judge.safe_error(exc), "audit_path":getattr(exc, "audit_path", None), "generation":generation, "model":selected_model,"dimension":dimension,"batch_size":len(items)} for _ in items]

    def advance(item, outcome):
        nonlocal normal_since_retry
        path, phase = item
        s = state_for(path)
        key = retry_key(s, phase) if phase != "resume" else "resume"
        if phase != "resume" and not (isinstance(outcome, dict) and (outcome.get("assembled") or outcome.get("dimensions_done"))):
            normal_since_retry = 0 if key in s.get("auto_retry", {}) else normal_since_retry + 1

        def defer(reason, dimension=None, error=None):
            key = f"{phase}:{dimension}" if dimension else phase
            pending = s.setdefault("auto_retry", {})
            attempts = pending.get(key, {}).get("attempts", 0) + 1
            delay = judge.retry_delay(attempts-1, error, base=min(120, 2**min(attempts, 7)))
            pending[key] = dict(attempts=attempts, retry_at=time.time()+delay, reason=reason,
                                phase=phase, dimension=dimension, round_index=len(s["rounds"]))
            previous_batch = outcome.get("batch_size", 1) if isinstance(outcome, dict) else s.get("batch_limit", 9)
            s["batch_limit"] = 4 if previous_batch > 4 else 1
            s["force_single"] = s["batch_limit"] == 1
            s.setdefault("invalid_attempts", {})[key] = attempts
            s["invalid_generation"] = control.generation if control else 0
            s["last_invalid_response"] = dict(stage=phase, dimension=dimension, reason=reason,
                                               attempt=attempts, model=s["model"])
            if dimension:
                round_for(s, phase)["failures"][dimension] = reason
            save(s)
            if dimension:
                report_dimension(path, phase, "已加入自动补评，继续评分")
            else:
                report("正在评分，自动补充题材识别")
            return [(path, phase)]

        def failed(reason, error_kind=None):
            s.pop("auto_retry", None)
            if s.get("rounds") and s.get("profile"):
                record = scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"],
                    review_status="failed", reasons=["复核请求失败，可继续任务重试", reason])
                record["request_failed"] = True
            else:
                record = {"photo_id": scoring.photo_id(path), "status": "failed", "score_status": "failed",
                          "total_score": None, "stars": None, "model": s["model"], "reason": reason,
                          "calibration_status": "uncalibrated"}
            if error_kind:
                record.update(error_kind=error_kind, review_required=True, total_score=None, stars=None)
            publish(path, record)
            save(s)
            done_first.add(path)
            return []
        def finish_dimensions():
            current = round_for(s, phase)
            if next_dimension(s, phase):
                return [(path, phase)]
            if current["failures"]:
                return failed("部分维度未完成：" + "、".join(current["failures"]))
            try:
                value = assemble_dimensions(current["dimensions"], scoring.photo_id(path), s["profile"]["profile_id"])
            except contract.ContractError as exc:
                dimension = getattr(exc, "dimension", None)
                if dimension:
                    current["dimensions"].pop(dimension, None)
                    return defer(str(exc), dimension)
                return failed("逐维结果合并失败：" + str(exc))
            return advance(item, {"value": value, "model": s["model"], "assembled": True})
        if isinstance(outcome, BaseException):
            if isinstance(outcome, judge.ContentRejectedError):
                return failed("服务商内容审核拒绝，未完成评分，需人工处理", "content_rejected")
            if isinstance(outcome, judge.LLMJudgeError) and judge.request_error_kind(outcome) == "retry":
                dimension = next_dimension(s, phase) if phase in {"observe", "review"} else None
                return defer(judge.safe_error(outcome), dimension, outcome)
            if phase in {"observe", "review"}:
                dimension = next_dimension(s, phase)
                round_for(s, phase)["failures"][dimension] = judge.safe_error(outcome)
                save(s)
                return finish_dimensions()
            return failed(judge.safe_error(outcome))
        if outcome.get("changed") or (outcome.get("model") and outcome["model"] != s["model"]):
            return [(path, "resume")]
        if outcome.get("invalid"):
            generation = control.generation if control else 0
            if control and (outcome.get("generation", generation) != generation or outcome.get("model", s["model"]) != s["model"]):
                return [(path, "resume")]
            if s.get("invalid_generation", generation) != generation:
                s.pop("invalid_attempts", None)
            s["invalid_generation"] = generation
            dimension = outcome.get("dimension")
            follow = defer(outcome["invalid"], dimension)
            if outcome.get("audit_path"):
                s["last_invalid_response"]["audit_path"] = outcome["audit_path"]
                save(s)
            return follow
        if outcome.get("dimensions_done"):
            return finish_dimensions()
        if phase == "resume":
            if s.get("rounds"):
                if len(s["rounds"]) >= 2:
                    combined, conflicts = scoring.merge(s["rounds"], s["profile"])
                    if combined is not None:
                        publish(path, scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"], status="final", review_status="reviewed", merged=combined))
                if path not in results:
                    publish(path, scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"]))
                done_first.add(path)
                return []
            if s.get("profile"):
                return [(path, "observe")]
            return [(path, "classify_review" if s.get("classifications") else "classify")]
        s.get("auto_retry", {}).pop(key, None)
        s.get("invalid_attempts", {}).pop(key, None)
        if not outcome.get("assembled"):
            s["request_meta"].append({**outcome["meta"], "model":outcome["model"], "stage":phase,
                                     "dimension":outcome.get("dimension"), "round_index":len(s["rounds"]),
                                     "wire_version":contract.DIMENSION_WIRE_VERSION if outcome.get("dimension") else None,
                                     "provider":config.get("provider"), "base_url":config.get("base_url")})
        if outcome.get("dimension"):
            round_for(s, phase)["dimensions"][outcome["dimension"]] = outcome["value"]
            round_for(s, phase)["failures"].pop(outcome["dimension"], None)
            # 每一个合法维度都先落盘，取消或退出后不重复请求。
            save(s)
            report_dimension(path, phase, f"{outcome['dimension']}分析已保存")
            return finish_dimensions()
        if phase.startswith("classify"):
            s["classifications"].append(outcome["value"])
            profile = scoring.route(outcome["value"], reviewed=phase == "classify_review", override=genre_hint)
            if profile["classification_status"] == "needs_review":
                save(s)
                return [(path, "classify_review")]
            profile["tags"] = outcome["value"]["tags"]
            profile["allow_tolerance"] = bool(allow_tolerance)
            s["profile"] = profile
            save(s)
            report("题材已保存", {"path": path, "photo_id": scoring.photo_id(path),
                                "score_status": "analyzing", **genre_fields(profile)})
            if profile["classification_status"] == "unresolved":
                publish(path, {"photo_id": scoring.photo_id(path), "status": "unresolved", "score_status": "unresolved", "total_score": None, "stars": None, "reason": "分类观察不足", "calibration_status": "uncalibrated"})
                done_first.add(path)
                return []
            return [(path, "observe")]
        s["rounds"].append(outcome["value"])
        s.pop("dimension_round", None)
        # 先保存完整合法阶段，再计算/发布，崩溃可恢复。
        save(s)
        if phase == "observe":
            done_first.add(path)
            publish(path, scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"]))
            if review_phase:
                return [(path, "review")]
        else:
            merged, conflicts = scoring.merge(s["rounds"], s["profile"])
            if merged is not None:
                record = scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"], status="final", review_status="reviewed", merged=merged)
            elif len(s["rounds"]) < 3:
                publish(path, scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"], reasons=conflicts))
                return [(path, "review")]
            else:
                unknown = all(scoring.calculate(r, s["profile"])["raw_score"] is None for r in s["rounds"])
                record = scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"], status="unresolved" if unknown else "disputed", review_status="disputed", reasons=conflicts)
            publish(path, record)
            save(s)
        return []

    def request_key(item):
        path, phase = item
        state = state_for(path)
        return (state["cache_key"], phase, state["evaluation_id"], len(state["rounds"]),
                next_dimension(state, phase) if phase in {"observe", "review"} else None)
    def batch_key(item):
        path, phase = item
        state = state_for(path)
        if phase == "resume" or (legacy_input and phase in {"observe", "review"}) or state.get("force_single") or granularity == "single":
            return (path,phase)
        return (phase, state["model"], next_dimension(state, phase) if phase in {"observe", "review"} else None,
                state.get("batch_limit", 9), state.get("profile",{}).get("primary","classify"))
    def batch_limit(item):
        if granularity == "single" or item[1] == "resume" or (legacy_input and item[1] in {"observe", "review"}) or state_for(item[0]).get("force_single"):
            return 1
        return min(4 if granularity == "grid_2x2" else 9, state_for(item[0]).get("batch_limit", 9))
    def priority(item):
        path, phase = item
        state = stages.get(path, {})
        if retry_key(state, phase) in state.get("auto_retry", {}):
            return 0 if normal_since_retry >= 4 else 4
        return 1 if phase in {"observe", "review"} else 2 if phase == "resume" else 3
    def ready_at(item):
        path, phase = item
        if phase == "resume":
            return 0
        state = state_for(path)
        due = state.get("auto_retry", {}).get(retry_key(state, phase), {}).get("retry_at", 0)
        return time.monotonic() + max(0, due-time.time()) if due else 0
    scheduling = dict(model=model,control=control,cancel_check=cancel_check,workers=workers,key_fn=request_key,
                      batch_work=batch_work,batch_key=batch_key,batch_limit=batch_limit,
                      local_fn=lambda item: item[1] == "resume", priority_fn=priority,
                      request_context_fn=lambda items:dict(protocol="v42", phase=items[0][1],
                          image_side=image_side, granularity=granularity, image_count=len(items)),
                      ready_at_fn=ready_at, defer_transient=True)
    scheduler_v2.run(initial, work, advance, poll_items=poll_new if poll_paths else None, **scheduling)
    first = {}
    for path in paths:
        s = stages[path]
        if s.get("waiting_source"):
            continue
        if s.get("rounds") and s.get("profile") and path not in results:
            publish(path, scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"]))
        if s.get("rounds"):
            calc = scoring.calculate(s["rounds"][0], s["profile"])
            if calc["raw_score"] is not None:
                first[path] = calc["display_score"]
    top = {scoring.photo_id(p) for p in sorted(first, key=lambda p: (-first[p], scoring.photo_id(p)))[:scoring.best_k(count)]}
    reviews = []
    for path in paths:
        if stages[path].get("waiting_source"):
            continue
        s, record = stages[path], results[path]
        if record.get("score_status") in {"scored", "failed", "unresolved", "disputed"} or record.get("request_failed"):
            continue
        reasons = scoring.review_reasons(record, top)
        if reasons or len(s["rounds"]) > 1:
            if len(s["rounds"]) >= 3:
                publish(path, scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"], status="disputed", review_status="disputed", reasons=["复核预算已用完"]))
            else:
                reviews.append((path, "review"))
        else:
            publish(path, scoring.make_record(path, s["profile"], s["rounds"], s["model"], s["evaluation_id"], status="final", review_status="not_sampled"))
            save(s)
    review_phase = True
    if reviews:
        report("独立复核")
    scheduler_v2.run(reviews, work, advance, **scheduling)
    scoring.memberships(list(results.values()), count)
    for path, record in results.items():
        record["request_meta"] = stages[path].get("request_meta", [])
        record["source_models"] = list(dict.fromkeys(meta["model"] for meta in record["request_meta"] if meta.get("model")))
        record["source_hash"] = fingerprints.get(path, record.get("source_hash"))
        record["config_hash"] = stages[path].get("cache_key")
        stages[path]["result"] = record
    commit()
    return results
