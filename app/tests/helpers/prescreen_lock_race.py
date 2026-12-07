"""CP10：初筛页缩略图（/api/image）加载期间确认初筛（/api/confirm_prescreen）——真实路由与隔离夹具（独立进程运行）。
用法：python prescreen_lock_race.py <夹具根目录>；输出 JSON。复现用户双引擎「确认」409 TASK_BUSY，并验证修复后的生命周期与互斥。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
import json, os, runpy, sys, time

fixture_root = Path(sys.argv[1]).resolve()
os.chdir(Path(__file__).resolve().parents[2])
sys.argv = ["parity_fixture_server.py", "--root", str(fixture_root)]
fx = runpy.run_path("scripts/parity_fixture_server.py")
fx["build"](); fx["extras"](fx["NOW"] - 3600 * 4)
server = fx["server"]
origin = {"Origin": "http://localhost"}
task = {"job_id": "acc-prescreen"}
client = server.app.test_client()
assert client.post("/api/activate", json=task, headers=origin).status_code == 200
# CP11：夹具初始化不得在当前线程留下绑定；同线程状态查询必须 200（此前 500：'str' object has no attribute 'folder'）
status_before = client.get("/api/status", query_string=task).status_code
photos = list(server.SESSIONS["acc-prescreen"].prescreen_rejected)
original_image = server.app.view_functions["api_image"]
gates, order, order_lock = {}, [], Lock()


def held_image():
    path = server.request.args.get("path")
    gate = gates.get(path)
    if gate:
        gate["entered"].set(); assert gate["release"].wait(15)
    with order_lock:
        order.append(("image", Path(path).name))
    return original_image()


server.app.view_functions["api_image"] = held_image
original_confirm = server.app.view_functions["api_confirm_prescreen"]
confirm_calls = []


def counted_confirm():
    confirm_calls.append(time.monotonic())
    with order_lock:
        order.append(("confirm", ""))
    return original_confirm()


server.app.view_functions["api_confirm_prescreen"] = counted_confirm
pool = ThreadPoolExecutor(max_workers=8)


def image(i, hold=False):
    path = photos[i]
    if hold:
        gates[path] = {"entered": Event(), "release": Event()}
    f = pool.submit(server.app.test_client().get, "/api/image", query_string={**task, "path": path, "w": 420}, buffered=True)
    if hold:
        assert gates[path]["entered"].wait(10)
    return f


out = {}
# 1) 多张缩略图同时加载：彼此不再 409
held = image(0, hold=True)
others = [image(i) for i in (1, 2, 3)]
time.sleep(0.2); gates[photos[0]]["release"].set()
out["concurrent_thumbnails"] = sorted({held.result(10).status_code, *[f.result(10).status_code for f in others]})
# 2) 缩略图持锁时点「确认」：等待后只提交一次并成功；等待期间新到的缩略图让写请求先取锁
held = image(4, hold=True)
t0 = time.monotonic()
confirm = pool.submit(server.app.test_client().post, "/api/confirm_prescreen", headers={**origin, "X-Task-ID": "acc-prescreen"})
time.sleep(0.15)
late = image(5)  # 写请求等待期间到达的缩略图
time.sleep(0.15); gates[photos[4]]["release"].set()
r = confirm.result(15)
out["confirm_while_loading"] = [r.status_code, r.json.get("code") if r.is_json else None, round(time.monotonic() - t0, 2), len(confirm_calls)]
late_response = late.result(10)
names = [n for kind, n in order]
# 写请求等待期间到达的缩略图：先让写请求取锁（确认在它之前执行）；确认写入期间按互斥返回 409，由前端加载器自动重试
out["writer_first"] = ("confirm", "") in order and (("image", Path(photos[5]).name) not in order
                      or order.index(("confirm", "")) < order.index(("image", Path(photos[5]).name)))
out["late_image_status"] = late_response.status_code
statuses = []
for _ in range(10):
    resp = client.get("/api/status", query_string=task)
    statuses.append([resp.status_code, bool(resp.is_json and resp.json.get("prescreen_reviewed"))])
    time.sleep(0.05)
out["status_before_confirm"] = status_before
out["statuses_after_confirm"] = statuses
out["prescreen_reviewed"] = bool(server.SESSIONS["acc-prescreen"].prescreen_reviewed)
# 3) 真正的写冲突仍受保护：写操作持锁时，另一写请求立即 409
w_entered, w_release = Event(), Event()
def held_write():
    w_entered.set(); w_release.wait(10); return server.jsonify(ok=True)
server.app.view_functions["api_watermark_open_out_dir"] = held_write
w = pool.submit(server.app.test_client().post, "/api/watermark/open_out_dir", query_string=task, headers=origin)
assert w_entered.wait(10)
t0 = time.monotonic()
r = server.app.test_client().post("/api/restore_rejected", query_string=task, json={"paths": []}, headers=origin)
out["write_during_write"] = [r.status_code, r.json.get("code"), [o["operation"] for o in r.json.get("busy_operations", [])], round(time.monotonic() - t0, 2)]
img = image(6)
out["image_during_write"] = img.result(10).status_code
w_release.set(); w.result(10)
print(json.dumps(out, ensure_ascii=False))
