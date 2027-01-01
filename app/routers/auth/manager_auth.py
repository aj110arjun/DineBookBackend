"""Manager email verification, registration, sign-in, session, location, password change and sign-out."""

import logging
import secrets
import os
import re
from datetime import datetime, time, timedelta, timezone

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from app.core.storage import delete_file, upload_private_file, upload_public_file
from app.core.config import settings
from app.tasks.dispatch import dispatch_email
from app.core.otp import verification_code_expired
from app.core.phone import get_restaurant_phone_error
from app.core.security import (
    create_access_token,
    hash_password,
    verify_secret,
    validate_new_password,
)
from app.db.database import get_db
from app.dependencies.auth import ACCESS_COOKIE, current_manager  # noqa: F401 - re-exported
from app.models.notifications import NotificationCategory, NotificationPriority, NotificationType
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.restaurant_document import (
    RestaurantDocument,
    RestaurantDocumentType,
)
from app.models.restaurant_hours import RestaurantHours
from app.models.user import AccountStatus, User, UserRole
from app.services.notifications import create_notification
from app.models.user import EmailVerificationCode
from app.schemas.password_change import PasswordChangeRequest
from app.services.password_change import change_password
from app.services.manager_registration_verification import (
    issue_registration_verification,
    require_registration_verification,
)


logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/auth/manager",
    tags=["manager authentication"],
)


class ManagerEmailRequest(BaseModel):
    """Request body carrying a manager's email address."""

    email: EmailStr

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: EmailStr) -> str:
        return str(value).strip().lower()


class ManagerEmailCodeRequest(ManagerEmailRequest):
    """Request body carrying a manager's email address and verification code."""

    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class ManagerEmailVerificationResponse(BaseModel):
    """Response returned after a manager confirms their email address."""

    message: str
    email: EmailStr
    verification_token: str
    expires_at: datetime


class ManagerLoginRequest(BaseModel):
    """Request body for manager sign-in."""

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class RestaurantCoordinatesRequest(BaseModel):
    """Request body for updating a restaurant's map coordinates."""

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


def send_manager_verification_email(email: str, code: str) -> None:
    """Email a prospective manager their confirmation code (queued; dropped if undelivered before it expires)."""
    dispatch_email(
        expires_seconds=120,  # the code itself expires after 2 minutes
        to=email,
        subject="Your DineBook confirmation code",
        title="Confirm your email",
        intro="Thanks for starting your restaurant manager registration. Enter this code to confirm your email address.",
        detail="This confirmation code expires in 2 minutes. If you didn’t start this registration, you can ignore this email.",
        highlight_label="Your confirmation code",
        highlight_value=code,
        plain_text=f"Your DineBook confirmation code is {code}. It expires in 2 minutes.",
        error_detail="We couldn’t send the confirmation email. Please try again.",
    )


def issue_manager_verification_code(db: Session, email: str) -> None:
    """Create and store a new hashed six-digit verification code for a manager email and return the plain code."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    record = db.query(EmailVerificationCode).filter(EmailVerificationCode.email == email).with_for_update().first()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=2)
    if record is None:
        record = EmailVerificationCode(email=email, code_hash=hash_password(code), expires_at=expires_at)
        db.add(record)
    else:
        record.code_hash = hash_password(code)
        record.expires_at = expires_at
    db.flush()
    send_manager_verification_email(email, code)


@router.post("/send-verification")
def send_manager_verification(payload: ManagerEmailRequest, db: Session = Depends(get_db)) -> dict[str, str]:
    """Send a confirmation code to a prospective manager's email address."""
    email = str(payload.email).strip().lower()
    if db.query(User.id).filter(User.email == email).first():
        raise HTTPException(
            status_code=409, detail="An account with this email already exists. Sign in or use a different email."
        )
    try:
        issue_manager_verification_code(db, email)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    return {"message": "A confirmation code has been sent."}


@router.post("/verify-email", response_model=ManagerEmailVerificationResponse)
def verify_manager_email(payload: ManagerEmailCodeRequest, db: Session = Depends(get_db)) -> dict:
    """Confirm a manager email address and return a short-lived registration token."""
    email = str(payload.email).strip().lower()
    code = payload.code
    verification = (
        db.query(EmailVerificationCode).filter(EmailVerificationCode.email == email).with_for_update().first()
    )
    now = datetime.now(timezone.utc)
    if verification is None or verification_code_expired(verification.expires_at, now):
        raise HTTPException(status_code=400, detail="That confirmation code has expired. Request a new code.")
    if not verify_secret(code, verification.code_hash):
        raise HTTPException(status_code=400, detail="That confirmation code is incorrect.")
    token, expires_at = issue_registration_verification(verification, now)
    db.commit()
    return {
        "message": "Email address confirmed.",
        "email": email,
        "verification_token": token,
        "expires_at": expires_at,
    }


MAX_DOCUMENT_SIZE = 5 * 1024 * 1024
MAX_IMAGE_SIZE = 10 * 1024 * 1024

ALLOWED_DOCUMENT_TYPES = {
    "application/pdf",
}

ALLOWED_IMAGE_TYPES = {
    "image/png",
    "image/jpeg",
}


def _matches_allowed_file_signature(content: bytes, allowed_types: set[str]) -> bool:
    """Check file bytes rather than trusting the client supplied MIME header."""
    if allowed_types == ALLOWED_DOCUMENT_TYPES:
        return content.startswith(b"%PDF-") and b"%%EOF" in content[-2048:]
    if allowed_types == ALLOWED_IMAGE_TYPES:
        return content.startswith(b"\x89PNG\r\n\x1a\n") or content.startswith(b"\xff\xd8\xff")
    return False


def _safe_display_filename(filename: str | None) -> str:
    # Keep only display metadata; uploads themselves receive provider-generated IDs.
    base = os.path.basename((filename or "").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return base[:255] or "upload"


@router.put("/restaurant/location", response_model=dict)
def update_manager_restaurant_location(
    payload: RestaurantCoordinatesRequest,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Update the coordinates of the manager's restaurant."""
    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager.id).first()
    if restaurant is None:
        raise HTTPException(status_code=404, detail="No restaurant is linked to this account.")
    restaurant.latitude = payload.latitude
    restaurant.longitude = payload.longitude
    db.commit()
    return {
        "latitude": float(restaurant.latitude),
        "longitude": float(restaurant.longitude),
        "message": "Restaurant location saved.",
    }


@router.post(
    "/register",
    response_model=dict,
    status_code=status.HTTP_201_CREATED,
)
async def register_manager(
    name: str = Form(...),
    email: EmailStr = Form(...),
    password: str = Form(...),
    verification_token: str = Form(..., min_length=1, max_length=128),
    restaurant_name: str = Form(...),
    restaurant_description: str = Form(""),
    cuisine_type: str = Form(...),
    restaurant_contact: str = Form(...),
    address: str = Form(...),
    city: str = Form(...),
    state: str = Form(...),
    pin_code: str = Form(...),
    latitude: float | None = Form(None, ge=-90, le=90),
    longitude: float | None = Form(None, ge=-180, le=180),
    monday_enabled: bool = Form(False),
    monday_open: str = Form("17:00"),
    monday_close: str = Form("22:00"),
    tuesday_enabled: bool = Form(False),
    tuesday_open: str = Form("17:00"),
    tuesday_close: str = Form("22:00"),
    wednesday_enabled: bool = Form(False),
    wednesday_open: str = Form("17:00"),
    wednesday_close: str = Form("22:00"),
    thursday_enabled: bool = Form(False),
    thursday_open: str = Form("17:00"),
    thursday_close: str = Form("22:00"),
    friday_enabled: bool = Form(False),
    friday_open: str = Form("17:00"),
    friday_close: str = Form("23:30"),
    saturday_enabled: bool = Form(False),
    saturday_open: str = Form("17:00"),
    saturday_close: str = Form("23:30"),
    sunday_enabled: bool = Form(False),
    sunday_open: str = Form("16:00"),
    sunday_close: str = Form("21:00"),
    fssai_license: UploadFile = File(...),
    business_registration: UploadFile = File(...),
    gst_certificate: UploadFile | None = File(None),
    owner_identity: UploadFile = File(...),
    branding_images: UploadFile = File(...),
    interior_media: UploadFile | None = File(None),
    db: Session = Depends(get_db),
) -> dict:
    """Submit a manager registration with restaurant details and documents for admin approval."""
    name = name.strip()
    email = str(email).strip().lower()

    restaurant_name = restaurant_name.strip()
    restaurant_description = restaurant_description.strip()
    cuisine_type = cuisine_type.strip()
    restaurant_contact = restaurant_contact.strip()

    address = address.strip()
    city = city.strip()
    state = state.strip()
    pin_code = pin_code.strip()

    if (latitude is None) != (longitude is None):
        raise HTTPException(status_code=400, detail="Restaurant latitude and longitude must be provided together.")

    if len(name) < 2 or len(name) > 120:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Manager name is required.",
        )

    if any(not (character.isalpha() or character.isspace() or character in "'-.") for character in name):
        raise HTTPException(
            status_code=400, detail="Manager name may only contain letters, spaces, apostrophes, hyphens, and periods."
        )

    try:
        validate_new_password(password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    for value, label, minimum, maximum in (
        (restaurant_name, "Restaurant name", 2, 255),
        (cuisine_type, "Cuisine type", 2, 100),
        (address, "Address", 2, 500),
        (city, "City", 2, 100),
        (state, "State", 2, 100),
        (pin_code, "PIN code", 3, 20),
    ):
        if not minimum <= len(value) <= maximum:
            raise HTTPException(status_code=400, detail=f"{label} must be between {minimum} and {maximum} characters.")
    if any(not (character.isalnum() or character.isspace() or character in "'-.") for character in restaurant_name):
        raise HTTPException(
            status_code=400,
            detail="Restaurant name may only contain letters, numbers, spaces, apostrophes, hyphens, and periods.",
        )
    if len(restaurant_description) > 2000:
        raise HTTPException(status_code=400, detail="Restaurant description cannot exceed 2000 characters.")
    phone_error = get_restaurant_phone_error(restaurant_contact)
    if phone_error:
        raise HTTPException(status_code=400, detail=phone_error)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]{1,18}[A-Za-z0-9]", pin_code):
        raise HTTPException(status_code=400, detail="Enter a valid PIN or ZIP code.")

    try:
        existing_user = db.query(User.id).filter(User.email == email).first()
    except ProgrammingError as exc:
        db.rollback()

        if getattr(exc.orig, "sqlstate", None) == "42P01" or getattr(exc.orig, "pgcode", None) == "42P01":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Manager database schema is not initialized. From Backend/, run 'venv/bin/alembic upgrade head'."
                ),
            ) from exc

        raise

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    verification = require_registration_verification(db, email, verification_token)

    manager = User(
        name=name,
        email=email,
        password_hash=hash_password(password),
        role=UserRole.MANAGER,
        status=AccountStatus.PENDING,
        is_active=False,
        email_verified=True,
    )

    db.add(manager)
    db.delete(verification)
    db.flush()

    restaurant = Restaurant(
        manager_id=manager.id,
        name=restaurant_name,
        description=restaurant_description or None,
        cuisine_type=cuisine_type,
        email=email,
        phone=restaurant_contact,
        address=address,
        city=city,
        state=state,
        pin_code=pin_code,
        latitude=latitude,
        longitude=longitude,
        status=RestaurantStatus.PENDING,
    )

    db.add(restaurant)
    db.flush()

    # Keep track of uploaded S3 files so they can be
    # deleted if the database transaction fails.
    uploaded_files: list[tuple[str, str]] = []

    try:
        documents = [
            (
                fssai_license,
                RestaurantDocumentType.FSSAI_LICENSE,
                "raw",
                MAX_DOCUMENT_SIZE,
                ALLOWED_DOCUMENT_TYPES,
            ),
            (
                business_registration,
                RestaurantDocumentType.BUSINESS_REGISTRATION,
                "raw",
                MAX_DOCUMENT_SIZE,
                ALLOWED_DOCUMENT_TYPES,
            ),
            (
                owner_identity,
                RestaurantDocumentType.OWNER_IDENTITY,
                "raw",
                MAX_DOCUMENT_SIZE,
                ALLOWED_DOCUMENT_TYPES,
            ),
        ]

        if gst_certificate is not None:
            documents.append(
                (
                    gst_certificate,
                    RestaurantDocumentType.GST_CERTIFICATE,
                    "raw",
                    MAX_DOCUMENT_SIZE,
                    ALLOWED_DOCUMENT_TYPES,
                )
            )

        if branding_images is not None:
            documents.append(
                (
                    branding_images,
                    RestaurantDocumentType.BRANDING_IMAGE,
                    "image",
                    MAX_DOCUMENT_SIZE,
                    ALLOWED_IMAGE_TYPES,
                )
            )

        # Upload required/optional documents to storage.
        for (
            upload,
            document_type,
            resource_type,
            max_size,
            allowed_types,
        ) in documents:
            if not upload.filename:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Uploaded file must have a filename.",
                )

            if upload.content_type not in allowed_types:
                allowed_types_label = "PNG or JPEG images" if allowed_types == ALLOWED_IMAGE_TYPES else "PDF files"
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(f"Unsupported file type for '{upload.filename}'. Allowed type: {allowed_types_label}."),
                )

            file_content = await upload.read()

            if not _matches_allowed_file_signature(file_content, allowed_types):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Uploaded file content does not match an allowed file type.",
                )

            if len(file_content) > max_size:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=f"File '{upload.filename}' is too large.",
                )

            if document_type == RestaurantDocumentType.BRANDING_IMAGE:
                # Branding is shown on public listings, so it is public media.
                result = upload_public_file(file_content, folder=f"restaurants/{restaurant.id}/branding")
                stored_path = result.get("secure_url")
            else:
                # Registration/identity documents: store the private key only, never a URL.
                result = upload_private_file(file_content, folder=f"restaurants/{restaurant.id}/documents")
                stored_path = result.get("public_id")

            public_id = result.get("public_id")
            if not stored_path or not public_id:
                raise RuntimeError("Storage upload returned an incomplete response.")

            uploaded_files.append((public_id, resource_type))

            db.add(
                RestaurantDocument(
                    restaurant_id=restaurant.id,
                    document_type=document_type,
                    file_name=_safe_display_filename(upload.filename),
                    file_path=stored_path,
                )
            )

        # Upload interior media separately.
        if interior_media is not None:
            if not interior_media.filename:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Interior media must have a filename.",
                )

            if interior_media.content_type not in ALLOWED_IMAGE_TYPES:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Interior media must be a PNG or JPEG image.",
                )

            file_content = await interior_media.read()

            if len(file_content) > MAX_IMAGE_SIZE:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="Interior media is too large.",
                )

            if not _matches_allowed_file_signature(file_content, ALLOWED_IMAGE_TYPES):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Interior media content must be a valid PNG or JPEG image.",
                )

            result = upload_public_file(file_content, folder=f"restaurants/{restaurant.id}/interior")

            secure_url = result.get("secure_url")
            public_id = result.get("public_id")

            if not secure_url or not public_id:
                raise RuntimeError("S3 interior image upload failed.")

            uploaded_files.append((public_id, "image"))

            db.add(
                RestaurantDocument(
                    restaurant_id=restaurant.id,
                    document_type=RestaurantDocumentType.BRANDING_IMAGE,
                    file_name=_safe_display_filename(interior_media.filename),
                    file_path=secure_url,
                )
            )

        days = [
            (
                "monday",
                monday_enabled,
                monday_open,
                monday_close,
            ),
            (
                "tuesday",
                tuesday_enabled,
                tuesday_open,
                tuesday_close,
            ),
            (
                "wednesday",
                wednesday_enabled,
                wednesday_open,
                wednesday_close,
            ),
            (
                "thursday",
                thursday_enabled,
                thursday_open,
                thursday_close,
            ),
            (
                "friday",
                friday_enabled,
                friday_open,
                friday_close,
            ),
            (
                "saturday",
                saturday_enabled,
                saturday_open,
                saturday_close,
            ),
            (
                "sunday",
                sunday_enabled,
                sunday_open,
                sunday_close,
            ),
        ]

        for day_name, enabled, open_value, close_value in days:
            open_time = time.fromisoformat(open_value) if enabled else None

            close_time = time.fromisoformat(close_value) if enabled else None

            db.add(
                RestaurantHours(
                    restaurant_id=restaurant.id,
                    day_of_week=day_name,
                    enabled=enabled,
                    open_time=open_time,
                    close_time=close_time,
                )
            )

        db.flush()
        for admin in db.query(User).filter(User.role == UserRole.ADMIN, User.is_active.is_(True)).all():
            create_notification(
                db,
                admin,
                notification_type=NotificationType.RESTAURANT_APPROVAL_REQUESTED,
                category=NotificationCategory.APPROVAL,
                title="Restaurant approval requested",
                message=f"{restaurant.name} submitted an onboarding application.",
                restaurant_id=restaurant.id,
                entity_type="restaurant",
                entity_id=restaurant.id,
                action_url="/admin/requests",
                priority=NotificationPriority.HIGH,
                dedupe_key=f"restaurant:{restaurant.id}:approval-requested:{admin.id}",
            )
        db.commit()

    except HTTPException:
        db.rollback()

        for public_id, resource_type in uploaded_files:
            try:
                delete_file(
                    public_id=public_id,
                    resource_type=resource_type,
                )
            except Exception:
                logger.warning("Could not delete an uploaded file during cleanup", exc_info=True)

        raise

    except (ValueError, TypeError) as exc:
        db.rollback()

        for public_id, resource_type in uploaded_files:
            try:
                delete_file(
                    public_id=public_id,
                    resource_type=resource_type,
                )
            except Exception:
                logger.warning("Could not delete an uploaded file during cleanup", exc_info=True)

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid manager application data: {str(exc)}",
        ) from exc

    except Exception as exc:
        db.rollback()

        for public_id, resource_type in uploaded_files:
            try:
                delete_file(
                    public_id=public_id,
                    resource_type=resource_type,
                )
            except Exception:
                logger.warning("Could not delete an uploaded file during cleanup", exc_info=True)

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to submit manager registration.",
        ) from exc

    db.refresh(manager)
    db.refresh(restaurant)

    return {
        "message": ("Manager registration submitted successfully. Your account is waiting for admin approval."),
        "user": {
            "id": str(manager.id),
            "name": manager.name,
            "email": manager.email,
            "role": manager.role.value,
            "status": manager.status.value,
        },
        "restaurant": {
            "id": str(restaurant.id),
            "name": restaurant.name,
            "status": restaurant.status.value,
        },
    }


@router.post("/login", response_model=dict)
def login_manager(
    payload: ManagerLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    """Sign in an approved manager and set the session cookie."""
    email = str(payload.email).strip().lower()
    password = payload.password

    manager = (
        db.query(User)
        .filter(
            User.email == email,
            User.role == UserRole.MANAGER,
        )
        .first()
    )

    if manager is None or not verify_secret(
        password,
        manager.password_hash,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if manager.status == AccountStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=("Your manager registration is still waiting for admin approval."),
        )

    if manager.status == AccountStatus.REJECTED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=("Your manager registration has been rejected by the admin."),
        )

    if manager.status != AccountStatus.ACTIVE or not manager.is_active or not manager.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your manager account is not active.",
        )

    linked_restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager.id).first()
    if linked_restaurant is not None and linked_restaurant.status == RestaurantStatus.SUSPENDED:
        raise HTTPException(
            status_code=403, detail="Your restaurant has been suspended. Please contact DineBook support."
        )

    token, _ = create_access_token(str(manager.id))

    response.set_cookie(
        key=ACCESS_COOKIE,
        value=token,
        max_age=settings.jwt_expire_minutes * 60,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
        path="/",
    )

    return {
        "message": "Manager signed in successfully.",
        "user": {
            "id": str(manager.id),
            "name": manager.name,
            "email": manager.email,
            "role": manager.role.value,
            "status": manager.status.value,
        },
    }


@router.get("/me", response_model=dict)
def get_current_manager(
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Return the signed-in manager with their restaurant summary."""
    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager.id).first()
    hours = []
    if restaurant is not None:
        hours = [
            {
                "day_of_week": row.day_of_week,
                "enabled": row.enabled,
                "open_time": row.open_time.isoformat() if row.open_time else None,
                "close_time": row.close_time.isoformat() if row.close_time else None,
                "periods": row.periods
                if row.periods is not None
                else (
                    [{"opens": row.open_time.strftime("%H:%M"), "closes": row.close_time.strftime("%H:%M")}]
                    if row.enabled and row.open_time and row.close_time
                    else []
                ),
            }
            for row in db.query(RestaurantHours).filter(RestaurantHours.restaurant_id == restaurant.id).all()
        ]
    return {
        "id": str(manager.id),
        "name": manager.name,
        "email": manager.email,
        "role": manager.role.value,
        "status": manager.status.value,
        "restaurant_name": restaurant.name if restaurant else None,
        "restaurant_latitude": float(restaurant.latitude) if restaurant and restaurant.latitude is not None else None,
        "restaurant_longitude": float(restaurant.longitude)
        if restaurant and restaurant.longitude is not None
        else None,
        "restaurant_hours": hours,
    }


@router.post("/change-password")
def change_manager_password(
    payload: PasswordChangeRequest,
    response: Response,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Change the manager's password and refresh the session cookie."""
    return change_password(payload, response, manager, db)


@router.post("/logout")
def logout_manager(response: Response) -> dict[str, str]:
    """Sign out the manager by clearing the session cookie."""
    response.delete_cookie(
        key=ACCESS_COOKIE,
        path="/",
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
    )

    return {
        "message": "Manager signed out successfully.",
    }
