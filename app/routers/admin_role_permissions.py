import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.models.access_role import AccessRole
from app.models.admin_user import AdminUser
from app.models.role_permission import RolePermission
from app.schemas.role_permission import (
    AbilityItem,
    AccessRoleCreate,
    AccessRoleResponse,
    AccessRoleUpdate,
    MenuItem,
    MyPermissionsResponse,
    RoleCatalogItem,
    RoleCatalogResponse,
    RolePermissionRead,
    RolePermissionsResponse,
    RolePermissionUpdate,
    RolePermissionUpdateResponse,
)
from app.services import access_roles
from app.services.auth import get_current_admin, require_roles
from app.services.role_permissions import (
    ALL_ROLES,
    MENU_PATHS,
    MENU_REGISTRY,
    get_all_effective_permissions,
    get_effective_menus_for_role,
)

# Never offered to a custom role: it stays administrators-only whatever is ticked.
ADMIN_ONLY_MENUS = {"/admin/role-permissions"}

logger = logging.getLogger("bidii.role_permissions")

router = APIRouter(prefix="/api/admin/role-permissions", tags=["admin-role-permissions"])


@router.get("/mine", response_model=MyPermissionsResponse)
def get_my_permissions(
    db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)
) -> MyPermissionsResponse:
    """
    Any logged-in admin can call this - it only ever describes their own
    access, never another role's. Powers AdminLayout's sidebar filtering
    and route guard on every dashboard page load.
    """
    return MyPermissionsResponse(
        role=current_admin.role,
        allowed_menus=get_effective_menus_for_role(db, current_admin.role),
        abilities=access_roles.abilities_for(db, current_admin.role),
    )


@router.get("", response_model=RolePermissionsResponse, dependencies=[Depends(require_roles("admin"))])
def list_role_permissions(db: Session = Depends(get_db)) -> RolePermissionsResponse:
    """Admin-only - powers the Roles & Permissions settings page's full grid."""
    permissions = get_all_effective_permissions(db)
    custom = {r.key: r for r in access_roles.custom_roles(db)}
    counts = access_roles.user_counts(db)
    return RolePermissionsResponse(
        menus=[MenuItem(path=path, label=label) for path, label in MENU_REGISTRY],
        abilities=[AbilityItem(**a) for a in access_roles.ABILITIES],
        items=[_read(p.role, p.allowed_menus, p.is_default, custom.get(p.role), counts.get(p.role, 0)) for p in permissions],
    )


def _read(role: str, menus: list[str], is_default: bool, custom: AccessRole | None, user_count: int = 0) -> RolePermissionRead:
    return RolePermissionRead(
        role=role,
        allowed_menus=menus,
        is_default=is_default,
        label=custom.label if custom is not None else access_roles.BUILTIN_LABELS.get(role, role),
        is_custom=custom is not None,
        description=custom.description if custom is not None else None,
        loan_view=custom.loan_view if custom is not None else None,
        abilities=[k for k in (custom.abilities or []) if k in access_roles.ABILITY_KEYS] if custom is not None else [],
        user_count=user_count,
    )


@router.get("/roles", response_model=RoleCatalogResponse)
def list_roles(db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> RoleCatalogResponse:
    """
    Every selectable role with its display name - built-in and custom. Any signed-in admin may read it (it is only
    names, and pages such as Training show a role's name). Powers the System Users role dropdown.
    """
    return RoleCatalogResponse(items=[RoleCatalogItem(**item) for item in access_roles.role_catalog(db)])


@router.put("/{role}", response_model=RolePermissionUpdateResponse, dependencies=[Depends(require_roles("admin"))])
def update_role_permissions(
    role: str,
    payload: RolePermissionUpdate,
    db: Session = Depends(get_db),
    current_admin: AdminUser = Depends(get_current_admin),
) -> RolePermissionUpdateResponse:
    """
    Admin-only. "admin" itself can't be edited here - it always has every
    menu, unconditionally, specifically so nobody (including by mistake)
    can lock every admin account out of the dashboard. Attempting to
    update it is rejected outright rather than silently ignored.
    """
    if role == "admin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The admin role always has full access and can't be restricted here.",
        )
    if role not in access_roles.configurable_roles(db):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f'Unknown role "{role}".')

    invalid = [p for p in payload.allowed_menus if p not in MENU_PATHS]
    if invalid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown menu path(s): {', '.join(invalid)}")
    if role not in ALL_ROLES and any(p in ADMIN_ONLY_MENUS for p in payload.allowed_menus):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Roles & Permissions is for administrators only.")

    # Previously every role was forced to always keep Overview, since the
    # frontend's login/redirect logic assumed "/admin" was always a safe
    # landing page. That's no longer true - AdminLayout.tsx and
    # AdminLogin.tsx now compute each role's own actual first allowed page
    # instead of hardcoding "/admin" (see getLandingPath() in
    # src/lib/roleAccess.ts), so Overview can be safely turned off for a
    # role like any other menu entry - nothing to force here anymore.
    allowed = list(dict.fromkeys(payload.allowed_menus))  # de-duplicate while preserving order

    row = db.query(RolePermission).filter(RolePermission.role == role).first()
    if row is None:
        row = RolePermission(role=role)
        db.add(row)
    row.allowed_menus = allowed
    row.updated_by = current_admin.username
    db.commit()
    db.refresh(row)

    logger.info("Admin %r updated menu permissions for role %r: %s", current_admin.username, role, allowed)
    custom = access_roles.get_custom_role(db, role)
    return RolePermissionUpdateResponse(data=_read(row.role, row.allowed_menus, False, custom, access_roles.user_counts(db).get(role, 0)))


# ---------------------------------------------------------------------------
# Custom roles (create / rename / delete). Built-in roles can't be created, renamed or deleted here.
# ---------------------------------------------------------------------------


def _audit(db: Session, actor: str, action: str, role: str, details: dict) -> None:
    """Writes to the Staff Performance audit log when that module is on; never lets a logging problem undo the change."""
    if not get_settings().performance_module_enabled:
        return
    try:
        from app.services.performance_config import log_audit

        log_audit(db, actor, action, "access_role", role, details)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Couldn't write the audit entry for %s on role %r", action, role)


def _copy_performance_grants(db: Session, source: str, target: str, actor: str) -> int:
    """
    Gives `target` the Staff Performance permissions `source` has right now. Sensitive ones (anonymise, audit log, lock months...)
    are NOT copied: they must be granted on purpose from the permissions table, which asks for a confirmation.
    """
    if not get_settings().performance_module_enabled:
        return 0
    from app.models.performance import PerformancePermissionGrant
    from app.services import performance_permissions as perm

    copied = 0
    for key in perm.effective_for_role(db, source):
        cap = perm.BY_KEY.get(key)
        if cap is None or cap.sensitive:
            continue
        db.add(PerformancePermissionGrant(role=target, capability=key, allowed=True, updated_by=actor))
        copied += 1
    return copied


@router.post(
    "", response_model=AccessRoleResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles("admin"))]
)
def create_role(
    payload: AccessRoleCreate, db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)
) -> AccessRoleResponse:
    """
    Creates a custom dashboard role (e.g. "Customer Service"). It starts with no access at all unless you copy another
    role or pass menus, then everything is tuned on this page like any other role. Administrators only.
    """
    if payload.loan_view not in access_roles.LOAN_VIEWS:
        raise HTTPException(status_code=422, detail='loan_view must be "none", "own", "own_branch" or "all".')
    unknown = [k for k in payload.abilities if k not in access_roles.ABILITY_KEYS]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown ability: {', '.join(unknown)}")
    label = payload.label.strip()
    if db.query(AccessRole.id).filter(func.lower(AccessRole.label) == label.lower()).first() is not None or label.lower() in {
        v.lower() for v in access_roles.BUILTIN_LABELS.values()
    }:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f'A role named "{label}" already exists.')

    try:
        key = access_roles.validate_key(db, payload.key) if payload.key else access_roles.unique_key_for(db, label)
    except access_roles.RoleKeyError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT if "exists" in str(exc) else 422, detail=str(exc)) from exc

    if payload.copy_from is not None:
        if payload.copy_from == "admin" or not access_roles.is_known_role(db, payload.copy_from):
            raise HTTPException(status_code=422, detail="Choose an existing role (other than Admin) to copy.")
        menus = list(get_effective_menus_for_role(db, payload.copy_from))
    else:
        menus = list(payload.allowed_menus or [])
    invalid = [p for p in menus if p not in MENU_PATHS]
    if invalid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown menu path(s): {', '.join(invalid)}")
    menus = [p for p in dict.fromkeys(menus) if p not in ADMIN_ONLY_MENUS]

    role = AccessRole(
        key=key, label=label, description=(payload.description or None), loan_view=payload.loan_view,
        abilities=list(dict.fromkeys(payload.abilities)), created_by=current_admin.username,
    )
    db.add(role)
    db.add(RolePermission(role=key, allowed_menus=menus, updated_by=current_admin.username))
    copied = _copy_performance_grants(db, payload.copy_from, key, current_admin.username) if payload.copy_from else 0
    db.commit()
    db.refresh(role)

    logger.info("Admin %r created role %r (%s) with %d menu(s)", current_admin.username, key, label, len(menus))
    _audit(db, current_admin.username, "access_role.create", key, {"label": label, "copy_from": payload.copy_from, "menus": len(menus), "performance_permissions": copied})
    return AccessRoleResponse(message="Role created.", data=_read(key, menus, False, role, 0))


@router.patch("/{role}", response_model=AccessRoleResponse, dependencies=[Depends(require_roles("admin"))])
def update_role(
    role: str, payload: AccessRoleUpdate, db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)
) -> AccessRoleResponse:
    """Renames a custom role or changes its description / loan view. The key never changes (people are linked by it)."""
    row = access_roles.get_custom_role(db, role)
    if row is None:
        raise HTTPException(status_code=404, detail="Only roles you created can be edited here.")
    if payload.label is not None:
        label = payload.label.strip()
        clash = db.query(AccessRole.id).filter(func.lower(AccessRole.label) == label.lower(), AccessRole.key != role).first()
        if clash is not None or label.lower() in {v.lower() for v in access_roles.BUILTIN_LABELS.values()}:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f'A role named "{label}" already exists.')
        row.label = label
    if payload.description is not None:
        row.description = payload.description or None
    if payload.loan_view is not None:
        if payload.loan_view not in access_roles.LOAN_VIEWS:
            raise HTTPException(status_code=422, detail='loan_view must be "none", "own", "own_branch" or "all".')
        row.loan_view = payload.loan_view
    if payload.abilities is not None:
        unknown = [k for k in payload.abilities if k not in access_roles.ABILITY_KEYS]
        if unknown:
            raise HTTPException(status_code=422, detail=f"Unknown ability: {', '.join(unknown)}")
        row.abilities = list(dict.fromkeys(payload.abilities))
    db.commit()
    db.refresh(row)
    perm_row = db.query(RolePermission).filter(RolePermission.role == role).first()
    menus = list(perm_row.allowed_menus) if perm_row else []
    _audit(db, current_admin.username, "access_role.update", role, {"label": row.label, "loan_view": row.loan_view, "abilities": row.abilities or []})
    return AccessRoleResponse(data=_read(role, menus, False, row, access_roles.user_counts(db).get(role, 0)))


@router.delete("/{role}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_roles("admin"))])
def delete_role(role: str, db: Session = Depends(get_db), current_admin: AdminUser = Depends(get_current_admin)) -> None:
    """Deletes a custom role. Refused while any login still has it (move those people to another role first)."""
    row = access_roles.get_custom_role(db, role)
    if row is None:
        raise HTTPException(status_code=404, detail="Only roles you created can be deleted.")
    in_use = access_roles.user_counts(db).get(role, 0)
    if in_use:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{in_use} login(s) still use this role. Change their role first, then delete it.",
        )
    db.query(RolePermission).filter(RolePermission.role == role).delete(synchronize_session=False)
    if get_settings().performance_module_enabled:
        from app.models.performance import PerformancePermissionGrant, PerformanceRole

        db.query(PerformancePermissionGrant).filter(PerformancePermissionGrant.role == role).delete(synchronize_session=False)
        db.query(PerformanceRole).filter(PerformanceRole.default_access_role == role).update(
            {PerformanceRole.default_access_role: None}, synchronize_session=False
        )
    db.delete(row)
    db.commit()
    logger.info("Admin %r deleted role %r", current_admin.username, role)
    _audit(db, current_admin.username, "access_role.delete", role, {"label": row.label})

