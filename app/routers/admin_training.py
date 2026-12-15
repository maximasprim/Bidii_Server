"""
Training & orientation: upload materials (documents, videos, links), organise them by category, choose who they are for,
and track who has acknowledged the ones that must be read.

Everyone signed in can read the materials meant for them and acknowledge the required ones. Only admin and HR can add,
edit or delete, and see who has acknowledged what.
"""

import json
import logging
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.admin_user import AdminUser
from app.models.training import TRAINING_CATEGORIES, TrainingAcknowledgment, TrainingMaterial
from app.schemas.training import AckPerson, TrainingList, TrainingPatch, TrainingRead, clean_url
from app.services import training_storage as storage
from app.services.auth import get_current_admin
from app.services.internal_notifications import notify
from app.services import access_roles
from app.services.role_permissions import ALL_ROLES, require_menu_access

logger = logging.getLogger("bidii.training")

router = APIRouter(
    prefix="/api/admin/training", tags=["admin-training"], dependencies=[Depends(get_current_admin), Depends(require_menu_access("/admin/training"))]
)

MANAGER_ROLES = ("admin", "hr")
KNOWN_ROLES = set(ALL_ROLES) | {"staff"}


def _can_manage(admin: AdminUser) -> bool:
    return admin.role in MANAGER_ROLES


def _need_manager(admin: AdminUser) -> None:
    if not _can_manage(admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admin and HR can change training materials.")


def _for_me(m: TrainingMaterial, admin: AdminUser) -> bool:
    if _can_manage(admin):
        return True
    if not m.is_published:
        return False
    return not m.audience_roles or admin.role in m.audience_roles


def _eligible_users(db: Session, m: TrainingMaterial) -> list[AdminUser]:
    users = db.query(AdminUser).filter(AdminUser.is_active.is_(True)).order_by(AdminUser.username).all()
    if not m.audience_roles:
        return users
    return [u for u in users if u.role in m.audience_roles or u.role in MANAGER_ROLES]


def _parse_roles(raw: str | None, db: Session | None = None) -> list[str]:
    if not raw or not raw.strip():
        return []
    try:
        roles = json.loads(raw) if raw.strip().startswith("[") else [r.strip() for r in raw.split(",")]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="audience_roles must be a list of roles.") from exc
    roles = [str(r) for r in roles if str(r).strip()]
    bad = [r for r in roles if r not in KNOWN_ROLES and not (db is not None and access_roles.is_known_role(db, r))]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown role(s): {', '.join(bad)}")
    return sorted(set(roles) - {"admin"})  # admin always sees everything


def _to_read(m: TrainingMaterial, admin: AdminUser, acks: dict[str, TrainingAcknowledgment]) -> TrainingRead:
    ack = acks.get(m.id)
    return TrainingRead(
        id=m.id, title=m.title, description=m.description, category=m.category,
        category_label=TRAINING_CATEGORIES.get(m.category, m.category), kind=m.kind, file_name=m.file_name,
        file_size=m.file_size, external_url=m.external_url, audience_roles=list(m.audience_roles or []),
        requires_ack=m.requires_ack, version=m.version, is_published=m.is_published, sort_order=m.sort_order,
        created_at=m.created_at, updated_at=m.updated_at,
        acknowledged=ack is not None and ack.version == m.version,
        acknowledged_at=ack.acknowledged_at if ack is not None and ack.version == m.version else None,
        can_manage=_can_manage(admin),
    )


def _my_acks(db: Session, admin: AdminUser) -> dict[str, TrainingAcknowledgment]:
    out: dict[str, TrainingAcknowledgment] = {}
    for a in db.query(TrainingAcknowledgment).filter(TrainingAcknowledgment.admin_id == admin.id).order_by(TrainingAcknowledgment.version).all():
        out[a.material_id] = a  # the highest version wins
    return out


def _get(db: Session, admin: AdminUser, material_id: str) -> TrainingMaterial:
    m = db.query(TrainingMaterial).filter(TrainingMaterial.id == material_id).first()
    if m is None or not _for_me(m, admin):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Material not found.")
    return m


def _announce(db: Session, m: TrainingMaterial, what: str) -> None:
    """In-app heads-up to the people it is for. Never raises."""
    try:
        for u in _eligible_users(db, m)[:500]:
            notify(db, recipient_admin_id=u.id, message=f"{what}: {m.title}" + (" (please acknowledge)" if m.requires_ack else ""), link_path="/admin/training")
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't announce training material %r", m.id)


async def _read_upload(file: UploadFile) -> tuple[bytes, str]:
    """Reads and validates an upload; returns (bytes, extension)."""
    data = await file.read(storage.MAX_VIDEO_BYTES + 1)
    ext = storage.sniff_extension(file.filename or "", data[:16])
    if ext is None:
        raise HTTPException(status_code=422, detail="That file type isn't allowed. Use PDF, Word, PowerPoint, Excel, PNG, JPG, MP4 or WebM (or paste a link).")
    limit = storage.MAX_VIDEO_BYTES if storage.TYPES[ext][1] == "video" else storage.MAX_DOCUMENT_BYTES
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=f"That file is too large (max {limit // (1024 * 1024)} MB for this type). For bigger videos, paste a YouTube, Vimeo or Drive link instead.")
    if not data:
        raise HTTPException(status_code=422, detail="The file is empty.")
    return data, ext


def _attach_file(m: TrainingMaterial, path: str, ext: str, filename: str, size: int) -> None:
    content_type, kind = storage.TYPES[ext]
    m.file_path, m.file_name, m.file_size, m.content_type, m.kind = path, (filename or f"file.{ext}")[:200], size, content_type, kind
    m.external_url = None


# ---- reading --------------------------------------------------------------------------------------------------------


@router.get("", response_model=TrainingList)
def list_materials(
    category: str | None = None,
    q: str | None = Query(None, max_length=100),
    required_only: bool = False,
    pending_only: bool = Query(False, description="Only required materials I haven't acknowledged yet."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> TrainingList:
    rows = db.query(TrainingMaterial).order_by(TrainingMaterial.sort_order, TrainingMaterial.created_at.desc()).all()
    acks = _my_acks(db, admin)
    visible = [m for m in rows if _for_me(m, admin)]
    counts = {c: sum(1 for m in visible if m.category == c) for c in TRAINING_CATEGORIES}
    items = visible
    if category:
        items = [m for m in items if m.category == category]
    if q and q.strip():
        terms = [t.lower() for t in q.split()[:6]]
        items = [m for m in items if all(t in f"{m.title} {m.description or ''} {m.file_name or ''}".lower() for t in terms)]
    if required_only:
        items = [m for m in items if m.requires_ack]
    reads = [_to_read(m, admin, acks) for m in items]
    if pending_only:
        reads = [r for r in reads if r.requires_ack and not r.acknowledged]
    return TrainingList(items=reads, counts=counts, categories=TRAINING_CATEGORIES)


@router.get("/summary")
def my_progress(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    """How far along the signed-in person is with the required materials meant for them."""
    acks = _my_acks(db, admin)
    mine = [m for m in db.query(TrainingMaterial).filter(TrainingMaterial.is_published.is_(True), TrainingMaterial.requires_ack.is_(True)).all()
            if not m.audience_roles or admin.role in m.audience_roles or _can_manage(admin)]
    done = sum(1 for m in mine if m.id in acks and acks[m.id].version == m.version)
    return {"required_total": len(mine), "required_acknowledged": done, "required_pending": len(mine) - done,
            "percent": round(100 * done / len(mine)) if mine else 100}


@router.get("/compliance")
def compliance(db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    """Admin/HR: for every active person, how many of their required materials they have acknowledged."""
    _need_manager(admin)
    materials = db.query(TrainingMaterial).filter(TrainingMaterial.is_published.is_(True), TrainingMaterial.requires_ack.is_(True)).all()
    done: dict[str, set[str]] = {}
    for a in db.query(TrainingAcknowledgment).all():
        m = next((x for x in materials if x.id == a.material_id), None)
        if m is not None and a.version == m.version:
            done.setdefault(a.admin_id, set()).add(m.id)
    people = []
    for u in db.query(AdminUser).filter(AdminUser.is_active.is_(True)).order_by(AdminUser.username).all():
        needed = [m for m in materials if not m.audience_roles or u.role in m.audience_roles or u.role in MANAGER_ROLES]
        got = done.get(u.id, set())
        pending = [m.title for m in needed if m.id not in got]
        people.append({"user_id": u.id, "username": u.username, "role": u.role, "required_total": len(needed),
                       "acknowledged": len(needed) - len(pending), "pending_titles": pending[:10],
                       "percent": round(100 * (len(needed) - len(pending)) / len(needed)) if needed else 100})
    return {"people": people, "required_materials": len(materials)}


@router.get("/{material_id}/access")
def open_material(material_id: str, download: bool = False, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> dict:
    """A short-lived link to view/play/download the file, or the external link. Checked per person every time."""
    m = _get(db, admin, material_id)
    if m.file_path:
        try:
            url = storage.signed_url(m.file_path, m.file_name if download else None)
        except storage.StorageError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"kind": m.kind, "url": url, "file_name": m.file_name, "content_type": m.content_type, "expires_in": storage.SIGNED_URL_SECONDS, "external": False}
    return {"kind": m.kind, "url": m.external_url, "file_name": None, "content_type": None, "expires_in": None, "external": True}


@router.get("/{material_id}/preview")
def preview_material(material_id: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> Response:
    """The file itself, for showing inside the page (never as a download). Same per-person check as "access"; documents and images only."""
    m = _get(db, admin, material_id)
    if not m.file_path or m.kind != "document":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="There is no file to preview.")
    try:
        data = storage.get(m.file_path)
    except storage.StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(content=data, media_type=m.content_type or "application/octet-stream",
                    headers={"Content-Disposition": "inline", "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/{material_id}/acknowledgments", response_model=list[AckPerson])
def who_acknowledged(material_id: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> list[AckPerson]:
    _need_manager(admin)
    m = _get(db, admin, material_id)
    acks = {a.admin_id: a for a in db.query(TrainingAcknowledgment).filter(TrainingAcknowledgment.material_id == m.id, TrainingAcknowledgment.version == m.version).all()}
    return [AckPerson(user_id=u.id, username=u.username, role=u.role, acknowledged=u.id in acks, acknowledged_at=acks[u.id].acknowledged_at if u.id in acks else None)
            for u in _eligible_users(db, m)]


# ---- acknowledging --------------------------------------------------------------------------------------------------


@router.post("/{material_id}/acknowledge", response_model=TrainingRead)
def acknowledge(material_id: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> TrainingRead:
    m = _get(db, admin, material_id)
    if not m.requires_ack:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This material doesn't need an acknowledgment.")
    exists = db.query(TrainingAcknowledgment).filter(
        TrainingAcknowledgment.material_id == m.id, TrainingAcknowledgment.admin_id == admin.id, TrainingAcknowledgment.version == m.version
    ).first()
    if exists is None:
        db.add(TrainingAcknowledgment(material_id=m.id, admin_id=admin.id, version=m.version))
        db.commit()
    return _to_read(m, admin, _my_acks(db, admin))


# ---- managing -------------------------------------------------------------------------------------------------------


@router.post("", response_model=TrainingRead, status_code=status.HTTP_201_CREATED)
async def create_material(
    title: str = Form(..., min_length=1, max_length=200),
    description: str | None = Form(None, max_length=5000),
    category: str = Form("orientation"),
    external_url: str | None = Form(None, max_length=600),
    audience_roles: str | None = Form(None),
    requires_ack: bool = Form(False),
    is_published: bool = Form(True),
    file: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(get_current_admin),
) -> TrainingRead:
    _need_manager(admin)
    if category not in TRAINING_CATEGORIES:
        raise HTTPException(status_code=422, detail=f"category must be one of: {', '.join(TRAINING_CATEGORIES)}")
    try:
        link = clean_url(external_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    has_file = file is not None and bool(file.filename)
    if not has_file and not link:
        raise HTTPException(status_code=422, detail="Upload a file or paste a link.")
    if has_file and link:
        raise HTTPException(status_code=422, detail="Choose either a file or a link, not both.")

    m = TrainingMaterial(
        id=str(uuid.uuid4()), title=title.strip(), description=(description or "").strip() or None, category=category,
        kind="link", external_url=link, audience_roles=_parse_roles(audience_roles, db), requires_ack=requires_ack,
        is_published=is_published, created_by_id=admin.id,
    )
    if not m.title:
        raise HTTPException(status_code=422, detail="Title can't be empty.")
    path = None
    if has_file:
        data, ext = await _read_upload(file)  # type: ignore[arg-type]
        path = storage.new_path(m.id, ext)
        try:
            storage.put(path, data, storage.TYPES[ext][0])
        except storage.StorageError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        _attach_file(m, path, ext, file.filename or "", len(data))  # type: ignore[union-attr]
    db.add(m)
    try:
        db.commit()
    except Exception:
        db.rollback()
        storage.remove(path)
        raise
    db.refresh(m)
    if m.is_published:
        _announce(db, m, "New training material")
    return _to_read(m, admin, {})


@router.patch("/{material_id}", response_model=TrainingRead)
def update_material(material_id: str, payload: TrainingPatch, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> TrainingRead:
    _need_manager(admin)
    m = _get(db, admin, material_id)
    sent = payload.model_fields_set
    was_published = m.is_published
    if "title" in sent and payload.title is not None:
        m.title = payload.title
    if "description" in sent:
        m.description = (payload.description or "").strip() or None
    if "category" in sent and payload.category is not None:
        m.category = payload.category
    if "external_url" in sent:
        if m.file_path and payload.external_url:
            raise HTTPException(status_code=422, detail="This material is an uploaded file. Delete it and add a link instead.")
        if not m.file_path and not payload.external_url:
            raise HTTPException(status_code=422, detail="A link material needs a link.")
        if not m.file_path:
            m.external_url = payload.external_url
    if "audience_roles" in sent:
        m.audience_roles = _parse_roles(",".join(payload.audience_roles or []), db)
    if "requires_ack" in sent and payload.requires_ack is not None:
        m.requires_ack = payload.requires_ack
    if "is_published" in sent and payload.is_published is not None:
        m.is_published = payload.is_published
    if "sort_order" in sent and payload.sort_order is not None:
        m.sort_order = payload.sort_order
    bumped = payload.new_version
    if bumped:
        m.version += 1
    db.commit()
    db.refresh(m)
    if m.is_published and (not was_published):
        _announce(db, m, "New training material")
    elif m.is_published and bumped:
        _announce(db, m, "Updated - please read again")
    return _to_read(m, admin, _my_acks(db, admin))


@router.post("/{material_id}/file", response_model=TrainingRead)
async def replace_file(material_id: str, file: UploadFile = File(...), db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> TrainingRead:
    """Swaps in a new file. Counts as a new version, so everyone is asked to acknowledge again."""
    _need_manager(admin)
    m = _get(db, admin, material_id)
    data, ext = await _read_upload(file)
    path = storage.new_path(m.id, ext)
    try:
        storage.put(path, data, storage.TYPES[ext][0])
    except storage.StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    old = m.file_path
    _attach_file(m, path, ext, file.filename or "", len(data))
    m.version += 1
    db.commit()
    db.refresh(m)
    storage.remove(old)
    if m.is_published:
        _announce(db, m, "Updated - please read again")
    return _to_read(m, admin, _my_acks(db, admin))


@router.delete("/{material_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_material(material_id: str, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin)) -> None:
    _need_manager(admin)
    m = _get(db, admin, material_id)
    path = m.file_path
    db.query(TrainingAcknowledgment).filter(TrainingAcknowledgment.material_id == m.id).delete(synchronize_session=False)
    db.delete(m)
    db.commit()
    storage.remove(path)
