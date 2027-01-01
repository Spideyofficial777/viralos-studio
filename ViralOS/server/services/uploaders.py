"""Per-user isolated YouTube Shorts, separate Google Drive, and Instagram Reels uploaders."""
import os
import time
from pathlib import Path
from typing import Dict, List, Optional

import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
import io
import json as _json
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload, MediaIoBaseUpload
from config import cfg


class CloudUploaders:
    def __init__(self, creds: Optional[Dict[str, str]] = None, allow_env_fallback: bool = True):
        c = creds or {}
        fb = allow_env_fallback

        # Account 1: YouTube Shorts (Google Account A)
        self.yt_client_id = (
            c.get("yt_client_id") or c.get("google_client_id") or (cfg.GOOGLE_CLIENT_ID if fb else "")
        ).strip()
        self.yt_client_secret = (
            c.get("yt_client_secret") or c.get("google_client_secret") or (cfg.GOOGLE_CLIENT_SECRET if fb else "")
        ).strip()
        self.yt_refresh_token = (
            c.get("yt_refresh_token") or c.get("google_refresh_token") or (cfg.GOOGLE_REFRESH_TOKEN if fb else "")
        ).strip()

        # Account 2: Google Drive (Separate Google Account B — can reuse OAuth App ID/Secret or use its own!)
        self.drive_client_id = (
            c.get("drive_client_id") or self.yt_client_id or (cfg.DRIVE_CLIENT_ID if fb else "")
        ).strip()
        self.drive_client_secret = (
            c.get("drive_client_secret") or self.yt_client_secret or (cfg.DRIVE_CLIENT_SECRET if fb else "")
        ).strip()
        self.drive_refresh_token = (
            c.get("drive_refresh_token") or (cfg.DRIVE_REFRESH_TOKEN if fb else "")
        ).strip()

        # Account 3: Instagram Reels (Meta Graph API)
        self.ig_user_id = (c.get("ig_user_id") or (cfg.IG_USER_ID if fb else "")).strip()
        self.meta_token = (c.get("meta_access_token") or (cfg.META_ACCESS_TOKEN if fb else "")).strip()
        self.meta_version = (c.get("meta_graph_version") or cfg.META_GRAPH_VERSION).strip()

    @property
    def youtube_ready(self) -> bool:
        return bool(self.yt_client_id and self.yt_client_secret and self.yt_refresh_token)

    @property
    def drive_ready(self) -> bool:
        return bool(self.drive_client_id and self.drive_client_secret and self.drive_refresh_token)

    @property
    def instagram_ready(self) -> bool:
        return bool(self.ig_user_id and self.meta_token)

    def _youtube_creds(self) -> Credentials:
        if not self.youtube_ready:
            raise RuntimeError("Connect your YouTube Google account in Integrations first.")
        creds = Credentials(
            token=None,
            refresh_token=self.yt_refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=self.yt_client_id,
            client_secret=self.yt_client_secret,
            scopes=["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"],
        )
        creds.refresh(GoogleAuthRequest())
        return creds

    def _drive_creds(self) -> Credentials:
        if not self.drive_ready:
            raise RuntimeError("Connect your Google Drive account in Integrations first.")
        creds = Credentials(
            token=None,
            refresh_token=self.drive_refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=self.drive_client_id,
            client_secret=self.drive_client_secret,
            scopes=["https://www.googleapis.com/auth/drive"],
        )
        creds.refresh(GoogleAuthRequest())
        return creds

    def verify_youtube(self) -> Dict:
        creds = self._youtube_creds()
        return {"ok": True, "token_valid": bool(creds.token)}

    def verify_drive(self, folder_id: str = "") -> Dict:
        creds = self._drive_creds()
        info = {"ok": True, "token_valid": bool(creds.token)}
        if folder_id:
            drive = build("drive", "v3", credentials=creds, cache_discovery=False)
            meta = drive.files().get(fileId=folder_id, fields="id,name").execute()
            info["drive_folder_name"] = meta.get("name", folder_id)
        return info

    @property
    def _ig_graph_base(self) -> str:
        host = "graph.instagram.com" if self.meta_token.startswith("IGA") else "graph.facebook.com"
        return f"https://{host}/{self.meta_version}"

    def verify_instagram(self) -> Dict:
        if not self.instagram_ready:
            raise RuntimeError("Enter your Instagram User ID and Meta Access Token first.")
        base = self._ig_graph_base
        r = requests.get(
            f"{base}/{self.ig_user_id}",
            params={"fields": "id,username", "access_token": self.meta_token},
            timeout=20,
        )
        if not r.ok:
            try:
                err = r.json().get("error", {}).get("message") or r.text[:200]
            except Exception:
                err = r.text[:200]
            raise RuntimeError(f"Instagram API HTTP {r.status_code}: {err}")
        data = r.json()
        return {"ok": True, "id": data.get("id"), "username": data.get("username", "")}

    def list_drive_files(self, folder_id: str) -> List[Dict]:
        drive = build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        q = f"'{folder_id}' in parents and trashed = false"
        all_files: List[Dict] = []
        page_token: Optional[str] = None
        while True:
            kwargs = {
                "q": q,
                "fields": "nextPageToken, files(id, name, mimeType, modifiedTime, size)",
                "pageSize": 100,
                "supportsAllDrives": True,
                "includeItemsFromAllDrives": True,
            }
            if page_token:
                kwargs["pageToken"] = page_token
            resp = drive.files().list(**kwargs).execute()
            all_files.extend(resp.get("files", []) or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return all_files

    def get_drive_file_metadata(self, file_id: str, drive_service=None) -> Optional[Dict]:
        """Fetch metadata for a single Google Drive file (returns None if missing or trashed)."""
        drive = drive_service or build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        try:
            meta = drive.files().get(
                fileId=file_id,
                fields="id, name, mimeType, modifiedTime, size, parents, trashed",
                supportsAllDrives=True,
            ).execute()
        except HttpError as exc:
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
            if status == 404:
                return None
            raise
        if meta.get("trashed"):
            return None
        return meta

    def download_from_drive(self, file_id: str, dest: Path) -> Path:
        drive = build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        req = drive.files().get_media(fileId=file_id)
        with open(dest, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, req, chunksize=8 * 1024 * 1024)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        return dest

    def download_from_drive_bytes(self, file_id: str, drive_service=None) -> bytes:
        """Download a Google Drive file directly into memory (0 disk writes)."""
        drive = drive_service or build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        req = drive.files().get_media(fileId=file_id)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, req, chunksize=8 * 1024 * 1024)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    def upload_to_drive(self, file_path: Path, folder_id: str, filename: str, mime_type: str = "video/mp4") -> Dict:
        """Stream-upload a local file into a specific Google Drive folder using resumable chunks."""
        drive = build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        meta = {"name": filename, "parents": [folder_id]}
        media = MediaFileUpload(str(file_path), mimetype=mime_type, resumable=True, chunksize=4 * 1024 * 1024)
        req = drive.files().create(body=meta, media_body=media, fields="id,name,webViewLink", supportsAllDrives=True)
        resp = None
        while resp is None:
            _, resp = req.next_chunk()
        return resp

    def upload_json_to_drive(self, data: Dict, folder_id: str, filename: str) -> Dict:
        drive = build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        raw_bytes = _json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        meta = {"name": filename, "parents": [folder_id]}
        media = MediaIoBaseUpload(io.BytesIO(raw_bytes), mimetype="application/json", resumable=False)
        return drive.files().create(body=meta, media_body=media, fields="id,name", supportsAllDrives=True).execute()

    def update_drive_file(
        self,
        file_id: str,
        file_path: Path,
        mime_type: str = "image/png",
        allowed_folder_id: Optional[str] = None,
        drive_service=None,
    ) -> Dict:
        """Replace a Google Drive file's media bytes in-place, preserving the original file ID."""
        drive = drive_service or build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        if allowed_folder_id:
            meta = drive.files().get(
                fileId=file_id, fields="id,name,parents,mimeType,trashed", supportsAllDrives=True
            ).execute()
            if meta.get("trashed"):
                raise FileNotFoundError(f"Drive file {file_id} is trashed.")
            parents = meta.get("parents") or []
            if allowed_folder_id not in parents:
                raise PermissionError(
                    f"Safety block: '{meta.get('name', file_id)}' is NOT inside allowed folder {allowed_folder_id}."
                )
        media = MediaFileUpload(str(file_path), mimetype=mime_type, resumable=False)
        return drive.files().update(
            fileId=file_id,
            media_body=media,
            fields="id,name,mimeType,modifiedTime",
            supportsAllDrives=True,
        ).execute()

    def update_drive_file_bytes(
        self,
        file_id: str,
        data: bytes,
        mime_type: str = "image/png",
        allowed_folder_id: Optional[str] = None,
        drive_service=None,
    ) -> Dict:
        """Replace a Google Drive file's media bytes in-place from memory (0 disk writes, preserves file ID)."""
        drive = drive_service or build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        if allowed_folder_id:
            meta = drive.files().get(
                fileId=file_id, fields="id,name,parents,mimeType,trashed", supportsAllDrives=True
            ).execute()
            if meta.get("trashed"):
                raise FileNotFoundError(f"Drive file {file_id} is trashed.")
            parents = meta.get("parents") or []
            if allowed_folder_id not in parents:
                raise PermissionError(
                    f"Safety block: '{meta.get('name', file_id)}' is NOT inside allowed folder {allowed_folder_id}."
                )
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime_type, resumable=False)
        return drive.files().update(
            fileId=file_id,
            media_body=media,
            fields="id,name,mimeType,modifiedTime",
            supportsAllDrives=True,
        ).execute()

    def delete_drive_file(self, file_id: str, allowed_folder_id: str, drive_service=None) -> str:
        """Delete a file ONLY if it is directly inside allowed_folder_id; falls back to trashing on 403."""
        if not allowed_folder_id:
            raise PermissionError("Refused to delete: Drive folder ID is not configured.")
        drive = drive_service or build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        try:
            meta = drive.files().get(
                fileId=file_id, fields="id,name,parents,mimeType,trashed", supportsAllDrives=True
            ).execute()
        except HttpError as exc:
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
            if status == 404:
                return "already_deleted"
            raise
        if meta.get("trashed"):
            return "already_deleted"
        parents = meta.get("parents") or []
        if allowed_folder_id not in parents:
            raise PermissionError(
                f"Safety block: '{meta.get('name', file_id)}' is NOT inside allowed folder {allowed_folder_id}."
            )
        if meta.get("mimeType") == "application/vnd.google-apps.folder":
            raise PermissionError("Safety block: refusing to delete a folder.")
        try:
            drive.files().delete(fileId=file_id, supportsAllDrives=True).execute()
            return "deleted"
        except HttpError as exc:
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
            if status == 404:
                return "already_deleted"
            if status == 403:
                drive.files().update(fileId=file_id, body={"trashed": True}, supportsAllDrives=True).execute()
                return "trashed"
            raise

    def delete_drive_clip_pair(self, mp4_file_id: str, allowed_folder_id: str) -> Dict:
        """Delete an uploaded MP4 and its matching .json sidecar inside allowed_folder_id."""
        if not allowed_folder_id:
            raise PermissionError("Refused to delete: Drive folder ID is not configured.")
        drive = build("drive", "v3", credentials=self._drive_creds(), cache_discovery=False)
        deleted: List[Dict] = []
        errors: List[Dict] = []

        mp4_name = ""
        try:
            meta = drive.files().get(
                fileId=mp4_file_id, fields="id,name,parents,mimeType,trashed", supportsAllDrives=True
            ).execute()
            mp4_name = meta.get("name") or ""
        except HttpError as exc:
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
            if status == 404:
                return {"deleted": [], "errors": [], "already_gone": True}
            raise

        targets = [{"id": mp4_file_id, "name": mp4_name or mp4_file_id}]
        if mp4_name:
            stem = Path(mp4_name).stem
            sidecar_names = {f"{stem}{ext}".lower() for ext in (".json", ".jpg", ".jpeg", ".png", ".webp")}
            try:
                q = f"'{allowed_folder_id}' in parents and trashed = false"
                siblings = drive.files().list(
                    q=q, fields="files(id,name)", pageSize=100, supportsAllDrives=True, includeItemsFromAllDrives=True
                ).execute().get("files", [])
                for f in siblings:
                    if f.get("id") != mp4_file_id and (f.get("name") or "").lower() in sidecar_names:
                        targets.append({"id": f["id"], "name": f["name"]})
            except Exception as exc:
                errors.append({"id": "", "name": f"{stem}.*", "error": str(exc)})

        for item in targets:
            try:
                action = self.delete_drive_file(item["id"], allowed_folder_id=allowed_folder_id, drive_service=drive)
                if action != "already_deleted":
                    deleted.append({"id": item["id"], "name": item["name"], "action": action})
            except Exception as exc:
                errors.append({"id": item["id"], "name": item["name"], "error": str(exc)})

        return {"deleted": deleted, "errors": errors, "already_gone": False}

    def download_from_url(self, url: str, dest: Path) -> Path:
        with requests.get(url, stream=True, timeout=300) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        fh.write(chunk)
        return dest

    def upload_youtube_shorts(self, video_path: Path, title: str, description: str,
                              tags: List[str], privacy: str = "public") -> str:
        youtube = build("youtube", "v3", credentials=self._youtube_creds(), cache_discovery=False)
        if "#shorts" not in title.lower() and "#shorts" not in description.lower():
            description = f"{description}\n\n#shorts".strip()
        body = {
            "snippet": {
                "title": title[:100],
                "description": description[:5000],
                "tags": tags[:15],
                "categoryId": "20",
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        }
        media = MediaFileUpload(str(video_path), mimetype="video/mp4", resumable=True, chunksize=8 * 1024 * 1024)
        req = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
        resp = None
        while resp is None:
            _, resp = req.next_chunk()
        return f"https://youtube.com/shorts/{resp['id']}"

    def upload_instagram_reels(self, public_video_url: str, caption: str, cover_url: str = "") -> str:
        if not self.instagram_ready:
            raise RuntimeError("Connect your Instagram User ID and Meta Access Token in Integrations first.")
        base = self._ig_graph_base
        payload = {
            "media_type": "REELS",
            "video_url": public_video_url,
            "caption": caption[:2200],
            "share_to_feed": "true",
            "access_token": self.meta_token,
        }
        if cover_url:
            payload["cover_url"] = cover_url
        create_resp = requests.post(
            f"{base}/{self.ig_user_id}/media",
            data=payload,
            timeout=120,
        )
        create_resp.raise_for_status()
        creation_id = create_resp.json()["id"]

        for _ in range(45):
            time.sleep(5)
            st = requests.get(
                f"{base}/{creation_id}",
                params={"fields": "status_code,status", "access_token": self.meta_token},
                timeout=60,
            )
            st.raise_for_status()
            code = st.json().get("status_code")
            if code == "FINISHED":
                break
            if code == "ERROR":
                raise RuntimeError(f"Instagram processing failed: {st.json()}")
        else:
            raise TimeoutError("Timed out waiting for Instagram Reels processing.")

        pub_resp = requests.post(
            f"{base}/{self.ig_user_id}/media_publish",
            data={"creation_id": creation_id, "access_token": self.meta_token},
            timeout=120,
        )
        pub_resp.raise_for_status()
        return pub_resp.json()["id"]

    @staticmethod
    def extract_youtube_video_id(url_or_id: str) -> str:
        """Extract a YouTube video ID from a Shorts/watch/youtu.be URL or return raw ID."""
        raw = (url_or_id or "").strip()
        if not raw:
            return ""
        for marker in ("/shorts/", "v=", "youtu.be/"):
            if marker in raw:
                tail = raw.split(marker, 1)[1]
                return tail.split("?", 1)[0].split("&", 1)[0].split("/", 1)[0].strip()
        return raw if len(raw) <= 20 and "/" not in raw else ""

    def post_youtube_comment(self, video_id_or_url: str, comment_text: str) -> str:
        """Post a top-level creator CTA comment on a published YouTube video/Short."""
        vid = self.extract_youtube_video_id(video_id_or_url)
        text = (comment_text or "").strip()
        if not vid or not text:
            raise ValueError("Both YouTube video ID and comment text are required.")
        yt = build("youtube", "v3", credentials=self._youtube_creds(), cache_discovery=False)
        resp = yt.commentThreads().insert(
            part="snippet",
            body={
                "snippet": {
                    "videoId": vid,
                    "topLevelComment": {
                        "snippet": {
                            "textOriginal": text[:1000],
                        }
                    },
                }
            },
        ).execute()
        return str(resp.get("id") or "")
