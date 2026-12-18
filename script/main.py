import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright, Page, Response

# ========= 配置 =========
from subscribe_list import list_all

HEADLESS = False
WAIT_TIMEOUT = 30 * 1000
DEBUG = True

COOKIE_FILE = Path(__file__).with_name("douyin_cookies.json")
RESULT_FILE = Path(__file__).with_name("douyin_videos.json")

MAX_SCROLL = 30
IDLE_ROUNDS = 3
SCROLL_INTERVAL = 2.5
LOGIN_WAIT = 120
# 只收集最近 7 天的视频
RECENT_DAYS = 7
# ========================

# ---- 全局状态 ----
# 作者为主体：{author_url: {"author_url": ..., "author_info": {}, "videos": [...]}}
authors_data: dict[str, dict] = {}
# sec_uid -> author_url，用于把接口响应关联到正确的作者
secuid_to_author: dict[str, str] = {}
# 视频按 aweme_id 全局去重
seen_ids: set[str] = set()
# 当前正在抓取的作者（on_response 的兜底上下文）
current_author_url: str | None = None
# 指向当前作者本轮的 videos，便于滚动计数/日志
result_list: list = []
finished = asyncio.Event()


def log(msg: str) -> None:
    """统一调试输出，强制 flush 保证终端立刻可见。"""
    if DEBUG:
        print(f"[调试] {msg}", flush=True)


def is_recent_video(create_time: int) -> bool:
    """判断视频是否在最近 N 天内发布。"""
    if not create_time:
        return False
    now = datetime.now(timezone.utc)
    publish_time = datetime.fromtimestamp(create_time, tz=timezone.utc)
    return now - timedelta(days=RECENT_DAYS) <= publish_time <= now


def sec_uid_from_author_url(url: str) -> str:
    """从 https://www.douyin.com/user/<sec_uid> 中取出 sec_uid。"""
    parts = [p for p in urlsplit(url).path.split("/") if p]
    return parts[-1] if parts else ""


def new_author(author_url: str) -> dict:
    """构造一个作者对象，author_info 预留给昵称/头像/简介等字段。"""
    return {"author_url": author_url, "author_info": {}, "videos": []}


def get_author(author_url: str) -> dict:
    return authors_data.setdefault(author_url, new_author(author_url))


def register_author(author_url: str) -> None:
    """登记作者，并建立 sec_uid 索引。"""
    get_author(author_url)
    sec_uid = sec_uid_from_author_url(author_url)
    if sec_uid:
        secuid_to_author[sec_uid] = author_url


def update_author_info(author: dict, item: dict) -> None:
    """从作品里携带的 author 字段顺便补全作者信息（已存在的字段不覆盖）。"""
    a = item.get("author") or {}
    if not a:
        return
    info = author["author_info"]
    if not info.get("nickname") and a.get("nickname"):
        info["nickname"] = a["nickname"]
    if not info.get("signature") and a.get("signature"):
        info["signature"] = a["signature"]
    if not info.get("sec_uid"):
        info["sec_uid"] = a.get("sec_uid") or sec_uid_from_author_url(author["author_url"])
    if not info.get("avatar"):
        avatars = (a.get("avatar_thumb") or {}).get("url_list") or []
        if not avatars and isinstance(a.get("avatar"), str):
            avatars = [a["avatar"]]
        if avatars:
            info["avatar"] = avatars[0]


def load_existing_results() -> None:
    """加载已有结果，兼容旧的扁平视频列表结构，统一成作者结构。"""
    if not RESULT_FILE.exists():
        return
    try:
        raw = json.loads(RESULT_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"读取已有结果失败：{e}")
        return

    author_items: list[dict] = []
    if isinstance(raw, dict):
        author_items = raw.get("authors") or []
    elif isinstance(raw, list):
        # 旧结构：[{aweme_id, ..., author_url}, ...] -> 按 author_url 分组
        grouped: dict[str, list] = {}
        for video in raw:
            url = video.get("author_url")
            if not url:
                continue
            grouped.setdefault(url, []).append(
                {k: v for k, v in video.items() if k != "author_url"}
            )
        for url, videos in grouped.items():
            author_items.append({"author_url": url, "author_info": {}, "videos": videos})

    for author_item in author_items:
        url = author_item.get("author_url")
        if not url:
            continue
        register_author(url)
        author = get_author(url)
        for key, value in (author_item.get("author_info") or {}).items():
            if value and not author["author_info"].get(key):
                author["author_info"][key] = value
        for video in author_item.get("videos") or []:
            aweme_id = video.get("aweme_id")
            if not aweme_id:
                continue
            # 已保存的视频全部保留，避免下次运行时被 7 天窗口 progressively 清掉；
            # 7 天过滤只作用于新抓取的视频（见 on_response）。
            seen_ids.add(aweme_id)
            author["videos"].append(video)

    log(f"已加载已有结果：{len(authors_data)} 个作者，{len(seen_ids)} 条去重视频")


def load_author_profiles() -> None:
    """将 author_list.json 中的作者资料同步到抓取结果（已有字段不覆盖）。"""
    author_file = Path(__file__).with_name("author_list.json")
    if not author_file.exists():
        return
    try:
        raw = json.loads(author_file.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"读取作者资料失败：{e}")
        return
    if not isinstance(raw, list):
        return
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = item.get("author_url")
        if not url and item.get("sec_uid"):
            url = f"https://www.douyin.com/user/{item['sec_uid']}"
        if not url:
            continue
        info = get_author(url)["author_info"]
        for field in ("nickname", "douyin_id", "avatar", "signature"):
            value = item.get(field)
            if value and not info.get(field):
                info[field] = value
    log(f"已从 author_list.json 同步作者资料：{len(authors_data)} 个作者")


def save_results() -> None:
    """以作者为主体保存，每个作者抓完就增量落盘一次。"""
    output = {"authors": list(authors_data.values())}
    RESULT_FILE.write_text(
        json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    total = sum(len(a["videos"]) for a in authors_data.values())
    log(f"结果已保存到 {RESULT_FILE}（{len(authors_data)} 个作者，{total} 条视频）")


def load_cookies() -> list:
    if not COOKIE_FILE.exists():
        log(f"未找到本地 cookie 文件：{COOKIE_FILE}")
        return []
    try:
        cookies = json.loads(COOKIE_FILE.read_text(encoding="utf-8"))
        log(f"从 {COOKIE_FILE} 读取到 {len(cookies)} 条 cookie")
        return cookies
    except Exception as e:
        log(f"读取 cookie 失败：{e}")
        return []


def save_cookies(cookies: list) -> None:
    COOKIE_FILE.write_text(
        json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log(f"cookie 已保存到 {COOKIE_FILE}（共 {len(cookies)} 条）")


async def context_has_login(context) -> bool:
    """用登录态特征 cookie 判断是否已登录。"""
    cookies = await context.cookies()
    names = {c.get("name") for c in cookies}
    hit = names & {"sessionid", "sessionid_ss", "sid_guard", "sid_tt"}
    if hit:
        log(f"检测到登录态 cookie：{sorted(hit)}")
        return True
    log("未检测到登录态 cookie（sessionid / sid_guard 等）")
    return False


async def ensure_login(page: Page, context) -> None:
    """优先复用已保存的 cookie；没登录就打开浏览器让用户扫码。"""
    cookies = load_cookies()
    if cookies:
        await context.add_cookies(cookies)
        log(f"已通过 context.add_cookies() 注入 {len(cookies)} 条 cookie")

    log("打开抖音首页，检查登录状态...")
    await page.goto("https://www.douyin.com/", timeout=WAIT_TIMEOUT, wait_until="domcontentloaded")
    await page.wait_for_timeout(3000)

    if await context_has_login(context):
        log("已有登录态，跳过扫码")
        save_cookies(await context.cookies())
        return

    log("=" * 60)
    log("尚未登录：请在弹出的浏览器窗口里扫码登录抖音")
    log(f"登录成功后回到终端按【回车】继续（最多等待 {LOGIN_WAIT} 秒）")
    log("=" * 60)
    try:
        await asyncio.wait_for(asyncio.to_thread(input, ""), timeout=LOGIN_WAIT)
    except asyncio.TimeoutError:
        log("等待登录超时，程序退出")
        raise SystemExit(1)

    if not await context_has_login(context):
        log("按回车后仍未检测到登录 cookie，请确认是否真的登录成功")
        raise SystemExit(1)

    log("扫码登录成功")
    save_cookies(await context.cookies())


def author_url_from_response(response: Response) -> str | None:
    """优先用响应 URL 里的 sec_user_id 定位作者，避免读到被切换掉的全局上下文。"""
    try:
        query = parse_qs(urlsplit(response.url).query)
    except Exception:
        return None
    for key in ("sec_user_id", "sec_uid", "secUserId", "sec_uids"):
        values = query.get(key)
        if values and values[0] in secuid_to_author:
            return secuid_to_author[values[0]]
    return None


async def on_response(response: Response) -> None:
    """监听响应比监听 request 更稳，不需要在 request 回调里 await response。"""
    if "aweme/v1/web/aweme/post/" not in response.url:
        return

    # 先把响应关联到正确的作者，再处理数据
    author_url = author_url_from_response(response) or current_author_url
    if not author_url:
        log("收到作品接口响应，但无法确定所属作者，已忽略")
        return

    log(f"捕获作品接口 [{author_url[:60]}]：HTTP {response.status}")
    try:
        data = await response.json()
    except Exception as e:
        log(f"解析接口 JSON 失败：{e}")
        return

    status_code = data.get("status_code")
    if status_code != 0:
        log(
            f"接口返回异常 status_code={status_code}，可能被风控/需要验证。"
            f"响应片段：{str(data)[:200]}"
        )
        return

    aweme_list = data.get("aweme_list") or []
    log(f"本页 {len(aweme_list)} 条，has_more={data.get('has_more')}")

    author = get_author(author_url)

    for item in aweme_list:
        aweme_id = item.get("aweme_id")
        if not aweme_id or aweme_id in seen_ids:  # 滚动会重复返回，按 id 去重
            continue
        seen_ids.add(aweme_id)
        create_time = item.get("create_time", 0)
        # 过滤最近 7 天以外的视频
        if not is_recent_video(create_time):
            continue
        update_author_info(author, item)
        author["videos"].append(
            {
                "aweme_id": aweme_id,
                "desc": item.get("desc"),
                "create_time": item.get("create_time"),
                "cover": item.get("video", {}).get("cover", {}).get("url_list", []),
                "video_url": item.get("video", {}).get("play_addr", {}).get("url_list", []),
            }
        )
    log(f"累计去重后 {len(author['videos'])} 条")

    # 只让当前正在抓取的作者结束本轮滚动，避免上一个作者的迟到响应提前中断
    if not data.get("has_more", False) and author_url == current_author_url:
        log("has_more=False，作品已全部加载完毕")
        finished.set()


async def main() -> None:
    global current_author_url, result_list

    # 先加载已有数据，再开始增量抓取
    load_existing_results()
    load_author_profiles()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=HEADLESS)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 900},
        )
        page: Page = await context.new_page()
        page.on("response", on_response)

        try:
            # 先登录一次，共用 cookie
            await ensure_login(page, context)

            author_urls = list_all()
            if not author_urls:
                log("订阅列表为空，请先 python subscribe_list.py add 博主主页")

            for idx, url in enumerate(author_urls, 1):
                log(f"\n===== [{idx}/{len(author_urls)}] 开始抓取博主：{url} =====")
                # 切换作者时同步更新上下文，响应回调据此归属视频
                register_author(url)
                current_author_url = url
                result_list = get_author(url)["videos"]
                finished.clear()
                idle = 0
                last_count = len(result_list)

                log(f"打开博主主页：{url}")
                await page.goto(url, timeout=WAIT_TIMEOUT, wait_until="domcontentloaded")
                await page.wait_for_timeout(3000)
                log(f"页面标题：{await page.title()}")

                for i in range(1, MAX_SCROLL + 1):
                    if finished.is_set():
                        break
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await page.wait_for_timeout(int(SCROLL_INTERVAL * 1000))
                    log(f"第 {i}/{MAX_SCROLL} 次滚动，累计 {len(result_list)} 条")

                    if len(result_list) == last_count:
                        idle += 1
                        if idle >= IDLE_ROUNDS:
                            log(f"连续 {IDLE_ROUNDS} 次没有新数据，停止滚动")
                            break
                    else:
                        idle = 0
                    last_count = len(result_list)
                else:
                    log(f"达到最大滚动次数 {MAX_SCROLL}，停止滚动")

                # 本作者抓完先落盘，避免中途出错丢失已抓数据
                current_author_url = None
                log(f"博主抓取完成：{url}，共 {len(result_list)} 条")
                save_results()

                # 滚动过程中 cookie 会被刷新，每抓完一个博主存一次
                save_cookies(await context.cookies())
        except Exception as e:
            log(f"运行出错：{type(e).__name__}: {e}")
        finally:
            await browser.close()
            log("浏览器已关闭")

    # 兜底再保存一次
    save_results()

    log("===== 抓取结果 =====")
    if not any(a["videos"] for a in authors_data.values()):
        log("没有抓到数据。请检查：1) 链接是否正确 2) 是否已登录 3) 是否被风控拦截")
    else:
        for author in authors_data.values():
            log(f"{author['author_url']} -> {len(author['videos'])} 条")


if __name__ == "__main__":
    asyncio.run(main())
