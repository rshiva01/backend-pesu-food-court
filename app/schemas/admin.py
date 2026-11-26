import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, StrictBool, StringConstraints

from app.schemas.catalog import VendorPublic
from app.schemas.common import Strict

# Same rules and limits as the admin "New vendor" form and the mock. Pydantic checks
# the pattern before to_lower/to_upper, so patterns accept either case.
VendorName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=40)]
_SLUG = r"^[a-zA-Z0-9]+(-[a-zA-Z0-9]+)*$"
_USERNAME = r"^[a-zA-Z][a-zA-Z0-9_]{2,19}$"
Slug = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=40, pattern=_SLUG)
]
TokenPrefix = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[a-zA-Z]{3}$")
]
Username = Annotated[
    str, StringConstraints(strip_whitespace=True, to_lower=True, pattern=_USERNAME)
]


class NewVendorIn(Strict):
    name: VendorName
    slug: Slug
    token_prefix: TokenPrefix
    username: Username


class VendorPatchIn(Strict):
    is_active: StrictBool


class AdminVendorOut(VendorPublic):
    username: str
    token_prefix: str
    is_active: bool
    orders_today: int
    revenue_today_paise: int


class CredentialsOut(BaseModel):
    """Shown to the admin exactly once (create / reset login)."""

    vendor: AdminVendorOut
    temp_password: str
    totp_secret: str
    otpauth_uri: str


class AuditOut(BaseModel):
    id: uuid.UUID
    at: datetime
    actor: str
    action: str
    entity: str
    detail: str | None
