"""用严格规则离线重判 action_map_accept.py 留下的原始观测（evidence/第7–9轮/accept.json）。
旧记录没有存点击前的弹窗，所以本脚本只能降级、不能升级：判据对上的也只记「待复跑」，不记点击通过。
用法：python3 rescore_strict.py <repo> <输出 json>
"""
import csv, json, re, sys
from pathlib import Path

def tidy(t): return re.sub(r"\s+", " ", (t or "").replace("×", "")).strip()

def phrases(summary):
    out = [(k.rstrip("："), v) for k, v in re.findall(r"(弹出|底部提示条|跳到|新出现：)「([^」]{2,60})", summary)]
    m = re.search(r"变为选中：「([^」]+)」", summary)
    if m: out.append(("变为选中", m.group(1)))
    return out

VIEWS = {"选片": {"ai-review"}, "任务": {"tasks"}, "首页": {"landing"}, "擂台": {"arena"}, "处理中": {"processing"},
         "完成": {"done"}, "统计": {"stats"}, "分组预览": {"groups", "prescreen"}, "初筛": {"prescreen"}}

def rescore(row, rec):
    c = rec.get("click", "")
    if rec.get("presence") == "未到达" or c.startswith("未点击") and "外部链接" not in c:
        return "未到达／未点击", []
    if "外部链接" in c: return "仅存在性（外链未点）", []
    if c.startswith("可输入"): return "仅输入（未提交）", []
    if c.startswith("禁用"): return "禁用（未点击）", []
    if c.startswith("点击失败"): return "点击失败", []
    obs = rec.get("observed") or {}
    dialogs = [tidy(d) for d in obs.get("dialogs", [])]
    toasts = [tidy(t) for t in obs.get("toasts", [])]
    ph = phrases(row["预览点击结果（摘要）"])
    if not ph:
        return "待人工判读（无可比判据）", []
    res = []
    for k, v in ph:
        v = tidy(v)
        if k == "弹出":
            if v in dialogs: res.append((k, v, "待复跑", "标题完全一致，但旧记录无法证明是本次新弹出"))
            elif dialogs: res.append((k, v, "不符", f"实际弹窗为「{'、'.join(sorted(set(dialogs)))}」"))
            else: res.append((k, v, "不符", "点击后没有弹窗" + (f"；提示条「{toasts[0]}」" if toasts else "")))
        elif k == "底部提示条":
            if v in toasts: res.append((k, v, "对上", "提示条文字完全一致"))
            elif toasts: res.append((k, v, "不符", f"实际提示条「{toasts[0]}」"))
            else: res.append((k, v, "不符", "没有提示条"))
        elif k == "跳到":
            ok = (obs.get("view") in {"prefs", "providers", "storage", "about"}) if v.startswith("设置") else obs.get("view") in VIEWS.get(v, {v})
            res.append((k, v, "对上" if ok else "不符", f"视图 {obs.get('view')}"))
        elif k == "变为选中":
            ok = any(m.startswith("变为选中") for m in rec.get("matched", []))
            res.append((k, v, "对上" if ok else "未判", "aria-pressed" if ok else "未取到选中状态"))
        else:  # 新出现：只在整页正文里找到，证据弱
            res.append((k, v, "待复跑", "旧规则只在整页正文里找到，不能证明由本次点击产生"))
    states = {x[2] for x in res}
    if "不符" in states: verdict = "撤回（与期望不符）"
    elif "待复跑" in states or "未判" in states: verdict = "待复跑（旧证据不足以判通过）"
    else: verdict = "严格对上（仍以新脚本复跑为准）"
    return verdict, res

def main(repo, out):
    repo = Path(repo)
    rows = {r["编号"]: r for r in csv.DictReader(open(repo / "lumesift-parity-kit/action-map.csv", encoding="utf-8-sig"))}
    merged = {}
    for rnd in ["第7轮-隔离验收", "第8轮-隔离验收", "第9轮-实点"]:
        data = json.loads((repo / "evidence" / rnd / "accept.json").read_text(encoding="utf-8"))
        for k, rec in data.items():
            merged[k] = (rnd, rec)  # 后一轮覆盖前一轮
    result = {}
    for k, (rnd, rec) in sorted(merged.items()):
        v, det = rescore(rows[k], rec)
        result[k] = {"round": rnd, "old": rec.get("click"), "strict": v,
                     "details": [{"kind": a, "expected": b, "state": c, "why": d} for a, b, c, d in det],
                     "after_shot": f"evidence/{rnd}/{rec['after_shot']}" if rec.get("after_shot") else None}
    Path(out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result

if __name__ == "__main__":
    res = main(sys.argv[1], sys.argv[2])
    from collections import Counter
    print(Counter(v["strict"] for v in res.values()))
