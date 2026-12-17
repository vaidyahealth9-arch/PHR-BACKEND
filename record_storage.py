from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import shutil
import uuid


@dataclass
class StoredFile:
    original_filename: str
    stored_filename: str
    absolute_path: str
    relative_path: str
    content_type: str
    size_bytes: int


ALLOWED_UPLOAD_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}


def _safe_extension(filename: str) -> str:
    ext = Path(filename or "record").suffix.lower()
    return ext if ext in ALLOWED_UPLOAD_EXTENSIONS else ""


class LocalRecordStorage:
    def __init__(self, base_dir: str | None = None):
        default_dir = Path(__file__).resolve().parent / "uploads"
        self.base_dir = Path(base_dir or os.getenv("RECORD_UPLOAD_DIR", str(default_dir))).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_safe_path(self, relative_or_abs_path: str) -> Path | None:
        if not relative_or_abs_path:
            return None
        candidate = Path(relative_or_abs_path)
        target = candidate.resolve() if candidate.is_absolute() else (self.base_dir / candidate).resolve()
        try:
            target.relative_to(self.base_dir)
        except ValueError:
            return None
        return target

    def save_upload(self, upload_file, owner_user_id: int, profile_id: int) -> StoredFile:
        original_name = upload_file.filename or "record"
        extension = _safe_extension(original_name)
        stored_name = f"{owner_user_id}_{profile_id}_{uuid.uuid4().hex}{extension}"

        owner_dir = self.base_dir / str(owner_user_id) / str(profile_id)
        owner_dir.mkdir(parents=True, exist_ok=True)

        destination = owner_dir / stored_name
        with destination.open("wb") as out_file:
            shutil.copyfileobj(upload_file.file, out_file)

        size = destination.stat().st_size
        return StoredFile(
            original_filename=original_name,
            stored_filename=stored_name,
            absolute_path=str(destination),
            relative_path=str(destination.relative_to(self.base_dir)).replace("\\", "/"),
            content_type=(upload_file.content_type or "application/octet-stream"),
            size_bytes=size,
        )

    def read_upload(self, file_path: str) -> bytes | None:
        target = self._resolve_safe_path(file_path)
        if not target or not target.is_file():
            return None
        return target.read_bytes()

    def delete_upload(self, file_path: str) -> bool:
        target = self._resolve_safe_path(file_path)
        if not target or not target.is_file():
            return False
        target.unlink()
        return True


class GCSRecordStorage:
    def __init__(self, bucket_name: str, prefix: str | None = None):
        from google.cloud import storage

        self.bucket_name = bucket_name
        self.prefix = (prefix or os.getenv("GCS_UPLOAD_PREFIX", "uploads")).strip("/")
        self._client = storage.Client()
        self._bucket = self._client.bucket(bucket_name)

    def _normalize_blob_key(self, file_path: str) -> str:
        gs_prefix = f"gs://{self.bucket_name}/"
        if file_path.startswith(gs_prefix):
            return file_path[len(gs_prefix):]
        return file_path.lstrip("/")

    def save_upload(self, upload_file, owner_user_id: int, profile_id: int) -> StoredFile:
        original_name = upload_file.filename or "record"
        extension = _safe_extension(original_name)
        stored_name = f"{owner_user_id}_{profile_id}_{uuid.uuid4().hex}{extension}"
        blob_key = f"{self.prefix}/{owner_user_id}/{profile_id}/{stored_name}"
        blob = self._bucket.blob(blob_key)

        file_obj = upload_file.file
        file_obj.seek(0, os.SEEK_END)
        size = file_obj.tell()
        file_obj.seek(0)

        content_type = upload_file.content_type or "application/octet-stream"
        blob.upload_from_file(file_obj, content_type=content_type)

        return StoredFile(
            original_filename=original_name,
            stored_filename=stored_name,
            absolute_path=f"gs://{self.bucket_name}/{blob_key}",
            relative_path=blob_key,
            content_type=content_type,
            size_bytes=size,
        )

    def read_upload(self, file_path: str) -> bytes | None:
        blob_key = self._normalize_blob_key(file_path)
        blob = self._bucket.blob(blob_key)
        if not blob.exists():
            return None
        return blob.download_as_bytes()

    def delete_upload(self, file_path: str) -> bool:
        blob_key = self._normalize_blob_key(file_path)
        blob = self._bucket.blob(blob_key)
        if not blob.exists():
            return False
        blob.delete()
        return True


def build_record_storage():
    backend = os.getenv("RECORD_STORAGE_BACKEND", "local").strip().lower()
    gcs_bucket = os.getenv("GCS_BUCKET_NAME", "").strip()

    if backend == "gcs" or gcs_bucket:
        if not gcs_bucket:
            raise RuntimeError("GCS_BUCKET_NAME must be set when using GCS record storage")
        return GCSRecordStorage(bucket_name=gcs_bucket)

    return LocalRecordStorage()
