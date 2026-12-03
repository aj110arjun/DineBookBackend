"""Promotional campaigns: management, permissions, visibility, timing and booking discounts."""

from __future__ import annotations

import io
import threading
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.db.database import SessionLocal
from app.main import app
from app.models.campaigns import CampaignStatus, PromotionalCampaign
from app.models.reservation import Reservation, ReservationStatus
from app.models.restaurant import RestaurantStatus
from app.models.user import UserRole
from app.models.wallet import WalletAccount
from app.services.promotional_campaigns import campaign_discount, campaign_status
from tests.factories import (
    auth_headers,
    booking_payload,
    fund_wallet,
    make_floor,
    make_restaurant,
    make_table,
    make_user,
)

ADMIN_API = "/api/admin/campaigns"
MANAGER_API = "/api/manager/campaigns"
PUBLIC_API = "/api/customer/campaigns"


def iso(moment: datetime) -> str:
    return moment.isoformat()


def window(start_hours: float = -1, end_hours: float = 48) -> dict:
    now = datetime.now(timezone.utc)
    return {"starts_at": iso(now + timedelta(hours=start_hours)), "expires_at": iso(now + timedelta(hours=end_hours))}


def campaign_body(title: str = "Diwali Special", **overrides) -> dict:
    return {
        "title": title,
        "description": "Celebrate Diwali with exclusive dining offers.",
        "campaign_type": "FESTIVAL",
        "discount_type": "PERCENTAGE",
        "discount_value": "20",
        **window(),
        **overrides,
    }


@pytest.fixture
def world(db):
    admin = make_user(db, UserRole.ADMIN)
    manager = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, manager)
    floor = make_floor(db, restaurant)
    tables = [make_table(db, floor, f"T{i}", capacity=4, fee=Decimal("250.00"), row=0, col=i) for i in range(1, 5)]
    other_manager = make_user(db, UserRole.MANAGER)
    other_restaurant = make_restaurant(db, other_manager)
    other_floor = make_floor(db, other_restaurant)
    other_table = make_table(db, other_floor, "O1", capacity=4)
    customer = make_user(db, UserRole.CUSTOMER)
    fund_wallet(db, customer, Decimal("5000.00"))
    return {
        "admin": admin,
        "manager": manager,
        "restaurant": restaurant,
        "tables": tables,
        "other_manager": other_manager,
        "other_restaurant": other_restaurant,
        "other_table": other_table,
        "customer": customer,
    }


def create(client, user, api=ADMIN_API, **body):
    return client.post(api, json=campaign_body(**body), headers=auth_headers(user))


def book(client, world, table=None, customer=None, **extra):
    payload = booking_payload(world["restaurant"], table or world["tables"][0], **extra)
    return client.post("/api/customer/reservations", json=payload, headers=auth_headers(customer or world["customer"]))


def wallet_balance(db, user) -> Decimal:
    db.expire_all()
    return Decimal(db.query(WalletAccount.balance).filter(WalletAccount.user_id == user.id).scalar())


# --- pure rules ------------------------------------------------------------------------------


def _campaign(**fields) -> PromotionalCampaign:
    now = datetime.now(timezone.utc)
    defaults = {
        "title": "x",
        "is_active": True,
        "starts_at": now - timedelta(hours=1),
        "expires_at": now + timedelta(hours=1),
        "discount_type": "PERCENTAGE",
        "discount_value": Decimal("20"),
        "max_discount": None,
    }
    return PromotionalCampaign(**{**defaults, **fields})


def test_status_uses_a_half_open_window_on_the_server_clock():
    now = datetime(2026, 10, 15, 0, 0, tzinfo=timezone.utc)
    campaign = _campaign(starts_at=now, expires_at=now + timedelta(days=10))
    assert campaign_status(campaign, now - timedelta(seconds=1)) == CampaignStatus.SCHEDULED
    assert campaign_status(campaign, now) == CampaignStatus.ACTIVE
    assert campaign_status(campaign, now + timedelta(days=10) - timedelta(microseconds=1)) == CampaignStatus.ACTIVE
    assert campaign_status(campaign, now + timedelta(days=10)) == CampaignStatus.EXPIRED
    campaign.is_active = False
    assert campaign_status(campaign, now) == CampaignStatus.INACTIVE


def test_naive_database_values_are_treated_as_utc():
    now = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
    campaign = _campaign(starts_at=datetime(2026, 10, 15, 11, 0), expires_at=datetime(2026, 10, 15, 13, 0))
    assert campaign_status(campaign, now) == CampaignStatus.ACTIVE


def test_discount_maths_caps_and_never_exceeds_the_amount():
    assert campaign_discount(_campaign(), Decimal("250.00")) == Decimal("50.00")
    assert campaign_discount(_campaign(max_discount=Decimal("30")), Decimal("250.00")) == Decimal("30.00")
    assert campaign_discount(_campaign(discount_value=Decimal("33.33")), Decimal("100.01")) == Decimal("33.33")
    fixed = _campaign(discount_type="FIXED", discount_value=Decimal("400"))
    assert campaign_discount(fixed, Decimal("250.00")) == Decimal("250.00")
    assert campaign_discount(_campaign(discount_type=None, discount_value=None), Decimal("250")) == Decimal("0.00")
    assert campaign_discount(_campaign(), Decimal("0")) == Decimal("0.00")


# --- management & validation -----------------------------------------------------------------


def test_admin_creates_a_global_campaign_and_times_are_normalised_to_utc(client, world):
    ist = timezone(timedelta(hours=5, minutes=30))
    start = datetime.now(ist).replace(microsecond=0) - timedelta(hours=1)
    end = start + timedelta(days=10)
    response = create(client, world["admin"], starts_at=iso(start), expires_at=iso(end), coupon_code="diwali20")
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["is_global"] is True and data["restaurant_id"] is None
    assert data["status"] == "ACTIVE"
    assert data["coupon_code"] == "DIWALI20"
    assert datetime.fromisoformat(data["starts_at"]) == start
    assert datetime.fromisoformat(data["starts_at"]).utcoffset() == timedelta(0)
    assert data["redemptions"] == 0


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"starts_at": "2026-10-25T00:00:00+00:00", "expires_at": "2026-10-15T00:00:00+00:00"}, "end after"),
        ({"starts_at": "2026-10-15T00:00:00", "expires_at": "2026-10-25T23:59:00"}, "timezone"),
        ({"discount_value": "120"}, "100%"),
        ({"discount_value": "0"}, "greater than 0"),
        ({"discount_value": "-5"}, "greater than 0"),
        ({"discount_type": None}, "discount type"),
        ({"discount_type": "FIXED", "max_discount": "50"}, "maximum discount"),
        ({"coupon_code": "no spaces!"}, "pattern"),
        ({"minimum_booking_amount": "-1"}, "greater than or equal"),
        ({"campaign_type": "BIRTHDAY"}, "FESTIVAL"),
    ],
)
def test_invalid_campaigns_are_rejected(client, world, overrides, fragment):
    response = create(client, world["admin"], **overrides)
    assert response.status_code == 422
    assert fragment.lower() in response.text.lower()


def test_promotional_campaign_without_discount_is_allowed(client, world):
    response = create(client, world["admin"], discount_type=None, discount_value=None, title="Weekend Specials")
    assert response.status_code == 201, response.text
    assert response.json()["discount_type"] is None


def test_duplicate_coupon_code_and_overlapping_title_conflict(client, world):
    assert create(client, world["admin"], coupon_code="FEST").status_code == 201
    clash = create(client, world["admin"], title="Another", coupon_code="fest")
    assert clash.status_code == 409 and "code" in clash.json()["detail"]
    overlap = create(client, world["admin"], title="diwali special")
    assert overlap.status_code == 409 and "title" in overlap.json()["detail"]
    later = create(client, world["admin"], **window(100, 200))
    assert later.status_code == 201, "same title in a later, non-overlapping window is a new edition"
    # The same title for a different audience is not a duplicate.
    assert create(client, world["manager"], api=MANAGER_API).status_code == 201


def test_update_schedules_deactivates_and_revalidates_the_merged_record(client, world):
    created = create(client, world["admin"]).json()
    path = f"{ADMIN_API}/{created['id']}"
    headers = auth_headers(world["admin"])
    future = window(24, 72)
    scheduled = client.patch(path, json=future, headers=headers)
    assert scheduled.status_code == 200 and scheduled.json()["status"] == "SCHEDULED"
    bad = client.patch(path, json={"expires_at": future["starts_at"]}, headers=headers)
    assert bad.status_code == 422 and "end after" in bad.json()["detail"]
    off = client.patch(path, json={"is_active": False}, headers=headers)
    assert off.status_code == 200 and off.json()["status"] == "INACTIVE"
    assert client.patch(path, json={"title": None}, headers=headers).status_code == 422
    assert client.patch(path, json={"unknown": 1}, headers=headers).status_code == 422


def test_status_filter_lists_expired_campaigns_for_management(client, world, db):
    create(client, world["admin"], title="Live")
    expired = create(client, world["admin"], title="Old").json()
    db.query(PromotionalCampaign).filter(PromotionalCampaign.id == uuid.UUID(expired["id"])).update(
        {
            "starts_at": datetime.now(timezone.utc) - timedelta(days=5),
            "expires_at": datetime.now(timezone.utc) - timedelta(days=1),
        }
    )
    db.commit()
    rows = client.get(ADMIN_API, params={"status": "EXPIRED"}, headers=auth_headers(world["admin"])).json()
    assert [row["title"] for row in rows["items"]] == ["Old"]
    assert rows["items"][0]["status"] == "EXPIRED"


# --- permissions -----------------------------------------------------------------------------


def test_customers_and_anonymous_users_cannot_manage_campaigns(client, world):
    customer = auth_headers(world["customer"])
    assert client.get(ADMIN_API).status_code == 401
    assert client.get(ADMIN_API, headers=customer).status_code == 403
    assert client.post(ADMIN_API, json=campaign_body(), headers=customer).status_code == 403
    assert client.get(MANAGER_API, headers=customer).status_code == 401
    assert client.post(MANAGER_API, json=campaign_body(), headers=customer).status_code == 401
    # Managers are not platform admins.
    assert client.get(ADMIN_API, headers=auth_headers(world["manager"])).status_code == 403


def test_managers_are_scoped_to_their_own_restaurant(client, world):
    own = create(client, world["manager"], api=MANAGER_API)
    assert own.status_code == 201, own.text
    assert own.json()["restaurant_id"] == str(world["restaurant"].id)
    forbidden = create(
        client, world["manager"], api=MANAGER_API, title="Steal", restaurant_id=str(world["other_restaurant"].id)
    )
    assert forbidden.status_code == 403
    global_campaign = create(client, world["admin"], title="Platform").json()
    theirs = create(client, world["other_manager"], api=MANAGER_API, title="Theirs").json()
    headers = auth_headers(world["manager"])
    listed = client.get(MANAGER_API, headers=headers).json()
    assert [row["id"] for row in listed["items"]] == [own.json()["id"]]
    for campaign in (global_campaign, theirs):
        assert client.get(f"{MANAGER_API}/{campaign['id']}", headers=headers).status_code == 404
        assert (
            client.patch(f"{MANAGER_API}/{campaign['id']}", json={"title": "x" * 5}, headers=headers).status_code == 404
        )
        assert client.delete(f"{MANAGER_API}/{campaign['id']}", headers=headers).status_code == 404
    moved = client.patch(
        f"{MANAGER_API}/{own.json()['id']}", json={"restaurant_id": str(world["other_restaurant"].id)}, headers=headers
    )
    assert moved.status_code == 403
    # Admins can manage any restaurant's campaign.
    assert client.get(f"{ADMIN_API}/{theirs['id']}", headers=auth_headers(world["admin"])).status_code == 200


def test_banner_upload_reports_unconfigured_storage(client, world):
    created = create(client, world["admin"]).json()
    buffer = io.BytesIO()
    Image.new("RGB", (8, 4), (100, 27, 43)).save(buffer, format="PNG")
    png = buffer.getvalue()
    response = client.post(
        f"{ADMIN_API}/{created['id']}/banner",
        files={"image": ("b.png", png, "image/png")},
        headers=auth_headers(world["admin"]),
    )
    assert response.status_code == 503
    wrong_type = client.post(
        f"{ADMIN_API}/{created['id']}/banner",
        files={"image": ("b.gif", b"GIF89a", "image/gif")},
        headers=auth_headers(world["admin"]),
    )
    assert wrong_type.status_code == 400


# --- customer visibility ---------------------------------------------------------------------


def test_public_listing_separates_active_and_upcoming_and_hides_expired(client, world, db):
    create(client, world["admin"], title="Live global", **window(-2, 10))
    create(client, world["admin"], title="Ending soon", **window(-2, 1))
    create(client, world["admin"], title="Next week", **window(24 * 7, 24 * 9))
    old = create(client, world["admin"], title="Gone").json()
    create(client, world["admin"], title="Switched off", is_active=False)
    db.query(PromotionalCampaign).filter(PromotionalCampaign.id == uuid.UUID(old["id"])).update(
        {"starts_at": datetime.now(timezone.utc) - timedelta(days=3), "expires_at": datetime.now(timezone.utc)}
    )
    db.commit()

    current = client.get(PUBLIC_API).json()
    assert [row["title"] for row in current["items"]] == ["Ending soon", "Live global", "Next week"]
    assert [row["status"] for row in current["items"]] == ["ACTIVE", "ACTIVE", "SCHEDULED"]
    assert current["total"] == 3
    server_time = datetime.fromisoformat(current["server_time"])
    assert abs(server_time - datetime.now(timezone.utc)) < timedelta(seconds=30)
    active = client.get(PUBLIC_API, params={"status": "ACTIVE"}).json()
    assert {row["title"] for row in active["items"]} == {"Ending soon", "Live global"}
    upcoming = client.get(PUBLIC_API, params={"status": "UPCOMING"}).json()
    assert [row["title"] for row in upcoming["items"]] == ["Next week"]
    paged = client.get(PUBLIC_API, params={"page": 2, "page_size": 2}).json()
    assert [row["title"] for row in paged["items"]] == ["Next week"] and paged["total"] == 3
    # Management-only fields never leak to customers.
    assert "redemptions" not in current["items"][0] and "is_active" not in current["items"][0]
    # Expired and inactive campaigns are not available through the detail endpoint either.
    switched_off = next(
        row
        for row in client.get(ADMIN_API, headers=auth_headers(world["admin"])).json()["items"]
        if row["title"] == "Switched off"
    )
    assert client.get(f"{PUBLIC_API}/{switched_off['id']}").status_code == 404
    detail = client.get(f"{PUBLIC_API}/{old['id']}").json()
    assert detail["campaign"]["status"] == "EXPIRED"


def test_restaurant_specific_and_global_visibility(client, world, db):
    create(client, world["admin"], title="Global")
    create(client, world["manager"], api=MANAGER_API, title="Ours")
    create(client, world["other_manager"], api=MANAGER_API, title="Theirs")
    ours = client.get(PUBLIC_API, params={"restaurant_id": str(world["restaurant"].id)}).json()
    assert {row["title"] for row in ours["items"]} == {"Global", "Ours"}
    ours_row = next(row for row in ours["items"] if row["title"] == "Ours")
    assert ours_row["restaurant_name"] == world["restaurant"].name and ours_row["is_global"] is False
    everything = client.get(PUBLIC_API).json()
    assert {row["title"] for row in everything["items"]} == {"Global", "Ours", "Theirs"}
    world["other_restaurant"].status = RestaurantStatus.SUSPENDED
    db.commit()
    hidden = client.get(PUBLIC_API).json()
    assert {row["title"] for row in hidden["items"]} == {"Global", "Ours"}


# --- booking integration ---------------------------------------------------------------------


def test_wallet_booking_applies_the_campaign_discount_on_the_server(client, world, db):
    create(client, world["admin"], coupon_code="DIWALI20")
    before = wallet_balance(db, world["customer"])
    # A tampered client field must not influence the discount.
    response = book(client, world, campaign_code="diwali20", expected_fee_amount="250.00", campaign_discount_amount=999)
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["fee_before_discount"] == 250.0
    assert data["campaign_discount_amount"] == 50.0
    assert data["fee_amount"] == 200.0
    assert data["campaign_code"] == "DIWALI20" and data["campaign_title"] == "Diwali Special"
    assert before - wallet_balance(db, world["customer"]) == Decimal("200.00")


def test_booking_without_a_campaign_is_unchanged(client, world, db):
    create(client, world["admin"], coupon_code="DIWALI20")
    response = book(client, world)
    assert response.status_code == 201
    data = response.json()
    assert data["fee_amount"] == 250.0 and data["campaign_discount_amount"] == 0.0
    assert data["fee_before_discount"] == 250.0 and data["campaign_id"] is None


def test_codeless_campaign_applies_by_id_and_coupon_campaign_needs_its_code(client, world):
    open_offer = create(client, world["admin"], title="Weekend", discount_type="FIXED", discount_value="40").json()
    coded = create(client, world["admin"], title="Coded", coupon_code="SECRET").json()
    applied = book(client, world, campaign_id=open_offer["id"])
    assert applied.status_code == 201 and applied.json()["fee_amount"] == 210.0
    needs_code = book(client, world, table=world["tables"][1], campaign_id=coded["id"])
    assert needs_code.status_code == 422 and "code" in needs_code.json()["detail"]


@pytest.mark.parametrize(
    ("setup", "detail"),
    [
        ({"is_active": False}, "no longer available"),
        ({**window(5, 50)}, "not started"),
        ({"discount_type": None, "discount_value": None}, "does not include"),
        ({"minimum_booking_amount": "300"}, "at least"),
    ],
)
def test_ineligible_campaigns_are_rejected_without_booking(client, world, db, setup, detail):
    create(client, world["admin"], coupon_code="NOPE", **setup)
    before = wallet_balance(db, world["customer"])
    response = book(client, world, campaign_code="NOPE")
    assert response.status_code == 422 and detail in response.json()["detail"]
    assert db.query(Reservation).count() == 0
    assert wallet_balance(db, world["customer"]) == before


def test_expired_coupon_is_rejected(client, world, db):
    created = create(client, world["admin"], coupon_code="OLD").json()
    db.query(PromotionalCampaign).filter(PromotionalCampaign.id == uuid.UUID(created["id"])).update(
        {
            "starts_at": datetime.now(timezone.utc) - timedelta(days=2),
            "expires_at": datetime.now(timezone.utc) - timedelta(seconds=1),
        }
    )
    db.commit()
    response = book(client, world, campaign_code="OLD")
    assert response.status_code == 422 and response.json()["detail"] == "This offer has expired."
    assert book(client, world, campaign_code="MISSING").status_code == 422


def test_restaurant_campaign_cannot_be_used_elsewhere(client, world):
    create(client, world["other_manager"], api=MANAGER_API, coupon_code="THEIRS")
    response = book(client, world, campaign_code="THEIRS")
    assert response.status_code == 422 and "this restaurant" in response.json()["detail"]


def test_limits_count_held_bookings_and_release_on_cancellation(client, world):
    create(client, world["admin"], coupon_code="ONCE", per_customer_limit=1)
    first = book(client, world, campaign_code="ONCE")
    assert first.status_code == 201
    again = book(client, world, table=world["tables"][1], campaign_code="ONCE")
    assert again.status_code == 422 and "maximum" in again.json()["detail"]
    cancelled = client.post(
        f"/api/customer/reservations/{first.json()['id']}/cancel", headers=auth_headers(world["customer"])
    )
    assert cancelled.status_code == 200
    assert book(client, world, table=world["tables"][1], campaign_code="ONCE").status_code == 201


def test_cancellation_refunds_the_discounted_amount_paid(client, world, db):
    create(client, world["admin"], coupon_code="HALF", discount_value="50")
    before = wallet_balance(db, world["customer"])
    booking = book(client, world, campaign_code="HALF").json()
    assert before - wallet_balance(db, world["customer"]) == Decimal("125.00")
    client.post(f"/api/customer/reservations/{booking['id']}/cancel", headers=auth_headers(world["customer"]))
    assert wallet_balance(db, world["customer"]) == before


def test_razorpay_checkout_charges_the_discounted_fee(client, world, fake_razorpay):
    create(client, world["admin"], coupon_code="RZP", discount_type="FIXED", discount_value="100")
    response = book(client, world, method="RAZORPAY", campaign_code="RZP")
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["status"] == ReservationStatus.PENDING_PAYMENT
    assert data["fee_amount"] == 150.0
    assert data["payment_checkout"]["amount"] == 15000


def test_fully_covered_fee_requires_wallet_not_razorpay(client, world, db, fake_razorpay):
    create(client, world["admin"], coupon_code="FREE", discount_value="100")
    online = book(client, world, method="RAZORPAY", campaign_code="FREE")
    assert online.status_code == 422 and "wallet" in online.json()["detail"]
    assert db.query(Reservation).count() == 0
    wallet = book(client, world, campaign_code="FREE")
    assert wallet.status_code == 201
    assert wallet.json()["fee_amount"] == 0.0 and wallet.json()["status"] == "CONFIRMED"


def test_used_campaign_cannot_be_deleted_but_can_be_deactivated(client, world):
    created = create(client, world["admin"], coupon_code="KEEP").json()
    assert book(client, world, campaign_code="KEEP").status_code == 201
    headers = auth_headers(world["admin"])
    assert client.delete(f"{ADMIN_API}/{created['id']}", headers=headers).status_code == 409
    listed = client.get(ADMIN_API, headers=headers).json()["items"][0]
    assert listed["redemptions"] == 1
    assert client.patch(f"{ADMIN_API}/{created['id']}", json={"is_active": False}, headers=headers).status_code == 200
    unused = create(client, world["admin"], title="Unused").json()
    assert client.delete(f"{ADMIN_API}/{unused['id']}", headers=headers).status_code == 204


def test_quote_prices_on_the_server_and_reports_reasons(client, world):
    create(client, world["admin"], coupon_code="QUOTE", max_discount="30")
    headers = auth_headers(world["customer"])
    body = {
        "restaurant_id": str(world["restaurant"].id),
        "table_ids": [str(world["tables"][0].id), str(world["tables"][1].id)],
        "duration_minutes": 90,
        "campaign_code": "quote",
    }
    quote = client.post(f"{PUBLIC_API}/quote", json=body, headers=headers).json()
    assert quote["valid"] is True
    assert quote["fee_before_discount"] == 500.0
    assert quote["discount_amount"] == 30.0 and quote["fee_after_discount"] == 470.0
    invalid = client.post(f"{PUBLIC_API}/quote", json={**body, "campaign_code": "NOPE"}, headers=headers).json()
    assert invalid["valid"] is False and invalid["reason"] and invalid["discount_amount"] == 0
    foreign = {**body, "table_ids": [str(world["other_table"].id)]}
    assert client.post(f"{PUBLIC_API}/quote", json=foreign, headers=headers).status_code == 404
    assert client.post(f"{PUBLIC_API}/quote", json=body).status_code == 401


def test_concurrent_bookings_cannot_exceed_the_redemption_limit(world, db):
    """Four customers race for the last redemption on different tables: exactly one gets it."""
    racers = []
    for _ in range(4):
        customer = make_user(db, UserRole.CUSTOMER)
        fund_wallet(db, customer, Decimal("1000.00"))
        racers.append(customer)
    admin_client = TestClient(app, raise_server_exceptions=False)
    assert create(admin_client, world["admin"], coupon_code="LAST", max_redemptions=1).status_code == 201
    barrier = threading.Barrier(len(racers))

    def attempt(index: int) -> int:
        client = TestClient(app, raise_server_exceptions=False)
        payload = booking_payload(world["restaurant"], world["tables"][index], campaign_code="LAST")
        headers = auth_headers(racers[index])
        barrier.wait()
        return client.post("/api/customer/reservations", json=payload, headers=headers).status_code

    with ThreadPoolExecutor(max_workers=len(racers)) as pool:
        statuses = Counter(pool.map(attempt, range(len(racers))))

    assert statuses == Counter({201: 1, 422: len(racers) - 1}), statuses
    with SessionLocal() as session:
        assert session.query(Reservation).filter(Reservation.campaign_id.is_not(None)).count() == 1
