"""Chef sign-in, first-login password change, session, menu and sign-out."""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.core.security import create_access_token, verify_secret, validate_new_password
from app.db.database import get_db
from app.dependencies.auth import ACCESS_COOKIE, current_chef  # noqa: F401 - re-exported
from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.menu import Category, Food
from app.models.user import AccountStatus, User, UserRole
from app.services.password_change import save_password


router = APIRouter(prefix="/api/auth/chef", tags=["chef authentication"])
session_router = APIRouter(tags=["chef sessions"])


class ChefLoginRequest(BaseModel):
    """Request body for chef sign-in."""

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class ChefChangePasswordRequest(BaseModel):
    """Request body for a chef password change, with confirmation check."""

    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=8, max_length=128)
    current_password: str | None = Field(default=None, min_length=1, max_length=128)
    confirm_password: str | None = Field(default=None, min_length=8, max_length=128)

    _password_policy = field_validator("password")(validate_new_password)

    @model_validator(mode="after")
    def passwords_match(self):
        if self.confirm_password is not None and self.password != self.confirm_password:
            raise ValueError("Passwords do not match.")
        return self


def chef_profile(chef: User, db: Session | None = None) -> dict:
    """Return the chef's profile together with their restaurant."""
    restaurant = None
    if db is not None and chef.manager_id is not None:
        restaurant = db.query(Restaurant.name).filter(Restaurant.manager_id == chef.manager_id).scalar()
    return {
        "id": str(chef.id),
        "name": chef.name,
        "email": chef.email,
        "phone": chef.phone,
        "avatar_url": chef.avatar_url,
        "role": chef.role.value,
        "status": chef.status.value,
        "restaurant_name": restaurant,
        "must_change_password": chef.must_change_password,
    }


@router.post("/login", response_model=dict)
def login_chef(
    payload: ChefLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    """Sign in a chef, set the session cookie and report whether a password change is required."""
    email = str(payload.email).strip().lower()
    chef = db.query(User).filter(User.email == email, User.role == UserRole.CHEF).with_for_update().first()

    if chef is None or not verify_secret(payload.password, chef.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    if chef.status == AccountStatus.PENDING:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your chef account is waiting for approval.",
        )
    if chef.status == AccountStatus.REJECTED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your chef account has been rejected.",
        )
    if chef.status != AccountStatus.ACTIVE or not chef.is_active or not chef.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your chef account is not active.",
        )

    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == chef.manager_id).first()
    if restaurant is not None and restaurant.status == RestaurantStatus.SUSPENDED:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This restaurant has been suspended.")

    if chef.chef_invite_expired:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your chef invitation has expired. Ask your manager to resend it.",
        )

    if chef.chef_invite_expires_at is not None:
        chef.chef_invite_expires_at = None
        db.commit()

    token, _ = create_access_token(str(chef.id))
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
        "message": "Chef signed in successfully.",
        "user": chef_profile(chef, db),
        "must_change_password": chef.must_change_password,
    }


@router.post("/change-password", response_model=dict)
def change_chef_password(
    payload: ChefChangePasswordRequest,
    response: Response,
    chef: User = Depends(current_chef),
    db: Session = Depends(get_db),
) -> dict:
    """Change a chef's password; the current password is required except on the first sign-in."""
    if not chef.must_change_password and (
        not payload.current_password or not verify_secret(payload.current_password, chef.password_hash)
    ):
        raise HTTPException(status_code=400, detail="Enter your current password to change it.")
    if verify_secret(payload.password, chef.password_hash):
        raise HTTPException(status_code=422, detail="Choose a password different from your current password.")
    chef.must_change_password = False
    return save_password(db, chef, payload.password, response)


@session_router.get("/api/chef/me", response_model=dict)
def get_current_chef(chef: User = Depends(current_chef), db: Session = Depends(get_db)) -> dict:
    """Return the signed-in chef's profile."""
    return chef_profile(chef, db)


@session_router.get("/api/chef/menu", response_model=list[dict])
def get_chef_menu(chef: User = Depends(current_chef), db: Session = Depends(get_db)) -> list[dict]:
    """Return the menu of the chef's restaurant."""
    restaurant = db.query(Restaurant).filter(Restaurant.manager_id == chef.manager_id).first()
    if restaurant is None:
        return []

    categories = (
        db.query(Category)
        .options(
            selectinload(Category.foods).selectinload(Food.variants),
            selectinload(Category.foods).selectinload(Food.image),
        )
        .filter(
            Category.restaurant_id == restaurant.id,
            Category.is_active.is_(True),
            Category.deleted_at.is_(None),
        )
        .order_by(Category.display_order, Category.name)
        .all()
    )
    return [
        {
            "id": str(category.id),
            "name": category.name,
            "foods": [
                {
                    "id": str(food.id),
                    "name": food.name,
                    "description": food.description,
                    "is_available": food.is_available,
                    "restaurant_name": restaurant.name,
                    "image_url": food.image.image_url if food.image else None,
                    "variants": [
                        {
                            "id": str(variant.id),
                            "name": variant.name,
                            "price": float(variant.price),
                            "is_available": variant.is_available,
                        }
                        for variant in food.variants
                        if variant.deleted_at is None
                    ],
                }
                for food in category.foods
                if food.deleted_at is None
            ],
        }
        for category in categories
    ]


@router.post("/logout", response_model=dict)
def logout_chef(response: Response) -> dict[str, str]:
    """Sign out the chef by clearing the session cookie."""
    response.delete_cookie(
        key=ACCESS_COOKIE,
        path="/",
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
    )
    return {"message": "Chef signed out successfully."}
