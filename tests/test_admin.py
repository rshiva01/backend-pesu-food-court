from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.cli import _add_staff
from app.db.models import AuditLog, Payment
from app.db.models.enums import GatewayPaymentStatus, Role
from app.db.session import get_session
from app.services.payments.fake import FakeProvider
from tests.helpers import SECRET, FakeSms, body, code_at, login_student, staff_login, vendor_login
from tests.test_payments import checkout, pay, place_online
from tests.test_payments import gw as gw

API = "/api/v1"
NEW = {"name": "Chai Point", "slug": "chai-point", "token_prefix": "CHA", "username": "chai"}


@pytest.fixture
async def admin(make_client: Callable[[], AsyncClient]) -> AsyncIterator[AsyncClient]:
    await _add_staff("boss", "boss-pass-1234", Role.admin, "Admin", SECRET)
    async with make_client() as c:
        assert await staff_login(c, "boss", "boss-pass-1234", code_at()) == 200
        yield c


@asynccontextmanager
async def new_vendor_login(
    make_client: Callable[[], AsyncClient], creds: dict[str, Any]
) -> AsyncIterator[AsyncClient]:
    async with make_client() as c:
        code = pyotp.TOTP(creds["totp_secret"]).now()
        r = await c.post(
            f"{API}/auth/staff/login",
            json={
                "username": creds["vendor"]["username"],
                "password": creds["temp_password"],
                "totp": code,
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["must_change_password"] is True
        yield c


async def actions() -> list[str]:
    async for db in get_session():
        return list(await db.scalars(select(AuditLog.action).order_by(AuditLog.at)))
    return []


# ------------------------------------------------------------------- access
async def test_admin_routes_need_admin(
    client: AsyncClient, sms: FakeSms, shop: Any, make_client: Callable[[], AsyncClient]
) -> None:
    routes = [
        ("GET", "/admin/vendors"),
        ("POST", "/admin/vendors"),
        ("PATCH", f"/admin/vendors/{shop['dosa'].id}"),
        ("POST", f"/admin/vendors/{shop['dosa'].id}/reset-login"),
        ("GET", "/admin/orders"),
        ("POST", f"/admin/orders/{shop['dosa'].id}/cancel"),
        ("GET", "/admin/audit"),
    ]
    async with make_client() as anon:
        for m, p in routes:
            assert (await anon.request(m, API + p, json={})).status_code == 401, p
    await login_student(client, sms)  # student cookie is a different audience
    for m, p in routes:
        assert (await client.request(m, API + p, json={})).status_code == 401, p
    async with vendor_login(make_client, "dosa") as v:
        for m, p in routes:
            assert (await v.request(m, API + p, json={})).status_code == 403, p


# ------------------------------------------------------------------ vendors
async def test_create_vendor_and_first_login(
    admin: AsyncClient, make_client: Callable[[], AsyncClient]
) -> None:
    r = await admin.post(f"{API}/admin/vendors", json=NEW)
    assert r.status_code == 201, r.text
    creds = r.json()
    v = creds["vendor"]
    assert (v["username"], v["token_prefix"], v["is_active"], v["is_open"]) == (
        "chai",
        "CHA",
        True,
        False,
    )
    assert len(creds["temp_password"]) == 15 and creds["otpauth_uri"].startswith("otpauth://")
    listed = (await admin.get(f"{API}/admin/vendors")).json()
    assert [x["slug"] for x in listed] == ["chai-point"]
    assert "chai-point" in [x["slug"] for x in (await admin.get(f"{API}/vendors")).json()]

    async with new_vendor_login(make_client, creds) as c:
        me = (await c.get(f"{API}/vendor/me")).json()
        assert me["user"]["must_change_password"] is True
        r = await c.get(f"{API}/vendor/orders")
        assert (r.status_code, r.json()["detail"]) == (403, "Password change required")

        pw = f"{API}/auth/staff/password"
        bad = {"current_password": "nope", "new_password": "a-good-new-pass"}
        assert (await c.post(pw, json=bad)).status_code == 400
        temp = creds["temp_password"]
        assert (
            await c.post(pw, json={"current_password": temp, "new_password": "short"})
        ).status_code == 422
        assert (
            await c.post(pw, json={"current_password": temp, "new_password": "my-chai1234"})
        ).status_code == 422  # contains username
        r = await c.post(pw, json={"current_password": temp, "new_password": "tea-time-4-all"})
        assert r.status_code == 200, r.text
        assert r.json()["must_change_password"] is False
        assert (await c.get(f"{API}/vendor/orders")).status_code == 200  # same session kept

    assert "vendor.create" in await actions()
    assert "auth.password_changed" in await actions()


@pytest.mark.parametrize(
    ("patch", "msg"),
    [
        ({"slug": "dosa-corner"}, "That slug is taken"),
        ({"token_prefix": "dos"}, "That token prefix is taken"),
        ({"username": "Dosa"}, "That username is taken"),
    ],
)
async def test_create_vendor_conflicts(
    admin: AsyncClient, shop: Any, patch: dict[str, str], msg: str
) -> None:
    r = await admin.post(f"{API}/admin/vendors", json={**NEW, **patch})
    assert (r.status_code, r.json()["detail"]) == (409, msg)


@pytest.mark.parametrize(
    "patch",
    [
        {"name": "x"},
        {"slug": "Bad Slug!"},
        {"token_prefix": "AB"},
        {"token_prefix": "A1C"},
        {"username": "1abc"},
        {"username": "ab"},
        {"is_open": True},  # unknown field
    ],
)
async def test_create_vendor_validation(admin: AsyncClient, patch: dict[str, Any]) -> None:
    assert (await admin.post(f"{API}/admin/vendors", json={**NEW, **patch})).status_code == 422


async def test_create_vendor_messages(admin: AsyncClient) -> None:
    r = await admin.post(f"{API}/admin/vendors", json={**NEW, "token_prefix": "AB"})
    assert r.json()["detail"] == "Token prefix must be 3 letters"
    messy = {**NEW, "name": " Ab Cafe ", "slug": "AB-Cafe"}
    r = await admin.post(f"{API}/admin/vendors", json=messy)
    assert r.status_code == 201  # trimmed + lower-cased
    assert (r.json()["vendor"]["name"], r.json()["vendor"]["slug"]) == ("Ab Cafe", "ab-cafe")


async def test_disable_vendor_logs_staff_out(
    admin: AsyncClient, client: AsyncClient, shop: Any, make_client: Callable[[], AsyncClient]
) -> None:
    url = f"{API}/admin/vendors/{shop['dosa'].id}"
    async with vendor_login(make_client, "dosa") as v:
        r = await admin.patch(url, json={"is_active": False})
        assert r.status_code == 200
        assert (r.json()["is_active"], r.json()["is_open"]) == (False, False)
        assert (await v.get(f"{API}/vendor/me")).status_code == 401  # at once
    slugs = [x["slug"] for x in (await client.get(f"{API}/vendors")).json()]
    assert "dosa-corner" not in slugs
    async with make_client() as c:
        assert await staff_login(c, "dosa", "dosa-pass-123", code_at(1)) == 401

    assert (await admin.patch(url, json={"is_active": True})).json()["is_active"] is True
    async with make_client() as c:
        assert await staff_login(c, "dosa", "dosa-pass-123", code_at(1)) == 200
    assert (await admin.patch(url, json={"is_active": "yes"})).status_code == 422
    assert [a for a in await actions() if a.startswith("vendor.")] == [
        "vendor.disable",
        "vendor.enable",
    ]


async def test_reset_login(
    admin: AsyncClient, shop: Any, make_client: Callable[[], AsyncClient]
) -> None:
    async with vendor_login(make_client, "dosa") as old:
        r = await admin.post(f"{API}/admin/vendors/{shop['dosa'].id}/reset-login")
        assert r.status_code == 200, r.text
        creds = r.json()
        assert (await old.get(f"{API}/vendor/me")).status_code == 401  # old session gone
    async with make_client() as c:  # old password no longer works
        assert await staff_login(c, "dosa", "dosa-pass-123", code_at(1)) == 401
    async with new_vendor_login(make_client, creds) as c:
        assert (await c.get(f"{API}/vendor/menu")).status_code == 403  # must change first
    assert "vendor.reset_login" in await actions()

    missing = "00000000-0000-0000-0000-000000000000"
    assert (await admin.post(f"{API}/admin/vendors/{missing}/reset-login")).status_code == 404


# ------------------------------------------------------------------- orders
async def test_orders_cancel_and_counter_refund(
    admin: AsyncClient,
    client: AsyncClient,
    sms: FakeSms,
    shop: Any,
    make_client: Callable[[], AsyncClient],
) -> None:
    await login_student(client, sms)
    r = await client.post(
        f"{API}/orders",
        json=body((shop["dosa"], [(shop["masala"], 1)]), (shop["pizza"], [(shop["marg"], 1)])),
    )
    dosa, pizza = r.json()["orders"]

    listed = (await admin.get(f"{API}/admin/orders")).json()
    assert {o["id"] for o in listed} == {dosa["id"], pizza["id"]}
    assert listed[0]["student_label"].startswith("Student")
    only = (await admin.get(f"{API}/admin/orders", params={"vendor": str(shop["pizza"].id)})).json()
    assert [o["id"] for o in only] == [pizza["id"]]
    assert (await admin.get(f"{API}/admin/orders", params={"status": "bogus"})).status_code == 422

    # unpaid counter order: cancel ok, then closed
    url = f"{API}/admin/orders/{pizza['id']}"
    r = await admin.post(f"{url}/refund")
    assert r.json()["detail"] == "Only paid orders can be refunded"
    r = await admin.post(f"{url}/cancel")
    assert (r.status_code, r.json()["status"]) == (200, "cancelled")
    assert (await admin.post(f"{url}/cancel")).json()["detail"] == "Order is already closed"
    by_status = (await admin.get(f"{API}/admin/orders", params={"status": "cancelled"})).json()
    assert [o["id"] for o in by_status] == [pizza["id"]]

    # paid at counter: cancel refused, refund marks it refunded (cash back)
    async with vendor_login(make_client, "dosa") as v:
        assert (await v.post(f"{API}/vendor/orders/{dosa['id']}/mark-paid")).status_code == 200
    url = f"{API}/admin/orders/{dosa['id']}"
    assert (await admin.post(f"{url}/cancel")).json()["detail"] == "Paid order — refund it instead"
    r = await admin.post(f"{url}/refund")
    assert (r.json()["status"], r.json()["payment_status"]) == ("refunded", "refunded")
    assert (await admin.post(f"{url}/refund")).status_code == 409

    stats = {v["slug"]: v for v in (await admin.get(f"{API}/admin/vendors")).json()}
    assert stats["dosa-corner"]["revenue_today_paise"] == 0  # refunded: not counted
    assert {"order.cancel", "order.refund"} <= set(await actions())


async def test_refund_online_goes_through_gateway(
    admin: AsyncClient, client: AsyncClient, sms: FakeSms, shop: Any, gw: FakeProvider
) -> None:
    await login_student(client, sms)
    (o,) = await place_online(client, shop)
    p = await pay(client, o["id"])
    await client.post(
        f"{API}/orders/{o['id']}/pay/verify", json=checkout(gw, p["provider_order_id"])
    )
    url = f"{API}/admin/orders/{o['id']}/refund"
    gw.fail_next = True
    assert (await admin.post(url)).status_code == 502
    assert (await client.get(f"{API}/orders/{o['id']}")).json()["payment_status"] == "paid"
    r = await admin.post(url)
    assert (r.status_code, r.json()["status"]) == (200, "refunded")
    assert [amt for _, amt in gw.refunds] == [12000]
    async for db in get_session():
        row = await db.scalar(select(Payment))
        assert row is not None and row.status == GatewayPaymentStatus.refunded


async def test_audit_log(admin: AsyncClient) -> None:
    await admin.post(f"{API}/admin/vendors", json=NEW)
    log = (await admin.get(f"{API}/admin/audit")).json()
    assert log[0]["action"] == "vendor.create"  # newest first
    assert (log[0]["actor"], log[0]["entity"], log[0]["detail"]) == (
        "boss",
        "Chai Point",
        "@chai · CHA",
    )
    assert set(log[0]) == {"id", "at", "actor", "action", "entity", "detail"}
