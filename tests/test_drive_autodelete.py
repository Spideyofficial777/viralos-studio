"""Unit tests for ViralOS Google Drive automatic post-upload deletion."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest


def _install_google_stubs() -> type:
    """Provide minimal google / googleapiclient stubs when not installed locally."""
    if "googleapiclient.errors" in sys.modules:
        return sys.modules["googleapiclient.errors"].HttpError

    class FakeHttpError(Exception):
        def __init__(self, status_code: int, message: str = "http error"):
            super().__init__(message)
            self.status_code = status_code
            self.resp = types.SimpleNamespace(status=status_code)

    google_mod = sys.modules.setdefault("google", types.ModuleType("google"))
    auth_mod = types.ModuleType("google.auth")
    transport_mod = types.ModuleType("google.auth.transport")
    req_mod = types.ModuleType("google.auth.transport.requests")
    req_mod.Request = object
    oauth2_mod = types.ModuleType("google.oauth2")
    creds_mod = types.ModuleType("google.oauth2.credentials")
    creds_mod.Credentials = object

    gapi_mod = types.ModuleType("googleapiclient")
    disc_mod = types.ModuleType("googleapiclient.discovery")
    disc_mod.build = lambda *a, **kw: None
    err_mod = types.ModuleType("googleapiclient.errors")
    err_mod.HttpError = FakeHttpError
    http_mod = types.ModuleType("googleapiclient.http")
    http_mod.MediaFileUpload = object
    http_mod.MediaIoBaseDownload = object
    http_mod.MediaIoBaseUpload = object

    for name, mod in {
        "google": google_mod,
        "google.auth": auth_mod,
        "google.auth.transport": transport_mod,
        "google.auth.transport.requests": req_mod,
        "google.oauth2": oauth2_mod,
        "google.oauth2.credentials": creds_mod,
        "googleapiclient": gapi_mod,
        "googleapiclient.discovery": disc_mod,
        "googleapiclient.errors": err_mod,
        "googleapiclient.http": http_mod,
    }.items():
        sys.modules[name] = mod

    return FakeHttpError


HttpError = _install_google_stubs()
uploaders_mod = importlib.import_module("ViralOS.server.services.uploaders")
CloudUploaders = uploaders_mod.CloudUploaders


class _Exec:
    def __init__(self, value=None, exc=None):
        self._value = value
        self._exc = exc

    def execute(self):
        if self._exc is not None:
            raise self._exc
        return self._value


class _FakeDriveFiles:
    def __init__(self, records: dict, forbidden_delete_ids=None):
        self.records = records
        self.forbidden_delete_ids = set(forbidden_delete_ids or [])
        self.deleted_ids: list[str] = []
        self.trashed_ids: list[str] = []

    def get(self, fileId, fields="", supportsAllDrives=False):
        if fileId not in self.records:
            return _Exec(exc=HttpError(404, "not found"))
        return _Exec(self.records[fileId])

    def list(self, q="", fields="", pageSize=100, supportsAllDrives=False, includeItemsFromAllDrives=False):
        files = [
            {"id": fid, "name": rec["name"]}
            for fid, rec in self.records.items()
            if not rec.get("trashed")
        ]
        return _Exec({"files": files})

    def delete(self, fileId, supportsAllDrives=False):
        if fileId in self.forbidden_delete_ids:
            return _Exec(exc=HttpError(403, "insufficient permissions"))
        if fileId not in self.records:
            return _Exec(exc=HttpError(404, "not found"))
        self.deleted_ids.append(fileId)
        self.records.pop(fileId, None)
        return _Exec({})

    def update(self, fileId, body=None, supportsAllDrives=False):
        if body and body.get("trashed"):
            self.trashed_ids.append(fileId)
            if fileId in self.records:
                self.records[fileId]["trashed"] = True
        return _Exec(self.records.get(fileId, {}))


class _FakeDriveService:
    def __init__(self, files_api: _FakeDriveFiles):
        self._files_api = files_api

    def files(self):
        return self._files_api


def _make_uploader() -> CloudUploaders:
    return CloudUploaders({})


def test_delete_drive_file_enforces_folder_and_type_boundaries():
    folder = "folder_daily"
    files_api = _FakeDriveFiles({
        "f_ok": {"id": "f_ok", "name": "clip.mp4", "parents": [folder], "mimeType": "video/mp4", "trashed": False},
        "f_outside": {"id": "f_outside", "name": "secret.mp4", "parents": ["other_folder"], "mimeType": "video/mp4", "trashed": False},
        "f_dir": {"id": "f_dir", "name": "Subfolder", "parents": [folder], "mimeType": "application/vnd.google-apps.folder", "trashed": False},
    })
    svc = _FakeDriveService(files_api)
    up = _make_uploader()

    with pytest.raises(PermissionError):
        up.delete_drive_file("f_ok", allowed_folder_id="", drive_service=svc)

    with pytest.raises(PermissionError):
        up.delete_drive_file("f_outside", allowed_folder_id=folder, drive_service=svc)

    with pytest.raises(PermissionError):
        up.delete_drive_file("f_dir", allowed_folder_id=folder, drive_service=svc)

    assert up.delete_drive_file("f_ok", allowed_folder_id=folder, drive_service=svc) == "deleted"
    assert files_api.deleted_ids == ["f_ok"]


def test_delete_drive_file_403_trash_fallback_and_404_idempotent():
    folder = "folder_daily"
    files_api = _FakeDriveFiles(
        {
            "f_shared": {"id": "f_shared", "name": "clip2.mp4", "parents": [folder], "mimeType": "video/mp4", "trashed": False},
            "f_trashed": {"id": "f_trashed", "name": "old.mp4", "parents": [folder], "mimeType": "video/mp4", "trashed": True},
        },
        forbidden_delete_ids={"f_shared"},
    )
    svc = _FakeDriveService(files_api)
    up = _make_uploader()

    assert up.delete_drive_file("f_shared", allowed_folder_id=folder, drive_service=svc) == "trashed"
    assert files_api.trashed_ids == ["f_shared"]
    assert up.delete_drive_file("f_trashed", allowed_folder_id=folder, drive_service=svc) == "already_deleted"
    assert up.delete_drive_file("f_missing", allowed_folder_id=folder, drive_service=svc) == "already_deleted"


def test_delete_drive_clip_pair_deletes_mp4_and_matching_json_only():
    folder = "folder_daily"
    files_api = _FakeDriveFiles({
        "mp4_1": {"id": "mp4_1", "name": "gta6_clip_01.mp4", "parents": [folder], "mimeType": "video/mp4", "trashed": False},
        "json_1": {"id": "json_1", "name": "gta6_clip_01.json", "parents": [folder], "mimeType": "application/json", "trashed": False},
        "mp4_2": {"id": "mp4_2", "name": "gta6_clip_02.mp4", "parents": [folder], "mimeType": "video/mp4", "trashed": False},
        "json_2": {"id": "json_2", "name": "gta6_clip_02.json", "parents": [folder], "mimeType": "application/json", "trashed": False},
    })
    svc = _FakeDriveService(files_api)
    up = _make_uploader()

    with patch.object(uploaders_mod, "build", return_value=svc), patch.object(up, "_drive_creds", return_value=object()):
        result = up.delete_drive_clip_pair("mp4_1", allowed_folder_id=folder)

    assert result["errors"] == []
    assert result["already_gone"] is False
    assert {item["id"] for item in result["deleted"]} == {"mp4_1", "json_1"}
    assert "mp4_2" in files_api.records
    assert "json_2" in files_api.records


def test_delete_drive_clip_pair_already_gone_when_404():
    folder = "folder_daily"
    files_api = _FakeDriveFiles({})
    svc = _FakeDriveService(files_api)
    up = _make_uploader()

    with patch.object(uploaders_mod, "build", return_value=svc), patch.object(up, "_drive_creds", return_value=object()):
        result = up.delete_drive_clip_pair("missing_mp4", allowed_folder_id=folder)

    assert result == {"deleted": [], "errors": [], "already_gone": True}
