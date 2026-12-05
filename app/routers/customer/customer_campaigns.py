"""Customer-portal promotional campaigns.

``public_router``: anonymous-safe listing/detail (the landing page shows offers
to signed-out visitors too). ``customer_router``: signed-in discount preview.
Every response carries ``server_time`` so the browser countdown is anchored to
the server clock rather than the device clock.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.models.user import User
from app.routers.auth.customer_auth import current_customer
from app.schemas.campaigns import CampaignDetail, CampaignPage, CampaignQuote, CampaignQuoteRequest
from app.services import promotional_campaigns as campaigns

public_router = APIRouter(prefix="/api/customer/campaigns", tags=["campaigns"])
customer_router = APIRouter(prefix="/api/customer/campaigns", tags=["campaigns"])


@public_router.get("", response_model=CampaignPage)
def list_campaigns(
    db: Session = Depends(get_db),
    status: Literal["ACTIVE", "UPCOMING", "CURRENT"] = Query("CURRENT"),
    restaurant_id: uuid.UUID | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(12, ge=1, le=50),
) -> dict:
    """List campaigns visible to customers, optionally filtered by status and restaurant."""
    return campaigns.list_visible_campaigns(
        db, state=status, restaurant_id=restaurant_id, page=page, page_size=page_size
    )


@public_router.get("/{campaign_id}", response_model=CampaignDetail)
def get_campaign(campaign_id: uuid.UUID, db: Session = Depends(get_db)) -> dict:
    """Return one campaign visible to customers."""
    return campaigns.get_visible_campaign(db, campaign_id)


@customer_router.post("/quote", response_model=CampaignQuote)
def quote_campaign(
    payload: CampaignQuoteRequest,
    customer: User = Depends(current_customer),
    db: Session = Depends(get_db),
) -> dict:
    """Price a booking with a campaign and return the discount and totals."""
    return campaigns.quote_campaign(
        db,
        customer,
        restaurant_id=payload.restaurant_id,
        table_ids=payload.table_ids,
        duration_minutes=payload.duration_minutes,
        campaign_id=payload.campaign_id,
        campaign_code=payload.campaign_code,
    )
