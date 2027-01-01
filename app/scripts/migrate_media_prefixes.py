"""Move pre-split S3 media (``dinebook/...``) to the ``public/`` and ``private/`` prefixes.

Run from a trusted shell on the API host, with the same ``.env`` the API uses:

    venv/bin/python -m app.scripts.migrate_media_prefixes            # dry run: report only
    venv/bin/python -m app.scripts.migrate_media_prefixes --apply    # copy objects + update rows

Per row it copies the object to its new key, then rewrites the row in its own transaction, so it is
safe to re-run: migrated rows no longer match. Old objects are **kept**; delete the ``dinebook/``
prefix yourself once the app is verified. Cloudinary URLs (DEBUG uploads) are left untouched.
"""

import argparse
import sys
from urllib.parse import urlparse

from app.core import s3, storage
from app.core.config import settings
from app.db.database import SessionLocal
from app.models.campaigns import PromotionalCampaign
from app.models.menu import FoodImage
from app.models.restaurant_document import RestaurantDocument, RestaurantDocumentType
from app.models.user import User

LEGACY_PREFIX = "dinebook/"
_CONTENT_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".pdf": "application/pdf"}


def legacy_key(value: str | None) -> str | None:
    """Return the ``dinebook/...`` key held by a legacy bucket URL or key, else ``None``."""
    if not value:
        return None
    if value.startswith(LEGACY_PREFIX):
        key = value
    else:
        parsed = urlparse(value)
        bucket_host = f"{settings.aws_s3_bucket_name}.s3.{settings.aws_region}.amazonaws.com"
        if parsed.scheme != "https" or parsed.hostname != bucket_host:
            return None
        key = parsed.path.lstrip("/")
    return key if key.startswith(LEGACY_PREFIX) and ".." not in key else None


def target_key(key: str, *, private: bool) -> str | None:
    """Map ``dinebook/<rest>`` to ``public/<rest>`` or ``private/<rest>``; ``None`` if it would be invalid."""
    new_key = ("private/" if private else "public/") + key.removeprefix(LEGACY_PREFIX)
    return new_key if storage._GENERATED_KEY_RE.fullmatch(new_key) else None


def _copy(old_key: str, new_key: str) -> None:
    extension = new_key[new_key.rfind(".") :]
    s3._client().copy_object(
        Bucket=settings.aws_s3_bucket_name,
        Key=new_key,
        CopySource={"Bucket": settings.aws_s3_bucket_name, "Key": old_key},
        MetadataDirective="REPLACE",
        ContentType=_CONTENT_TYPES[extension],
        CacheControl="private, no-store" if new_key.startswith("private/") else "public, max-age=31536000, immutable",
        ServerSideEncryption="AES256",
    )


def _set_food_image(row, key):
    row.public_id, row.image_url = key, s3.public_url(key)


def _set_avatar(row, key):
    row.avatar_public_id, row.avatar_url = key, s3.public_url(key)


def _set_banner(row, key):
    row.banner_public_id, row.banner_image_url = key, s3.public_url(key)


def _set_branding(row, key):
    row.file_path = s3.public_url(key)


def _set_private_document(row, key):
    row.file_path = key


def _plan(db):
    """Yield ``(row, old_key, new_key, setter)`` for every legacy media reference."""
    sources = [
        (db.query(FoodImage), "public_id", "image_url", _set_food_image),
        (db.query(User).filter(User.avatar_url.isnot(None)), "avatar_public_id", "avatar_url", _set_avatar),
        (
            db.query(PromotionalCampaign).filter(PromotionalCampaign.banner_image_url.isnot(None)),
            "banner_public_id",
            "banner_image_url",
            _set_banner,
        ),
    ]
    for query, key_column, url_column, setter in sources:
        for row in query.all():
            old = legacy_key(getattr(row, key_column)) or legacy_key(getattr(row, url_column))
            if old and (new := target_key(old, private=False)):
                yield row, old, new, setter
    for document in db.query(RestaurantDocument).all():
        old = legacy_key(document.file_path)
        is_branding = document.document_type == RestaurantDocumentType.BRANDING_IMAGE
        if old and (new := target_key(old, private=not is_branding)):
            yield document, old, new, _set_branding if is_branding else _set_private_document


def main() -> int:
    """Report (and with ``--apply`` perform) the migration; return the exit code."""
    parser = argparse.ArgumentParser(description="Move legacy dinebook/ media to public/ and private/ prefixes.")
    parser.add_argument("--apply", action="store_true", help="copy objects and update rows (default: dry run)")
    args = parser.parse_args()
    if settings.debug or not s3.configured():
        print("S3 is not the active backend (DEBUG=true or AWS settings missing).", file=sys.stderr)
        return 2
    if args.apply and not settings.aws_cloudfront_domain:
        print("Set AWS_CLOUDFRONT_DOMAIN first so public URLs point at CloudFront.", file=sys.stderr)
        return 2

    moved = failed = 0
    with SessionLocal() as db:
        plan = list(_plan(db))
        for row, old_key, new_key, setter in plan:
            label = f"{type(row).__name__} {row.id}: {old_key} -> {new_key}"
            if not args.apply:
                print(f"[dry-run] {label}")
                continue
            try:
                _copy(old_key, new_key)
                setter(row, new_key)
                db.commit()
                moved += 1
                print(f"[moved] {label}")
            except Exception as exc:  # noqa: BLE001 - report and continue with the next row
                db.rollback()
                failed += 1
                print(f"[failed] {label}: {type(exc).__name__}", file=sys.stderr)
    print(f"{len(plan)} legacy references; moved {moved}, failed {failed}.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
