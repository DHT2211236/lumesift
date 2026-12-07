"""CP10 回归：初筛页缩略图加载期间点「确认」不再 409 TASK_BUSY（Chromium／WebKit 用户复现）；
缩略图彼此不再 409；写者优先；真正的写冲突仍立即返回忙。场景脚本在独立进程中用真实路由与隔离夹具运行。"""
import json, subprocess, sys
from pathlib import Path

HELPER = Path(__file__).with_name("helpers") / "prescreen_lock_race.py"


def test_prescreen_confirm_and_thumbnail_lock_race(tmp_path):
    proc = subprocess.run([sys.executable, str(HELPER), str(tmp_path / "fixture")], capture_output=True, text=True, timeout=240)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["concurrent_thumbnails"] == [200]
    status, code, elapsed, submissions = out["confirm_while_loading"]
    assert status == 200 and submissions == 1, out
    assert out["writer_first"] is True
    assert out["write_during_write"][:3] == [409, "TASK_BUSY", ["write"]] and out["write_during_write"][3] < 1
    assert out["image_during_write"] == 409
    # CP11：夹具线程绑定修正后，确认前与确认后的同线程状态查询全部 200，且确认已生效
    assert out["status_before_confirm"] == 200
    assert out["statuses_after_confirm"] == [[200, True]] * 10
    assert out["prescreen_reviewed"] is True
