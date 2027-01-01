"""Media storage: public/private prefixes, key + content validation, URLs and deletes (no network)."""

import io
from urllib.parse import parse_qs, urlparse

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from pydantic import ValidationError

from app.core import cloudinary, s3, storage
from app.core.config import Settings

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
PDF = b"%PDF-1.7\n...\n%%EOF"
GIF = b"GIF89a" + b"\x00" * 16
KEY_HEX = "0123456789abcdef0123456789abcdef"


class FakeS3:
    def __init__(self):
        self.uploads, self.deletes, self.presigned, self.objects = [], [], [], {}

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs):  # noqa: N803 - boto3 signature
        data = fileobj.read()
        self.uploads.append((data, bucket, key, ExtraArgs))
        self.objects[key] = data

    def delete_object(self, Bucket, Key):  # noqa: N803 - boto3 signature
        self.deletes.append((Bucket, Key))

    def head_object(self, Bucket, Key):  # noqa: N803 - boto3 signature
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {}

    def get_object(self, Bucket, Key):  # noqa: N803 - boto3 signature
        return {"Body": io.BytesIO(self.objects[Key])}

    def generate_presigned_url(self, operation, Params, ExpiresIn):  # noqa: N803 - boto3 signature
        self.presigned.append((operation, Params, ExpiresIn))
        return f"https://signed.test/{Params['Key']}?X-Amz-Signature=secret"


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


# --- public uploads -------------------------------------------------------------------------


def test_public_upload_uses_public_prefix_and_cloudfront_url(fake_s3):
    result = storage.upload_public_file(io.BytesIO(PNG), folder="restaurants/r1/menu/f1")

    data, bucket, key, extra = fake_s3.uploads[0]
    assert (data, bucket) == (PNG, "dinebook-media-storage")
    assert key.startswith("public/restaurants/r1/menu/f1/") and key.endswith(".png")
    assert extra["ContentType"] == "image/png" and extra["ServerSideEncryption"] == "AES256"
    assert result == {"public_id": key, "secure_url": f"https://cdn.example.test/{key}"}


def test_public_upload_generates_unique_keys(fake_s3):
    first = storage.upload_public_file(PNG, folder="avatars/u1")["public_id"]
    second = storage.upload_public_file(PNG, folder="avatars/u1")["public_id"]
    assert first != second


def test_public_url_falls_back_to_s3_host_without_cloudfront(fake_s3, monkeypatch):
    monkeypatch.setattr(s3.settings, "aws_cloudfront_domain", None)
    key = f"public/avatars/u1/{KEY_HEX}.png"
    assert storage.generate_public_url(key) == f"https://dinebook-media-storage.s3.ap-southeast-2.amazonaws.com/{key}"


def test_public_upload_rejects_documents(fake_s3):
    with pytest.raises(storage.InvalidStorageRequest):
        storage.upload_public_file(PDF, folder="avatars/u1")
    assert fake_s3.uploads == []


# --- private uploads ------------------------------------------------------------------------


def test_private_upload_uses_private_prefix_and_returns_no_url(fake_s3):
    result = storage.upload_private_file(PDF, folder="restaurants/r1/documents")

    _, _, key, extra = fake_s3.uploads[0]
    assert key.startswith("private/restaurants/r1/documents/") and key.endswith(".pdf")
    assert extra["ContentType"] == "application/pdf" and extra["CacheControl"] == "private, no-store"
    assert result == {"public_id": key}


def test_private_key_never_gets_a_public_url(fake_s3):
    key = storage.upload_private_file(PDF, folder="restaurants/r1/documents")["public_id"]
    with pytest.raises(storage.InvalidStorageRequest):
        storage.generate_public_url(key)


# --- validation -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "folder",
    ["public/restaurants/r1", "private/x", "../private/x", "a/../b", "a//b", "a\\b", "", "a b", "a/.x"],
)
def test_upload_rejects_malicious_or_prefixed_folders(fake_s3, folder):
    with pytest.raises(storage.InvalidStorageRequest):
        storage.upload_public_file(PNG, folder=folder)
    with pytest.raises(storage.InvalidStorageRequest):
        storage.upload_private_file(PDF, folder=folder)
    assert fake_s3.uploads == []


@pytest.mark.parametrize("data", [GIF, b"", b"<html>not an image</html>"])
def test_upload_rejects_unrecognised_content_regardless_of_name(fake_s3, data):
    with pytest.raises(storage.InvalidStorageRequest):
        storage.upload_public_file(data, folder="avatars/u1")
    with pytest.raises(storage.InvalidStorageRequest):
        storage.upload_private_file(data, folder="restaurants/r1/documents")


def test_upload_rejects_files_over_the_storage_ceiling(fake_s3):
    oversized = PNG + b"\x00" * storage.MAX_STORED_FILE_BYTES
    with pytest.raises(storage.InvalidStorageRequest, match="too large"):
        storage.upload_public_file(oversized, folder="avatars/u1")


# --- private downloads ----------------------------------------------------------------------


def test_private_download_url_is_short_lived_attachment(fake_s3):
    key = storage.upload_private_file(PDF, folder="restaurants/r1/documents")["public_id"]

    result = storage.generate_private_download_url(key, filename='../../FSSAI "licence".pdf')

    operation, params, expires = fake_s3.presigned[0]
    assert operation == "get_object" and expires == 300
    assert params["Key"] == key and params["ResponseContentType"] == "application/pdf"
    assert params["ResponseContentDisposition"] == 'attachment; filename="FSSAI _licence_.pdf"'
    assert result == {"url": f"https://signed.test/{key}?X-Amz-Signature=secret", "expires_in": 300}


@pytest.mark.parametrize(
    "key",
    [
        f"public/avatars/u1/{KEY_HEX}.png",
        "dinebook/restaurants/r1/documents/abc.pdf",
        f"private/../public/{KEY_HEX}.pdf",
        "https://dinebook-media-storage.s3.ap-southeast-2.amazonaws.com/private/x.pdf",
        "",
    ],
)
def test_private_download_rejects_non_private_keys(fake_s3, key):
    with pytest.raises(storage.InvalidStorageRequest):
        storage.generate_private_download_url(key)
    with pytest.raises(storage.InvalidStorageRequest):
        storage.read_private_file(key)
    assert fake_s3.presigned == []


def test_read_private_file_returns_bytes_and_type(fake_s3):
    key = storage.upload_private_file(PDF, folder="restaurants/r1/documents")["public_id"]
    assert storage.read_private_file(key) == (PDF, "application/pdf")


def test_real_presigned_url_expires_after_configured_seconds(monkeypatch):
    # Real botocore signing with dummy credentials (no network): the signature covers the expiry,
    # so a link stops working after 5 minutes and editing X-Amz-Expires invalidates it.
    client = boto3.client(
        "s3",
        region_name="ap-southeast-2",
        aws_access_key_id="AKIAEXAMPLE",
        aws_secret_access_key="example-secret",  # noqa: S106 - dummy test credential  # nosec B106
        endpoint_url="https://s3.ap-southeast-2.amazonaws.com",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )
    monkeypatch.setattr(s3, "_client", lambda: client)
    monkeypatch.setattr(s3.settings, "debug", False)
    monkeypatch.setattr(s3.settings, "aws_s3_bucket_name", "dinebook-media-storage")
    monkeypatch.setattr(s3.settings, "aws_private_url_expiry_seconds", 300)

    url = storage.generate_private_download_url(f"private/restaurants/r1/documents/{KEY_HEX}.pdf")["url"]

    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert parsed.hostname == "dinebook-media-storage.s3.ap-southeast-2.amazonaws.com"
    assert query["X-Amz-Expires"] == ["300"] and "X-Amz-Signature" in query


# --- existence and deletion -----------------------------------------------------------------


def test_file_exists_reports_presence(fake_s3):
    key = storage.upload_private_file(PDF, folder="restaurants/r1/documents")["public_id"]
    assert storage.file_exists(key)
    assert not storage.file_exists(f"private/restaurants/r1/documents/{KEY_HEX}.pdf")
    with pytest.raises(storage.InvalidStorageRequest):
        storage.file_exists("../../etc/passwd")


def test_delete_removes_object_by_key_including_legacy_keys(fake_s3):
    key = f"public/restaurants/r1/menu/f1/{KEY_HEX}.png"
    assert storage.delete_file(key) == {"result": "ok"}
    assert storage.delete_file("dinebook/menu/1/abc.png", resource_type="image") == {"result": "ok"}
    assert fake_s3.deletes == [("dinebook-media-storage", key), ("dinebook-media-storage", "dinebook/menu/1/abc.png")]


@pytest.mark.parametrize("key", ["../x.png", "public/../private/x.pdf", "/abs.png", "a b.png"])
def test_delete_rejects_malicious_keys(fake_s3, key):
    with pytest.raises(storage.InvalidStorageRequest):
        storage.delete_file(key)
    assert fake_s3.deletes == []


# --- backend selection and configuration ----------------------------------------------------


def test_debug_true_routes_to_cloudinary(fake_s3, monkeypatch):
    calls = []
    monkeypatch.setattr(storage.settings, "debug", True)
    monkeypatch.setattr(
        cloudinary.cloudinary.uploader,
        "upload",
        lambda file, **options: calls.append(options) or {"secure_url": "https://c/p"},
    )
    monkeypatch.setattr(cloudinary.cloudinary.uploader, "destroy", lambda pid, **options: {"result": "ok"})

    public = storage.upload_public_file(PNG, folder="avatars/u1")
    private = storage.upload_private_file(PDF, folder="restaurants/r1/documents")

    assert public["secure_url"] == "https://c/p" and "secure_url" not in private
    assert calls[0]["resource_type"] == "image" and not calls[0]["public_id"].endswith(".png")
    assert calls[1] == {
        "public_id": private["public_id"],
        "resource_type": "raw",
        "type": "authenticated",
        "overwrite": False,
    }
    assert storage.delete_file(private["public_id"]) == {"result": "ok"}
    assert fake_s3.uploads == [] and fake_s3.deletes == []


def test_storage_configured_uses_instance_role_without_keys(monkeypatch):
    monkeypatch.setattr(storage.settings, "debug", False)
    monkeypatch.setattr(storage.settings, "aws_region", "ap-southeast-2")
    monkeypatch.setattr(storage.settings, "aws_s3_bucket_name", "dinebook-media-storage")
    monkeypatch.setattr(storage.settings, "aws_access_key_id", None)
    monkeypatch.setattr(storage.settings, "aws_secret_access_key", None)
    assert storage.storage_configured()
    monkeypatch.setattr(storage.settings, "aws_access_key_id", "AKIAONLYHALF")
    assert not storage.storage_configured()
    for name in ("cloudinary_cloud_name", "cloudinary_api_key", "cloudinary_api_secret"):
        monkeypatch.setattr(storage.settings, name, None)
    monkeypatch.setattr(storage.settings, "debug", True)
    assert not storage.storage_configured()


@pytest.mark.parametrize(
    ("value", "expected"),
    [("https://D111.cloudfront.net/", "d111.cloudfront.net"), ("", None), ("cdn.dinebook.example", "cdn.dinebook.example")],
)
def test_cloudfront_domain_is_normalised(value, expected):
    assert Settings(aws_cloudfront_domain=value).aws_cloudfront_domain == expected


@pytest.mark.parametrize("value", ["http://x.net/path", "evil.net/?a=b", "a b"])
def test_cloudfront_domain_rejects_urls_with_paths(value):
    with pytest.raises(ValidationError):
        Settings(aws_cloudfront_domain=value)


# --- legacy migration mapping ---------------------------------------------------------------


def test_migration_maps_legacy_keys_and_urls_to_new_prefixes(fake_s3):
    from app.scripts.migrate_media_prefixes import legacy_key, target_key

    legacy = f"dinebook/restaurants/r1/documents/{KEY_HEX}.pdf"
    url = f"https://dinebook-media-storage.s3.ap-southeast-2.amazonaws.com/{legacy}"
    assert legacy_key(url) == legacy_key(legacy) == legacy
    assert target_key(legacy, private=True) == f"private/restaurants/r1/documents/{KEY_HEX}.pdf"
    assert target_key(f"dinebook/customer-avatars/u1/{KEY_HEX}.jpg", private=False) == (
        f"public/customer-avatars/u1/{KEY_HEX}.jpg"
    )
    # Other hosts, Cloudinary URLs, already-migrated keys and traversal are left alone.
    assert legacy_key(f"https://evil.s3.ap-southeast-2.amazonaws.com/{legacy}") is None
    assert legacy_key("https://res.cloudinary.com/x/image/upload/v1/dinebook/a.png") is None
    assert legacy_key(f"private/restaurants/r1/documents/{KEY_HEX}.pdf") is None
    assert legacy_key("dinebook/../private/x.pdf") is None
    assert target_key("dinebook/restaurants/r1/documents/no-extension", private=True) is None


# --- review fixes: production config, 403 handling, header safety ----------------------------


def test_production_requires_cloudfront_when_using_s3():
    production = {
        "app_env": "production",
        "jwt_secret_key": "x" * 40,
        "auth_cookie_secure": True,
        "debug": False,
        "aws_s3_bucket_name": "dinebook-media-storage",
        "aws_region": "ap-southeast-2",
    }
    with pytest.raises(ValidationError, match="AWS_CLOUDFRONT_DOMAIN"):
        Settings(**production)
    assert Settings(**production, aws_cloudfront_domain="d111.cloudfront.net").aws_cloudfront_domain


def test_production_public_url_never_falls_back_to_the_bucket(fake_s3, monkeypatch):
    monkeypatch.setattr(s3.settings, "aws_cloudfront_domain", None)
    monkeypatch.setattr(s3.settings, "app_env", "production")
    with pytest.raises(RuntimeError):
        storage.upload_public_file(PNG, folder="avatars/u1")
    assert fake_s3.uploads == []  # nothing orphaned


def test_file_exists_raises_on_access_denied_instead_of_reporting_missing(fake_s3, monkeypatch):
    def denied(Bucket, Key):  # noqa: N803 - boto3 signature
        raise ClientError({"Error": {"Code": "403"}}, "HeadObject")

    monkeypatch.setattr(fake_s3, "head_object", denied)
    with pytest.raises(ClientError):
        storage.file_exists(f"private/restaurants/r1/documents/{KEY_HEX}.pdf")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("fssai.pdf", 'inline; filename="fssai.pdf"'),
        (
            "FSSAI लाइसेंस.pdf",
            "inline; filename=\"FSSAI _______.pdf\"; filename*=UTF-8''FSSAI%20%E0%A4%B2%E0%A4%BE%E0%A4%87%E0%A4%B8%E0%A5%87%E0%A4%82%E0%A4%B8.pdf",
        ),
        ('evil"\r\nSet-Cookie: a=b.pdf', 'inline; filename="evil_Set-Cookie_ a_b.pdf"; filename*=UTF-8\'\'evil%22Set-Cookie%3A%20a%3Db.pdf'),
        (None, 'inline; filename="document.pdf"'),
    ],
)
def test_content_disposition_is_header_safe(name, expected):
    from fastapi import Response

    header = storage.content_disposition("inline", name, f"private/r/documents/{KEY_HEX}.pdf")
    assert header == expected
    assert "\r" not in header and "\n" not in header
    Response(content=b"", headers={"Content-Disposition": header})  # latin-1 encodable
