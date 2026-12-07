"""LLM 分组、组内推荐与全体独立评分编排。

分组沿用重叠网格和跨批视觉复核。多图组每批推荐最佳和备选，
大组保留双候选逐轮收敛，最终再次推荐；失败返回 unknown。
所有照片均独立评分，推荐与分数都只供人工参考，不产生最终淘汰。

输出按时间排序的组字典：images、best（未知为 None）、runner_up、
pick_reason、recommendation_status、review_reasons、rounds、scores。
兼容 losers 键保存比较建议；scores 包含全体照片，不对非最佳归零。
"""
from __future__ import annotations

import os
import logging
import heapq
import hashlib
import json
import math
import threading
import time
import contextvars
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import islice

from PIL import Image

from pic_selecter import llm_judge
from pic_selecter.llm_runtime import (
    TaskControl, TaskStopped, ScoreCache, worker_ceiling, limiter,
    probe_is_fresh, probe_concurrency_decreasing, store_probe_result,
    NoStableConcurrencyError,
)


def _invoke(control, model, fn):
    return control.invoke(fn) if control is not None else fn(model)


def _probe_score_concurrency(batches, limit, invoke_batch, score_limiter,
                             cancel_check=None, control=None):
    """以待评分批次发起限量真实请求，必须观测到档位请求重叠。"""
    if cancel_check and cancel_check():
        raise TycoonCancel()
    if limit == 1:
        return {"ok": False, "results": []}
    samples = list(batches[:limit])
    if len(samples) < limit:
        return None
    barrier = threading.Barrier(limit)
    score_limiter.set_probe_limit(limit)
    errors = []
    results = []
    run_error = []
    lock = threading.Lock()

    def run(sample):
        if cancel_check and cancel_check():
            raise TycoonCancel()
        try:
            barrier.wait(timeout=30)
            from pic_selecter.llm_runtime import worker_scope
            with worker_scope(control, probe=True):
                result = invoke_batch(sample)
            with lock:
                results.append(result)
            return True
        except BaseException as exc:
            with lock:
                errors.append(exc)
            if not isinstance(exc, llm_judge.RateLimitError):
                run_error.append(exc)
            try:
                barrier.abort()
            except Exception:
                pass
            return False

    parent_context = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=limit, thread_name_prefix="score-concurrency-probe") as pool:
        futures = [pool.submit(parent_context.copy().run, run, sample) for sample in samples]
        outcomes = [future.result() for future in futures]
    fatal = next((error for error in errors if isinstance(
        error, (llm_judge.AuthenticationError, llm_judge.BalanceInsufficientError,
                TycoonCancel, TaskStopped))), None)
    if fatal:
        score_limiter.set_probe_limit(1)
        fatal.probe_results = results
        raise fatal
    if run_error:
        score_limiter.set_probe_limit(1)
        run_error[0].probe_results = results
        raise run_error[0]
    if errors:
        score_limiter.set_probe_limit(1)
    return {"ok": all(outcomes) and not errors, "results": results}


def _parallel_calls(fn, items, control=None, workers=None):
    """有界投递；全波收齐后聚合错误，最多补试两轮失败项。

    结果始终是 ``(args, value)``，失败也作为 value 返回，避免消费方在
    ``LLMJudgeError`` 上提前拆包。
    """
    from pic_selecter.llm_runtime import worker_scope, LOCAL
    limit = max(1, min(workers or worker_ceiling(), worker_ceiling()))
    remaining = list(items)
    completed_count = 0
    max_rounds = 3 if control is not None else 1
    failures = []
    retry_round = 0
    auto_attempt = 0
    parent_context = contextvars.copy_context()
    while remaining and retry_round < max_rounds:
        if control:
            control.gate()
        failures = []
        fatal = None
        decision_error = None
        iterator = iter(remaining)
        with ThreadPoolExecutor(max_workers=limit, thread_name_prefix="photo-ai") as pool:
            pending = {}
            def run(args):
                with worker_scope(control):
                    previous = getattr(LOCAL, "output_attempt", 0)
                    LOCAL.output_attempt = auto_attempt
                    try:
                        return fn(*args)
                    finally:
                        LOCAL.output_attempt = previous
            def submit_one():
                if fatal is not None or decision_error is not None:
                    return
                try:
                    args = next(iterator)
                except StopIteration:
                    return
                pending[pool.submit(parent_context.copy().run, run, args)] = args
            for _ in range(limit):
                submit_one()
            while pending:
                for future in as_completed(tuple(pending)):
                    args = pending.pop(future)
                    try:
                        result = future.result()
                        completed_count += 1
                        # 结果即时交给上层消费，避免大批量任务等整波完成后才推进进度。
                        yield args, result
                    except (TycoonCancel, TaskStopped) as exc:
                        fatal = fatal or exc
                    except (llm_judge.AuthenticationError, llm_judge.BalanceInsufficientError) as exc:
                        if control and control.on_pause:
                            decision_error = decision_error or exc
                            failures.append((args, exc))
                        else:
                            fatal = fatal or exc
                            if control:
                                control.fail(exc)
                    except llm_judge.RequestConfigurationError as exc:
                        fatal = fatal or exc
                        if control:
                            control.fail(exc)
                    except llm_judge.LLMJudgeError as exc:
                        failures.append((args, exc))
                    except Exception as exc:
                        failures.append((args, llm_judge.LLMJudgeError(str(exc))))
                    if fatal is None:
                        submit_one()
                if fatal:
                    for future in pending:
                        future.cancel()
                    raise fatal
        if not failures:
            if control:
                control.clear_retry()
            break
        if decision_error:
            failures.extend((args, decision_error) for args in iterator)
        rejected = [(args, exc) for args, exc in failures if isinstance(exc, llm_judge.ContentRejectedError)]
        if rejected:
            if control and decision_error:
                control.failure_summary = {str(args): str(exc)[:240] for args, exc in failures}
                control.pause(decision_error, control.generation)
                remaining = [args for args, _ in failures]
                retry_round = 0
                continue
            for args, exc in rejected:
                yield args, exc
            failures = [(args, exc) for args, exc in failures if not isinstance(exc, llm_judge.ContentRejectedError)]
            if not failures:
                break
        if control and decision_error:
            control.failure_summary = {str(args): str(exc)[:240] for args, exc in failures}
            control.pause(decision_error, control.generation)
            retry_round = 0
            auto_attempt = 0
        elif control and (control.on_pause or control.rate_limit_retries == 0):
            summary = llm_judge.LLMJudgeError(
                f"有 {len(failures)} 个批次待重试；"
                f"已完成 {completed_count} 个批次。首个错误：{failures[0][1]}")
            summary.transient = all(isinstance(exc, llm_judge.RateLimitError) or getattr(exc, "transient", False) for _, exc in failures)
            summary.retry_after = max((getattr(exc, "retry_after", None) or 0 for _, exc in failures), default=0)
            delay = llm_judge.retry_delay(auto_attempt, summary, base=min(120, 2 ** min(auto_attempt + 1, 7)))
            auto_attempt += 1
            control.note_retry(summary, delay)
            llm_judge.retry_wait(delay, control)
            retry_round = 0
        else:
            retry_round += 1
        remaining = [args for args, _ in failures]
    for args, exc in failures:
        yield args, exc


from pic_selecter.grouper import (
    RAW_EXTS,
    _load_image_for_analysis,
)

logger = logging.getLogger("pic_selecter")
_LANCZOS = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS

BATCH = llm_judge.GRID_BATCH          # 9
OVERLAP = 2                           # 相邻批重叠张数（桥接跨批连拍）
GRID_THUMB = llm_judge.GRID_CELL      # 256
SCORE_THUMB = llm_judge.SCORE_IMAGE_SIDE  # 512
CROSS_GROUP_HASH_DISTANCE = 24
CROSS_GROUP_CANDIDATE_LIMIT = 96
CROSS_GROUP_REVIEW_LIMIT = 16


class TycoonCancel(Exception):
    """编排过程中被取消。"""


def _unpack_parallel_item(item):
    """兼容调度器异常结果，禁止把异常对象当成可拆包元组。"""
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], tuple):
        return item
    return (), item


# ---------------- 并查集（跨批组合并） ----------------
class _DSU:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


# ---------------- 读图与小图 ----------------
def _is_raw(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in RAW_EXTS


def _has_raw_companion(info) -> bool:
    return bool(getattr(info, "companions_verified", True)) and any(
        _is_raw(path) for path in (getattr(info, "companions", []) or []))


def _repairable(info, path: str) -> bool:
    """RAW 本身或已核验的 RAW+预览配对，才允许显示“修”标签。"""
    return _is_raw(path) or _has_raw_companion(info)


def _resize_thumb(img: Image.Image, side: int) -> Image.Image:
    w, h = img.size
    if max(w, h) > side:
        scale = side / max(w, h)
        return img.resize((max(1, int(w * scale)), max(1, int(h * scale))), _LANCZOS)
    return img


class _ThumbnailCache:
    """单次流水线共享、线程安全的 512px 缩略图 LRU。"""

    def __init__(self, max_images=512):
        self._max_images = max_images
        self._items = OrderedDict()
        self._loading = set()
        self._condition = threading.Condition()

    def get(self, info, side: int) -> Image.Image:
        path = info.path
        with self._condition:
            while path in self._loading:
                self._condition.wait()
            thumbs = self._items.get(path)
            if thumbs is not None:
                self._items.move_to_end(path)
                if thumbs.get(SCORE_THUMB) is None:
                    return None
                if side not in thumbs:
                    thumbs[side] = _resize_thumb(thumbs[SCORE_THUMB], side)
                return thumbs[side]
            self._loading.add(path)

        try:
            img = _load_image_for_analysis(
                path, list(getattr(info, "companions", []) or []), file_check_mode=getattr(info, "file_check_mode", "content"))
            img = img.convert("RGB")
            try:
                from PIL import ImageOps
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass
            thumbs = {SCORE_THUMB: _resize_thumb(img, SCORE_THUMB)}
        except TycoonCancel:
            with self._condition:
                self._loading.discard(path)
                self._condition.notify_all()
            raise
        except Exception:
            thumbs = {SCORE_THUMB: None}

        with self._condition:
            self._loading.discard(path)
            self._items[path] = thumbs
            while len(self._items) > self._max_images:
                self._items.popitem(last=False)
            self._condition.notify_all()
            if thumbs[SCORE_THUMB] is None:
                return None
            if side not in thumbs:
                thumbs[side] = _resize_thumb(thumbs[SCORE_THUMB], side)
            return thumbs[side]


def _load(info, side: int, thumb_cache=None) -> Image.Image:
    """加载并压到长边 ≤ side（应用 EXIF 方向）；提供缓存时复用同一解码。"""
    if thumb_cache is not None:
        return thumb_cache.get(info, side)
    img = _load_image_for_analysis(info.path, list(getattr(info, "companions", []) or []), file_check_mode=getattr(info, "file_check_mode", "content"))
    img = img.convert("RGB")
    try:
        from PIL import ImageOps
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass
    return _resize_thumb(img, side)


def _ordered_infos(infos):
    """按拍摄时间排序（timestamp 缺失者排到对应位置，用 mtime 兜底）。"""
    def key(it):
        ts = it.timestamp or it.mtime or 0
        return (ts, it.path)
    return sorted(infos, key=key)


# ---------------- 阶段1：网格分组 ----------------
def _valid_group_partition(result, paths):
    if not isinstance(result, dict):
        return False
    groups, singles = result.get("groups"), result.get("singles")
    if not isinstance(groups, list) or not isinstance(singles, list):
        return False
    if any(not isinstance(group, list) or len(group) < 2 for group in groups):
        return False
    members = [p for group in groups for p in group] + singles
    return (all(isinstance(p, str) for p in members)
            and len(members) == len(paths) and set(members) == set(paths))


def _grouping_signature(ordered, strictness, groups, reviews, result, rejections=None):
    basis = [1, BATCH, OVERLAP, CROSS_GROUP_HASH_DISTANCE, CROSS_GROUP_CANDIDATE_LIMIT, CROSS_GROUP_REVIEW_LIMIT,
             strictness, [(it.path, str(getattr(it, "phash", ""))) for it in ordered], groups, reviews, result]
    if rejections:
        basis.append(rejections)
    return hashlib.sha256(json.dumps(basis, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def group_all(infos, model, progress_cb=None, cancel_check=None,
              group_strictness="standard", thumb_cache=None, control=None,
              checkpoint=None, checkpoint_cb=None):
    """对全部 infos 做 LLM 网格分组。

    group_strictness: "loose"（从宽）/ "standard" / "strict"（从严）。
    返回 {"multi": [[path,...], ...], "singles": [path,...]}。
    """
    ordered = _ordered_infos(infos)
    if control:
        control.restore_content_policy(checkpoint, checkpoint_cb)
    info_by_path = {it.path: it for it in ordered}
    paths = [it.path for it in ordered]
    if cancel_check and cancel_check():
        raise TycoonCancel()
    saved = (checkpoint or {}).get("grouping_result")
    partition = {k:saved.get(k) for k in ("multi", "singles")} if isinstance(saved, dict) else None
    if partition is not None and saved.get("pending"):
        partition["pending"] = saved["pending"]
    rejection_records = dict((checkpoint or {}).get("group_rejections", {}))
    signature = _grouping_signature(ordered, group_strictness, (checkpoint or {}).get("groups", {}),
                                    (checkpoint or {}).get("group_reviews", {}), partition, rejection_records)
    if (isinstance(saved, dict) and saved.get("signature") == signature
            and (not saved.get("pending") or (control and control.skip_content_rejections
                 and saved.get("pending_model") == control.model))
            and _valid_group_partition({"groups": saved.get("multi"),
                "singles": list(saved.get("singles") or []) + list(saved.get("pending") or [])}, paths)):
        result = {"multi": [list(g) for g in saved["multi"]], "singles": list(saved["singles"])}
        if saved.get("pending"):
            result["pending"] = list(saved["pending"])
        return result
    n = len(paths)
    if n == 0:
        return {"multi": [], "singles": []}
    if n == 1:
        return {"multi": [], "singles": paths}

    dsu = _DSU(paths)
    # 滑动窗口：末批只在有新照片时开启，避免无新增内容的纯重叠批。
    step = BATCH - OVERLAP
    starts = [0]
    while starts[-1] + BATCH < n:
        starts.append(starts[-1] + step)
    total_batches = len(starts)
    rejection_lock = threading.RLock()
    def remember_rejection(key, chunk_paths, error=None, source_model=None):
        with rejection_lock:
            if error:
                rejection_records[key] = {"chunk_paths": list(chunk_paths), "model": source_model,
                    "error_kind": "content_rejected", "reason": llm_judge.safe_error(error)}
            else:
                rejection_records.pop(key, None)
            if checkpoint_cb:
                checkpoint_cb("group_rejections", rejection_records)

    def _group_work(bi, start):
        if cancel_check and cancel_check():
            raise TycoonCancel()
        chunk_paths = paths[start:start + BATCH]
        key = f"batch:{bi}"
        rejected = rejection_records.get(key, {})
        if (control and control.skip_content_rejections and rejected.get("chunk_paths") == chunk_paths
                and rejected.get("model") == control.model):
            raise llm_judge.ContentRejectedError(rejected["reason"])
        thumbs: dict[str, Image.Image] = {}
        for path in chunk_paths:
            if cancel_check and cancel_check():
                raise TycoonCancel()
            try:
                thumbs[path] = _load(info_by_path[path], GRID_THUMB, thumb_cache)
            except (TycoonCancel, TaskStopped, llm_judge.LLMJudgeError):
                raise
            except Exception as e:
                raise llm_judge.LLMJudgeError(
                    f"分组读图失败 {os.path.basename(path)}，本批待重试") from e
        batch = [{"id": p, "img": thumbs[p]} for p in chunk_paths if thumbs.get(p) is not None]
        if len(batch) != len(chunk_paths):
            raise llm_judge.LLMJudgeError("分组读图不完整，本批待重试")
        logger.info("[tycoon] 分组批次 %d/%d 输入路径：%s",
                    bi + 1, total_batches, chunk_paths)
        if len(batch) < 2:
            return chunk_paths, {"groups": [], "singles": list(chunk_paths)}
        request_model = control.model if control else model
        try:
            res = _invoke(control, model, lambda m: {**llm_judge.group_batch(batch, m, strictness=group_strictness), "source_model": m})
        except llm_judge.ContentRejectedError as exc:
            remember_rejection(key, chunk_paths, exc, control.model if control else request_model)
            raise
        if not _valid_group_partition(res, chunk_paths):
            raise llm_judge.LLMJudgeError("分组结果未完整覆盖本批照片，本批待重试")
        if key in rejection_records:
            remember_rejection(key, chunk_paths)
        return chunk_paths, res

    saved_groups = (checkpoint or {}).get("groups", {})
    cached_groups = {}
    for bi, start in enumerate(starts):
        cached = saved_groups.get(str(bi))
        chunk = paths[start:start + BATCH]
        if (isinstance(cached, dict) and cached.get("chunk_paths") == chunk
                and _valid_group_partition(cached.get("result"), chunk)):
            cached_groups[str(bi)] = cached
    if cached_groups != saved_groups and checkpoint_cb:
        checkpoint_cb("groups", cached_groups)
    pending_groups = [(bi, start) for bi, start in enumerate(starts)
                      if str(bi) not in cached_groups]
    completed = len(cached_groups)
    if progress_cb:
        progress_cb("grouping", completed, total_batches,
                    f"已恢复 {completed}/{total_batches} 批，剩余 {len(pending_groups)} 批"
                    if completed else f"AI 分组 0/{total_batches} 批")
    failures = []
    for item in _parallel_calls(_group_work, pending_groups, control):
        (bi, start), result = _unpack_parallel_item(item)
        chunk_paths = paths[start:start + BATCH]
        if isinstance(result, BaseException):
            failures.append((bi, result))
            if progress_cb:
                content_pending = isinstance(result, llm_judge.ContentRejectedError) and control and control.skip_content_rejections
                progress_cb("grouping", completed, total_batches,
                            f"分组第 {bi + 1} 批{'审核拒绝，留待人工处理' if content_pending else '待重试'}，成功 {completed}/{total_batches} 批",
                            {"batch": bi + 1, "total_batches": total_batches,
                             "group_status": "content_rejected" if content_pending else "pending_retry", "reason": str(result),
                             "batch_paths": list(chunk_paths)})
            continue
        else:
            chunk_paths, res = result
            cached_groups[str(bi)] = {"chunk_paths": chunk_paths, "result": res}
            if checkpoint_cb:
                checkpoint_cb("groups", cached_groups)
        completed += 1
        for grp in res["groups"]:
            for p in grp[1:]:
                dsu.union(grp[0], p)
        if progress_cb:
            progress_cb("grouping", completed, total_batches,
                        f"AI 分组 {completed}/{total_batches} 批",
                        {"batch": bi + 1, "total_batches": total_batches,
                         "found_groups": len(res.get("groups", [])),
                         "groups": [list(g) for g in res.get("groups", [])],
                         "batch_paths": list(chunk_paths),
                         "sample": chunk_paths[0] if chunk_paths else None,
                         "sample_name": os.path.basename(chunk_paths[0]) if chunk_paths else ""})

    unresolved_failures = [(bi, exc) for bi, exc in failures
        if not (isinstance(exc, llm_judge.ContentRejectedError) and control and control.skip_content_rejections)]
    if unresolved_failures:
        kind = llm_judge.ContentRejectedError if all(isinstance(exc, llm_judge.ContentRejectedError)
            for _, exc in unresolved_failures) else llm_judge.LLMJudgeError
        raise kind(
            f"有 {len(failures)} 个分组批次待重试，已保留 {completed}/{total_batches} 批成功结果。"
            f"首个错误：{failures[0][1]}")

    pending_paths = {p for bi, _ in failures for p in paths[starts[bi]:starts[bi] + BATCH]}

    for bi in sorted(int(key) for key in cached_groups):
        for grp in cached_groups[str(bi)]["result"]["groups"]:
            for p in grp[1:]:
                dsu.union(grp[0], p)

    # 跨窗口召回：pHash 只生成候选，是否归组仍由现有 group_batch 视觉复核决定。
    candidates = []
    reviewed_component_pairs = set()
    hash_values = []
    for it in ordered:
        try:
            hash_values.append(int(str(getattr(it, "phash", "")), 16))
        except (TypeError, ValueError):
            hash_values.append(None)
    for i, left in enumerate(ordered):
        if cancel_check and cancel_check():
            raise TycoonCancel()
        if hash_values[i] is None or left.path in pending_paths:
            continue
        for j in range(i + 1, min(n, i + BATCH * 8 + 1)):
            if (j - i) % 256 == 0 and cancel_check and cancel_check():
                raise TycoonCancel()
            if hash_values[j] is None or paths[j] in pending_paths or dsu.find(left.path) == dsu.find(paths[j]):
                continue
            distance = (hash_values[i] ^ hash_values[j]).bit_count()
            if distance > CROSS_GROUP_HASH_DISTANCE:
                continue
            item = (-distance, -(j - i), -i, -j)
            if len(candidates) < CROSS_GROUP_CANDIDATE_LIMIT:
                heapq.heappush(candidates, item)
            elif item > candidates[0]:
                heapq.heapreplace(candidates, item)
    candidates = sorted((-d, -gap, -i, -j) for d, gap, i, j in candidates)
    cached_reviews = dict((checkpoint or {}).get("group_reviews", {}))
    for _, _, i, j in candidates[:CROSS_GROUP_REVIEW_LIMIT]:
        if cancel_check and cancel_check():
            raise TycoonCancel()
        left, right = ordered[i], ordered[j]
        root_left, root_right = dsu.find(left.path), dsu.find(right.path)
        if root_left == root_right:
            continue
        roots = tuple(sorted((root_left, root_right)))
        if roots in reviewed_component_pairs:
            continue
        reviewed_component_pairs.add(roots)
        members_by_root = {}
        for path in paths:
            members_by_root.setdefault(dsu.find(path), []).append(path)
        review_paths = members_by_root[root_left] + members_by_root[root_right]
        if len(review_paths) > BATCH:
            logger.info("[tycoon] 跨组复核组成员超单批上限，改用候选照片复核：%s <> %s",
                        left.path, right.path)
            review_paths = [left.path, right.path]
        review_key = hashlib.sha256(json.dumps(review_paths, ensure_ascii=False).encode()).hexdigest()
        rejection_key = f"review:{review_key}"
        rejected = rejection_records.get(rejection_key, {})
        if (control and control.skip_content_rejections and rejected.get("chunk_paths") == review_paths
                and rejected.get("model") == control.model):
            pending_paths.update(review_paths)
            continue
        if pending_paths.intersection(review_paths):
            continue
        cached = cached_reviews.get(review_key)
        reviewed = cached.get("result") if isinstance(cached, dict) else None
        if not (isinstance(cached, dict) and cached.get("chunk_paths") == review_paths
                and _valid_group_partition(reviewed, review_paths)):
            reviewed = None
        pair = []
        for path in review_paths if reviewed is None else []:
            info = info_by_path[path]
            try:
                if cancel_check and cancel_check():
                    raise TycoonCancel()
                image = _load(info, GRID_THUMB, thumb_cache)
            except (TycoonCancel, TaskStopped, llm_judge.LLMJudgeError):
                raise
            except Exception as e:
                logger.warning("[tycoon] 跨组候选读图失败 %s：%s", info.path, e)
                image = None
            if image is None:
                break
            pair.append({"id": info.path, "img": image})
        if reviewed is None and len(pair) != len(review_paths):
            continue
        if reviewed is None:
            def review_request(selected):
                try:
                    return {**llm_judge.group_batch(pair, selected, strictness=group_strictness), "source_model": selected}
                except llm_judge.ContentRejectedError as exc:
                    remember_rejection(rejection_key, review_paths, exc, selected)
                    raise
            try:
                reviewed = _invoke(control, model, review_request)
            except llm_judge.ContentRejectedError:
                if not (control and control.skip_content_rejections):
                    raise
                pending_paths.update(review_paths)
                continue
            if not _valid_group_partition(reviewed, review_paths):
                raise llm_judge.LLMJudgeError("跨组复核结果未完整覆盖照片，本次待重试")
            cached_reviews[review_key] = {"chunk_paths": list(review_paths), "result": reviewed}
            if rejection_key in rejection_records:
                remember_rejection(rejection_key, review_paths)
            if checkpoint_cb:
                checkpoint_cb("group_reviews", cached_reviews)
        left_members, right_members = set(members_by_root[root_left]), set(members_by_root[root_right])
        if any(left_members.intersection(grp) and right_members.intersection(grp)
               for grp in reviewed.get("groups", [])):
            dsu.union(left.path, right.path)
            logger.info("[tycoon] 跨组复核确认归组：%s <> %s（pHash 距离 %d）",
                        left.path, right.path,
                        (hash_values[i] ^ hash_values[j]).bit_count())
        else:
            logger.info("[tycoon] 跨组复核未确认，保留独照：%s <> %s",
                        left.path, right.path)

    # 收集连通分量
    comp: dict[str, list] = {}
    for p in paths:
        comp.setdefault(dsu.find(p), []).append(p)
    multi, singles, pending = [], [], []
    for members in comp.values():
        if pending_paths.intersection(members):
            pending.extend(members)
        elif len(members) >= 2:
            multi.append(members)
        else:
            singles.append(members[0])
    logger.info(f"[tycoon] 分组完成：{len(multi)} 个多图组，{len(singles)} 张独照")
    partition = dict(multi=multi, singles=singles)
    if pending:
        partition["pending"] = pending
    if checkpoint_cb:
        checkpoint_cb("grouping_result", dict(**partition, pending_model=control.model if control else model,
            signature=_grouping_signature(ordered, group_strictness, cached_groups, cached_reviews,
                                          partition, rejection_records)))
    return partition


# ---------------- 阶段1b：组内选最佳 ----------------
def _pick_for_group(group_paths, info_by_path, model,
                    progress_cb=None, idx=None, total=None,
                    cancel_check=None, thumb_cache=None, control=None):
    """仅提供比较建议；大组每批保留最佳和备选，最终再次推荐。"""
    if cancel_check and cancel_check():
        raise TycoonCancel()

    def _imgs(ps):
        out = []
        for p in ps:
            info = info_by_path.get(p)
            if info is None:
                continue
            im = None
            try:
                if cancel_check and cancel_check():
                    raise TycoonCancel()
                im = _load(info, GRID_THUMB, thumb_cache)
            except TycoonCancel:
                raise
            except Exception:
                im = None
            if im is not None:
                out.append({"id": p, "img": im})
        return out

    current = list(group_paths)
    rounds = []
    suggestions = {}
    round_no = 0
    from .llm_runtime import LOCAL
    output_attempt = getattr(LOCAL, "output_attempt", 0)
    # 重复合同错误缩小比较网格；至少三张才能让双候选逐轮收敛。
    pick_batch = max(3, BATCH // (2 ** min(max(0, output_attempt - 1), 2)))

    def _finish(result):
        result = {**result, "rounds": rounds}
        if progress_cb:
            best = result["best"]
            progress_cb("picking", idx or 1, total or 1,
                        f"AI 组内推荐 {idx or 1}/{total or 1} 组",
                        {"path": best, "name": os.path.basename(best) if best else "",
                         "group_size": len(group_paths), "group_paths": list(group_paths),
                         "pick_reason": result["reason"],
                         "runner_up": result["runner_up"],
                         "recommendation_status": result["recommendation_status"],
                         "review_reasons": result["review_reasons"], "rounds": rounds})
        return result

    if not current or len(set(current)) != len(current):
        return _finish(_unknown_recommendation("推荐输入为空或路径重复"))
    while current:
        round_no += 1
        finalists = []
        final_round = len(current) <= pick_batch
        for ci in range(0, len(current), pick_batch):
            if cancel_check and cancel_check():
                raise TycoonCancel()
            chunk = current[ci:ci + pick_batch]
            record = {"round": round_no, "batch": ci // pick_batch + 1,
                      "images": list(chunk), "final": final_round}
            try:
                imgs = _imgs(chunk)
                if len(imgs) != len(chunk):
                    failure = _unknown_recommendation("组内照片读图不完整，需要人工复核")
                    rounds.append({**record, **failure})
                    return _finish(failure)
                res = _invoke(control, model, lambda m: {**llm_judge.pick_best_in_group(imgs, m), "source_model": m})
                best, runner = res.get("best"), res.get("runner_up")
                if (res.get("recommendation_status") not in {"recommended", "single"}
                        or best not in chunk
                        or (len(chunk) > 1 and (runner not in chunk or runner == best))
                        or (len(chunk) == 1 and runner is not None)):
                    raise llm_judge.LLMJudgeError("组内推荐结果非法或未知")
                raw_losers = res.get("losers", {})
                if not isinstance(raw_losers, dict) or any(
                        p not in chunk or p == best or not isinstance(why, str) or not why.strip()
                        for p, why in raw_losers.items()):
                    raise llm_judge.LLMJudgeError("组内推荐 losers 非法")
            except (TycoonCancel, TaskStopped, llm_judge.AuthenticationError, llm_judge.BalanceInsufficientError):
                raise
            except Exception as e:
                if control is not None and isinstance(e, llm_judge.LLMJudgeError):
                    raise
                failure = _unknown_recommendation(f"组内推荐未完成：{e}")
                rounds.append({**record, **failure})
                return _finish(failure)
            rounds.append({**record, **{k: v for k, v in res.items() if k != "rounds"}})
            suggestions.update(raw_losers)
            if final_round:
                suggestions.pop(best, None)
                for p in group_paths:
                    if p != best:
                        suggestions.setdefault(p, "组内比较建议，待人工确认")
                return _finish({**res, "losers": suggestions})
            finalists.append(best)
            if runner is not None:
                finalists.append(runner)
        current = finalists


def _unknown_recommendation(reason):
    return {"best": None, "runner_up": None, "reason": reason, "losers": {},
            "recommendation_status": "unknown", "review_reasons": [reason], "rounds": [],
            "cache_version": llm_judge.RECOMMENDATION_CACHE_VERSION}


# ---------------- 阶段2：逐张评分 ----------------
def _score_one(path, info, models, strength, raw_relax=True, genre_hint="",
               thumb_cache=None, cancel_check=None):
    """评分单张（返回 path, score）。models 为候选模型列表，逐个尝试。全失败返回 None。"""
    try:
        if cancel_check and cancel_check():
            raise TycoonCancel()
        img = _load(info, SCORE_THUMB, thumb_cache)
    except TycoonCancel:
        raise
    except Exception as e:
        logger.warning(f"[tycoon] 评分读图失败 {os.path.basename(path)}: {e}")
        return path, None
    raw = _is_raw(path) or _has_raw_companion(info)
    if img is None:
        return path, None
    last_err = None
    for m in models[:1]:
        try:
            if cancel_check and cancel_check():
                raise TycoonCancel()
            res = llm_judge.score_image(img, model=m, raw_available=raw,
                                        strength=strength,
                                        raw_relax=raw_relax,
                                        genre_hint=genre_hint)
            return path, res
        except (TycoonCancel, TaskStopped, llm_judge.LLMJudgeError):
            raise
        except Exception as e:
            last_err = e
            logger.warning(f"[tycoon] 评分失败 {os.path.basename(path)} [{m}]: {e}")
    logger.warning(f"[tycoon] {os.path.basename(path)} 所有评分模型均失败：{last_err}")
    return path, None


def run_tycoon_pipeline(infos, model, strength="standard",
                        progress_cb=None, cancel_check=None,
                        score_workers=None, group_strictness="standard",
                        raw_relax=True, genre_hint="",
                        score_granularity="single", score_scope="all_images",
                        score_image_side=512, control=None, cache_dir=None,
                        checkpoint=None, checkpoint_cb=None, scoring_version="v42"):
    """完整两阶段编排。返回 list[group dict]（结构见模块 docstring）。

    strength:        评分档位 "standard"（65 分及格）/ "advanced"（78 分）。
    group_strictness: 分组严格度 "loose" / "standard" / "strict"。
    raw_relax:       RAW 是否对可后期维度放宽。
    genre_hint:      题材偏好（"auto"/空 = 自动识别）。
    score_granularity: 最后评分粒度：single / grid_2x2 / grid_3x3。
    score_scope:      selected_only 只评组内最佳与独照；未知推荐保留全组待评。
    score_image_side: 512 默认；256/384 沿用本地高分辨率线索，不确定项交人工复核。
    """
    if score_granularity not in {"single", "grid_2x2", "grid_3x3"}:
        score_granularity = "single"
    if type(score_image_side) is not int or score_image_side not in (256, 384, 512):
        raise ValueError("评分尺寸必须为256、384或512")
    if score_scope not in {"selected_only", "all_images"}:
        raise ValueError("评分范围无效")
    info_by_path = {it.path: it for it in infos}
    thumb_cache = _ThumbnailCache(max_images=512)

    # 阶段1：网格分组
    g = group_all(infos, model, progress_cb=progress_cb,
                  cancel_check=cancel_check,
                  group_strictness=group_strictness,
                  thumb_cache=thumb_cache, control=control,
                  checkpoint=checkpoint, checkpoint_cb=checkpoint_cb)
    multi = g["multi"]
    singles = g["singles"]
    pending = set(g.get("pending", []))

    def with_pending(rows):
        if not pending:
            return rows
        for path in (it.path for it in _ordered_infos(infos) if it.path in pending):
            record = {"score_status": "failed", "total_score": None, "stars": None,
                "error_kind": "content_rejected", "grouping_pending": True, "review_required": True,
                "reason": "所在批次被服务商内容审核拒绝，分组待处理；未评分，需人工处理"}
            rows.append({"images": [path], "best": None, "runner_up": None,
                "recommendation_status": "grouping_pending", "pick_reason": record["reason"],
                "review_reasons": [record["reason"]], "losers": {}, "scores": {path: record}})
        order = {it.path: i for i, it in enumerate(_ordered_infos(infos))}
        return sorted(rows, key=lambda row: order[row["images"][0]])

    for path in (it.path for it in _ordered_infos(infos) if it.path in pending):
        if progress_cb:
            total_batches = max(1, math.ceil((len(infos) - OVERLAP) / (BATCH - OVERLAP)))
            progress_cb("grouping", len((checkpoint or {}).get("groups", {})),
                total_batches, "审核拒绝照片已保存，继续其他任务",
                {"path": path, "name": os.path.basename(path), "score_status": "failed",
                 "grouping_pending": True, "error_kind": "content_rejected", "total_score": None})

    # 阶段1b：多图组选最佳
    picks = {}
    total_groups = len(multi)
    def _pick_work(i, grp):
        if cancel_check and cancel_check():
            raise TycoonCancel()
        try:
            return _pick_for_group(
                grp, info_by_path, model,
                progress_cb=None, idx=i, total=total_groups,
                cancel_check=cancel_check, thumb_cache=thumb_cache, control=control)
        except (TycoonCancel, TaskStopped, llm_judge.AuthenticationError, llm_judge.BalanceInsufficientError):
            raise
        except Exception as e:
            if control is not None and isinstance(e, llm_judge.LLMJudgeError):
                raise
            logger.warning(f"[tycoon] 组内推荐失败，需要人工复核：{e}")
            return _unknown_recommendation(f"组内推荐失败：{e}")

    saved_picks = (checkpoint or {}).get("picks", {})
    cached_picks = {}
    for i, grp in enumerate(multi, 1):
        value = saved_picks.get(str(i))
        if (isinstance(value, dict) and value.get("best") in grp
                and value.get("runner_up") in grp and value.get("runner_up") != value.get("best")
                and value.get("recommendation_status", "recommended") != "unknown"
                and isinstance(value.get("losers"), dict)
                and set(value["losers"]) == set(grp) - {value["best"]}):
            cached_picks[str(i)] = value
    if cached_picks != saved_picks and checkpoint_cb:
        checkpoint_cb("picks", cached_picks)
    pending_picks = [(i, grp) for i, grp in enumerate(multi, 1)
                     if str(i) not in cached_picks]
    for i, grp in enumerate(multi, 1):
        if str(i) in cached_picks:
            picks[tuple(grp)] = cached_picks[str(i)]

    def collect_picks(on_target=None):
        completed = len(cached_picks)
        for item in _parallel_calls(_pick_work, pending_picks, control):
            (_, grp), result = _unpack_parallel_item(item)
            completed += 1
            if isinstance(result, BaseException):
                result = _unknown_recommendation(f"组内推荐最终失败，需要人工复核：{result}")
            picks[tuple(grp)] = result
            if result.get("best") and result.get("recommendation_status") != "unknown":
                cached_picks[str(multi.index(grp) + 1)] = result
            if checkpoint_cb:
                checkpoint_cb("picks", cached_picks)
            best = result.get("best")
            if on_target and best:
                on_target(best)
            if progress_cb:
                progress_cb("picking", completed, total_groups,
                            f"AI 组内推荐 {completed}/{total_groups} 组",
                            {"path": best, "name": os.path.basename(best) if best else "",
                             "group_size": len(grp), "group_paths": list(grp),
                             "pick_reason": result.get("reason", ""),
                             "runner_up": result.get("runner_up"),
                             "recommendation_status": result.get("recommendation_status", "unknown"),
                             "review_reasons": result.get("review_reasons", []),
                             "rounds": result.get("rounds", [])})

    if scoring_version == "v42":
        import contextvars
        import queue
        from concurrent.futures import ThreadPoolExecutor
        targets = queue.Queue()
        initial_targets = list(dict.fromkeys(it.path for it in _ordered_infos(infos)
            if it.path not in pending and (score_scope == "all_images" or it.path in singles or
            any(pk.get("best") == it.path for pk in picks.values()))))
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="shiguang-picks") as producer:
            future = producer.submit(contextvars.copy_context().run, collect_picks, targets.put)

            def poll_targets():
                finished = future.done()
                if finished:
                    future.result()
                additions = []
                while True:
                    try:
                        additions.append(targets.get_nowait())
                    except queue.Empty:
                        break
                return additions, finished

            return with_pending(_score_v42_groups(infos, initial_targets, multi, singles, picks, model, strength,
                                     genre_hint, control, cancel_check, progress_cb, checkpoint,
                                     checkpoint_cb, cache_dir, score_workers, score_granularity,
                                     raw_relax, poll_paths=poll_targets, score_image_side=score_image_side))

    collect_picks()

    selected = set(singles)
    for grp in multi:
        best = picks[tuple(grp)].get("best")
        if best:
            selected.add(best)
        elif scoring_version == "legacy":
            selected.update(grp)
    score_targets = list(dict.fromkeys(it.path for it in _ordered_infos(infos)
                       if it.path not in pending and (score_scope == "all_images" or it.path in selected)))

    # 历史评分仅供兼容回归，2.0产品入口始终使用v42。
    return with_pending(_legacy_scoring(infos, model, strength, progress_cb, cancel_check, score_workers,
                           raw_relax, genre_hint, score_granularity, score_scope, score_image_side,
                           control, cache_dir, checkpoint, checkpoint_cb, info_by_path, thumb_cache,
                           multi, singles, picks, score_targets))


def _score_v42_groups(infos, score_targets, multi, singles, picks, model, strength,
                      genre_hint, control, cancel_check, progress_cb, checkpoint,
                      checkpoint_cb, cache_dir, score_workers, score_granularity, raw_relax=True, poll_paths=None, score_image_side=512):
    from .scoring_pipeline_v42 import score_paths
    scores = score_paths(infos, score_targets, model, input_count=len(infos), strength=strength,
                         genre_hint=genre_hint, control=control, cancel_check=cancel_check,
                         progress_cb=progress_cb, checkpoint=checkpoint, checkpoint_cb=checkpoint_cb,
                         cache_dir=cache_dir, workers=score_workers, granularity=score_granularity,
                         allow_tolerance=raw_relax, poll_paths=poll_paths,
                         image_side=score_image_side,
                         fresh=bool((checkpoint or {}).get("fresh_evaluation")))
    ordered_paths = [it.path for it in _ordered_infos(infos)]
    out = []
    for grp in multi:
        pk = picks[tuple(grp)]
        out.append({"images": grp, "best": pk.get("best"), "runner_up": pk.get("runner_up"),
                    "pick_reason": pk.get("reason", ""), "losers": pk.get("losers", {}),
                    "recommendation_status": pk.get("recommendation_status", "unknown"),
                    "review_reasons": pk.get("review_reasons", []), "rounds": pk.get("rounds", []),
                    "cache_version": llm_judge.RECOMMENDATION_CACHE_VERSION, "suggestion_only": True,
                    "scores": {p: scores[p] for p in grp if p in scores}})
    for path in singles:
        out.append({"images": [path], "best": path, "runner_up": None, "pick_reason": "独照",
                    "losers": {}, "recommendation_status": "single", "review_reasons": [],
                    "rounds": [], "suggestion_only": True, "scores": {path: scores[path]} if path in scores else {}})
    out.sort(key=lambda row: ordered_paths.index(row["images"][0]))
    return out


def _legacy_scoring(infos, model, strength, progress_cb, cancel_check, score_workers,
                    raw_relax, genre_hint, score_granularity, score_scope, score_image_side,
                    control, cache_dir, checkpoint, checkpoint_cb, info_by_path, thumb_cache,
                    multi, singles, picks, score_targets):
    scores: dict[str, dict] = dict((checkpoint or {}).get("scores", {}))
    total_score = len(score_targets)
    valid_targets = [p for p in score_targets if info_by_path.get(p) is not None]
    batch_size = {"single": 1, "grid_2x2": 4, "grid_3x3": 9}[score_granularity]
    batches = [valid_targets[i:i + batch_size] for i in range(0, len(valid_targets), batch_size)]
    total_batches = len(batches)
    score_runtime_context = None
    score_limiter = None
    done = 0
    done_batches = 0
    reported_score_paths = set()

    def _report(done_cnt, note="", detail=None):
        if progress_cb:
            progress_cb("scoring", done_cnt, total_score,
                        f"AI 评分 {done_cnt}/{total_score} 张 · 批次 {done_batches}/{total_batches}{note}", detail)

    def _report_phase(phase, batch_no, batch_paths, path=None, photo_no=None):
        with report_lock:
            _report_phase_locked(phase, batch_no, batch_paths, path, photo_no)

    def _report_phase_locked(phase, batch_no, batch_paths, path=None, photo_no=None):
        if progress_cb:
            progress_cb("scoring", done, total_score,
                        f"AI 评分批次 {batch_no}/{total_batches} {phase}",
                        {"phase": phase, "batch": batch_no,
                         "total_batches": total_batches,
                         "batch_paths": list(batch_paths),
                         "batch_size": batch_size, "path": path,
                         "photo_index": photo_no})

    def _score_detail(path, res, batch_index=0, photo_index=0, batch_error="",
                      batch_paths=None, phase="completed"):
        """把评分结果整理为前端明细并保留批次生命周期信息。"""
        base = {"path": path, "name": os.path.basename(path),
                "batch": batch_index, "total_batches": total_batches,
                "photo_index": photo_index, "batch_size": batch_size,
                "batch_paths": list(batch_paths or []), "phase": phase}
        if batch_error:
            base["batch_error"] = batch_error
        raw_present = _is_raw(path) or _has_raw_companion(info_by_path[path])
        default_line = 78 if (strength or "").lower() == "advanced" else 65
        default_profile = "advanced" if (strength or "").lower() == "advanced" else "standard"
        if res is None:
            base.update({"scores": {}, "dimension_evidence": {}, "total_score": None, "stars": None,
                         "genre": "", "adjustable": [], "highlights": [],
                         "skeleton_hits": [], "reason": "评分失败，需要人工复核",
                         "decision_reason": "评分未完成，需人工复核",
                         "verdict": "review", "score_status": "needs_review",
                         "review_required": True, "rubric_version": llm_judge.SCORE_RUBRIC_VERSION,
                         "review_reasons": ["评分失败，需要人工复核"],
                         "cache_version": llm_judge.SCORE_CACHE_VERSION,
                         "flaws": [], "fixable": [],
                         "raw_total_score": None, "score_band": "", "calibration": "",
                         "pass_line": default_line, "score_profile": default_profile,
                         "missing_dims": [], "fallback": False, "local_reject": False,
                         "raw_available": raw_present, "raw_relax": False})
            return base
        if not isinstance(res, dict):
            res = {}
        total = res.get("total_score")
        stars = res.get("stars")
        numeric_total = (float(total) if isinstance(total, (int, float))
                         and not isinstance(total, bool) and math.isfinite(float(total))
                         else None)
        numeric_stars = (int(stars) if isinstance(stars, (int, float))
                         and not isinstance(stars, bool) and math.isfinite(float(stars))
                         and float(stars).is_integer() and 0 <= stars <= 4
                         else None)
        raw_scores = res.get("scores")
        score_map = dict(raw_scores) if isinstance(raw_scores, dict) else {}

        def _list_value(key, limit=5):
            value = res.get(key)
            return [item for item in value if isinstance(item, str) and item][:limit] if isinstance(value, list) else []

        verdict = res.get("verdict")
        if verdict not in {"pass", "reject", "review"}:
            verdict = "review"
        pass_line = res.get("pass_line")
        if isinstance(pass_line, bool) or not isinstance(pass_line, (int, float)) or not math.isfinite(float(pass_line)):
            pass_line = 78 if (strength or "").lower() == "advanced" else 65
        base.update({
            "scores": score_map,
            "dimension_evidence": dict(res.get("dimension_evidence") or {}) if isinstance(res.get("dimension_evidence"), dict) else {},
            "total_score": round(numeric_total, 1) if numeric_total is not None else None,
            "stars": numeric_stars,
            "genre": res.get("genre") if isinstance(res.get("genre"), str) else "",
            "adjustable": _list_value("adjustable"),
            "flaws": _list_value("flaws"),
            "fixable": _list_value("fixable"),
            "review_reasons": _list_value("review_reasons", limit=None),
            "cache_version": res.get("cache_version", llm_judge.SCORE_CACHE_VERSION),
            "highlights": _list_value("highlights"),
            "skeleton_hits": _list_value("skeleton_hits"),
            "reason": res.get("reason") if isinstance(res.get("reason"), str) else "",
            "decision_reason": res.get("decision_reason") if isinstance(res.get("decision_reason"), str) else "",
            "verdict": verdict,
            "score_status": res.get("score_status") if res.get("score_status") in {"scored", "needs_review"} else ("needs_review" if numeric_total is None or numeric_stars is None else "scored"),
            "review_required": res.get("review_required") is True or numeric_total is None or numeric_stars is None,
            "rubric_version": res.get("rubric_version") if isinstance(res.get("rubric_version"), str) else "",
            "raw_total_score": res.get("raw_total_score") if isinstance(res.get("raw_total_score"), (int, float)) and not isinstance(res.get("raw_total_score"), bool) and math.isfinite(float(res.get("raw_total_score"))) else None,
            "score_band": res.get("score_band") if isinstance(res.get("score_band"), str) else "",
            "calibration": res.get("calibration") if isinstance(res.get("calibration"), str) else "",
            "pass_line": pass_line,
            "score_profile": res.get("score_profile") if isinstance(res.get("score_profile"), str) else ("advanced" if (strength or "").lower() == "advanced" else "standard"),
            "missing_dims": _list_value("missing_dims"),
            "fallback": res.get("fallback") is True,
            "local_reject": res.get("local_reject") is True,
            "raw_available": res.get("raw_available") is True or raw_present,
            "raw_relax": res.get("raw_relax") is True,
        })
        for key in ("request_meta", "image_side", "review_image_side", "local_technical", "supplemented", "batch_truncated", "cache_hit", "model"):
            if key in res:
                base[key] = res[key]
        return base

    cache = ScoreCache(cache_dir)
    from pic_selecter.local_technical import VERSION as technical_version
    settings = [strength, raw_relax, genre_hint, score_image_side, score_granularity, technical_version]
    technical_results = {}

    def _technical(path):
        if score_image_side not in (256, 384):
            return None
        if path not in technical_results:
            from pic_selecter.local_technical import analyze
            info = info_by_path[path]
            try:
                highres = _load_image_for_analysis(path, list(getattr(info, "companions", []) or []), file_check_mode=getattr(info, "file_check_mode", "content"))
                try:
                    technical_results[path] = analyze(highres)
                finally:
                    highres.close()
            except Exception:
                technical_results[path] = {"version": technical_version, "needs_review": True,
                    "limitation": "本地技术分析不可用，请人工检查原图清晰度与细节"}
        return technical_results[path]
    report_lock = threading.RLock()

    def _current_model():
        return control.model if control else model

    def _cache_key(path):
        try:
            return cache.key(info_by_path[path], _current_model(), settings)
        except OSError:
            return None

    def _single(path, side):
        if cancel_check and cancel_check():
            raise TycoonCancel()
        info = info_by_path[path]
        img = _load(info, side, thumb_cache)
        if img is None:
            return llm_judge.fallback_score_result(note="本地照片读取失败", strength=strength)
        kwargs = dict(raw_available=_is_raw(path) or _has_raw_companion(info),
                      strength=strength, raw_relax=raw_relax, genre_hint=genre_hint)
        if side != 512:
            kwargs["image_side"] = side
            kwargs["local_technical"] = _technical(path)
        kwargs["runtime_context"] = score_runtime_context
        return _invoke(control, model, lambda m: llm_judge.score_image(img, model=m, **kwargs))

    def _finalize(path, result):
        result = dict(result)
        result["image_side"] = score_image_side
        result["model"] = result.get("request_meta", {}).get("model", _current_model())
        if score_image_side in (256, 384) and result.get("score_status") == "scored":
            technical = _technical(path)
            result["local_technical"] = technical
            if technical["needs_review"]:
                result["review_required"] = True
                result["review_reasons"] = list(result.get("review_reasons", [])) + [
                    "本地技术指标不能确认准确合焦，请人工查看原图；未自动追加请求"]
        try:
            key = cache.key(info_by_path[path], result["model"], settings)
        except OSError:
            key = None
        if key and result.get("score_status") == "scored":
            cache.put(key, result)
        return result

    def _score_subset(paths, cols, batch_no, original_paths):
        if cancel_check and cancel_check():
            raise TycoonCancel()
        result = {}
        pending = []
        for path in paths:
            key = _cache_key(path)
            hit = cache.get(key) if key else None
            if hit is not None:
                result[path] = {**hit, "cache_hit": True}
            else:
                pending.append(path)
        if len(pending) == 1:
            path = pending[0]
            result[path] = _finalize(path, _single(path, score_image_side))
        elif pending:
            images = [{"id": p, "img": _load(info_by_path[p], score_image_side, thumb_cache)} for p in pending]
            readable = [x for x in images if x["img"] is not None]
            if len(readable) != len(images):
                raise llm_judge.LLMJudgeError("批次内照片无法读取")
            kwargs = dict(raw_available=[_is_raw(p) or _has_raw_companion(info_by_path[p]) for p in pending],
                          strength=strength, raw_relax=raw_relax, genre_hint=genre_hint, cols=cols)
            if score_image_side != 512:
                kwargs["image_side"] = score_image_side
                kwargs["local_technical"] = [_technical(p) for p in pending]
            kwargs["runtime_context"] = score_runtime_context
            try:
                batch = _invoke(control, model, lambda m: llm_judge.score_images_batch(images, m, **kwargs))
            except ValueError:
                batch = {"scores": {}, "truncated": False}
            for path, score in batch.get("scores", {}).items():
                if path in pending:
                    result[path] = _finalize(path, score)
            missing = [p for p in pending if p not in result]
            if missing:
                _report_phase("retrying", batch_no, original_paths)
        return result

    probe_consumed_paths = set()

    def _run_score_batch(batch_paths):
        batch_cols = 2 if batch_size == 4 else 3
        pending = []
        for path in batch_paths:
            key = _cache_key(path)
            hit = cache.get(key) if key else None
            if hit is None:
                pending.append(path)
        if not pending:
            return {}
        probe_consumed_paths.update(pending)
        if len(pending) == 1:
            path = pending[0]
            return {path: _single(path, score_image_side)}
        images = [{"id": p, "img": _load(info_by_path[p], score_image_side, thumb_cache)} for p in pending]
        if any(item["img"] is None for item in images):
            raise RuntimeError("并发探测样本读取失败")
        kwargs = dict(
            raw_available=[_is_raw(p) or _has_raw_companion(info_by_path[p]) for p in pending],
            strength=strength, raw_relax=raw_relax, genre_hint=genre_hint, cols=batch_cols,
            runtime_context=score_runtime_context, retry_rate_limit=False,
        )
        if score_image_side != 512:
            kwargs["image_side"] = score_image_side
            kwargs["local_technical"] = [_technical(p) for p in pending]
        batch_result = llm_judge.score_images_batch(images, _current_model(), **kwargs)
        score_map = batch_result.get("scores", {}) if isinstance(batch_result, dict) else {}
        return {path: score_map[path] for path in pending if path in score_map}

    def _batch_work(batch_no, batch_paths):
        _report_phase("started", batch_no, batch_paths,
                      batch_paths[0] if batch_paths else None, 1 if batch_paths else None)
        try:
            return _score_subset(batch_paths, 2 if batch_size == 4 else 3, batch_no, batch_paths)
        except llm_judge.LLMJudgeError:
            raise

    from pic_selecter.llm_runtime import score_request_context
    score_runtime_context = score_request_context(
        score_image_side, score_granularity, batch_size=batch_size)
    score_context = score_runtime_context
    model_for_limit = _current_model()
    score_limiter = limiter(model_for_limit, "scoring", score_context)
    adaptive_workers = score_limiter.current_limit
    if batches and not probe_is_fresh(score_limiter, worker_ceiling()):
        probe_batches = []
        for candidate in batches:
            cached = True
            for path in candidate:
                key = _cache_key(path)
                if not key or cache.get(key) is None:
                    cached = False
                    break
            if not cached:
                probe_batches.append(candidate)
        probe_high = min(worker_ceiling(), len(probe_batches))
        if probe_high >= 2:
            if progress_cb:
                progress_cb("scoring", done, total_score, "AI 评分并发探测", {
                    "phase": "concurrency_probe", "ceiling": probe_high,
                    "verify_rounds": 2,
                })
            try:
                probe_results = {}

                def _probe(limit):
                    result = _probe_score_concurrency(
                        probe_batches, limit, _run_score_batch,
                        score_limiter, cancel_check, control)
                    if not result["ok"]:
                        probe_results[limit] = result["results"]
                        return False
                    probe_results[limit] = result["results"]
                    return True

                try:
                    detected = probe_concurrency_decreasing(
                        probe_high, _probe, verify_rounds=2, decrement=2)
                except NoStableConcurrencyError:
                    detected = None
                except (llm_judge.AuthenticationError, llm_judge.BalanceInsufficientError,
                        TycoonCancel, TaskStopped):
                    raise
                except llm_judge.LLMJudgeError:
                    if control and control.on_pause:
                        raise
                    detected = None
                except Exception as exc:
                    logger.warning("[tycoon] 并发探测失败，改用单并发且不弹出任务决策：%s", exc)
                    detected = None
            except llm_judge.LLMJudgeError as exc:
                if not control or not control.on_pause:
                    raise
                probe_results[-1] = getattr(exc, "probe_results", [])
                probe_consumed_paths.intersection_update(
                    path for maps in probe_results.values() for scores_map in maps for path in scores_map)
                control.pause(exc, control.generation)
                detected = None
            except (TycoonCancel, TaskStopped):
                raise
            if detected is None:
                score_limiter.set_probe_limit(1)
            if detected is not None:
                score_limiter.set_probe_limit(detected)
            for score_maps in probe_results.values():
                for score_map in score_maps:
                    for path, score in score_map.items():
                        if path in valid_targets and score.get("score_status") == "scored":
                            result = _finalize(path, score)
                            scores[path] = result
                            if progress_cb and path not in reported_score_paths:
                                reported_score_paths.add(path)
                                done += 1
                                _report(done, detail=_score_detail(
                                    path, result, 0, 0,
                                    batch_paths=[path], phase="completed"))
            if detected is not None:
                stored = store_probe_result(
                    score_limiter, detected, worker_ceiling(), safety_ratio=0.8)
                if stored is not None:
                    adaptive_workers = stored
            if control and control.on_pause:
                # 未返回有效结果的探测项回到正式重试流程，不作为已完成的人工复核项。
                probe_consumed_paths.intersection_update(scores)
    if probe_consumed_paths:
        for path in probe_consumed_paths:
            if path not in scores:
                result = _finalize(path, llm_judge.fallback_score_result(
                    raw_available=_is_raw(path) or _has_raw_companion(info_by_path[path]),
                    note="并发探测请求未返回完整评分，需要人工复核",
                    strength=strength))
                scores[path] = result
    if score_limiter.current_limit < adaptive_workers:
        adaptive_workers = score_limiter.current_limit
    requested_workers = adaptive_workers if score_workers is None else min(adaptive_workers, int(score_workers))
    workers = max(1, min(worker_ceiling(), requested_workers, max(1, len(batches))))
    cached_batches = (checkpoint or {}).get("score_batches", {})
    pending_batches = [(i, batch) for i, batch in enumerate(batches, 1)
                       if str(i) not in cached_batches]
    primary_results = list(_parallel_calls(
        _batch_work, pending_batches, control=control, workers=workers))
    retry_targets = []

    def _consume(batch_no, batch_paths, batch_results, phase="completed"):
        nonlocal done, done_batches
        done_batches += 1
        if isinstance(batch_results, BaseException):
            if control is None:
                raise batch_results
            batch_error = str(batch_results) or "批次失败"
            batch_results = {}
        else:
            batch_error = ""
        missing = [path for path in batch_paths if path not in batch_results]
        if missing and not batch_error:
            retry_targets.extend(missing)
        with report_lock:
            for photo_no, path in enumerate(batch_paths, 1):
                res = batch_results.get(path)
                if res is not None:
                    res.update(batch=batch_no, photo_index=photo_no, batch_size=batch_size)
                    scores[path] = res
                if path not in reported_score_paths and (res is not None or phase != "completed"):
                    reported_score_paths.add(path)
                    done += 1
                    _report(done, detail=_score_detail(path, res, batch_no, photo_no,
                            batch_paths=batch_paths, batch_error=batch_error,
                            phase=phase))

    for (batch_no, batch_paths), batch_results in primary_results:
        _consume(batch_no, batch_paths, batch_results)
        if not isinstance(batch_results, BaseException) and batch_results and all(
                path in batch_results for path in batch_paths):
            cached_batches[str(batch_no)] = batch_results
            if checkpoint_cb:
                checkpoint_cb("score_batches", cached_batches)

    for batch_no, batch_paths in enumerate(batches, 1):
        if str(batch_no) in cached_batches:
            for path, result in cached_batches[str(batch_no)].items():
                scores[path] = result

    # 第一波完成后才集中补试缺失项，成功项不重跑；补试最多由调度器再运行两轮。
    if retry_targets:
        _report_phase("retrying", 0, retry_targets)
        retry_items = [(total_batches + index, [path])
                       for index, path in enumerate(dict.fromkeys(retry_targets), 1)]
        for (batch_no, batch_paths), batch_results in _parallel_calls(
                _batch_work, retry_items, control=control, workers=workers):
            _consume(batch_no, batch_paths, batch_results, phase="supplemented")

    if done < total_score:
        _report(total_score)

    # 组装输出（按时间顺序）
    ordered_paths = [it.path for it in _ordered_infos(infos)]
    out = []
    for grp in multi:
        pk = picks[tuple(grp)]
        best = pk["best"]
        out.append({
            "images": grp,
            "best": best,
            "runner_up": pk.get("runner_up"),
            "pick_reason": pk["reason"],
            "losers": pk["losers"],
            "recommendation_status": pk.get("recommendation_status", "unknown"),
            "review_reasons": pk.get("review_reasons", []),
            "rounds": pk.get("rounds", []),
            "cache_version": llm_judge.RECOMMENDATION_CACHE_VERSION,
            "suggestion_only": True,
            "scores": {p: scores[p] for p in grp if p in scores},
        })
    for p in singles:
        out.append({
            "images": [p],
            "best": p,
            "runner_up": None,
            "pick_reason": "独照",
            "losers": {},
            "recommendation_status": "single",
            "review_reasons": [],
            "rounds": [],
            "cache_version": llm_judge.RECOMMENDATION_CACHE_VERSION,
            "suggestion_only": True,
            "scores": {p: scores[p]} if p in scores else {},
        })
    out.sort(key=lambda d: ordered_paths.index(d["images"][0]))
    return out


def rerate_paths(infos, paths, model, strength="standard", raw_relax=True,
                 genre_hint="", score_image_side=512, score_granularity="single",
                 control=None, cancel_check=None, progress_cb=None, scoring_version="v42",
                 checkpoint=None, checkpoint_cb=None, genre_only_paths=()):
    """补齐指定路径的缺失阶段；合法维度先保存，不重新分组。"""
    if scoring_version == "v42":
        from .scoring_pipeline_v42 import score_paths, supplement_genres
        def progress(stage, done, total, label, detail=None):
            if progress_cb and detail:
                for score in detail.get("restored_scores", []):
                    progress_cb(done, total, score["path"], score)
                if detail.get("path"):
                    progress_cb(done, total, detail["path"], detail)
        scoring_paths = [p for p in paths if p not in genre_only_paths]
        result = score_paths(infos, scoring_paths, model, strength=strength, genre_hint=genre_hint,
                             control=control, cancel_check=cancel_check, progress_cb=progress,
                             checkpoint=checkpoint, checkpoint_cb=checkpoint_cb, granularity=score_granularity,
                             allow_tolerance=raw_relax, image_side=score_image_side) if scoring_paths else {}
        if progress_cb:
            for index, (path, score) in enumerate(result.items(), 1):
                progress_cb(index, len(result), path, score)
        if genre_only_paths:
            result.update(supplement_genres(infos, genre_only_paths, model, control=control, cancel_check=cancel_check,
                checkpoint=checkpoint, checkpoint_cb=checkpoint_cb, progress_cb=progress_cb, image_side=score_image_side))
        return result
    if type(score_image_side) is not int or score_image_side not in (256, 384, 512):
        raise ValueError("评分尺寸必须为256、384或512")
    if score_granularity not in {"single", "grid_2x2", "grid_3x3"}:
        score_granularity = "single"
    info_by_path = {item.path: item for item in infos}
    targets = list(dict.fromkeys(path for path in paths if path in info_by_path))
    size = {"single": 1, "grid_2x2": 4, "grid_3x3": 9}[score_granularity]
    batches = [targets[i:i + size] for i in range(0, len(targets), size)]
    thumb_cache = _ThumbnailCache(max_images=max(1, len(targets)))
    technical = {}
    from pic_selecter.llm_runtime import score_request_context
    runtime_context = score_request_context(score_image_side, score_granularity, batch_size=size)

    def technical_for(path):
        if score_image_side not in (256, 384):
            return None
        if path not in technical:
            from pic_selecter.local_technical import analyze
            info = info_by_path[path]
            try:
                image = _load_image_for_analysis(path, list(getattr(info, "companions", []) or []), file_check_mode=getattr(info, "file_check_mode", "content"))
                try:
                    technical[path] = analyze(image)
                finally:
                    image.close()
            except Exception:
                from pic_selecter.local_technical import VERSION
                technical[path] = {"version": VERSION, "needs_review": True,
                                   "limitation": "本地技术分析不可用，请人工检查原图清晰度与细节"}
        return technical[path]

    def score_batch(batch_no, batch_paths):
        if cancel_check and cancel_check():
            raise TycoonCancel()
        output = {}
        cols = 2 if size == 4 else 3
        if size == 1 or len(batch_paths) == 1:
            path = batch_paths[0]
            info = info_by_path[path]
            image = _load(info, score_image_side, thumb_cache)
            if image is None:
                output[path] = llm_judge.fallback_score_result(note="本地照片读取失败", strength=strength)
            else:
                kwargs = dict(raw_available=_is_raw(path) or _has_raw_companion(info),
                              strength=strength, raw_relax=raw_relax, genre_hint=genre_hint,
                              runtime_context=runtime_context)
                if score_image_side != 512:
                    kwargs.update(image_side=score_image_side, local_technical=technical_for(path))
                output[path] = _invoke(control, model, lambda current: llm_judge.score_image(
                    image, model=current, **kwargs))
        else:
            images = [{"id": path, "img": _load(info_by_path[path], score_image_side, thumb_cache)}
                      for path in batch_paths]
            readable = [item for item in images if item["img"] is not None]
            if not readable:
                return {}
            kwargs = dict(raw_available=[_is_raw(path) or _has_raw_companion(info_by_path[path])
                                          for path in batch_paths],
                          strength=strength, raw_relax=raw_relax, genre_hint=genre_hint,
                          cols=cols, runtime_context=runtime_context)
            if score_image_side != 512:
                kwargs.update(image_side=score_image_side,
                              local_technical=[technical_for(path) for path in batch_paths])
            result = _invoke(control, model, lambda current: llm_judge.score_images_batch(
                images, current, **kwargs))
            output.update(result.get("scores", {}) if isinstance(result, dict) else {})
        normalized = {}
        for path, result in output.items():
            if not isinstance(result, dict):
                result = llm_judge.fallback_score_result(note="评分结果无效，需要人工复核", strength=strength)
            result = dict(result)
            result["image_side"] = score_image_side
            result["model"] = result.get("request_meta", {}).get("model", control.model if control else model)
            if score_image_side in (256, 384) and technical_for(path).get("needs_review"):
                result["review_required"] = True
                result["review_reasons"] = list(result.get("review_reasons", [])) + [
                    "本地技术指标不能确认准确合焦，请人工查看原图；未自动追加请求"]
            normalized[path] = result
        return normalized

    results = {}
    retry = []
    for (batch_no, batch_paths), batch_result in _parallel_calls(
            score_batch, list(enumerate(batches, 1)), control=control):
        if isinstance(batch_result, BaseException):
            retry.extend(batch_paths)
            batch_result = {}
        results.update(batch_result)
        retry.extend(path for path in batch_paths if path not in batch_result)
    retry = list(dict.fromkeys(retry))
    if retry:
        retry_batches = [(len(batches) + i, [path]) for i, path in enumerate(retry, 1)]
        for (batch_no, batch_paths), batch_result in _parallel_calls(
                score_batch, retry_batches, control=control):
            if not isinstance(batch_result, BaseException):
                results.update(batch_result)
    for index, path in enumerate(targets, 1):
        if path not in results:
            results[path] = llm_judge.fallback_score_result(
                note="评分失败，需要人工复核", strength=strength)
        if progress_cb:
            progress_cb(index, len(targets), path, results[path])
    return results
