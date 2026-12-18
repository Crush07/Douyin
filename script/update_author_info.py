
import asyncio
import json
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, Page

# ================= 配置 =================

BASE_DIR = Path(__file__).resolve().parent

COOKIE_FILE = BASE_DIR / "douyin_cookies.json"
AUTHOR_FILE = BASE_DIR / "author_list.json"
BACKUP_FILE = BASE_DIR / "author_list.json.bak"

HOME_URL = "https://www.douyin.com/"
WAIT_SECONDS = 2
RETRY_TIMES = 2

FIELDS = [
    "nickname",
    "douyin_id",
    "avatar",
    "signature"
]

# ========================================


def load_json(path):
    if not path.exists():
        return None

    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(data):
    with AUTHOR_FILE.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def normalize_author(author):
    """兼容旧版 URL 字符串格式。"""

    if isinstance(author, str):
        url = author
        sec_uid = urlsplit(url).path.rstrip("/").split("/")[-1]

        return {
            "author_url": f"https://www.douyin.com/user/{sec_uid}",
            "sec_uid": sec_uid,
            "nickname": "",
            "douyin_id": "",
            "avatar": "",
            "signature": ""
        }

    url = author.get("author_url", "")
    sec_uid = author.get("sec_uid", "")

    if not sec_uid and url:
        sec_uid = urlsplit(url).path.rstrip("/").split("/")[-1]

    if not url and sec_uid:
        url = f"https://www.douyin.com/user/{sec_uid}"

    result = {
        "author_url": url,
        "sec_uid": sec_uid
    }

    for field in FIELDS:
        result[field] = author.get(field, "") or ""

    return result


async def extract_author_info(page: Page, expected_sec_uid: str) -> dict:
    """从当前作者主页提取作者资料。"""

    result = {
        "nickname": "",
        "douyin_id": "",
        "avatar": "",
        "signature": ""
    }

    # 1. 从页面初始化 JSON 中提取
    try:
        data = await page.evaluate("""
        (expectedSecUid) => {
            const candidates = [];

            function getAvatar(user) {
                const keys = [
                    "avatar_larger",
                    "avatar_medium",
                    "avatar_thumb",
                    "avatar"
                ];

                for (const key of keys) {
                    const value = user[key];

                    if (!value) continue;

                    if (typeof value === "string") {
                        return value;
                    }

                    if (Array.isArray(value.url_list) &&
                        value.url_list.length) {
                        return value.url_list[0];
                    }

                    if (value.url) return value.url;
                }

                return "";
            }

            function walk(obj, depth = 0) {
                if (!obj || typeof obj !== "object" || depth > 25) {
                    return;
                }

                if (Array.isArray(obj)) {
                    for (const item of obj) {
                        walk(item, depth + 1);
                    }
                    return;
                }

                const nickname = obj.nickname || obj.nick_name || "";
                const secUid = String(obj.sec_uid || "");

                // 必须与当前作者的 sec_uid 一致
                if (
                    nickname &&
                    secUid === expectedSecUid
                ) {
                    candidates.push({
                        nickname: String(nickname),
                        douyin_id: String(
                            obj.unique_id || obj.short_id || ""
                        ),
                        avatar: getAvatar(obj),
                        signature: String(
                            obj.signature || obj.bio || ""
                        )
                    });
                }

                for (const value of Object.values(obj)) {
                    if (value && typeof value === "object") {
                        walk(value, depth + 1);
                    }
                }
            }

            for (const script of document.scripts) {
                const content = script.textContent?.trim();

                if (
                    !content ||
                    (!content.startsWith("{") &&
                     !content.startsWith("["))
                ) {
                    continue;
                }

                try {
                    walk(JSON.parse(content));
                } catch (e) {
                    // 忽略非 JSON 脚本
                }
            }

            candidates.sort((a, b) => {
                const score = x =>
                    Object.values(x).filter(Boolean).length;

                return score(b) - score(a);
            });

            return candidates[0] || {};
        }
        """, expected_sec_uid)

        if isinstance(data, dict):
            for field in FIELDS:
                result[field] = data.get(field) or ""

    except Exception as e:
        print(f"  JSON 提取失败：{e}")

    # 2. DOM 补充
    try:
        dom_data = await page.evaluate("""
        () => {
            const text = document.body?.innerText || "";

            // 昵称
            const nicknameSelectors = [
                '[data-e2e="user-info"] h1',
                '[data-e2e="user-info"] [class*="nickname"]',
                'h1[class*="nickname"]'
            ];

            let nickname = "";

            for (const selector of nicknameSelectors) {
                const el = document.querySelector(selector);
                if (el?.innerText?.trim()) {
                    nickname = el.innerText.trim();
                    break;
                }
            }

            const idMatch = text.match(
                /抖音号\\s*[：:]\\s*([a-zA-Z0-9_.-]+)/
            );

            // 简介通常位于作者资料区域
            const signatureSelectors = [
                '[data-e2e="user-info"] [class*="signature"]',
                '[class*="user-signature"]',
                '[class*="signature"]'
            ];

            let signature = "";

            for (const selector of signatureSelectors) {
                const el = document.querySelector(selector);
                if (el?.innerText?.trim()) {
                    signature = el.innerText.trim();
                    break;
                }
            }

            return {
                nickname,
                douyin_id: idMatch ? idMatch[1] : "",
                signature
            };
        }
        """)

        for field in FIELDS:
            if not result[field]:
                result[field] = dom_data.get(field, "")

    except Exception as e:
        print(f"  DOM 提取失败：{e}")

    # 3. 头像补充：排除当前登录用户（/user/self）的头像
    try:
        locator = page.locator('[data-e2e="live-avatar"] img')

        for i in range(await locator.count()):
            img = locator.nth(i)

            # 判断最近的父级 <a> 是否为当前登录用户
            parent_href = ""
            parent_link = img.locator("xpath=ancestor::a[1]")
            if await parent_link.count() > 0:
                parent_href = await parent_link.get_attribute("href") or ""

            if parent_href.rstrip("/") == "/user/self":
                continue

            src = (
                await img.get_attribute("src")
                or await img.get_attribute("data-src")
                or await img.get_attribute("data-original")
            )
            if src and src.startswith("http"):
                result["avatar"] = src
                break

    except Exception as e:
        print(f"  头像提取失败：{e}")

    return result


def update_author(author, info):
    """只用非空的新数据更新作者资料。"""

    changed = []

    for field in FIELDS:
        new_value = info.get(field)

        if new_value and author.get(field) != new_value:
            author[field] = new_value
            changed.append(field)

    return changed


async def main():
    if not AUTHOR_FILE.exists():
        print(f"❌ 找不到文件：{AUTHOR_FILE}")
        return

    authors = load_json(AUTHOR_FILE)

    if not isinstance(authors, list):
        print("❌ author_list.json 必须是数组")
        return

    # 兼容旧格式
    authors = [normalize_author(item) for item in authors]

    # 按 sec_uid 去重
    unique_authors = {}

    for author in authors:
        sec_uid = author.get("sec_uid")

        if not sec_uid:
            print(f"⚠️ 跳过无效作者：{author}")
            continue

        if sec_uid not in unique_authors:
            unique_authors[sec_uid] = author
        else:
            # 合并重复作者数据
            existing = unique_authors[sec_uid]

            for field in FIELDS:
                if not existing.get(field) and author.get(field):
                    existing[field] = author[field]

    authors = list(unique_authors.values())

    # 修改前备份
    shutil.copy2(AUTHOR_FILE, BACKUP_FILE)
    print(f"📦 已备份原文件：{BACKUP_FILE}")

    cookies = load_json(COOKIE_FILE)

    if not cookies:
        print("❌ Cookie 文件不存在或为空")
        return

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=False)

        context = await browser.new_context()
        await context.add_cookies(cookies)

        page = await context.new_page()

        # 检查登录态
        await page.goto(HOME_URL, wait_until="domcontentloaded")

        cookie_names = {
            c.get("name") for c in await context.cookies()
        }

        if not cookie_names.intersection({
            "sessionid",
            "sessionid_ss",
            "sid_guard",
            "sid_tt"
        }):
            print("⚠️ 未检测到登录 Cookie，请手动登录")

            await asyncio.to_thread(
                input,
                "登录完成后按回车继续 > "
            )

            new_cookies = await context.cookies()

            COOKIE_FILE.write_text(
                json.dumps(
                    new_cookies,
                    ensure_ascii=False,
                    indent=2
                ),
                encoding="utf-8"
            )

        total = len(authors)
        success = 0
        failed = 0

        try:
            for index, author in enumerate(authors, 1):
                url = author["author_url"]
                sec_uid = author["sec_uid"]

                print(f"\n[{index}/{total}] 正在处理：{url}")

                if not url:
                    failed += 1
                    continue

                info = None

                for attempt in range(1, RETRY_TIMES + 1):
                    try:
                        await page.goto(
                            url,
                            wait_until="domcontentloaded",
                            timeout=30000
                        )

                        await page.wait_for_timeout(
                            int(WAIT_SECONDS * 1000)
                        )

                        info = await extract_author_info(
                            page,
                            sec_uid
                        )

                        if any(info.values()):
                            break

                        print(
                            f"  ⚠️ 未提取到资料，"
                            f"重试 {attempt}/{RETRY_TIMES}"
                        )

                    except Exception as e:
                        print(f"  ❌ 页面访问失败：{e}")

                    if attempt < RETRY_TIMES:
                        await asyncio.sleep(2)

                if info and any(info.values()):
                    changed = update_author(author, info)

                    if changed:
                        print(f"  ✅ 更新字段：{', '.join(changed)}")
                    else:
                        print("  ✅ 资料无需更新")

                    success += 1
                else:
                    print("  ❌ 未获取到作者资料，保留旧数据")
                    failed += 1

                # 每处理一个作者就保存一次
                save_json(authors)

                print(
                    f"  昵称：{author.get('nickname') or '未获取'}"
                )
                print(
                    f"  抖音号：{author.get('douyin_id') or '未获取'}"
                )
                print(
                    f"  头像：{'已获取' if author.get('avatar') else '未获取'}"
                )
                print(
                    f"  简介：{author.get('signature') or '未获取'}"
                )

                # 控制访问频率
                await asyncio.sleep(1.5)

        finally:
            save_json(authors)
            await browser.close()

        print("\n========== 采集完成 ==========")
        print(f"作者总数：{total}")
        print(f"处理成功：{success}")
        print(f"处理失败：{failed}")
        print(f"数据文件：{AUTHOR_FILE}")
        print(f"备份文件：{BACKUP_FILE}")
        print("===============================")


if __name__ == "__main__":
    asyncio.run(main())
