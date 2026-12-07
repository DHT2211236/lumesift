"""CP19：单 worker 认证失败后的暂停竞态。排队请求在拿到发送槽位时若任务已在暂停（含 hold_new）或用户已改选模型，
不得用旧模型发出；不替用户选模型。确定性构造竞态窗口，不依赖线程调度。"""
import threading

import pytest

from pic_selecter import llm_judge as judge, llm_runtime as runtime


def test_queued_request_not_sent_between_auth_failure_and_pause(monkeypatch):
    sent = []
    monkeypatch.setattr(judge, "_chat_once_raw", lambda client, model, *a, **k: sent.append(model))
    control = runtime.TaskControl("free", on_pause=lambda error: None)
    control.authentication_failed(judge.AuthenticationError("API 返回 401：密钥无效。"))  # A 失败后、pause 前的窗口
    assert control.holding_new() is True
    # 真实竞态中 B 早在 hold_new 之前已通过闸门、正等待发送槽位；此处让这次闸门直接返回，只检验「拿到槽位后、发送前」的复核
    monkeypatch.setattr(control, "gate", lambda: "free")
    runtime.LOCAL.control, runtime.LOCAL.invoke_generation = control, control.generation
    try:
        with pytest.raises(runtime.StaleRequest):
            judge._chat_once_request(None, "free", [])
    finally:
        runtime.LOCAL.control = None; runtime.LOCAL.invoke_generation = None
    assert sent == [], "暂停窗口内不得发出旧模型请求"


def test_request_with_stale_generation_not_sent_after_user_selects_model(monkeypatch):
    sent = []
    monkeypatch.setattr(judge, "_chat_once_raw", lambda client, model, *a, **k: sent.append(model))
    control = runtime.TaskControl("free", on_pause=lambda error: None)
    old_generation = control.generation
    error = judge.AuthenticationError("API 返回 401：密钥无效。")
    control.authentication_failed(error); control.block(error, old_generation)  # A 正式暂停
    control.decide("model", "user-selected")
    monkeypatch.setattr(control, "gate", lambda: "free")  # B 持旧 generation、已过闸门
    runtime.LOCAL.control, runtime.LOCAL.invoke_generation = control, old_generation
    try:
        with pytest.raises(runtime.StaleRequest):
            judge._chat_once_request(None, "free", [])
    finally:
        runtime.LOCAL.control = None; runtime.LOCAL.invoke_generation = None
    assert sent == []


def test_hold_new_blocks_gate_until_explicit_decision():
    control = runtime.TaskControl("free", on_pause=lambda error: None)
    control.authentication_failed(judge.AuthenticationError("API 返回 401：密钥无效。"))
    got = []
    t = threading.Thread(target=lambda: got.append(control.gate())); t.start()
    t.join(0.6)
    assert t.is_alive() and got == [], "hold_new 期间闸门须等待"
    control.block(judge.AuthenticationError("API 返回 401：密钥无效。"), control.generation)  # A 正式暂停：清除 hold_new、设 paused
    t.join(0.4)
    assert t.is_alive() and got == [] and control.paused and control.hold_new is False, "暂停后仍须等待用户决定"
    with pytest.raises(ValueError):
        control.decide("model", "")  # 不替用户选模型
    control.decide("model", "user-selected")
    t.join(3)
    assert got == ["user-selected"] and control.hold_new is False
