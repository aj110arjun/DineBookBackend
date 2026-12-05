"""Restaurant-manager campaign management, scoped to the manager's own restaurant.

Managers never see platform-wide or other restaurants' campaigns here: every
lookup filters by their restaurant and returns 404 otherwise.
"""

import uuid
from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.models.campaigns import CampaignStatus
from app.models.user import User
from app.routers.auth.manager_auth import current_manager
from app.schemas.campaigns import CampaignCreate, CampaignManaged, CampaignManagedPage, CampaignUpdate
from app.services import promotional_campaigns as campaigns

router = APIRouter(prefix="/api/manager/campaigns", tags=["manager campaigns"])


@router.get("", response_model=CampaignManagedPage)
def list_campaigns(
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
    status_filter: CampaignStatus | None = Query(None, alias="status"),
    search: str = Query("", max_length=120),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> dict:
    """List the manager's campaigns."""
    return campaigns.list_managed_campaigns(
        db,
        campaigns.manager_scope(db, manager),
        status=status_filter,
        restaurant_id=None,
        scope_filter="ALL",
        search=search,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=CampaignManaged, status_code=status.HTTP_201_CREATED)
def create_campaign(
    payload: CampaignCreate, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Create a campaign for the manager's restaurant."""
    return campaigns.create_campaign(db, campaigns.manager_scope(db, manager), payload)


@router.get("/{campaign_id}", response_model=CampaignManaged)
def get_campaign(
    campaign_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Return one of the manager's campaigns."""
    return campaigns.managed_campaign(db, campaigns.manager_scope(db, manager), campaign_id)


@router.patch("/{campaign_id}", response_model=CampaignManaged)
def update_campaign(
    campaign_id: uuid.UUID,
    payload: CampaignUpdate,
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Update one of the manager's campaigns."""
    return campaigns.update_campaign(db, campaigns.manager_scope(db, manager), campaign_id, payload)


@router.delete("/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_campaign(
    campaign_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> Response:
    """Delete one of the manager's campaigns."""
    campaigns.delete_campaign(db, campaigns.manager_scope(db, manager), campaign_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{campaign_id}/banner", response_model=CampaignManaged)
def upload_banner(
    campaign_id: uuid.UUID,
    image: UploadFile = File(...),
    manager: User = Depends(current_manager),
    db: Session = Depends(get_db),
) -> dict:
    """Upload or replace a campaign's banner image."""
    return campaigns.replace_banner(db, campaigns.manager_scope(db, manager), campaign_id, image)


@router.delete("/{campaign_id}/banner", response_model=CampaignManaged)
def remove_banner(
    campaign_id: uuid.UUID, manager: User = Depends(current_manager), db: Session = Depends(get_db)
) -> dict:
    """Remove a campaign's banner image."""
    return campaigns.remove_banner(db, campaigns.manager_scope(db, manager), campaign_id)
