"""Unit tests for direct PageIndex ingestion pipeline (no OpenKB CLI/wiki compilation)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from rag.openkb_pipeline import (  # noqa: E402
    _build_pageindex_command,
    _build_subprocess_env,
    build_doc_name,
    ingest_via_openkb_pageindex,
    ingest_via_pageindex,
)


class TestDirectPageIndexPipeline(unittest.TestCase):
    def test_doc_name_and_provider_env(self) -> None:
        self.assertEqual(
            build_doc_name("2026_Nov_2026_Transcript.pdf", "SOLARINDS", force_symbol_prefix=True),
            "SOLARINDS_2026_Nov_2026_Transcript",
        )
        self.assertEqual(
            build_doc_name("SOLARINDS_2026_Annual.pdf", "SOLARINDS", force_symbol_prefix=True),
            "SOLARINDS_2026_Annual",
        )
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "openkb_wiki"
            kb.mkdir(parents=True)
            (kb / ".env").write_text(
                'DEEPSEEK_API_KEY="sk-test-ds"\nPAGEINDEX_API_KEY="pi-cloud-key"\n',
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "", "PAGEINDEX_API_KEY": ""}, clear=False):
                env = _build_subprocess_env(kb, "deepseek/deepseek-flash")
                self.assertEqual(env["DEEPSEEK_API_KEY"], "sk-test-ds")
                self.assertEqual(env["LLM_API_KEY"], "sk-test-ds")
                self.assertEqual(env["PAGEINDEX_API_KEY"], "pi-cloud-key")

    def test_build_pageindex_command_has_no_openkb_and_passes_flags(self) -> None:
        cmd = _build_pageindex_command(
            sys.executable,
            Path("/tmp/doc.pdf"),
            Path("/tmp/kb/.openkb"),
            Path("/tmp/doc.pageindex_out.json"),
            model="deepseek/deepseek-flash",
            total_pages=25,
            max_concurrency=12,
            add_summary=False,
            add_desc=False,
            fast_mode=True,
        )
        self.assertEqual(cmd[0], sys.executable)
        self.assertIn("PageIndexClient", cmd[3])
        self.assertNotIn("openkb", cmd[3])
        self.assertEqual(cmd[7], "deepseek/deepseek-flash")
        self.assertEqual(cmd[8], "25")
        self.assertEqual(cmd[9], "12")
        self.assertEqual(cmd[10:13], ["0", "0", "1"])

    def test_ingest_via_pageindex_streams_progress_and_writes_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / ".openkb").mkdir(parents=True)

            def _fake_popen(cmd, **kwargs):
                staged_path = Path(cmd[4])
                out_json = Path(cmd[6])
                out_json.write_text(
                    json.dumps(
                        {
                            "doc_id": "pi-doc-1",
                            "mode": "pageindex_local",
                            "doc_description": "Solar Industries Q2 FY27 earnings transcript",
                            "structure": [
                                {
                                    "node_id": "0000",
                                    "title": "Opening Remarks",
                                    "start_index": 1,
                                    "end_index": 2,
                                }
                            ],
                            "pages": [
                                {"page": 1, "content": "Defence revenue expanded sharply."},
                                {"page": 2, "content": "Guided Pinaka order pipeline update."},
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                proc = MagicMock()
                proc.stdout = iter(
                    [
                        f"[pageindex] mode=pageindex_local model=deepseek/deepseek-flash pages=1\n",
                        "start find_toc_pages\n",
                        "start generate_toc_init\n",
                        "start verify_toc\n",
                        "[pageindex] doc_id=pi-doc-1\n",
                        "[pageindex] complete nodes=1\n",
                    ]
                )
                proc.wait.return_value = 0
                self.assertTrue(staged_path.exists())
                return proc

            stages: list[tuple[int, str]] = []
            md_bytes = b"# Solar Industries Q2 FY27 Transcript\n\nDefence revenue expanded sharply.\n"

            with (
                patch("rag.openkb_pipeline.resolve_pageindex_python", return_value=sys.executable),
                patch("rag.openkb_pipeline.subprocess.Popen", side_effect=_fake_popen),
            ):
                res = ingest_via_pageindex(
                    filename="2026_Nov_2026_Transcript.md",
                    symbol="SOLARINDS",
                    doc_type="concall",
                    wiki_dir=str(kb),
                    content_bytes=md_bytes,
                    minio_key="concall/solarinds/2026_Nov_2026_Transcript.md",
                    progress_cb=lambda pct, st, _p, _t: stages.append((pct, st)),
                )

            self.assertEqual(res.doc_name, "SOLARINDS_2026_Nov_2026_Transcript")
            self.assertEqual(res.mode, "pageindex_local")
            self.assertIs(ingest_via_openkb_pageindex, ingest_via_pageindex)

            summary_md = kb / "wiki" / "summaries" / "SOLARINDS_2026_Nov_2026_Transcript.md"
            src_json = kb / "wiki" / "sources" / "SOLARINDS_2026_Nov_2026_Transcript.json"
            self.assertTrue(summary_md.exists())
            self.assertTrue(src_json.exists())
            summary_text = summary_md.read_text(encoding="utf-8")
            self.assertIn('symbol: "SOLARINDS"', summary_text)
            self.assertIn("Opening Remarks", summary_text)
            self.assertTrue(any(pct == 100 for pct, _ in stages))

            db_path = kb / ".openkb" / "pageindex.db"
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                row = conn.execute(
                    "SELECT doc_name, doc_description FROM documents WHERE doc_id = ?",
                    ("pi-doc-1",),
                ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "SOLARINDS_2026_Nov_2026_Transcript")
            self.assertIn("[SYMBOL: SOLARINDS]", row[1])

    def test_ingest_engine_routing_deepseek_vs_pageindex_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / ".openkb").mkdir(parents=True)
            (kb / ".env").write_text(
                'PAGEINDEX_API_KEY="pi-key-123"\nDEEPSEEK_API_KEY="ds-key-456"\n',
                encoding="utf-8",
            )
            captured_envs: list[tuple[dict, list[str]]] = []

            def _fake_popen(cmd, **kwargs):
                captured_envs.append((dict(kwargs["env"]), list(cmd)))
                out_json = Path(cmd[6])
                out_json.write_text(
                    json.dumps(
                        {
                            "doc_id": "doc-eng",
                            "mode": "pageindex_cloud" if kwargs["env"].get("PAGEINDEX_API_KEY") else "pageindex_local",
                            "doc_description": "Test",
                            "structure": [{"node_id": "0000", "title": "Intro", "start_index": 1, "end_index": 1}],
                            "pages": [{"page": 1, "content": "Hello"}],
                        }
                    ),
                    encoding="utf-8",
                )
                proc = MagicMock()
                proc.stdout = iter(["[pageindex] complete nodes=1\n"])
                proc.wait.return_value = 0
                return proc

            with (
                patch("rag.openkb_pipeline.resolve_pageindex_python", return_value=sys.executable),
                patch("rag.openkb_pipeline.subprocess.Popen", side_effect=_fake_popen),
                patch.dict("os.environ", {"PAGEINDEX_API_KEY": "pi-key-123", "DEEPSEEK_API_KEY": "ds-key-456"}, clear=False),
            ):
                res_ds = ingest_via_pageindex(
                    filename="a.md",
                    symbol="HAL",
                    wiki_dir=str(kb),
                    content_bytes=b"# Intro\nHello",
                    ingest_engine="deepseek_api",
                )
                res_pi = ingest_via_pageindex(
                    filename="b.md",
                    symbol="HAL",
                    wiki_dir=str(kb),
                    content_bytes=b"# Intro\nHello",
                    ingest_engine="pageindex_api",
                )
                with self.assertRaises(ValueError):
                    ingest_via_pageindex(
                        filename="c.md",
                        symbol="HAL",
                        wiki_dir=str(kb),
                        content_bytes=b"# Intro\nHello",
                        ingest_engine="invalid_engine",
                    )

            self.assertEqual(res_ds.mode, "pageindex_local")
            self.assertEqual(captured_envs[0][0].get("PAGEINDEX_API_KEY"), "")
            self.assertEqual(captured_envs[0][1][7], "deepseek/deepseek-flash")
            self.assertEqual(captured_envs[0][1][13], "0")
            self.assertEqual(res_pi.mode, "pageindex_cloud")
            self.assertEqual(captured_envs[1][0].get("PAGEINDEX_API_KEY"), "pi-key-123")
            self.assertEqual(captured_envs[1][1][13], "1")

    def test_deepseek_engine_not_hijacked_by_cwd_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / ".openkb").mkdir(parents=True)
            (kb / ".env").write_text(
                'PAGEINDEX_API_KEY="should-not-trigger-cloud"\nDEEPSEEK_API_KEY="ds-key-test"\n',
                encoding="utf-8",
            )
            res = ingest_via_pageindex(
                filename="dotenv_guard.md",
                symbol="HFCL",
                doc_type="concall",
                wiki_dir=str(kb),
                content_bytes=b"# Q2 FY27 Call\nOptical fibre demand increased.\n",
                ingest_engine="deepseek_api",
            )
            self.assertEqual(res.mode, "pageindex_local")


if __name__ == "__main__":
    unittest.main()
