"""正式包不得带预览专用数据或测试夹具标记（Part 24 CP6）。

范围与 scripts/build_release.py 一致：app.py 与 pic_selecter、static、assets、tools（tools/exiftool 为第三方原样，跳过）。
标记取自预览示例数据（lumesift-preview.html 的示例任务名、文件名、示例原因）与夹具专用路由／环境变量。
"""
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
ROOTS = [APP / "app.py", APP / "pic_selecter", APP / "static", APP / "assets", APP / "tools"]
MARKERS = ["城市夜景", "海边漫步", "冬日集市", "C004.HIF", "构图重复", "文件头损坏，无法解码", "读取时原盘断开，已跳过",
           "__fixture", "PARITY_FIXTURE", "PARITY_ALIGN", "PARITY_R20", "PARITY_P05"]
TEXT = {".py", ".js", ".html", ".css", ".json", ".md", ".txt", ".svg", ".mjs"}


def files():
    for root in ROOTS:
        if root.is_file():
            yield root
            continue
        for path in root.rglob("*"):
            if path.is_file() and path.suffix in TEXT and "exiftool" not in path.parts and "__pycache__" not in path.parts:
                yield path


def test_release_roots_have_no_preview_or_fixture_data():
    hits = []
    for path in files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        hits += [f"{path.relative_to(APP)}: {m}" for m in MARKERS if m in text]
    assert not hits, hits


def test_build_release_does_not_copy_scripts_tests_or_kit():
    source = (APP / "scripts" / "build_release.py").read_text(encoding="utf-8")
    assert 'for name in ("pic_selecter", "static", "assets", "tools"):' in source
    assert '"tests"' in source  # SKIP 集合
