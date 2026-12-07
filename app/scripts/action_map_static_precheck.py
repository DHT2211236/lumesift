"""action-map 静态预检（非官方，不替代 V4 工具包 tools/audit.py 第 8 项）。
逐行检查：标记 data-ui-act / data-ui-change 能否在给定源码里找到；状态分布；「已验收」行必须有新脚本的点击通过记录。
用法：python3 action_map_static_precheck.py <repo> [verify.json] > 报告.md
"""
import csv, json, re, sys
from collections import Counter
from pathlib import Path

repo = Path(sys.argv[1]); verify = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")) if len(sys.argv) > 2 and Path(sys.argv[2]).exists() else {}
srcs = {p: p.read_text(encoding="utf-8", errors="replace") for p in list((repo / "app/static").glob("*.js")) + [repo / "app/static/index.html"]}
swift = (repo / "app/desktop-shell-src/main.swift").read_text(encoding="utf-8", errors="replace")
rows = list(csv.DictReader(open(repo / "lumesift-parity-kit/action-map.csv", encoding="utf-8-sig")))
def found(marker):
    pats = [f'data-ui-act="{marker}"', f'data-ui-change="{marker}"', f'marker:"{marker}"', f"marker: \"{marker}\"", f'uiAct = "{marker}"',
            f'action("', f"'{marker}'", f'"{marker}"']
    hits = [p.name for p, s in srcs.items() if any(x in s for x in pats[:5]) or re.search(r'["\'`]' + re.escape(marker) + r'["\'`]', s)]
    return hits
missing, bad_accept = [], []
for r in rows:
    m = r["标记(data-ui-act / data-ui-change)"].strip()
    if not m: continue
    h = found(m)
    if not h: missing.append((r["编号"], m, r["真实应用文件"], r["状态"]))
    if r["状态"] == "已验收" and verify.get(r["编号"], {}).get("verdict") != "点击通过":
        bad_accept.append(r["编号"])
print("# action-map 静态预检（非官方）\n")
print("不替代 V4 工具包 `tools/audit.py` 第 8 项；工具包本体不在 part 包内，正式审计需在 B001 解压目录复跑。\n")
print("## 状态分布\n"); [print(f"- {k}：{v}") for k, v in Counter(r["状态"] for r in rows).most_common()]
print(f"\n## 「已验收」但没有新脚本点击通过记录：{len(bad_accept)}\n"); [print(f"- {k}") for k in bad_accept]
print(f"\n## 标记在 part 包现有网页源码里找不到：{len(missing)}\n")
print("多数位于 part 包未包含的 B001 原样文件（真实应用文件列已注明），或是原生窗口（main.swift）；需 B001 文件到位后由正式审计判定。\n")
print("| 编号 | 标记 | 真实应用文件 | 状态 | main.swift 中出现 |\n|---|---|---|---|---|")
for k, m, f, s in missing:
    print(f"| {k} | {m} | {f} | {s} | {'是' if m in swift else '否'} |")
