# Nimbus | Google Drive document Q&A

A single-user FastAPI service for asking questions about a Google Drive folder. The included fictional Nimbus Retail dataset also runs entirely locally. Ollama handles both embedding and generation. No model API key is needed.

## Run the sample

Use Python 3.12 and Ollama. Start Ollama Desktop or run `ollama serve` in another terminal. From the directory containing this README run

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
ollama pull nomic-embed-text
ollama pull llama3.2:3b
export LOCAL_FOLDER="$PWD/nimbus_sample_data/drive_upload"
uvicorn api.main:app --port 8000
```

Open http://127.0.0.1:8000/docs or use a second terminal.

```sh
curl -sS -X POST http://127.0.0.1:8000/sync-drive
curl -sS http://127.0.0.1:8000/ask -H 'Content-Type: application/json' \
  -d '{"query":"What is our refund policy?"}'
curl -sS http://127.0.0.1:8000/ask -H 'Content-Type: application/json' \
  -d '{"query":"What is the hotel limit for grade G7 in a Tier 2 city?","folder":"Policies"}'
```

The first sample sync produced 43 chunks from nine documents. It skipped an image, a locked PDF, a damaged PDF and an empty file. Archive and Restricted directories are excluded before traversal. The first sync can take longer while OCR and the models load.

## Connect Google Drive

1. Enable the [Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com) in a Google Cloud project. In [Service Accounts](https://console.cloud.google.com/iam-admin/serviceaccounts), create a service account and share only the intended root folder with its email as Viewer. Open that service account and select **Keys → Add key → Create new key → JSON**. Store the downloaded file outside this checkout with owner-only permissions. Never commit it. See [Google’s credential guide](https://developers.google.com/workspace/guides/create-credentials).
2. For the fixture, create Nimbus_RAG_Test in Drive. Upload the contents of `nimbus_sample_data/drive_upload`, preserving subfolders. Save both DOCX files as native Google Docs and remove their original DOCX copies. Keep the sync_changes folder outside the indexed root.
3. Stop the sample server and set the folder ID from the Drive folder URL. Use the ID after /folders/ without query parameters.

```sh
unset LOCAL_FOLDER
export GOOGLE_APPLICATION_CREDENTIALS=/absolute/path/to/service-account.json
export DRIVE_FOLDER_ID='replace-with-folder-id'
export INDEX_DB=drive.sqlite
uvicorn api.main:app --port 8000
```

Call the same two endpoints. Confirm the returned citations have source `gdrive` and real Drive document IDs. The connector uses Google Application Default Credentials with the drive.readonly scope. A 403 can indicate missing scope, a disabled API or insufficient access. Verify sharing if the inventory is empty. Native Docs are exported as DOCX to preserve table cells. Google Docs names may lack extensions.

Follow `nimbus_sample_data/sync_changes/INSTRUCTIONS.txt` in Drive and sync again. Expect 10 days instead of 14, SOP-SEC-014.txt as the security source and no intern leave answer. A changed Drive export may trigger re-embedding even for a rename if the exported bytes differ.

## API and results

POST /sync-drive takes no body. It returns indexed, renamed, unchanged, deleted and total chunk counts, plus skipped paths and reasons. Unchanged includes previously skipped files. POST /ask takes a nonblank query up to 1,500 characters and optional exact doc_id and relative folder filters. A folder includes its descendants. The response includes answer, unique source names and citations with doc_id, file_name, path, source, page and supporting text. TXT and DOCX use logical page 1. Invalid inputs return 422. Upstream failures return 502.

Example response with the citation text omitted for brevity

```json
{
  "answer": "Payment terms: 45 days from invoice date.",
  "sources": ["Vendor_Agreement_Scanned.pdf"]
}
```

See [examples.json](examples.json) for all eleven recorded local questions and outputs. Exact wording varies by model version. Unsupported questions get an abstention with empty sources and citations.

## Architecture

- **connectors/drive.py** walks paginated folders, skips trash and excluded directories, retries transient errors and downloads changed files by stable ID. Local mode uses device and inode for identity and hashes bytes on every scan.
- **processing/parse.py** normalizes Unicode and whitespace, falls back to Latin-1 for TXT and uses PyMuPDF, python-docx and RapidOCR. It labels table rows, drops obvious injected assistant directives and preserves page boundaries. Paragraphs and lines are packed into chunks of up to 1,050 characters with one line of overlap when it fits.
- **embedding/models.py** calls Ollama in batches of up to 24 chunks per document. It normalizes vectors and uses separate search_document and search_query prefixes. Set OLLAMA_URL, EMBED_MODEL or CHAT_MODEL to override defaults. Use compatible embedding prefixes and recalibrate retrieval thresholds if switching models.
- **search/index.py** persists file revisions, hashes, chunk text and vectors in SQLite. A complete listing precedes deletion. A failed download or embedding rolls back the sync. Malformed revisions replace stale content with a skipped status. Changing source root or embedding model resets the database. Use separate INDEX_DB paths to retain multiple corpora.
- **Retrieval** builds exact cosine FAISS indexes for up to four recent filter combinations. Lexical overlap and exact table keys refine vector similarity. Up to five passages go to the LLM as untrusted data. Structured answers are checked for valid citation IDs and unexpected numbers. A single matching passage can supply a missing citation. An exact table row can be returned when generation drops the value. Successful sync clears both FAISS snapshots and the 128-entry answer cache.
- **api/main.py** runs blocking operations in FastAPI's worker pool. A process lock serializes sync and queries for consistency. Use one server worker. This design targets small folders. Larger deployments should move ingestion to a queue and use a persistent vector service.

## Verification

```sh
python -m pytest -q
RUN_MODELS=1 python -m pytest -q
python evaluate.py
```

The first command uses mocked Drive responses and deterministic model doubles. The second additionally exercises all eleven queries through FastAPI, real OCR and Ollama, then edits, renames and deletes files in a temporary copy and checks the results. The last command refreshes examples.json from the original local dataset using demo.sqlite. Live Google authorization and native export require the Drive setup above.

## Optional Docker run

With Ollama accessible from Docker Desktop on the host, run

```sh
docker build -t nimbus-rag .
docker run --rm -p 127.0.0.1:8000:8000 -v nimbus-index:/data \
  -v "$PWD/nimbus_sample_data/drive_upload:/sample:ro" \
  -e LOCAL_FOLDER=/sample -e OLLAMA_URL=http://host.docker.internal:11434 nimbus-rag
```

For Drive, replace the sample bind mount and LOCAL_FOLDER with a read-only credential mount, GOOGLE_APPLICATION_CREDENTIALS pointing to it and DRIVE_FOLDER_ID.

## Operating limits

Keep this unauthenticated demo on localhost. All callers can see the indexed corpus and evidence. Folder exclusions are a sample convention, not per-user Drive permission enforcement. Access changes take effect after a successful sync. Protect the SQLite file as sensitive data. Before shared deployment add authentication and enforce document ACLs at retrieval time. OCR on fully image-based pages, prompt filtering and citation checks are best effort. Inspect quoted evidence for consequential decisions. Rebuild the index after changing parsing rules or to retry unchanged parse failures.
