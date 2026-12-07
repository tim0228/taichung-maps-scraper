"""Google Drive 雙向同步模組（支援 Service Account，供電腦關機後的雲端排程自動讀寫 CSV）。"""

import io
import json
import os
from pathlib import Path
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive"]


def build_drive_service():
    """從環境變數 GDRIVE_SERVICE_ACCOUNT_JSON 建立 Google Drive API v3 客戶端。"""
    raw_json = os.environ.get("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw_json:
        raise RuntimeError(
            "缺少環境變數 GDRIVE_SERVICE_ACCOUNT_JSON，請於 GitHub Secrets 設定服務帳戶金鑰 JSON。"
        )
    info = json.loads(raw_json)
    creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def find_folder_id(service, folder_name):
    """搜尋指定名稱的 Google Drive 資料夾（支援本人與已共用資料夾）。"""
    escaped = folder_name.replace("'", "\\'")
    query = (
        f"name = '{escaped}' "
        "and mimeType = 'application/vnd.google-apps.folder' "
        "and trashed = false"
    )
    res = service.files().list(
        q=query,
        fields="files(id, name, owners)",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    files = res.get("files", [])
    if not files:
        raise FileNotFoundError(
            f"在 Google Drive 找不到資料夾「{folder_name}」，請確認已將該資料夾「共用（編輯者）」給服務帳戶信箱。"
        )
    return files[0]["id"]


def list_folder_files(service, folder_id):
    """回傳資料夾內 {檔名: 檔案資訊} 對照表。"""
    query = f"'{folder_id}' in parents and trashed = false"
    res = service.files().list(
        q=query,
        fields="files(id, name, mimeType, modifiedTime)",
        pageSize=100,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    return {f["name"]: f for f in res.get("files", [])}


def pull_zone_files(service, folder_name, local_dir, target_filenames):
    """從 Google Drive 下載指定進度檔至本機工作目錄，不觸碰其他檔案（如菜單圖片）。"""
    os.makedirs(local_dir, exist_ok=True)
    folder_id = find_folder_id(service, folder_name)
    remote_map = list_folder_files(service, folder_id)

    for fname in target_filenames:
        if fname not in remote_map:
            print(f"ℹ️ 雲端資料夾尚無 {fname}，將由程式新建。")
            continue
        file_id = remote_map[fname]["id"]
        local_path = Path(local_dir) / fname
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        with io.FileIO(local_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        print(f"⬇️ 已從 Google Drive 下載最新進度：{fname}")

    return folder_id, remote_map


def push_zone_files(service, folder_id, local_dir, target_filenames, remote_map=None):
    """將更新後的進度檔就地覆寫回 Google Drive 原檔案 ID（確保 Apps Script 連結與權限不中斷）。"""
    if remote_map is None:
        remote_map = list_folder_files(service, folder_id)

    for fname in target_filenames:
        local_path = Path(local_dir) / fname
        if not local_path.exists() or local_path.stat().st_size == 0:
            continue

        mime = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            if fname.endswith(".xlsx")
            else ("text/csv" if fname.endswith(".csv") else "text/plain")
        )
        media = MediaFileUpload(str(local_path), mimetype=mime, resumable=True)

        if fname in remote_map:
            file_id = remote_map[fname]["id"]
            service.files().update(
                fileId=file_id,
                media_body=media,
                supportsAllDrives=True,
            ).execute()
            print(f"⬆️ 已就地更新雲端檔案：{fname}（保留原 File ID）")
        else:
            meta = {"name": fname, "parents": [folder_id]}
            created = service.files().create(
                body=meta,
                media_body=media,
                fields="id, name",
                supportsAllDrives=True,
            ).execute()
            remote_map[fname] = created
            print(f"⬆️ 已新增雲端檔案：{fname}")

    return remote_map
