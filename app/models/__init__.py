"""Import every model so SQLAlchemy and Alembic see the complete schema."""

from app.models.restaurant import Restaurant, RestaurantStatus
from app.models.restaurant_document import (
    RestaurantDocument,
    RestaurantDocumentType,
)
from app.models.restaurant_hours import RestaurantHours, RestaurantHoursException
from app.models.menu import Category, Food, FoodImage, FoodVariant
from app.models.user import AccountStatus, EmailVerificationCode, User, UserRole
from app.models.dining import DiningTable, Floor, FloorZone, RestaurantFloor
from app.models.reservation import Reservation, ReservationTable
from app.models.booking import BookingSession
from app.models.seating import (
    CapacityEvent,
    QueuePromotion,
    ReservationStatusEvent,
    RestaurantReservationPolicy,
    TableQueueEntry,
)
from app.models.wallet import WalletAccount, WalletTopUp, WalletTransaction, WalletTransfer
from app.models.orders import FoodOrder
from app.models.offers import (
    FoodOrderOffer,
    OfferEligibleFood,
    OfferEligibleCategory,
    OfferRedemption,
)
from app.models.campaigns import CampaignStatus, CampaignType, PromotionalCampaign
from app.models.realtime import RealtimeEvent, WebhookReceipt
from app.models.reviews import Review, ReviewFlag, ReviewReply, ReviewModerationEvent
from app.models.notifications import Notification, NotificationPreference
from app.models.revenue import PlatformCommission, PlatformCommissionPayout, PlatformRevenueSettings
from app.models.restaurant_staff import RestaurantStaff
from app.models.rate_limit import RateLimitBucket
from app.models.customer_settings import CustomerSettings
from app.models.customer_ai import CustomerAIConversation, CustomerAITurn, CustomerAIMessage, CustomerAIKnowledge

__all__ = [
    "CampaignStatus",
    "CampaignType",
    "PromotionalCampaign",
    "CustomerAIConversation",
    "CustomerAITurn",
    "CustomerAIMessage",
    "CustomerAIKnowledge",
    "CustomerSettings",
    "AccountStatus",
    "EmailVerificationCode",
    "Restaurant",
    "RestaurantStatus",
    "RestaurantStaff",
    "RateLimitBucket",
    "RestaurantDocument",
    "RestaurantDocumentType",
    "RestaurantHours",
    "RestaurantHoursException",
    "Category",
    "Food",
    "FoodImage",
    "FoodVariant",
    "Floor",
    "RestaurantFloor",
    "FloorZone",
    "DiningTable",
    "Reservation",
    "ReservationTable",
    "BookingSession",
    "CapacityEvent",
    "QueuePromotion",
    "ReservationStatusEvent",
    "RestaurantReservationPolicy",
    "TableQueueEntry",
    "WalletAccount",
    "WalletTopUp",
    "WalletTransaction",
    "WalletTransfer",
    "FoodOrder",
    "FoodOrderOffer",
    "OfferEligibleFood",
    "OfferEligibleCategory",
    "OfferRedemption",
    "RealtimeEvent",
    "WebhookReceipt",
    "Review",
    "ReviewFlag",
    "ReviewReply",
    "ReviewModerationEvent",
    "Notification",
    "NotificationPreference",
    "PlatformRevenueSettings",
    "PlatformCommission",
    "PlatformCommissionPayout",
    "User",
    "UserRole",
]
