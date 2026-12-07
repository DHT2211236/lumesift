"""本地请求与任务统计。独立保存，不属于可清理缓存；从启用时开始记账。"""
from __future__ import annotations

from collections import Counter, OrderedDict
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import logging
import math
from pathlib import Path
import sqlite3
import statistics
import threading
import time
import uuid

from .edition import DATA

DATABASE = DATA / "statistics.sqlite3"
INSTANCE = uuid.uuid4().hex
LOCK = threading.RLock()
ERROR = ""
PHOTO_CACHE = OrderedDict()
PHOTO_CACHE_LIMIT = 2048
logger = logging.getLogger(__name__)
SETTINGS = ("folder", "engine", "llm_model", "llm_provider", "score_scope", "score_image_side",
            "score_granularity", "score_profile", "reasoning_effort", "performance_profile", "selection_config",
            "project_id", "part_index", "part_count")


@contextmanager
def connect(path=None, readonly=False):
    path = Path(path or DATABASE)
    if not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5) if readonly else sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        if not readonly:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, started REAL, settings TEXT);
                CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, job TEXT, owner TEXT,
                    started REAL, ended REAL, seen REAL, active_since REAL, active REAL DEFAULT 0,
                    phase TEXT DEFAULT '', score_active REAL DEFAULT 0, kind TEXT, settings TEXT);
                CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, job TEXT, run TEXT, stamp REAL, data TEXT);
                CREATE TABLE IF NOT EXISTS scheduler_events (id TEXT PRIMARY KEY, job TEXT, run TEXT, kind TEXT, stamp REAL, identity TEXT);
                CREATE TABLE IF NOT EXISTS photos (job TEXT, path TEXT, identity TEXT, data TEXT,
                    baseline INTEGER, partial INTEGER, first_score REAL, completed REAL,
                    PRIMARY KEY(job,path));
                CREATE INDEX IF NOT EXISTS request_job ON requests(job);
            """)
        yield db
        if not readonly:
            db.commit()
    finally:
        db.close()


def guarded(fn):
    def call(*args, **kwargs):
        global ERROR
        try:
            return fn(*args, **kwargs)
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            ERROR = f"统计记录不可用：{type(exc).__name__}"
            logger.warning(ERROR)
            return None
    return call


@guarded
def begin(job, kind="analysis"):
    now, run = time.time(), uuid.uuid4().hex
    settings = {key: getattr(job, key, None) for key in SETTINGS}
    from . import edition
    settings["scoring_protocol"] = getattr(edition, "VERSION", "1.0-17-dimensions")
    settings["scoring_preview_sizes"] = [getattr(job, "score_image_side", None)]
    with LOCK, connect() as db:
        # 上次异常退出只累计到最后心跳，不把停机时间当作运行时间。
        for row in db.execute("SELECT * FROM runs WHERE job=? AND ended IS NULL", (job.job_id,)).fetchall():
            _tick(db, row, row["seen"], False, end=True)
        db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?)", (job.job_id, now, json.dumps(settings)))
        db.execute("UPDATE jobs SET settings=? WHERE id=?", (json.dumps(settings), job.job_id))
        db.execute("INSERT INTO runs(id,job,owner,started,seen,active_since,kind,settings) VALUES(?,?,?,?,?,?,?,?)",
                   (run, job.job_id, INSTANCE, now, now, now, kind, json.dumps(settings)))
    job.statistics_run = run
    return run


def _tick(db, row, now, running, phase=None, end=False):
    delta = max(0, now - row["active_since"]) if row["active_since"] is not None else 0
    db.execute("UPDATE runs SET seen=?, active=?, score_active=?, active_since=?, phase=?, ended=? WHERE id=?",
               (now, row["active"] + delta, row["score_active"] + (delta if row["phase"] == "scoring" else 0),
                now if running and not end else None, phase if phase is not None else row["phase"],
                now if end else row["ended"], row["id"]))


@guarded
def activity(run, running=True, phase=None, end=False):
    if not run:
        return
    with LOCK, connect() as db:
        row = db.execute("SELECT * FROM runs WHERE id=? AND ended IS NULL", (run,)).fetchone()
        if row:
            _tick(db, row, time.time(), running, phase, end)


def attach(control, job):
    control.statistics_run = getattr(job, "statistics_run", None)
    control.statistics_job = job.job_id


def heartbeat(job):
    if job.worker_active:
        activity(getattr(job, "statistics_run", None), job.status not in {"paused", "cancelled", "error"})


def _identity(path):
    from . import photo_cache
    cached = photo_cache.lookup(path)
    saved = next((r for r in (cached or {}).get("sources", []) if r.get("path") == path), None)
    if saved:
        parts = [str(Path(path).resolve()), saved["size"], saved["mtime_ns"]]
    else:
        try:
            st = Path(path).stat()
            parts = [str(Path(path).resolve()), st.st_size, st.st_mtime_ns]
        except OSError:
            return None
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _tokens(value):
    return _number(value) and value >= 0 and float(value).is_integer()


@guarded
def photo(job, path, record, baseline=False, partial=False):
    if not isinstance(record, dict) or not path:
        return
    if not partial and not any(k in record for k in ("total_score", "provisional_score", "score_status")):
        return
    # 仅保留评分字段，绝不保存请求提示词、图像和密钥。
    value = {k: record[k] for k in ("total_score", "provisional_score", "stars", "genre", "genre_label",
             "reason", "decision_reason", "score_status", "model", "evaluation_id", "rubric_version",
             "scoring_protocol", "experiment_id", "ordinal_result", "prediction", "confidence", "aesthetic_level", "review_required",
             "connection_id", "connection_name", "star_mapping", "local_rank", "same_tier_alternate") if k in record}
    encoded = json.dumps(value, ensure_ascii=False)
    if PHOTO_CACHE.get((job, path)) == encoded:
        return
    from .scoring_ordinal import valid_record
    scored = valid_record(record) or _number(value.get("total_score")) or _number(value.get("provisional_score"))
    complete = valid_record(record) or value.get("score_status") == "scored" and _number(value.get("total_score"))
    with LOCK, connect() as db:
        old = db.execute("SELECT * FROM photos WHERE job=? AND path=?", (job, path)).fetchone()
        # 起始快照与后来重复上报都不改变首次出分时刻。
        first = old["first_score"] if old else None
        completed = old["completed"] if old else None
        base = old["baseline"] if old else int(baseline and scored)
        part = old["partial"] if old else int(partial and baseline)
        if not baseline and scored and not base:
            first = first or time.time()
        if not baseline and complete and not base:
            completed = completed or time.time()
        identity = (old["identity"] if old else None) or _identity(path)
        db.execute("INSERT OR REPLACE INTO photos VALUES(?,?,?,?,?,?,?,?)",
                   (job, path, identity, encoded, base, part, first, completed))
        PHOTO_CACHE[(job, path)] = encoded
        PHOTO_CACHE.move_to_end((job, path))
        while len(PHOTO_CACHE) > PHOTO_CACHE_LIMIT:
            PHOTO_CACHE.popitem(last=False)


def checkpoint(job, stage, value, baseline=False):
    if not isinstance(value, dict):
        return
    if stage == "v42_stages":
        for path, state in value.items():
            if isinstance(state, dict):
                photo(job, path, state.get("result") or {}, baseline, bool(state.get("dimension_round") or state.get("rounds")))
    elif stage == "scores":
        for path, record in value.items():
            photo(job, path, record, baseline)
    elif stage == "score_batches":
        for batch in value.values():
            checkpoint(job, "scores", batch, baseline)


@guarded
def request_record(record):
    with LOCK, connect() as db:
        db.execute("INSERT OR IGNORE INTO requests VALUES(?,?,?,?,?)", (record["attempt_id"], record.get("job_id"),
                   record.get("run_id"), record["timestamp"], json.dumps(record, ensure_ascii=False)))


@guarded
def scheduler_event(control, kind, identity):
    if not getattr(control,"statistics_job",None):
        return
    with LOCK, connect() as db:
        db.execute("INSERT INTO scheduler_events VALUES(?,?,?,?,?,?)", (uuid.uuid4().hex,control.statistics_job,
            getattr(control,"statistics_run",None),kind,time.time(),identity))


def create(client, kwargs, context, control=None, probe=False, api="chat"):
    """一次物理请求一条记录。SDK已设置max_retries=0，参数回退另记一次。"""
    record = dict(attempt_id=uuid.uuid4().hex, timestamp=time.time(), model=kwargs.get("model"),
                  task_type="probe" if probe else context.get("task_type", "unknown"),
                  phase=context.get("statistics_phase"), concurrency=context.get("concurrency"),
                  job_id=None if probe else getattr(control, "statistics_job", None),
                  run_id=None if probe else getattr(control, "statistics_run", None))
    for key in ("in_flight_at_start", "queue_wait_seconds", "quota_wait_seconds", "cooldown_wait_seconds", "retry_wait_seconds", "retry_attempt", "scheduler_version"):
        if key in context:
            record[key] = context[key]
    from . import llm_runtime, api_budget
    from .llm_judge import active_config
    cfg = active_config()
    record.update({k: cfg[k] for k in ("connection_id", "connection_name", "revision", "provider", "base_url") if k in cfg})
    admission = getattr(llm_runtime.LOCAL, "admission", None)
    if admission:
        if admission["physical_attempts"] and not api_budget.extra_attempt(admission,
                admission.get("rpm") or api_budget.quota("SHIGUANG_API_RPM"),
                admission.get("tpm") or api_budget.quota("SHIGUANG_API_TPM")):
            from .llm_judge import RateLimitError
            error = RateLimitError("rate limit：参数回退等待本机请求额度")
            error.retry_after = 60
            raise error
        api_budget.start_attempt(admission,record["attempt_id"])
        record["estimated_tokens"] = admission["estimated_tokens"]
        # 参数回退是独立发送，但不再次累计同一段队列等待。
        if admission["physical_attempts"]:
            for field in ("queue_wait_seconds","quota_wait_seconds","cooldown_wait_seconds","retry_wait_seconds"):
                record[field] = 0.0
        admission["physical_attempts"] += 1
    record["image_side"] = context.get("statistics_image_side")
    for field in ("image_layout", "image_size", "image_count"):
        record[field] = context.get("statistics_"+field)
    record["api"]=api
    images=[item for message in kwargs.get("messages",kwargs.get("input",[]))
            if isinstance(message,dict) and isinstance(message.get("content"),list)
            for item in message["content"] if item.get("type") in {"image_url","input_image"}]
    urls=[item["image_url"].get("url","") if isinstance(item["image_url"],dict) else item["image_url"] for item in images]
    record["image_payload_count"]=len(images)
    record["image_details"]=sorted({item["image_url"].get("detail", "auto")
        for item in images if isinstance(item.get("image_url"), dict)})
    record["image_bytes"]=sum(len(url.split(",",1)[1].rstrip("="))*3//4
        for url in urls if isinstance(url,str) and url.startswith("data:image/") and "," in url)
    extra = kwargs.get("extra_body") or {}
    record["reasoning_effort"] = kwargs.get("reasoning_effort") or (extra.get("reasoning") or {}).get("effort")
    if (extra.get("reasoning") or {}).get("enabled") is False or (extra.get("thinking") or {}).get("type") == "disabled":
        record["reasoning_effort"] = "off"
    started = time.monotonic()
    try:
        response = client.responses.create(**kwargs) if api=="responses" else client.chat.completions.create(**kwargs)
        usage = getattr(response, "usage", None)
        record["usage"] = usage.model_dump() if hasattr(usage, "model_dump") else usage if isinstance(usage, dict) else {}
        record["request_id"] = getattr(response, "id", None)
        record["response_model"] = getattr(response, "model", None)
        choices = getattr(response, "choices", [])
        record["finish_reason"] = getattr(choices[0], "finish_reason", None) if choices else None
        return response
    except Exception as exc:
        record["error_type"] = type(exc).__name__
        record["status_code"] = getattr(exc, "status_code", None)
        raise
    finally:
        record["elapsed_seconds"] = time.monotonic() - started
        if admission:
            u = record.get("usage") or {}
            tokens = u.get("total_tokens")
            if not _tokens(tokens) and _tokens(u.get("prompt_tokens", u.get("input_tokens"))) and _tokens(u.get("completion_tokens", u.get("output_tokens"))):
                tokens = u.get("prompt_tokens", u.get("input_tokens"))+u.get("completion_tokens", u.get("output_tokens"))
            if _tokens(tokens):
                admission["used_tokens"] += tokens
            else:
                admission["unknown_attempts"] += 1
            api_budget.record_usage(admission,record["attempt_id"],tokens if _tokens(tokens) else None)
        request_record(record)


def usage_summary(records):
    totals = Counter()
    known = 0
    estimated_unknown = 0
    estimated_requests = 0
    for r in records:
        u = r.get("usage") or {}
        inp, out = u.get("prompt_tokens", u.get("input_tokens")), u.get("completion_tokens", u.get("output_tokens"))
        total = u.get("total_tokens")
        if not _tokens(total) and _tokens(inp) and _tokens(out):
            total = inp + out
        if _tokens(total):
            known += 1
            totals["total_tokens"] += total
        elif _tokens(r.get("estimated_tokens")):
            estimated_unknown += r["estimated_tokens"]
            estimated_requests += 1
        for key, val in (("input_tokens", inp), ("output_tokens", out),
            ("cached_tokens", (u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}).get("cached_tokens")),
            ("reasoning_tokens", (u.get("completion_tokens_details") or u.get("output_tokens_details") or {}).get("reasoning_tokens"))):
            if _tokens(val):
                totals[key] += val
    durations = [r["elapsed_seconds"] for r in records if _number(r.get("elapsed_seconds"))]
    queue_wait = [r["queue_wait_seconds"] for r in records if _number(r.get("queue_wait_seconds"))]
    def mean_field(key):
        values = [r[key] for r in records if _number(r.get(key))]
        return statistics.mean(values) if values else None
    def subset_tokens(flag):
        selected = [r for r in records if r.get(flag)]
        if not selected:
            return 0
        values = []
        for r in selected:
            u = r.get("usage") or {}
            total = u.get("total_tokens")
            inp, out = u.get("prompt_tokens", u.get("input_tokens")), u.get("completion_tokens", u.get("output_tokens"))
            if not _tokens(total) and _tokens(inp) and _tokens(out):
                total = inp + out
            if _tokens(total):
                values.append(total)
        return sum(values) if values else None
    sorted_durations = sorted(durations)
    return dict(requests=len(records), known_usage_requests=known, unknown_usage_requests=len(records)-known,
                usage_coverage=known / len(records) if records else None,
                **{k: totals[k] if any(_tokens((r.get("usage") or {}).get(source)) for r in records for source in aliases) else None
                   for k, aliases in (("input_tokens", ("prompt_tokens", "input_tokens")), ("output_tokens", ("completion_tokens", "output_tokens")))},
                total_tokens=totals["total_tokens"] if known else None,
                estimated_unknown_tokens=estimated_unknown if estimated_requests else (0 if records and known == len(records) else None),
                estimated_usage_requests=estimated_requests,
                retry_total_tokens=subset_tokens("retry_attempt"),
                failed_total_tokens=subset_tokens("error_type"),
                cached_tokens=totals["cached_tokens"] if any("cached_tokens" in ((r.get("usage") or {}).get("prompt_tokens_details") or (r.get("usage") or {}).get("input_tokens_details") or {}) for r in records) else None,
                reasoning_tokens=totals["reasoning_tokens"] if any("reasoning_tokens" in ((r.get("usage") or {}).get("completion_tokens_details") or (r.get("usage") or {}).get("output_tokens_details") or {}) for r in records) else None,
                api_response_median_seconds=statistics.median(durations) if durations else None,
                api_response_p95_seconds=sorted_durations[max(0, math.ceil(.95*len(sorted_durations))-1)] if sorted_durations else None,
                queue_wait_mean_seconds=statistics.mean(queue_wait) if queue_wait else None,
                queue_wait_seconds=sum(queue_wait) if queue_wait else None,
                quota_wait_mean_seconds=mean_field("quota_wait_seconds"),
                cooldown_wait_mean_seconds=mean_field("cooldown_wait_seconds"),
                retry_wait_mean_seconds=mean_field("retry_wait_seconds"),
                retry_requests=sum(bool(r.get("retry_attempt")) for r in records) if any("retry_attempt" in r for r in records) else None,
                image_sides=sorted({r["image_side"] for r in records if _number(r.get("image_side"))}),
                image_payload_count=sum(r.get("image_payload_count",0) for r in records) if any("image_payload_count" in r for r in records) else None,
                image_bytes=sum(r.get("image_bytes",0) for r in records) if any("image_bytes" in r for r in records) else None,
                image_payload_known_requests=sum("image_payload_count" in r for r in records),
                image_payload_unknown_requests=sum("image_payload_count" not in r for r in records),
                reasoning_modes=sorted({r["reasoning_effort"] for r in records if r.get("reasoning_effort")}),
                concurrency_limits=sorted({r["concurrency"] for r in records if _number(r.get("concurrency"))}),
                failures=sum(bool(r.get("error_type")) for r in records))


@guarded
def home_estimates(jobs, count, *, file_types, check_mode, profile, score_side, experiment, api_identities):
    """Project recent comparable, completed analysis runs onto the selected folder."""
    from . import grouper, selection

    estimates = {}
    if not Path(DATABASE).is_file():
        return estimates
    recent = sorted(jobs, key=lambda job: job.finished_at, reverse=True)
    with connect(readonly=True) as db:
        for mode in ("fast", "expert", "tycoon"):
            timings, token_rates = [], []
            candidates = [job for job in recent if job.engine == mode
                          and job.status in {"done", "done(ai-review)"}
                          and not job.worker_active and not job.resume_history
                          and job.scan_total > 0 and job.pipeline_version == selection.VERSION
                          and job.performance_profile == profile and job.file_check_mode == check_mode
                          and grouper.normalize_file_types(job.file_types) == file_types]
            for job in candidates[:12]:
                if mode == "tycoon" and (not api_identities or job.score_image_side != score_side
                        or job.selection_config.get("experiment_id", "baseline") != experiment):
                    continue
                runs = db.execute("SELECT active, ended FROM runs WHERE job=? AND kind='analysis'", (job.job_id,)).fetchall()
                if not runs or any(row["ended"] is None for row in runs):
                    continue
                # Split parts log initial preparation and analysis separately. Include both.
                if len(runs) != (2 if job.input_candidates is not None else 1):
                    continue
                active = sum(row["active"] for row in runs)
                if active <= 0:
                    continue
                if mode == "tycoon":
                    records = [json.loads(row[0]) for row in db.execute(
                        "SELECT data FROM requests WHERE job=?", (job.job_id,))]
                    identities = {tuple(record.get(key) for key in ("connection_id", "revision", "model", "provider", "base_url"))
                                  for record in records}
                    if not identities or not identities <= api_identities:
                        continue
                    usage = usage_summary(records)
                    if not usage["unknown_usage_requests"] and usage["total_tokens"] > 0:
                        token_rates.append(usage["total_tokens"] / job.scan_total)
                timings.append(active / job.scan_total)
                if len(timings) == 5:
                    break
            if timings:
                estimates[mode] = {"seconds": round(statistics.median(timings) * count)}
                if token_rates:
                    estimates[mode]["token_range"] = [
                        math.floor(min(token_rates) * count), math.ceil(max(token_rates) * count)]
    return estimates


def _summarize(db, job, child_ids=None, *, include_photos=True):
    jid, now = job["id"], time.time()
    ids = child_ids or [jid]
    clause = "job IN (" + ",".join("?" for _ in ids) + ")"
    runs = [dict(r) for r in db.execute("SELECT * FROM runs WHERE "+clause+" ORDER BY started", ids)]
    started = job["started"] or min((r["started"] for r in runs), default=None)
    records = [json.loads(r[0]) for r in db.execute("SELECT data FROM requests WHERE "+clause+" ORDER BY stamp", ids)]
    photos = [{**dict(r), "data": json.loads(r["data"])} for r in db.execute("SELECT * FROM photos WHERE "+clause, ids)]
    active = score_active = 0
    for run in runs:
        until = now if run["owner"] == INSTANCE else run["seen"]
        delta = max(0, until-run["active_since"]) if run["active_since"] is not None and run["ended"] is None else 0
        active += run["active"] + delta
        score_active += run["score_active"] + (delta if run["phase"] == "scoring" else 0)
        run["settings"] = json.loads(run["settings"])
    from .scoring_ordinal import valid_record
    for photo in photos:
        value = photo["data"]
        prediction = (value.get("ordinal_result") or {}).get("prediction")
        if "star_mapping" not in value and type(prediction) is int and type(value.get("stars")) is int:
            offset = value["stars"]-prediction
            if offset in {1, 3}:
                value["star_mapping"] = "123" if offset == 1 else "345"
    scored = [p for p in photos if valid_record(p["data"]) or _number(p["data"].get("total_score")) or _number(p["data"].get("provisional_score"))]
    numbers = [p["data"].get("total_score") if _number(p["data"].get("total_score")) else p["data"].get("provisional_score") for p in scored]
    numbers = [n for n in numbers if _number(n)]
    new = [p for p in scored if not p["baseline"]]
    completed = [p for p in scored if valid_record(p["data"]) or
                 p["data"].get("score_status") == "scored" and _number(p["data"].get("total_score"))]
    new_completed = sum(not p["baseline"] and p["completed"] is not None for p in completed)
    full_new = [p for p in new if not p["partial"]]
    scoring_requests = [r for r in records if r.get("task_type") in {"scoring", "classification_v42", "observation_v42"}]
    usage = usage_summary(records)
    event_counts = dict(db.execute("SELECT kind,COUNT(*) FROM scheduler_events WHERE "+clause+" GROUP BY kind",ids)) if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduler_events'").fetchone() else {}
    if any((r.get("scheduler_version") or 0) >= 4 for r in records):
        for kind in ("inflight_reused", "saved_response_reused"):
            event_counts.setdefault(kind, 0)
    return dict(job_id=jid, started=job["started"], settings=json.loads(job["settings"]), runs=runs,
        elapsed_seconds=max(0, (max((r["ended"] or (now if r["owner"] == INSTANCE else r["seen"]) for r in runs), default=now))-started) if runs else None,
        active_seconds=active if runs else None, scoring_active_seconds=score_active if runs else None, usage=usage,
        scoring_usage=usage_summary(scoring_requests),
        scheduler_events=event_counts,
        providers=[dict(connection_id=cid, model=model,
            name=next((r.get("connection_name") for r in records if (r.get("connection_id") or "") == cid), None) or "历史接口",
            usage=usage_summary([r for r in records if (r.get("connection_id") or "") == cid and (r.get("model") or "") == model]),
            completed=sum((p["data"].get("connection_id") or "") == cid and (p["data"].get("model") or "") == model for p in completed),
            levels=dict(Counter(p["data"].get("aesthetic_level") for p in scored
                if (p["data"].get("connection_id") or "") == cid and (p["data"].get("model") or "") == model)))
            for cid, model in sorted({(r.get("connection_id") or "", r.get("model") or "") for r in records})],
        stages={t: usage_summary([r for r in records if (r.get("phase") or r.get("task_type")) == t])
                for t in sorted({r.get("phase") or r.get("task_type", "unknown") for r in records})},
        models=sorted({r["model"] for r in records if r.get("model")}),
        baseline_scored=sum(bool(p["baseline"]) for p in photos), new_scored=len(new),
        completed_count=len(completed), new_completed=new_completed, full_new_scored=len(full_new),
        continued_samples=sum(bool(p["partial"]) for p in new),
        photos_per_minute=new_completed*60/active if active else None,
        tokens_per_new_photo=usage["total_tokens"]/len(new) if new and usage["total_tokens"] is not None else None,
        mean=statistics.mean(numbers) if numbers else None, median=statistics.median(numbers) if numbers else None,
        score_distribution={label: sum(low <= n < high for n in numbers) for label, low, high in
                            (("<50", 0, 50), ("50–64.9", 50, 65), ("65–79.9", 65, 80), ("80–89.9", 80, 90), ("90–100", 90, 101))},
        protocols=dict(Counter(p["data"].get("scoring_protocol", "legacy") for p in scored)),
        level_distribution=dict(Counter(p["data"].get("aesthetic_level") for p in scored if p["data"].get("aesthetic_level"))),
        stars=dict(Counter(str(p["data"].get("stars")) for p in scored)), photos=photos if include_photos else [])


def read(path, *, include_photos=True):
    if not Path(path).is_file():
        return []
    with connect(path, readonly=True) as db:
        return [_summarize(db, row, include_photos=include_photos) for row in db.execute("SELECT * FROM jobs ORDER BY started DESC")]


def task_catalog(db, live_jobs):
    """目录只读任务元数据；汇总仅读取所选范围的原始任务。"""
    leaves = []
    for row in db.execute("SELECT * FROM jobs ORDER BY started DESC, id"):
        live = live_jobs.get(row["id"])
        progress = getattr(live, "scoring_progress", None) or {}
        targets, scored = progress.get("targets"), progress.get("scored")
        pending = max(0, targets-scored) if (_number(targets) and targets > 0 and _number(scored)) else None
        status = getattr(live, "status", None)
        if status == "grouping" and getattr(live, "ai_stage", "") == "scoring":
            status = "scoring"
        photo_count = getattr(live, "photo_count", None) or getattr(live, "total", None)
        leaves.append(dict(job_id=row["id"], started=row["started"], settings=json.loads(row["settings"]),
                           task_state=dict(status=status, pending_ratings=pending), members=[row["id"]],
                           photo_count=photo_count if _number(photo_count) else None))
    projects = {}
    for row in leaves:
        project = row["settings"].get("project_id")
        if project:
            projects.setdefault(project, []).append(row)

    def aggregate(identifier, children, settings):
        states = [c["task_state"]["status"] for c in children]
        status = next((s for s in ("scoring", "grouping", "hashing", "scanning", "checking", "pending", "queued",
            "paused", "part-paused", "error", "interrupted", "cancelled", "done(prescreen)", "done(ai-review)") if s in states),
            "done" if states and all(s == "done" for s in states) else None)
        pending = [c["task_state"]["pending_ratings"] for c in children]
        photo_counts = [c["photo_count"] for c in children]
        return dict(job_id=identifier, started=min((c["started"] for c in children if c["started"]), default=None),
                    settings=settings, task_state=dict(status=status,
                    pending_ratings=sum(pending) if pending and all(p is not None for p in pending) else None),
                    photo_count=sum(photo_counts) if photo_counts and all(p is not None for p in photo_counts) else None,
                    members=[member for c in children for member in c["members"]])

    parents = [aggregate("project:"+project, children, {**children[0]["settings"], "part_index":0})
               for project, children in projects.items()]
    project_starts = {r["settings"]["project_id"]:r["started"] for r in parents}
    dates, months = {}, {}
    for row in parents + leaves:
        stamp = project_starts.get(row["settings"].get("project_id"), row["started"])
        row["date_key"] = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d") if stamp else "unknown"
        if not row["job_id"].startswith("project:"):
            dates.setdefault(row["date_key"], []).append(row)
            months.setdefault(row["date_key"][:7], []).append(row)
    scopes = [aggregate("date:"+date, children, {}) for date, children in sorted(dates.items(), reverse=True)]
    month_scopes = [aggregate("month:"+month, children, {}) for month, children in sorted(months.items(), reverse=True)]
    return ([aggregate("all", leaves, {})] if leaves else []) + scopes + month_scopes + parents + leaves


def compare(left, right):
    def indexed(job):
        found = {}
        for p in (job or {}).get("photos", []):
            if p["identity"]:
                found.setdefault(p["identity"], []).append(p)
        # 多对多身份有歧义时不猜测配对。
        return {k: v[0] for k, v in found.items() if len(v) == 1}
    a, b = indexed(left), indexed(right)
    pairs = []
    for key in a.keys() & b.keys():
        x, y = a[key], b[key]
        def score(p):
            s = p["data"].get("total_score")
            return s if _number(s) else p["data"].get("provisional_score")
        sx, sy = score(x), score(y)
        pairs.append(dict(path=x["path"], v1=x["data"], v2=y["data"],
                          difference=round(sy-sx, 1) if _number(sx) and _number(sy) and x["data"].get("scoring_protocol") == y["data"].get("scoring_protocol") else None,
                          same_level=(x["data"]["prediction"] == y["data"]["prediction"])
                          if x["data"].get("ordinal_result") and y["data"].get("ordinal_result")
                          and (x["data"].get("experiment_id") in {"four_gates", "five_grade"}) == (y["data"].get("experiment_id") in {"four_gates", "five_grade"}) else None))
    pairs.sort(key=lambda p: abs(p["difference"]) if p["difference"] is not None else -1, reverse=True)
    def top(job):
        rows = [p for p in (job or {}).get("photos", []) if p["identity"] and _number(p["data"].get("total_score"))]
        return {p["identity"] for p in sorted(rows, key=lambda p:p["data"]["total_score"], reverse=True)[:10]}
    ta, tb = top(left), top(right)
    return dict(paired=len(pairs), scored_pairs=sum(p["difference"] is not None for p in pairs),
                ordinal_pairs=sum(p["same_level"] is not None for p in pairs),
                ordinal_agreements=sum(p["same_level"] is True for p in pairs),
                top10_overlap=len(ta & tb) if ta and tb else None, pairs=pairs,
                pairing="原片绝对路径、文件大小和修改时间一致才配对；无法核验的照片不配对")


def export_report(payload):
    """分享报告默认省略个人接口和完整照片路径，界面仍显示用户自己的配置。"""
    names = {}
    def clean(value):
        if isinstance(value, list):
            return [clean(item) for item in value]
        if not isinstance(value, dict):
            from .public_errors import redact
            return redact(value) if isinstance(value, str) else value
        result = {}
        for key, item in value.items():
            if key in {"api_key", "key", "headers", "base_url"}:
                continue
            if key in {"connection_name", "name"} and isinstance(item, str):
                item = names.setdefault(item, f"接口{len(names) + 1}")
            elif key in {"path", "folder"} and isinstance(item, str):
                item = Path(item).name
            elif key == "identity" and isinstance(item, str):
                item = hashlib.sha256(item.encode()).hexdigest()
            result[key] = clean(item)
        return result
    return clean(payload)


def install(app, jobs, sessions, version):
    from flask import jsonify, request, Response

    @app.get("/api/statistics/photos")
    def api_statistics_photos():
        try:
            offset = max(0, int(request.args.get("offset", 0)))
            limit = max(1, min(200, int(request.args.get("limit", 100))))
        except ValueError:
            return jsonify(error="无效分页参数"), 400
        if not Path(DATABASE).is_file():
            return jsonify(total=0, photos=[], offset=offset, limit=limit)
        with connect(readonly=True) as db:
            job = request.args.get("job_id", "")
            total = db.execute("SELECT COUNT(*) FROM photos WHERE job=?", (job,)).fetchone()[0]
            photos = [{**dict(row), "data":json.loads(row["data"])} for row in db.execute(
                "SELECT * FROM photos WHERE job=? ORDER BY path LIMIT ? OFFSET ?", (job, limit, offset))]
        return jsonify(total=total, photos=photos, offset=offset, limit=limit)

    @app.get("/api/statistics")
    def api_statistics():
        for job in list(jobs.values()):
            heartbeat(job)
            with LOCK, connect() as db:
                db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?)", (job.job_id, time.time(),
                           json.dumps({key: getattr(job, key, None) for key in SETTINGS})))
            session = sessions.get(job.job_id)
            if session:
                for group in session.groups:
                    for path, result in (group.ai_scores or {}).items():
                        photo(job.job_id, path, result, baseline=not getattr(job, "statistics_run", None))
        comparison_versions = (version,)
        roots = {version: DATABASE}
        reports, selected, errors = {}, {}, []
        for edition, path in roots.items():
            try:
                reports[edition], selected[edition] = [], None
                if not Path(path).is_file():
                    continue
                with connect(path, readonly=True) as db:
                    catalog = task_catalog(db, jobs)
                    reports[edition] = [{k:v for k,v in row.items() if k != "members"} for row in catalog]
                    identifier = request.args.get("v"+edition.replace(".","_"), request.args.get("v"+edition[0], "all"))
                    scope = next((r for r in catalog if r["job_id"] == identifier), catalog[0] if catalog else None)
                    if scope:
                        parent = dict(id=scope["job_id"], started=scope["started"], settings=json.dumps(scope["settings"]))
                        summary = _summarize(db, parent, scope["members"], include_photos=request.args.get("export") == "1")
                        summary["task_state"] = scope["task_state"]
                        summary["scope_count"] = len(scope["members"])
                        summary["photo_count"] = scope["photo_count"]
                        if len(scope["members"]) > 1:
                            # 汇总速度使用整个时间跨度；累计运行时长另列，不冒充并发墙钟时间。
                            summary["speed_basis"] = "elapsed"
                            summary["photos_per_minute"] = summary["new_completed"]*60/summary["elapsed_seconds"] if summary["elapsed_seconds"] else None
                        selected[edition] = summary
            except (OSError, sqlite3.Error, ValueError):
                reports[edition] = []
                selected[edition] = None
                errors.append(f"{edition}统计暂不可读")
        payload = dict(editions={edition: dict(jobs=rows,
                         selected=selected[edition]) for edition, rows in reports.items()},
                       comparison_versions=comparison_versions, errors=errors + ([ERROR] if ERROR else []),
                       notes=["从启用统计时开始记录，旧Token和耗时未记录。", "Token为接口报告用量，缺少usage显示未知；缓存和思考Token是明细，不重复相加。",
                              "缓存复用不产生请求；网格请求按一次记录。评分标准及星级阈值以各版配置为准，高平均分不代表更准确。",
                              "新增出分包含初次出分，新增完成包含复核结束；完整新样本和已有维度的续评分别统计。",
                              "实际运行排除人工暂停和停止，保留重试等待；并行API响应时间不相加作为任务耗时。",
                              "父级范围只汇总原始任务一次；重复运行的真实请求仍计费。日期按项目首次创建时间归属。",
                              "多任务运行时间为累计值；汇总速度使用首任务开始至末任务结束的时间跨度，包含排队与暂停。"])
        if Path(DATABASE).is_file():
            with connect(readonly=True) as db:
                probes = [json.loads(r[0]) for r in db.execute("SELECT data FROM requests WHERE job IS NULL")]
            payload["image_probes"] = usage_summary([r for r in probes if r.get("task_type") == "model_probe"])
        if request.args.get("export") == "1":
            return Response(json.dumps(export_report(payload), ensure_ascii=False, indent=2), mimetype="application/json",
                            headers={"Content-Disposition": "attachment; filename=shiguang-statistics.json"})
        return jsonify(payload)
