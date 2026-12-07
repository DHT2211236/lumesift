"""Windows development shell for the existing Flask/static application."""

import argparse
import ctypes
import importlib.metadata
import os
from pathlib import Path
import platform
import re
import struct
import sys
import time
import webbrowser

from service import Backend, ShellError

ROOT = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
PYWEBVIEW_VERSION = "6.2.1"
WEBVIEW2_URL = "https://developer.microsoft.com/en-us/microsoft-edge/webview2/"


def has_webview2(registry=None):
    if registry is None:
        import winreg as registry
    key = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for hive, view in ((registry.HKEY_LOCAL_MACHINE, registry.KEY_WOW64_32KEY),
                       (registry.HKEY_CURRENT_USER, registry.KEY_WOW64_64KEY),
                       (registry.HKEY_CURRENT_USER, registry.KEY_WOW64_32KEY)):
        try:
            with registry.OpenKey(hive, key, 0, registry.KEY_READ | view) as handle:
                version, _ = registry.QueryValueEx(handle, "pv")
            if isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", version) and any(int(p) for p in version.split(".")):
                return True
        except OSError:
            continue
    return False


def load_webview():
    try:
        version = importlib.metadata.version("pywebview")
    except importlib.metadata.PackageNotFoundError as error:
        raise ShellError(f"缺少 pywebview。请在独立 Windows 开发环境中准备 pywebview=={PYWEBVIEW_VERSION} 及项目运行依赖。") from error
    if version != PYWEBVIEW_VERSION:
        raise ShellError(f"本阶段仅核对过 pywebview=={PYWEBVIEW_VERSION} 的接口，当前为 {version}。请使用匹配的隔离环境。")
    if not has_webview2():
        raise ShellError(f"未检测到 Microsoft Edge WebView2 Evergreen Runtime。请手动安装 x64 运行时后重试：{WEBVIEW2_URL}\n"
                         "若只需开发调试，可显式加 --browser 使用系统浏览器；关闭浏览器标签不会停止服务，需在启动控制台按 Ctrl+C。")
    try:
        import webview
    except Exception as error:
        raise ShellError("pywebview 加载失败，请检查 pythonnet 与 .NET Framework 4.6.2+（建议 4.8）的开发环境。") from error
    return webview


def notify(message):
    print(message, file=sys.stderr)
    ctypes.windll.user32.MessageBoxW(None, message, "拾光 · Windows 开发版", 0x10)


def run_window(webview, backend):
    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.settings["ALLOW_FILE_URLS"] = False
    window = webview.create_window("拾光 · 决定性的那一张", backend.url,
                                   width=1320, height=880, min_size=(900, 620),
                                   background_color="#fff8ed", text_select=True)
    rejected = []

    def initialized(renderer):
        if renderer != "edgechromium":
            rejected.append(renderer)
            return False  # pywebview may otherwise silently choose MSHTML.

    def closing():
        try:
            backend.prepare_close()
        except Exception:
            notify("暂时无法安全退出：后端尚未确认断点保存，窗口与服务继续保留。部分任务可能已暂停，请等待收尾后从任务列表“继续任务”，或处理保存问题后重试关闭。写星、导出、分组和补评需先完成或停止。")
            return False

    window.events.initialized += initialized
    window.events.closing += closing
    try:
        webview.start(gui="edgechromium", private_mode=False,
                      storage_path=str(backend.data_dir / "webview2"), debug=False)
    except Exception as error:
        raise ShellError(f"Windows 窗口启动失败，请检查 WebView2 x64、pythonnet 与 .NET Framework 4.8。\n{WEBVIEW2_URL}\n"
                         "可显式加 --browser 启动开发浏览器模式。") from error
    if rejected:
        raise ShellError("pywebview 未提供 WebView2 Chromium，已拒绝降级到旧版 IE 引擎。")


def run_browser(backend):
    if not webbrowser.open(backend.url):
        raise ShellError(f"无法打开系统浏览器。请检查默认浏览器配置；服务地址为 {backend.url}。")
    print(f"开发浏览器模式：{backend.url}\n请保留此控制台；按 Ctrl+C 保存断点并停止服务。", flush=True)
    while True:
        try:
            if backend.process.poll() is not None:
                raise ShellError("后端意外退出，请检查隔离数据目录中的 windows-backend.log。")
            time.sleep(.25)
        except KeyboardInterrupt:
            try:
                backend.prepare_close()
                return
            except Exception:
                print("尚未确认断点保存，服务继续运行。请完成或停止任务后再次按 Ctrl+C。", file=sys.stderr)


def main(argv=None, *, packaged=False):
    parser = argparse.ArgumentParser(description="拾光 Windows" if packaged else "拾光 Windows 开发薄壳")
    data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Shiguang Validation" if packaged else None
    parser.add_argument("--data-dir", type=Path, required=not packaged, default=data,
                        help="数据目录（测试请使用独立空目录）")
    parser.add_argument("--port", type=int, default=5073)
    if not packaged:
        parser.add_argument("--browser", action="store_true", help="显式使用浏览器开发模式，无需 pywebview/WebView2")
    args = parser.parse_args(argv)
    browser = not packaged and args.browser
    backend = None
    try:
        if sys.platform != "win32" or struct.calcsize("P") != 8 or platform.machine().lower() not in {"amd64", "x86_64"}:
            raise ShellError("此入口仅面向 Windows x64；优先验收 Windows 11，Windows 10 22H2 需单独验证。")
        if sys.version_info < (3, 11):
            raise ShellError("请使用 Windows x64 Python 3.11 或更高版本的独立开发环境。")
        webview = None if browser else load_webview()
        backend = Backend(ROOT, args.data_dir, args.port)
        backend.start()
        if browser:
            run_browser(backend)
        else:
            run_window(webview, backend)
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        message = str(error) if isinstance(error, ShellError) else f"启动失败（{type(error).__name__}）。请检查 Windows 开发环境与隔离数据目录权限。"
        if sys.platform == "win32":
            notify(message)
        else:
            print(message, file=sys.stderr)
        return 1
    finally:
        if backend is not None:
            backend.stop()


if __name__ == "__main__":
    raise SystemExit(main())
