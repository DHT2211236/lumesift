"""服务商配置、密钥迁移与并发隔离回归，使用本机替身。"""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import app as server
from pic_selecter import llm_config as config, llm_judge as judge, llm_runtime as runtime
from pic_selecter import tycoon_pipeline as pipeline

PROBE_COLORS = ["red", "blue", "green", "yellow", "black", "white"]

def test_zhipu_missing_catalog_models_are_restored_without_chat(monkeypatch):
    monkeypatch.setattr(judge, "_client", lambda: fake_client([{"id": "glm-4.6"}]))
    monkeypatch.setattr(judge, "_chat_once_request", lambda *a, **kw: pytest.fail("目录读取不应调用聊天"))
    payload = {"provider": "zhipu", "key": "zhipu-offline-key", "model": "glm-4.6v-flash"}
    client = server.app.test_client()
    found = client.post("/api/llm_discover", json=payload, headers={"Origin": "http://localhost"})
    assert found.status_code == 200
    model = next(m for m in found.json["models"] if m["id"] == payload["model"])
    assert model["source"] == "preset" and model["vision"] == "unknown"
    assert not model["image_verified"] and not model["verified"]
    assert "历史预设" in model["label"] and "待验证" in model["label"]
    assert post(payload).status_code == 200
    models = client.get("/api/llm_models").json["models"]
    assert sum(m["id"] == payload["model"] for m in models) == 1
    token = judge.set_task_config({**config.load_config(), "api_key": payload["key"]})
    try:
        judge.require_llm_capabilities()
    finally:
        judge.reset_task_config(token)


@pytest.mark.parametrize("provider,url", [
    ("custom", "https://other.invalid/v1"),
    ("openrouter", "https://openrouter.ai/api/v1"),
    ("zhipu", "https://open.bigmodel.cn/alternate/v4"),
])
def test_zhipu_presets_do_not_leak_to_other_endpoints(monkeypatch, provider, url):
    monkeypatch.setattr(judge, "_client", lambda: fake_client([{"id": "photo"}]))
    token = judge.set_thread_config({"provider": provider, "base_url": url, "api_key": "test"})
    try:
        assert [m["id"] for m in judge.list_models()] == ["photo"]
    finally:
        judge.reset_thread_config(token)


def test_preset_dedup_keeps_catalog_capability_and_cached_probes_expire(monkeypatch):
    monkeypatch.setattr(judge, "_client", lambda: fake_client([
        {"id": "glm-4.6v-flash", "input_modalities": ["text"]}]))
    cfg = {"provider": "zhipu", "base_url": config.PROVIDERS["zhipu"]["base_url"], "api_key": "test"}
    token = judge.set_thread_config(cfg)
    try:
        models = judge.list_models(include_all=True)
        assert sum(m["id"] == "glm-4.6v-flash" for m in models) == 1
        assert next(m for m in models if m["id"] == "glm-4.6v-flash")["vision"] == "unsupported"
        config.record_image_probe(cfg, "glm-4.6v-flash")
        assert next(m for m in judge.list_models() if m["id"] == "glm-4.6v-flash")["image_verified"]
        monkeypatch.setattr(config.time, "time", lambda: 2**40)
        assert not any(m["id"] == "glm-4.6v-flash" for m in judge.list_models())
    finally:
        judge.reset_thread_config(token)


@pytest.mark.parametrize("status", [401, 403, 500])
def test_zhipu_presets_never_hide_catalog_auth_or_server_errors(monkeypatch, status):
    class Failure(Exception):
        status_code = status
    def listing(**kwargs):
        raise Failure("catalog error")
    monkeypatch.setattr(judge, "_client", lambda: SimpleNamespace(models=SimpleNamespace(list=listing)))
    token = judge.set_thread_config({"provider": "zhipu", "base_url": config.PROVIDERS["zhipu"]["base_url"], "api_key": "test"})
    try:
        with pytest.raises(judge.LLMJudgeError):
            judge.list_models()
    finally:
        judge.reset_thread_config(token)


def test_zhipu_presets_survive_directory_not_implemented(monkeypatch):
    class Missing(Exception):
        status_code = 404
    def listing(**kwargs):
        raise Missing("no directory")
    monkeypatch.setattr(judge, "_client", lambda: SimpleNamespace(models=SimpleNamespace(list=listing)))
    token = judge.set_thread_config({"provider": "zhipu", "base_url": config.PROVIDERS["zhipu"]["base_url"], "api_key": "test"})
    try:
        assert "glm-4.6v-flash" in {m["id"] for m in judge.list_models()}
    finally:
        judge.reset_thread_config(token)


def test_manual_probe_uses_original_job_credentials_and_preserves_pause(monkeypatch, tmp_path):
    cfg = {"provider": "custom", "base_url": "https://original.invalid/v1", "api_key": "job-only-key"}
    control = runtime.TaskControl("old-model")
    control.paused = True
    job = server.JobState(folder=str(tmp_path), dry_run=True, engine="tycoon", job_id="original-job",
                          llm_model="old-model", llm_provider=cfg["provider"], llm_base_url=cfg["base_url"],
                          llm_api_key=cfg["api_key"], status="paused", ai_stage="scoring", ai_done=18, ai_total=399,
                          request_control=control)
    server.JOBS[job.job_id] = job
    monkeypatch.setattr("random.choices", lambda values, k: PROBE_COLORS)
    monkeypatch.setattr(judge, "_client", lambda: fake_client([{"id": "old-model"}]))
    def answer(*args, **kwargs):
        assert judge.active_config()["base_url"] == cfg["base_url"]
        assert judge.active_config()["api_key"] == cfg["api_key"]
        assert args[1] == "manual-photo" and kwargs["task_type"] == "model_probe"
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
            message=SimpleNamespace(content=json.dumps({"colors": PROBE_COLORS})))])
    monkeypatch.setattr(judge, "_chat_once_request", answer)
    client = server.app.test_client()
    response = client.post("/api/llm_probe", json={"job_id": job.job_id, "model": "manual-photo",
        "key": "wrong-key", "base_url": "https://wrong.invalid/v1"}, headers={"Origin": "http://localhost"})
    assert response.status_code == 200 and response.json["model_info"]["image_verified"]
    assert not config.KEYS_FILE.exists() and not config.CONFIG_FILE.exists()
    assert job.status == "paused" and control.paused and job.llm_model == "old-model"
    assert (job.ai_done, job.ai_total) == (18, 399)
    models = client.get("/api/llm_models?job_id=" + job.job_id).json["models"]
    manual = next(m for m in models if m["id"] == "manual-photo")
    assert manual["source"] == "manual" and manual["image_verified"]
    judge._MODELS_CACHE.clear()
    models = client.get("/api/llm_models?job_id=" + job.job_id).json["models"]
    assert any(m["id"] == "manual-photo" for m in models)
    token = judge.set_thread_config({**cfg, "api_key": "different-key"})
    try:
        assert not any(m["id"] == "manual-photo" for m in judge.list_models())
    finally:
        judge.reset_thread_config(token)
    monkeypatch.setattr(server, "save_jobs_registry", lambda **kwargs: None)
    switched = client.post("/api/job_decision", json={"job_id": job.job_id, "action": "model",
        "model": "manual-photo"}, headers={"Origin": "http://localhost"})
    assert switched.status_code == 200 and job.llm_model == "manual-photo"
    assert not control.paused and (job.ai_done, job.ai_total) == (18, 399)


@pytest.mark.parametrize("payload", [{"job_id": "missing", "model": "photo"},
    {"job_id": ["invalid"], "model": "photo"}, [], {"provider": "ark", "model": ["bad"]}])
def test_manual_probe_invalid_task_or_model_never_calls_api(monkeypatch, payload):
    monkeypatch.setattr(judge, "_client", lambda: pytest.fail("无效输入不应调用 API"))
    response = server.app.test_client().post("/api/llm_probe", json=payload, headers={"Origin": "http://localhost"})
    assert response.status_code == 400



@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "provider.json")
    monkeypatch.setattr(config, "KEYS_FILE", tmp_path / "keys.json")
    monkeypatch.setattr(config, "LEGACY_KEY_FILE", tmp_path / "ark_key")
    monkeypatch.setenv("ARK_API_KEY", "old-offline-key")
    monkeypatch.setenv("ARK_BASE_URL", config.DEFAULT_BASE_URL)
    monkeypatch.setenv("PIC_SELECTER_LLM_PROVIDER", "ark")
    monkeypatch.setenv("ARK_MAX_WORKERS", "2")
    monkeypatch.setenv("PIC_SELECTER_CONCURRENCY_HISTORY", str(tmp_path / "concurrency.json"))
    monkeypatch.setenv("PIC_SELECTER_REQUEST_LOG", str(tmp_path / "requests.jsonl"))
    monkeypatch.setattr(judge, "_MODELS_CACHE", {})
    monkeypatch.setattr(judge, "_STRUCTURED_OUTPUT_REJECTED", set())
    monkeypatch.setattr(judge, "_CLIENTS", {})
    monkeypatch.setattr(runtime, "_LIMITERS", {})
    monkeypatch.setattr(server, "JOBS", {})
    token1, token2 = judge.set_task_config(None), judge.set_thread_config(None)
    yield
    judge.reset_thread_config(token2)
    judge.reset_task_config(token1)


def post(payload):
    return server.app.test_client().post("/api/llm_config", json=payload,
                                         headers={"Origin": "http://localhost"})


def fake_client(models):
    return SimpleNamespace(
        models=SimpleNamespace(list=lambda **kwargs: SimpleNamespace(data=models)),
        get=lambda *args, **kwargs: {"data": {"limit_remaining": 1}},
    )


def test_legacy_key_inferred_from_original_endpoint_and_migrated_once(monkeypatch):
    monkeypatch.setenv("ARK_BASE_URL", config.PROVIDERS["zhipu"]["base_url"])
    config.LEGACY_KEY_FILE.write_text("legacy-test-key")
    assert config.migrate_legacy_key() == "zhipu"
    assert config.get_key("zhipu") == "legacy-test-key"
    assert config.KEYS_FILE.stat().st_mode & 0o777 == 0o600
    config.save_config("openrouter", model="vision-test")
    config.save_key("openrouter", "new-test-key")
    monkeypatch.setenv("ARK_BASE_URL", config.PROVIDERS["openrouter"]["base_url"])
    config.apply_environment()
    assert os.environ["ARK_API_KEY"] == "new-test-key"
    assert config.get_key("zhipu") == "legacy-test-key"
    assert config.LEGACY_KEY_FILE.read_text() == "legacy-test-key"


def test_cleared_key_stays_cleared_after_restart(monkeypatch):
    config.LEGACY_KEY_FILE.write_text("legacy-test-key")
    config.apply_environment()
    config.save_key("ark", "")
    monkeypatch.setenv("ARK_API_KEY", "legacy-test-key")
    config.apply_environment()
    assert not os.getenv("ARK_API_KEY")
    assert config.public_state()["configured"] is False


def test_custom_keys_are_endpoint_scoped():
    config.save_key("custom", "first-test-key", "https://one.invalid/v1")
    config.save_key("custom", "second-test-key", "https://two.invalid/v1")
    assert config.get_key("custom", "https://one.invalid/v1") == "first-test-key"
    assert config.get_key("custom", "https://two.invalid/v1") == "second-test-key"
    assert config.get_key("custom", "https://three.invalid/v1") == ""


def test_openrouter_only_lists_image_models_and_free_metadata(monkeypatch):
    token = judge.set_thread_config({"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": "test"})
    monkeypatch.setattr(judge, "_client", lambda: fake_client([
        {"id": "text-only", "architecture": {"input_modalities": ["text"]}},
        {"id": "vision-free", "architecture": {"input_modalities": ["text", "image"]},
         "pricing": {"prompt": "0", "completion": "0"}, "context_length": 1048576},
    ]))
    try:
        result = judge.list_models()
        assert [m["id"] for m in result] == ["vision-free"]
        assert result[0]["tier"] == "free" and result[0]["context"] == 1048576
    finally:
        judge.reset_thread_config(token)


@pytest.mark.parametrize("provider,expected", [("ark", ["doubao-seed-vision", "text-only"]),
                                               ("custom", ["doubao-seed-vision", "text-only"])])
def test_missing_metadata_is_retained_as_unknown_without_inventing_models(monkeypatch, provider, expected):
    token = judge.set_thread_config({"provider": provider, "base_url": "https://endpoint.invalid/v1", "api_key": "test"})
    monkeypatch.setattr(judge, "_client", lambda: fake_client([{"id": "text-only"}, {"id": "doubao-seed-vision"}]))
    try:
        assert [m["id"] for m in judge.list_models()] == expected
    finally:
        judge.reset_thread_config(token)


@pytest.mark.parametrize("metadata,expected", [
    ({"input_modalities": [], "output_modalities": []}, "unknown"),
    ({"input_modalities": [" TEXT ", " IMAGE "], "output_modalities": [" TEXT "]}, "supported"),
    ({"input_modalities": ["image_url"], "output_modalities": ["output_text"]}, "supported"),
    ({"input_modalities": ["input_image"]}, "supported"),
    ({"input_modalities": [{"type": "image"}]}, "unknown"),
    ({"input_modalities": ["text", "future-modality"]}, "unknown"),
    ({"input_modalities": [None]}, "unknown"),
    ({"input_modalities": "text,image"}, "unknown"),
    ({"architecture": {"input_modalities": []}, "input_modalities": ["image"]}, "supported"),
    ({"architecture": {"input_modalities": ["text"]}, "input_modalities": ["image"]}, "unknown"),
    ({"input_modalities": ["image"], "output_modalities": []}, "supported"),
    ({"input_modalities": ["text"]}, "unsupported"),
    ({"input_modalities": ["image"], "output_modalities": ["audio"]}, "unsupported"),
])
def test_catalog_metadata_is_conservative_without_model_name_guesses(monkeypatch, metadata, expected):
    monkeypatch.setattr(judge, "_client", lambda: fake_client([{"id": "deepseek-test", **metadata}]))
    model = judge.list_models(include_all=True)[0]
    assert model["vision"] == expected
    assert model["catalog_vision"] == expected
    assert model["scoring_status"] == "unverified"
    assert not model["image_verified"]
    assert "不适用照片评分" not in model["label"]


def test_empty_metadata_model_can_be_saved_and_pass_startup_validation(monkeypatch):
    monkeypatch.setattr(judge, "_client", lambda: fake_client([
        {"id": "deepseek-test", "input_modalities": [], "output_modalities": []}]))
    payload = {"provider": "custom", "base_url": "https://gateway.invalid/v1", "key": "test-key", "model": "deepseek-test"}
    assert post(payload).status_code == 200
    token = judge.set_task_config({**payload, "api_key": payload["key"]})
    try:
        judge.require_llm_capabilities()
    finally:
        judge.reset_task_config(token)


@pytest.mark.parametrize("url,expected", [
    ("api.example.com/v1/chat/completions/", "https://api.example.com/v1"),
    ("https://openrouter.ai/api/v1/models", "https://openrouter.ai/api/v1"),
    ("https://api.example.com/custom/prefix", "https://api.example.com/custom/prefix"),
])
def test_normalizes_only_known_endpoint_suffixes(url, expected):
    assert config.normalize_base_url(url) == expected


def test_provider_detection_checks_actual_host_and_preserves_custom_paths():
    assert config.detect_provider("https://openrouter.ai.evil.invalid/api/v1") == "custom"
    assert config.detect_provider("https://example.invalid/bigmodel.cn") == "custom"
    assert config.detect_provider("https://open.bigmodel.cn/alternate/v4") == "custom"
    assert config.detect_provider("https://openrouter.ai") == "openrouter"


def test_discovery_does_not_save_or_send_chat_requests(monkeypatch):
    calls = []
    def client():
        calls.append(judge.active_config().copy())
        return fake_client([
            {"id": "text", "architecture": {"input_modalities": ["text"]}},
            {"id": "vision", "architecture": {"input_modalities": ["image"], "output_modalities": ["text"]}},
            {"id": "unknown"},
        ])
    monkeypatch.setattr(judge, "_client", client)
    r = server.app.test_client().post("/api/llm_discover", json={"provider": "auto",
        "base_url": "https://openrouter.ai/api/v1/chat/completions", "key": "draft-test-key"}, headers={"Origin": "http://localhost"})
    assert r.status_code == 200
    assert r.json["provider"] == "openrouter" and r.json["model"] == "vision"
    assert len(r.json["models"]) == 3
    assert not config.KEYS_FILE.exists() and not config.CONFIG_FILE.exists()
    assert "draft-test-key" not in r.get_data(as_text=True)
    assert judge.active_config()["provider"] == "ark"
    assert calls[0]["base_url"] == "https://openrouter.ai/api/v1"


def test_discovery_then_save_reuses_catalog_and_preserves_selected_model(monkeypatch):
    calls = []
    client = fake_client([{"id": "photo-1"}, {"id": "photo-2"}])
    client.models.list = lambda **kwargs: calls.append(kwargs) or SimpleNamespace(data=[{"id": "photo-1"}, {"id": "photo-2"}])
    monkeypatch.setattr(judge, "_client", lambda: client)
    payload = {"provider": "auto", "base_url": "https://custom.invalid/v1/models", "key": "draft-test-key"}
    r = server.app.test_client().post("/api/llm_discover", json=payload, headers={"Origin": "http://localhost"})
    assert r.status_code == 200 and r.json["model"] == ""
    r = post({**payload, "model": "photo-2"})
    assert r.status_code == 200 and r.json["model"] == "photo-2"
    assert len(calls) == 1
    assert config.load_config()["base_url"] == "https://custom.invalid/v1"


def test_full_catalog_is_paginated_deduplicated_and_photo_list_filtered(monkeypatch):
    calls = []
    def listing(**kwargs):
        calls.append(kwargs)
        if not kwargs:
            return SimpleNamespace(data=[{"id":"text", "input_modalities":["text"]}, {"id":"photo", "input_modalities":["image"]}], has_more=True, last_id="photo")
        return SimpleNamespace(data=[{"id":"photo", "input_modalities":["image"]}, {"id":"new-model"}], has_more=False)
    monkeypatch.setattr(judge, "_client", lambda: SimpleNamespace(models=SimpleNamespace(list=listing)))
    assert len(judge.list_models(include_all=True)) == 3
    assert [m["id"] for m in judge.list_models()] == ["new-model", "photo"]
    assert calls == [{}, {"extra_query":{"after":"photo"}}]


def test_invalid_pagination_is_an_error_not_an_incomplete_catalog(monkeypatch):
    monkeypatch.setattr(judge, "_client", lambda: SimpleNamespace(models=SimpleNamespace(
        list=lambda **kwargs: SimpleNamespace(data=[{"id":"repeat"}], has_more=True, last_id="repeat"))))
    with pytest.raises(judge.LLMJudgeError, match="分页游标"):
        judge.list_models(include_all=True)
    assert not judge._MODELS_CACHE


def test_failed_later_catalog_page_never_enables_manual_fallback(monkeypatch):
    class MissingPage(Exception):
        status_code = 404
    def listing(**kwargs):
        if kwargs:
            raise MissingPage("second page unavailable")
        return SimpleNamespace(data=[{"id":"first"}],has_more=True,last_id="first")
    monkeypatch.setattr(judge,"_client",lambda:SimpleNamespace(models=SimpleNamespace(list=listing)))
    with pytest.raises(judge.LLMJudgeError) as failure:
        judge.list_models(include_all=True)
    assert not isinstance(failure.value,judge.ModelCatalogUnavailable)
    assert not judge._MODELS_CACHE


def test_zhipu_catalog_distinguishes_presets_from_actual_catalog(monkeypatch):
    token = judge.set_thread_config({"provider":"zhipu", "base_url":config.PROVIDERS["zhipu"]["base_url"], "api_key":"test"})
    monkeypatch.setattr(judge, "_client", lambda: fake_client([{"id":"only-model-returned"}]))
    try:
        models = judge.list_models(include_all=True)
        assert [m["id"] for m in models if m["source"] == "catalog"] == ["only-model-returned"]
        presets = [m for m in models if m["source"] == "preset"]
        assert any(m["id"] == "glm-4.6v-flash" for m in presets)
        assert all(m["vision"] == "unknown" and not m["image_verified"] for m in presets)
    finally:
        judge.reset_thread_config(token)


def test_missing_catalog_allows_explicit_manual_save_and_survives_reload(monkeypatch):
    def unavailable(**kwargs):
        raise judge.ModelCatalogUnavailable("接口没有模型目录")
    monkeypatch.setattr(judge, "list_models", unavailable)
    payload={"provider":"auto", "base_url":"https://custom.invalid/v1", "key":"manual-test-key"}
    client=server.app.test_client()
    r=client.post("/api/llm_discover",json=payload,headers={"Origin":"http://localhost"})
    assert r.status_code == 200 and r.json["manual"]
    assert post(payload).status_code == 400
    r=post({**payload,"model":"manual-vision"})
    assert r.status_code == 200 and r.json["model"] == "manual-vision"
    reloaded=client.get("/api/llm_models")
    assert reloaded.status_code == 200 and reloaded.json["models"][0]["source"] == "manual"


@pytest.mark.parametrize("status,manual", [(404,True),(405,True),(501,True),(401,False),(403,False),(500,False)])
def test_manual_fallback_is_only_for_unsupported_model_directory(monkeypatch,status,manual):
    class Failure(Exception):
        status_code=status
    def listing(**kwargs):
        raise Failure("endpoint error")
    monkeypatch.setattr(judge,"_client",lambda:SimpleNamespace(models=SimpleNamespace(list=listing)))
    error=judge.ModelCatalogUnavailable if manual else judge.LLMJudgeError
    with pytest.raises(error):
        judge.list_models()
    assert not judge._MODELS_CACHE


def test_save_rejects_explicitly_nonvisual_or_missing_model(monkeypatch):
    monkeypatch.setattr(judge,"list_models",lambda **kwargs:[{"id":"text", "vision":"unsupported"},{"id":"photo", "vision":"supported"}])
    for model in ["text","not-in-list"]:
        assert post({"provider":"custom","base_url":"https://custom.invalid/v1","key":"test", "model":model}).status_code == 400
    assert not config.KEYS_FILE.exists()


def test_existing_default_is_preserved_and_custom_endpoint_never_borrows_key(monkeypatch):
    config.persist("custom","https://one.invalid/v1","first-test-key","kept")
    monkeypatch.setattr(judge,"list_models",lambda **kwargs:[{"id":"other"},{"id":"kept"}])
    assert post({"provider":"auto","base_url":"https://one.invalid/v1"}).json["model"] == "kept"
    assert post({"provider":"auto","base_url":"https://two.invalid/v1"}).status_code == 400


def test_image_probe_is_explicit_redacts_failures_and_never_saves(monkeypatch):
    def fail(*args,**kwargs):
        assert kwargs["task_type"] == "model_probe"
        assert args[2][0]["content"][1]["image_url"]["url"].startswith("data:image/")
        raise RuntimeError("probe-test-key error")
    monkeypatch.setattr(judge,"_client",lambda:None)
    monkeypatch.setattr(judge,"_chat_once_request",fail)
    r=server.app.test_client().post("/api/llm_probe",json={"provider":"custom","base_url":"https://custom.invalid/v1","key":"probe-test-key","model":"photo"},headers={"Origin":"http://localhost"})
    assert r.status_code == 400 and "probe-test-key" not in r.get_data(as_text=True)
    assert not config.KEYS_FILE.exists()


def test_image_probe_checks_actual_colors_and_json(monkeypatch):
    monkeypatch.setattr("random.choices",lambda values, k: PROBE_COLORS)
    monkeypatch.setattr(judge,"_client",lambda:None)
    def answer(*args,**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",message=SimpleNamespace(content=json.dumps({"colors": PROBE_COLORS})))])
    monkeypatch.setattr(judge,"_chat_once_request",answer)
    r=server.app.test_client().post("/api/llm_probe",json={"provider":"custom","base_url":"https://custom.invalid/v1","key":"test","model":"photo"},headers={"Origin":"http://localhost"})
    assert r.status_code == 200 and r.json["ok"]
    assert r.json["model_info"]["image_verified"]
    assert r.json["model_info"]["scoring_status"] == "unverified"
    assert not config.KEYS_FILE.exists()


def test_successful_image_probe_overrides_catalog_for_save_reload_and_preflight(monkeypatch):
    calls = []
    monkeypatch.setattr("random.choices", lambda values, k: PROBE_COLORS)
    def catalog(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(data=[{"id": "deepseek-test", "input_modalities": ["text"]}])
    monkeypatch.setattr(judge, "_client", lambda: SimpleNamespace(models=SimpleNamespace(list=catalog)))
    monkeypatch.setattr(judge, "_chat_once_request", lambda *args, **kwargs: SimpleNamespace(choices=[
        SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps({"colors": PROBE_COLORS})))]))
    payload = {"provider": "custom", "base_url": "https://gateway.invalid/v1", "key": "test-key", "model": "deepseek-test"}
    assert post(payload).status_code == 400
    client = server.app.test_client()
    response = client.post("/api/llm_probe", json=payload, headers={"Origin": "http://localhost"})
    assert response.status_code == 200
    assert not config.KEYS_FILE.exists() and not config.CONFIG_FILE.exists()
    assert post(payload).status_code == 200
    # 模拟重新打开应用：目录缓存清空，但本机保存的实测能力仍可读取。
    judge._MODELS_CACHE.clear()
    restored = client.get("/api/llm_models")
    assert restored.status_code == 200
    model = restored.json["models"][0]
    assert model["id"] == "deepseek-test" and model["vision"] == "supported"
    assert model["catalog_vision"] == "unsupported" and model["image_verified"]
    assert model["verified"] is False and model["scoring_status"] == "unverified"
    assert "图片实测通过" in model["label"] and "评分待验证" in model["label"]
    token = judge.set_task_config({"provider": "custom", "base_url": payload["base_url"], "api_key": payload["key"], "model": payload["model"]})
    try:
        judge.require_llm_capabilities()
    finally:
        judge.reset_task_config(token)
    assert len(calls) == 2
    contents = (config.CONFIG_DIR / "model_image_probes.json").read_text()
    assert "test-key" not in contents


def test_image_probe_records_are_scoped_and_expire(monkeypatch):
    cfg = {"provider": "custom", "base_url": "https://gateway.invalid/v1", "api_key": "first-test-key"}
    monkeypatch.setattr(config.time, "time", lambda: 1000)
    config.record_image_probe(cfg, "deepseek-test")
    base = {"id": "deepseek-test", "vision": "unsupported", "label_base": "deepseek-test", "verified": False}
    assert judge._with_image_probes([base], cfg)[0]["vision"] == "supported"
    assert base["vision"] == "unsupported"
    for changed in [{"provider": "openrouter"}, {"base_url": "https://other.invalid/v1"}, {"api_key": "second-test-key"}]:
        assert judge._with_image_probes([base], {**cfg, **changed})[0]["vision"] == "unsupported"
    assert not judge._with_image_probes([{**base, "id": "other-model"}], cfg)[0]["image_verified"]
    monkeypatch.setattr(config.time, "time", lambda: 1000 + 7 * 86400)
    assert judge._with_image_probes([base], cfg)[0]["vision"] == "unsupported"


@pytest.mark.parametrize("finish,content", [("stop", '{"colors":["red"]}'), ("length", json.dumps({"colors": PROBE_COLORS}))])
def test_failed_or_truncated_image_probe_never_unlocks_catalog(monkeypatch, finish, content):
    monkeypatch.setattr("random.choices", lambda values, k: PROBE_COLORS)
    monkeypatch.setattr(judge, "_client", lambda: fake_client([{"id": "text", "input_modalities": ["text"]}]))
    monkeypatch.setattr(judge, "_chat_once_request", lambda *args, **kwargs: SimpleNamespace(choices=[
        SimpleNamespace(finish_reason=finish, message=SimpleNamespace(content=content))]))
    payload = {"provider": "custom", "base_url": "https://gateway.invalid/v1", "key": "test-key", "model": "text"}
    response = server.app.test_client().post("/api/llm_probe", json=payload, headers={"Origin": "http://localhost"})
    assert response.status_code == 400
    assert post(payload).status_code == 400
    assert not (config.CONFIG_DIR / "model_image_probes.json").exists()


def test_malformed_image_probe_scope_does_not_break_discovery():
    cfg = {"provider": "custom", "base_url": "https://gateway.invalid/v1", "api_key": "test"}
    config._write(config.CONFIG_DIR / "model_image_probes.json", {config._image_probe_scope(cfg): []}, 0o600)
    assert config.image_probe_results(cfg) == {}
    config.record_image_probe(cfg, "photo")
    assert "photo" in config.image_probe_results(cfg)


def test_model_transport_does_not_follow_redirects_with_credentials(monkeypatch):
    import openai
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if self.path == "/v1/models":
                self.send_response(302)
                self.send_header("Location", "/unexpected")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"object":"list","data":[]}')
        def log_message(self, *args):
            pass
    listener = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=listener.serve_forever, daemon=True)
    thread.start()
    token = judge.set_thread_config({"provider":"custom", "base_url":f"http://127.0.0.1:{listener.server_port}/v1", "api_key":"local-test-key"})
    try:
        with pytest.raises(openai.APIStatusError):
            judge._client().models.list()
        assert seen == ["/v1/models"]
    finally:
        judge.reset_thread_config(token)
        listener.shutdown()
        listener.server_close()
        thread.join(timeout=2)


def test_saved_catalog_is_metadata_not_a_secret_or_verified_permission(monkeypatch):
    monkeypatch.setattr(judge,"list_models",lambda **kwargs:[{"id":"unknown", "vision":"unknown", "verified":False}])
    r=post({"provider":"auto","base_url":"https://custom.invalid/v1","key":"catalog-test-key","model":"unknown"})
    assert r.status_code == 200
    data=json.loads(config.CONFIG_FILE.read_text())
    assert data["model_catalog"][0]["verified"] is False
    assert data["models_updated_at"] > 0
    assert "catalog-test-key" not in config.CONFIG_FILE.read_text()


def test_manual_task_preflight_uses_its_own_explicit_model(monkeypatch, tmp_path):
    job=server.JobState(folder=str(tmp_path),dry_run=True,engine="tycoon",llm_model="manual-photo",job_id="manual-job")
    config.persist("custom","https://manual.invalid/v1","manual-key","manual-photo",models=[])
    monkeypatch.setenv("ARK_BASE_URL","https://manual.invalid/v1")
    monkeypatch.setenv("ARK_API_KEY","manual-key")
    monkeypatch.setenv("PIC_SELECTER_LLM_PROVIDER","custom")
    def missing(**kwargs):
        raise judge.ModelCatalogUnavailable("no catalogue")
    monkeypatch.setattr(judge,"list_models",missing)
    snapshot=server._llm_config_for_job(job)
    token=judge.set_task_config(snapshot)
    try:
        judge.require_llm_capabilities()
        assert snapshot["model"] == "manual-photo"
    finally:
        judge.reset_task_config(token)


def test_preflight_does_not_ignore_auth_errors_for_manual_selection(monkeypatch):
    token=judge.set_task_config({"provider":"custom","base_url":"https://manual.invalid/v1","api_key":"test","model":"manual-photo"})
    def reject(**kwargs):
        raise judge.LLMJudgeError("401 denied")
    monkeypatch.setattr(judge,"list_models",reject)
    try:
        with pytest.raises(judge.LLMJudgeError,match="401"):
            judge.require_llm_capabilities()
    finally:
        judge.reset_task_config(token)


def test_model_cache_isolated_by_key_and_endpoint(monkeypatch):
    calls = []
    def client():
        cfg = judge.active_config()
        calls.append((cfg["base_url"], cfg["api_key"]))
        return fake_client([{"id": f"model-{len(calls)}"}])
    monkeypatch.setattr(judge, "_client", client)
    for url, key in [("https://one.invalid/v1", "a"), ("https://one.invalid/v1", "a"),
                     ("https://one.invalid/v1", "b"), ("https://two.invalid/v1", "b")]:
        token = judge.set_thread_config({"provider": "custom", "base_url": url, "api_key": key})
        judge.list_models()
        judge.reset_thread_config(token)
    assert len(calls) == 3


@pytest.mark.parametrize("provider,send_thinking", [("ark", True), ("zhipu", True),
                                                  ("openrouter", False), ("custom", False)])
def test_thinking_flag_only_sent_to_supported_providers(provider, send_thinking):
    seen = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: seen.append(kwargs))))
    token = judge.set_thread_config({"provider": provider, "base_url": "https://test.invalid/v1", "api_key": "test"})
    try:
        judge._chat_once_raw(client, "vision-test", [], base_max_tokens=384)
    finally:
        judge.reset_thread_config(token)
    assert ("thinking" in seen[0].get("extra_body", {})) is send_thinking
    if provider == "openrouter":
        assert seen[0]["extra_body"] == {"reasoning": {"enabled": False}}
    assert seen[0]["max_tokens"] == 384


def test_mandatory_openrouter_reasoning_keeps_supported_effort_and_budget():
    import hashlib
    cfg = {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": "test"}
    cache_key = ("openrouter", cfg["base_url"], hashlib.sha256(b"test").hexdigest())
    judge._MODELS_CACHE[cache_key] = {"data": [{"id": "mandatory-vision", "reasoning_mandatory": True,
                                              "reasoning_efforts": ["high", "medium", "low"]}]}
    seen = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: seen.append(kwargs))))
    token = judge.set_thread_config(cfg)
    try:
        judge._chat_once_raw(client, "mandatory-vision", [], base_max_tokens=3000)
    finally:
        judge.reset_thread_config(token)
    assert seen[0]["extra_body"] == {"reasoning": {"effort": "low"}}
    assert seen[0]["max_tokens"] >= 8192


@pytest.mark.parametrize("model", ["glm-5.3", "glm-5.3-flash", "GLM-5.3-FLASHX"])
def test_mandatory_glm_uses_documented_low_effort_and_answer_headroom(model):
    seen = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs:seen.append(kwargs))))
    token = judge.set_thread_config({"provider":"zhipu", "base_url":"https://open.bigmodel.cn/api/paas/v4", "api_key":"test"})
    try:
        judge._chat_once_raw(client, model, [], base_max_tokens=12000)
    finally:
        judge.reset_thread_config(token)
    assert seen[0]["reasoning_effort"] == "low"
    assert seen[0]["extra_body"] == {"thinking":{"type":"enabled"}}
    assert seen[0]["max_tokens"] == 20192


def test_custom_endpoint_does_not_receive_unverified_thinking_parameters():
    seen = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs:seen.append(kwargs))))
    token = judge.set_thread_config({"provider":"custom", "base_url":"https://token.sensenova.cn/v1", "api_key":"test"})
    try:
        judge._chat_once_raw(client, "sensenova-6.8-flash-lite", [], base_max_tokens=12000)
    finally:
        judge.reset_thread_config(token)
    assert "reasoning_effort" not in seen[0] and "extra_body" not in seen[0]
    assert seen[0]["max_tokens"] == 12000


@pytest.mark.parametrize("supported,expected", [
    (["structured_outputs", "response_format"], "json_schema"),
    (["response_format"], "json_object"), ([], None), ("structured_outputs", None),
])
def test_scoring_output_format_uses_only_declared_capabilities(supported, expected):
    import hashlib
    cfg = {"provider":"custom", "base_url":"https://fixture.invalid/v1", "api_key":"test"}
    key = (cfg["provider"], cfg["base_url"], hashlib.sha256(b"test").hexdigest())
    judge._MODELS_CACHE[key] = {"data":[{"id":"vision", "supported_parameters":supported}]}
    seen = []
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw:seen.append(kw))))
    schema = {"type":"object", "properties":{}, "required":[], "additionalProperties":False}
    token = judge.set_thread_config(cfg)
    try:
        judge._chat_once_raw(client, "vision", [], response_schema=schema)
        judge._chat_once_raw(client, "vision", [])
    finally:
        judge.reset_thread_config(token)
    assert seen[0].get("response_format", {}).get("type") == expected
    if expected == "json_schema":
        assert seen[0]["response_format"]["json_schema"] == {"name":"photo_observation_v42", "strict":True, "schema":schema}
    assert "response_format" not in seen[1]


def test_unknown_model_probes_json_and_caches_explicit_rejection(monkeypatch):
    monkeypatch.setattr(judge,"_MODELS_CACHE",{})
    monkeypatch.setattr(judge,"_STRUCTURED_OUTPUT_REJECTED",set())
    cfg={"provider":"custom","base_url":"https://unknown.invalid/v1","api_key":"test"}
    calls=[]
    class Unsupported(Exception):
        status_code=400
    def create(**kw):
        calls.append(kw)
        if "response_format" in kw:raise Unsupported("unsupported response_format")
        return "plain"
    client=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    token=judge.set_thread_config(cfg)
    try:
        for _ in range(2):assert judge._chat_once_raw(client,"unknown",[],response_schema={"type":"object"})=="plain"
    finally:
        judge.reset_thread_config(token)
    assert [v.get("response_format",{}).get("type") for v in calls]==["json_object",None,None]


def test_unsupported_output_format_falls_back_once_per_format_and_caches():
    import hashlib
    cfg = {"provider":"custom", "base_url":"https://fixture.invalid/v1", "api_key":"test"}
    key = (cfg["provider"], cfg["base_url"], hashlib.sha256(b"test").hexdigest())
    judge._MODELS_CACHE[key] = {"data":[{"id":"vision", "supported_parameters":["structured_outputs", "response_format"]}]}
    calls = []
    class Unsupported(Exception):
        status_code = 400
    def create(**kw):
        calls.append(kw)
        if "response_format" in kw:
            raise Unsupported("unsupported response_format")
        return "valid plain response"
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    token = judge.set_thread_config(cfg)
    try:
        for _ in range(2):
            assert judge._chat_once_raw(client, "vision", [], response_schema={"type":"object"}) == "valid plain response"
        assert [kw.get("response_format", {}).get("type") for kw in calls] == ["json_schema", "json_object", None, None]
        for other, model in [({**cfg,"base_url":"https://other.invalid/v1"}, "vision"),
                             ({**cfg,"api_key":"other"}, "vision"), (cfg, "another-model")]:
            other_key = (other["provider"],other["base_url"],hashlib.sha256(other["api_key"].encode()).hexdigest())
            judge._MODELS_CACHE[other_key] = {"data":[{"id":model,"supported_parameters":["structured_outputs"]}]}
            assert judge._structured_output_format(other, model, {})[1]["type"] == "json_schema"
        judge.reset_clients()
        assert not judge._STRUCTURED_OUTPUT_REJECTED
    finally:
        judge.reset_thread_config(token)


@pytest.mark.parametrize("status,message", [
    (401,"unsupported response_format"), (429,"unsupported response_format"),
    (500,"unsupported response_format"), (400,"invalid json_schema: missing required"),
    (400,"invalid schema for response_format: unknown property"),
    (400,"invalid photo"),
])
def test_output_format_fallback_does_not_hide_other_errors(status, message):
    import hashlib
    cfg = {"provider":"custom", "base_url":"https://fixture.invalid/v1", "api_key":"test"}
    judge._MODELS_CACHE[(cfg["provider"],cfg["base_url"],hashlib.sha256(b"test").hexdigest())] = {
        "data":[{"id":"vision","supported_parameters":["structured_outputs"]}]}
    calls = []
    error = RuntimeError(message)
    error.status_code = status
    def create(**kw):
        calls.append(kw)
        raise error
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    token = judge.set_thread_config(cfg)
    try:
        with pytest.raises(RuntimeError, match=message):
            judge._chat_once_raw(client, "vision", [], response_schema={"type":"object"})
        assert len(calls) == 1 and not judge._STRUCTURED_OUTPUT_REJECTED
    finally:
        judge.reset_thread_config(token)


def test_request_layer_forwards_schema_through_real_transport():
    import hashlib
    cfg = {"provider":"custom", "base_url":"https://fixture.invalid/v1", "api_key":"test"}
    judge._MODELS_CACHE[(cfg["provider"],cfg["base_url"],hashlib.sha256(b"test").hexdigest())] = {
        "data":[{"id":"vision","supported_parameters":["structured_outputs"]}]}
    seen = []
    response = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop")],usage={})
    def create(**kw):
        seen.append(kw)
        return response
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    token = judge.set_thread_config(cfg)
    try:
        schema = {"type":"object", "properties":{}, "required":[], "additionalProperties":False}
        assert judge._chat_once_request(client, "vision", [], response_schema=schema) is response
        assert seen[0]["response_format"]["json_schema"]["schema"] == schema
    finally:
        judge.reset_thread_config(token)


def test_failed_validation_keeps_saved_config_and_redacts_key(monkeypatch):
    config.save_config("ark", model="old-model")
    config.save_key("ark", "old-offline-key")
    before_config, before_keys = config.CONFIG_FILE.read_bytes(), config.KEYS_FILE.read_bytes()
    def fail(**kwargs):
        raise RuntimeError("bad token new-offline-key")
    monkeypatch.setattr(judge, "list_models", fail)
    response = post({"provider": "custom", "base_url": "https://new.invalid/v1", "key": "new-offline-key"})
    assert response.status_code == 400
    assert "new-offline-key" not in response.get_data(as_text=True)
    assert config.CONFIG_FILE.read_bytes() == before_config
    assert config.KEYS_FILE.read_bytes() == before_keys
    assert os.environ["ARK_API_KEY"] == "old-offline-key"
    assert judge.active_config()["provider"] == "ark"


def test_openrouter_public_catalog_does_not_validate_bad_key(monkeypatch):
    def reject(*args, **kwargs):
        raise RuntimeError("401 bad-key-test")
    monkeypatch.setattr(judge, "_client", lambda: SimpleNamespace(get=reject))
    monkeypatch.setattr(judge, "list_models", lambda **kwargs: pytest.fail("必须先验证密钥"))
    response = post({"provider": "openrouter", "key": "bad-key-test"})
    assert response.status_code == 400
    assert "bad-key-test" not in response.get_data(as_text=True)
    assert not config.KEYS_FILE.exists()


def test_save_openrouter_and_reuse_separate_existing_provider_key(monkeypatch):
    config.save_key("zhipu", "saved-zhipu-test")
    monkeypatch.setattr(judge, "_client", lambda: fake_client([]))
    monkeypatch.setattr(judge, "list_models", lambda **kwargs: [{"id": "thinkingmachines/inkling:free"}])
    response = post({"provider": "openrouter", "key": "new-offline-key"})
    assert response.status_code == 200
    assert response.json["model"] == "thinkingmachines/inkling:free"
    assert config.get_key("zhipu") == "saved-zhipu-test"
    assert config.get_key("openrouter") == "new-offline-key"
    status = server.app.test_client().get("/api/llm_config")
    assert status.json["provider"] == "openrouter" and status.json["configured"]
    assert "new-offline-key" not in status.get_data(as_text=True)


@pytest.mark.parametrize("payload", [[], {"provider": []}, {"provider": "no-such-provider"},
                                    {"provider": "custom", "base_url": ""},
                                    {"provider": "custom", "base_url": "https://user:password@example.com/v1"},
                                    {"key": ["bad"]}])
def test_invalid_config_rejected_without_client(monkeypatch, payload):
    monkeypatch.setattr(judge, "_client", lambda: pytest.fail("非法配置不能发请求"))
    assert post(payload).status_code == 400


def test_concurrent_jobs_and_child_workers_keep_original_provider():
    gate = threading.Barrier(2)
    def run(provider):
        token = judge.set_task_config({"provider": provider, "base_url": f"https://{provider}.invalid/v1", "api_key": f"{provider}-test-key"})
        try:
            gate.wait(timeout=5)
            values = list(pipeline._parallel_calls(lambda n: (judge.active_config()["provider"], n), [(1,), (2,)], workers=2))
            return [value[0] for _, value in values], runtime.identity("vision", "scoring")
        finally:
            judge.reset_task_config(token)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(run, "openrouter"), pool.submit(run, "zhipu")
        left, right = a.result(), b.result()
    assert left[0] == ["openrouter", "openrouter"]
    assert right[0] == ["zhipu", "zhipu"]
    assert left[1] != right[1]


def test_task_snapshot_stays_fixed_and_registry_excludes_secret(monkeypatch, tmp_path):
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="test", engine="tycoon", llm_model="old-model")
    first = server._llm_config_for_job(job)
    monkeypatch.setenv("ARK_API_KEY", "replacement-test-key")
    monkeypatch.setenv("ARK_BASE_URL", config.PROVIDERS["openrouter"]["base_url"])
    monkeypatch.setenv("PIC_SELECTER_LLM_PROVIDER", "openrouter")
    assert server._llm_config_for_job(job) == first
    data = server._job_to_registry(job)
    assert data["llm_provider"] == "ark"
    assert "old-offline-key" not in json.dumps(data)
    assert "llm_api_key" not in data


def test_config_write_failure_restores_old_key(monkeypatch):
    config.save_config("ark", model="old-model")
    config.save_key("ark", "old-offline-key")
    old_config, old_keys = config.CONFIG_FILE.read_bytes(), config.KEYS_FILE.read_bytes()
    monkeypatch.setattr(judge, "list_models", lambda **kwargs: [{"id": "new-model"}])
    def fail(*args, **kwargs):
        raise OSError("disk write failed")
    monkeypatch.setattr(config, "save_config", fail)
    response = post({"provider": "ark", "key": "new-offline-key"})
    assert response.status_code == 500
    assert config.CONFIG_FILE.read_bytes() == old_config
    assert config.KEYS_FILE.read_bytes() == old_keys
    assert os.getenv("ARK_API_KEY") == "old-offline-key"


def test_inkling_restriction_is_not_reported_as_invalid_key(monkeypatch):
    class Restricted(Exception):
        status_code = 403
    def request(*args, **kwargs):
        raise Restricted("only available on agentic harnesses")
    monkeypatch.setattr(judge, "_chat_once_raw", request)
    with pytest.raises(judge.ModelAccessError, match="指定的智能体平台"):
        judge._chat_once(None, "thinkingmachines/inkling:free", [], task_type="scoring")


def test_openrouter_image_to_audio_models_are_not_photo_judges(monkeypatch):
    token = judge.set_thread_config({"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1", "api_key": "test"})
    monkeypatch.setattr(judge, "_client", lambda: fake_client([
        {"id": "image-to-audio", "architecture": {"input_modalities": ["image"], "output_modalities": ["audio"]}},
        {"id": "image-to-text", "architecture": {"input_modalities": ["image"], "output_modalities": ["text"]}},
    ]))
    try:
        assert [model["id"] for model in judge.list_models()] == ["image-to-text"]
    finally:
        judge.reset_thread_config(token)


def test_legacy_zhipu_checkpoint_remains_usable_only_on_original_provider(tmp_path):
    old_config = {"engine": "tycoon", "model": "glm-4.6v-flash"}
    completed = {"scores": {"photo": {"total_score": 80}}, "picks": {}}
    server.save_ai_checkpoint(str(tmp_path), old_config, [], completed)
    new_config = {**old_config, "provider": "zhipu", "base_url": config.PROVIDERS["zhipu"]["base_url"]}
    assert server.load_ai_checkpoint(str(tmp_path), new_config, []) == completed
    other_config = {**old_config, "provider": "openrouter", "base_url": config.PROVIDERS["openrouter"]["base_url"]}
    assert server.load_ai_checkpoint(str(tmp_path), other_config, []) is None


def test_legacy_custom_key_stays_on_its_original_endpoint(monkeypatch):
    monkeypatch.setenv("ARK_BASE_URL", "https://original.invalid/v1")
    config.LEGACY_KEY_FILE.write_text("custom-test-key")
    config.apply_environment()
    assert config.get_key("custom", "https://original.invalid/v1") == "custom-test-key"
    assert config.get_key("ark") == ""


def test_saved_session_keeps_provider_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "SESSIONS", {})
    monkeypatch.setattr(server, "INFOS_BY_JOB", {})
    monkeypatch.setattr(server, "SESSION", None)
    session = server.SessionState(folder=str(tmp_path), dry_run=True, engine="tycoon",
                                  llm_model="glm-4.6v-flash", llm_provider="zhipu",
                                  llm_base_url=config.PROVIDERS["zhipu"]["base_url"])
    server.save_state(session)
    restored = server.load_state(str(tmp_path))
    assert restored.llm_provider == "zhipu" and restored.llm_base_url == session.llm_base_url
    job = server.JobState(folder=str(tmp_path), dry_run=True, job_id="restored", llm_provider="openrouter", llm_api_key="other-key")
    server._install_saved_session(job, restored)
    assert job.llm_provider == "zhipu" and job.llm_api_key == ""


def test_arena_suggestion_uses_session_provider(monkeypatch, tmp_path):
    from PIL import Image
    left, right = tmp_path / "left.jpg", tmp_path / "right.jpg"
    Image.new("RGB", (16, 16), "red").save(left)
    Image.new("RGB", (16, 16), "blue").save(right)
    config.save_key("zhipu", "original-provider-key")
    session = server.SessionState(folder=str(tmp_path), dry_run=True, engine="tycoon",
                                  llm_model="glm-4.6v-flash", llm_provider="zhipu",
                                  llm_base_url=config.PROVIDERS["zhipu"]["base_url"])
    monkeypatch.setattr(server, "SESSION", session)
    seen = []
    def compare(*args):
        seen.append(judge.active_config())
        return {"winner": "left", "reason": "test"}
    monkeypatch.setattr(judge, "compare_images_with_fallback", compare)
    response = server.app.test_client().post("/api/llm_suggest", json={"left": str(left), "right": str(right), "model": session.llm_model}, headers={"Origin": "http://localhost"})
    assert response.status_code == 200
    assert seen[0]["provider"] == "zhipu" and seen[0]["api_key"] == "original-provider-key"
    assert judge.active_config()["provider"] == "ark"


def test_single_photo_request_explicitly_identifies_whole_image(monkeypatch):
    from PIL import Image
    values = {dimension: 6 for dimension in judge.SCORE_WEIGHTS}
    payload = {"genre": "其他", "scores": values,
               "dimension_evidence": {dimension: "画面证据充分" for dimension in values},
               "highlights": [], "skeleton_hits": [], "flaws": [], "adjustable": [],
               "reason": "完整画面构图清晰", "decision_reason": "依据画面独立评分", "fixable": []}
    seen = []
    monkeypatch.setattr(judge, "_client", lambda: object())
    def request(client, model, messages, **kwargs):
        seen.append(messages[0]["content"][-1]["text"])
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(payload)))])
    monkeypatch.setattr(judge, "_chat_once", request)
    result = judge.score_image(Image.new("RGB", (32, 32), "red"), "vision-test")
    assert result["score_status"] == "scored" and len(result["scores"]) == 17
    assert "本次只上传了1张完整图片" in seen[0] and "禁止输出 results 数组" in seen[0]
