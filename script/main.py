import asyncio
import json
import re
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

# 弹幕采集
MAX_DANMAKU_SCROLL = 500      # 防止弹窗异常导致无限滚动
DANMAKU_IDLE_ROUNDS = 3       # 连续 N 轮无新弹幕且已到底才结束
DANMAKU_SCROLL_INTERVAL = 1.0  # 每轮滚动后的等待秒数
DANMAKU_TIME_SELECTOR = "div.jpnUVawc"     # 弹幕时间列的 class
DANMAKU_CONTENT_SELECTOR = "div.erMWrDbp"  # 弹幕内容列的 class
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
# 弹幕采集期间屏蔽作品接口监听，避免视频详情页的响应污染作品列表
collecting_danmaku = False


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
            if video.get("danmaku_collected") is True and not video.get("danmaku_status"):
                # 兼容旧数据：历史上采集成功的记录没有 danmaku_status 字段
                video["danmaku_status"] = "collected"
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
    if collecting_danmaku:
        # 弹幕阶段会进入作品详情页，这里的接口响应与作者作品列表无关
        return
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
                # 弹幕默认为未采集，失败时保持 false 以便下次续采
                "danmaku": [],
                "danmaku_count": 0,
                "danmaku_collected": False,
                # pending / collected / unavailable / failed
                "danmaku_status": "pending",
            }
        )
    log(f"累计去重后 {len(author['videos'])} 条")

    # 只让当前正在抓取的作者结束本轮滚动，避免上一个作者的迟到响应提前中断
    if not data.get("has_more", False) and author_url == current_author_url:
        log("has_more=False，作品已全部加载完毕")
        finished.set()


async def extract_danmaku_from_dialog(dialog) -> list[dict]:
    """提取弹幕时间和内容，不采集第三列互动信息。"""
    uls = dialog.locator("ul")
    ul_count = await uls.count()
    if ul_count != 1:
        # 抖音 DOM 更新后可能误采到别的列表，宁可失败也不写错数据
        raise RuntimeError(f"弹幕弹窗 ul 数量异常: {ul_count}")

    ul = uls.first
    li_count = await ul.locator("li").count()
    if li_count == 0:
        return []

    rows = await ul.evaluate(
        """
        (ul, [timeSelector, contentSelector]) => {
            return Array.from(ul.querySelectorAll('li')).map(li => {
                const timeEl = li.querySelector(`:scope > ${timeSelector}`);
                const contentEl = li.querySelector(`:scope > ${contentSelector}`);
                return {
                    time: timeEl ? (timeEl.innerText || '').trim() : '',
                    content: contentEl ? (contentEl.innerText || '').trim() : '',
                };
            });
        }
        """,
        [DANMAKU_TIME_SELECTOR, DANMAKU_CONTENT_SELECTOR],
    )

    result: list[dict] = []
    for row in rows:
        if not row["time"] or not row["content"]:
            continue
        result.append({"time": row["time"], "content": row["content"]})

    if not result:
        raise RuntimeError(
            f"弹幕 DOM 结构可能已变化：{li_count} 个 li 均未提取到时间和内容"
        )
    return result


async def scroll_danmaku_dialog(dialog) -> dict:
    """滚动弹幕弹窗内部真正可滚动的容器，而不是整个页面。"""
    return await dialog.evaluate(
        """
        dialog => {
            const ul = dialog.querySelector('ul');
            const elements = [dialog, ...dialog.querySelectorAll('*')];
            // 只在弹幕列表自身及其祖先中找，避免误滚动弹窗里的其他区域
            const candidates = elements.filter(el => {
                if (ul && !el.contains(ul)) return false;
                return el.scrollHeight > el.clientHeight + 5;
            });
            const overflowRank = el =>
                ['auto', 'scroll'].includes(getComputedStyle(el).overflowY) ? 1 : 0;
            // overflow: auto/scroll 优先，其次选择内容高度最大的容器
            candidates.sort((a, b) => {
                const rank = overflowRank(b) - overflowRank(a);
                return rank !== 0 ? rank : b.scrollHeight - a.scrollHeight;
            });
            const target = candidates[0] || dialog;

            target.scrollTo({
                top: target.scrollHeight,
                behavior: 'instant'
            });
            return {
                scrollTop: target.scrollTop,
                scrollHeight: target.scrollHeight,
                clientHeight: target.clientHeight,
                atBottom:
                    target.scrollTop + target.clientHeight >=
                    target.scrollHeight - 5,
            };
        }
        """
    )


async def diagnose_danmaku_container(page: Page) -> dict:
    """完整诊断弹幕容器内部的交互元素。"""
    diagnostic = await page.evaluate(
        """
        () => {
            const container = document.querySelector(
                '[data-e2e="danmaku-container"]'
            );
            if (!container) {
                return { found: false };
            }
            return {
                found: true,
                html: container.outerHTML,
                elements: Array.from(
                    container.querySelectorAll('*')
                ).map((el, index) => {
                    const rect = el.getBoundingClientRect();
                    const style = getComputedStyle(el);
                    return {
                        index,
                        tag: el.tagName,
                        className: el.className,
                        text: (el.innerText || '').trim(),
                        title: el.getAttribute('title'),
                        ariaLabel: el.getAttribute('aria-label'),
                        ariaDescribedby: el.getAttribute('aria-describedby'),
                        dataPopupid: el.getAttribute('data-popupid'),
                        role: el.getAttribute('role'),
                        tabindex: el.getAttribute('tabindex'),
                        display: style.display,
                        visibility: style.visibility,
                        width: rect.width,
                        height: rect.height,
                        html: el.outerHTML.slice(0, 1000)
                    };
                })
            };
        }
        """
    )
    log(
        "弹幕容器完整诊断："
        + json.dumps(diagnostic, ensure_ascii=False, indent=2)
    )
    return diagnostic


async def diagnose_danmaku_hover(page: Page):
    """逐个悬浮弹幕容器中的交互元素，观察 Tooltip。"""
    container = page.locator('[data-e2e="danmaku-container"]')
    targets = container.locator('[tabindex], [role="button"], button')
    count = await targets.count()
    log(f"弹幕交互元素数量：{count}")
    for i in range(count):
        target = targets.nth(i)
        try:
            if not await target.is_visible():
                continue
            outer_html = await target.evaluate("el => el.outerHTML")
            log(f"尝试悬浮元素[{i}]：{outer_html[:500]}")
            await target.hover(timeout=3000)
            await page.wait_for_timeout(800)
            tooltip = await page.evaluate(
                """
                () => Array.from(
                    document.querySelectorAll(
                        '[role="tooltip"], [data-popupid]'
                    )
                ).filter(el => {
                    const s = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return s.display !== 'none'
                        && s.visibility !== 'hidden'
                        && r.width > 0
                        && r.height > 0;
                }).map(el => ({
                    text: (el.innerText || '').trim(),
                    html: el.outerHTML.slice(0, 1000)
                }))
                """
            )
            log(
                f"悬浮元素[{i}]后的 Tooltip："
                + json.dumps(tooltip, ensure_ascii=False)
            )
        except Exception as e:
            log(f"悬浮元素[{i}]失败：{e}")


async def open_danmaku_dialog(page: Page):
    """打开弹幕设置面板并进入弹幕列表，返回弹幕弹窗 locator。"""
    container = page.locator('[data-e2e="danmaku-container"]')
    # 先等 DOM 节点出现，不要求立即可见
    await container.first.wait_for(state="attached", timeout=20000)
    # attached 不代表可交互，点击前仍要求容器真实可见
    await container.first.wait_for(state="visible", timeout=10000)

    # 弹幕设置入口是容器内第二个「弹」图标：它没有 aria/tabindex，
    # 只能按结构定位（class 是动态哈希，仅作首选，失效时退回层级结构）
    panel = page.locator(".danmu-setting-box")
    if not await panel.is_visible():
        settings_icon = container.first.locator(".GxFEyIfr")
        if await settings_icon.count() == 0:
            settings_icon = container.first.locator("xpath=./div/div[2]")
        await settings_icon.first.click(timeout=5000)
    await panel.wait_for(state="visible", timeout=5000)
    log("弹幕设置面板已打开")

    # 「弹幕列表」文本只在设置面板打开后才会挂载到 DOM
    entry = panel.get_by_text("弹幕列表", exact=True)
    if await entry.count() == 0:
        entry = panel.locator(".getvfC08").last
    await entry.first.click(timeout=5000)
    log("已点击「弹幕列表」")

    dialog = page.locator('[role="dialog"]:visible').filter(has=page.locator("ul")).last
    await dialog.wait_for(state="visible", timeout=10000)
    # 只等第一个 ul 出现，数量是否唯一交给 extract 时严格校验
    await dialog.locator("ul").first.wait_for(state="attached", timeout=10000)
    return dialog


async def collect_danmaku(page: Page, video: dict) -> list[dict]:
    """打开弹幕列表，边滚动边保存，直到到底且连续无新弹幕。"""
    expected_id = str(video.get("aweme_id") or "")
    dialog = await open_danmaku_dialog(page)

    # 接着上次未完成的部分继续采，按 (时间, 内容) 去重
    all_danmaku: list[dict] = list(video.get("danmaku") or [])
    seen: set[tuple] = {(d.get("time"), d.get("content")) for d in all_danmaku}
    idle = 0

    for round_no in range(1, MAX_DANMAKU_SCROLL + 1):
        # 每轮先确认页面仍停留在目标作品，防止 SPA 自动切换后采到别的作品弹幕
        current_id = aweme_id_from_url(page.url)
        if expected_id and current_id and current_id != expected_id:
            raise RuntimeError(
                f"页面已切换到其他作品：期望 {expected_id}，当前 {current_id}"
            )
        current = await extract_danmaku_from_dialog(dialog)
        new_count = 0
        for item in current:
            key = (item["time"], item["content"])
            if key in seen:
                continue
            seen.add(key)
            all_danmaku.append(item)
            new_count += 1

        if new_count:
            # 每轮有新弹幕就增量落盘，浏览器中途退出也不丢已采数据
            video["danmaku"] = all_danmaku
            video["danmaku_count"] = len(all_danmaku)
            video["danmaku_collected"] = False
            save_results()
            idle = 0
        else:
            idle += 1

        scroll = await scroll_danmaku_dialog(dialog)
        log(
            f"弹幕第 {round_no} 轮：新增 {new_count}，累计 {len(all_danmaku)}，"
            f"atBottom={scroll['atBottom']} "
            f"({scroll['scrollTop'] + scroll['clientHeight']}/{scroll['scrollHeight']})"
        )

        if scroll["atBottom"] and idle >= DANMAKU_IDLE_ROUNDS:
            # 到底且连续多轮没有新数据，视为完整采集（空弹幕也走这里）
            log(f"弹幕已到底，连续 {DANMAKU_IDLE_ROUNDS} 轮无新数据，采集完成")
            break

        await page.wait_for_timeout(int(DANMAKU_SCROLL_INTERVAL * 1000))
    else:
        raise RuntimeError(
            f"达到最大滚动次数 {MAX_DANMAKU_SCROLL}，弹幕可能未加载完整"
        )

    video["danmaku"] = all_danmaku
    video["danmaku_count"] = len(all_danmaku)
    return all_danmaku


def is_valid_video(video: dict) -> bool:
    """判断作品是否包含有效的视频播放地址。"""
    video_urls = video.get("video_url") or []
    return any(
        isinstance(url, str)
        and url.startswith("https://www.douyin.com/aweme/v1/play/")
        for url in video_urls
    )


# 作品下架/不存在的提示文案，合并成一次可见性检测，避免多次超时等待
UNAVAILABLE_TEXT_PATTERN = re.compile(
    r"你要观看的视频不存在|视频不存在|作品不存在|视频已删除|作品已删除"
)


def aweme_id_from_url(url: str) -> str:
    """从作品页 URL 解析 aweme_id，兼容 /video/<id> 与 modal_id 参数。"""
    try:
        parts = urlsplit(url)
    except Exception:
        return ""
    path_parts = [p for p in parts.path.split("/") if p]
    for index, part in enumerate(path_parts):
        if part == "video" and index + 1 < len(path_parts):
            return path_parts[index + 1]
    query = parse_qs(parts.query)
    for key in ("modal_id", "aweme_id"):
        values = query.get(key)
        if values:
            return values[0]
    return ""


async def is_video_unavailable(page: Page) -> bool:
    """检测抖音作品是否已经下架或不存在。"""
    try:
        message = page.get_by_text(UNAVAILABLE_TEXT_PATTERN).first
        await message.wait_for(state="visible", timeout=2500)
    except Exception:
        return False
    log("检测到作品不存在提示，判定作品已下架")
    return True


async def reset_video_page(page: Page) -> None:
    """清空当前作品页面，防止停留在相关推荐或自动播放页面。"""
    try:
        await page.goto("about:blank", wait_until="domcontentloaded", timeout=10000)
        log("已清空当前作品页面，阻止继续停留在相关推荐页面")
    except Exception as e:
        log(f"页面归位失败：{e}")


async def collect_video_danmaku(page: Page, video: dict) -> bool:
    """进入指定作品详情页并采集弹幕；失败时保留 danmaku_collected=False。"""
    aweme_id = str(video.get("aweme_id") or "")
    if not aweme_id:
        return False

    video_url = f"https://www.douyin.com/video/{aweme_id}"
    try:
        log(f"开始采集作品弹幕: {aweme_id}")
        # 直接用作品 URL 进入，避免作者主页滚动后卡片定位器失效
        await page.goto(video_url, wait_until="domcontentloaded", timeout=WAIT_TIMEOUT)
        # 等待页面主体加载
        await page.locator("body").wait_for(state="visible", timeout=10000)

        # 1. 进入页面后先检测下架提示，避免白等弹幕容器
        if await is_video_unavailable(page):
            video["danmaku_status"] = "unavailable"
            video["danmaku_collected"] = False
            save_results()
            log(f"作品已下架或不存在，跳过弹幕采集: {aweme_id}")
            await reset_video_page(page)
            return False

        # 2. 校验当前页面仍是目标作品，防止自动跳转到相关推荐
        current_id = aweme_id_from_url(page.url)
        if current_id and current_id != aweme_id:
            raise RuntimeError(
                f"页面已跳转到其他作品：期望 {aweme_id}，当前 {current_id}"
            )

        # 3. 等待弹幕容器挂载到 DOM，最多 20 秒
        container = page.locator('[data-e2e="danmaku-container"]')
        await container.first.wait_for(state="attached", timeout=20000)
        await page.wait_for_timeout(3000)

        # 4. 再次检测，防止页面加载期间出现下架提示
        if await is_video_unavailable(page):
            video["danmaku_status"] = "unavailable"
            video["danmaku_collected"] = False
            save_results()
            log(f"加载过程中作品变为不可用: {aweme_id}")
            await reset_video_page(page)
            return False

        # 5. 采集弹幕
        await diagnose_danmaku_container(page)
        danmaku = await collect_danmaku(page, video)

        # 6. 采集结束后再次确认作品未被切换
        current_id = aweme_id_from_url(page.url)
        if current_id and current_id != aweme_id:
            raise RuntimeError(
                f"采集结束时页面已切换到其他作品：期望 {aweme_id}，当前 {current_id}"
            )

        # 7. 标记采集成功
        video["danmaku"] = danmaku
        video["danmaku_count"] = len(danmaku)
        video["danmaku_collected"] = True
        video["danmaku_status"] = "collected"
        save_results()
        log(f"作品弹幕采集完成：{aweme_id}，共 {len(danmaku)} 条")
        return True
    except Exception as e:
        video["danmaku_collected"] = False
        video["danmaku_status"] = "failed"
        video["danmaku_count"] = len(video.get("danmaku") or [])
        log(f"作品弹幕采集失败：{aweme_id}：{type(e).__name__}: {e}")
        log(f"当前 URL: {page.url}")
        try:
            screenshot_path = f"debug_danmaku_{aweme_id}.png"
            await page.screenshot(path=screenshot_path, full_page=False)
            log(f"已保存失败截图: {screenshot_path}")
        except Exception as debug_error:
            log(f"截图失败: {debug_error}")
        # 失败后也清空页面，避免下一轮误操作
        await reset_video_page(page)
        save_results()
        return False


async def main() -> None:
    global current_author_url, result_list, collecting_danmaku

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

                # ================================
                # 第二阶段：遍历作品采集弹幕
                # ================================
                collecting_danmaku = True
                try:
                    # 只保留具有指定视频播放地址的作品
                    video_list = [
                        video for video in result_list
                        if is_valid_video(video)
                    ]
                    total = len(video_list)
                    log(
                        f"当前作者作品：{len(result_list)} 条，"
                        f"符合视频播放地址条件：{total} 条，"
                        f"过滤：{len(result_list) - total} 条"
                    )
                    for index, video in enumerate(video_list, 1):
                        aweme_id = str(video.get("aweme_id") or "")
                        if not aweme_id:
                            continue
                        # 已完成或确认下架的作品直接跳过，实现断点续采
                        status = video.get("danmaku_status")
                        if video.get("danmaku_collected") is True or status in (
                            "collected",
                            "unavailable",
                        ):
                            log(
                                f"[{index}/{total}] 已处理，跳过: "
                                f"{aweme_id}，状态={status}"
                            )
                            continue
                        log(f"[{index}/{total}] 开始处理作品: {aweme_id}")
                        await collect_video_danmaku(page, video)
                        # 控制访问频率
                        await page.wait_for_timeout(1500)
                finally:
                    collecting_danmaku = False
                log(f"作者作品弹幕采集阶段结束: {url}")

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
