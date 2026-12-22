from pydantic import BaseModel, Field


class MenuItem(BaseModel):
    path: str
    label: str


class MyPermissionsResponse(BaseModel):
    """What GET /api/admin/role-permissions/mine returns - any logged-in
    admin can call this, it only ever describes their own access."""

    role: str
    allowed_menus: list[str]
    abilities: list[str] = []  # extra things this login may do (see access_roles.ABILITIES); admin has all


class AbilityItem(BaseModel):
    key: str
    label: str
    description: str
    group: str
    sensitive: bool = False


class RolePermissionRead(BaseModel):
    role: str
    allowed_menus: list[str]
    is_default: bool
    # Added with custom roles. All optional/defaulted so existing clients keep working unchanged.
    label: str | None = None
    is_custom: bool = False
    description: str | None = None
    loan_view: str | None = None  # custom roles only: "none" | "own" | "own_branch" | "all"
    abilities: list[str] = []  # custom roles only
    user_count: int = 0


class RolePermissionsResponse(BaseModel):
    """What GET /api/admin/role-permissions returns - admin-only, the
    full settings-page view across every configurable role."""

    menus: list[MenuItem]
    items: list[RolePermissionRead]
    abilities: list[AbilityItem] = []  # every ability a custom role can be given


class RolePermissionUpdate(BaseModel):
    allowed_menus: list[str] = Field(
        default_factory=list,
        description="Menu paths this role should be able to access. Must be a subset of the registered menu paths.",
    )


class RolePermissionUpdateResponse(BaseModel):
    success: bool = True
    message: str = "Permissions updated."
    data: RolePermissionRead


class RoleCatalogItem(BaseModel):
    """One selectable role (for the System Users dropdown and for showing role names)."""

    key: str
    label: str
    is_custom: bool = False
    description: str | None = None
    loan_view: str | None = None


class RoleCatalogResponse(BaseModel):
    items: list[RoleCatalogItem]


class AccessRoleCreate(BaseModel):
    """Create a custom dashboard role. Everything but the label is optional."""

    label: str = Field(min_length=2, max_length=80)
    key: str | None = Field(default=None, max_length=20, description="Leave empty to make one from the label.")
    description: str | None = Field(default=None, max_length=500)
    copy_from: str | None = Field(default=None, description="Start with another role's menus and Staff Performance permissions.")
    allowed_menus: list[str] | None = Field(default=None, description="Menus to start with (ignored when copy_from is given).")
    loan_view: str = Field(default="none", description='"none", "own" (only theirs), "own_branch" or "all" - which loan applications it can see.')
    abilities: list[str] = Field(default_factory=list, description="Extra things it may do (see GET /role-permissions -> abilities).")


class AccessRoleUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=500)
    loan_view: str | None = None
    abilities: list[str] | None = None


class AccessRoleResponse(BaseModel):
    success: bool = True
    message: str = "Role saved."
    data: RolePermissionRead
