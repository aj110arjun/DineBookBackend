"""Password recovery for staff portals (manager, chef, admin) by emailed code."""

import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.orm import Session

from app.tasks.dispatch import dispatch_email
from app.core.otp import verification_code_expired
from app.core.security import hash_password, verify_secret, validate_new_password
from app.db.database import get_db
from app.models.user import EmailVerificationCode, User, UserRole


router = APIRouter(prefix="/api/auth", tags=["password recovery"])
PortalRole = Literal["admin", "manager", "chef"]
ROLE_MAP = {
    "admin": UserRole.ADMIN,
    "manager": UserRole.MANAGER,
    "chef": UserRole.CHEF,
}


class RecoveryEmailRequest(BaseModel):
    """Request body carrying the email address of a staff account."""

    email: EmailStr


class RecoveryResetRequest(RecoveryEmailRequest):
    """Request body for resetting a staff password with an emailed code."""

    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        return validate_new_password(value)


def send_portal_reset_email(email: str, code: str, role: str) -> None:
    """Email a password reset code to a staff account."""
    role_name = role.capitalize()
    dispatch_email(
        expires_seconds=120,  # the code itself expires after 2 minutes
        to=email,
        subject=f"Your DineBook {role_name.lower()} password reset code",
        title="Reset your password",
        intro=f"We received a request to reset the password for your DineBook {role_name.lower()} account.",
        detail="This reset code expires in 2 minutes. If you didn’t request a password reset, ignore this email and your password will remain unchanged.",
        highlight_label="Your reset code",
        highlight_value=code,
        plain_text=f"Your DineBook {role_name.lower()} password reset code is {code}. It expires in 2 minutes.",
        error_detail="We couldn’t send the reset email. Please try again.",
    )


@router.post("/{portal_role}/forgot-password")
def request_portal_password_reset(
    portal_role: PortalRole,
    payload: RecoveryEmailRequest,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Send a password reset code to a staff account if it exists, without revealing whether it does."""
    role = ROLE_MAP[portal_role]
    email = str(payload.email).strip().lower()
    account = db.query(User).filter(User.email == email, User.role == role).first()
    response = {"message": "If an account exists, a password reset code has been sent."}

    if account is None or (role == UserRole.CHEF and account.chef_invite_expires_at is not None):
        return response

    code = f"{secrets.randbelow(1_000_000):06d}"
    verification = db.query(EmailVerificationCode).filter(EmailVerificationCode.email == email).first()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=2)
    if verification is None:
        verification = EmailVerificationCode(email=email, code_hash=hash_password(code), expires_at=expires_at)
        db.add(verification)
    else:
        verification.code_hash = hash_password(code)
        verification.expires_at = expires_at
    try:
        db.flush()
        send_portal_reset_email(email, code, portal_role)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    return response


@router.post("/{portal_role}/reset-password")
def reset_portal_password(
    portal_role: PortalRole,
    payload: RecoveryResetRequest,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Reset a staff account's password using an emailed code."""
    role = ROLE_MAP[portal_role]
    email = str(payload.email).strip().lower()
    account = db.query(User).filter(User.email == email, User.role == role).first()
    verification = db.query(EmailVerificationCode).filter(EmailVerificationCode.email == email).first()
    now = datetime.now(timezone.utc)
    if account is None or verification is None or verification_code_expired(verification.expires_at, now):
        raise HTTPException(status_code=400, detail="That reset code has expired. Request a new code.")

    if role == UserRole.CHEF and account.chef_invite_expires_at is not None:
        raise HTTPException(status_code=400, detail="That reset code is invalid or has expired.")

    if not verify_secret(payload.code, verification.code_hash):
        raise HTTPException(status_code=400, detail="That reset code is incorrect.")
    account.password_hash = hash_password(payload.new_password)
    account.password_changed_at = datetime.now(timezone.utc)
    account.must_change_password = False
    db.delete(verification)
    db.commit()
    return {"message": "Your password has been reset. You can now sign in."}
