"""Unit and endpoint tests for Screener.in fallback scraper, PDF download, and tracking."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rag.pageindex_pipeline import PageIndexIngestResult  # noqa: E402
from rag.screener_scraper import (  # noqa: E402
    download_screener_pdf,
    fetch_documents_with_fallback,
    list_screener_ingested,
    parse_screener_documents_html,
    record_screener_ingested,
    resolve_screener_company,
    scrape_screener_documents,
)

SAMPLE_SCREENER_HTML = """
<html>
  <body>
    <h1>Tata Consultancy Services Ltd</h1>
    <section id="documents">
      <div class="documents annual-reports">
        <h3>Annual reports</h3>
        <ul>
          <li>
            <a href="https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar2026.pdf">Annual Report 2026</a>
            <span>from bse</span>
            <a href="#ai-summary">AI Summary</a>
          </li>
          <li>
            <a href="https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar2025.pdf">Annual Report 2025</a>
            <span>from bse</span>
          </li>
        </ul>
      </div>
      <div class="documents concalls">
        <h3>Concalls</h3>
        <ul>
          <li>
            Oct 2026
            <a href="https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=oct26_tr.pdf">Transcript</a>
            <a href="https://www.tcs.com/q2-ppt.pdf">PPT</a>
            <a href="https://www.tcs.com/q2-audio.mp3">REC</a>
          </li>
          <li>
            Jul 2026
            <a href="https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=jul26_tr.pdf">Transcript</a>
          </li>
        </ul>
      </div>
    </section>
  </body>
</html>
"""


class TestScreenerScraper(unittest.TestCase):
    def test_parse_screener_html_extracts_ar_and_concalls_excluding_audio(self) -> None:
        parsed = parse_screener_documents_html(
            SAMPLE_SCREENER_HTML,
            symbol="TCS",
            screener_url="https://www.screener.in/company/TCS/consolidated/",
        )
        self.assertEqual(parsed["company_name"], "Tata Consultancy Services Ltd")
        docs = parsed["documents"]
        # 2 Annual Reports + 2 Transcripts + 1 PPT (MP3 REC & AI Summary excluded)
        self.assertEqual(len(docs), 5)
        urls = [d["url"] for d in docs]
        self.assertFalse(any(u.endswith(".mp3") for u in urls))
        self.assertFalse(any(u.startswith("#") for u in urls))

        ar_2026 = next(d for d in docs if d["title"] == "Annual Report 2026")
        self.assertEqual(ar_2026["doc_type"], "annual_report")
        self.assertEqual(ar_2026["year"], 2026)
        self.assertEqual(ar_2026["filename"], "TCS_2026_Annual_Report.pdf")

        oct_tr = next(d for d in docs if d["title"] == "Oct 2026 Transcript")
        self.assertEqual(oct_tr["doc_type"], "concall")
        self.assertEqual(oct_tr["period_label"], "Oct 2026")
        self.assertEqual(oct_tr["year"], 2026)

    def test_resolve_screener_company_falls_back_to_search_api(self) -> None:
        mock_sess = MagicMock()

        def _fake_get(url, **kwargs):
            resp = MagicMock()
            if "/api/company/search/" in url:
                resp.status_code = 200
                resp.raise_for_status = MagicMock()
                resp.json.return_value = [
                    {"name": "Tata Consultancy Services Ltd", "url": "/company/TCS/consolidated/"}
                ]
            else:
                resp.status_code = 404
                resp.text = "Not Found"
            return resp

        mock_sess.get.side_effect = _fake_get
        sym, cname, full_url = resolve_screener_company("Tata Consultancy Services", session=mock_sess)
        self.assertEqual(sym, "TCS")
        self.assertEqual(cname, "Tata Consultancy Services Ltd")
        self.assertEqual(full_url, "https://www.screener.in/company/TCS/consolidated/")

    def test_fetch_documents_with_fallback_when_lambda_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            mock_sess = MagicMock()

            def _fake_get(url, **kwargs):
                resp = MagicMock()
                resp.status_code = 200
                resp.text = SAMPLE_SCREENER_HTML
                resp.raise_for_status = MagicMock()
                return resp

            mock_sess.get.side_effect = _fake_get

            # Case 1: Primary succeeds -> no Screener fallback
            res_primary = fetch_documents_with_fallback(
                "TCS",
                primary_loader=lambda _s: [{"name": "TCS_2026.pdf", "symbol": "TCS"}],
                wiki_dir=kb_dir,
                session=mock_sess,
            )
            self.assertFalse(res_primary["fallback_triggered"])
            self.assertEqual(res_primary["source"], "lambda_minio")

            # Case 2: Primary raises error -> falls back to Screener.in
            def _failing_lambda(_sym):
                raise RuntimeError("Lambda API 503 Service Unavailable")

            res_fallback = fetch_documents_with_fallback(
                "TCS",
                primary_loader=_failing_lambda,
                wiki_dir=kb_dir,
                session=mock_sess,
            )
            self.assertTrue(res_fallback["fallback_triggered"])
            self.assertEqual(res_fallback["source"], "screener")
            self.assertIn("503", res_fallback["primary_error"])
            self.assertEqual(res_fallback["total"], 5)

    def test_download_pdf_validates_headers_and_magic_bytes(self) -> None:
        mock_sess = MagicMock()
        ok_resp = MagicMock()
        ok_resp.content = b"%PDF-1.7\n..."
        ok_resp.headers = {"content-type": "application/pdf"}
        ok_resp.raise_for_status = MagicMock()
        mock_sess.get.return_value = ok_resp

        data = download_screener_pdf(
            "https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar2026.pdf",
            session=mock_sess,
        )
        self.assertTrue(data.startswith(b"%PDF"))
        sent_headers = mock_sess.get.call_args.kwargs["headers"]
        self.assertEqual(sent_headers["Referer"], "https://www.bseindia.com/")

        bad_resp = MagicMock()
        bad_resp.content = b"<html>Access Denied</html>"
        bad_resp.headers = {"content-type": "text/html"}
        bad_resp.raise_for_status = MagicMock()
        mock_sess.get.return_value = bad_resp

        with self.assertRaises(ValueError):
            download_screener_pdf("https://www.bseindia.com/bad.pdf", session=mock_sess)

    def test_persistent_ingested_tracking_annotations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb_dir = Path(tmp) / "kb"
            mock_sess = MagicMock()
            resp = MagicMock()
            resp.status_code = 200
            resp.text = SAMPLE_SCREENER_HTML
            resp.raise_for_status = MagicMock()
            mock_sess.get.return_value = resp

            before = scrape_screener_documents("TCS", wiki_dir=kb_dir, session=mock_sess)
            self.assertEqual(before["ingested_count"], 0)
            self.assertEqual(before["pending_count"], 5)

            target_doc = before["documents"][0]
            record_screener_ingested(
                url=target_doc["url"],
                symbol="TCS",
                doc_name=target_doc["doc_name"],
                doc_type=target_doc["doc_type"],
                title=target_doc["title"],
                year=target_doc["year"],
                pages_processed=42,
                ingest_mode="pageindex_local",
                wiki_dir=kb_dir,
            )

            tracked = list_screener_ingested(symbol="TCS", wiki_dir=kb_dir)
            self.assertEqual(len(tracked), 1)
            self.assertEqual(tracked[0]["pages_processed"], 42)

            after = scrape_screener_documents("TCS", wiki_dir=kb_dir, session=mock_sess)
            self.assertEqual(after["ingested_count"], 1)
            self.assertEqual(after["pending_count"], 4)
            matched = next(d for d in after["documents"] if d["url"] == target_doc["url"])
            self.assertTrue(matched["ingested"])
            self.assertEqual(matched["pages_processed"], 42)

    def test_fastapi_screener_search_ingest_and_tracking_endpoints(self) -> None:
        from fastapi.testclient import TestClient
        import server

        with tempfile.TemporaryDirectory() as tmp:
            fake_wiki = Path(tmp) / "data" / "openkb_wiki"
            (fake_wiki / "wiki" / "summaries").mkdir(parents=True)
            (fake_wiki / ".openkb").mkdir(parents=True)

            # Point server.py's wiki_root calculation at our temp dir by patching os.path.dirname for server.__file__
            # or simpler: patch _tracker_path / scrape / ingest wiki_dir cleanly via server's helper functions
            mock_sess_resp = MagicMock()
            mock_sess_resp.status_code = 200
            mock_sess_resp.text = SAMPLE_SCREENER_HTML
            mock_sess_resp.raise_for_status = MagicMock()

            fake_ingest_res = PageIndexIngestResult(
                doc_name="TCS_2026_Annual_Report",
                symbol="TCS",
                doc_type="annual_report",
                summary_path=str(fake_wiki / "wiki" / "summaries" / "TCS_2026_Annual_Report.md"),
                pages_processed=18,
                total_pages=18,
                chars_indexed=12500,
                mode="pageindex_local",
                ingest_model="deepseek/deepseek-chat",
            )

            from routers.auth import require_admin

            server.app.dependency_overrides[require_admin] = lambda: {"username": "test_admin", "role": "admin"}
            try:
                with patch("rag.screener_scraper._default_wiki_dir", return_value=fake_wiki), \
                     patch("rag.screener_scraper.requests.Session.get", return_value=mock_sess_resp), \
                     patch("rag.screener_scraper.download_screener_pdf", return_value=b"%PDF-1.7\nfake"), \
                     patch("rag.pageindex_pipeline.ingest_via_pageindex", return_value=fake_ingest_res), \
                     patch.object(server, "__file__", str(Path(tmp) / "server.py")):
                    client = TestClient(server.app)

                    # 1. Auto fallback when Lambda/MinIO has 0 docs for TCS
                    with patch.object(server, "list_documents", return_value={"all_documents": []}):
                        r_search = client.get("/api/admin/screener/search?symbol=TCS&mode=auto")
                    self.assertEqual(r_search.status_code, 200)
                    s_data = r_search.json()
                    self.assertTrue(s_data["fallback_triggered"])
                    self.assertEqual(s_data["symbol"], "TCS")
                    self.assertEqual(s_data["total"], 5)

                    # 2. Start ingest on first discovered document
                    doc0 = s_data["documents"][0]
                    r_start = client.post(
                        "/api/admin/screener/ingest/start",
                        json={
                            "url": doc0["url"],
                            "filename": doc0["filename"],
                            "symbol": doc0["symbol"],
                            "doc_type": doc0["doc_type"],
                            "title": doc0["title"],
                            "year": doc0["year"],
                            "period_label": doc0["period_label"],
                            "ingest_engine": "deepseek_api",
                        },
                    )
                    self.assertEqual(r_start.status_code, 200)
                    job_id = r_start.json()["job_id"]

                    # Poll background job until completion
                    final_job = None
                    for _ in range(30):
                        rj = client.get(f"/api/admin/ingest/status/{job_id}")
                        self.assertEqual(rj.status_code, 200)
                        final_job = rj.json()
                        if final_job["status"] in ("completed", "failed"):
                            break
                        time.sleep(0.05)

                    self.assertIsNotNone(final_job)
                    self.assertEqual(final_job["status"], "completed")
                    self.assertEqual(final_job["pages_processed"], 18)
                    self.assertEqual(final_job["ingest_model"], "deepseek/deepseek-chat")

                    # 3. Verify ingested doc is persistently tracked
                    r_tracked = client.get("/api/admin/screener/ingested?symbol=TCS")
                    self.assertEqual(r_tracked.status_code, 200)
                    tracked_items = r_tracked.json()["ingested"]
                    self.assertEqual(len(tracked_items), 1)
                    self.assertEqual(tracked_items[0]["doc_name"], "TCS_2026_Annual_Report")
                    self.assertEqual(tracked_items[0]["ingest_model"], "deepseek/deepseek-chat")
            finally:
                server.app.dependency_overrides.pop(require_admin, None)


if __name__ == "__main__":
    unittest.main()
