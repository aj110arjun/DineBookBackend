"""Admin sign-in, session, password change and sign-out."""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token, verify_secret
from app.db.database import get_db
from app.dependencies.auth import ACCESS_COOKIE, current_admin, require_admin  # noqa: F401 - re-exported
from app.models.user import AccountStatus, User, UserRole
from app.schemas.admin_profile import AdminDetails
from app.schemas.password_change import PasswordChangeRequest
from app.services.password_change import change_password


router = APIRouter(
    prefix="/api/auth/admin",
    tags=["admin authentication"],
)


class AdminLoginRequest(BaseModel):
    """Request body for administrator sign-in."""

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


@router.post("/login", response_model=dict)
def login_admin(payload: AdminLoginRequest, response: Response, db: Session = Depends(get_db)) -> dict:
    """Sign in an administrator and set the session cookie."""
    email = str(payload.email).strip().lower()

    admin = (
        db.query(User)
        .filter(
            User.email == email,
            User.role == UserRole.ADMIN,
        )
        .first()
    )

    if admin is None or not verify_secret(payload.password, admin.password_hash):
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password.",
        )

    if admin.status != AccountStatus.ACTIVE or not admin.is_active or not admin.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Your admin account is not active.",
        )

    token, _ = create_access_token(str(admin.id))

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
        "message": "Admin signed in successfully.",
        "user": {
            "id": str(admin.id),
            "name": admin.name,
            "email": admin.email,
            "role": admin.role.value,
        },
    }


@router.get("/me", response_model=AdminDetails)
def get_current_admin(admin: User = Depends(current_admin)):
    """Return the signed-in administrator."""
    return admin


@router.post("/change-password")
def change_admin_password(
    payload: PasswordChangeRequest,
    response: Response,
    admin: User = Depends(current_admin),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Change the administrator's password and refresh the session cookie."""
    return change_password(payload, response, admin, db)


@router.post("/logout")
def logout_admin(response: Response) -> dict[str, str]:
    """Sign out the administrator by clearing the session cookie."""
    response.delete_cookie(
        key=ACCESS_COOKIE,
        path="/",
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
    )

    return {"message": "Admin signed out successfully."}
