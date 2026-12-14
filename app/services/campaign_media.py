"""
Pictures, videos and winners for campaigns.

* Files live in the existing PRIVATE bucket under performance/campaigns/<campaign id>/<random>.<ext> and never in the database (a row holds
  only the path, type and size). The name is generated here; nothing the client sends is ever part of a path.
* Files reach staff as short-lived signed links straight from storage, so pictures load from the storage CDN and videos stream with seeking
  without passing through this server (the same way orientation videos work).
* The type comes from the file's CONTENT. Pictures are decoded, turned upright, limited to 1600 px and re-saved as WebP (about a third smaller
  than JPEG at the same look), which also drops any location or camera data. A small thumbnail is stored beside each picture. Videos are
  checked by their header (MP4 or WebM) and stored as they are: re-encoding a video would cost quality, so none is done.
* A "video link" (YouTube, Vimeo or Google Drive) stores only the address, so a long video uses no storage at all.
"""

from __future__ import annotations

import io
import re
import uuid
from datetime import date, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.performance_survey import SurveyCampaign, SurveyCampaignMedia, SurveyCampaignRound, SurveyCampaignRoundWinner, SurveyCampaignWinner
from app.services import performance_storage as _store
from app.services.performance_storage import StorageError

MAX_BYTES = 80 * 1024 * 1024  # biggest file accepted (a video, the same limit as orientation videos)
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_SIDE = 1600
THUMB_SIDE = 480
SIGNED_URL_SECONDS = 3600
LINK_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "vimeo.com", "www.vimeo.com", "player.vimeo.com", "drive.google.com")
MAX_PIXELS = 40_000_000
MAX_GALLERY = 10
MAX_GALLERY_VIDEOS = 2
MAX_WINNERS = 12  # per round, or in total for a campaign with no rounds
MAX_ROUNDS = 24
MAX_WINNER_PHOTOS = 4
WINNERS_GRACE_DAYS = 30  # winners stay on the staff page this long after a campaign's end date

_PATH = re.compile(r"performance/campaigns/[A-Za-z0-9-]{1,40}/[0-9a-f]{32}(_t)?\.(jpg|webp|mp4|webm)")
_CT = {"jpg": "image/jpeg", "webp": "image/webp", "mp4": "video/mp4", "webm": "video/webm"}


def _fail(status: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status, detail=detail)


# ---- files ---------------------------------------------------------------------------------------------------------


def sniff(data: bytes) -> str:
    """'image', 'mp4' or 'webm' from the content. 415 for anything else."""
    if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return "image"
    if data[4:8] == b"ftyp":
        if data[8:12] == b"qt  ":
            raise _fail(415, "QuickTime (.mov) videos aren't supported. Export it as MP4 and upload that.")
        return "mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    raise _fail(415, "Unsupported file. Upload a JPG, PNG or WebP picture, or an MP4 or WebM video.")


def process_image(data: bytes) -> tuple[bytes, bytes]:
    """(full, thumbnail), both WebP: decoded, turned upright, shrunk, stripped of hidden data."""
    if len(data) > MAX_IMAGE_BYTES:
        raise _fail(413, f"That picture is too large (the limit is {MAX_IMAGE_BYTES // (1024 * 1024)} MB).")
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    try:
        img = Image.open(io.BytesIO(data))
        if img.format not in ("JPEG", "PNG", "WEBP"):
            raise ValueError("format")
        img.load()
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") and "A" in img.getbands() or img.info.get("transparency") is not None else "RGB")
        full = img.copy()
        full.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        thumb = img.copy()
        thumb.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.LANCZOS)
        out, tout = io.BytesIO(), io.BytesIO()
        full.save(out, "WEBP", quality=85, method=6)
        thumb.save(tout, "WEBP", quality=78, method=6)
        return out.getvalue(), tout.getvalue()
    except HTTPException:
        raise
    except Exception:  # decompression bombs, truncated or fake files
        raise _fail(415, "That picture couldn't be read. Try saving it again as a JPG or PNG.") from None


def clean_video_link(url: str | None) -> str:
    """An https address on a known video site. Anything else is refused."""
    from urllib.parse import urlparse

    u = (url or "").strip()
    try:
        host = (urlparse(u).hostname or "").lower()
    except ValueError:
        host = ""
    if not u.lower().startswith("https://") or host not in LINK_HOSTS or len(u) > 190 or any(c in u for c in " \t\r\n<>\"'"):
        raise _fail(422, "Paste a secure https:// link from YouTube, Vimeo or Google Drive.")
    return u


def thumb_path(path: str) -> str | None:
    return path[: -len(".webp")] + "_t.webp" if path.endswith(".webp") and not path.endswith("_t.webp") else None


def new_path(campaign_id: str, ext: str) -> str:
    if ext not in _CT or not re.fullmatch(r"[A-Za-z0-9-]{1,40}", campaign_id or ""):
        raise StorageError("Invalid storage location.")
    return f"performance/campaigns/{campaign_id}/{uuid.uuid4().hex}.{ext}"


def put(path: str, data: bytes, ext: str) -> None:
    if not _PATH.fullmatch(path):
        raise StorageError("Invalid storage location.")
    try:
        _store._client().upload(path, data, {"content-type": _CT[ext], "upsert": "false"})  # noqa: SLF001
    except Exception as exc:
        raise StorageError("The file couldn't be saved. Please try again.") from exc


def get(path: str) -> bytes:
    if not _PATH.fullmatch(path or ""):
        raise StorageError("Invalid storage location.")
    try:
        return bytes(_store._client().download(path))  # noqa: SLF001
    except Exception as exc:
        raise StorageError("The file couldn't be read.") from exc


def remove(path: str | None) -> None:
    if not path or not _PATH.fullmatch(path):
        return  # also the case for a video link, which has no stored file
    t = thumb_path(path)
    try:
        _store._client().remove([path] + ([t] if t else []))  # noqa: SLF001
    except Exception:  # best effort: the record is what matters
        return


def signed_url(path: str) -> str:
    if not _PATH.fullmatch(path or ""):
        raise StorageError("Invalid storage location.")
    try:
        res = _store._client().create_signed_url(path, SIGNED_URL_SECONDS)  # noqa: SLF001
        url = (res.get("signedURL") or res.get("signedUrl")) if isinstance(res, dict) else None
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


# ---- what is shown ---------------------------------------------------------------------------------------------------


def media_json(m: SurveyCampaignMedia) -> dict[str, Any]:
    d = {"id": m.id, "kind": m.kind, "caption": m.caption, "winner_id": m.winner_id, "content_type": m.content_type}
    if m.kind == "link":
        d["url"] = m.path  # a video link keeps its address in `path`; nothing is stored
    return d


def attach(db: Session, c: SurveyCampaign, staff: bool = False) -> dict[str, Any]:
    """The pictures, videos and winners of one campaign, in the order HR arranged them.

    `winners` are the plain winners (no round). `rounds` are the months / periods / final winners. For staff, only announced rounds are included."""
    media = db.query(SurveyCampaignMedia).filter_by(campaign_id=c.id).order_by(SurveyCampaignMedia.position, SurveyCampaignMedia.created_at).all()
    winners = db.query(SurveyCampaignWinner).filter_by(campaign_id=c.id).order_by(SurveyCampaignWinner.position, SurveyCampaignWinner.created_at).all()
    rounds = db.query(SurveyCampaignRound).filter_by(campaign_id=c.id).order_by(SurveyCampaignRound.position, SurveyCampaignRound.created_at).all()
    ids = [w.id for w in winners]
    placed = {m.winner_id: m.round_id for m in db.query(SurveyCampaignRoundWinner).filter(SurveyCampaignRoundWinner.winner_id.in_(ids)).all()} if ids else {}

    def wj(w: SurveyCampaignWinner) -> dict[str, Any]:
        return {"id": w.id, "name": w.name, "award": w.award, "note": w.note, "round_id": placed.get(w.id), "photos": [media_json(m) for m in media if m.winner_id == w.id]}

    return {
        "media": [media_json(m) for m in media if m.winner_id is None],
        "winners": [wj(w) for w in winners if w.id not in placed],
        "rounds": [{"id": r.id, "label": r.label, "kind": r.kind, "announced": r.announced_at is not None, "winners": [wj(w) for w in winners if placed.get(w.id) == r.id]}
                   for r in rounds if not staff or r.announced_at is not None],
    }


def winner_visible(db: Session, winner_id: str) -> bool:
    """A winner in a round that has not been announced yet is hidden from staff."""
    link = db.get(SurveyCampaignRoundWinner, winner_id)
    if link is None:
        return True
    r = db.get(SurveyCampaignRound, link.round_id)
    return r is not None and r.announced_at is not None


def has_media(db: Session, campaign_id: str) -> bool:
    return db.query(SurveyCampaignMedia.id).filter_by(campaign_id=campaign_id, winner_id=None).first() is not None


def has_winners(db: Session, campaign_id: str, staff: bool = False) -> bool:
    """Are there winners to show? For staff, only the ones they are allowed to see (no unannounced rounds)."""
    ids = [i for (i,) in db.query(SurveyCampaignWinner.id).filter_by(campaign_id=campaign_id).all()]
    return any(winner_visible(db, i) for i in ids) if staff else bool(ids)


def in_winners_window(c: SurveyCampaign, today: date | None = None) -> bool:
    """A published campaign whose end date has passed still shows to staff for a while, but only if it has winners to celebrate."""
    today = today or date.today()
    return c.status == "published" and c.ends_on is not None and c.ends_on < today <= c.ends_on + timedelta(days=WINNERS_GRACE_DAYS)


def remove_all(db: Session, campaign_id: str) -> None:
    """Deletes the stored files and the rows of a campaign (used when the campaign is deleted)."""
    for m in db.query(SurveyCampaignMedia).filter_by(campaign_id=campaign_id).all():
        remove(m.path)
        db.delete(m)
    for w in db.query(SurveyCampaignWinner).filter_by(campaign_id=campaign_id).all():
        link = db.get(SurveyCampaignRoundWinner, w.id)
        if link is not None:
            db.delete(link)
        db.delete(w)
    for r in db.query(SurveyCampaignRound).filter_by(campaign_id=campaign_id).all():
        db.delete(r)
