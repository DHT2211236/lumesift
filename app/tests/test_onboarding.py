"""教程状态只使用临时配置目录，不导入应用或访问照片。"""
import json

import pytest
from flask import Flask

from pic_selecter import ui_preferences


@pytest.fixture
def client(tmp_path):
    tiny = Flask("onboarding-test")

    def write(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    ui_preferences.install(tiny, lambda: tmp_path, write)
    return tiny.test_client()


def test_onboarding_survives_preferences_save_and_fresh_client(client):
    assert client.get("/api/preferences/onboarding").json == {"seen": [], "dismissed": False}
    settings = {"controls": {"star-mapping": "345"}, "updated_at": 100}
    assert client.post("/api/preferences", json=settings).status_code == 200
    saved = {"seen": ["landing"], "dismissed": False}
    assert client.post("/api/preferences/onboarding", json=saved).json == saved
    assert client.get("/api/preferences").json["controls"] == settings["controls"]
    # 普通设置保存和旧浏览器的退出快照不能覆盖独立教程状态。
    assert client.post("/api/preferences", json={"updated_at": 200}).status_code == 200
    assert client.post("/api/preferences", json=settings).json["ignored_stale"]
    reopened = client.application.test_client()
    assert reopened.get("/api/preferences/onboarding").json == saved


def test_onboarding_multi_window_requests_only_append_seen_and_dismissal(client):
    endpoint = "/api/preferences/onboarding"
    client.post(endpoint, json={"seen": ["landing"], "dismissed": False})
    client.post(endpoint, json={"seen": ["arena"], "dismissed": True})
    result = client.post(endpoint, json={"seen": ["processing"], "dismissed": False})
    assert result.json == {"seen": ["arena", "landing", "processing"], "dismissed": True}
    assert "updated_at" not in client.get("/api/preferences").json


@pytest.mark.parametrize("invalid", [
    None, [], {}, {"seen": [], "dismissed": 1}, {"seen": "landing", "dismissed": False},
    {"seen": ["unknown"], "dismissed": False}, {"seen": [[]], "dismissed": False},
    {"seen": ["landing"] * 11, "dismissed": False},
    {"seen": [], "dismissed": False, "controls": {"unrelated": True}},
])
def test_onboarding_rejects_invalid_payload_without_writing(client, invalid):
    result = client.post("/api/preferences/onboarding", json=invalid)
    assert result.status_code == 400
    assert client.get("/api/preferences").json == {}


def test_onboarding_write_failure_is_reported(tmp_path):
    tiny = Flask("onboarding-write-error")

    def fail(*args):
        raise OSError("disk full")

    ui_preferences.install(tiny, lambda: tmp_path, fail)
    result = tiny.test_client().post("/api/preferences/onboarding", json={"seen": [], "dismissed": True})
    assert result.status_code == 500
    assert "disk full" in result.json["error"]


def test_new_api_chapter_merges_with_old_read_and_dismissal_state(client):
    endpoint = "/api/preferences/onboarding"
    client.post(endpoint, json={"seen": ["landing", "arena"], "dismissed": True})
    result = client.post(endpoint, json={"seen": ["api"], "dismissed": False})
    assert result.status_code == 200
    assert result.json == {"seen": ["api", "arena", "landing"], "dismissed": True}
    assert client.application.test_client().get(endpoint).json == result.json


def test_quick_start_and_recovery_chapters_merge_with_existing_preferences(client):
    endpoint = "/api/preferences/onboarding"
    original = {"seen": ["landing", "arena"], "dismissed": False}
    client.post(endpoint, json=original)
    client.post(endpoint, json={"seen": [], "dismissed": True})
    client.post(endpoint, json={"seen": ["quick-start"], "dismissed": False})
    result = client.post(endpoint, json={"seen": ["archive-error"], "dismissed": False})
    assert result.json == {"seen": ["archive-error", "arena", "landing", "quick-start"], "dismissed": True}
    assert client.application.test_client().get(endpoint).json == result.json
