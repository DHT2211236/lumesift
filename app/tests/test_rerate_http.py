"""CP14：R01 一键补评、R19 单张补评、R25 取消补评的确定性真实 HTTP 测试（回环服务＋合成照片）。

真实路由、真实 v42 评分工作流与 openai SDK HTTP 客户端；只在缺少 openai SDK 时跳过（importorskip，非无条件跳过）。
场景脚本 tests/helpers/rerate_http_scenario.py 在独立进程中初始化夹具（夹具需全新进程）。
"""
import json, subprocess, sys
from pathlib import Path

import pytest

pytest.importorskip("openai")
HELPER = Path(__file__).with_name("helpers") / "rerate_http_scenario.py"


def test_r01_r19_r25_over_loopback_http(tmp_path):
    proc = subprocess.run([sys.executable, str(HELPER), str(tmp_path / "fixture")], capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stderr[-4000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    # R01：首次 202；第二次提交在任务进行中触发且返回 duplicate；一次 500 后重试；三张目标评分成功；无超出协议的请求
    assert out["r01_first"]["status"] == 202, out["r01_first"]
    assert out["r01_running_when_duplicate"] in {"pending", "running"}, out
    assert out["r01_duplicate"]["body"].get("duplicate") is True, out["r01_duplicate"]
    assert out["r01_failure_then_success"] is True
    assert out["r01_task"]["status"] == "done", out["r01_task"]
    assert set(out["r01_status"].values()) == {"scored"}, (out["r01_status"], out["r01_log"][-6:])
    assert out["r01_counts"]["excess"] == 0 and out["r01_counts"]["invalid"] == 0, out["r01_counts"]
    # R19：只请求所选照片，且评分成功
    assert out["r19_start"]["status"] == 202 and out["r19_task"]["status"] == "done"
    assert out["r19_only_selected"] is True and set(out["r19_status"].values()) == {"scored"}, out["r19_log"][-4:]
    # R19：夹具已清除检查点旧成功记录（CP18）
    assert out["r19_checkpoint_stage_cleared"] is True   # CP19：检查内层 checkpoint 与 previous 副本
    # R25（CP19，CP21 保留原断言）：3 轮；须在首张 scored 后真实阻挡运行中的后续请求再取消；预先 done／error 不计为取消通过
    assert len(out["r25_rounds"]) == 3
    for r in out["r25_rounds"]:
        assert r["blocked_at_barrier"] is True and r["blocked_requests"] >= 1, r
        assert r["scored_before_cancel"] >= 1, r
        assert r["status_before_cancel"] in {"pending", "running"}, r
        assert r["cancel"]["status"] == 200 and r["cancel"]["body"]["task"]["cancel_requested"] is True, r["cancel"]
        assert r["task"]["status"] == "cancelled", r["task"]
        assert r["kept_completed"] is True and r["new_requests_after_cancel"] == 0, r
        assert r["reload_matches_memory"] is True, r
        # CP21：门闩在确认出分后才关；取消后无「分析中」残留（内存与重新读取），未完成项保留补评资格
        assert r["block_decided_after_score"] is True, r
        assert r["progress_left"] == [] and r["reload_progress_left"] == [], r
        assert r["unfinished_can_supplement"] is True, r
    assert out["reload_matches_memory"] is True, out["reload_status"]
    assert out["reload_all_mismatch"] == [], out["reload_all_mismatch"]
    # CP21-F2：取消后的补评。通用门禁：请求不越出待补集；未被请求的每张都须有生产复用证据
    # （补评前阶段属于无请求分支：result_scored 或 dimensions_complete，且补评后 evaluation_id 沿用该阶段）；零请求本身不算通过。
    def check_supplement(res):
        assert res["eligible_matches_pending"] is True, res
        assert res["start"]["status"] == 202 and res["task"]["status"] == "done", res
        assert set(res["status"].values()) == {"scored"}, res
        assert res["requested_within_pending"] is True and res["requested_unknown_ids"] == [], res
        assert res["unrequested_explained_by_production_reuse"] is True, res["per_photo"]
        assert res["others_unchanged"] is True and res["reload_matches_memory"] is True, res
    # 自然分支（第 3 轮取消的残留）：逐张以生产证据解释，不预设有无请求
    fill = out["r25_resupplement"]
    check_supplement(fill)
    assert fill["kept_evaluations"] is True, fill
    # 回归 A（严检）：夹具明确保留完整 scored 阶段——命中 1、HTTP 0、得分落盘、完成项不重写
    reuse = out["r25_checkpoint_reuse"]
    assert reuse["precondition_reusable"] is True and reuse["checkpoint_eval_matches_prior"] is True, reuse
    assert reuse["reusable"] == reuse["pending"] and len(reuse["pending"]) == 1, reuse
    check_supplement(reuse)
    assert reuse["http_requests"] == 0 and reuse["reusable_not_requested"] is True, reuse
    assert reuse["checkpoint_hits"] == 1 and reuse["production_reuse_count"] == 1, reuse
    assert [v["pre_shape"] for v in reuse["per_photo"].values()] == ["result_scored"], reuse["per_photo"]
    # 回归 B（严检）：明确清除断点——至少一个成功 HTTP，请求照片恰为待补项，不含已完成或无关照片
    fresh = out["r25_fresh_http"]
    assert fresh["precondition_cleared"] is True and fresh["reusable"] == [] and len(fresh["pending"]) == 2, fresh
    check_supplement(fresh)
    assert fresh["http_ok"] >= 1 and fresh["requested_covers_non_reusable"] is True, fresh
    assert fresh["requested"] == sorted(fresh["pending"]) and fresh["production_reuse_count"] == 0, fresh
    assert all(v["pre_shape"] == "none" and v["requested"] for v in fresh["per_photo"].values()), fresh["per_photo"]
    assert fresh["new_evaluations"] is True, fresh
