import shutil
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from fastapi.testclient import TestClient

from api.main import app
from connectors import drive as drive_mod
from connectors.drive import DOC, FOLDER, WORD, Drive
from embedding import models
from processing.parse import chunks
from search.index import UNKNOWN

DATA = Path("nimbus_sample_data/drive_upload")


def test_oauth_credentials_flow_and_refresh(tmp_path, monkeypatch):
    secrets = tmp_path / "client_secret.json"
    secrets.write_text("{}", encoding="utf-8")
    token = tmp_path / "token.json"
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRETS", str(secrets))
    monkeypatch.setenv("GOOGLE_OAUTH_TOKEN", str(token))

    fresh = Mock(valid=True, expired=False, refresh_token="r1")
    fresh.to_json.return_value = '{"token": "fresh"}'
    flow = Mock(run_local_server=Mock(return_value=fresh))
    from_file = Mock(return_value=flow)
    monkeypatch.setattr(drive_mod.InstalledAppFlow, "from_client_secrets_file", from_file)

    assert drive_mod.load_credentials() is fresh
    assert token.read_text(encoding="utf-8") == '{"token": "fresh"}'
    from_file.assert_called_once_with(str(secrets), drive_mod.SCOPES)

    expired = Mock(valid=True, expired=True, refresh_token="r1")
    expired.to_json.return_value = '{"token": "refreshed"}'
    monkeypatch.setattr(
        drive_mod.Credentials, "from_authorized_user_file", Mock(return_value=expired)
    )
    assert drive_mod.load_credentials() is expired
    assert expired.refresh.call_count == 1
    assert token.read_text(encoding="utf-8") == '{"token": "refreshed"}'


def test_adc_credentials_fallback(monkeypatch):
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRETS", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_TOKEN", raising=False)
    sentinel = object()
    default = Mock(return_value=(sentinel, "proj"))
    monkeypatch.setattr(drive_mod.google.auth, "default", default)
    assert drive_mod.load_credentials() is sentinel
    default.assert_called_once_with(scopes=drive_mod.SCOPES)


def test_drive_export_pagination_and_scope():
    drive = Drive.__new__(Drive)
    drive.root = "root"

    def item(id_, mime):
        return {"id": id_, "name": id_, "version": "2", "mimeType": mime}

    drive.get = Mock(
        side_effect=[
            Mock(
                json=lambda: {
                    "files": [item("HR", FOLDER), item("Restricted", FOLDER)],
                    "nextPageToken": "next",
                }
            ),
            Mock(json=lambda: {"files": [item("sop", "text/plain")]}),
            Mock(json=lambda: {"files": [item("leave", DOC)]}),
            Mock(content=b"doc"),
            Mock(content=b"txt"),
        ]
    )
    txt, doc = list(drive.files())
    assert doc.path == "HR/leave"
    assert drive.get.call_args_list[1].kwargs["pageToken"] == "next"
    assert drive.read(doc) == b"doc"
    drive.get.assert_called_with("/leave/export", mimeType=WORD)
    assert drive.read(txt) == b"txt"
    drive.get.assert_called_with("/sop", alt="media", supportsAllDrives=True)


@pytest.mark.parametrize(
    "path,expected",
    [
        ("Policies/Travel_Expense_Policy.pdf", "G7, Tier 2 | Hotel (INR): 6400"),
        ("HR/Leave_Policy.docx", "Intern | Earned: 6"),
        ("Edge_Cases/Cafeteria_Notice_latin1.txt", "crème brûlée"),
        ("Edge_Cases/Supplier_Email.txt", "Tuesday and Friday"),
    ],
)
def test_parsing(path, expected):
    text = " ".join(
        s for _, s in chunks((DATA / path).read_bytes(), path.split(".")[-1])
    )
    assert expected in text and "365 days" not in text


def test_incremental(tmp_path, monkeypatch):
    root = tmp_path / "drive"
    root.mkdir()
    shutil.copytree(DATA / "Policies", root / "Policies")
    shutil.copytree(DATA / "Restricted", root / "Restricted")
    shutil.copytree(DATA / "Archive", root / "Archive")
    shutil.copy(DATA / "SOPs/IT_Security_SOP.txt", root)
    shutil.copy(DATA / "HR/Leave_Policy.docx", root)
    db = tmp_path / "db"
    monkeypatch.setenv("INDEX_DB", str(db))
    monkeypatch.setenv("LOCAL_FOLDER", str(root))
    monkeypatch.delenv("DRIVE_FOLDER_ID", raising=False)

    def embed(texts, query=False):
        return np.ones((len(texts), 1), dtype="float32")

    monkeypatch.setattr(models, "embed", embed)
    generate = Mock(side_effect=lambda q, p: {"answer": p[0]["text"], "citations": [1]})
    monkeypatch.setattr(models, "answer", generate)
    with TestClient(app) as client:

        def sync():
            return client.post("/sync-drive").json()

        def ask(**kwargs):
            return client.post(
                "/ask", json=dict(query="refund policy", **kwargs)
            ).json()

        assert sync()["indexed"] == 5
        assert sync()["unchanged"] == 5
        assert "14 days" in ask()["answer"]
        ask()
        assert generate.call_count == 1
        assert ask(folder="HR")["answer"] == UNKNOWN
        assert client.post("/ask", json={"query": " "}).status_code == 422
        shutil.copyfile(
            DATA.parent / "sync_changes/Refund_Policy.pdf",
            root / "Policies/Refund_Policy.pdf",
        )
        (root / "IT_Security_SOP.txt").rename(root / "SOP-SEC-014.txt")
        (root / "Leave_Policy.docx").unlink()
        with monkeypatch.context() as m:
            m.setattr(models, "embed", Mock(side_effect=RuntimeError))
            assert client.post("/sync-drive").status_code == 502
            with sqlite3.connect(db) as con:
                assert con.execute("SELECT count(*) FROM files").fetchone() == (5,)
        stats = sync()
        assert (stats["indexed"], stats["renamed"], stats["deleted"]) == (1, 1, 1)
        assert "10 days" in ask()["answer"]
        with sqlite3.connect(db) as con:
            paths = [r[0] for r in con.execute("SELECT path FROM files")]
            assert "SOP-SEC-014.txt" in paths and "Leave_Policy.docx" not in paths
