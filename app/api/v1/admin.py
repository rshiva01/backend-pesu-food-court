"""Admin console: vendors, all orders, audit log. Every route needs an admin
session (on a non-temporary password); every change is audited."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import current_admin
from app.db.models import AuditLog, Order, StaffAccount, User, Vendor
from app.db.models.enums import OrderStatus, PaymentMode, PaymentStatus, Role
from app.db.session import get_session
from app.schemas.admin import (
    AdminVendorOut,
    AuditOut,
    CredentialsOut,
    NewVendorIn,
    VendorPatchIn,
)
from app.schemas.catalog import VendorPublic
from app.schemas.orders import VendorOrderOut
from app.services import audit, staff_accounts
from app.services import orders as orders_svc
from app.services.auth import client_ip

router = APIRouter(prefix="/admin", tags=["admin"])

LIST_LIMIT = 200
DEFAULT_IMAGE = "/images/foodImage.png"
CLOSED = (OrderStatus.collected, OrderStatus.cancelled, OrderStatus.refunded)


def _rupees(paise: int) -> str:
    return f"₹{paise / 100:g}"


async def _log(
    db: AsyncSession, admin: User, request: Request, action: str, entity: str, detail: str | None
) -> None:
    acct = await db.get(StaffAccount, admin.id)
    audit.record(
        db,
        actor_id=admin.id,
        actor_label=acct.username if acct else "admin",
        action=action,
        entity=entity,
        detail=detail,
        ip=client_ip(request),
    )


async def _vendors_out(db: AsyncSession, vendors: list[Vendor]) -> list[AdminVendorOut]:
    if not vendors:
        return []
    ids = [v.id for v in vendors]
    counted = Order.status.not_in(orders_svc.NOT_COUNTED)
    stats = {
        vid: (n, rev)
        for vid, n, rev in (
            await db.execute(
                select(
                    Order.vendor_id,
                    func.count().filter(counted),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    counted & (Order.payment_status == PaymentStatus.paid),
                                    Order.total_paise,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                )
                .where(
                    Order.vendor_id.in_(ids),
                    Order.business_date == orders_svc.business_today(),
                    orders_svc.VISIBLE_TO_VENDOR,
                )
                .group_by(Order.vendor_id)
            )
        ).tuples()
    }
    owners = [v.owner_user_id for v in vendors if v.owner_user_id]
    names = {
        uid: name
        for uid, name in (
            await db.execute(
                select(StaffAccount.user_id, StaffAccount.username).where(
                    StaffAccount.user_id.in_(owners)
                )
            )
        ).tuples()
    }
    return [
        AdminVendorOut(
            **VendorPublic.model_validate(v, from_attributes=True).model_dump(),
            username=names.get(v.owner_user_id, "—") if v.owner_user_id else "—",
            token_prefix=v.token_prefix,
            is_active=v.is_active,
            orders_today=stats.get(v.id, (0, 0))[0],
            revenue_today_paise=stats.get(v.id, (0, 0))[1],
        )
        for v in vendors
    ]


async def _vendor(db: AsyncSession, vendor_id: uuid.UUID) -> Vendor:
    v = await db.scalar(select(Vendor).where(Vendor.id == vendor_id).with_for_update())
    if v is None:
        raise HTTPException(404, "Vendor not found")
    return v


async def _owner(db: AsyncSession, v: Vendor) -> tuple[User, StaffAccount]:
    user = await db.get(User, v.owner_user_id) if v.owner_user_id else None
    acct = await db.get(StaffAccount, user.id, with_for_update=True) if user else None
    if user is None or acct is None:
        raise HTTPException(409, "This vendor has no staff login")
    return user, acct


# ------------------------------------------------------------------ vendors
@router.get("/vendors")
async def list_vendors(
    _: User = Depends(current_admin), db: AsyncSession = Depends(get_session)
) -> list[AdminVendorOut]:
    rows = await db.scalars(select(Vendor).order_by(Vendor.created_at))
    return await _vendors_out(db, list(rows))


@router.post("/vendors", status_code=201)
async def create_vendor(
    body: NewVendorIn,
    request: Request,
    admin: User = Depends(current_admin),
    db: AsyncSession = Depends(get_session),
) -> CredentialsOut:
    # Checked one by one so the admin learns which field clashes. The unique
    # constraints still guard a race (→ 500 on a near-impossible double submit).
    if await db.scalar(select(Vendor.id).where(Vendor.slug == body.slug)):
        raise HTTPException(409, "That slug is taken")
    if await db.scalar(select(Vendor.id).where(Vendor.token_prefix == body.token_prefix)):
        raise HTTPException(409, "That token prefix is taken")
    if await db.scalar(select(StaffAccount.user_id).where(StaffAccount.username == body.username)):
        raise HTTPException(409, "That username is taken")

    creds = staff_accounts.new_credentials(body.username)
    user = User(role=Role.vendor, name=f"{body.name} staff")
    db.add(user)
    await db.flush()
    acct = StaffAccount(
        user_id=user.id, username=body.username, password_hash="", totp_secret_enc=""
    )
    await staff_accounts.apply_credentials(acct, creds)
    db.add(acct)
    v = Vendor(
        name=body.name,
        slug=body.slug,
        token_prefix=body.token_prefix,
        image_url=DEFAULT_IMAGE,
        prep_minutes=10,
        is_open=False,
        owner_user_id=user.id,
    )
    db.add(v)
    await db.flush()
    await _log(
        db, admin, request, "vendor.create", body.name, f"@{body.username} · {body.token_prefix}"
    )
    await db.commit()
    (out,) = await _vendors_out(db, [v])
    return CredentialsOut(
        vendor=out,
        temp_password=creds.temp_password,
        totp_secret=creds.totp_secret,
        otpauth_uri=creds.otpauth_uri,
    )


@router.patch("/vendors/{vendor_id}")
async def update_vendor(
    vendor_id: uuid.UUID,
    body: VendorPatchIn,
    request: Request,
    admin: User = Depends(current_admin),
    db: AsyncSession = Depends(get_session),
) -> AdminVendorOut:
    v = await _vendor(db, vendor_id)
    if v.is_active != body.is_active:
        v.is_active = body.is_active
        if not body.is_active:
            v.is_open = False
        user = await db.get(User, v.owner_user_id) if v.owner_user_id else None
        if user is not None:
            user.is_active = body.is_active
            if not body.is_active:
                await staff_accounts.revoke_sessions(db, user.id)  # signed out at once
        action = "vendor.enable" if body.is_active else "vendor.disable"
        await _log(db, admin, request, action, v.name, None)
        await db.commit()
    (out,) = await _vendors_out(db, [v])
    return out


@router.post("/vendors/{vendor_id}/reset-login")
async def reset_vendor_login(
    vendor_id: uuid.UUID,
    request: Request,
    admin: User = Depends(current_admin),
    db: AsyncSession = Depends(get_session),
) -> CredentialsOut:
    """Lost phone / forgotten password: new temp password + authenticator key,
    every existing session of that vendor signed out."""
    v = await _vendor(db, vendor_id)
    user, acct = await _owner(db, v)
    creds = staff_accounts.new_credentials(acct.username)
    await staff_accounts.apply_credentials(acct, creds)
    await staff_accounts.revoke_sessions(db, user.id)
    await _log(db, admin, request, "vendor.reset_login", v.name, f"@{acct.username}")
    await db.commit()
    (out,) = await _vendors_out(db, [v])
    return CredentialsOut(
        vendor=out,
        temp_password=creds.temp_password,
        totp_secret=creds.totp_secret,
        otpauth_uri=creds.otpauth_uri,
    )


# ------------------------------------------------------------------- orders
@router.get("/orders")
async def list_orders(
    vendor: uuid.UUID | None = Query(None),
    status: OrderStatus | None = Query(None),
    _: User = Depends(current_admin),
    db: AsyncSession = Depends(get_session),
) -> list[VendorOrderOut]:
    q = select(Order).order_by(Order.created_at.desc()).limit(LIST_LIMIT)
    if vendor is not None:
        q = q.where(Order.vendor_id == vendor)
    if status is not None:
        q = q.where(Order.status == status)
    return await orders_svc.vendor_orders_out(db, list(await db.scalars(q)))


async def _lock_order(db: AsyncSession, order_id: uuid.UUID) -> Order:
    o = await db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if o is None:
        raise HTTPException(404, "Order not found")
    return o


async def _order_done(
    db: AsyncSession, admin: User, request: Request, o: Order, action: str
) -> VendorOrderOut:
    v = await db.get(Vendor, o.vendor_id)
    entity = f"{v.name if v else '?'} {o.token_no or str(o.id)[:8]}"
    await _log(db, admin, request, action, entity, _rupees(o.total_paise))
    await db.commit()
    return (await orders_svc.vendor_orders_out(db, [o]))[0]


@router.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: uuid.UUID,
    request: Request,
    admin: User = Depends(current_admin),
    db: AsyncSession = Depends(get_session),
) -> VendorOrderOut:
    o = await _lock_order(db, order_id)
    if o.status in CLOSED:
        raise HTTPException(409, "Order is already closed")
    if o.payment_status == PaymentStatus.paid:
        raise HTTPException(409, "Paid order — refund it instead")
    # An online payment that lands after this is auto-refunded (confirm_payment).
    o.status = OrderStatus.cancelled
    return await _order_done(db, admin, request, o, "order.cancel")


@router.post("/orders/{order_id}/refund")
async def refund_order(
    order_id: uuid.UUID,
    request: Request,
    admin: User = Depends(current_admin),
    db: AsyncSession = Depends(get_session),
) -> VendorOrderOut:
    o = await _lock_order(db, order_id)
    if o.payment_status != PaymentStatus.paid:
        raise HTTPException(409, "Only paid orders can be refunded")
    if o.payment_mode == PaymentMode.online:
        from app.services.order_payments import refund_order as gateway_refund

        await gateway_refund(db, o)  # raises (nothing changes) if the gateway refuses
    o.payment_status = PaymentStatus.refunded  # counter: vendor hands the cash back
    o.status = OrderStatus.refunded
    return await _order_done(db, admin, request, o, "order.refund")


# -------------------------------------------------------------------- audit
@router.get("/audit")
async def audit_log(
    _: User = Depends(current_admin), db: AsyncSession = Depends(get_session)
) -> list[AuditOut]:
    rows = await db.scalars(select(AuditLog).order_by(AuditLog.at.desc()).limit(LIST_LIMIT))
    return [
        AuditOut(
            id=r.id, at=r.at, actor=r.actor_label, action=r.action, entity=r.entity, detail=r.detail
        )
        for r in rows
    ]
