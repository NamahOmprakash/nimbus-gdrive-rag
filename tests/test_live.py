"""Opt-in end-to-end run with real OCR, embeddings, generation and HTTP routes."""

import os
import shutil

import pytest
from fastapi.testclient import TestClient

from api.main import app
from evaluate import questions, root
from search.index import UNKNOWN


@pytest.mark.skipif(not os.getenv("RUN_MODELS"), reason="requires local Ollama")
def test_sample(tmp_path, monkeypatch):
    folder = tmp_path / "sample"
    shutil.copytree(root / "drive_upload", folder)
    monkeypatch.delenv("DRIVE_FOLDER_ID", raising=False)
    monkeypatch.setenv("LOCAL_FOLDER", str(folder))
    monkeypatch.setenv("INDEX_DB", str(tmp_path / "index.sqlite"))
    with TestClient(app) as client:

        def ask(i):
            response = client.post("/ask", json={"query": questions[i]})
            response.raise_for_status()
            return response.json()

        stats = client.post("/sync-drive").json()
        assert stats["indexed"] == 9 and len(stats["skipped"]) == 4
        answers = [ask(i) for i in range(11)]
        for r, expected in zip(
            answers,
            [
                "14",
                "2,000",
                "6",
                "6400",
                "2",
                "laptop",
                "25,000",
                "45",
                "tuesday",
                UNKNOWN,
                UNKNOWN,
            ],
            strict=True,
        ):
            assert expected.lower().replace(",", "") in r["answer"].lower().replace(
                ",", ""
            ), r
            assert bool(r["sources"]) == (expected != UNKNOWN)
        shutil.copyfile(
            root / "sync_changes/Refund_Policy.pdf",
            folder / "Policies/Refund_Policy.pdf",
        )
        (folder / "SOPs/IT_Security_SOP.txt").rename(folder / "SOPs/SOP-SEC-014.txt")
        (folder / "HR/Leave_Policy.docx").unlink()
        stats = client.post("/sync-drive").json()
        assert (stats["indexed"], stats["renamed"], stats["deleted"]) == (1, 1, 1)
        assert "10 days" in ask(0)["answer"]
        assert ask(5)["sources"] == ["SOP-SEC-014.txt"]
        assert ask(2)["answer"] == UNKNOWN
