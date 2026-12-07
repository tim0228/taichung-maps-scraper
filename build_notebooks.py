"""從共用核心模組建置 5期.ipynb 與 七期.ipynb，確保兩者邏輯與測試版本完全一致。"""

import json
import os
from pathlib import Path
from locations_data import INDUSTRIES, ZONES

BASE_DIR = Path(__file__).resolve().parent
CORE_PATH = BASE_DIR / "scraper_core.py"


def _extract_core_body():
    """讀取 scraper_core.py 中自常數定義起的核心程式碼。"""
    text = CORE_PATH.read_text(encoding="utf-8")
    marker = "WEBSITE_HARD_TIMEOUT_SEC = 15.0"
    idx = text.index(marker)
    return text[idx:]


def build_colab_cell1(zone_key):
    cfg = ZONES[zone_key]
    core_body = _extract_core_body()

    header = f'''import os
import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import random
import re
import time
import urllib.parse
import urllib3
import pandas as pd
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
from google.colab import drive, files

# 關閉 SSL 憑證過期警告（避免部分公司舊官網被擋）
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 掛載 Google Drive（維持原本資料夾名稱，確保 5 個 Gmail 帳號定時發信無縫接軌）
drive.mount('/content/drive')

# ================= 設定區（{cfg["title"]}：{len(cfg["locations"])} 條路 × {len(INDUSTRIES)} 種行業） =================
LOCATIONS = {json.dumps(cfg["locations"], ensure_ascii=False, indent=4)}

INDUSTRIES = {json.dumps(INDUSTRIES, ensure_ascii=False, indent=4)}

MAX_RESULTS_PER_QUERY = 150
PROJECT_NAME = {json.dumps(cfg["project_name"], ensure_ascii=False)}
SAVE_DIR = f"/content/drive/MyDrive/{{PROJECT_NAME}}"
os.makedirs(SAVE_DIR, exist_ok=True)

CHECKPOINT_CSV = os.path.join(SAVE_DIR, {json.dumps(cfg["checkpoint_csv"], ensure_ascii=False)})
DONE_QUERIES_TXT = os.path.join(SAVE_DIR, {json.dumps(cfg["done_queries_txt"], ensure_ascii=False)})
FINAL_EXCEL = os.path.join(SAVE_DIR, f"{{PROJECT_NAME}}_完整名單.xlsx")
COLUMNS = {json.dumps(cfg["columns"], ensure_ascii=False)}
INCLUDE_SCANNED_FLAG = {cfg["include_scanned_flag"]}
RUN_BACKFILL = {cfg["run_backfill"]}
# ==============================================================================

print(f"✅ {cfg["title"]}載入完成：共 {{len(LOCATIONS)}} 條道路 × {{len(INDUSTRIES)}} 種行業")

'''

    footer = '''

# ================= 主程式執行 =================
records = load_checkpoint(CHECKPOINT_CSV, COLUMNS)
done_queries = load_done_queries(DONE_QUERIES_TXT)

if RUN_BACKFILL:
    records = backfill_existing_emails(
        records, CHECKPOINT_CSV, COLUMNS, timeout_sec=WEBSITE_HARD_TIMEOUT_SEC
    )

records = await run_realtime_scraper(
    records=records,
    done_queries=done_queries,
    locations=LOCATIONS,
    industries=INDUSTRIES,
    checkpoint_csv=CHECKPOINT_CSV,
    done_queries_txt=DONE_QUERIES_TXT,
    columns=COLUMNS,
    final_excel=FINAL_EXCEL,
    max_results_per_query=MAX_RESULTS_PER_QUERY,
    include_scanned_flag=INCLUDE_SCANNED_FLAG,
    website_timeout=WEBSITE_HARD_TIMEOUT_SEC,
)

if records:
    total_cnt, email_cnt = export_excel_report(records, COLUMNS, FINAL_EXCEL)
    print(f"\\n🎉 全部完成！共 {total_cnt} 筆商家，其中 {email_cnt} 筆成功抓到 Email。")
    print(f"📁 檔案已儲存在你的 Google Drive：{FINAL_EXCEL}")
    try:
        files.download(FINAL_EXCEL)
    except Exception as e:
        print(f"ℹ️ 自動瀏覽器下載略過（檔案已安全存於 Google Drive）：{e}")
else:
    print("❌ 目前沒有資料可匯出。")
'''
    return header + core_body + footer


def make_notebook_json(zone_key):
    cell0_lines = [
        "!pip install -q playwright beautifulsoup4 pandas openpyxl requests\n",
        "!playwright install chromium\n",
        "!playwright install-deps chromium",
    ]
    cell1_source = build_colab_cell1(zone_key)
    cell1_lines = [line + "\n" for line in cell1_source.splitlines()]
    if cell1_lines:
        cell1_lines[-1] = cell1_lines[-1].rstrip("\n")

    return {
        "nbformat": 4,
        "nbformat_minor": 0,
        "metadata": {
            "colab": {"provenance": []},
            "kernelspec": {"name": "python3", "display_name": "Python 3"},
            "language_info": {"name": "python"},
        },
        "cells": [
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": cell0_lines,
            },
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": cell1_lines,
            },
        ],
    }


def main():
    out_dir = BASE_DIR / "notebooks"
    out_dir.mkdir(exist_ok=True)
    for zone_key, cfg in ZONES.items():
        nb = make_notebook_json(zone_key)
        out_path = out_dir / cfg["notebook_filename"]
        out_path.write_text(json.dumps(nb, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Generated {out_path} ({out_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
