"""Private child entry: do not import application code until the parent owns us."""

import _thread
import hmac
import json
from pathlib import Path
import sys
import threading


def owned_application(original, instance, control_token):
    control_path = f"/__shiguang_windows/{instance}/prepare"

    def owned_app(environ, start_response):
        def respond(status, headers, exc_info=None):
            return start_response(status, [*headers, ("X-Shiguang-Windows-Instance", instance)], exc_info)

        path = environ.get("PATH_INFO", "")
        if path.startswith("/__shiguang_windows/"):
            if path != control_path:
                respond("404 Not Found", [("Content-Type", "application/json")])
                return [b'{"error":"unknown control path"}']
            if (environ.get("REQUEST_METHOD") != "POST"
                    or not hmac.compare_digest(environ.get("HTTP_X_SHIGUANG_WINDOWS_CONTROL", ""), control_token)):
                respond("403 Forbidden", [("Content-Type", "application/json")])
                return [b'{"error":"invalid control request"}']
            environ = dict(environ, PATH_INFO="/api/data_directory/prepare")
        return original(environ, respond)

    return owned_app


def main():
    line = sys.stdin.readline()
    if not line:
        return
    message = json.loads(line)
    instance = message["instance"]
    control_token = message["control_token"]
    for value in (instance, control_token):
        if not isinstance(value, str) or len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
            raise ValueError("Invalid parent handshake")

    def watch_parent():
        sys.stdin.readline()  # A stop line or parent EOF requests a normal server exit.
        _thread.interrupt_main()

    threading.Thread(target=watch_parent, daemon=True).start()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import app

    app.app.wsgi_app = owned_application(app.app.wsgi_app, instance, control_token)
    app.main()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
