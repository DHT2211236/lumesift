"""夹具 simulate_worker_exit 的逻辑测试（替身 server，不需要真实后端）。
只对「已请求停止且 worker_active」的任务照真实收尾退出；其余任务不动。"""
import ast, threading, time
from pathlib import Path
from types import SimpleNamespace

SRC = Path(__file__).resolve().parents[1] / "scripts" / "parity_fixture_server.py"


def load(server):
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "simulate_worker_exit")
    ns = {"server": server, "time": time}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(SRC), "exec"), ns)
    return ns["simulate_worker_exit"]


def job(**kw):
    base = dict(worker_active=True, cancel_requested=False, part_hold=False, status="grouping", label="", finished_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_only_cancelled_workers_exit_like_real_worker():
    lock = threading.RLock()
    saved, repaired = [], []
    jobs = {"stop": job(cancel_requested=True, status="cancelled"), "hold": job(cancel_requested=True, part_hold=True),
            "run": job(), "idle": job(worker_active=False, cancel_requested=True, status="done")}
    server = SimpleNamespace(JOBS=jobs, _state_lock=lambda: lock,
                             _repair_terminal_job=lambda j: repaired.append(j), save_jobs_registry=lambda force: saved.append(force))
    load(server)(delay=0.2)
    time.sleep(0.05)
    assert jobs["stop"].worker_active, "收尾前应有延迟，像真实线程那样"
    time.sleep(0.6)
    assert (jobs["stop"].worker_active, jobs["stop"].status, jobs["stop"].label) == (False, "cancelled", "已取消")
    assert (jobs["hold"].worker_active, jobs["hold"].status, jobs["hold"].label) == (False, "part-paused", "已暂停")
    assert jobs["stop"].finished_at and jobs["hold"].finished_at
    assert jobs["run"].worker_active and jobs["run"].status == "grouping", "没请求停止的不动"
    assert jobs["idle"].status == "done", "已退出的不动"
    assert len(repaired) == 2 and saved and all(saved)


if __name__ == "__main__":
    test_only_cancelled_workers_exit_like_real_worker(); print("ok")
