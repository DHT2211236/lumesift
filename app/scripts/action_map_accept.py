"""【第 9 轮起停用判定】本脚本的比对会匹配到错误弹窗（见 handoff/reports/acceptance-r9.md 第二节），
结果只作历史记录；判定请用 action_map_verify.py。

action-map 隔离验收：在夹具服务（临时数据目录、合成照片）里进入各状态，逐行记录
  · 存在性：按钮带正确 data-ui 标记且可见（截图）；
  · 实际点击：点击后观察到的弹窗标题、提示条、视图、选中状态，与「预览点击结果（摘要）」里的关键文字比对。
只点被验收的那一个控件；它打开的确认框不再确认（除非该行本身就是确认按钮）。输入类控件只填一个测试值，不提交。
用法（工具包目录，由 parity_withsrv.sh 起服务）：
  python3 ../app/scripts/action_map_accept.py <输出目录> <配方名…>      配方名见 RECIPES；结果追加到 <输出目录>/accept.json
"""
import asyncio, csv, json, re, sys
from pathlib import Path
from playwright.async_api import async_playwright
sys.path.insert(0, str(Path.cwd()))
import parity_nav

BASE = "http://127.0.0.1:5080/"
ROWS = {r["编号"]: r for r in csv.DictReader(open("action-map.csv", encoding="utf-8-sig"))}

def mark(act, arg=None):
    base = [f'[data-ui-act="{act}"]', f'[data-ui-change="{act}"]']
    return ", ".join(f'{b}[data-ui-arg="{arg}"]' for b in base) if arg else ", ".join(base)

# 配方：(基础视图, 预备步骤[选择器…], 行号列表)。预备步骤只用用户操作（点击第一个可见匹配元素）。
RECIPES = {
    "provider-edit": ("providers", ['[data-ui-act="prov-edit"][data-ui-arg]:not([data-ui-arg=""])', '?all:[role=dialog] details:not([open]) > summary, dialog details:not([open]) > summary'],
                      ["C52", "C53", "C54", "C55", "C56", "C57", "C58", "C59", "C60", "C61", "C62", "C63", "C64", "C65", "C66"]),
    "provider-save": ("providers", ['[data-ui-act="prov-edit"][data-ui-arg]:not([data-ui-arg=""])'], ["C68"]),
    "provider-add": ("providers", ['[data-ui-act="prov-edit"]:not([data-ui-arg]), [data-ui-act="prov-edit"][data-ui-arg=""]'], ["C41", "C48"]),
    "about": ("about", [], ["C78", "C79", "C80", "C82", "C81"]),
    "storage": ("storage", ['[data-ui-act="cache-open"]'], ["C87", "C88", "C89", "C90"]),
    "prefs-archive": ("prefs", [], ["C25"]),
    "tour": ("menu", ['[data-ui-act="tour-open"]', '[data-ui-act="tour-ch"]:has-text("一分钟入门")'], ["G16", "G15", "G12"]),
    "tour-return": ("menu", ['[data-ui-act="tour-open"]', '[data-ui-act="tour-ch"]:has-text("一分钟入门")', '.driver-popover [data-ui-act="tour-menu"]'], ["G17"]),
    "tour-close": ("menu", ['[data-ui-act="tour-open"]', '[data-ui-act="tour-ch"]:has-text("一分钟入门")'], ["G13"]),
    "tour-ch": ("menu", ['[data-ui-act="tour-open"]'], ["G18"]),
    "tour-skip": ("menu", ['[data-ui-act="tour-open"]'], ["G14"]),
    "tasks": ("tasks", [], ["T15"]),
    "resume": ("tasks", ['[data-ui-act="task-resume"]'], ["T35", "T37", "T36"]),
    "resume-redo": ("tasks", ['[data-ui-act="task-resume"]', '[data-ui-act="resume-redo"]'], ["T38"]),
    "drawer": ("drawer", [], ["W23", "W24", "W22"]),
    "drawer-copy": ("drawer", [mark("op-mode", "copy") + ", " + mark("op-mode", "复制")], ["W12"]),
    "review": ("review", [], ["R18", "R20", "R19", "R01", "R23", "R24", "R25"]),
    "arena": ("arena", [], ["A20", "A21", "A22"]),
    "processing": ("processing", [], ["P07", "P09", "P11"]),
    "api": ("processing", ['[data-ui-act="api-resume"]'], ["P18", "P23", "P21", "P20"]),
    "done-wm": ("done", ['[data-ui-act="wm-open"]', '[data-ui-act="wm-step"][data-ui-arg="1"]'], ["D10"]),
    "done-wm-stop": ("done", ['[data-ui-act="wm-open"]', '[data-ui-act="wm-start"]', 'wait:300'], ["D13"]),
    # 以下配方需要 PARITY_FIXTURE_EXTRAS=1 的补充夹具
    "x-resume": ("tasks", ["js:void resumeTask('acc-stopped')"], ["T35", "T37", "T36"]),
    "x-resume-redo": ("tasks", ["js:void resumeTask('acc-stopped')", '[data-ui-act="resume-redo"]'], ["T38"]),
    "x-delete": ("tasks", ['text=acc-stopped'], ["T15"]),
    "x-api": ("home", ["js:enterTask('acc-api')", '[data-ui-act="api-resume"]'], ["P18", "P23", "P21", "P20"]),
    "x-proc": ("home", ["js:enterTask('acc-proc-stopped')"], ["P11"]),
    "x-archive": ("home", ["js:enterTask('acc-archive')"], ["E01", "E02"]),
    "x-prescreen": ("home", ["js:enterTask('acc-prescreen')"], ["S05", "S06", "S07", "S08", "S03"]),
    "x-review": ("home", ["js:enterTask('acc-review')"], ["R01", "R25"]),
    "x-lastop": ("home", ["js:enterTask('acc-lastop')", "#btn-ai-apply"], ["W23", "W24"]),
    "x-copypath": ("home", ["js:enterTask('acc-lastop')", "#btn-ai-apply", mark("op-mode", "copy") + ", " + mark("op-mode", "复制") + ', #ai-operation-mode button:has-text("复制")'], ["W12"]),
    "x-offline": ("home", ["js:enterTask('acc-offline')", "#btn-ai-apply"], ["W22"]),
    "x-arena-keep": ("home", ["js:enterTask('acc-arena-single')"], ["A21"]),
    "x-arena-drop": ("home", ["js:enterTask('acc-arena-single')"], ["A20"]),
    "x-arena-broken": ("home", ["js:enterTask('acc-arena-broken')"], ["A22"]),
    "x-bg-later": ("home", ["post:/__fixture/start-bg", "wait:7000"], ["G10"]),
    "x-bg-open": ("home", ["post:/__fixture/start-bg", "wait:7000"], ["G11"]),
    "x-offline-page": ("home", ["goto:/static/offline.html"], ["E04"]),
    "banner": ("home", [], ["G09", "G10", "G11"]),
    "archive": ("home", [], ["E01", "E02", "E04"]),
    "prescreen": ("home", [], ["S05", "S06", "S07", "S08", "S03"]),
    "native": ("home", [], ["E07", "W27"]),
}
INPUT_KINDS = ("输入框", "密码框", "数字框", "下拉框", "单选")

def selector(row):
    act = row["标记(data-ui-act / data-ui-change)"].strip()
    arg = row["标记参数(data-ui-arg)"].strip()
    return mark(act, arg or None)

def expected_phrases(summary):
    out = []
    for kind, text in re.findall(r"(弹出|底部提示条|跳到|新出现：)「([^」]{2,40})", summary):
        out.append((kind.rstrip("："), text))
    return out

def norm(text):
    # 数字与照片文件名随夹具不同，统一成占位符再比较
    text = re.sub(r"[A-Za-z0-9_\-]+\.(?:HIF|RAF|ARW|JPG|JPEG|jpg|jpeg|heic|HEIC|png)", "F", text or "")
    return re.sub(r"\d+(\.\d+)?", "#", re.sub(r"[「」\s]", "", text))

async def observe(page):
    return await page.evaluate("""() => {
      const vis = e => !!(e && (e.offsetWidth || e.offsetHeight || e.getClientRects().length));
      const dialogs = [...document.querySelectorAll('[role=dialog], dialog, .dlg, aside.drawer, .driver-popover')].filter(vis)
        .map(d => (d.querySelector('h1,h2,h3')?.textContent || '').trim()).filter(Boolean);
      const toasts = [...document.querySelectorAll('#toasts *, [data-ui="toast"]')].filter(vis).map(t => t.textContent.trim()).filter(Boolean);
      return {view: document.body.dataset.view || '', dialogs, toasts: [...new Set(toasts)].slice(0, 6),
              text: document.body.innerText.slice(0, 20000) + ' ' + [...document.querySelectorAll('[aria-label]')].filter(vis)
                .map(e => e.getAttribute('aria-label')).join(' ').slice(0, 8000)};
    }""")

async def first_visible(page, sel, wait_ms=3000):
    loc = page.locator(sel)
    for _ in range(max(1, wait_ms // 250)):
        for i in range(await loc.count()):
            if await loc.nth(i).is_visible():
                return loc.nth(i)
        await page.wait_for_timeout(250)
    return None

async def run_recipe(browser, name, out, results):
    view, steps, ids = RECIPES[name]
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, permissions=["clipboard-read", "clipboard-write"])
    page = await context.new_page()  # 允许剪贴板：真实应用的「复制路径」走 navigator.clipboard
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    try:
        await parity_nav.goto(page, view, BASE)
        for sel in steps:
            if sel.startswith("js:"):  # 调用应用自己公开的函数进入任务（等同在任务列表里打开它）
                await page.evaluate(sel[3:]); await page.wait_for_timeout(2500); continue
            if sel.startswith("post:"):  # 夹具服务的测试专用路由，模拟后台事件
                await page.request.post(BASE.rstrip("/") + sel[5:]); continue
            if sel.startswith("goto:"):
                await page.goto(BASE.rstrip("/") + sel[5:]); await page.wait_for_timeout(1500); continue
            if sel.startswith("wait:"):
                await page.wait_for_timeout(int(sel[5:])); continue
            if sel.startswith("?all:"):  # 可选：展开所有折叠区（用户点击 summary）；每次重新查找，避免列表缩短后跳过
                for _ in range(30):
                    loc = page.locator(sel[5:]); hit = None
                    for i in range(await loc.count()):
                        if await loc.nth(i).is_visible():
                            hit = loc.nth(i); break
                    if hit is None:
                        break
                    await hit.click(); await page.wait_for_timeout(200)
                continue
            el = await first_visible(page, sel, 6000)
            if not el:
                raise RuntimeError(f"预备步骤找不到可见元素：{sel}")
            await el.click(); await page.wait_for_timeout(1500)
    except Exception as e:
        seen = await observe(page)
        for k in ids:
            results[k] = {"recipe": name, "presence": "未到达", "click": "未点击",
                          "note": f"状态未到达：{str(e)[:120]}；当时视图 {seen['view']}，提示 {seen['toasts'][:2]}"}
        await context.close(); return
    for k in ids:
        row = ROWS[k]
        rec = {"recipe": name, "view": view}
        el = await first_visible(page, selector(row))
        if not el:
            rec.update(presence="未到达", click="未点击", note="该状态下没有可见的带标记元素")
            results[k] = rec; continue
        shot = out / f"{k}-before.png"
        try: await el.screenshot(path=str(shot), timeout=4000); rec["presence_shot"] = shot.name
        except Exception: pass
        rec["presence"] = "存在"
        pos = row["文案"]
        act = row["标记(data-ui-act / data-ui-change)"].strip()
        if act == "ext-link":
            href = await el.get_attribute("href")
            rec.update(click="未点击（外部链接，沙箱不联网）", note=f"href={href}；真实应用在浏览器打开该地址，预览的提示条是预览专用行为")
            results[k] = rec; continue
        if any(pos.startswith(t) for t in INPUT_KINDS) or row["位置"].startswith("输入"):
            try:
                tag = await el.evaluate("e => e.tagName + ':' + (e.type || '')")
                if tag.startswith("SELECT"):
                    opts = await el.evaluate("e => [...e.options].map(o => o.value)")
                    await el.select_option(opts[-1]); ok = await el.input_value() == opts[-1]
                elif "radio" in tag or "checkbox" in tag:
                    await el.check(); ok = await el.is_checked()
                else:
                    value = "8" if "number" in tag else "lumesift-验收"
                    await el.fill(value); ok = await el.input_value() == value
                rec.update(click="可输入（未提交）" if ok else "输入未生效", note=f"控件 {tag}")
            except Exception as e:
                rec.update(click="输入失败", note=str(e)[:160])
            results[k] = rec; continue
        if not await el.is_enabled():
            rec.update(click="禁用（该状态下按设计不可点）", note="元素可见但 disabled"); results[k] = rec; continue
        before = await observe(page)
        try:
            await el.click(timeout=4000)
        except Exception as e:
            rec.update(click="点击失败", note=str(e)[:160]); results[k] = rec; continue
        await page.wait_for_timeout(1200)
        after = await observe(page)
        try: await page.screenshot(path=str(out / f"{k}-after.png")); rec["after_shot"] = f"{k}-after.png"
        except Exception: pass
        phrases = expected_phrases(row["预览点击结果（摘要）"])
        pressed = None
        try:
            pressed = await el.get_attribute("aria-pressed")
            if pressed is None and await el.evaluate("e => e.type === 'checkbox' || e.type === 'radio'"):
                pressed = "true" if await el.is_checked() else "false"
        except Exception: pass
        sel_m = re.search(r"变为选中：「([^」]+)」", row["预览点击结果（摘要）"])
        if sel_m and pressed == "true":
            phrases.append(("变为选中", sel_m.group(1)))
        unsel_m = re.search(r"^取消选中：「([^」]+)」", row["预览点击结果（摘要）"])
        if unsel_m and pressed == "false":
            phrases.append(("取消选中", unsel_m.group(1)))
        hay = norm(" ".join(after["dialogs"] + after["toasts"]) + after["text"])
        shown = norm(" ".join(after["dialogs"] + after["toasts"]))
        VIEWS_OF = {"选片": {"ai-review"}, "任务": {"tasks"}, "首页": {"landing"}, "擂台": {"arena"}, "处理中": {"processing"},
                    "完成": {"done"}, "统计": {"stats"}, "分组预览": {"groups", "prescreen"}, "初筛": {"prescreen"}}
        def jumped(label):
            if label.startswith("设置"):
                return after["view"] in {"prefs", "providers", "storage", "about"}
            return after["view"] in VIEWS_OF.get(label, {label})
        exact = [p for p in phrases if norm(p[1]) in hay or (p[0] == "变为选中" and pressed == "true") or (p[0] == "取消选中" and pressed == "false")
                 or (p[0] == "跳到" and jumped(p[1]))]
        # 名称、数字随夹具不同：同类位置（提示条／弹窗标题）里出现摘要开头 4 个字也算对上，单独标注
        loose = [p for p in phrases if p not in exact and p[0] in ("底部提示条", "弹出") and norm(p[1])[:4] in shown]
        matched = exact + loose
        changed = after["view"] != before["view"] or after["dialogs"] != before["dialogs"] or after["toasts"] != before["toasts"] or after["text"] != before["text"]
        if phrases:
            verdict = ("一致" if not loose else "一致（名称／数字按夹具）") if len(matched) == len(phrases) else "部分一致" if matched else "不一致"
        else:
            verdict = "有反应（摘要无可比文字）" if changed else "无可见变化（摘要亦无文字变化）" if "没有文字变化" in row["预览点击结果（摘要）"] else "无可见变化"
        rec.update(click=verdict, expected=[f"{a}「{b}」" for a, b in phrases], matched=[f"{a}「{b}」" for a, b in matched],
                   observed={"view": after["view"], "dialogs": after["dialogs"], "toasts": after["toasts"]},
                   page_errors=errors[-2:])
        results[k] = rec
        # 关掉本次点击打开的弹窗，回到配方状态以便下一行（Esc 是用户操作）
        if after["dialogs"] != before["dialogs"]:
            await page.keyboard.press("Escape"); await page.wait_for_timeout(400)
    if any(results.get(k, {}).get("presence") == "未到达" for k in ids):
        try: await page.screenshot(path=str(out / f"state-{name}.png"))
        except Exception: pass
    await context.close()

def expand(names):
    """r6:<视图>[:起:止] —— 第 6 轮只有存在性证据的行，按发现时的视图逐行实点；每行重新进入视图（互不影响）。
    在 dialog 视图里找到的多为确认框背后的选片页按钮，先在 review 视图点，找不到再回到 dialog 视图。"""
    out = []
    for name in names:
        if name.startswith("r6id:"):  # 单行：r6id:<编号>（配合每行重启夹具服务，避免前一行改动状态）
            k = name[5:]
            found = json.loads(Path("../evidence/第6轮-存在性/presence.json").read_text(encoding="utf-8"))["found"]
            view = found[k]["view"]
            for v in (["review", "dialog"] if view == "dialog" else [view]):
                RECIPES[f"r6-{k}-{v}"] = (v, [], [k])
            out.append(f"r6-{k}"); continue
        if not name.startswith("r6:"):
            out.append(name); continue
        parts = name.split(":"); view = parts[1]
        found = json.loads(Path("../evidence/第6轮-存在性/presence.json").read_text(encoding="utf-8"))["found"]
        ids = sorted(k for k, v in found.items() if v["view"] == view)
        if len(parts) == 4:
            ids = ids[int(parts[2]):int(parts[3])]
        for k in ids:
            for v in (["review", "dialog"] if view == "dialog" else [view]):
                RECIPES[f"r6-{k}-{v}"] = (v, [], [k])
            out.append(f"r6-{k}")
    return out


async def main(out, names):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    store = out / "accept.json"
    results = json.loads(store.read_text(encoding="utf-8")) if store.exists() else {}
    names = expand(names)
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        for name in names:
            if name.startswith("r6-"):
                k = name.split("-")[1]
                for alt in [n for n in RECIPES if n.startswith(name + "-")]:
                    await run_recipe(browser, alt, out, results)
                    if results.get(k, {}).get("presence") == "存在":
                        break
                store.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
                print(k, results[k]["presence"], results[k]["click"], flush=True)
                continue
            await run_recipe(browser, name, out, results)
            store.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
            print(name, {k: (results[k]["presence"], results[k]["click"]) for k in RECIPES[name][2]})
        await browser.close()

asyncio.run(main(sys.argv[1], sys.argv[2:]))
