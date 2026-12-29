import hashlib
import re
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from threading import Lock

import faiss
import numpy as np

from connectors.drive import FORMATS
from embedding import models
from processing.parse import chunks

UNKNOWN = "I couldn't find that in the indexed documents."


def terms(text):
    return set(re.findall(r"[a-z0-9]+", text.lower())) - {
        "a",
        "an",
        "the",
        "what",
        "is",
        "are",
        "our",
        "how",
        "many",
        "does",
        "do",
        "i",
        "if",
        "my",
        "in",
        "of",
        "on",
        "for",
        "to",
        "with",
        "when",
        "should",
        "get",
        "company",
        "policy",
        "policies",
        "it",
        "about",
        "can",
        "you",
        "tell",
        "me",
    }


class Index:
    def __init__(self, db, source):
        self.db, self.source = db, source
        self.lock = Lock()
        with closing(sqlite3.connect(db)) as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,path TEXT,rev TEXT,digest TEXT,status TEXT);
            CREATE TABLE IF NOT EXISTS chunks(doc_id TEXT,page INTEGER,chunk_text TEXT,embedding BLOB);
            CREATE INDEX IF NOT EXISTS by_doc ON chunks(doc_id);
            CREATE TABLE IF NOT EXISTS config(scope TEXT);
            """)
            scope = repr((source.source, str(source.root), models.MODEL, "v1"))
            if con.execute("SELECT * FROM config").fetchone() != (scope,):
                with con:
                    con.execute("DELETE FROM files")
                    con.execute("DELETE FROM chunks")
                    con.execute("DELETE FROM config")
                    con.execute("INSERT INTO config VALUES(?)", (scope,))
        self.snapshot = lru_cache(maxsize=4)(self._snapshot)
        self.cached = lru_cache(maxsize=128)(self._ask)

    def sync(self):
        with self.lock, closing(sqlite3.connect(self.db)) as con, con:
            inventory = {f.id: f for f in self.source.files()}
            old = {row[0]: row[1:] for row in con.execute("SELECT * FROM files")}
            removed = old.keys() - inventory.keys()
            for id_ in removed:
                con.execute("DELETE FROM chunks WHERE doc_id=?", (id_,))
                con.execute("DELETE FROM files WHERE id=?", (id_,))
            stats = {
                "deleted": len(removed),
                "unchanged": 0,
                "renamed": 0,
                "indexed": 0,
                "skipped": [],
            }
            for f in inventory.values():
                path, rev, digest, status = old.get(f.id, (None,) * 4)
                kind = FORMATS.get(f.mime)
                if rev == f.revision and status:
                    stats["unchanged" if path == f.path else "renamed"] += 1
                else:
                    data = self.source.read(f) if kind else b""
                    checksum = hashlib.sha256(data).hexdigest()
                    if kind and digest == checksum and status == "ok":
                        stats["unchanged" if path == f.path else "renamed"] += 1
                    else:
                        con.execute("DELETE FROM chunks WHERE doc_id=?", (f.id,))
                        status = "unsupported"
                        if kind:
                            try:
                                parts = list(chunks(data, kind))
                            except Exception as exc:  # noqa: BLE001 - isolate malformed documents
                                status = (
                                    "encrypted"
                                    if str(exc) == "encrypted"
                                    else "parse error"
                                )
                            else:
                                status = "empty"
                                if parts:
                                    vectors = models.embed([s for _, s in parts])
                                    con.executemany(
                                        "INSERT INTO chunks VALUES(?,?,?,?)",
                                        [
                                            (f.id, p, s, v.tobytes())
                                            for (p, s), v in zip(
                                                parts, vectors, strict=True
                                            )
                                        ],
                                    )
                                    status = "ok"
                                    stats["indexed"] += 1
                    digest = checksum
                if status != "ok":
                    stats["skipped"].append({"path": f.path, "reason": status})
                con.execute(
                    "INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)",
                    (f.id, f.path, f.revision, digest, status),
                )
            con.commit()
            self.snapshot.cache_clear()
            self.cached.cache_clear()
            stats["chunks"] = con.execute("SELECT count(*) FROM chunks").fetchone()[0]
            return stats

    def ask(self, query, doc_id=None, folder=None):
        with self.lock:
            return self.cached(query, doc_id, folder)

    def _snapshot(self, doc_id, folder):
        with closing(sqlite3.connect(self.db)) as con:
            rows = [
                r
                for r in con.execute(
                    """SELECT id,path,page,chunk_text,embedding
                FROM chunks JOIN files ON files.id=chunks.doc_id WHERE (? IS NULL OR id=?)""",
                    (doc_id, doc_id),
                )
                if not folder or r[1].startswith(folder.strip("/") + "/")
            ]
        if not rows:
            return [], None
        matrix = np.stack([np.frombuffer(r[-1], dtype="float32") for r in rows])
        index = faiss.IndexFlatIP(matrix.shape[1])
        index.add(matrix)
        return rows, index

    def _ask(self, query, doc_id, folder):
        empty = {"answer": UNKNOWN, "sources": [], "citations": []}
        rows, index = self.snapshot(doc_id, folder)
        if not rows:
            return empty
        scores, ids = index.search(models.embed([query], query=True), len(rows))
        wanted = terms(query)
        ranked = []
        for score, i in zip(scores[0], ids[0]):
            uid, path, page, body, _ = rows[i]
            name = Path(path).name
            matched = wanted & terms(name + " " + body)
            if not matched and score < 0.75:
                continue
            if wanted and len(matched) / len(wanted) < 0.45 and score < 0.71:
                continue
            # Select an exact table row when the question specifies its key.
            records = [s for s in body.splitlines() if " | " in s]
            if records:
                exact = [
                    s
                    for s in records
                    if terms(s.split(" | ")[0].split(":", 1)[-1]) <= wanted
                ]
                if exact:
                    body = "\n".join(exact)
                    score += 0.4
            rank = float(score) + 0.32 * len(matched) / max(1, len(wanted))
            ranked.append(
                (
                    rank,
                    {
                        "doc_id": uid,
                        "file_name": name,
                        "path": path,
                        "page": page,
                        "source": self.source.source,
                        "text": body,
                    },
                )
            )
        ranked.sort(key=lambda pair: -pair[0])
        if not ranked:
            return empty
        hits = [r for score, r in ranked[:5] if score >= ranked[0][0] - 0.13]
        result = models.answer(
            query,
            [
                {"id": i, "document": h["file_name"], "text": h["text"]}
                for i, h in enumerate(hits, 1)
            ],
        )
        cited = [
            hits[i - 1]
            for i in dict.fromkeys(result["citations"])
            if 1 <= i <= len(hits)
        ]
        # A single excerpt has an unambiguous source even if the model omits its ID.
        if (
            not result["citations"]
            and len(hits) == 1
            and terms(result["answer"]) & terms(hits[0]["text"])
        ):
            cited = hits
        if (
            len(hits) == 1
            and " | " in hits[0]["text"]
            and "\n" not in hits[0]["text"]
            and not re.search(r"\d", result["answer"])
            and terms(hits[0]["text"].split(" | ")[0].split(":")[-1]) <= wanted
        ):
            # Return the exact labelled row if generation loses the numeric value.
            result["answer"] = hits[0]["text"]
            cited = hits
        if not cited or not re.search(r"\w", result["answer"]):
            return empty
        evidence = " ".join(h["text"] for h in cited)

        def numbers(s):
            return set(re.findall(r"\d+(?:\.\d+)?", s.replace(",", "")))

        if not numbers(result["answer"]) <= numbers(evidence + " " + query):
            return empty
        return {
            "answer": result["answer"],
            "sources": list(dict.fromkeys(h["file_name"] for h in cited)),
            "citations": cited,
        }
