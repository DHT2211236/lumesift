"""Conservative grouping: retrieval proposes, local geometry verifies every merge."""
import hashlib
import itertools
import json
import math
from pathlib import Path
from statistics import median

import numpy as np

from . import photo_cache, vision
from .edition import DATA
from .llm_config import _write
from .local_models_v23 import FEATURE_VERSION, MATCH_VERSION, PICK_VERSION

PROTOCOL = "dino-sift-lightglue-fgaesq-v1"
MAX_SEGMENT_PHOTOS = 12  # 先用实际长连拍验证选片收益与请求成本。


def active(config):
    return bool(config and config.get("grouping_protocol") == PROTOCOL)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _key(info):
    return _digest([FEATURE_VERSION, photo_cache.source_fingerprint(info.path, info.companions, file_check_mode=info.file_check_mode)])


def _check(cancel_check):
    if cancel_check and cancel_check():
        from .llm_runtime import TaskStopped
        raise TaskStopped("本地分组已取消，已保存特征和逐对结果")


def _camera(info):
    return (info.exif_summary or {}).get("camera")


def candidates(infos, topk=10, seconds=10, cancel_check=None):
    """No filename/mtime union; all same-camera neighbours within the time window survive top-k."""
    vectors = []
    for i in infos:
        _check(cancel_check)
        v = np.asarray(i.dinov2, dtype=np.float32)
        if v.ndim != 1 or not np.all(np.isfinite(v)) or np.linalg.norm(v) <= 0:
            raise ValueError("DINOv2特征缺失或无效：" + i.path)
        vectors.append(v / np.linalg.norm(v))
    if not vectors:
        return [], np.empty((0, 0), dtype=np.float32)
    matrix = np.stack(vectors)
    pairs = set()
    for a, i in enumerate(infos):
        _check(cancel_check)
        similarity = matrix @ matrix[a]
        similarity[a] = -np.inf
        k = min(max(0, topk), len(infos)-1)
        if not k:
            continue
        threshold = np.partition(similarity, len(infos)-k)[len(infos)-k]
        higher = np.flatnonzero(similarity > threshold)
        tied = np.flatnonzero(similarity == threshold)[:k-len(higher)]
        order = sorted(np.concatenate((higher, tied)), key=lambda b: (-similarity[b], b))
        for b in order:
            if similarity[b] >= .55:
                pairs.add(tuple(sorted((a, b))))
    times = sorted((i.timestamp, n) for n, i in enumerate(infos) if i.timestamp is not None)
    for offset, (ta, a) in enumerate(times):
        _check(cancel_check)
        for index in range(offset+1, len(times)):
            if index % 256 == 0:
                _check(cancel_check)
            tb, b = times[index]
            if tb - ta > seconds:
                break
            if _camera(infos[a]) and _camera(infos[a]) == _camera(infos[b]):
                pairs.add(tuple(sorted((a, b))))
    return sorted(pairs), matrix


def geometry(raw, strictness="standard", burst=False):
    import cv2
    p, q = (np.asarray(raw[k], dtype=np.float32).reshape(-1, 2) for k in ("points0", "points1"))
    result = dict(passed=False, reason="匹配不足", matches=len(p), inliers=0)
    if len(p) < 4 or len(p) != len(q) or not np.all(np.isfinite(p)) or not np.all(np.isfinite(q)):
        return result
    cv2.setRNGSeed(0)
    h, mask = cv2.findHomography(p, q, cv2.RANSAC, 3., maxIters=3000, confidence=.999)
    result = _geometry_result(p, q, raw, h, mask, strictness, burst)
    result["model"] = "homography"
    if result["passed"]:
        return result
    # A full homography overfits moving people and parallax. Verify a similarity transform too.
    affine, affine_mask = cv2.estimateAffinePartial2D(p, q, method=cv2.RANSAC,
        ransacReprojThreshold=3., maxIters=3000, confidence=.999)
    if affine is not None:
        alternative = _geometry_result(p, q, raw, np.vstack((affine, [0, 0, 1])), affine_mask, strictness, burst)
        alternative["model"] = "similarity"
        if alternative["passed"] or alternative["inliers"] > result["inliers"]:
            return alternative
    return result


def _geometry_result(p, q, raw, h, mask, strictness, burst):
    import cv2
    result = dict(passed=False, reason="几何验证未成立", matches=len(p), inliers=0)
    if h is None or mask is None or not np.all(np.isfinite(h)):
        return {**result, "reason": "几何验证未成立"}
    mask = mask.ravel().astype(bool)
    w0, h0 = raw["size0"]
    w1, h1 = raw["size1"]
    if min(w0, w1, h0, h1) <= 0:
        return result
    coverage = []
    for points, w, height in ((p[mask], w0, h0), (q[mask], w1, h1)):
        coverage.append(abs(cv2.contourArea(cv2.convexHull(points))) / (w * height) if len(points) >= 3 else 0.)
    corners = np.float32([[0, 0], [w0, 0], [w0, h0], [0, h0]]).reshape(1, -1, 2)
    transformed = cv2.perspectiveTransform(corners, h)[0]
    target = np.float32([[0, 0], [w1, 0], [w1, h1], [0, h1]])
    if not np.all(np.isfinite(transformed)) or not cv2.isContourConvex(transformed):
        return {**result, "reason": "视野变化过大"}
    area = abs(cv2.contourArea(transformed))
    overlap, _ = cv2.intersectConvexConvex(transformed.astype(np.float32), target)
    overlaps = [overlap / max(area, 1), overlap / (w1 * h1)]
    direction = transformed[1] - transformed[0]
    rotation = abs(math.degrees(math.atan2(float(direction[1]), float(direction[0]))))
    aspect_delta = abs(math.log((w0 / h0) / (w1 / h1)))
    result.update(inliers=int(mask.sum()), inlier_ratio=float(mask.mean()), coverage=coverage,
                  overlap=overlaps, rotation=rotation, aspect_delta=aspect_delta)
    # Initial thresholds, validated against labelled burst relations; not aesthetic calibration.
    limits = {"loose": (20, .15, .05, .6, 20), "standard": (25, .2, .10, .65, 15),
              "strict": (60, .4, .25, .85, 8)}[strictness]
    count, ratio, cover, field, angle = limits
    if burst and strictness != "strict":
        # Small moving subjects yield localized inliers; require strong DINO/time evidence outside this function.
        count, cover, field = max(count, 40), .03, .55
    passed = (result["inliers"] >= count and result["inlier_ratio"] >= ratio and min(coverage) >= cover
              and min(overlaps) >= field and rotation <= angle and aspect_delta <= .12)
    return {**result, "passed": bool(passed), "reason": "几何一致" if passed else "几何或构图差异"}


def _face_compatible(a, b):
    def reliable(info):
        vectors = info.face_embeddings or []
        details = (getattr(info, "quality", None) or {}).get("faces_detail")
        if details is None:
            return [(v, 0.) for v in vectors]
        if len(details) != len(vectors):
            return []  # Filtering changed indices; identity correspondence is unknown.
        return [(v, f["area_ratio"]) for v, f in zip(vectors, details)
                if f.get("det_score", 0) >= .75 and f.get("area_ratio", 0) >= .01]
    fa, fb = reliable(a), reliable(b)
    if not fa or not fb:
        return True  # Missing detections cannot prove a changed subject.
    va, vb = (np.asarray([v for v, _ in faces]) for faces in (fa, fb))
    va = va / np.maximum(np.linalg.norm(va, axis=1, keepdims=True), 1e-9)
    vb = vb / np.maximum(np.linalg.norm(vb, axis=1, keepdims=True), 1e-9)
    similarities = va @ vb.T
    # Require one-to-one identities, not one face matching every face in the other image.
    from scipy.optimize import linear_sum_assignment
    rows, columns = linear_sum_assignment(-similarities)
    if not np.all(similarities[rows, columns] >= .2):
        return False
    # A newly visible prominent subject is not interchangeable with the previous composition.
    return all(max((area for i, (_, area) in enumerate(faces) if i not in matched), default=0.) < .025
               for faces, matched in ((fa, set(rows)), (fb, set(columns))))


def complete_link(count, proposals, verify, cancel_check=None):
    groups = {n: [n] for n in range(count)}
    owners = list(range(count))
    for a, b in proposals:
        _check(cancel_check)
        left_id, right_id = owners[a], owners[b]
        if left_id == right_id:
            continue
        left, right = groups[left_id], groups[right_id]
        if all(verify(x, y) for x in left for y in right):
            for member in right:
                owners[member] = left_id
            left.extend(right)
            left.sort()
            del groups[right_id]
    return sorted(groups.values(), key=lambda g: g[0])


def group(infos, strictness="standard", cancel_check=None, progress=None):
    pairs, vectors = candidates(infos, cancel_check=cancel_check)
    keys = [_key(i) for i in infos]
    measured = {}

    def verify(a, b):
        a, b = sorted((a, b))
        if (a, b) in measured:
            return measured[a, b]
        _check(cancel_check)
        cosine = float(vectors[a] @ vectors[b])
        if cosine < .55 or not _face_compatible(infos[a], infos[b]):
            measured[a, b] = False
            return False
        cache_key = _digest([MATCH_VERSION, keys[a], keys[b]])
        path = DATA / "local_matches" / (cache_key + ".json")
        try:
            raw = json.loads(path.read_text())
            if raw.get("identity") != cache_key:
                raise ValueError("cache identity mismatch")
        except (OSError, ValueError):
            raw = vision.local_operation("sift_match", dict(a=infos[a], b=infos[b], keys=[keys[a], keys[b]]), cancel_check)
            raw["identity"] = cache_key
            _write(path, raw, 0o600)
        ta, tb = infos[a].timestamp, infos[b].timestamp
        burst = bool(cosine >= .9 and ta is not None and tb is not None and abs(ta-tb) <= 10
            and _camera(infos[a]) and _camera(infos[a]) == _camera(infos[b]))
        result = geometry(raw, strictness, burst)
        if not result["passed"]:
            if "aliked" not in raw:
                raw["aliked"] = vision.local_operation("sift_match", dict(a=infos[a], b=infos[b],
                    keys=[keys[a], keys[b]], algorithm="aliked"), cancel_check)
                _write(path, raw, 0o600)
            alternative = geometry(raw["aliked"], strictness, burst)
            if alternative["passed"]:
                result = alternative
        # Weak semantic similarity needs stronger geometric evidence and real capture proximity.
        if result["passed"] and cosine < .75:
            ta, tb = infos[a].timestamp, infos[b].timestamp
            result["passed"] = bool(ta is not None and tb is not None and abs(ta-tb) <= 60
                and _camera(infos[a]) and _camera(infos[a]) == _camera(infos[b])
                and result["inliers"] >= 60 and result["inlier_ratio"] >= .4
                and min(result["coverage"]) >= .10)
        measured[a, b] = result["passed"]
        if progress:
            progress(len(measured), len(pairs), result["reason"])
        return result["passed"]

    # Strongest evidence first; the merge still checks every cross-pair.
    def priority(pair):
        _check(cancel_check)
        return -float(vectors[pair[0]] @ vectors[pair[1]]), pair
    proposals = sorted(pairs, key=priority)
    with vision.model_session():
        indices = complete_link(len(infos), proposals, verify, cancel_check)
    if progress:
        total = max(len(pairs), len(measured))
        progress(total, total, f"几何分组完成：{len(indices)}组")
    return [[infos[n] for n in members] for members in indices]


def split_long_groups(groups, limit=MAX_SEGMENT_PHOTOS):
    """Keep capture runs contiguous and give each run a bounded comparison budget."""
    for group in groups:
        if len(group) <= limit:
            yield group
            continue
        photos = sorted(group, key=lambda i: (i.timestamp, i.path)) if all(
            i.timestamp is not None for i in group) else list(group)
        gaps = [b.timestamp - a.timestamp if a.timestamp is not None and b.timestamp is not None
                and b.timestamp > a.timestamp and _camera(a) == _camera(b) else 0.
                for a, b in zip(photos, photos[1:])]
        cadence = median(g for g in gaps if g > 0) if any(gaps) else 0.

        def visual_break(a, b):
            if a.dinov2 is None or b.dinov2 is None:
                return 0.
            va, vb = np.asarray(a.dinov2), np.asarray(b.dinov2)
            if va.ndim != 1 or va.shape != vb.shape:
                return 0.
            norm = np.linalg.norm(va) * np.linalg.norm(vb)
            if not np.isfinite(norm) or norm <= 0:
                return 0.
            return max(0., .85 - float(va @ vb / norm))

        remaining = math.ceil(len(photos) / limit)
        start = 0
        while remaining > 1:
            count = len(photos) - start
            ideal = count // remaining
            lo = max(2, ideal - 2, count - (remaining - 1) * limit)
            hi = min(limit, ideal + 2, count - (remaining - 1) * 2)

            def priority(end):
                gap = gaps[end - 1]
                return (gap if gap >= max(.5, 2.5 * cadence) else 0.,
                        visual_break(photos[end - 1], photos[end]), -abs(end - start - ideal), -end)

            end = max(range(start + lo, start + hi + 1), key=priority)
            yield photos[start:end]
            start = end
            remaining -= 1
        yield photos[start:]


def recommend(group, config, cancel_check=None):
    ordered = sorted(group, key=lambda i: i.path)
    paths = [i.path for i in ordered]
    if len(group) == 1:
        return dict(images=paths, best=paths[0], runner_up=None, selected=paths,
                    recommendation_status="single", pick_reason="独照直接进入评级", scores={}, losers={},
                    recommendation_protocol=PICK_VERSION)
    values = {p: [] for p in paths}
    with vision.model_session():
        for a, b in itertools.combinations(ordered, 2):
            _check(cancel_check)
            identity = _digest([PICK_VERSION, _key(a), _key(b)])
            path = DATA / "local_picks" / (identity + ".json")
            try:
                value = json.loads(path.read_text())
                if value.get("identity") != identity or not all(math.isfinite(s) and 1 <= s <= 10 for s in value["scores"]) or len(value["scores"]) != 2:
                    raise ValueError("invalid pair cache")
            except (OSError, ValueError, KeyError, TypeError):
                value = vision.local_operation("fgaesq_pair", dict(a=a, b=b, pair_id=identity), cancel_check)
                value["identity"] = identity
                _write(path, value, 0o600)
            for p, score in zip((a.path, b.path), value["scores"]):
                values[p].append(score)
    means = {p: float(np.mean(scores)) for p, scores in values.items()}
    ranked = sorted(paths, key=lambda p: (-means[p], p))
    selected = ranked[:2]
    return dict(images=paths, best=selected[0], runner_up=selected[1] if len(selected) > 1 else None,
                selected=selected, recommendation_status="recommended", pick_reason="FGAesQ 组选优：首选与次选分别评级",
                local_results={p: dict(recommendation=means[p], model=PICK_VERSION) for p in paths},
                recommendation_protocol=PICK_VERSION, scores={}, losers={})
