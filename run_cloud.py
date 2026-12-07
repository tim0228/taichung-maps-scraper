"""雲端無人值守執行入口：供 GitHub Actions / 雲端主機定時跑 5期 與 7期 爬蟲並自動回寫 Google Drive。"""

import argparse
import asyncio
import os
from pathlib import Path

from gdrive_sync import build_drive_service, pull_zone_files, push_zone_files
from locations_data import INDUSTRIES, ZONES
from scraper_core import (
    WEBSITE_HARD_TIMEOUT_SEC,
    backfill_existing_emails,
    export_excel_report,
    load_checkpoint,
    load_done_queries,
    run_realtime_scraper,
)


async def run_zone(zone_key, max_minutes=300, use_gdrive=True):
    cfg = ZONES[zone_key]
    project_name = cfg["project_name"]
    work_dir = Path("cloud_data") / project_name
    work_dir.mkdir(parents=True, exist_ok=True)

    checkpoint_name = cfg["checkpoint_csv"]
    done_txt_name = cfg["done_queries_txt"]
    excel_name = f"{project_name}_完整名單.xlsx"

    checkpoint_csv = str(work_dir / checkpoint_name)
    done_queries_txt = str(work_dir / done_txt_name)
    final_excel = str(work_dir / excel_name)

    sync_files = [checkpoint_name, done_txt_name, excel_name]

    drive_service = None
    folder_id = None
    remote_map = None

    if use_gdrive:
        drive_service = build_drive_service()
        folder_id, remote_map = pull_zone_files(
            drive_service, project_name, str(work_dir), [checkpoint_name, done_txt_name]
        )

    def sync_now():
        if drive_service and folder_id:
            nonlocal remote_map
            remote_map = push_zone_files(
                drive_service, folder_id, str(work_dir), sync_files, remote_map
            )

    records = load_checkpoint(checkpoint_csv, cfg["columns"])
    done_queries = load_done_queries(done_queries_txt)

    if cfg["run_backfill"]:
        records = backfill_existing_emails(
            records, checkpoint_csv, cfg["columns"], timeout_sec=WEBSITE_HARD_TIMEOUT_SEC
        )
        sync_now()

    records = await run_realtime_scraper(
        records=records,
        done_queries=done_queries,
        locations=cfg["locations"],
        industries=INDUSTRIES,
        checkpoint_csv=checkpoint_csv,
        done_queries_txt=done_queries_txt,
        columns=cfg["columns"],
        final_excel=final_excel,
        max_results_per_query=150,
        include_scanned_flag=cfg["include_scanned_flag"],
        website_timeout=WEBSITE_HARD_TIMEOUT_SEC,
        max_runtime_minutes=max_minutes,
        sync_callback=sync_now,
    )

    if records:
        total_cnt, email_cnt = export_excel_report(records, cfg["columns"], final_excel)
        print(f"📊 目前累積 {total_cnt} 筆商家，其中 {email_cnt} 筆有 Email。")

    sync_now()
    print("✅ 本輪雲端排程已安全完成並同步至 Google Drive。")


def main():
    parser = argparse.ArgumentParser(description="台中五期／七期重劃區雲端無人值守爬蟲")
    parser.add_argument("--zone", choices=["5qi", "7qi"], required=True, help="執行區域：5qi 或 7qi")
    parser.add_argument("--max-minutes", type=int, default=300, help="單次最大執行分鐘數（預設 300）")
    parser.add_argument("--no-gdrive", action="store_true", help="本機測試用，略過 Google Drive 同步")
    args = parser.parse_args()

    asyncio.run(run_zone(args.zone, max_minutes=args.max_minutes, use_gdrive=not args.no_gdrive))


if __name__ == "__main__":
    main()
