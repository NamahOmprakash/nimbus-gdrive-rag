import hashlib
import os
from dataclasses import dataclass
from mimetypes import guess_type
from pathlib import Path

import google.auth
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
DOC = "application/vnd.google-apps.document"
FOLDER = "application/vnd.google-apps.folder"
WORD = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FORMATS = {DOC: "docx", WORD: "docx", "application/pdf": "pdf", "text/plain": "txt"}
EXCLUDE = {"restricted", "archive"}


def _save_token(path: Path, creds: Credentials) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(creds.to_json(), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_credentials():
    client_secrets = os.getenv("GOOGLE_OAUTH_CLIENT_SECRETS")
    token_env = os.getenv("GOOGLE_OAUTH_TOKEN")
    if client_secrets or token_env:
        token_path = Path(token_env or "token.json").expanduser()
        creds = None
        if token_path.exists():
            creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                _save_token(token_path, creds)
            except RefreshError:
                creds = None
        if not creds or not creds.valid:
            if not client_secrets:
                raise RuntimeError(
                    "OAuth token missing or expired; set GOOGLE_OAUTH_CLIENT_SECRETS "
                    "and run `python -m connectors.drive`."
                )
            flow = InstalledAppFlow.from_client_secrets_file(
                str(Path(client_secrets).expanduser()), SCOPES
            )
            creds = flow.run_local_server(port=0)
            _save_token(token_path, creds)
        return creds
    creds, _ = google.auth.default(scopes=SCOPES)
    return creds


@dataclass(frozen=True)
class File:
    id: str
    path: str
    mime: str
    revision: str


class Drive:
    source = "gdrive"
    url = "https://www.googleapis.com/drive/v3/files"

    def __init__(self, root):
        self.root = root
        creds = load_credentials()
        self.session = AuthorizedSession(creds)
        retry = Retry(
            total=3, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504]
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def get(self, suffix="", **params):
        r = self.session.get(self.url + suffix, params=params, timeout=45)
        r.raise_for_status()
        return r

    def files(self):
        todo = [(self.root, "")]
        while todo:
            parent, prefix = todo.pop()
            token = None
            while True:
                page = self.get(
                    q=f"'{parent}' in parents and trashed=false",
                    fields="nextPageToken,incompleteSearch,files(id,name,mimeType,version,modifiedTime)",
                    pageSize=1000,
                    pageToken=token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                ).json()
                if page.get("incompleteSearch"):
                    raise RuntimeError("Incomplete Drive inventory")
                for item in page["files"]:
                    name, mime = item["name"], item["mimeType"]
                    path = prefix + name
                    if mime == FOLDER:
                        if name.strip().casefold() not in EXCLUDE:
                            todo.append((item["id"], path + "/"))
                    else:
                        yield File(
                            item["id"],
                            path,
                            mime,
                            item.get("version") or item["modifiedTime"],
                        )
                token = page.get("nextPageToken")
                if not token:
                    break

    def read(self, file):
        if file.mime == DOC:
            return self.get("/" + file.id + "/export", mimeType=WORD).content
        return self.get("/" + file.id, alt="media", supportsAllDrives=True).content


class Local:
    source = "local"

    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)

    def files(self):
        def fail(error):
            raise error

        for directory, folders, names in os.walk(self.root, onerror=fail):
            folders[:] = [x for x in folders if x.strip().casefold() not in EXCLUDE]
            for name in names:
                path = Path(directory) / name
                if path.is_symlink():
                    continue
                s = path.stat()
                yield File(
                    f"{s.st_dev}-{s.st_ino}",
                    str(path.relative_to(self.root)),
                    guess_type(name)[0] or "",
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                )

    def read(self, file):
        return (self.root / file.path).read_bytes()


if __name__ == "__main__":
    load_credentials()
    token_file = os.getenv("GOOGLE_OAUTH_TOKEN", "token.json")
    if os.getenv("GOOGLE_OAUTH_CLIENT_SECRETS") or os.getenv("GOOGLE_OAUTH_TOKEN"):
        print(f"Google Drive OAuth ready (token saved to {Path(token_file).expanduser()}).")
    else:
        print("Google Drive Application Default Credentials ready.")
    folder_id = os.getenv("DRIVE_FOLDER_ID")
    if folder_id:
        drive = Drive(folder_id)
        try:
            items = list(drive.files())
        finally:
            drive.session.close()
        supported = sum(1 for item in items if item.mime in FORMATS)
        print(f"Verified folder {folder_id}: {len(items)} files found ({supported} supported).")
