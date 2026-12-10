"""Unit tests for vectorless DeepSeek-backed OpenKB + PageIndex pipeline."""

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
    _build_openkb_command,
    _build_subprocess_env,
    build_doc_name,
    ingest_via_openkb_pageindex,
)


class TestOpenKBPipeline(unittest.TestCase):
    def test_doc_name_and_deepseek_env(self) -> None:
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
            (kb / ".env").write_text('DEEPSEEK_API_KEY="sk-test-ds"\n', encoding="utf-8")
            with patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""}, clear=False):
                env = _build_subprocess_env(kb, "deepseek/deepseek-flash")
                self.assertEqual(env["DEEPSEEK_API_KEY"], "sk-test-ds")
                self.assertEqual(env["LLM_API_KEY"], "sk-test-ds")

    def test_fast_command_disables_throttle_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "openkb.exe"
            fake_exe.write_text("", encoding="utf-8")
            with patch("rag.openkb_pipeline.shutil.which", return_value=sys.executable):
                cmd = _build_openkb_command(str(fake_exe), Path(tmp) / "kb", Path(tmp) / "doc.pdf")
            self.assertEqual(cmd[0], sys.executable)
            self.assertIn("_throttle = lambda: None", cmd[3])

            with patch.dict("os.environ", {"OPENKB_FAST_PAGEINDEX": "0"}, clear=False):
                cmd_std = _build_openkb_command(str(fake_exe), Path(tmp) / "kb", Path(tmp) / "doc.pdf")
            self.assertEqual(cmd_std[0], str(fake_exe))

    def test_ingest_via_openkb_pageindex_streams_progress_and_syncs_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "kb"
            (kb / "wiki" / "summaries").mkdir(parents=True)
            (kb / ".openkb").mkdir(parents=True)

            summary_md = kb / "wiki" / "summaries" / "SOLARINDS_2026_Nov_2026_Transcript.md"
            db_path = kb / ".openkb" / "pageindex.db"

            def _fake_popen(cmd, **kwargs):
                summary_md.write_text(
                    '---\ntype: "Summary"\ndoc_type: pageindex\n---\n\n'
                    "## Opening Remarks (pages 1-2)\nSolar Industries Q2 FY27 concall summary.\n",
                    encoding="utf-8",
                )
                with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS collections (name TEXT PRIMARY KEY, created_at TIMESTAMP)"
                    )
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS documents ("
                        "doc_id TEXT PRIMARY KEY, collection_name TEXT NOT NULL, doc_name TEXT, "
                        "doc_description TEXT, file_path TEXT, file_hash TEXT, doc_type TEXT NOT NULL, "
                        "structure JSON, pages JSON, created_at TIMESTAMP)"
                    )
                    conn.execute(
                        "INSERT INTO documents VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "doc-1",
                            "default",
                            "SOLARINDS_2026_Nov_2026_Transcript.pdf",
                            "Q2 FY27 transcript",
                            "",
                            "abc",
                            "pdf",
                            json.dumps([{"node_id": "0000", "title": "Opening Remarks", "start_index": 1, "end_index": 2}]),
                            json.dumps([{"page": 1, "content": "Opening remarks"}]),
                            "2026-12-08 00:00:00",
                        ),
                    )
                    conn.commit()
                proc = MagicMock()
                proc.stdout = iter([
                    "Adding: SOLARINDS_2026_Nov_2026_Transcript.pdf\n",
                    "Long document detected (12 pages >= 10 threshold)\n",
                    "start generate_toc_init\n",
                    "Compiling long doc (doc_id=doc-1)\n",
                    "[OK] SOLARINDS_2026_Nov_2026_Transcript.pdf added to knowledge base.\n",
                ])
                proc.wait.return_value = 0
                return proc

            stages: list[tuple[int, str]] = []
            md_bytes = b"# Solar Industries Q2 FY27 Transcript\n\nDefence revenue expanded sharply.\n"

            with (
                patch("rag.openkb_pipeline.resolve_openkb_exe", return_value="openkb.exe"),
                patch("rag.openkb_pipeline.subprocess.Popen", side_effect=_fake_popen),
            ):
                res = ingest_via_openkb_pageindex(
                    filename="2026_Nov_2026_Transcript.md",
                    symbol="SOLARINDS",
                    doc_type="concall",
                    wiki_dir=str(kb),
                    content_bytes=md_bytes,
                    minio_key="concall/solarinds/2026_Nov_2026_Transcript.md",
                    progress_cb=lambda pct, st, _p, _t: stages.append((pct, st)),
                )

            self.assertEqual(res.doc_name, "SOLARINDS_2026_Nov_2026_Transcript")
            self.assertEqual(res.mode, "openkb_pageindex")
            self.assertIn('symbol: "SOLARINDS"', summary_md.read_text(encoding="utf-8"))
            self.assertTrue(any(pct == 100 for pct, _ in stages))
            with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
                names = [r[0] for r in conn.execute("SELECT doc_name FROM documents").fetchall()]
            self.assertEqual(names, ["SOLARINDS_2026_Nov_2026_Transcript"])


if __name__ == "__main__":
    unittest.main()
