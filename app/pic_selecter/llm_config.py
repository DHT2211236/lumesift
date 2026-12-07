"""服务商配置和本机 API Key 存储。"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import threading
import uuid
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger("pic_selecter")
from .edition import CONFIG as CONFIG_DIR
from . import platform as platform_compat
CONFIG_FILE = CONFIG_DIR / "llm_provider.json"
KEYS_FILE = CONFIG_DIR / "llm_keys.json"
LEGACY_KEY_FILE = CONFIG_DIR / "ark_key"
CONFIG_LOCK = threading.RLock()

DEFAULT_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
PROVIDERS = {
    "ark": {"label": "火山方舟（Ark）", "base_url": DEFAULT_BASE_URL,
            "console": "https://console.volcengine.com/ark", "thinking": True,
            "filter": "ark", "default_model": "doubao-seed-2-0-mini-260428",
            "key_hint": "粘贴火山方舟 API Key"},
    "openrouter": {"label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
                   "console": "https://openrouter.ai/settings/keys", "thinking": False,
                   "filter": "openrouter", "default_model": "nvidia/nemotron-3.5-super-vl:free",
                   "key_hint": "粘贴 OpenRouter API Key"},
    "zhipu": {"label": "智谱 GLM", "base_url": "https://open.bigmodel.cn/api/paas/v4",
              "console": "https://open.bigmodel.cn/usercenter/apikeys", "thinking": True,
              "filter": "all", "default_model": "glm-4.6v-flash",
              "key_hint": "粘贴智谱 GLM API Key"},
    "custom": {"label": "自定义（OpenAI 兼容）", "base_url": "",
               "console": "", "thinking": False, "filter": "all",
               "default_model": "", "key_hint": "粘贴该服务商 API Key"},
}


def normalize_base_url(value: str) -> str:
    url = (value or "").strip().strip('"').strip("'")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    parts = urlsplit(url.rstrip("/"))
    path = parts.path.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, parts.fragment))


def detect_provider(base_url: str) -> str:
    url = normalize_base_url(base_url).lower()
    if not url:
        return "ark"
    for provider, item in PROVIDERS.items():
        preset = normalize_base_url(item["base_url"]).lower()
        if preset and url == preset:
            return provider
    parts = urlsplit(url)
    if parts.path in {"", "/"}:
        for provider, item in PROVIDERS.items():
            if parts.hostname == urlsplit(item["base_url"]).hostname and item["base_url"]:
                return provider
    return "custom"


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError) as exc:
        logger.warning("读取 LLM 配置文件失败（%s）：%s", path.name, exc)
        return {}


def _write(path: Path, data: dict, mode: int) -> None:
    from .storage import check_space
    check_space(path.parent)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
        platform_compat.sync_directory(path.parent)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def load_config() -> dict:
    data = _read(CONFIG_FILE)
    env_base = normalize_base_url(os.getenv("ARK_BASE_URL", ""))
    provider = str(data.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        provider = detect_provider(env_base)
    from .edition import PACKAGED
    if PACKAGED and not data and not env_base:
        provider = "custom"
    base_url = (normalize_base_url(data.get("base_url", "")) if provider == "custom"
                else PROVIDERS[provider]["base_url"])
    if provider == "custom" and not base_url:
        base_url = env_base
    return {"provider": provider, "base_url": base_url,
            "model": str(data.get("model") or "").strip()}


def load_keys() -> dict[str, str]:
    return {str(k): v.strip() for k, v in _read(KEYS_FILE).items()
            if isinstance(v, str)}


def key_slot(provider: str, base_url: str = "") -> str:
    if provider != "custom":
        return provider
    endpoint = normalize_base_url(base_url)
    suffix = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:16]
    return f"custom:{suffix}"


def _image_probe_scope(config: dict) -> str:
    identity = [config.get("provider"), normalize_base_url(config.get("base_url", "")),
                config.get("api_key", ""), "image_grid_json_v1"]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()


def image_probe_results(config: dict) -> dict:
    """图片实测按接口和凭据隔离；不把看图成功当作评分验证。"""
    data = _read(CONFIG_DIR / "model_image_probes.json").get(_image_probe_scope(config), {})
    if not isinstance(data, dict):
        return {}
    now = time.time()
    return {model: result for model, result in data.items()
            if isinstance(result, dict) and isinstance(result.get("at"), (int, float))
            and 0 <= now - result["at"] < 7 * 86400}


def record_image_probe(config: dict, model: str) -> None:
    with CONFIG_LOCK:
        path = CONFIG_DIR / "model_image_probes.json"
        data = _read(path)
        scope = _image_probe_scope(config)
        if not isinstance(data.get(scope), dict):
            data[scope] = {}
        data[scope][model] = {"at": time.time()}
        _write(path, data, 0o600)


def get_key(provider: str, base_url: str = "") -> str:
    return load_keys().get(key_slot(provider, base_url), "")


def save_key(provider: str, key: str, base_url: str = "") -> None:
    keys = load_keys()
    slot = key_slot(provider, base_url)
    keys[slot] = key.strip()  # 空值作为已清除标记，阻止旧文件/环境变量恢复旧密钥
    _write(KEYS_FILE, keys, 0o600)


def save_config(provider: str, base_url: str = "", model: str = "", *, models: list | None = None) -> dict:
    if provider not in PROVIDERS:
        raise ValueError("不支持的服务商")
    url = normalize_base_url(base_url) if provider == "custom" else PROVIDERS[provider]["base_url"]
    if provider == "custom" and not url:
        raise ValueError("自定义服务商需要填写 Base URL")
    config = {"provider": provider, "base_url": url, "model": model.strip()}
    if models is not None:
        config["model_catalog"] = models
        config["models_updated_at"] = time.time()
    if _read(CONFIG_FILE).get("legacy_key_migrated"):
        config["legacy_key_migrated"] = True
    _write(CONFIG_FILE, config, 0o600)
    return config


def persist(provider: str, base_url: str, key: str, model: str, *, models: list | None = None) -> dict:
    """两份文件保存时保留原密钥，配置写入失败则恢复原密钥表。"""
    with CONFIG_LOCK:
        old_keys = load_keys()
        save_key(provider, key, base_url)
        try:
            return save_config(provider, base_url, model, models=models)
        except OSError:
            _write(KEYS_FILE, old_keys, 0o600)
            raise


def migrate_legacy_key() -> str | None:
    """复制旧版 ark_key 到按服务商存储，保留旧文件作为回滚副本。"""
    current = _read(CONFIG_FILE)
    if current.get("legacy_key_migrated"):
        return None
    try:
        key = LEGACY_KEY_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning("读取旧 API Key 文件失败：%s", exc)
        return None
    if not key:
        return None
    provider = detect_provider(os.getenv("ARK_BASE_URL", ""))
    keys = load_keys()
    base_url = normalize_base_url(os.getenv("ARK_BASE_URL", "")) or DEFAULT_BASE_URL
    if key_slot(provider, base_url) not in keys:
        save_key(provider, key, base_url)
        logger.info("已迁移旧 API Key 到服务商 %s", provider)
    marker = dict(current)
    marker["legacy_key_migrated"] = True
    _write(CONFIG_FILE, marker, 0o600)
    return provider


def apply_environment() -> dict:
    """加载当前配置到兼容旧代码的运行时环境变量。"""
    migrate_legacy_key()
    config = load_config()
    provider = config["provider"]
    source_provider = detect_provider(os.getenv("ARK_BASE_URL", ""))
    key = get_key(provider, config["base_url"])
    if not key and source_provider == provider and key_slot(provider, config["base_url"]) not in load_keys():
        key = os.getenv("ARK_API_KEY", "").strip()
    os.environ["PIC_SELECTER_LLM_PROVIDER"] = provider
    os.environ["ARK_BASE_URL"] = config["base_url"]
    if key:
        os.environ["ARK_API_KEY"] = key
    else:
        os.environ.pop("ARK_API_KEY", None)
    return {**config, "api_key": key}


def public_state() -> dict:
    config = load_config()
    keys = load_keys()
    source_provider = detect_provider(os.getenv("ARK_BASE_URL", ""))
    key = get_key(config["provider"], config["base_url"])
    source = "file" if key else None
    if not key and source_provider == config["provider"] and os.getenv("ARK_API_KEY") and key_slot(config["provider"], config["base_url"]) not in keys:
        key = os.getenv("ARK_API_KEY", "").strip()
        source = "env" if key else None
    return {
        **config,
        "configured": bool(key),
        "source": source,
        "providers": [{
            "id": provider, "label": item["label"], "base_url": item["base_url"],
            "console": item["console"], "default_model": item["default_model"],
            "key_hint": item["key_hint"],
            "configured": bool(get_key(provider, config["base_url"] if provider == config["provider"] else item["base_url"])),
        } for provider, item in PROVIDERS.items()],
    }
