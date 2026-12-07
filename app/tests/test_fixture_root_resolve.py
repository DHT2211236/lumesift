"""CP12 回归：验收夹具 --root 含 '..' 时也能完成初始化（对齐任务的真实归档复制不报归属不匹配）。
正式路径的归属检查（pic_selecter/archive_paths.validate）不变；本测试只覆盖夹具入口的规范化。"""
import json, subprocess, sys
from pathlib import Path

APP = Path(__file__).resolve().parents[1]
SCRIPT = r'''
import json, os, runpy, sys
os.chdir(sys.argv[1])
sys.argv = ["parity_fixture_server.py", "--root", sys.argv[2]]
fx = runpy.run_path("scripts/parity_fixture_server.py")
fx["build"](); made = fx["align_tasks"](fx["NOW"] - 10_800)
job = fx["server"].JOBS["done-align"]
print(json.dumps({"fix": str(fx["FIX"]), "made": made, "archive_root": job.archive_root,
                  "applied": sum(g.applied for g in fx["server"].SESSIONS["done-align"].groups)}))
'''


def test_fixture_root_with_dotdot_is_resolved(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    raw = str(tmp_path / "a" / "b" / ".." / ".." / "fx")
    proc = subprocess.run([sys.executable, "-c", SCRIPT, str(APP), raw], capture_output=True, text=True, timeout=240)
    assert proc.returncode == 0, proc.stderr[-3000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["fix"] == str((tmp_path / "fx").resolve()) and ".." not in out["fix"]
    assert "done-align" in out["made"] and out["applied"] == 9
    assert Path(out["archive_root"]).is_relative_to(Path(out["fix"]))
