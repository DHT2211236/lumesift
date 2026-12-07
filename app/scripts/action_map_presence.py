"""action-map 存在性证据：在真实应用（夹具服务）的 14 个视图里查找每行的 data-ui-act / data-ui-change（及 data-ui-arg），
可见的元素用 locator.screenshot 截图（只滚动，不改 DOM、不点击）。结果写 JSON，供 action-map 更新。
用法（在工具包目录，由 parity_withsrv.sh 起服务）：python3 ../app/scripts/action_map_presence.py <输出目录> [行号前缀…]
"""
import asyncio, csv, json, sys
from pathlib import Path
from playwright.async_api import async_playwright
sys.path.insert(0, str(Path.cwd()))
import parity_nav

VIEWS = ["home", "tasks", "processing", "review", "arena", "done", "prefs", "providers", "stats", "drawer", "dialog", "toast", "lightbox", "menu"]

def selector(row):
    act = row["标记(data-ui-act / data-ui-change)"].strip()
    arg = row["标记参数(data-ui-arg)"].strip()
    base = f'[data-ui-act="{act}"], [data-ui-change="{act}"]'
    return ", ".join(f'{part}[data-ui-arg="{arg}"]' for part in base.split(", ")) if arg else base

async def main(out, prefixes):
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    rows = [r for r in csv.DictReader(open("action-map.csv", encoding="utf-8-sig")) if r["状态"] == "待验收"
            and (not prefixes or any(r["编号"].startswith(p) for p in prefixes))]
    found = {}
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        for view in VIEWS:
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            try:
                await parity_nav.goto(page, view, "http://127.0.0.1:5080/")
            except Exception as error:
                print("view failed", view, error); await page.close(); continue
            for row in rows:
                key = row["编号"]
                if key in found or not row["标记(data-ui-act / data-ui-change)"].strip():
                    continue
                loc = page.locator(selector(row))
                count = await loc.count()
                for i in range(count):
                    item = loc.nth(i)
                    if not await item.is_visible():
                        continue
                    shot = out / f"{key}@{view}.png"
                    try:
                        await item.screenshot(path=str(shot), timeout=5000)  # 只滚动到可见并截元素，不改 DOM、不点击
                    except Exception:
                        continue
                    found[key] = {"view": view, "shot": shot.name, "count": count}
                    break
            await page.close()
        await browser.close()
    missing = [r["编号"] for r in rows if r["编号"] not in found]
    (out / "presence.json").write_text(json.dumps({"found": found, "missing": missing}, ensure_ascii=False, indent=1))
    print(f"pending {len(rows)} found {len(found)} missing {len(missing)}")

asyncio.run(main(sys.argv[1], sys.argv[2:]))
