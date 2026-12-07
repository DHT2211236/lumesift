"""action-map 严格复验（第 9 轮起替代 action_map_accept.py 的比对部分）。

为什么要换：action_map_accept.py 把「弹出「X」」拿去和整页正文比对（按钮自己的文字就能命中），
点击前已打开的弹窗也算本次弹出，弹窗标题只比前 4 个字；弹窗内的「取消／关闭」按共用标记
data-ui-act="dlg-close" 取页面上第一个可见的，可能点到别的弹窗。

本脚本的规则：
  1. 弹窗内的控件：先找到标题与配方 owner 完全一致的可见弹窗，再在它内部按标记 + 文案找唯一控件；
     找不到或不唯一 → 未到达，不点。
  2. dialog_opened：必须是点击后新出现的弹窗，标题完全一致（或配方显式给出的 title_re）。
  3. dialog_closed：点击前在、点击后不在。toast：只看提示区里新出现的文字，不看整页正文。
  4. 没有判据的行判「无判据」；输入类判「输入通过」；仅存在、macOS 原生判各自类别。只有全部判据
     通过的点击才记「点击通过」。
用法：
  python3 action_map_verify.py --recipes verify_recipes.json --out <目录> [--ids T24 H52 …] [--base URL]
  页面进入：recipe.page 为 parity_nav 视图名（需在工具包目录运行），或 "url:/路径"（自检用）。
"""
from __future__ import annotations

import argparse, asyncio, json, re, sys
from pathlib import Path
from playwright.async_api import async_playwright

OBSERVE_JS = r"""() => {
  const vis = e => !!e && (typeof e.checkVisibility === 'function' ? e.checkVisibility({checkOpacity: false, checkVisibilityCSS: true, contentVisibilityAuto: true}) : !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const nodes = [...new Set([...document.querySelectorAll('dialog[open], [role=dialog], aside.drawer, .driver-popover')])]
    .filter(vis).filter(d => !d.parentElement?.closest('dialog[open], [role=dialog], aside.drawer, .driver-popover'));
  const dialogs = nodes.map(d => {
    if (!d.dataset.verifyKey) d.dataset.verifyKey = 'k' + Math.random().toString(36).slice(2, 9);
    const h = d.querySelector('h1,h2,h3,[data-ui=dialog-title],[data-ui=drawer-title]');
    return {key: d.dataset.verifyKey, title: ((h && h.textContent) || d.getAttribute('aria-label') || '').trim()};
  });
  const toasts = [...document.querySelectorAll('#toasts > *, [data-ui="toast"]')].filter(vis)
    .map(t => { const c = t.cloneNode(true); c.querySelectorAll('button').forEach(b => b.remove()); return c.textContent.trim(); }).filter(Boolean);
  const toastActions = [...document.querySelectorAll('#toasts [data-ui="toast-action"]')].filter(vis).map(b => b.textContent.trim());
  return {view: document.body.dataset.view || '', dialogs, toasts: [...new Set(toasts)], toastActions};
}"""

FIND_JS = r"""([marker, arg, label, ownerKey, pick]) => {
  const vis = e => !!e && (typeof e.checkVisibility === 'function' ? e.checkVisibility({checkOpacity: false, checkVisibilityCSS: true, contentVisibilityAuto: true}) : !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length));
  const scope = ownerKey ? document.querySelector(`[data-verify-key="${ownerKey}"]`) : document;
  if (!scope) return {count: 0, names: []};
  let sel = `[data-ui-act="${marker}"], [data-ui-change="${marker}"]`;
  if (arg !== null && arg !== undefined && arg !== '') sel = `[data-ui-act="${marker}"][data-ui-arg="${arg}"], [data-ui-change="${marker}"][data-ui-arg="${arg}"]`;
  const name = e => (e.getAttribute('aria-label') || e.innerText || e.value || e.getAttribute('placeholder') || '').trim();
  const all = [...scope.querySelectorAll(sel)];
  let els = all.filter(vis);
  const names = els.map(name);
  const hidden = all.filter(e => !vis(e)).map(e => (e.closest('details:not([open])') ? '折叠区内：' : '不可见：') + (e.textContent || '').trim().slice(0, 20));
  if (label !== null && label !== undefined) els = els.filter(e => name(e) === label || name(e).split('\n')[0].trim() === label);
  if (pick === 'first' && els.length > 1) els = els.slice(0, 1);
  // nth:N：按出现顺序取第 N 个（从 0 起），用于由数据动态生成的同类控件（如初筛原因芯片）
  if (typeof pick === 'string' && /^nth:\d+$/.test(pick)) { const n = Number(pick.slice(4)); els = els.length > n ? [els[n]] : []; }  // 同类控件多个时（如每行一个「详情」），按配方取第一个
  els.forEach((e, i) => e.dataset.verifyTarget = String(i));
  document.querySelectorAll('[data-verify-target]').forEach(e => { if (!els.includes(e)) delete e.dataset.verifyTarget; });
  return {count: els.length, names, hidden};
}"""


def tidy(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("×", "")).strip()


def title_ok(title: str, want: dict) -> bool:
    if "title_re" in want:
        return re.fullmatch(want["title_re"], tidy(title)) is not None
    return tidy(title) == tidy(want["title"])


def text_ok(text: str, want: dict) -> bool:
    if "text_re" in want:
        return re.fullmatch(want["text_re"], tidy(text)) is not None
    return tidy(text) == tidy(want["text"])


def judge(exp: dict, before: dict, after: dict, ctx: dict) -> tuple[bool, str]:
    """单条判据。返回 (是否通过, 说明)。只用观测数据，不看整页正文。"""
    bkeys = {d["key"] for d in before["dialogs"]}
    new_dialogs = [d for d in after["dialogs"] if d["key"] not in bkeys]
    kind = exp["type"]
    if kind == "dialog_opened":
        hit = [d for d in new_dialogs if title_ok(d["title"], exp)]
        stale = [d for d in after["dialogs"] if d["key"] in bkeys and title_ok(d["title"], exp)]
        if hit:
            return True, f"新弹出「{hit[0]['title']}」"
        if stale:
            return False, f"「{stale[0]['title']}」点击前就已打开，不是本次弹出"
        return False, f"没有新弹出该弹窗；新弹窗 {[d['title'] for d in new_dialogs]}，提示 {after['toasts'][:2]}"
    if kind == "dialog_closed":
        was = [d for d in before["dialogs"] if title_ok(d["title"], exp)]
        if not was:
            return False, "点击前没有该弹窗，无法判断关闭"
        still = [d for d in after["dialogs"] if d["key"] in {w["key"] for w in was}]
        return (not still), ("已关闭" if not still else "仍然打开")
    if kind == "dialog_stays":
        keep = [d for d in after["dialogs"] if title_ok(d["title"], exp)]
        return bool(keep), ("仍在" if keep else "被关掉了")
    if kind == "no_new_dialog":
        return (not new_dialogs), ("没有新弹窗" if not new_dialogs else f"意外弹出 {[d['title'] for d in new_dialogs]}")
    if kind == "toast":
        fresh = [t for t in after["toasts"] if t not in before["toasts"]]
        hit = [t for t in fresh if text_ok(t, exp)]
        return bool(hit), (f"提示条「{hit[0]}」" if hit else f"没有该提示条；新提示 {fresh[:3]}")
    if kind == "view":
        want = set(exp["view"] if isinstance(exp["view"], list) else [exp["view"]])
        return after["view"] in want, f"视图 {after['view']}"
    if kind == "pressed":
        got = ctx.get("pressed")
        return got == exp["value"], f"选中状态 {got}"
    if kind == "request":
        hit = [u for u in ctx["requests"] if exp["path"] in u]
        return bool(hit), (f"发出 {hit[0]}" if hit else "没有发出该请求")
    if kind == "no_request":
        hit = [u for u in ctx["requests"] if exp["path"] in u]
        return (not hit), ("没有发出提交请求" if not hit else f"意外发出 {hit[0]}")
    if kind == "text":
        got = tidy(ctx.get("texts", {}).get(exp["selector"]))
        ok = re.fullmatch(exp["text_re"], got) is not None if "text_re" in exp else got == tidy(exp["text"])
        return ok, f"{exp['selector']} 文字「{got}」"
    if kind == "js_true":
        got = ctx.get("js", {}).get(exp["js"])
        return got is True, f"{exp.get('desc', exp['js'][:40])}：{got!r}"
    if kind == "toast_action":
        fresh = after.get("toastActions", [])
        return exp["label"] in fresh, f"提示条按钮 {fresh[:4]}"
    if kind == "attr":
        got = ctx.get("attrs", {}).get(exp["name"])
        return got == exp["value"], f"{exp['name']}={got!r}"
    if kind == "toggled":
        before_state, after_state = ctx.get("checked_before"), ctx.get("pressed")
        return (before_state is not None and after_state in ("true", "false") and (after_state == "true") != before_state), f"选中 {before_state} → {after_state}"
    if kind == "value_is_selected":
        return ctx.get("value") == ctx.get("select_want"), f"下拉框值 {ctx.get('value')!r}"
    if kind == "value":
        return ctx.get("value") == exp["value"], f"输入值 {ctx.get('value')!r}"
    return False, f"未知判据 {kind}"


async def enter(page, recipe, base):
    target = recipe["page"]
    if target.startswith("url:"):
        await page.goto(base.rstrip("/") + target[4:]); await page.wait_for_timeout(300); return
    sys.path.insert(0, str(Path.cwd()))
    import parity_nav  # 工具包原样文件；缺失时直接报错，不自造导航
    await parity_nav.goto(page, target, base)


async def run_setup(page, steps, base):
    for st in steps:
        if "click" in st:
            loc = page.locator(st["click"])
            el = None
            for _ in range(24):
                for i in range(await loc.count()):
                    cand = loc.nth(i)
                    if await cand.is_visible() and ("label" not in st or tidy(await cand.inner_text()) == st["label"]):
                        el = cand; break
                if el: break
                await page.wait_for_timeout(250)
            if not el:
                raise RuntimeError(f"预备步骤找不到可见元素 {st['click']}" + (f"（文案 {st['label']}）" if "label" in st else ""))
            await el.click(); await page.wait_for_timeout(st.get("wait", 900))
        elif "js" in st:
            await page.evaluate(st["js"]); await page.wait_for_timeout(st.get("wait", 1500))
        elif "fill_eval" in st:  # 用应用当前数据算出要粘贴的值（如夹具任务的文件夹），再像用户一样填入
            value = await page.evaluate(st["value_js"])
            if not value:
                raise RuntimeError(f"预备步骤取不到填写值：{st['value_js']}")
            await page.fill(st["fill_eval"], str(value)); await page.wait_for_timeout(st.get("wait", 600))
        elif "fill" in st:
            await page.fill(st["fill"], st["value"]); await page.wait_for_timeout(300)
        elif "press" in st:
            await page.keyboard.press(st["press"]); await page.wait_for_timeout(st.get("wait", 600))
        elif "post" in st:
            # 在页面内发送：应用拒绝没有 Origin 的修改请求（page.request 不带 Origin）
            status = await page.evaluate("u => fetch(u, {method: 'POST'}).then(r => r.status)", st["post"])
            if not 200 <= status < 300:
                raise RuntimeError(f"预备步骤 POST {st['post']} 失败：HTTP {status}")
        elif "goto" in st:
            await page.goto(base.rstrip("/") + st["goto"]); await page.wait_for_timeout(800)
        elif "wait" in st:
            await page.wait_for_timeout(st["wait"])
        elif "expect_dialog" in st:  # 等弹窗出现（可设 timeout，默认 6 秒）
            left = st.get("timeout", 6000)
            while True:
                seen = await page.evaluate(OBSERVE_JS)
                if any(tidy(d["title"]) == tidy(st["expect_dialog"]) for d in seen["dialogs"]):
                    break
                if left <= 0:
                    extra = await page.evaluate("() => ({err: document.getElementById('start-error')?.textContent || '', status: document.getElementById('status-text')?.textContent || document.querySelector('[data-ui=status]')?.textContent || '', snap: document.getElementById('snap-preview-status')?.textContent || ''})")
                    raise RuntimeError(f"预备后没有弹窗「{st['expect_dialog']}」；当时弹窗 {[d['title'] for d in seen['dialogs']]}，提示 {seen['toasts'][:2]}，"
                                       f"行内错误「{tidy(extra['err'])}」，清单状态「{tidy(extra['snap'])}」，状态栏「{tidy(extra['status'])}」")
                await page.wait_for_timeout(250); left -= 250
        elif "click_all" in st:  # 展开所有可见的折叠区等（用户逐个点开）
            # 每次重新查找：点开一个后匹配列表会缩短，按序号遍历会跳过后面的元素
            for _ in range(st.get("max", 30)):
                loc = page.locator(st["click_all"]); hit = None
                for i in range(await loc.count()):
                    if await loc.nth(i).is_visible():
                        hit = loc.nth(i); break
                if hit is None:
                    break
                await hit.click(); await page.wait_for_timeout(200)
        elif "wait_enabled" in st:  # 等按钮可用（如模型列表加载完成）
            loc = page.locator(st["wait_enabled"]).first; left = st.get("timeout", 10000)
            while left > 0 and not (await loc.count() and await loc.is_enabled()):
                await page.wait_for_timeout(250); left -= 250
            if left <= 0:
                raise RuntimeError(f"等待超时：{st['wait_enabled']} 一直不可用")
        elif "wait_for" in st:  # 等某个元素可见（可带文案），例如分割计划建好后才出现的按钮
            loc = page.locator(st["wait_for"]); left = st.get("timeout", 10000); hit = False
            while left > 0 and not hit:
                for i in range(await loc.count()):
                    cand = loc.nth(i)
                    if await cand.is_visible() and ("label" not in st or tidy(await cand.inner_text()) == st["label"]):
                        hit = True; break
                if not hit:
                    await page.wait_for_timeout(250); left -= 250
            if not hit:
                snap = await page.evaluate("() => document.getElementById('snap-preview-status')?.textContent || ''")
                raise RuntimeError(f"等待超时：没有出现 {st['wait_for']}" + (f"（文案 {st['label']}）" if "label" in st else "") + f"；清单状态「{tidy(snap)}」")


async def verify(browser, recipe, out: Path, base: str) -> dict:
    rid = recipe["id"]
    rec = {"id": rid, "page": recipe["page"], "owner": recipe.get("owner"), "control": recipe["control"],
           "platform": recipe.get("platform", "chromium"), "source": recipe.get("source", "")}
    if recipe.get("platform") == "macos":
        rec.update(verdict="需 macOS 真机", detail=recipe.get("why", "原生窗口，Chromium 无法点击"))
        return rec
    if recipe.get("platform") == "real-api":
        rec.update(verdict="需真实 API（安装版）", detail=recipe.get("why", "结果取决于真实 API 供应商，夹具不联网"))
        return rec
    if recipe.get("platform") == "na-candidate":
        rec.update(verdict="建议不适用（待用户同意）", detail=recipe.get("why", ""))
        return rec
    if recipe.get("platform") == "blocked":
        rec.update(verdict="阻塞（待补配方）", detail=recipe.get("why", ""))
        return rec
    ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, permissions=["clipboard-read", "clipboard-write"])
    page = await ctx.new_page()
    errors, requests = [], []
    page.on("pageerror", lambda e: errors.append(str(e)[:200]))
    page.on("request", lambda r: requests.append(f"{r.method} {r.url}") if r.method != "GET" else None)
    try:
        await enter(page, recipe, base)
        await run_setup(page, recipe.get("setup", []), base)
    except Exception as e:
        rec.update(verdict="未到达", detail=str(e)[:240])
        await page.screenshot(path=str(out / f"{rid}-state.png")); rec["state_shot"] = f"{rid}-state.png"
        await ctx.close(); return rec
    before = await page.evaluate(OBSERVE_JS)
    owner_key = None
    if recipe.get("owner"):
        owners = [d for d in before["dialogs"] if tidy(d["title"]) == tidy(recipe["owner"])] if "owner_re" not in recipe else \
                 [d for d in before["dialogs"] if re.fullmatch(recipe["owner_re"], tidy(d["title"]))]
        if len(owners) != 1:
            rec.update(verdict="未到达", detail=f"所属弹窗「{recipe['owner']}」应恰好 1 个，实际 {len(owners)}；当时弹窗 {[d['title'] for d in before['dialogs']]}")
            await page.screenshot(path=str(out / f"{rid}-state.png")); rec["state_shot"] = f"{rid}-state.png"
            await ctx.close(); return rec
        owner_key = owners[0]["key"]
        rec["owner_seen"] = owners[0]["title"]
    c = recipe["control"]
    found = await page.evaluate(FIND_JS, [c["marker"], c.get("arg"), c.get("label"), owner_key, c.get("pick")])
    if found["count"] != 1:
        rec.update(verdict="未到达", detail=f"控件（标记 {c['marker']}，文案 {c.get('label')}）在{'所属弹窗' if owner_key else '页面'}里应恰好 1 个，实际 {found['count']}；同标记可见元素文案 {found['names'][:6]}；不可见的同标记元素 {found.get('hidden', [])[:4]}")
        await page.screenshot(path=str(out / f"{rid}-state.png")); rec["state_shot"] = f"{rid}-state.png"
        await ctx.close(); return rec
    el = page.locator("[data-verify-target='0']")
    try:
        await el.screenshot(path=str(out / f"{rid}-before.png"), timeout=3000); rec["before_shot"] = f"{rid}-before.png"
    except Exception:
        pass
    if c.get("kind") == "presence":
        enabled = await el.is_enabled()
        if "expect_disabled" in c and c["expect_disabled"] == enabled:
            rec.update(verdict="不通过", detail=f"期望{'禁用' if c['expect_disabled'] else '可用'}，实际{'可用' if enabled else '禁用'}")
        else:
            rec.update(verdict="仅存在性（按设计禁用）" if not enabled else "仅存在性", detail=recipe.get("why", "只核对存在，不点击"))
        await ctx.close(); return rec
    expects = recipe.get("expect", [])
    if not expects:
        rec.update(verdict="无判据", detail="配方没有可核对的结果，不判通过")
        await ctx.close(); return rec
    if not await el.is_enabled():
        rec.update(verdict="不通过", detail="控件禁用")
        await ctx.close(); return rec
    requests.clear()
    info = {"requests": requests}
    try:
        info["checked_before"] = await el.is_checked() if await el.evaluate("e => e.type === 'checkbox' || e.type === 'radio'") else None
    except Exception:
        info["checked_before"] = None
    try:
        if c.get("kind") == "input":
            await el.fill(c["value"]); info["value"] = await el.input_value()
            if c.get("submit"):
                await el.press(c["submit"])
        elif c.get("kind") == "select":  # 下拉框：选最后一个选项（或配方指定的值）
            opts = await el.evaluate("e => [...e.options].map(o => o.value)")
            want = c.get("value", opts[-1] if opts else "")
            await el.select_option(want); info["value"] = await el.input_value(); info["select_want"] = want
        elif c.get("kind") == "check":
            await el.click(timeout=4000)
        else:
            await el.click(timeout=4000)
    except Exception as e:
        rec.update(verdict="点击失败", detail=str(e)[:200]); await ctx.close(); return rec
    await page.wait_for_timeout(recipe.get("settle", 1200))
    deadline = recipe.get("timeout", 4000) - recipe.get("settle", 1200)
    async def gather():
        snap = await page.evaluate(OBSERVE_JS)
        info["texts"] = {}
        info["js"] = {}
        for exp in expects:
            if exp["type"] == "text":
                info["texts"][exp["selector"]] = await page.evaluate("s => document.querySelector(s)?.textContent || ''", exp["selector"])
            if exp["type"] == "js_true":
                try: info["js"][exp["js"]] = await page.evaluate(exp["js"])
                except Exception as e: info["js"][exp["js"]] = f"出错：{str(e)[:80]}"
        return snap
    after = await gather()
    POLLED = {"dialog_opened", "dialog_closed", "dialog_stays", "toast", "view", "request", "text", "js_true", "toast_action"}
    while deadline > 0 and not all(judge(e, before, after, info)[0] for e in expects if e["type"] in POLLED):
        await page.wait_for_timeout(250); deadline -= 250
        after = await gather()
    if await el.count() == 0:
        # 点击后整组控件被重绘（如首页高级设置的分段按钮），原元素已不在页面：按同一标记、参数、文案重新定位再读状态
        owner_now = None
        if owner_key:
            still = [d for d in (await page.evaluate(OBSERVE_JS))["dialogs"] if d["key"] == owner_key]
            owner_now = owner_key if still else None
        again = await page.evaluate(FIND_JS, [c["marker"], c.get("arg"), c.get("label"), owner_now, c.get("pick")])
        rec["rerendered"] = f"点击后控件被重绘，按标记重新定位到 {again['count']} 个"
        el = page.locator("[data-verify-target='0']") if again["count"] == 1 else el
    try:
        info["pressed"] = await el.get_attribute("aria-pressed", timeout=500)
        if info["pressed"] is None and await el.evaluate("e => e.type === 'checkbox' || e.type === 'radio'", timeout=500):
            info["pressed"] = "true" if await el.is_checked() else "false"
    except Exception:
        info["pressed"] = None
    info["attrs"] = {}
    for exp in expects:
        if exp["type"] == "attr":
            try: info["attrs"][exp["name"]] = await el.get_attribute(exp["name"], timeout=500)
            except Exception: info["attrs"][exp["name"]] = None
    await page.screenshot(path=str(out / f"{rid}-after.png")); rec["after_shot"] = f"{rid}-after.png"
    checks = []
    for exp in expects:
        ok, why = judge(exp, before, after, info)
        checks.append({"expect": exp, "ok": ok, "why": why})
    rec["checks"] = checks
    rec["observed"] = {"before": before, "after": after, "requests": requests[:8]}
    rec["page_errors"] = errors[-3:]
    if all(ch["ok"] for ch in checks):
        rec["verdict"] = "输入通过" if c.get("kind") in ("input", "select") else "点击通过"
    else:
        rec["verdict"] = "不通过"
    await ctx.close()
    return rec


async def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--recipes", required=True, nargs="+")
    ap.add_argument("--out", required=True)
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--base", default="http://127.0.0.1:5080/")
    a = ap.parse_args(argv)
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    recipes = [r for f in a.recipes for r in json.loads(Path(f).read_text(encoding="utf-8"))["recipes"]]
    if a.ids:
        recipes = [r for r in recipes if r["id"] in set(a.ids)]
    main.processed = [r["id"] for r in recipes]  # 结果文件跨运行累积；退出码与提示只看本次运行的配方
    store = out / "verify.json"
    results = json.loads(store.read_text(encoding="utf-8")) if store.exists() else {}
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        for r in recipes:
            rec = await verify(browser, r, out, a.base)
            results[r["id"]] = rec
            store.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
            print(r["id"], rec["verdict"], "—", rec.get("detail") or "; ".join(ch["why"] for ch in rec.get("checks", [])), flush=True)
        await browser.close()
    return results


FAILING = {"不通过", "未到达", "点击失败", "无判据", "阻塞（待补配方）", "建议不适用（待用户同意）"}

if __name__ == "__main__":
    res = asyncio.run(main())
    bad = sorted(k for k in getattr(main, "processed", res) if res.get(k, {}).get("verdict") in FAILING)
    if bad:
        print("未通过：" + "、".join(bad), file=sys.stderr)
    sys.exit(1 if bad else 0)
