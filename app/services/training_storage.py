"""
Private storage for training materials (same private Supabase bucket as everything else, under training/...).

The stored name is always generated here (material id + random + a known extension): nothing the client sends becomes
part of a path. Files leave only through an authorised endpoint, as a short-lived signed link, so videos stream straight
from storage (with seeking) instead of through this server. The Supabase client is imported lazily so tests can
replace `_client` without touching the network.
"""

from __future__ import annotations

import re
import uuid

PREFIX = "training"
# extension -> (content type, kind)
TYPES: dict[str, tuple[str, str]] = {
    "pdf": ("application/pdf", "document"),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", "document"),
    "pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", "document"),
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "document"),
    "png": ("image/png", "document"),
    "jpg": ("image/jpeg", "document"),
    "mp4": ("video/mp4", "video"),
    "webm": ("video/webm", "video"),
}
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024
MAX_VIDEO_BYTES = 80 * 1024 * 1024
SIGNED_URL_SECONDS = 900


class StorageError(RuntimeError):
    pass


def _client():  # pragma: no cover - replaced in tests
    from app.services.storage import BUCKET, supabase

    return supabase.storage.from_(BUCKET)


def sniff_extension(filename: str, head: bytes) -> str | None:
    """The file's real type, from its first bytes (the name only has to agree). None if it isn't an allowed type."""
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    if ext == "jpeg":
        ext = "jpg"
    if ext not in TYPES:
        return None
    ok = {
        "pdf": head.startswith(b"%PDF"),
        "docx": head.startswith(b"PK"), "pptx": head.startswith(b"PK"), "xlsx": head.startswith(b"PK"),
        "png": head.startswith(b"\x89PNG"),
        "jpg": head.startswith(b"\xff\xd8"),
        "mp4": head[4:8] == b"ftyp",
        "webm": head.startswith(b"\x1a\x45\xdf\xa3"),
    }[ext]
    return ext if ok else None


def new_path(material_id: str, ext: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9-]{1,40}", material_id or "") or ext not in TYPES:
        raise StorageError("Invalid storage location.")
    return f"{PREFIX}/{material_id}/{uuid.uuid4().hex}.{ext}"


def is_ours(path: str | None) -> bool:
    return bool(path) and re.fullmatch(rf"{PREFIX}/[A-Za-z0-9-]{{1,40}}/[0-9a-f]{{32}}\.({'|'.join(TYPES)})", path or "") is not None


def put(path: str, data: bytes, content_type: str) -> None:
    if not is_ours(path):
        raise StorageError("Invalid storage location.")
    try:
        _client().upload(path, data, {"content-type": content_type, "upsert": "false"})
    except Exception as exc:
        raise StorageError("The file couldn't be saved. Please try again.") from exc


def get(path: str) -> bytes:
    """The stored bytes (used for the in-page preview of Word files, so the browser need not reach storage directly)."""
    if not is_ours(path):
        raise StorageError("Invalid storage location.")
    try:
        return bytes(_client().download(path))
    except Exception as exc:
        raise StorageError("The file couldn't be read.") from exc


def remove(path: str | None) -> None:
    if not is_ours(path):
        return
    try:
        _client().remove([path])
    except Exception:  # best effort: the record is what matters
        return


def signed_url(path: str, download_name: str | None = None) -> str:
    if not is_ours(path):
        raise StorageError("Invalid storage location.")
    try:
        opts = {"download": download_name} if download_name else None
        res = _client().create_signed_url(path, SIGNED_URL_SECONDS, opts) if opts else _client().create_signed_url(path, SIGNED_URL_SECONDS)
        url = res.get("signedURL") or res.get("signedUrl") if isinstance(res, dict) else None
        if not url:
            raise StorageError("No link returned.")
        if url.startswith("/"):  # some SDK versions return the path only
            from app.config import get_settings

            url = f"{get_settings().supabase_url.rstrip('/')}/storage/v1{url}"
        return url
    except StorageError:
        raise
    except Exception as exc:
        raise StorageError("The file couldn't be opened right now.") from exc
