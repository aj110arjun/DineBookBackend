"""Media storage: DEBUG picks the backend; S3 key layout, content type, URL shape and deletes (no network)."""

import io

import pytest

from app.core import cloudinary, s3, storage

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class FakeS3:
    def __init__(self):
        self.uploads, self.deletes = [], []

    def upload_fileobj(self, fileobj, bucket, key, ExtraArgs):  # noqa: N803 - boto3 signature
        self.uploads.append((fileobj.read(), bucket, key, ExtraArgs))

    def delete_object(self, Bucket, Key):  # noqa: N803 - boto3 signature
        self.deletes.append((Bucket, Key))


@pytest.fixture
def fake_s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(s3.settings, "debug", False)
    monkeypatch.setattr(s3.settings, "aws_s3_bucket_name", "dinebook-media")
    monkeypatch.setattr(s3.settings, "aws_region", "ap-south-1")
    monkeypatch.setattr(s3, "_client", lambda: fake)
    return fake


def test_upload_returns_key_and_public_url_with_detected_type(fake_s3):
    result = storage.upload_file(io.BytesIO(PNG), folder="dinebook/menu/1", resource_type="image")

    data, bucket, key, extra = fake_s3.uploads[0]
    assert (data, bucket, extra) == (PNG, "dinebook-media", {"ContentType": "image/png"})
    assert key.startswith("dinebook/menu/1/") and key.endswith(".png")
    assert result == {"public_id": key, "secure_url": f"https://dinebook-media.s3.ap-south-1.amazonaws.com/{key}"}


def test_upload_accepts_raw_bytes_and_pdf(fake_s3):
    storage.upload_file(b"%PDF-1.7 ...", folder="docs", resource_type="raw")
    _, _, key, extra = fake_s3.uploads[0]
    assert key.endswith(".pdf") and extra == {"ContentType": "application/pdf"}


def test_delete_removes_object_by_key(fake_s3):
    assert storage.delete_file("dinebook/menu/1/abc.png") == {"result": "ok"}
    assert fake_s3.deletes == [("dinebook-media", "dinebook/menu/1/abc.png")]


@pytest.mark.usefixtures("fake_s3")
def test_is_bucket_url_matches_only_configured_bucket(monkeypatch):
    monkeypatch.setattr(s3.settings, "aws_access_key_id", "AKIATEST")
    monkeypatch.setattr(s3.settings, "aws_secret_access_key", "test-secret")
    assert s3.is_bucket_url("dinebook-media.s3.ap-south-1.amazonaws.com")
    assert not s3.is_bucket_url("evil.s3.ap-south-1.amazonaws.com")


def test_debug_true_routes_to_cloudinary(fake_s3, monkeypatch):
    calls = []
    monkeypatch.setattr(storage.settings, "debug", True)
    monkeypatch.setattr(
        cloudinary.cloudinary.uploader,
        "upload",
        lambda file, folder, resource_type: calls.append(folder) or {"public_id": "p", "secure_url": "https://c/p"},
    )
    monkeypatch.setattr(cloudinary.cloudinary.uploader, "destroy", lambda pid, resource_type: {"result": "ok"})

    assert storage.upload_file(PNG, folder="dinebook/x", resource_type="image")["public_id"] == "p"
    assert storage.delete_file("p") == {"result": "ok"}
    assert calls == ["dinebook/x"] and fake_s3.uploads == [] and fake_s3.deletes == []


def test_storage_configured_checks_the_active_backend(monkeypatch):
    for name in ("aws_access_key_id", "aws_secret_access_key", "aws_region", "aws_s3_bucket_name"):
        monkeypatch.setattr(storage.settings, name, "set")
    for name in ("cloudinary_cloud_name", "cloudinary_api_key", "cloudinary_api_secret"):
        monkeypatch.setattr(storage.settings, name, None)

    monkeypatch.setattr(storage.settings, "debug", False)
    assert storage.storage_configured()
    monkeypatch.setattr(storage.settings, "debug", True)
    assert not storage.storage_configured()
