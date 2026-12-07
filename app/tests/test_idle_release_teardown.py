"""G6：闲置释放（任务停放、/api/memory/idle）不排队等正在推理的任务，也不等旧的本地视觉进程退出。
全量测试中 test_task_switch_contract::test_idle_save_is_not_on_switch_path_and_pins_target 放行后 3 秒超时、独跑通过：
前序测试留下的本地视觉进程在 Mac 上仍在导入模型时，G5 的 reset_runtime_state() 同步 close（join 5 秒 + 3 秒），
或另一线程推理时持有 _MPS_SERIAL，都会拖住闲置释放。这里用慢关闭替身与真实锁验证，不依赖 torch。"""
import threading
import time

import app as server
from pic_selecter import vision


class SlowWorker:
    def __init__(self, seconds):
        self.seconds, self.closed = seconds, threading.Event()

    def close(self):
        time.sleep(self.seconds)
        self.closed.set()


def _quiet(monkeypatch):
    monkeypatch.setattr(server, "SESSIONS", {})
    monkeypatch.setattr(server, "_cache_busy_reason", lambda: "")
    monkeypatch.setattr(vision, "_MODEL_USERS", 0)


def test_leftover_worker_is_closed_in_background(monkeypatch):
    _quiet(monkeypatch)
    worker = SlowWorker(4)
    monkeypatch.setattr(vision, "_WORKER", worker)
    began = time.monotonic()
    server._release_idle_memory()
    assert time.monotonic() - began < 1, server.IDLE_RELEASE_TIMINGS
    assert vision._WORKER is None and server.IDLE_RELEASE_TIMINGS["models_released"] is True
    assert worker.closed.wait(8)  # 旧进程仍会被关闭，只是不由调用方等


def test_inference_in_progress_is_not_waited_for(monkeypatch):
    _quiet(monkeypatch)
    worker = SlowWorker(0)
    monkeypatch.setattr(vision, "_WORKER", worker)
    holding, done = threading.Event(), threading.Event()

    def infer():
        with vision._MPS_SERIAL:  # 另一个任务正在推理
            holding.set()
            done.wait(10)
    thread = threading.Thread(target=infer, daemon=True)
    thread.start()
    assert holding.wait(3)
    try:
        began = time.monotonic()
        server._release_idle_memory()
        assert time.monotonic() - began < 1, server.IDLE_RELEASE_TIMINGS
        assert server.IDLE_RELEASE_TIMINGS["models_released"] is False and vision._WORKER is worker  # 跳过，不拆
    finally:
        done.set()
        thread.join(5)


def test_model_session_end_still_closes_synchronously(monkeypatch):
    monkeypatch.setattr(vision, "_MODEL_USERS", 0)
    worker = SlowWorker(0.3)
    monkeypatch.setattr(vision, "_WORKER", worker)
    assert vision.reset_runtime_state() is True
    assert worker.closed.is_set() and vision._WORKER is None  # 默认 wait=True：行为不变
