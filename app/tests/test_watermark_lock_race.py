"""CP8 回归：完成页缩略图加载期间，水印导出的开始／查询／取消不再因任务锁偶发 409；重复开始保护与写操作互斥保留。

场景脚本 tests/helpers/watermark_lock_race.py 使用真实路由与隔离夹具，在独立进程中运行（夹具需在全新进程里初始化应用）。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

HELPER = Path(__file__).with_name("helpers") / "watermark_lock_race.py"


def test_thumbnail_and_watermark_lock_race(tmp_path):
    env = dict(os.environ)
    proc = subprocess.run([sys.executable, str(HELPER), str(tmp_path / "fixture")], capture_output=True, text=True,
                          timeout=240, env=env)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["status_while_loading"][0] == 200
    assert out["start_while_loading"][:2] == [200, 9] and out["start_while_loading"][3] is True
    assert out["thumbnail_after_start"] == [200, "image/jpeg"]
    assert out["duplicate_start"][0] == 409
    assert out["cancel_while_loading"][0] == 200 and out["final_status"] == "cancelled"
    assert out["start_timeout"][:3] == [409, "TASK_BUSY", ["api_image"]]
    assert out["start_retry_after_load"] == 200
    assert out["start_during_write"][:3] == [409, "TASK_BUSY", ["write"]] and out["start_during_write"][3] < 1
    assert out["start_after_failed_thumbnail"] == 200
