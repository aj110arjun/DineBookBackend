"""Controlled provisioning for administrator accounts.

This module deliberately has no HTTP route: administrator creation is an
operator action and public registration must never be able to select ADMIN.
"""

from dataclasses import dataclass

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.models.user import AccountStatus, User, UserRole
from app.schemas.customer import CustomerRegisterRequest


class AdminEmailAlreadyInUseError(Exception):
    """Raised when an email belongs to an account with a different role."""


@dataclass(frozen=True)
class AdminProvisionResult:
    """The provisioned administrator and whether the account was newly created."""

    admin: User
    created: bool


def create_admin_account(
    db: Session,
    *,
    name: str,
    email: str,
    password: str,
) -> AdminProvisionResult:
    """Create one active ADMIN account, without changing an existing account.

    The customer registration schema supplies the application's established
    name, email, and password policy.  Password input is immediately hashed
    and is never included in a return value or log message.
    """
    validated = CustomerRegisterRequest(
        name=name,
        email=email,
        password=password,
        confirm_password=password,
    )
    existing = db.query(User).filter(User.email == validated.email).first()
    if existing is not None:
        if existing.role == UserRole.ADMIN:
            return AdminProvisionResult(admin=existing, created=False)
        raise AdminEmailAlreadyInUseError("An account with that email already exists.")

    admin = User(
        name=validated.name,
        email=validated.email,
        password_hash=hash_password(validated.password),
        role=UserRole.ADMIN,
        status=AccountStatus.ACTIVE,
        is_active=True,
        email_verified=True,
    )
    db.add(admin)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        # The unique email index also protects the race between two operators.
        existing = db.query(User).filter(User.email == validated.email).first()
        if existing is not None and existing.role == UserRole.ADMIN:
            return AdminProvisionResult(admin=existing, created=False)
        raise AdminEmailAlreadyInUseError("An account with that email already exists.") from exc
    db.refresh(admin)
    return AdminProvisionResult(admin=admin, created=True)
