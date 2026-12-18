# subscribe_list.py
import asyncio
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, Page

COOKIE_FILE = Path(__file__).with_name("douyin_cookies.json")
OUTPUT = Path(__file__).with_name("author_list.json")
HOME_URL = "https://www.douyin.com/"
USER_ID_RE = re.compile(r"/user/([^/?#]+)")

# 按打开顺序记录所有新标签页（点击头像 / window.open 都会触发）
opened_pages: list[Page] = []


def is_author_url(url: str) -> bool:
    return "douyin.com/user/" in url and bool(USER_ID_RE.search(urlsplit(url).path))


def normalize_author_url(url: str) -> str:
    """统一成 https://www.douyin.com/user/<sec_uid>，去掉查询参数，便于去重。"""
    m = USER_ID_RE.search(urlsplit(url).path)
    if not m:
        return url
    return f"https://www.douyin.com/user/{m.group(1)}"


def attach_page(new_page: Page) -> None:
    """context.on("page") 回调：记录并打印新标签页的导航过程。"""
    opened_pages.append(new_page)
    print(f"\n[新标签页] {new_page.url}", flush=True)

    def on_navigated(frame) -> None:
        try:
            if frame == new_page.main_frame:
                print(f"[页面导航] {new_page.url}", flush=True)
        except Exception:
            pass

    new_page.on("framenavigated", on_navigated)


def load_cookies() -> list:
    if not COOKIE_FILE.exists():
        return []
    return json.loads(COOKIE_FILE.read_text(encoding="utf-8"))


def load_list() -> list[str]:
    if OUTPUT.exists():
        return json.loads(OUTPUT.read_text(encoding="utf-8"))
    return []


def save_list(lst: list[str]):
    OUTPUT.write_text(json.dumps(lst, ensure_ascii=False, indent=2), encoding="utf-8")


async def context_has_login(context) -> bool:
    cookies = await context.cookies()
    names = {c.get("name") for c in cookies}
    hit = names & {"sessionid", "sessionid_ss", "sid_guard", "sid_tt"}
    return bool(hit)


async def ensure_login(page: Page, context):
    cookies = load_cookies()
    if cookies:
        await context.add_cookies(cookies)
        await page.goto(HOME_URL)
        if await context_has_login(context):
            print("✅ 复用已有登录 cookie 成功")
            return
    print("⚠️ 无有效登录态，请在浏览器扫码登录")
    await page.goto(HOME_URL)
    # 用 to_thread 等待输入，避免阻塞事件循环导致 Playwright 事件无法处理
    await asyncio.to_thread(input, "登录完成后，回车继续 > ")
    fresh_cookies = await context.cookies()
    COOKIE_FILE.write_text(json.dumps(fresh_cookies, ensure_ascii=False), encoding="utf-8")
    print("✅ 已保存新 cookie")


def _candidate_pages(context) -> list[Page]:
    """新打开的标签页在前（最新在前），其后是其他标签页。"""
    seen: set[int] = set()
    result: list[Page] = []
    for p in list(reversed(opened_pages)) + list(reversed(context.pages)):
        if p.is_closed() or id(p) in seen:
            continue
        seen.add(id(p))
        result.append(p)
    return result


async def pick_author_page(context, timeout: float = 8.0) -> Page | None:
    """找到抖音博主主页标签页。

    新标签页可能刚创建还没跳转完成（url 还是 about:blank），因此轮询等待，
    优先返回最新打开且 URL 已是 douyin.com/user/ 的页面。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    while True:
        for p in _candidate_pages(context):
            if is_author_url(p.url):
                try:
                    await p.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                return p
        if loop.time() >= deadline:
            return None
        await asyncio.sleep(0.3)


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)
        context = await browser.new_context()
        # 先挂监听，确保点击头像 / window.open 打开的新标签页都能被捕获
        context.on("page", attach_page)
        main_page: Page = await context.new_page()

        await ensure_login(main_page, context)

        lst = load_list()
        known_urls = set(list_all())
        print("\n=== 操作说明 ===")
        print("1. 在浏览器手动点头像（新标签打开博主主页），等页面加载完毕")
        print("2. 终端直接回车，脚本自动寻找抖音博主主页记录")
        print("3. 输入 exit 回车退出")
        print("================\n")

        while True:
            # 不用阻塞式 input()：否则等待回车期间事件循环停住，
            # context.on("page") 不会触发，新标签页也不会进入 context.pages
            cmd = await asyncio.to_thread(input, "> ")
            if cmd.strip().lower() == "exit":
                break

            target_page = await pick_author_page(context)
            if target_page is None:
                print("⚠️ 没有找到 douyin.com/user/ 页面，跳过")
                print("   当前标签页：")
                for p in context.pages:
                    if not p.is_closed():
                        print(f"   - {p.url}")
                continue

            current_url = normalize_author_url(target_page.url)
            if current_url in known_urls:
                print(f"✅ 已存在：{current_url}")
            else:
                known_urls.add(current_url)
                # 新格式保存为对象，保留昵称/头像等资料的扩展空间
                lst.append({"author_url": current_url})
                print(f"📌 新增：{current_url}，总数：{len(known_urls)}")
                save_list(lst)

        print(f"\n结束，共保存 {len(lst)} 个博主地址，文件：{OUTPUT}")
        await browser.close()


def list_all() -> list[str]:
    """读取作者列表，兼容两种格式：

    旧格式：["https://www.douyin.com/user/xxx"]
    新格式：[{"author_url": "...", "sec_uid": "...", ...}]

    返回去重后的作者主页 URL 列表。
    """
    raw = load_list()
    if not isinstance(raw, list):
        raise ValueError("author_list.json 必须是数组")

    urls: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            url = item
        elif isinstance(item, dict):
            url = item.get("author_url") or ""
            if not url and item.get("sec_uid"):
                url = f"https://www.douyin.com/user/{item['sec_uid']}"
        else:
            continue
        url = url.strip() if isinstance(url, str) else ""
        if not url or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


if __name__ == "__main__":
    asyncio.run(main())
