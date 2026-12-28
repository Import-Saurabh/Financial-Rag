import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

import server  # noqa: E402
from rag.pageindex_tree import PageIndexTreeReasoner, upsert_pageindex_document  # noqa: E402
from rag.rag_engine import _build_sources_list  # noqa: E402


class DocumentPagePreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wiki_root = Path(self.tmp.name) / "data" / "openkb_wiki"
        self.doc_id = "test-doc-uuid-001"
        self.doc_name = "M&M_Nov_2026_PPT_test01"

        files_default = self.wiki_root / ".openkb" / "files" / "default"
        files_default.mkdir(parents=True, exist_ok=True)
        img_dir = files_default / self.doc_id / "images"
        img_dir.mkdir(parents=True, exist_ok=True)

        # Create a 2-page PDF with distinct page text + a chart rectangle
        pdf_path = files_default / f"{self.doc_id}.pdf"
        pdf = pymupdf.open()
        p1 = pdf.new_page(width=640, height=360)
        p1.insert_text((40, 60), "M&M Q2 F27 Investor Presentation - Cover")
        p2 = pdf.new_page(width=640, height=360)
        p2.insert_text((40, 60), "Q2 F27 Consolidated M&M Results: Revenue Rs 57,553 Cr")
        p2.draw_rect(pymupdf.Rect(40, 90, 260, 220), color=(0.1, 0.4, 0.8), fill=(0.9, 0.94, 1.0))
        pdf.save(str(pdf_path))
        pdf.close()

        # Save an extracted chart PNG for page 2
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 80), 0)
        pix.set_rect(pix.irect, (200, 120, 40))
        self.extracted_png = img_dir / "p2_img0.png"
        pix.save(str(self.extracted_png))

        pages = [
            {"page": 1, "content": "M&M Q2 F27 Investor Presentation - Cover"},
            {
                "page": 2,
                "content": (
                    "Q2 F27 Consolidated M&M Results: Revenue Rs 57,553 Cr\n"
                    f"![image](C:\\Users\\fake\\images\\p2_img0.png)"
                ),
                "images": [{"path": str(self.extracted_png), "width": 120, "height": 80}],
            },
        ]
        structure = [
            {
                "title": "Q2 F27 Consolidated M&M Results",
                "node_id": "0002",
                "start_index": 2,
                "end_index": 2,
                "summary": "Consolidated revenue and PAT performance.",
            }
        ]
        upsert_pageindex_document(
            wiki_root=self.wiki_root,
            doc_id=self.doc_id,
            doc_name=self.doc_name,
            doc_description="M&M Q2 FY27 investor presentation",
            structure=structure,
            pages=pages,
            file_hash="abc123",
            symbol="M&M",
            filing_type="concall",
            fiscal_year=2027,
            quarter="Q2",
        )
        self.client = TestClient(server.app)

    def tearDown(self):
        self.tmp.cleanup()

    def test_retriever_and_sources_expose_doc_id_and_total_pages(self):
        retriever = PageIndexTreeReasoner(str(self.wiki_root))
        res = retriever.retrieve("What was consolidated revenue in Q2 F27?", symbol_filter=["M&M"], use_llm=False)
        self.assertEqual(len(res.chunks), 1)
        chk = res.chunks[0]
        self.assertEqual(chk.doc_id, self.doc_id)
        self.assertEqual(chk.total_pages, 2)
        self.assertEqual(chk.page_start, 2)

        built = _build_sources_list(res.chunks, symbol="M&M", has_sql=False)
        self.assertEqual(len(built), 1)
        self.assertEqual(built[0]["doc_id"], self.doc_id)
        self.assertEqual(built[0]["total_pages"], 2)
        self.assertIn("/api/documents/view?name=", built[0]["pdf_url"])
        self.assertIn("/api/documents/page-image?", built[0]["page_image_url"])

    def test_view_content_page_image_and_extracted_image_endpoints(self):
        fake_backend = Path(self.tmp.name)
        with patch.object(server, "__file__", str(fake_backend / "server.py")):
            # 1. /api/documents/view resolves PageIndex PDF
            view_resp = self.client.get(f"/api/documents/view?name={self.doc_name}.pdf")
            self.assertEqual(view_resp.status_code, 200, view_resp.text)
            self.assertEqual(view_resp.headers["content-type"], "application/pdf")
            self.assertTrue(view_resp.content.startswith(b"%PDF"))

            # 2. /api/documents/page-image renders exact page 2 PNG
            img_resp = self.client.get(f"/api/documents/page-image?section={self.doc_name}&page=2")
            self.assertEqual(img_resp.status_code, 200, img_resp.text)
            self.assertEqual(img_resp.headers["content-type"], "image/png")
            self.assertTrue(img_resp.content.startswith(b"\x89PNG"))

            # 3. /api/documents/extracted-image serves p2_img0.png & blocks traversal
            ext_resp = self.client.get(
                f"/api/documents/extracted-image?doc_id={self.doc_id}&filename=p2_img0.png"
            )
            self.assertEqual(ext_resp.status_code, 200)
            self.assertTrue(ext_resp.content.startswith(b"\x89PNG"))

            bad_resp = self.client.get(
                f"/api/documents/extracted-image?doc_id={self.doc_id}&filename=../../secret.png"
            )
            self.assertEqual(bad_resp.status_code, 400)

            # 4. /api/documents/content returns total_pages, URLs, extracted images, clean text
            cnt_resp = self.client.get(
                f"/api/documents/content?section={self.doc_name}&page=2"
            )
            self.assertEqual(cnt_resp.status_code, 200)
            payload = cnt_resp.json()
            self.assertTrue(payload["found"])
            self.assertEqual(payload["page"], 2)
            self.assertEqual(payload["total_pages"], 2)
            self.assertTrue(payload["has_pdf"])
            self.assertIn("/api/documents/view", payload["pdf_url"])
            self.assertIn("/api/documents/page-image", payload["page_image_url"])
            self.assertEqual(len(payload["extracted_images"]), 1)
            self.assertIn("Revenue Rs 57,553 Cr", payload["content"])
            self.assertNotIn("C:\\Users\\fake", payload["content"])


if __name__ == "__main__":
    unittest.main()
