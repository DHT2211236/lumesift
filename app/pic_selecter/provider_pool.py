"""本机供应商列表；请求使用独立快照，密钥不进入任务、统计或公开响应。"""
import copy
import hashlib
import threading
import time
import uuid

from . import llm_config, api_budget

LOCK = threading.RLock()
RUNTIME = {}


def path():
    return llm_config.CONFIG_FILE.with_name("providers.json")


def load():
    with LOCK:
        if path().exists():
            # 损坏的配置必须报错，不能悄悄恢复旧密钥或把列表覆盖为空。
            import json
            value = json.loads(path().read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("schema") != 1 or not isinstance(value.get("connections"), list):
                raise ValueError("供应商列表损坏，请从备份恢复")
            return value["connections"]
        cfg = llm_config.load_config()
        key = llm_config.get_key(cfg["provider"], cfg["base_url"])
        if not key:
            import os
            if llm_config.detect_provider(os.getenv("ARK_BASE_URL", "")) == cfg["provider"]:
                key = os.getenv("ARK_API_KEY", "")
        rows = []
        if key:
            rows.append(dict(id=uuid.uuid4().hex, name=llm_config.PROVIDERS[cfg["provider"]]["label"],
                provider=cfg["provider"], base_url=cfg["base_url"], api_key=key, model=cfg["model"],
                models=llm_config._read(llm_config.CONFIG_FILE).get("model_catalog", []),
                enabled=True, revision=1, concurrency=0, rpm=0, tpm=0, quota_group="", reasoning_effort="auto"))
        write(rows)
        return rows


def write(rows):
    llm_config._write(path(), dict(schema=1, connections=rows), 0o600)


def runtime_key(cfg):
    return (str(path()), cfg["id"] if "id" in cfg else cfg["connection_id"], cfg.get("revision", 1))


def account_identity(cfg):
    value = "quota:"+cfg["quota_group"] if cfg.get("quota_group") else (cfg.get("base_url") or "").rstrip("/")+"\0"+(cfg.get("api_key") or "")
    return hashlib.sha256(value.encode()).hexdigest()


def health_keys(cfg):
    credential = account_identity({**cfg, "quota_group":""})
    model = hashlib.sha256((credential+"\0"+cfg.get("model", "")+"\0"+cfg.get("reasoning_effort", "auto")).encode()).hexdigest()
    return dict(api_authentication="auth:"+credential, api_balance="balance:"+account_identity(cfg),
                api_configuration="model:"+model)


def status(cfg):
    state = RUNTIME.setdefault(runtime_key(cfg), dict(active=0, completed=0, error="", error_kind="", blocked=False, seconds=0.0))
    health = api_budget.health_read(health_keys(cfg).values())
    if health:
        fault = max(health.values(), key=lambda row:row["updated"])
        state.update(error=fault["error"], error_kind=fault["error_kind"],
                     blocked=any(h.get("phase") == "blocked" for h in health.values()),
                     probing=any(h.get("phase") == "probe" for h in health.values()))
    else:
        if state.get("error_kind") in health_keys(cfg):
            state.update(error="", error_kind="")
        state.update(blocked=False, probing=False)
    return state


def public():
    with LOCK:
        from . import scheduler_v2
        rows = load()
        result = []
        for row in rows:
            state = dict(status(row))
            history = [s for key, s in RUNTIME.items() if key[:2] == runtime_key(row)[:2]]
            result.append({**{k:copy.deepcopy(v) for k,v in row.items() if k != "api_key"},
                "configured":bool(row.get("api_key")), **state,
                **{field:sum(s[field] for s in history) for field in ("active", "completed", "seconds")},
                **scheduler_v2.provider_status(row), **quota_settings(row, rows)})
        return result


def get(ident):
    with LOCK:
        return next((r for r in load() if r["id"] == ident), None)


def configs(*, include_blocked=False):
    with LOCK:
        rows = load()
        return [{**r, **quota_settings(r, rows), "connection_id": r["id"], "connection_name": r["name"], "provider_pool": False,
                 "probe_scopes":[key for key,h in api_budget.health_read(health_keys(r).values()).items() if h.get("phase") == "probe"]}
                for r in rows if r.get("enabled") and r.get("api_key") and r.get("model")
                and (include_blocked or not status(r)["blocked"])]


def quota_settings(cfg, rows):
    account = account_identity(cfg)
    peers = [r for r in rows if r.get("enabled") and account_identity(r) == account]
    out, conflicts = {}, []
    for field in ("concurrency", "rpm", "tpm"):
        values = {r.get(field,0) for r in peers if r.get(field,0) > 0}
        out["account_"+field] = min(values) if values else 0
        if len(values)>1:
            conflicts.append(field)
    out["quota_warning"] = "共享账户限额不一致，当前按较小上限执行" if conflicts else ""
    return out


def retry(cfg):
    """用户明确重试才开放单次探测，改名称/并发不会解除账户故障。"""
    with LOCK:
        for key, fault in api_budget.health_read(health_keys(cfg).values()).items():
            fault.update(phase="probe", probe_lease=None, updated=time.time())
            api_budget.health_write(key, fault)


def current():
    rows = configs(include_blocked=True)
    if not rows:
        raise ValueError("请添加并勾选至少一个已配置模型的供应商")
    return {**rows[0], "provider_pool": True}


def save(data, config=None, models=None):
    with LOCK:
        rows = load()
        ident = data.get("id")
        old = next((r for r in rows if r["id"] == ident), None)
        if ident and old is None:
            raise ValueError("供应商不存在，请刷新列表")
        row = copy.deepcopy(old or dict(id=uuid.uuid4().hex, revision=0, enabled=True,
            concurrency=0, rpm=0, tpm=0, quota_group="", reasoning_effort="auto"))
        for field in ("name", "quota_group"):
            if field in data:
                if not isinstance(data[field], str) or len(data[field]) > 120:
                    raise ValueError("名称或共享额度分组过长")
                row[field] = data[field].strip()
        if not row.get("name"):
            raise ValueError("请填写供应商名称")
        if "enabled" in data:
            if type(data["enabled"]) is not bool:
                raise ValueError("启用状态必须为布尔值")
            row["enabled"] = data["enabled"]
        for field, ceiling in (("concurrency", 32), ("rpm", 1000000), ("tpm", 1000000000)):
            if field in data:
                if type(data[field]) is not int or not 0 <= data[field] <= ceiling:
                    raise ValueError("并发或请求额度无效；0表示自动")
                row[field] = data[field]
        if "reasoning_effort" in data:
            if data["reasoning_effort"] not in {"auto", "off", "low", "medium", "high"}:
                raise ValueError("思考强度无效")
            row["reasoning_effort"] = data["reasoning_effort"]
        if config is not None:
            row.update({k: config[k] for k in ("provider", "base_url", "api_key", "model")})
        elif "model" in data:
            model = data["model"]
            if not isinstance(model, str) or not model.strip() or len(model) > 250:
                raise ValueError("模型ID无效")
            catalog = row.get("models") or []
            if any(m.get("id") == model and m.get("vision") == "unsupported" for m in catalog):
                raise ValueError("该模型目录声明不支持图片，请先进行图片测试")
            row["model"] = model.strip()
        if models is not None:
            row["models"] = copy.deepcopy(models)
        if not old and config is None:
            raise ValueError("新供应商需要网址、密钥和模型")
        if row["enabled"] and not row.get("api_key"):
            raise ValueError("请先编辑供应商并填写 API 密钥")
        row["revision"] += 1
        if old:
            rows[rows.index(old)] = row
        else:
            rows.append(row)
        write(rows)
        return row["id"]


def copy_config(ident):
    with LOCK:
        rows = load()
        source = next((row for row in rows if row["id"] == ident), None)
        if source is None:
            raise ValueError("供应商不存在，请刷新列表")
        fields = ("provider", "base_url", "model", "models", "concurrency", "rpm",
                  "tpm", "quota_group", "reasoning_effort")
        draft = {key: copy.deepcopy(source[key]) for key in fields if key in source}
        draft.update(id=uuid.uuid4().hex, name=source["name"][:117] + " 副本",
                     enabled=False, api_key="", revision=1)
        rows.append(draft)
        write(rows)
        return draft["id"]


def delete(ident):
    with LOCK:
        rows = load()
        if not any(r["id"] == ident for r in rows):
            raise ValueError("供应商不存在")
        write([r for r in rows if r["id"] != ident])


def started(cfg):
    with LOCK:
        status(cfg)["active"] += 1


def finished(cfg, error=None, elapsed=0, *, started_at=None, ticket_id=None):
    from . import llm_judge
    with LOCK:
        state = status(cfg)
        state["active"] = max(0, state["active"]-1)
        if error is None:
            state["completed"] += 1
            state["seconds"] += elapsed
            state["error"] = ""
            state["error_kind"] = ""
            for key,fault in api_budget.health_read(health_keys(cfg).values()).items():
                if started_at is None or fault.get("probe_lease") == ticket_id or started_at >= fault["updated"]:
                    api_budget.health_write(key, None)
        else:
            state["error"] = llm_judge.safe_error(error)
            if cfg.get("api_key"):
                state["error"] = state["error"].replace(cfg["api_key"], "[密钥已隐藏]")
            state["error_kind"] = llm_judge.request_error_kind(error)
            state["blocked"] = state["error_kind"] in {
                "api_configuration", "api_balance", "api_authentication"}
            if state["blocked"]:
                key = health_keys(cfg)["api_configuration" if isinstance(error,llm_judge.ModelAccessError) else state["error_kind"]]
                fault = api_budget.health_read([key]).get(key)
                if fault is None or started_at is None or started_at >= fault["updated"] or fault.get("probe_lease") == ticket_id:
                    api_budget.health_write(key, dict(error=state["error"], error_kind=state["error_kind"],
                                                     phase="blocked", updated=time.time()))
