"""CP8：完成页缩略图（/api/image）与水印导出开始／查询／取消的任务锁竞争——真实路由场景（在独立进程中运行）。

用法：python watermark_lock_race.py <夹具根目录>；输出 JSON。基于用户本机复现脚本 check-cp7b-watermark-lock.py 扩展。
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import json, os, runpy, sys, time

fixture_root = Path(sys.argv[1]).resolve()
app_dir = Path(__file__).resolve().parents[2]
os.chdir(app_dir)
sys.argv = ["parity_fixture_server.py", "--root", str(fixture_root)]
fixture = runpy.run_path("scripts/parity_fixture_server.py")
fixture["build"]()
fixture["align_tasks"](fixture["NOW"] - 10_800)
server = fixture["server"]
task = {"job_id": "done-align"}
origin = {"Origin": "http://localhost"}
client = server.app.test_client()
assert client.post("/api/activate", json=task, headers=origin).status_code == 200
winners = server._winner_paths(server.SESSIONS["done-align"])
original_image = server.app.view_functions["api_image"]
gate = {"entered": Event(), "release": Event(), "fail": False}


def held_image():
    gate["entered"].set()
    assert gate["release"].wait(15), "thumbnail not released"
    if gate["fail"]:
        raise OSError("合成：缩略图读取失败")
    return original_image()


server.app.view_functions["api_image"] = held_image
pool = ThreadPoolExecutor(max_workers=4)


def load(i=0):
    gate["entered"].clear(); gate["release"].clear()
    future = pool.submit(server.app.test_client().get, "/api/image", query_string={**task, "path": winners[i], "w": 480}, buffered=True)
    assert gate["entered"].wait(10)
    return future


def post(path):
    return server.app.test_client().post(path, query_string=task, json={}, headers=origin)


out = {}
# 1) 加载中查询：不占任务锁
img = load(0)
r = client.get("/api/watermark/status", query_string=task)
out["status_while_loading"] = [r.status_code, r.json]
# 2) 加载中开始：只被图片读取占用时短暂等待；缩略图 0.3 秒后结束
t0 = time.monotonic()
start = pool.submit(post, "/api/watermark/start")
time.sleep(0.3); gate["release"].set()
r = start.result(10)
out["start_while_loading"] = [r.status_code, r.json.get("total"), round(time.monotonic() - t0, 2),
                              Path(r.json.get("out_dir", "/")).resolve().is_relative_to(fixture_root)]
out["thumbnail_after_start"] = [img.result(10).status_code, img.result(10).mimetype]
# 3) 重复开始：仍防重复触发
r = post("/api/watermark/start")
out["duplicate_start"] = [r.status_code, r.json.get("error")]
# 4) 加载中取消：不占任务锁
img = load(1)
r = post("/api/watermark/cancel")
out["cancel_while_loading"] = [r.status_code, r.json]
gate["release"].set(); img.result(10)
for _ in range(200):
    s = client.get("/api/watermark/status", query_string=task).json
    if s.get("status") != "running":
        break
    time.sleep(0.05)
out["final_status"] = s.get("status")
# 5) 缩略图超过等待上限：开始返回忙（含 api_image 持锁者），释放后重试成功
img = load(2)
t0 = time.monotonic()
r = post("/api/watermark/start")
out["start_timeout"] = [r.status_code, r.json.get("code"), [o["endpoint"] for o in r.json.get("busy_operations", [])], round(time.monotonic() - t0, 2)]
gate["release"].set(); img.result(10)
r = post("/api/watermark/start")
out["start_retry_after_load"] = r.status_code
for _ in range(200):
    if client.get("/api/watermark/status", query_string=task).json.get("status") != "running":
        break
    time.sleep(0.05)
# 6) 写操作占锁：开始立即返回忙（不等待）
write_entered, write_release = Event(), Event()
def held_write():  # 只占住写操作的任务锁，不调用原处理函数（避免在本机真的打开访达）
    write_entered.set(); write_release.wait(10); return server.jsonify(ok=True)
server.app.view_functions["api_watermark_open_out_dir"] = held_write
w = pool.submit(post, "/api/watermark/open_out_dir")
assert write_entered.wait(10)
t0 = time.monotonic()
r = post("/api/watermark/start")
out["start_during_write"] = [r.status_code, r.json.get("code"), [o["operation"] for o in r.json.get("busy_operations", [])], round(time.monotonic() - t0, 2)]
write_release.set(); w.result(10)
# 7) 缩略图读取失败后：锁已释放，开始可用
img = load(3)
gate["fail"] = True; gate["release"].set()
out["failed_thumbnail"] = img.result(10).status_code
gate["fail"] = False
r = post("/api/watermark/start")
out["start_after_failed_thumbnail"] = r.status_code
print(json.dumps(out, ensure_ascii=False))
