r"""Bash 3.2（macOS 自带）兼容性静态检查：
1. 单引号、带引号 here-doc 之外，裸变量（$name、$1）后紧跟非 ASCII 字符——Bash 3.2 会把它并入变量名而解析失败；
2. $( … ) 里嵌套 here-doc——Bash 3.2 解析这种写法有已知问题；
3. 行尾续行符 \ 落在注释里——续行失效，下一行（如重定向）变成独立命令。
用法：python3 test_shell_bash32.py [脚本…]（默认检查 handoff/*.sh 与 app/scripts/*.sh）；有问题时退出码 1。"""
import glob, re, sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BARE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9])(?=[^\x00-\x7f])")


def problems(text):
    out, heredoc, depth = [], None, 0
    for n, line in enumerate(text.split("\n"), 1):
        if heredoc:
            if line.strip() == heredoc[0]:
                heredoc = None
            elif not heredoc[1]:  # 不带引号的 here-doc 会展开变量
                out += [(n, f"裸变量 ${m.group(1)} 后紧跟「{line[m.end()]}」") for m in BARE.finditer(line)]
            continue
        sq = dq = False
        k = 0
        segment = []
        while k < len(line):
            ch = line[k]
            if ch == "\\" and not sq:
                segment.append(line[k:k + 2]); k += 2; continue
            if ch == "'" and not dq:
                sq = not sq; segment.append(" "); k += 1; continue
            if ch == '"' and not sq:
                dq = not dq
            elif ch == "#" and not sq and not dq and (k == 0 or line[k - 1] in " \t"):
                break
            if line.startswith("$(", k) and not sq:
                depth += 1
            elif ch == ")" and depth and not sq and not dq:
                depth -= 1
            segment.append(" " if sq else ch)
            k += 1
        visible = "".join(segment)
        if k < len(line) and line.rstrip().endswith("\\") and line[k] == "#":
            out.append((n, "行尾续行符在注释里，续行失效"))
        out += [(n, f"裸变量 ${m.group(1)} 后紧跟「{visible[m.end()]}」") for m in BARE.finditer(visible)]
        m = re.search(r"<<-?\s*(['\"]?)([A-Za-z_]+)\1", visible if not re.search(r"<<-?\s*'", line) else line)
        if m:
            if depth:
                out.append((n, "在 $( … ) 里使用 here-doc"))
            heredoc = (m.group(2), bool(m.group(1)))
    return out


def main(paths):
    files = paths or sorted(glob.glob(str(REPO / "handoff/*.sh")) + glob.glob(str(REPO / "app/scripts/*.sh")))
    bad = 0
    for f in files:
        for n, why in problems(Path(f).read_text(encoding="utf-8")):
            print(f"{Path(f).name}:{n}: {why}"); bad += 1
    print(f"检查 {len(files)} 个脚本，问题 {bad} 处")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
