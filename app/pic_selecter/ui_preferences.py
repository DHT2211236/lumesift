"""独立保存界面设置，缓存与任务清理均不涉及此文件。"""
import json
import threading
import math
from flask import jsonify, request

ONBOARDING_PHASES = {
    "quick-start", "landing", "api", "processing", "prescreen", "preview", "ai-review", "arena", "done",
    "archive-error",
}


def install(app, data_root, atomic_write):
    lock = threading.Lock()

    @app.route("/api/preferences/onboarding", methods=["GET", "POST"])
    def onboarding():
        path = data_root() / "config" / "ui_preferences.json"
        with lock:
            try:
                current = json.loads(path.read_text()) if path.exists() else {}
                saved = current.get("onboarding", {"seen": [], "dismissed": False})
                if request.method == "GET":
                    return jsonify(saved)
                data = request.get_json(silent=True)
                if (not isinstance(data, dict) or set(data) != {"seen", "dismissed"}
                        or not isinstance(data["seen"], list) or len(data["seen"]) > len(ONBOARDING_PHASES)
                        or any(not isinstance(phase, str) or phase not in ONBOARDING_PHASES for phase in data["seen"])
                        or type(data["dismissed"]) is not bool):
                    return jsonify(error="教程设置格式无效"), 400
                # 多窗口和延迟请求只追加已读阶段，不能让教程重新弹出。
                current["onboarding"] = {
                    "seen": sorted(set(saved.get("seen", [])) | set(data["seen"])),
                    "dismissed": bool(saved.get("dismissed")) or data["dismissed"],
                }
                atomic_write(path, current)
                return jsonify(current["onboarding"])
            except (OSError, ValueError) as exc:
                return jsonify(error="教程设置保存或读取失败：" + str(exc)), 500

    @app.route("/api/preferences", methods=["GET", "POST"])
    def preferences():
        path = data_root() / "config" / "ui_preferences.json"
        with lock:
            try:
                if request.method == "GET":
                    return jsonify(json.loads(path.read_text()) if path.exists() else {})
                data = request.get_json(silent=True)
                if (not isinstance(data, dict) or set(data) - {"controls", "modes", "details", "filter", "updated_at"}
                        or any(not isinstance(data.get(k, {}), dict) for k in ("controls", "modes", "details"))
                        or type(data.get("updated_at", 0)) not in (int, float)
                        or not math.isfinite(data.get("updated_at", 0))
                        or len(json.dumps(data)) > 131072):
                    return jsonify(error="界面设置格式无效"), 400
                current = json.loads(path.read_text()) if path.exists() else {}
                if current.get("updated_at", 0) > data.get("updated_at", 0):
                    return jsonify(ok=True, ignored_stale=True)
                if "onboarding" in current:
                    data["onboarding"] = current["onboarding"]
                atomic_write(path, data)
                return jsonify(ok=True)
            except (OSError, ValueError) as exc:
                return jsonify(error="设置保存或读取失败：" + str(exc)), 500
