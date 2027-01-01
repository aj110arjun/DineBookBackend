"""Private restaurant documents: who may download them, and where their keys must never appear."""

from __future__ import annotations

import json

import pytest

from app.core import s3
from app.models.restaurant_document import RestaurantDocument, RestaurantDocumentType
from app.models.user import UserRole
from tests.factories import auth_headers, make_restaurant, make_user
from tests.test_storage import PDF, FakeS3

BRANDING_URL = "https://cdn.example.test/public/restaurants/r/branding/0123456789abcdef0123456789abcdef.png"


@pytest.fixture
def fake_s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(s3.settings, "debug", False)
    monkeypatch.setattr(s3.settings, "aws_s3_bucket_name", "dinebook-media-storage")
    monkeypatch.setattr(s3.settings, "aws_region", "ap-southeast-2")
    monkeypatch.setattr(s3.settings, "aws_cloudfront_domain", "cdn.example.test")
    monkeypatch.setattr(s3.settings, "aws_private_url_expiry_seconds", 300)
    monkeypatch.setattr(s3, "_client", lambda: fake)
    return fake


@pytest.fixture
def world(db, fake_s3):
    owner = make_user(db, UserRole.MANAGER)
    restaurant = make_restaurant(db, owner)
    other_manager = make_user(db, UserRole.MANAGER)
    make_restaurant(db, other_manager)
    key = f"private/restaurants/{restaurant.id}/documents/0123456789abcdef0123456789abcdef.pdf"
    fake_s3.objects[key] = PDF
    document = RestaurantDocument(
        restaurant_id=restaurant.id,
        document_type=RestaurantDocumentType.FSSAI_LICENSE,
        file_name="fssai.pdf",
        file_path=key,
    )
    branding = RestaurantDocument(
        restaurant_id=restaurant.id,
        document_type=RestaurantDocumentType.BRANDING_IMAGE,
        file_name="front.png",
        file_path=BRANDING_URL,
    )
    db.add_all([document, branding])
    db.commit()
    return {
        "owner": owner,
        "restaurant": restaurant,
        "other_manager": other_manager,
        "admin": make_user(db, UserRole.ADMIN),
        "customer": make_user(db, UserRole.CUSTOMER),
        "document": document,
        "branding": branding,
        "key": key,
    }


def admin_url(world, suffix="download-url", document=None):
    document = document or world["document"]
    return f"/api/admin/managers/requests/{world['owner'].id}/documents/{document.id}/{suffix}"


def manager_url(document):
    return f"/api/manager/profile/documents/{document.id}/download-url"


def test_admin_gets_short_lived_download_url(client, world, fake_s3):
    response = client.get(admin_url(world), headers=auth_headers(world["admin"]))

    assert response.status_code == 200
    assert response.json() == {"url": f"https://signed.test/{world['key']}?X-Amz-Signature=secret", "expires_in": 300}
    assert response.headers["cache-control"] == "no-store"
    assert fake_s3.presigned[0][2] == 300


def test_owning_manager_gets_download_url(client, world):
    response = client.get(manager_url(world["document"]), headers=auth_headers(world["owner"]))
    assert response.status_code == 200 and response.json()["expires_in"] == 300


def test_other_manager_cannot_download_another_restaurants_document(client, world, fake_s3):
    response = client.get(manager_url(world["document"]), headers=auth_headers(world["other_manager"]))
    assert response.status_code == 404
    assert fake_s3.presigned == []


@pytest.mark.parametrize("role", ["customer", "other_manager", "owner"])
def test_non_admins_cannot_use_admin_document_endpoints(client, world, role, fake_s3):
    for suffix in ("download-url", "preview"):
        response = client.get(admin_url(world, suffix), headers=auth_headers(world[role]))
        assert response.status_code in {401, 403}
    assert fake_s3.presigned == []


def test_anonymous_requests_are_rejected(client, world):
    assert client.get(admin_url(world)).status_code == 401
    assert client.get(manager_url(world["document"])).status_code == 401


def test_admin_cannot_reach_a_document_through_the_wrong_manager(client, world):
    response = client.get(
        f"/api/admin/managers/requests/{world['other_manager'].id}/documents/{world['document'].id}/download-url",
        headers=auth_headers(world["admin"]),
    )
    assert response.status_code == 404


def test_branding_images_are_not_served_by_the_private_endpoint(client, world):
    response = client.get(admin_url(world, document=world["branding"]), headers=auth_headers(world["admin"]))
    assert response.status_code == 404


def test_missing_object_is_reported_as_not_found(client, world, fake_s3):
    fake_s3.objects.clear()
    response = client.get(admin_url(world), headers=auth_headers(world["admin"]))
    assert response.status_code == 404 and fake_s3.presigned == []


def test_legacy_url_rows_are_never_presigned(client, db, world, fake_s3):
    world["document"].file_path = "https://dinebook-media-storage.s3.ap-southeast-2.amazonaws.com/dinebook/x.pdf"
    db.commit()
    response = client.get(admin_url(world), headers=auth_headers(world["admin"]))
    assert response.status_code == 404 and fake_s3.presigned == []


def test_admin_preview_streams_private_document(client, world):
    response = client.get(admin_url(world, "preview"), headers=auth_headers(world["admin"]))
    assert response.status_code == 200
    assert response.content == PDF
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"


def test_admin_listings_hide_private_keys_but_keep_branding_urls(client, world):
    headers = auth_headers(world["admin"])
    for path in (
        f"/api/admin/managers/requests/{world['owner'].id}",
        f"/api/admin/restaurants/{world['restaurant'].id}?include_menu=false",
    ):
        body = client.get(path, headers=headers).json()
        by_id = {document["id"]: document for document in body["documents"]}
        assert by_id[str(world["document"].id)]["file_path"] is None
        assert by_id[str(world["document"].id)]["is_private"] is True
        assert by_id[str(world["branding"].id)]["file_path"] == BRANDING_URL
        assert world["key"] not in json.dumps(body)


def test_public_and_manager_responses_never_contain_private_keys(client, world):
    restaurant_id = world["restaurant"].id
    for path, headers in (
        (f"/api/customer/restaurants/{restaurant_id}", {}),
        ("/api/customer/restaurants", {}),
        (f"/api/customer/restaurants/{restaurant_id}", auth_headers(world["customer"])),
        ("/api/manager/profile", auth_headers(world["owner"])),
    ):
        response = client.get(path, headers=headers)
        assert response.status_code == 200, path
        assert "private/" not in response.text, path


def test_admin_preview_handles_non_latin_filenames(client, db, world):
    world["document"].file_name = "FSSAI लाइसेंस.pdf"
    db.commit()
    response = client.get(admin_url(world, "preview"), headers=auth_headers(world["admin"]))
    assert response.status_code == 200 and response.content == PDF
    assert "filename*=UTF-8''FSSAI%20" in response.headers["content-disposition"]


def test_storage_permission_errors_surface_as_unavailable_not_missing(client, world, fake_s3, monkeypatch):
    from botocore.exceptions import ClientError

    def denied(Bucket, Key):  # noqa: N803 - boto3 signature
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")

    monkeypatch.setattr(fake_s3, "head_object", denied)
    response = client.get(admin_url(world), headers=auth_headers(world["admin"]))
    assert response.status_code == 503 and fake_s3.presigned == []
