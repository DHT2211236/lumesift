"""把诊断信息与用户提示分开，不改变内部错误分类和重试条件。"""
import re


def redact(text):
    text = str(text)
    text = re.sub(r"(?i)\bBearer\s+[^\s\"']+", "Bearer [已隐藏]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "[密钥已隐藏]", text)
    text = re.sub(r"(?i)(api[_ -]?key[\"']?\s*[:=]\s*[\"']?)[^\s,\"'}]+", r"\1[已隐藏]", text)
    text = re.sub(r"(?:/Users/|/home/)[^\s\"'<>，；]+", "[本机路径]", text)
    text = re.sub(r"(?i)[A-Z]:\\Users\\[^\s\"'<>，；]+", "[本机路径]", text)
    text = re.sub(r"https?://[^\s\"'<>，；]+", "[接口地址]", text)
    return text[:600]


def user_message(value):
    if not isinstance(value, str) or not value:
        return value
    lower = value.lower()
    if any(s in lower for s in ("未找到 json", "jsondecodeerror", "expecting value", "invalid json", "json 输出不符合", "json输出不符合")):
        return "模型返回格式不符合要求，请重试或切换模型。"
    if any(s in lower for s in ("insufficient_quota", "insufficient balance", "insufficient credit", "payment_required", "欠费", "余额不足", "余额耗尽", "http 402", "error code: 402")):
        return "接口余额或额度不足，请检查账户后继续。"
    if any(s in lower for s in ("invalid_api_key", "incorrect api key", "authentication", "unauthorized", "error code: 401")):
        return "API Key 无效或已失效，请检查接口配置。"
    if any(s in lower for s in ("rate limit", "too many requests", "error code: 429")):
        return "接口请求较多，正在等待后重试。"
    if any(s in lower for s in ("timed out", "timeout", "connection error", "connection refused", "connection reset")):
        return "接口暂时无法连接，请检查网络或稍后重试。"
    if any(s in lower for s in ("traceback", "error code:", "<!doctype", "<html", "httpstatuserror")) or "{" in value or "[Errno " in value:
        return "操作暂未成功，请检查设置后重试。"
    return redact(value)


def sanitize_errors(value):
    if isinstance(value, dict):
        return {key: (user_message(item) if key in {"error", "api_error", "thumb_error", "pause_reason", "last_error", "error_message"} and isinstance(item, str)
                      else [user_message(s) if isinstance(s, str) else sanitize_errors(s) for s in item] if key == "errors" and isinstance(item, list)
                      else sanitize_errors(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_errors(item) for item in value]
    return value
