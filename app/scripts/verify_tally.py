"""汇总 verify.json：打印各判定行数与未通过的行；有不通过／未到达／点击失败／无判据时退出码 1。"""
import json, sys
from collections import Counter

try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception as e:
    print("无结果", e); sys.exit(1)
c = Counter(v["verdict"] for v in d.values())
bad = sorted(k for k, v in d.items() if v["verdict"] in {"不通过", "未到达", "点击失败", "无判据", "阻塞（待补配方）", "建议不适用（待用户同意）"})
print("；".join(f"{k} {n}" for k, n in c.most_common()) + (f"｜未通过：{'、'.join(bad)}" if bad else ""))
sys.exit(1 if bad else 0)
