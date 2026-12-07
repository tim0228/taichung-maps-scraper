"""測試修補後爬蟲的 15 秒網站逾時保護、Email 解析、斷點存檔與單店例外防護。"""

import asyncio
import http.server
import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import time
import unittest

import scraper_core
from build_notebooks import make_notebook_json


class _MockWebsiteHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path == "/fast":
            body = (
                "<html><body><h1>Test Co</h1>"
                "<a href='/contact'>聯絡我們</a></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/contact":
            body = (
                "<html><body>Email: sales@taichung-test.tw "
                "<a href='mailto:%20support@taichung-test.tw'>Mail</a>"
                "<img src='logo@2x.png'/>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/tarpit":
            # 模擬會讓原版 timeout=(5, 7) 卡死的慢速滴水伺服器（每 0.4 秒吐 1 byte，總計 >20 秒）
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            try:
                for _ in range(60):
                    self.wfile.write(b"a")
                    self.wfile.flush()
                    time.sleep(0.4)
            except Exception:
                pass
        elif self.path == "/hang-before-headers":
            time.sleep(20)
        elif self.path == "/big-binary":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.end_headers()
            self.wfile.write(b"%PDF-1.4 fake binary")
        elif self.path.startswith("/loop"):
            step = int(self.path.replace("/loop", "") or "0")
            self.send_response(302)
            self.send_header("Location", f"/loop{step + 1}")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class ScraperFixTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = _ThreadedHTTPServer(("127.0.0.1", 0), _MockWebsiteHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_fast_website_and_contact_page_email_extraction(self):
        email = scraper_core.scrape_emails_from_website(f"{self.base_url}/fast", max_seconds=5.0)
        self.assertEqual(email, "sales@taichung-test.tw, support@taichung-test.tw")

    def test_tarpit_website_aborts_within_hard_timeout(self):
        start = time.monotonic()
        email, timed_out = scraper_core.scrape_website_with_hard_timeout(
            f"{self.base_url}/tarpit", timeout_sec=3.0
        )
        elapsed = time.monotonic() - start
        self.assertEqual(email, "")
        self.assertLess(elapsed, 4.5, f"Tarpit should abort promptly, took {elapsed:.2f}s")

    def test_hang_before_headers_aborts_at_hard_timeout(self):
        start = time.monotonic()
        email, timed_out = scraper_core.scrape_website_with_hard_timeout(
            f"{self.base_url}/hang-before-headers", timeout_sec=2.0
        )
        elapsed = time.monotonic() - start
        self.assertEqual(email, "")
        self.assertTrue(timed_out)
        self.assertLess(elapsed, 3.0)

    def test_async_wait_for_hard_timeout_guard(self):
        async def _run():
            start = time.monotonic()
            try:
                email, inner_to = await asyncio.wait_for(
                    asyncio.to_thread(
                        scraper_core._scrape_emails_with_status,
                        f"{self.base_url}/hang-before-headers",
                        1.5,
                    ),
                    timeout=2.0,
                )
                return time.monotonic() - start, inner_to
            except asyncio.TimeoutError:
                return time.monotonic() - start, True

        elapsed, timed_out = asyncio.run(_run())
        self.assertTrue(timed_out)
        self.assertLess(elapsed, 2.8)

    def test_non_html_and_redirect_loop_do_not_hang(self):
        self.assertEqual(scraper_core.scrape_emails_from_website(f"{self.base_url}/big-binary"), "")
        self.assertEqual(scraper_core.scrape_emails_from_website(f"{self.base_url}/test.pdf"), "")
        start = time.monotonic()
        self.assertEqual(scraper_core.scrape_emails_from_website(f"{self.base_url}/loop0", max_seconds=3.0), "")
        self.assertLess(time.monotonic() - start, 3.5)

    def test_parse_emails_filters_noise(self):
        html = (
            "Contact %20hello@goodfirm.com.tw, sentry@sentry.io, "
            "foo@wixpress.com, icon@2x.png, bad@example.com, real_hr@abc-corp.tw"
        )
        emails = scraper_core.parse_emails_from_html(html)
        self.assertEqual(emails, {"hello@goodfirm.com.tw", "real_hr@abc-corp.tw"})

    def test_checkpoint_and_backfill_preserve_columns(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = os.path.join(tmpdir, "即時進度備份.csv")
            cols = [
                "區域路段", "行業類別", "商家名稱", "地址", "電話",
                "官網", "公開Email", "Google地圖連結", "地圖ID", "官網已掃描",
            ]
            records = [
                {
                    "區域路段": "台中 公益路",
                    "行業類別": "設計公司",
                    "商家名稱": "測試公司",
                    "地址": "台中市西區公益路1號",
                    "電話": "04-12345678",
                    "官網": f"{self.base_url}/fast",
                    "公開Email": "",
                    "Google地圖連結": "https://maps.google.com/?cid=1",
                    "地圖ID": "cid_1",
                    "官網已掃描": "",
                },
                {
                    "區域路段": "台中 公益路",
                    "行業類別": "科技公司",
                    "商家名稱": "卡住公司",
                    "地址": "台中市西區公益路2號",
                    "電話": "04-87654321",
                    "官網": f"{self.base_url}/hang-before-headers",
                    "公開Email": "",
                    "Google地圖連結": "https://maps.google.com/?cid=2",
                    "地圖ID": "cid_2",
                    "官網已掃描": "",
                },
            ]
            scraper_core.save_checkpoint(records, csv_path, cols)
            loaded = scraper_core.load_checkpoint(csv_path, cols)
            updated = scraper_core.backfill_existing_emails(loaded, csv_path, cols, timeout_sec=2.0)
            self.assertEqual(updated[0]["公開Email"], "sales@taichung-test.tw, support@taichung-test.tw")
            self.assertEqual(updated[0]["官網已掃描"], "Y")
            self.assertEqual(updated[1]["公開Email"], "")
            self.assertEqual(updated[1]["官網已掃描"], "Y")

            excel_path = os.path.join(tmpdir, "out.xlsx")
            total_cnt, email_cnt = scraper_core.export_excel_report(updated, cols, excel_path)
            self.assertEqual((total_cnt, email_cnt), (2, 1))
            self.assertTrue(os.path.exists(excel_path))

    def test_generated_notebooks_syntax_valid(self):
        for zone_key in ("5qi", "7qi"):
            nb = make_notebook_json(zone_key)
            self.assertEqual(len(nb["cells"]), 2)
            cell1_src = "".join(nb["cells"][1]["source"])
            # 移除頂層 Colab `await ` 以便做 Python AST 語法檢查
            ast_ready = cell1_src.replace("records = await run_realtime_scraper(", "records = run_realtime_scraper(")
            compile(ast_ready, f"{zone_key}.ipynb", "exec")


if __name__ == "__main__":
    unittest.main(verbosity=2)
