"""Admin review of manager registrations: list, details, document preview, approve and reject."""

import uuid
import mimetypes
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlparse
from urllib.request import urlopen

from fastapi import APIRouter, Depends, HTTPException, Response, Query, status
from sqlalchemy import String, cast, or_
from sqlalchemy.orm import Session

from app.core.s3 import is_bucket_url
from app.db.database import get_db
from app.models.notifications import NotificationCategory, NotificationPriority, NotificationType
from app.models.user import AccountStatus, User, UserRole
from app.services.notifications import create_notification
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.restaurant_document import RestaurantDocument
from app.models.restaurant_hours import RestaurantHours
from app.routers.auth.admin_auth import current_admin


router = APIRouter(
    prefix="/api/admin/managers",
    tags=["admin manager management"],
)


@router.get("/requests")
def get_manager_requests(
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
    page: int | None = Query(None, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str = "",
    status: str = "ALL",
    sort: str = Query("newest", pattern="^(newest|oldest)$"),
):
    """List manager registration requests with search, status filter and pagination."""
    query = (
        db.query(User, Restaurant)
        .join(Restaurant, Restaurant.manager_id == User.id)
        .filter(User.role == UserRole.MANAGER)
    )
    if not isinstance(page, int):
        requests = query.order_by(Restaurant.created_at.asc()).all()
    else:
        counts = {"ALL": query.count()}
        for value in (
            RestaurantStatus.PENDING.value,
            RestaurantStatus.APPROVED.value,
            RestaurantStatus.REJECTED.value,
        ):
            counts[value] = query.filter(Restaurant.status == value).count()
        if status != "ALL":
            if status not in {
                RestaurantStatus.PENDING.value,
                RestaurantStatus.APPROVED.value,
                RestaurantStatus.REJECTED.value,
                RestaurantStatus.SUSPENDED.value,
            }:
                raise HTTPException(422, "Invalid application status.")
            query = query.filter(Restaurant.status == status)
        if search.strip():
            needle = f"%{search.strip()}%"
            query = query.filter(
                or_(
                    *(
                        column.ilike(needle)
                        for column in (
                            cast(User.id, String),
                            User.name,
                            User.email,
                            Restaurant.name,
                            Restaurant.city,
                            Restaurant.cuisine_type,
                        )
                    )
                )
            )
        total = query.count()
        ordering = User.created_at.asc() if sort == "oldest" else User.created_at.desc()
        requests = query.order_by(ordering, User.id).offset((page - 1) * page_size).limit(page_size).all()
    items = [
        {
            "id": str(manager.id),
            "name": manager.name,
            "email": manager.email,
            "role": manager.role.value,
            "status": manager.status.value,
            "created_at": manager.created_at,
            "restaurant": {
                "id": str(restaurant.id),
                "name": restaurant.name,
                "cuisine_type": restaurant.cuisine_type,
                "city": restaurant.city,
                "state": restaurant.state,
                "status": restaurant.status.value,
            },
        }
        for manager, restaurant in requests
    ]

    if not isinstance(page, int):
        return items
    return {"items": items, "total": total, "page": page, "page_size": page_size, "status_counts": counts}


@router.get("/requests/{manager_id}", response_model=dict)
def get_manager_request_details(
    manager_id: uuid.UUID,
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Return one manager's registration details, restaurant and documents."""
    manager = (
        db.query(User)
        .filter(
            User.id == manager_id,
            User.role == UserRole.MANAGER,
        )
        .first()
    )

    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Manager request not found.",
        )

    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager.id).first()

    if restaurant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Restaurant application not found.",
        )

    documents = (
        db.query(RestaurantDocument)
        .filter(RestaurantDocument.restaurant_id == restaurant.id)
        .order_by(RestaurantDocument.created_at.asc())
        .all()
    )

    hours = (
        db.query(RestaurantHours)
        .filter(RestaurantHours.restaurant_id == restaurant.id)
        .order_by(RestaurantHours.day_of_week.asc())
        .all()
    )

    return {
        "id": str(manager.id),
        "name": manager.name,
        "email": manager.email,
        "role": manager.role.value,
        "status": manager.status.value,
        "is_active": manager.is_active,
        "email_verified": manager.email_verified,
        "created_at": manager.created_at,
        "restaurant": {
            "id": str(restaurant.id),
            "name": restaurant.name,
            "description": restaurant.description,
            "cuisine_type": restaurant.cuisine_type,
            "phone": restaurant.phone,
            "email": restaurant.email,
            "address": restaurant.address,
            "city": restaurant.city,
            "state": restaurant.state,
            "pin_code": restaurant.pin_code,
            "status": restaurant.status.value,
            "created_at": restaurant.created_at,
        },
        "documents": [
            {
                "id": str(document.id),
                "document_type": document.document_type.value,
                "file_name": document.file_name,
                "file_path": document.file_path,
                "created_at": document.created_at,
            }
            for document in documents
        ],
        "hours": [
            {
                "id": str(hour.id),
                "day_of_week": hour.day_of_week,
                "enabled": hour.enabled,
                "open_time": (hour.open_time.strftime("%H:%M") if hour.open_time else None),
                "close_time": (hour.close_time.strftime("%H:%M") if hour.close_time else None),
            }
            for hour in hours
        ],
    }


@router.get("/requests/{manager_id}/documents/{document_id}/preview")
def preview_manager_document(
    manager_id: uuid.UUID,
    document_id: uuid.UUID,
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
) -> Response:
    """Stream a manager's uploaded registration document for preview."""
    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager_id).first()
    if restaurant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Restaurant application not found.",
        )

    document = (
        db.query(RestaurantDocument)
        .filter(
            RestaurantDocument.id == document_id,
            RestaurantDocument.restaurant_id == restaurant.id,
        )
        .first()
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application document not found.",
        )

    parsed_url = urlparse(document.file_path)
    host = parsed_url.hostname or ""
    # Either backend may have stored the row (DEBUG mode or pre-S3 uploads).
    legacy_cloudinary = host == "cloudinary.com" or host.endswith(".cloudinary.com")
    if (
        parsed_url.scheme not in {"http", "https"}
        or not (is_bucket_url(host) or legacy_cloudinary)
        or parsed_url.username
        or parsed_url.password
    ):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Document preview is unavailable.",
        )

    try:
        # Storage URLs are HTTPS. Normalize older HTTP URLs to avoid
        # forwarding an insecure request from the admin preview endpoint.
        preview_url = parsed_url._replace(scheme="https").geturl()
        with urlopen(preview_url, timeout=20) as upstream:  # noqa: S310 - https storage host checked above  # nosec B310
            content = upstream.read()
    except (URLError, TimeoutError, OSError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unable to load document preview.",
        )

    filename = Path(document.file_name or "document").name.replace('"', "_")
    media_type = mimetypes.guess_type(filename)[0]
    if media_type not in {"application/pdf", "image/png", "image/jpeg"}:
        media_type = "application/octet-stream"

    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.patch("/{manager_id}/approve", response_model=dict)
def approve_manager(
    manager_id: uuid.UUID,
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Approve a manager registration and activate the account and restaurant."""
    manager = (
        db.query(User)
        .filter(
            User.id == manager_id,
            User.role == UserRole.MANAGER,
        )
        .first()
    )

    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Manager account not found.",
        )

    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager.id).first()
    if restaurant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Restaurant application not found.",
        )
    if restaurant.status != RestaurantStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Restaurant application is already {restaurant.status.value.lower()}.",
        )

    manager.status = AccountStatus.ACTIVE
    manager.is_active = True
    restaurant.status = RestaurantStatus.APPROVED

    create_notification(
        db,
        manager,
        notification_type=NotificationType.RESTAURANT_APPROVED,
        category=NotificationCategory.APPROVAL,
        title="Restaurant application approved",
        message=f"{restaurant.name} is approved and ready to manage.",
        restaurant_id=restaurant.id,
        entity_type="restaurant",
        entity_id=restaurant.id,
        action_url="/manager/dashboard",
        dedupe_key=f"restaurant:{restaurant.id}:approved",
    )

    db.commit()
    db.refresh(manager)

    return {
        "message": "Manager approved successfully.",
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


@router.patch("/{manager_id}/reject", response_model=dict)
def reject_manager(
    manager_id: uuid.UUID,
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Reject a manager registration."""
    manager = (
        db.query(User)
        .filter(
            User.id == manager_id,
            User.role == UserRole.MANAGER,
        )
        .first()
    )

    if manager is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Manager account not found.",
        )

    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == manager.id).first()
    if restaurant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Restaurant application not found.",
        )
    if restaurant.status != RestaurantStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Restaurant application is already {restaurant.status.value.lower()}.",
        )

    manager.status = AccountStatus.REJECTED
    manager.is_active = False
    restaurant.status = RestaurantStatus.REJECTED

    create_notification(
        db,
        manager,
        notification_type=NotificationType.RESTAURANT_REJECTED,
        category=NotificationCategory.APPROVAL,
        title="Restaurant application update",
        message="Your restaurant application was not approved.",
        restaurant_id=restaurant.id,
        entity_type="restaurant",
        entity_id=restaurant.id,
        action_url="/manager/pending",
        priority=NotificationPriority.HIGH,
        dedupe_key=f"restaurant:{restaurant.id}:rejected",
    )

    db.commit()
    db.refresh(manager)

    return {
        "message": "Manager registration rejected.",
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
