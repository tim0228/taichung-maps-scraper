"""台中五期與七期重劃區 Google Maps 商家與官網 Email 爬蟲核心模組（已修補卡死與斷線漏洞）。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import os
import random
import re
import time
import urllib.parse
import urllib3
import pandas as pd
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

WEBSITE_HARD_TIMEOUT_SEC = 15.0
WEBSITE_INNER_BUDGET_SEC = 14.0
MAX_HTML_BYTES = 512 * 1024  # 512 KB 上限，防止大檔案或無限串流卡死
MAX_REDIRECTS = 5

SKIP_URL_EXTENSIONS = (
    ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".avif",
    ".css", ".js", ".woff", ".woff2", ".ttf", ".eot",
    ".zip", ".rar", ".7z", ".tar", ".gz",
    ".mp4", ".mp3", ".avi", ".mov", ".wmv", ".flv", ".mkv",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".exe", ".dmg", ".apk",
)
IGNORE_EMAIL_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".avif",
    ".css", ".js", ".woff", ".woff2", ".ttf", ".eot", ".pdf", ".mp4",
)
IGNORE_DOMAINS = (
    "sentry.io", "wixpress.com", "example.com", "domain.com", "email.com",
    "yourdomain.com", "yoursite.com", "w3.org", "schema.org", "googleapis.com",
    "googletagmanager.com", "facebook.com", "instagram.com",
)
SKIP_SCRAPE_SITES = (
    "facebook.com", "instagram.com", "line.me", "lin.ee",
    "youtube.com", "threads.net", "tiktok.com", "shopee.tw", "ubereats.com",
    "foodpanda.com.tw", "maps.google.com", "goo.gl",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")


def load_checkpoint(checkpoint_csv, columns):
    """從 CSV 讀取既有進度，補齊缺少欄位。"""
    if os.path.exists(checkpoint_csv) and os.path.getsize(checkpoint_csv) > 0:
        try:
            df = pd.read_csv(checkpoint_csv, dtype=str).fillna("")
            for col in columns:
                if col not in df.columns:
                    df[col] = ""
            records = df[columns].to_dict("records")
            print(f"📂 已讀取雲端備份：目前已有 {len(records)} 筆商家資料")
            return records
        except Exception as e:
            print(f"⚠️ 讀取舊備份失敗（將重新建立）：{e}")
    return []


def save_checkpoint(records, checkpoint_csv, columns):
    """使用暫存檔替換寫入，並針對雲端硬碟 FUSE 偶發 I/O 異常做重試保護。"""
    if not records:
        return
    df = pd.DataFrame(records, columns=columns)
    tmp_csv = checkpoint_csv + ".tmp"
    for attempt in range(3):
        try:
            df.to_csv(tmp_csv, index=False, encoding="utf-8-sig")
            os.replace(tmp_csv, checkpoint_csv)
            return
        except Exception:
            try:
                df.to_csv(checkpoint_csv, index=False, encoding="utf-8-sig")
                return
            except Exception as e:
                if attempt == 2:
                    print(f"⚠️ 備份寫入失敗：{e}")
                else:
                    time.sleep(1.0)


def load_done_queries(done_queries_txt):
    """讀取已完成關鍵字集合。"""
    if os.path.exists(done_queries_txt):
        try:
            with open(done_queries_txt, "r", encoding="utf-8") as f:
                return set(line.strip() for line in f if line.strip())
        except Exception:
            pass
    return set()


def mark_query_done(query, done_queries_txt):
    """將完成之關鍵字附加寫入紀錄檔（含重試保護）。"""
    for attempt in range(3):
        try:
            with open(done_queries_txt, "a", encoding="utf-8") as f:
                f.write(query + "\n")
            return
        except Exception:
            if attempt < 2:
                time.sleep(0.5)


def parse_emails_from_html(html_text):
    """從 HTML 或純文字中擷取並過濾有效公開 Email。"""
    if not html_text:
        return set()
    cleaned_text = urllib.parse.unquote(html_text)
    raw_emails = set(EMAIL_REGEX.findall(cleaned_text))
    valid_emails = set()
    for email in raw_emails:
        email = email.strip(".,;:!?\"'<>()[]{}").lstrip("%")
        # 過濾開頭誤黏的 URL 編碼 hex 前綴（例如 20info@ / 3dinfo@）
        if re.match(r"^(20|3d)[a-zA-Z]", email, re.IGNORECASE):
            email = email[2:]
        lower_e = email.lower()
        if "@" not in lower_e or len(lower_e) > 120:
            continue
        local_part, domain_part = lower_e.split("@", 1)
        if not local_part or "." not in domain_part:
            continue
        if lower_e.endswith(IGNORE_EMAIL_EXTENSIONS):
            continue
        if any(dom in lower_e for dom in IGNORE_DOMAINS):
            continue
        # 排除純數字版本號或看起來像圖片寬高的偽信箱（如 icon@2x.png）
        if re.match(r"^\d+x\.", domain_part):
            continue
        valid_emails.add(email)
    return valid_emails


def _is_skippable_url(url):
    if not url or not url.lower().startswith(("http://", "https://")):
        return True
    lower = url.lower()
    if any(site in lower for site in SKIP_SCRAPE_SITES):
        return True
    parsed_path = urllib.parse.urlparse(lower).path
    if any(parsed_path.endswith(ext) for ext in SKIP_URL_EXTENSIONS):
        return True
    return False


def _decode_bytes_fast(raw_bytes, header_encoding=None):
    """快速解碼網頁內容，避免 apparent_encoding 在大檔案上卡住。"""
    encodings = []
    if header_encoding and header_encoding.lower() not in ("iso-8859-1", "latin-1"):
        encodings.append(header_encoding)
    encodings.extend(["utf-8", "cp950", "big5", "gbk"])
    for enc in encodings:
        try:
            return raw_bytes.decode(enc)
        except Exception:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _fetch_html_with_deadline(session, url, deadline):
    """在嚴格截止時間內串流下載網頁 HTML（上限 512 KB）。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        return ""

    connect_t = min(4.0, remaining)
    read_t = min(4.5, remaining)
    with session.get(
        url,
        headers=HEADERS,
        timeout=(connect_t, read_t),
        verify=False,
        stream=True,
        allow_redirects=True,
    ) as resp:
        content_type = resp.headers.get("Content-Type", "").lower()
        if content_type and "text/html" not in content_type and "text/plain" not in content_type:
            return ""

        chunks = []
        total_bytes = 0
        for chunk in resp.iter_content(chunk_size=16384):
            if time.monotonic() >= deadline:
                break
            if not chunk:
                continue
            chunks.append(chunk)
            total_bytes += len(chunk)
            if total_bytes >= MAX_HTML_BYTES:
                break

        if not chunks:
            return ""
        raw_bytes = b"".join(chunks)
        return _decode_bytes_fast(raw_bytes, resp.encoding)


def _scrape_emails_with_status(url, max_seconds=WEBSITE_INNER_BUDGET_SEC):
    """即時造訪商家官網首頁與聯絡頁面撈取公開 Email，回傳 (email_str, timed_out)。"""
    if _is_skippable_url(url):
        return "", False

    deadline = time.monotonic() + max_seconds
    found_emails = set()
    timed_out = False

    try:
        with requests.Session() as sess:
            sess.max_redirects = MAX_REDIRECTS
            try:
                html = _fetch_html_with_deadline(sess, url, deadline)
            except requests.Timeout:
                return "", True

            if time.monotonic() >= deadline:
                timed_out = True
            if not html:
                return "", timed_out

            found_emails.update(parse_emails_from_html(html))
            if time.monotonic() >= deadline:
                return ", ".join(sorted(found_emails)), True

            soup = BeautifulSoup(html, "html.parser")
            contact_links = []

            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                text = a.get_text(strip=True).lower()
                if href.lower().startswith("mailto:"):
                    mail = urllib.parse.unquote(href[7:].split("?")[0].strip())
                    found_emails.update(parse_emails_from_html(mail))
                if any(k in href.lower() or k in text for k in ["contact", "about", "聯絡", "聯繫", "關於"]):
                    full_link = urllib.parse.urljoin(url, href)
                    if not _is_skippable_url(full_link) and full_link != url:
                        contact_links.append(full_link)

            if not found_emails and contact_links and (deadline - time.monotonic()) > 0.5:
                for link in list(dict.fromkeys(contact_links))[:2]:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    try:
                        sub_html = _fetch_html_with_deadline(sess, link, deadline)
                        if time.monotonic() >= deadline:
                            timed_out = True
                        if not sub_html:
                            continue
                        found_emails.update(parse_emails_from_html(sub_html))
                        if found_emails:
                            break
                    except requests.Timeout:
                        timed_out = True
                        continue
                    except Exception:
                        continue
    except Exception:
        pass

    return ", ".join(sorted(found_emails)), timed_out


def scrape_emails_from_website(url, max_seconds=WEBSITE_INNER_BUDGET_SEC):
    """即時造訪商家官網首頁與聯絡頁面撈取公開 Email（嚴格限制總耗時與大小）。"""
    email, _ = _scrape_emails_with_status(url, max_seconds=max_seconds)
    return email


def scrape_website_with_hard_timeout(url, timeout_sec=WEBSITE_HARD_TIMEOUT_SEC):
    """同步環境下的強制 15 秒外層逾時包裝，防止 DNS 或底層卡死。"""
    if _is_skippable_url(url):
        return "", False

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_scrape_emails_with_status, url, max(1.0, timeout_sec - 1.0))
    try:
        result, inner_timed_out = future.result(timeout=timeout_sec)
        executor.shutdown(wait=False)
        return result, inner_timed_out
    except FuturesTimeoutError:
        future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        return "", True
    except Exception:
        executor.shutdown(wait=False)
        return "", False


def backfill_existing_emails(records, checkpoint_csv, columns, timeout_sec=WEBSITE_HARD_TIMEOUT_SEC):
    """啟動時先把先前已抓下來、尚未掃描官網的舊名單補撈 Email（單站嚴格限時 15 秒）。"""
    pending_indices = [
        i for i, r in enumerate(records)
        if r.get("官網") and r.get("官網已掃描") != "Y"
    ]
    if not pending_indices:
        return records

    print(f"\n🔄 發現先前已抓的舊名單中有 {len(pending_indices)} 個官網尚未掃描，先補撈 Email（單站上限 {int(timeout_sec)} 秒）...")
    try:
        for count, idx in enumerate(pending_indices, start=1):
            row = records[idx]
            email, timed_out = scrape_website_with_hard_timeout(row["官網"], timeout_sec=timeout_sec)
            row["公開Email"] = email
            row["官網已掃描"] = "Y"
            if timed_out:
                mail_tag = f"⏱️ 超過 {int(timeout_sec)} 秒直接跳過"
            else:
                mail_tag = f"📧 {email}" if email else "無信箱"
            print(f"  [補掃 {count}/{len(pending_indices)}] {row['商家名稱']} | {mail_tag}")

            if count % 10 == 0:
                save_checkpoint(records, checkpoint_csv, columns)
    finally:
        save_checkpoint(records, checkpoint_csv, columns)
        print("  ✅ 舊名單 Email 補掃完成並已存檔！\n")

    return records


async def safe_inner_text(locator, timeout=3000):
    try:
        if await locator.count() > 0:
            return (await locator.first.inner_text(timeout=timeout)).strip()
    except Exception:
        pass
    return ""


async def safe_get_attr(locator, attr, timeout=3000):
    try:
        if await locator.count() > 0:
            val = await locator.first.get_attribute(attr, timeout=timeout)
            return val.strip() if val else ""
    except Exception:
        pass
    return ""


async def extract_single_place_and_email(
    page, loc, ind, link, clean_id, include_scanned_flag=False, website_timeout=WEBSITE_HARD_TIMEOUT_SEC
):
    """抓取商家資料，若發現有官網則於嚴格 15 秒內掃描 Email，逾時直接跳過。"""
    name = await safe_inner_text(page.locator("h1"))
    address = (await safe_inner_text(page.locator('button[data-item-id="address"]'))).replace("\ue0c8", "").strip()
    phone = (await safe_inner_text(page.locator('button[data-item-id^="phone:tel:"]'))).replace("\ue0b0", "").strip()
    website = await safe_get_attr(page.locator('a[data-item-id="authority"]'), "href")

    email = ""
    timed_out = False
    if website and not _is_skippable_url(website):
        inner_budget = max(1.0, website_timeout - 1.0)
        try:
            email, timed_out = await asyncio.wait_for(
                asyncio.to_thread(_scrape_emails_with_status, website, inner_budget),
                timeout=website_timeout,
            )
        except asyncio.TimeoutError:
            timed_out = True
            email = ""
        except Exception:
            email = ""

    item = {
        "區域路段": loc,
        "行業類別": ind,
        "商家名稱": name,
        "地址": address,
        "電話": phone,
        "官網": website,
        "公開Email": email,
        "Google地圖連結": link,
        "地圖ID": clean_id,
    }
    if include_scanned_flag:
        item["官網已掃描"] = "Y"
    return item, timed_out


async def _launch_browser_session(playwright_obj):
    """啟動全新的 Playwright Chromium 瀏覽器、Context 與 Page。"""
    browser = await playwright_obj.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
    )
    context = await browser.new_context(locale="zh-TW")
    page = await context.new_page()
    return browser, context, page


async def _close_browser_session(browser, context, page):
    for obj in (page, context, browser):
        if obj is not None:
            try:
                await obj.close()
            except Exception:
                pass


async def _dismiss_google_consent(page):
    """若 Google Maps 出現同意條款頁面，嘗試自動點擊接受。"""
    try:
        if "consent.google.com" in page.url:
            for label in ["全部接受", "Accept all", "同意", "I agree"]:
                btn = page.get_by_role("button", name=label)
                if await btn.count() > 0:
                    await btn.first.click(timeout=3000)
                    await page.wait_for_timeout(1500)
                    return
    except Exception:
        pass


def export_excel_report(records, columns, final_excel):
    """安全產出含「有抓到Email名單」與「全部商家名單」兩個分頁的 Excel 檔。"""
    if not records:
        return 0, 0
    df = pd.DataFrame(records, columns=columns)
    df["有Email"] = df["公開Email"].apply(lambda x: 1 if x else 0)
    df = df.sort_values(by=["有Email", "區域路段", "行業類別"], ascending=[False, True, True])

    export_cols = ["區域路段", "行業類別", "商家名稱", "地址", "電話", "官網", "公開Email", "Google地圖連結"]
    df_all = df[export_cols]
    df_with_email = df[df["有Email"] == 1][export_cols]

    tmp_excel = final_excel + ".tmp.xlsx"
    try:
        with pd.ExcelWriter(tmp_excel, engine="openpyxl") as writer:
            df_with_email.to_excel(writer, sheet_name="有抓到Email名單", index=False)
            df_all.to_excel(writer, sheet_name="全部商家名單", index=False)
        os.replace(tmp_excel, final_excel)
    except Exception:
        with pd.ExcelWriter(final_excel, engine="openpyxl") as writer:
            df_with_email.to_excel(writer, sheet_name="有抓到Email名單", index=False)
            df_all.to_excel(writer, sheet_name="全部商家名單", index=False)

    return len(df_all), len(df_with_email)


async def run_realtime_scraper(
    records,
    done_queries,
    locations,
    industries,
    checkpoint_csv,
    done_queries_txt,
    columns,
    final_excel=None,
    max_results_per_query=150,
    include_scanned_flag=False,
    website_timeout=WEBSITE_HARD_TIMEOUT_SEC,
    max_runtime_minutes=None,
    sync_callback=None,
):
    """主爬蟲迴圈：含瀏覽器崩潰自動重啟、單店分支保護、單站 15 秒強制逾時與週期性備份。"""
    seen_ids = set(r["地圖ID"] for r in records if r.get("地圖ID"))
    combinations = [(loc, ind) for loc in locations for ind in industries]
    pending = [(loc, ind) for loc, ind in combinations if f"{loc} {ind}" not in done_queries]
    print(f"📋 總共 {len(combinations)} 組關鍵字，已完成 {len(combinations) - len(pending)} 組，剩餘 {len(pending)} 組。")

    if not pending:
        print("✅ 全部組合皆已完成！")
        return records

    start_mono = time.monotonic()
    max_runtime_sec = max_runtime_minutes * 60.0 if max_runtime_minutes else None

    async with async_playwright() as p:
        browser, context, page = await _launch_browser_session(p)
        consecutive_failures = 0

        try:
            for q_idx, (loc, ind) in enumerate(pending, start=1):
                if max_runtime_sec and (time.monotonic() - start_mono) >= max_runtime_sec:
                    print(f"\n⏰ 已達單次雲端安全執行時限（{max_runtime_minutes} 分鐘），安全存檔後結束本輪排程。")
                    break

                # 每 60 組重建整個 Browser 釋放記憶體；每 20 組重開分頁
                if q_idx > 1 and q_idx % 60 == 1:
                    print("🔄 定期重啟瀏覽器釋放記憶體...")
                    await _close_browser_session(browser, context, page)
                    browser, context, page = await _launch_browser_session(p)
                elif q_idx > 1 and q_idx % 20 == 1:
                    try:
                        await page.close()
                    except Exception:
                        pass
                    try:
                        page = await context.new_page()
                    except Exception:
                        await _close_browser_session(browser, context, page)
                        browser, context, page = await _launch_browser_session(p)

                query = f"{loc} {ind}"
                print(f"\n🔍 [{q_idx}/{len(pending)}] 正在搜尋：{query}")
                search_url = f"https://www.google.com/maps/search/{urllib.parse.quote(query)}?hl=zh-TW"

                loaded = False
                for attempt in range(2):
                    try:
                        await page.goto(search_url, timeout=45000)
                        await _dismiss_google_consent(page)
                        await page.wait_for_timeout(2000 + random.randint(0, 800))
                        loaded = True
                        break
                    except Exception as e:
                        print(f"  ⚠️ 載入搜尋頁失敗（第 {attempt + 1} 次）：{e}")
                        # 若瀏覽器或分頁已崩潰，自動重開
                        await _close_browser_session(browser, context, page)
                        browser, context, page = await _launch_browser_session(p)
                        await asyncio.sleep(2.0)

                if not loaded:
                    consecutive_failures += 1
                    print(f"  ⚠️ 連續載入失敗（{consecutive_failures} 次），先略過：{query}")
                    if consecutive_failures >= 5:
                        print("  😴 連續多次網路異常，暫停 30 秒後繼續...")
                        await asyncio.sleep(30)
                        consecutive_failures = 0
                    continue

                consecutive_failures = 0
                place_links = []
                feed = page.locator('div[role="feed"]')

                try:
                    if await feed.count() > 0:
                        prev_count = 0
                        no_change = 0
                        for _ in range(40):
                            try:
                                links = await page.locator("a.hfpxzc").all()
                                cur_count = len(links)
                                if cur_count >= max_results_per_query:
                                    break
                                if cur_count == prev_count:
                                    no_change += 1
                                    if no_change >= 2:
                                        break
                                else:
                                    no_change = 0
                                prev_count = cur_count
                                await feed.evaluate("el => el.scrollTop = el.scrollHeight")
                                await page.wait_for_timeout(1500)
                            except Exception:
                                break

                        try:
                            links = await page.locator("a.hfpxzc").all()
                        except Exception:
                            links = []

                        for link in links[:max_results_per_query]:
                            try:
                                href = await link.get_attribute("href", timeout=3000)
                                if not href:
                                    continue
                                clean_id = href.split("?")[0]
                                if clean_id not in seen_ids:
                                    seen_ids.add(clean_id)
                                    place_links.append((clean_id, href))
                            except Exception:
                                continue

                        print(f"  找到 {len(place_links)} 筆新商家，開始抓取資料與即時撈 Email...")
                        for idx, (clean_id, link) in enumerate(place_links, start=1):
                            if max_runtime_sec and (time.monotonic() - start_mono) >= max_runtime_sec:
                                print("  ⏰ 即將達執行時限，儲存當前進度並準備退出。")
                                break
                            try:
                                await page.goto(link, timeout=30000)
                                await page.wait_for_timeout(1200)
                                item, timed_out = await extract_single_place_and_email(
                                    page, loc, ind, link, clean_id,
                                    include_scanned_flag=include_scanned_flag,
                                    website_timeout=website_timeout,
                                )
                                if item["商家名稱"]:
                                    if timed_out:
                                        mail_tag = f"⏱️ 官網掃描超時(>{int(website_timeout)}s)略過"
                                    elif item["公開Email"]:
                                        mail_tag = f"📧 {item['公開Email']}"
                                    elif item["官網"]:
                                        mail_tag = "官網有/無信箱"
                                    else:
                                        mail_tag = "無官網"
                                    print(f"    [{idx}/{len(place_links)}] {item['商家名稱']} | {mail_tag}")
                                    records.append(item)
                                if idx % 5 == 0:
                                    save_checkpoint(records, checkpoint_csv, columns)
                            except Exception as e:
                                print(f"    [{idx}/{len(place_links)}] 讀取單筆失敗（{type(e).__name__}），略過")
                                # 若單筆時整個瀏覽器異常關閉，立刻復原
                                if "Target" in type(e).__name__ or "Closed" in str(e):
                                    await _close_browser_session(browser, context, page)
                                    browser, context, page = await _launch_browser_session(p)
                                continue

                    elif "/maps/place/" in page.url:
                        try:
                            clean_id = page.url.split("?")[0]
                            if clean_id not in seen_ids:
                                seen_ids.add(clean_id)
                                item, timed_out = await extract_single_place_and_email(
                                    page, loc, ind, page.url, clean_id,
                                    include_scanned_flag=include_scanned_flag,
                                    website_timeout=website_timeout,
                                )
                                if item["商家名稱"]:
                                    if timed_out:
                                        mail_tag = f"⏱️ 官網掃描超時(>{int(website_timeout)}s)略過"
                                    else:
                                        mail_tag = f"📧 {item['公開Email']}" if item["公開Email"] else "無信箱"
                                    print(f"  🎯 直接命中單店：{item['商家名稱']} | {mail_tag}")
                                    records.append(item)
                        except Exception as e:
                            print(f"  ⚠️ 單店直達頁讀取失敗，略過：{e}")
                    else:
                        print(f"  ⚠️ 查無商家，略過：{query}")

                except Exception as e:
                    print(f"  ⚠️ 處理搜尋結果異常（{e}），將重啟瀏覽器並繼續...")
                    await _close_browser_session(browser, context, page)
                    browser, context, page = await _launch_browser_session(p)
                    continue

                save_checkpoint(records, checkpoint_csv, columns)
                mark_query_done(query, done_queries_txt)
                email_count = sum(1 for r in records if r.get("公開Email"))
                print(f"  💾 已即時備份（累積 {len(records)} 筆，含 {email_count} 筆 Email）")

                if final_excel and q_idx % 50 == 0:
                    try:
                        export_excel_report(records, columns, final_excel)
                    except Exception:
                        pass

                if sync_callback and q_idx % 10 == 0:
                    try:
                        sync_callback()
                    except Exception as e:
                        print(f"  ⚠️ 雲端同步回呼失敗（稍後重試）：{e}")

        finally:
            save_checkpoint(records, checkpoint_csv, columns)
            if final_excel and records:
                try:
                    export_excel_report(records, columns, final_excel)
                except Exception:
                    pass
            await _close_browser_session(browser, context, page)

    return records
