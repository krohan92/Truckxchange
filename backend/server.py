import os
import re
import json
import uuid
import base64
import hashlib
import hmac
import smtplib
import ssl
import logging
import secrets
import time
from collections import defaultdict, deque
from email.message import EmailMessage
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Literal

import jwt
import requests
import stripe
from dateutil import parser as dateparser
from fastapi import FastAPI, APIRouter, HTTPException, Depends, UploadFile, File, Query, Request, BackgroundTasks
from fastapi.responses import Response
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorGridFSBucket
from pydantic import BaseModel, Field, EmailStr
from passlib.context import CryptContext
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

# ------------------------------------------------------------------ config ---
mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

JWT_SECRET = os.environ.get("JWT_SECRET", "")
if len(JWT_SECRET) < 32:
    # Never fall back to a publicly known secret (anyone could forge admin tokens).
    # A random per-process secret is safe but logs everyone out on each restart.
    logging.getLogger("rigrent").error(
        "JWT_SECRET is missing or shorter than 32 characters - using a random temporary secret. "
        "Set a long JWT_SECRET in the environment so logins survive restarts!")
    JWT_SECRET = secrets.token_urlsafe(48)
JWT_ALGO = "HS256"
TOKEN_DAYS = 30
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
MIN_RENTER_AGE = int(os.environ.get("MIN_RENTER_AGE", "21"))
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://truckxchange-frontend.vercel.app")
if STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer = HTTPBearer(auto_error=False)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("rigrent")

# ---------------------------------------------------------------- storage ----
# Files are stored directly in MongoDB via GridFS, so no separate storage
# service or credentials are needed beyond MONGO_URL.
APP_NAME = "rigrent"
fs_bucket = AsyncIOMotorGridFSBucket(db)


async def put_object(path: str, data: bytes, content_type: str) -> dict:
    await fs_bucket.upload_from_stream(path, data, metadata={"content_type": content_type})
    return {"path": path}


async def get_object(path: str):
    cursor = fs_bucket.find({"filename": path}).sort("uploadDate", -1).limit(1)
    docs = await cursor.to_list(length=1)
    if not docs:
        raise FileNotFoundError(path)
    stream = await fs_bucket.open_download_stream(docs[0]["_id"])
    content = await stream.read()
    content_type = (docs[0].get("metadata") or {}).get("content_type", "application/octet-stream")
    return content, content_type


# ------------------------------------------------------------------- app -----
app = FastAPI(title="RigRent API")
api = APIRouter(prefix="/api")

Role = Literal["renter", "owner", "vendor", "admin"]


# ----------------------------------------------------------------- models ----
class RegisterIn(BaseModel):
    name: str
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    role: Role = "renter"


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class VerifyIn(BaseModel):
    doc_type: Literal["license", "insurance"]
    image_base64: str = Field(max_length=12_000_000)  # ~9 MB image


class ListingIn(BaseModel):
    title: str
    kind: Literal["truck", "trailer"]
    category: str  # Semi, Box, Flatbed Truck, Dump Truck (trucks) | Flatbed, Reefer, Dry Van, Lowboy (trailers)
    location: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    # Exact pickup logistics. Kept separate from the public "location" (city/state)
    # shown on browse cards — these are only revealed to a renter once their
    # booking is approved, so a random browser can't see an owner's exact address.
    pickup_address: Optional[str] = ""
    pickup_instructions: Optional[str] = ""
    access_code: Optional[str] = ""
    cancellation_policy: Literal["flexible", "moderate", "strict"] = "moderate"
    price_per_mile: float = Field(gt=0, description="Overage rate charged per mile once included_miles_per_day is used up")
    daily_rate: Optional[float] = 0
    included_miles_per_day: Optional[float] = None
    refuel_fee: Optional[float] = None
    year: Optional[int] = None
    make: Optional[str] = None
    capacity: Optional[str] = None
    mileage: Optional[int] = None
    description: Optional[str] = ""
    photos: List[str] = []
    # Compliance / safety (required so no rig runs out of compliance)
    dot_number: str
    mc_number: Optional[str] = ""
    vin: Optional[str] = ""
    plate: Optional[str] = ""
    insurance_provider: str
    insurance_policy: str
    insurance_expiry: str  # YYYY-MM-DD


class BookingIn(BaseModel):
    listing_id: str
    estimated_miles: int = Field(ge=1)
    start_date: Optional[str] = "TBD"
    end_date: Optional[str] = "TBD"
    load_type: str
    load_weight: Optional[str] = None
    pickup: str
    dropoff: str
    return_same_location: bool = True
    return_location_note: Optional[str] = ""
    notes: Optional[str] = ""


class BookingStatusIn(BaseModel):
    status: Literal["approved", "declined", "active", "completed", "cancelled"]


class BookingReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = ""


class RenterReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = ""


class DisputeIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class DisputeResolveIn(BaseModel):
    resolution: str = Field(min_length=1, max_length=1000)
    charge_amount: float = Field(ge=0)  # admin's final decision on mileage/fuel extras — can be 0, the original estimate, or anything in between


class InspectionIn(BaseModel):
    phase: Literal["before", "after"]
    video_path: str
    odometer: Optional[int] = None
    fuel_level: Optional[Literal["full", "3/4", "1/2", "1/4", "empty"]] = None


class RequestIn(BaseModel):
    title: str
    category: Literal["tow", "repair", "maintenance"]
    location: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    description: Optional[str] = ""


class ServiceAreaIn(BaseModel):
    latitude: float
    longitude: float
    radius_mi: float = Field(gt=0, le=500)


class DriverProfileIn(BaseModel):
    open_to_work: bool = True
    years_experience: Optional[float] = None
    cdl_class: Optional[Literal["A", "B", "C", "None"]] = None
    endorsements: List[str] = []  # official CDL endorsements, e.g. ["Hazmat", "Tanker", "Doubles/Triples"]
    equipment_experience: List[str] = []  # truck/trailer types they've driven, e.g. ["Semi", "Flatbed", "Reefer"]
    availability: Optional[Literal["Full-time", "Part-time", "Local", "Regional", "OTR"]] = None
    bio: Optional[str] = ""
    home_state: Optional[str] = ""
    phone_number: Optional[str] = ""
    resume_path: Optional[str] = ""


class DriverLocationIn(BaseModel):
    latitude: float
    longitude: float


class DriverJobIn(BaseModel):
    title: str
    description: Optional[str] = ""
    location: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    job_type: Literal["Full-time", "Part-time", "Local", "Regional", "OTR"]
    pay: Optional[str] = ""  # free text — "$0.60/mi", "$22/hr", "$70k/yr", etc.
    cdl_class_required: Optional[Literal["A", "B", "C", "None"]] = None
    min_years_experience: Optional[float] = None


class DriverApplicationIn(BaseModel):
    note: Optional[str] = ""


class BidIn(BaseModel):
    price: float
    eta: str
    note: Optional[str] = ""


class AcceptBidIn(BaseModel):
    bid_id: str


class SettingsIn(BaseModel):
    commission_rate: Optional[float] = Field(None, ge=0, le=0.5)
    roadside_commission_rate: Optional[float] = Field(None, ge=0, le=0.5)
    driver_placement_fee: Optional[float] = Field(None, ge=0, le=1000)


class SubscriptionTierIn(BaseModel):
    name: Optional[str] = None
    price: Optional[float] = Field(None, ge=0, le=10000)  # flat monthly price, tiers with a truck_limit
    price_per_truck: Optional[float] = Field(None, ge=0, le=1000)  # per-truck price, uncapped tiers
    truck_limit: Optional[int] = Field(None, ge=1, le=100000)  # None = uncapped


class SubscribeIn(BaseModel):
    tier: Literal["starter", "growth", "enterprise"]


class DriverSeatPriceIn(BaseModel):
    driver_seat_price: float = Field(..., ge=0, le=1000)


class ReviewIn(BaseModel):
    approved: bool  # kept for backward compatibility — True maps to decision="approve", False to "reject"
    decision: Optional[Literal["approve", "reject", "request_resubmission"]] = None
    note: Optional[str] = ""


class MessageIn(BaseModel):
    context_type: Literal["booking", "request", "job"]
    context_id: str
    body: str = Field(min_length=1, max_length=2000)


class DeleteAccountIn(BaseModel):
    password: Optional[str] = None  # not required for accounts created with Sign in with Apple


class ForgotPasswordIn(BaseModel):
    email: EmailStr


class ResetPasswordIn(BaseModel):
    email: EmailStr
    code: str = Field(min_length=6, max_length=6)
    password: str = Field(min_length=8, max_length=128)


class AppleLoginIn(BaseModel):
    identity_token: str = Field(max_length=4000)
    authorization_code: Optional[str] = Field(default=None, max_length=2000)
    full_name: Optional[str] = Field(default=None, max_length=120)
    role: Optional[Literal["renter", "owner", "vendor"]] = None


class PushTokenIn(BaseModel):
    token: str


# --------------------------------------------------------------- helpers -----
def now_iso():
    return datetime.now(timezone.utc).isoformat()


CANCELLATION_POLICIES = {
    "flexible": {
        "label": "Flexible",
        "description": "Full refund if cancelled 24+ hours before pickup. No refund inside 24 hours.",
        "tiers": [(24, 1.0)],  # (hours before start, refund fraction) — first matching tier wins
    },
    "moderate": {
        "label": "Moderate",
        "description": "Full refund 5+ days before pickup, 50% refund 1-5 days before, no refund inside 24 hours.",
        "tiers": [(24 * 5, 1.0), (24, 0.5)],
    },
    "strict": {
        "label": "Strict",
        "description": "Full refund 14+ days before pickup, 50% refund 7-14 days before, no refund inside 7 days.",
        "tiers": [(24 * 14, 1.0), (24 * 7, 0.5)],
    },
}


def haversine_miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two points, in miles. Used to match a
    roadside request against each vendor's own declared service radius —
    something a single Mongo $geoNear can't do since every vendor's radius
    is different."""
    import math
    r = 3958.8  # earth radius in miles
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimated_trip_days(start_date: str, end_date: str) -> int:
    """Best-effort day count between two loosely-formatted dates. Falls back
    to 1 day if either is missing/unparseable, so pricing never breaks."""
    if not start_date or not end_date or start_date == "TBD" or end_date == "TBD":
        return 1
    try:
        s = dateparser.parse(start_date, fuzzy=True, default=datetime.now(timezone.utc))
        e = dateparser.parse(end_date, fuzzy=True, default=datetime.now(timezone.utc))
        days = (e - s).days
        return max(1, days)
    except Exception:
        return 1


def compute_refund_fraction(policy_key: str, start_date: str, has_trip_started: bool) -> float:
    """How much of the payment to refund on cancellation, 0.0-1.0."""
    if has_trip_started:
        return 0.0  # already picked up — cancellation policy no longer applies

    policy = CANCELLATION_POLICIES.get(policy_key, CANCELLATION_POLICIES["moderate"])

    hours_until_start = None
    if start_date and start_date != "TBD":
        try:
            parsed = dateparser.parse(start_date, fuzzy=True, default=datetime.now(timezone.utc))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            hours_until_start = (parsed - datetime.now(timezone.utc)).total_seconds() / 3600
        except Exception:
            hours_until_start = None

    if hours_until_start is None:
        # No parseable date on the booking — can't measure "how close to the
        # trip," so default to a full refund as long as the trip hasn't
        # started yet (fair to the renter given the ambiguity).
        return 1.0

    for threshold_hours, fraction in policy["tiers"]:
        if hours_until_start >= threshold_hours:
            return fraction
    return 0.0


def make_token(uid: str) -> str:
    payload = {
        "sub": uid,
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(days=TOKEN_DAYS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def public_user(u: dict) -> dict:
    return {
        "id": u["id"],
        "name": u["name"],
        "email": u["email"],
        "role": u["role"],
        "has_password": u.get("password_set", True) is not False,
        "license_verified": u.get("license_verified", False),
        "insurance_verified": u.get("insurance_verified", False),
        "license_info": u.get("license_info"),
        "insurance_info": u.get("insurance_info"),
        # Granular status beyond the plain booleans above (kept for backward
        # compatibility — e.g. the booking gate still just checks the bool).
        # "not_submitted" | "pending_review" | "verified" | "rejected" |
        # "expired" | "resubmission_requested".
        "license_status": u.get("license_status", "verified" if u.get("license_verified") else "not_submitted"),
        "insurance_status": u.get("insurance_status", "verified" if u.get("insurance_verified") else "not_submitted"),
        "license_note": u.get("license_note"),
        "insurance_note": u.get("insurance_note"),
        "favorite_listing_ids": u.get("favorite_listing_ids", []),
        "renter_rating": u.get("renter_rating", 0),
        "renter_rating_count": u.get("renter_rating_count", 0),
        "driver_profile": u.get("driver_profile"),
        "subscription_status": u.get("subscription_status", "none"),
        "subscription_tier": u.get("subscription_tier"),
    }


async def get_current_user(cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> dict:
    if cred is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = jwt.decode(cred.credentials, JWT_SECRET, algorithms=[JWT_ALGO])
        uid = payload["sub"]
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    user = await db.users.find_one({"id": uid, "active": True}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    return user


async def get_optional_user(cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> Optional[dict]:
    """Like get_current_user, but never raises — for endpoints (like a
    listing's vehicle history) that are public but show more detail to the
    owner/admin than to an anonymous or renter viewer."""
    if cred is None:
        return None
    try:
        payload = jwt.decode(cred.credentials, JWT_SECRET, algorithms=[JWT_ALGO])
        uid = payload["sub"]
    except Exception:
        return None
    return await db.users.find_one({"id": uid, "active": True}, {"_id": 0})


def require(*roles: str):
    async def dep(user: dict = Depends(get_current_user)):
        if user["role"] not in roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user
    return dep


# ------------------------------------------------------------ rate limiting ---
_RATE: dict = defaultdict(deque)


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate(key: str, limit: int, window_s: int) -> None:
    """Sliding-window limiter (in-memory; fine for one Railway instance)."""
    now = time.monotonic()
    q = _RATE[key]
    while q and now - q[0] > window_s:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait a few minutes and try again.")
    q.append(now)
    if len(_RATE) > 20000:  # keep memory bounded
        for k in [k for k, v in _RATE.items() if not v or now - v[-1] > 3600]:
            _RATE.pop(k, None)


def user_from_token(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])["sub"]
    except Exception:
        return None


# Owner subscriptions are now RigRent's only revenue source from the rental
# side (rental commission is 0% — see create_booking). Starter/Growth are flat
# monthly fees up to a truck limit; Enterprise has no cap and bills per truck
# instead. These are DB-backed (see get_settings) so admins can retune pricing
# without a code deploy — the values below are only the seed/fallback.
DEFAULT_SUBSCRIPTION_TIERS = {
    "starter": {"name": "Starter", "price": 29.99, "truck_limit": 10},
    "growth": {"name": "Growth", "price": 49.99, "truck_limit": 20},
    "enterprise": {"name": "Enterprise", "price_per_truck": 5.00, "truck_limit": None},
}
# What an owner is billed, per month, for each driver currently on their
# roster (i.e. currently hired via the driver-jobs marketplace). This is
# billed to the OWNER's Stripe customer — it has no effect on the driver's
# own ability to use RigRent (browsing/applying to jobs, renting trucks or
# trailers as a renter is unrelated to any owner's subscription or roster).
DEFAULT_DRIVER_SEAT_PRICE = 2.99


async def get_settings() -> dict:
    s = await db.settings.find_one({"id": "global"}, {"_id": 0})
    if not s:
        s = {"id": "global", "commission_rate": 0.05, "roadside_commission_rate": 0.08, "driver_placement_fee": 49.0}
        await db.settings.insert_one(dict(s))
    # Backfill new fields for settings docs created before these existed.
    updates = {}
    if "roadside_commission_rate" not in s:
        updates["roadside_commission_rate"] = 0.08
    if "driver_placement_fee" not in s:
        updates["driver_placement_fee"] = 49.0
    if "subscription_tiers" not in s:
        updates["subscription_tiers"] = DEFAULT_SUBSCRIPTION_TIERS
    else:
        # If an old Starter/Growth/Fleet structure is sitting in the DB from
        # an earlier build, it won't have the right keys/shape for the new
        # Starter/Growth/Enterprise model — patch in whichever tier keys are
        # missing rather than clobbering any admin edits already made to
        # tiers that DO match the new shape.
        tiers = dict(s["subscription_tiers"])
        changed = False
        for key, default in DEFAULT_SUBSCRIPTION_TIERS.items():
            if key not in tiers or not isinstance(tiers[key], dict):
                tiers[key] = default
                changed = True
        for stale_key in list(tiers.keys()):
            if stale_key not in DEFAULT_SUBSCRIPTION_TIERS:
                tiers.pop(stale_key)
                changed = True
        if changed:
            updates["subscription_tiers"] = tiers
    if "driver_seat_price" not in s:
        updates["driver_seat_price"] = DEFAULT_DRIVER_SEAT_PRICE
    if updates:
        await db.settings.update_one({"id": "global"}, {"$set": updates})
        s.update(updates)
    return s


async def active_roster_count(owner_id: str) -> int:
    return await db.roster.count_documents({"owner_id": owner_id, "status": "active"})


async def check_subscription_allows_new_listing(user: dict, settings: dict):
    """Gate: an owner must have an active subscription to list a truck/trailer
    at all, and Starter/Growth are capped at their truck_limit. Enterprise has
    no cap (owners on it are billed per truck instead — see
    sync_enterprise_truck_quantity)."""
    if user["role"] == "admin":
        return
    status = user.get("subscription_status")
    tier_key = user.get("subscription_tier")
    tiers = settings.get("subscription_tiers", DEFAULT_SUBSCRIPTION_TIERS)
    if status != "active" or not tier_key or tier_key not in tiers:
        raise HTTPException(
            status_code=402,
            detail="An active subscription plan is required to list a truck or trailer. Choose a plan to continue.",
        )
    tier = tiers[tier_key]
    limit = tier.get("truck_limit")
    if limit is not None:
        current = await db.listings.count_documents({"owner_id": user["id"], "deleted_at": None})
        if current >= limit:
            raise HTTPException(
                status_code=402,
                detail=f"Your {tier.get('name', tier_key)} plan allows up to {limit} trucks/trailers. Upgrade your plan to list more.",
            )


async def sync_enterprise_truck_quantity(owner: dict):
    """Enterprise owners are billed $/truck via a quantity-based Stripe
    subscription item, so the quantity has to track their live truck count
    any time a listing is added or removed. No-op for anyone not on
    Enterprise, or without a subscription item to update yet."""
    if not STRIPE_SECRET_KEY:
        return
    if owner.get("subscription_tier") != "enterprise" or owner.get("subscription_status") != "active":
        return
    item_id = owner.get("subscription_item_id")
    if not item_id:
        return
    count = await db.listings.count_documents({"owner_id": owner["id"], "deleted_at": None})
    qty = max(count, 1)  # Stripe subscription item quantities must be >= 1

    def _update():
        stripe.SubscriptionItem.modify(item_id, quantity=qty)

    try:
        await run_in_threadpool(_update)
    except Exception as e:
        logger.error(f"failed to sync enterprise truck quantity for {owner['id']}: {e}")


async def sync_driver_seat_quantity(owner_id: str):
    """The $/driver-seat subscription's quantity tracks the owner's live
    active-roster count. Called whenever a driver is hired or removed from
    the roster. No-op if the owner has no driver-seat subscription yet
    (nothing to sync) — that subscription is only created on first hire."""
    if not STRIPE_SECRET_KEY:
        return
    owner = await db.users.find_one({"id": owner_id}, {"_id": 0})
    if not owner:
        return
    item_id = owner.get("driver_subscription_item_id")
    count = await active_roster_count(owner_id)
    if not item_id:
        return  # created lazily by ensure_driver_seat_subscription on first hire
    if count == 0:
        # No drivers left on roster — cancel the subscription outright rather
        # than leaving a $0-ish or 1-minimum quantity sub running.
        sub_id = owner.get("driver_subscription_id")

        def _cancel():
            if sub_id:
                stripe.Subscription.delete(sub_id)

        try:
            await run_in_threadpool(_cancel)
        except Exception as e:
            logger.error(f"failed to cancel driver-seat subscription for {owner_id}: {e}")
        await db.users.update_one(
            {"id": owner_id},
            {"$set": {"driver_subscription_id": None, "driver_subscription_item_id": None}},
        )
        return

    def _update():
        stripe.SubscriptionItem.modify(item_id, quantity=count)

    try:
        await run_in_threadpool(_update)
    except Exception as e:
        logger.error(f"failed to sync driver seat quantity for {owner_id}: {e}")


async def ensure_driver_seat_subscription(owner: dict, settings: dict) -> Optional[dict]:
    """Lazily creates the $/driver-seat recurring subscription the first time
    an owner hires a driver (roster count goes 0 -> 1+). Returns a
    {checkout_url} the owner must complete if they don't have a saved payment
    method on file yet, or None if the existing subscription's quantity was
    simply bumped."""
    if not STRIPE_SECRET_KEY:
        return None
    if owner.get("driver_subscription_item_id"):
        await sync_driver_seat_quantity(owner["id"])
        return None

    seat_price = settings.get("driver_seat_price", DEFAULT_DRIVER_SEAT_PRICE)
    seat_price_cents = int(round(seat_price * 100))
    count = await active_roster_count(owner["id"])
    qty = max(count, 1)

    def _create_session():
        kwargs = dict(
            mode="subscription",
            line_items=[{
                "price_data": {
                    "currency": "usd",
                    "product_data": {"name": "RigRent driver seat"},
                    "unit_amount": seat_price_cents,
                    "recurring": {"interval": "month"},
                },
                "quantity": qty,
            }],
            success_url=f"{FRONTEND_URL}/profile?driver_billing=1",
            cancel_url=f"{FRONTEND_URL}/profile",
            metadata={"purpose": "driver_seats", "owner_id": owner["id"]},
        )
        if owner.get("stripe_customer_id"):
            kwargs["customer"] = owner["stripe_customer_id"]
        return stripe.checkout.Session.create(**kwargs)

    try:
        session = await run_in_threadpool(_create_session)
    except Exception as e:
        logger.error(f"failed to create driver-seat subscription checkout for {owner['id']}: {e}")
        return None
    return {"checkout_url": session.url}


def _send_expo_push(tokens: list, title: str, body: str, data: dict):
    """Blocking call to Expo's push service. Run inside a threadpool."""
    if not tokens:
        return
    messages = [{"to": t, "title": title, "body": body, "data": data or {}, "sound": "default"} for t in tokens]
    try:
        requests.post(
            "https://exp.host/--/api/v2/push/send",
            json=messages,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=15,
        )
    except Exception as e:
        logger.error(f"expo push send failed: {e}")


async def notify(user_id: str, title: str, body: str, ntype: str, data: Optional[dict] = None):
    """Create an in-app notification, and also push it to the user's phone
    if they've registered a device (via POST /push/register)."""
    doc = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "title": title,
        "body": body,
        "type": ntype,
        "data": data or {},
        "read": False,
        "created_at": now_iso(),
    }
    await db.notifications.insert_one(dict(doc))

    recipient = await db.users.find_one({"id": user_id}, {"_id": 0, "push_tokens": 1})
    tokens = (recipient or {}).get("push_tokens") or []
    if tokens:
        await run_in_threadpool(_send_expo_push, tokens, title, body, data or {})


# --------------------------------------------------------- AI verification ---
def _detect_image_type(raw: bytes) -> str:
    """Sniff the real image format; the API rejects a media_type that doesn't match the bytes."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


def _call_claude_vision(system_message: str, instruction: str, image_base64: str, media_type: str = "image/jpeg") -> str:
    """Blocking call to Claude's vision API. Run this inside a threadpool."""
    if not ANTHROPIC_API_KEY:
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": ANTHROPIC_MODEL,
            "max_tokens": 1024,
            "system": system_message,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": media_type, "data": image_base64},
                        },
                        {"type": "text", "text": instruction},
                    ],
                }
            ],
        },
        timeout=60,
    )
    if not resp.ok:
        logger.error(f"Anthropic vision API {resp.status_code}: {resp.text[:500]}")
    resp.raise_for_status()
    data = resp.json()
    return "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")


async def ai_extract(doc_type: str, image_base64: str, media_type: str = "image/jpeg") -> dict:
    """Use Claude vision to read a license or insurance document."""
    system_message = "You extract structured data from identity and insurance documents and return strict JSON only."

    if doc_type == "license":
        instruction = (
            "You are a document verification engine. Read this driver's license image and extract fields. "
            "Respond ONLY with strict JSON, no markdown, with keys: "
            "full_name (string), license_number (string), date_of_birth (string YYYY-MM-DD or null), "
            "expiry_date (string YYYY-MM-DD or null), license_class (string or null), state (string or null), "
            "is_readable (boolean), notes (string). "
            "If the image is not a driver license or unreadable, set is_readable=false."
        )
    else:
        instruction = (
            "You are a document verification engine. Read this vehicle insurance proof image and extract fields. "
            "Respond ONLY with strict JSON, no markdown, with keys: "
            "provider (string), policy_number (string), insured_name (string or null), "
            "expiry_date (string YYYY-MM-DD or null), coverage (string or null), "
            "is_readable (boolean), notes (string). "
            "If the image is not an insurance document or unreadable, set is_readable=false."
        )

    raw = await run_in_threadpool(_call_claude_vision, system_message, instruction, image_base64, media_type)

    text = raw.strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        text = match.group(0)
    data = json.loads(text)
    return data


def compute_expired(expiry_date: Optional[str]) -> Optional[bool]:
    """True/False if the date can be read, None if it can't."""
    if not expiry_date or not str(expiry_date).strip():
        return None
    text = str(expiry_date).strip()
    today = datetime.now(timezone.utc).date()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%m-%d-%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).date() < today
        except ValueError:
            continue
    try:  # e.g. "Mar 5, 2028", "05 MAR 2028"
        return dateparser.parse(text, fuzzy=False).date() < today
    except (ValueError, OverflowError, TypeError):
        return None


# ------------------------------------------------ license rules + barcode ----
def _parse_any_date(text: Optional[str]):
    """Return a date from many formats, or None."""
    if not text or not str(text).strip():
        return None
    t = str(text).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%m-%d-%Y", "%m/%d/%y", "%Y%m%d", "%m%d%Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    try:
        return dateparser.parse(t, fuzzy=False).date()
    except (ValueError, OverflowError, TypeError):
        return None


def _name_tokens(name: Optional[str]) -> List[str]:
    cleaned = re.sub(r"[^a-z\s]", " ", (name or "").lower())
    return [t for t in cleaned.split() if t not in {"jr", "sr", "ii", "iii", "iv"}]


def names_match(license_name: Optional[str], account_name: Optional[str]) -> bool:
    """Loose match: the license last name must appear in the account name, and the
    first name (or its initial) must too. Handles 'LAST, FIRST' and 'FIRST MIDDLE LAST'."""
    if not license_name or not account_name:
        return False
    raw = license_name.strip()
    if "," in raw:
        last_part, _, first_part = raw.partition(",")
        last_tokens, first_tokens = _name_tokens(last_part), _name_tokens(first_part)
    else:
        toks = _name_tokens(raw)
        if len(toks) < 2:
            return False
        first_tokens, last_tokens = toks[:1], toks[-1:]
    acct = _name_tokens(account_name)
    if not first_tokens or not last_tokens or not acct:
        return False
    last_ok = any(t in acct for t in last_tokens)
    first_ok = any(t in acct or any(a.startswith(t[0]) and len(a) == 1 for a in acct) for t in first_tokens[:1])
    return last_ok and first_ok


def evaluate_license(info: dict, account_name: str) -> dict:
    """Apply the license rules. info keys: readable, full_name, expiry_date, date_of_birth.
    Returns {passed, status, expired, note}."""
    today = datetime.now(timezone.utc).date()
    if not info.get("readable"):
        return {"passed": False, "status": "rejected", "expired": None,
                "note": "We couldn't read this license. Retake a clear, well-lit photo, or scan the barcode on the back."}
    exp = _parse_any_date(info.get("expiry_date"))
    if exp is None:
        return {"passed": False, "status": "pending_review", "expired": None,
                "note": "We couldn't read the expiry date, so this license was sent for manual review."}
    if exp < today:
        return {"passed": False, "status": "expired", "expired": True,
                "note": f"This license expired on {exp.isoformat()}. Please add a current, valid license."}
    dob = _parse_any_date(info.get("date_of_birth"))
    if dob is not None:
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        if age < MIN_RENTER_AGE:
            return {"passed": False, "status": "rejected", "expired": False,
                    "note": f"You must be at least {MIN_RENTER_AGE} years old to rent."}
    if not names_match(info.get("full_name"), account_name):
        return {"passed": False, "status": "rejected", "expired": False,
                "note": f"The name on the license ({info.get('full_name') or 'unreadable'}) doesn't match your account name ({account_name}). "
                        "Update your name in Profile to match your license, then try again."}
    return {"passed": True, "status": "verified", "expired": False, "note": None}


_AAMVA_FIELDS = {"DAQ", "DCS", "DAC", "DAD", "DCT", "DAA", "DBA", "DBB", "DAJ", "DCA", "DCG"}


def parse_aamva(raw: str) -> dict:
    """Parse the PDF417 barcode on the back of a US/Canadian driver license (AAMVA)."""
    fields: dict = {}
    for token in re.split(r"[\r\n\x1e]+", raw or ""):
        token = token.strip()
        # the first data element shares a line with the header: '...0015DLDAQ12345'
        if token[:3] not in _AAMVA_FIELDS:
            m = re.search(r"(?:DL|ID)((?:" + "|".join(_AAMVA_FIELDS) + r").*)$", token)
            if m:
                token = m.group(1)
        if len(token) > 3 and token[:3] in _AAMVA_FIELDS:
            fields.setdefault(token[:3], token[3:].strip())

    def to_date(v: Optional[str]) -> Optional[str]:
        if not v or not v.isdigit() or len(v) != 8:
            return None
        canada = fields.get("DCG", "").upper() == "CAN"
        fmts = ("%Y%m%d", "%m%d%Y") if (canada or int(v[:4]) > 1900) else ("%m%d%Y", "%Y%m%d")
        for fmt in fmts:
            try:
                return datetime.strptime(v, fmt).date().isoformat()
            except ValueError:
                continue
        return None

    first, last = fields.get("DAC"), fields.get("DCS")
    if not (first and last) and fields.get("DAA"):
        parts = [p.strip() for p in fields["DAA"].split(",")]
        last, first = parts[0], (parts[1] if len(parts) > 1 else "")
    if not first and fields.get("DCT"):
        first = fields["DCT"].split(",")[0].strip()
    full_name = f"{(first or '').title()} {(last or '').title()}".strip() or None
    number = fields.get("DAQ")
    return {
        "full_name": full_name,
        "license_number": number,
        "date_of_birth": to_date(fields.get("DBB")),
        "expiry_date": to_date(fields.get("DBA")),
        "license_class": fields.get("DCA"),
        "state": fields.get("DAJ"),
        "is_readable": bool(full_name and number and to_date(fields.get("DBA"))),
        "notes": "Read from the barcode on the license.",
    }



# =============================================================== AUTH =========
@api.get("/")
async def root():
    return {"message": "RigRent API", "status": "ok"}


@api.post("/auth/register")
async def register(data: RegisterIn, request: Request):
    check_rate(f"register:{client_ip(request)}", 10, 3600)
    email = data.email.lower().strip()
    exists = await db.users.find_one({"email": email})
    if exists:
        raise HTTPException(status_code=409, detail="Account with this email already exists")
    role = data.role if data.role != "admin" else "renter"
    user = {
        "id": str(uuid.uuid4()),
        "name": data.name.strip(),
        "email": email,
        "password_hash": pwd_context.hash(data.password),
        "role": role,
        "active": True,
        "license_verified": False,
        "insurance_verified": False,
        "license_info": None,
        "insurance_info": None,
        "license_status": "not_submitted",
        "insurance_status": "not_submitted",
        "license_note": None,
        "insurance_note": None,
        "created_at": now_iso(),
    }
    await db.users.insert_one(dict(user))
    return {"token": make_token(user["id"]), "user": public_user(user)}


@api.post("/auth/login")
async def login(data: LoginIn, request: Request):
    email = data.email.lower().strip()
    check_rate(f"login:ip:{client_ip(request)}", 30, 600)
    check_rate(f"login:email:{email}", 10, 600)
    user = await db.users.find_one({"email": email, "active": True})
    dummy = "$2b$12$" + "x" * 53
    valid = pwd_context.verify(data.password, user["password_hash"] if user else dummy)
    if not user or not valid:
        raise HTTPException(status_code=401, detail="Incorrect email or password")
    return {"token": make_token(user["id"]), "user": public_user(user)}


# ------------------------------------------------ forgot password + email ----
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
MAIL_FROM = os.environ.get("MAIL_FROM", "") or SMTP_USER
# Web-API senders (HTTPS) - use one of these when the host blocks SMTP, as Railway does.
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
RESET_CODE_MINUTES = 15
RESET_MAX_ATTEMPTS = 5


def email_configured() -> bool:
    return bool(MAIL_FROM and (BREVO_API_KEY or RESEND_API_KEY or SMTP_HOST))


def _send_via_api(to: str, subject: str, body: str) -> None:
    if BREVO_API_KEY:
        resp = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": BREVO_API_KEY, "accept": "application/json", "content-type": "application/json"},
            json={"sender": {"name": "RigRent", "email": MAIL_FROM}, "to": [{"email": to}],
                  "subject": subject, "textContent": body},
            timeout=15,
        )
    else:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "content-type": "application/json"},
            json={"from": f"RigRent <{MAIL_FROM}>", "to": [to], "subject": subject, "text": body},
            timeout=15,
        )
    if resp.status_code >= 300:
        raise RuntimeError(f"email API {resp.status_code}: {resp.text[:300]}")


def _send_email_blocking(to: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"] = f"RigRent <{MAIL_FROM}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=12) as srv:
            if SMTP_USER:
                srv.login(SMTP_USER, SMTP_PASSWORD)
            srv.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=12) as srv:
            srv.starttls(context=ctx)
            if SMTP_USER:
                srv.login(SMTP_USER, SMTP_PASSWORD)
            srv.send_message(msg)


async def send_email(to: str, subject: str, body: str) -> bool:
    if not email_configured():
        logger.error("Email is not configured (set MAIL_FROM plus BREVO_API_KEY, RESEND_API_KEY or SMTP_*)")
        return False
    try:
        if BREVO_API_KEY or RESEND_API_KEY:
            await run_in_threadpool(_send_via_api, to, subject, body)
        else:
            await run_in_threadpool(_send_email_blocking, to, subject, body)
        return True
    except Exception as e:
        logger.error(f"send_email failed: {e}")
        return False


def _reset_code_hash(user_id: str, code: str) -> str:
    return hmac.new(JWT_SECRET.encode(), f"{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


@api.post("/auth/forgot-password")
async def forgot_password(data: ForgotPasswordIn, request: Request, background: BackgroundTasks):
    """Emails a 6-digit code. Always answers the same way so it can't be used
    to find out which emails have accounts."""
    email = data.email.lower().strip()
    check_rate(f"forgot:ip:{client_ip(request)}", 10, 3600)
    check_rate(f"forgot:email:{email}", 3, 3600)
    user = await db.users.find_one({"email": email, "active": True})
    if user:
        code = f"{secrets.randbelow(1_000_000):06d}"
        await db.password_resets.delete_many({"user_id": user["id"]})
        await db.password_resets.insert_one({
            "user_id": user["id"],
            "code_hash": _reset_code_hash(user["id"], code),
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=RESET_CODE_MINUTES)).isoformat(),
            "attempts": 0,
        })
        # Send after replying, so a slow mail server never makes the app wait.
        background.add_task(
            send_email,
            email,
            "Your RigRent password reset code",
            f"Your RigRent password reset code is {code}.\n\n"
            f"It expires in {RESET_CODE_MINUTES} minutes. If you didn't ask to reset your password, "
            "you can ignore this email - your password has not changed.",
        )
    return {"ok": True, "message": "If an account exists for that email, we've sent a 6-digit code."}


@api.post("/auth/reset-password")
async def reset_password(data: ResetPasswordIn, request: Request):
    email = data.email.lower().strip()
    check_rate(f"reset:ip:{client_ip(request)}", 20, 3600)
    bad = HTTPException(status_code=400, detail="That code is incorrect or has expired. Request a new one.")
    user = await db.users.find_one({"email": email, "active": True})
    if not user:
        raise bad
    rec = await db.password_resets.find_one({"user_id": user["id"]})
    if not rec:
        raise bad
    if datetime.fromisoformat(rec["expires_at"]) < datetime.now(timezone.utc) or rec.get("attempts", 0) >= RESET_MAX_ATTEMPTS:
        await db.password_resets.delete_many({"user_id": user["id"]})
        raise bad
    if not hmac.compare_digest(rec["code_hash"], _reset_code_hash(user["id"], data.code)):
        await db.password_resets.update_one({"user_id": user["id"]}, {"$inc": {"attempts": 1}})
        raise bad
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"password_hash": pwd_context.hash(data.password), "password_set": True, "password_changed_at": now_iso()}},
    )
    await db.password_resets.delete_many({"user_id": user["id"]})
    return {"ok": True}


# ----------------------------------------------------- Sign in with Apple -----
APPLE_BUNDLE_ID = os.environ.get("APPLE_BUNDLE_ID", "com.rigrent.app")
APPLE_TEAM_ID = os.environ.get("APPLE_TEAM_ID", "")
APPLE_KEY_ID = os.environ.get("APPLE_KEY_ID", "")
APPLE_PRIVATE_KEY = os.environ.get("APPLE_PRIVATE_KEY", "").replace("\\n", "\n")
_apple_jwks = None


def _verify_apple_token(identity_token: str) -> dict:
    """Check Apple's signature, audience (our app) and issuer. Raises on any failure."""
    global _apple_jwks
    if _apple_jwks is None:
        _apple_jwks = jwt.PyJWKClient("https://appleid.apple.com/auth/keys")
    key = _apple_jwks.get_signing_key_from_jwt(identity_token).key
    return jwt.decode(
        identity_token, key, algorithms=["RS256"],
        audience=APPLE_BUNDLE_ID, issuer="https://appleid.apple.com",
    )


def apple_revoke_configured() -> bool:
    return bool(APPLE_TEAM_ID and APPLE_KEY_ID and APPLE_PRIVATE_KEY)


def _apple_client_secret() -> str:
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"iss": APPLE_TEAM_ID, "iat": now, "exp": now + timedelta(minutes=10),
         "aud": "https://appleid.apple.com", "sub": APPLE_BUNDLE_ID},
        APPLE_PRIVATE_KEY, algorithm="ES256", headers={"kid": APPLE_KEY_ID},
    )


def _apple_token_call(path: str, data: dict) -> dict:
    resp = requests.post(f"https://appleid.apple.com/auth/{path}",
                         data={"client_id": APPLE_BUNDLE_ID, "client_secret": _apple_client_secret(), **data}, timeout=20)
    resp.raise_for_status()
    return resp.json() if resp.content else {}


async def apple_exchange_code(code: str) -> Optional[str]:
    """Trade the one-time authorization code for a refresh token (needed later to revoke)."""
    if not apple_revoke_configured():
        return None
    try:
        out = await run_in_threadpool(_apple_token_call, "token", {"grant_type": "authorization_code", "code": code})
        return out.get("refresh_token")
    except Exception as e:
        logger.error(f"apple code exchange failed: {e}")
        return None


async def apple_revoke(refresh_token: Optional[str]) -> None:
    """Apple requires revoking Sign in with Apple tokens when an account is deleted."""
    if not refresh_token or not apple_revoke_configured():
        return
    try:
        await run_in_threadpool(_apple_token_call, "revoke", {"token": refresh_token, "token_type_hint": "refresh_token"})
    except Exception as e:
        logger.error(f"apple revoke failed: {e}")


@api.post("/auth/apple")
async def apple_login(data: AppleLoginIn, request: Request):
    check_rate(f"apple:{client_ip(request)}", 30, 600)
    try:
        claims = await run_in_threadpool(_verify_apple_token, data.identity_token)
    except Exception as e:
        logger.error(f"apple token rejected: {e}")
        raise HTTPException(status_code=401, detail="Apple sign-in couldn't be verified. Please try again.")
    sub = claims["sub"]
    email = (claims.get("email") or "").lower().strip()
    email_verified = str(claims.get("email_verified", "")).lower() in ("true", "1")

    user = await db.users.find_one({"apple_sub": sub})
    if not user and email and email_verified:
        existing = await db.users.find_one({"email": email})
        if existing:
            if existing.get("role") == "admin":
                raise HTTPException(status_code=403, detail="Administrator accounts must sign in with their password.")
            await db.users.update_one({"id": existing["id"]}, {"$set": {"apple_sub": sub}})
            user = {**existing, "apple_sub": sub}
    if user and not user.get("active", True):
        raise HTTPException(status_code=403, detail="This account is closed.")

    if not user:
        if not data.role:
            raise HTTPException(status_code=409, detail="role_required")
        if not email:
            raise HTTPException(status_code=400, detail="Apple didn't share an email address. Please try again or register with email.")
        user = {
            "id": str(uuid.uuid4()),
            "name": (data.full_name or "").strip() or "Apple user",
            "email": email,
            "password_hash": pwd_context.hash(secrets.token_urlsafe(32)),
            "password_set": False,
            "auth_provider": "apple",
            "apple_sub": sub,
            "role": data.role,
            "active": True,
            "license_verified": False,
            "insurance_verified": False,
            "license_info": None,
            "insurance_info": None,
            "license_status": "not_submitted",
            "insurance_status": "not_submitted",
            "license_note": None,
            "insurance_note": None,
            "created_at": now_iso(),
        }
        await db.users.insert_one(dict(user))

    if data.authorization_code:
        refresh = await apple_exchange_code(data.authorization_code)
        if refresh:
            await db.users.update_one({"id": user["id"]}, {"$set": {"apple_refresh_token": refresh}})
    return {"token": make_token(user["id"]), "user": public_user(user)}



@api.get("/auth/me")
async def me(user: dict = Depends(get_current_user)):
    return public_user(user)


# =========================================================== VERIFICATION =====
@api.post("/verify/document")
async def verify_document(data: VerifyIn, user: dict = Depends(get_current_user)):
    check_rate(f"verify:{user['id']}", 15, 3600)
    media_type = "image/jpeg"
    try:
        raw = base64.b64decode(data.image_base64)
        media_type = _detect_image_type(raw)
        path = f"{APP_NAME}/uploads/{user['id']}/{uuid.uuid4()}.jpg"
        await put_object(path, raw, "image/jpeg")
    except Exception as e:
        logger.error(f"storage upload failed: {e}")
        path = None

    try:
        extracted = await ai_extract(data.doc_type, data.image_base64, media_type)
    except Exception as e:
        logger.error(f"AI extract failed: {e}")
        raise HTTPException(status_code=502, detail="Could not read the document. Please retake a clear photo.")

    readable = bool(extracted.get("is_readable", False))
    expiry = extracted.get("expiry_date")
    expired = compute_expired(expiry)

    if data.doc_type == "license":
        verdict = evaluate_license(
            {"readable": readable, "full_name": extracted.get("full_name"), "expiry_date": expiry,
             "date_of_birth": extracted.get("date_of_birth")},
            user["name"],
        )
        passed, status, expired, note = verdict["passed"], verdict["status"], verdict["expired"], verdict["note"]
    else:
        passed = readable and expired is False
        if passed:
            status, note = "verified", None
        elif expired:
            status, note = "expired", "This insurance document appears to be expired. Please add a current policy."
        elif readable and expired is None:
            status, note = "pending_review", "We couldn't read the expiry date, so this document was sent for manual review."
        else:
            status, note = "rejected", "We couldn't clearly read this document — please retake a clear, well-lit photo."

    return await _record_verification(user, data.doc_type, extracted, passed, status, expired, note, path)


async def _record_verification(user: dict, doc_type: str, extracted: dict, passed: bool, status: str,
                               expired: Optional[bool], note: Optional[str], path: Optional[str]) -> dict:
    record = {
        "id": str(uuid.uuid4()),
        "user_id": user["id"],
        "doc_type": doc_type,
        "storage_path": path,
        "extracted": extracted,
        "expired": expired,
        "status": status,
        "auto_passed": passed,
        "admin_reviewed": False,
        "created_at": now_iso(),
    }
    await db.verifications.insert_one(dict(record))

    prefix = "license" if doc_type == "license" else "insurance"
    # A failed re-upload must not wipe a document that is already verified and still valid.
    already_ok = bool(user.get(f"{prefix}_verified"))
    if passed or not already_ok:
        info = {**extracted, "expired": expired, "status": status}
        await db.users.update_one(
            {"id": user["id"]},
            {"$set": {f"{prefix}_verified": passed, f"{prefix}_info": info,
                      f"{prefix}_status": status, f"{prefix}_note": note}},
        )
    return {"passed": passed, "status": status, "expired": expired, "extracted": extracted, "note": note}


class BarcodeIn(BaseModel):
    barcode: str = Field(min_length=20, max_length=5000)


@api.post("/verify/license-barcode")
async def verify_license_barcode(data: BarcodeIn, user: dict = Depends(get_current_user)):
    """Verify a license from the PDF417 barcode on its back (no AI, no photo)."""
    check_rate(f"verify:{user['id']}", 15, 3600)
    extracted = parse_aamva(data.barcode)
    verdict = evaluate_license(
        {"readable": extracted["is_readable"], "full_name": extracted["full_name"],
         "expiry_date": extracted["expiry_date"], "date_of_birth": extracted["date_of_birth"]},
        user["name"],
    )
    if not extracted["is_readable"]:
        verdict["note"] = "That barcode isn't a driver license. Scan the barcode on the back of your license."
    return await _record_verification(
        user, "license", extracted, verdict["passed"], verdict["status"], verdict["expired"], verdict["note"], None
    )


class ExtractIn(BaseModel):
    image_base64: str = Field(max_length=12_000_000)


@api.post("/extract/insurance")
async def extract_insurance(data: ExtractIn, user: dict = Depends(require("owner", "admin"))):
    """Read an insurance card/declarations page so the listing form can fill itself in.
    Nothing is saved - the owner reviews the values and submits the listing as usual."""
    check_rate(f"extract:{user['id']}", 30, 3600)
    try:
        raw = base64.b64decode(data.image_base64, validate=False)
        media_type = _detect_image_type(raw)
        extracted = await ai_extract("insurance", data.image_base64, media_type)
    except Exception as e:
        logger.error(f"insurance extract failed: {e}")
        raise HTTPException(status_code=502, detail="Could not read the document. Please retake a clear photo.")
    exp = _parse_any_date(extracted.get("expiry_date"))
    return {
        "readable": bool(extracted.get("is_readable", False)),
        "provider": (extracted.get("provider") or "").strip(),
        "policy_number": (extracted.get("policy_number") or "").strip(),
        "expiry_date": exp.isoformat() if exp else "",
        "expired": bool(exp and exp < datetime.now(timezone.utc).date()),
    }


@api.get("/verify/status")
async def verify_status(user: dict = Depends(get_current_user)):
    fresh = await db.users.find_one({"id": user["id"]}, {"_id": 0})
    return {
        "license_verified": fresh.get("license_verified", False),
        "insurance_verified": fresh.get("insurance_verified", False),
        "license_info": fresh.get("license_info"),
        "insurance_info": fresh.get("insurance_info"),
        "license_status": fresh.get("license_status", "verified" if fresh.get("license_verified") else "not_submitted"),
        "insurance_status": fresh.get("insurance_status", "verified" if fresh.get("insurance_verified") else "not_submitted"),
        "license_note": fresh.get("license_note"),
        "insurance_note": fresh.get("insurance_note"),
    }


# ================================================================ UPLOAD ======
MAX_UPLOAD_BYTES = 60 * 1024 * 1024
ALLOWED_UPLOAD_TYPES = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
    "image/heic": "heic", "image/heif": "heif",
    "video/mp4": "mp4", "video/quicktime": "mov", "application/pdf": "pdf",
}


def sniff_upload_type(content: bytes) -> Optional[str]:
    """Identify the real file type from its bytes (never trust the client's claim)."""
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if content[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if content.startswith(b"%PDF"):
        return "application/pdf"
    if content[4:8] == b"ftyp":
        brand = content[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
            return "image/heic"
        if brand == b"qt  ":
            return "video/quicktime"
        return "video/mp4"
    return None


@api.post("/upload")
async def upload(file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    check_rate(f"upload:{user['id']}", 120, 3600)
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File is too large (60 MB max)")
    ctype = sniff_upload_type(content)
    if not ctype:
        raise HTTPException(status_code=400, detail="Unsupported file type. Upload a photo, video or PDF.")
    path = f"{APP_NAME}/uploads/{user['id']}/{uuid.uuid4()}.{ALLOWED_UPLOAD_TYPES[ctype]}"
    try:
        await put_object(path, content, ctype)
    except Exception as e:
        logger.error(f"upload failed: {e}")
        raise HTTPException(status_code=502, detail="Upload failed")
    await db.uploads.insert_one({"id": str(uuid.uuid4()), "path": path, "owner_id": user["id"], "created_at": now_iso()})
    return {"path": path}


@api.get("/vin/{vin}")
async def decode_vin(vin: str):
    """Look up year/make/model from a VIN using NHTSA's free public vPIC API."""
    vin = vin.strip().upper()
    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", vin):
        raise HTTPException(status_code=400, detail="VIN must be 17 letters/numbers (no I, O or Q)")

    def _fetch():
        resp = requests.get(
            f"https://vpic.nhtsa.dot.gov/api/vehicles/decodevinvalues/{vin}",
            params={"format": "json"},
            timeout=20,
        )
        resp.raise_for_status()
        return resp.json()

    try:
        data = await run_in_threadpool(_fetch)
    except Exception as e:
        logger.error(f"VIN decode failed: {e}")
        raise HTTPException(status_code=502, detail="Could not reach VIN decoder. Try again or enter details manually.")

    results = data.get("Results") or []
    row = results[0] if results else {}
    return {
        "vin": vin,
        "year": row.get("ModelYear") or "",
        "make": row.get("Make") or "",
        "model": row.get("Model") or "",
        "body_class": row.get("BodyClass") or "",
        "vehicle_type": row.get("VehicleType") or "",
        "gvwr": row.get("GVWR") or "",
        "error_text": row.get("ErrorText") or "",
    }


@api.get("/files/{path:path}")
async def files(path: str, request: Request, token: Optional[str] = Query(None)):
    # Identity documents (license / insurance photos) are private: only the person
    # who uploaded them or an admin may open them. Everything else uploaded through
    # /upload (rig photos, inspection media) stays viewable by link, as before.
    private = await db.verifications.find_one({"storage_path": path}, {"_id": 0, "user_id": 1})
    if private:
        header = request.headers.get("authorization", "")
        bearer_token = header[7:] if header.lower().startswith("bearer ") else None
        uid = user_from_token(bearer_token or token)
        viewer = await db.users.find_one({"id": uid, "active": True}, {"_id": 0, "id": 1, "role": 1}) if uid else None
        if not viewer or (viewer["id"] != private["user_id"] and viewer["role"] != "admin"):
            raise HTTPException(status_code=404, detail="File not found")
    elif not await db.uploads.find_one({"path": path}):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        content, ctype = await get_object(path)
    except Exception as e:
        logger.error(f"download failed: {e}")
        raise HTTPException(status_code=404, detail="File not found")
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600" if private else "public, max-age=86400"}
    if ctype not in ALLOWED_UPLOAD_TYPES:
        # Old files with an unexpected type are never rendered by the browser.
        ctype = "application/octet-stream"
        headers["Content-Disposition"] = "attachment"
    return Response(content=content, media_type=ctype, headers=headers)


# =============================================================== LISTINGS =====
@api.post("/listings")
async def create_listing(data: ListingIn, user: dict = Depends(require("owner", "admin"))):
    if not data.dot_number.strip() or not data.insurance_provider.strip() or not data.insurance_policy.strip() or not data.insurance_expiry.strip():
        raise HTTPException(status_code=400, detail="DOT number and insurance details are required for compliance.")
    if compute_expired(data.insurance_expiry) is True:
        raise HTTPException(status_code=400, detail="Insurance is expired. Update your policy before listing this rig.")
    settings = await get_settings()
    await check_subscription_allows_new_listing(user, settings)
    listing = {
        "id": str(uuid.uuid4()),
        "owner_id": user["id"],
        "owner_name": user["name"],
        **data.dict(),
        "hidden": False,
        "rating": 0,
        "rating_count": 0,
        "active": True,
        "deleted_at": None,
        "created_at": now_iso(),
    }
    # GeoJSON point for $geoNear "near me" search, alongside the plain lat/lng.
    if data.latitude is not None and data.longitude is not None:
        listing["geo"] = {"type": "Point", "coordinates": [data.longitude, data.latitude]}
    await db.listings.insert_one(dict(listing))
    if user["role"] == "owner":
        await sync_enterprise_truck_quantity(user)
    listing.pop("_id", None)
    return listing


# ======================================================= BULK LISTING IMPORT ===
BULK_MAX_ROWS = 200
BULK_MAX_BYTES = 2 * 1024 * 1024
TRUCK_CATEGORIES = ["Sleeper", "Day Cab", "Semi", "Box", "Flatbed Truck", "Dump Truck", "Tow Truck", "Cab & Chassis"]
TRAILER_CATEGORIES = ["Flatbed", "Reefer", "Dry Van", "Lowboy"]
BULK_COLUMNS = [
    "title", "kind", "category", "location", "price_per_mile", "daily_rate",
    "included_miles_per_day", "year", "make", "capacity", "mileage", "description",
    "dot_number", "mc_number", "vin", "plate",
    "insurance_provider", "insurance_policy", "insurance_expiry",
    "pickup_address", "pickup_instructions", "access_code", "cancellation_policy", "photo_url",
]
BULK_TEMPLATE_ROWS = [
    ["2022 Freightliner Cascadia", "truck", "Semi", "Dallas, TX", "2.20", "320", "250", "2022", "Freightliner", "80,000 lb GVWR", "45000", "Sleeper cab, APU equipped.", "1234567", "MC-123456", "1FUJGHDV0NLAA1234", "TX-ABC123", "Progressive Commercial", "POL-100200", "2027-06-30", "", "", "", "moderate", ""],
    ["53ft Reefer Trailer", "trailer", "Reefer", "Atlanta, GA", "1.40", "145", "", "2021", "Utility", "44,000 lb", "", "Carrier reefer unit.", "1234567", "", "", "", "Progressive Commercial", "POL-100201", "2027-06-30", "", "", "", "flexible", ""],
]


def _cell_text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    if hasattr(v, "isoformat") and not isinstance(v, (str, int, float)):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _read_spreadsheet(filename: str, content: bytes) -> list:
    """Returns a list of dict rows keyed by normalised header names."""
    import csv
    import io
    name = (filename or "").lower()
    rows = []
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        try:
            import openpyxl
        except ImportError:
            raise HTTPException(status_code=400, detail="Excel files are not supported on this server yet. Please save as CSV and upload that.")
        try:
            wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            ws = wb.active
            raw = [list(r) for r in ws.iter_rows(values_only=True)]
        except Exception:
            raise HTTPException(status_code=400, detail="Could not read that Excel file.")
    elif name.endswith(".csv") or name.endswith(".txt"):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("latin-1")
        raw = [list(r) for r in csv.reader(io.StringIO(text))]
    else:
        raise HTTPException(status_code=400, detail="Upload a .csv or .xlsx file.")
    raw = [r for r in raw if any(_cell_text(c) for c in r)]
    if not raw:
        raise HTTPException(status_code=400, detail="The file is empty.")
    headers = [re.sub(r"[^a-z0-9]+", "_", _cell_text(h).lower()).strip("_") for h in raw[0]]
    if "title" not in headers:
        raise HTTPException(status_code=400, detail="Header row not found. Start from the template (first row must contain column names like title, kind, category).")
    for r in raw[1:]:
        rows.append({h: _cell_text(r[i]) if i < len(r) else "" for i, h in enumerate(headers) if h})
    return rows


def _num(val, kind=float):
    val = (val or "").replace(",", "").replace("$", "").strip()
    if val == "":
        return None
    n = float(val)
    return int(n) if kind is int else n


def _normalise_date(val: str) -> str:
    val = (val or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(val, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return val


def _validate_bulk_row(row: dict) -> tuple:
    """Returns (listing_fields_dict | None, [error strings])."""
    errs = []
    g = lambda k: (row.get(k) or "").strip()
    for req in ("title", "kind", "category", "location", "dot_number", "insurance_provider", "insurance_policy", "insurance_expiry", "price_per_mile"):
        if not g(req):
            errs.append(f"missing {req}")
    kind = g("kind").lower()
    if g("kind") and kind not in ("truck", "trailer"):
        errs.append("kind must be truck or trailer")
    category = ""
    if kind in ("truck", "trailer") and g("category"):
        allowed = TRUCK_CATEGORIES if kind == "truck" else TRAILER_CATEGORIES
        match = next((c for c in allowed if c.lower() == g("category").lower()), None)
        if not match:
            errs.append(f"category must be one of: {', '.join(allowed)}")
        else:
            category = match
    policy = g("cancellation_policy").lower() or "moderate"
    if policy not in ("flexible", "moderate", "strict"):
        errs.append("cancellation_policy must be flexible, moderate or strict")
    try:
        ppm = _num(g("price_per_mile"))
        if g("price_per_mile") and (ppm is None or ppm <= 0):
            errs.append("price_per_mile must be greater than 0")
        daily = _num(g("daily_rate")) or 0
        incl = _num(g("included_miles_per_day"))
        year = _num(g("year"), int)
        mileage = _num(g("mileage"), int)
    except ValueError:
        errs.append("a number column (price_per_mile, daily_rate, included_miles_per_day, year, mileage) has a non-numeric value")
        ppm = daily = incl = year = mileage = None
    expiry = _normalise_date(g("insurance_expiry"))
    if g("insurance_expiry"):
        exp = compute_expired(expiry)
        if exp is None:
            errs.append("insurance_expiry must be a date like 2027-06-30")
        elif exp is True:
            errs.append("insurance is expired")
    photo = g("photo_url")
    if photo and not photo.lower().startswith(("http://", "https://")):
        errs.append("photo_url must start with http:// or https://")
    if errs:
        return None, errs
    fields = {
        "title": g("title"), "kind": kind, "category": category, "location": g("location"),
        "latitude": None, "longitude": None,
        "pickup_address": g("pickup_address"), "pickup_instructions": g("pickup_instructions"),
        "access_code": g("access_code"), "cancellation_policy": policy,
        "price_per_mile": ppm, "daily_rate": daily, "included_miles_per_day": incl,
        "refuel_fee": None, "year": year, "make": g("make") or None, "capacity": g("capacity") or None,
        "mileage": mileage, "description": g("description"),
        "photos": [photo] if photo else [],
        "dot_number": g("dot_number"), "mc_number": g("mc_number"), "vin": g("vin").upper(), "plate": g("plate"),
        "insurance_provider": g("insurance_provider"), "insurance_policy": g("insurance_policy"), "insurance_expiry": expiry,
    }
    try:
        ListingIn(**fields)
    except Exception as e:
        return None, [f"invalid data: {str(e)[:120]}"]
    return fields, []


@api.get("/bulk-listing-template")
async def bulk_listing_template():
    """CSV template owners fill in (Excel opens it fine) and upload to /bulk-listings."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(BULK_COLUMNS)
    for r in BULK_TEMPLATE_ROWS:
        w.writerow(r)
    return Response(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="rigrent-listings-template.csv"'},
    )


@api.post("/bulk-listings")
async def bulk_listings(
    file: UploadFile = File(...),
    dry_run: bool = Query(True),
    user: dict = Depends(require("owner", "admin")),
):
    """Import many trucks/trailers from a CSV or Excel file. With dry_run=true
    (default) nothing is saved: the rows are checked and a report returned.
    With dry_run=false everything is saved, but only if EVERY row is valid and
    the owner's plan has room for all of them (all-or-nothing)."""
    content = await file.read()
    if len(content) > BULK_MAX_BYTES:
        raise HTTPException(status_code=413, detail="File is too large (max 2 MB).")
    rows = await run_in_threadpool(_read_spreadsheet, file.filename or "", content)
    if not rows:
        raise HTTPException(status_code=400, detail="No data rows found under the header row.")
    if len(rows) > BULK_MAX_ROWS:
        raise HTTPException(status_code=400, detail=f"Too many rows ({len(rows)}). Max {BULK_MAX_ROWS} per file.")

    valid, errors = [], []
    seen_vins = set()
    for i, row in enumerate(rows, start=2):  # row 1 is the header
        fields, errs = _validate_bulk_row(row)
        if fields and fields["vin"]:
            if fields["vin"] in seen_vins:
                errs = ["duplicate VIN in this file"]
                fields = None
            else:
                seen_vins.add(fields["vin"])
        if errs:
            errors.append({"row": i, "title": (row.get("title") or "")[:60], "errors": errs})
        else:
            valid.append(fields)

    report = {
        "total": len(rows),
        "valid": len(valid),
        "error_count": len(errors),
        "errors": errors[:50],
        "preview": [{"title": f["title"], "kind": f["kind"], "category": f["category"], "location": f["location"]} for f in valid[:5]],
    }
    if dry_run:
        return report
    if errors:
        raise HTTPException(status_code=400, detail=f"Fix the {len(errors)} row(s) with errors and upload again. Nothing was imported.")

    settings = await get_settings()
    await check_subscription_allows_new_listing(user, settings)  # needs an active plan
    if user["role"] != "admin":
        tier = settings.get("subscription_tiers", DEFAULT_SUBSCRIPTION_TIERS).get(user.get("subscription_tier"), {})
        limit = tier.get("truck_limit")
        if limit is not None:
            current = await db.listings.count_documents({"owner_id": user["id"], "deleted_at": None})
            if current + len(valid) > limit:
                raise HTTPException(
                    status_code=402,
                    detail=f"Your {tier.get('name', 'current')} plan allows up to {limit} trucks/trailers. You have {current} and are importing {len(valid)}. Upgrade your plan or import fewer.",
                )
    docs = []
    for f in valid:
        docs.append({
            "id": str(uuid.uuid4()),
            "owner_id": user["id"],
            "owner_name": user["name"],
            **f,
            "hidden": False,
            "rating": 0,
            "rating_count": 0,
            "active": True,
            "deleted_at": None,
            "created_at": now_iso(),
        })
    await db.listings.insert_many([dict(d) for d in docs])
    if user["role"] == "owner":
        await sync_enterprise_truck_quantity(user)
    report["imported"] = len(docs)
    return report


@api.get("/listings")
async def list_listings(
    category: Optional[str] = None,
    q: Optional[str] = None,
    kind: Optional[str] = None,
    sort: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    radius_mi: Optional[float] = None,
):
    query = {"active": True, "deleted_at": None, "hidden": {"$ne": True}}
    if category and category != "All":
        query["category"] = category
    if kind:
        query["kind"] = kind
    if q:
        query["title"] = {"$regex": re.escape(q[:80]), "$options": "i"}

    # "Near me" search: sort by real distance from the renter's device location.
    if lat is not None and lng is not None:
        geo_query = dict(query)
        geo_query["geo"] = {"$exists": True}
        pipeline = [
            {
                "$geoNear": {
                    "near": {"type": "Point", "coordinates": [lng, lat]},
                    "distanceField": "distance_meters",
                    "spherical": True,
                    "query": geo_query,
                    **({"maxDistance": radius_mi * 1609.34} if radius_mi else {}),
                }
            },
            {"$project": {"_id": 0, "pickup_address": 0, "pickup_instructions": 0, "access_code": 0}},
            {"$limit": 200},
        ]
        items = await db.listings.aggregate(pipeline).to_list(200)
        for it in items:
            it["distance_mi"] = round(it.pop("distance_meters", 0) / 1609.34, 1)
        return items

    sort_field, sort_dir = "created_at", -1
    if sort == "price_low":
        sort_field, sort_dir = "price_per_mile", 1
    elif sort == "price_high":
        sort_field, sort_dir = "price_per_mile", -1
    elif sort == "rating":
        sort_field, sort_dir = "rating", -1

    items = await db.listings.find(
        query, {"_id": 0, "pickup_address": 0, "pickup_instructions": 0, "access_code": 0}
    ).sort(sort_field, sort_dir).to_list(200)
    return items


@api.post("/listings/{lid}/favorite")
async def add_favorite(lid: str, user: dict = Depends(get_current_user)):
    listing = await db.listings.find_one({"id": lid, "deleted_at": None}, {"_id": 0, "id": 1})
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")
    await db.users.update_one({"id": user["id"]}, {"$addToSet": {"favorite_listing_ids": lid}})
    return {"ok": True}


@api.delete("/listings/{lid}/favorite")
async def remove_favorite(lid: str, user: dict = Depends(get_current_user)):
    await db.users.update_one({"id": user["id"]}, {"$pull": {"favorite_listing_ids": lid}})
    return {"ok": True}


@api.get("/favorites")
async def list_favorites(user: dict = Depends(get_current_user)):
    fresh = await db.users.find_one({"id": user["id"]}, {"_id": 0, "favorite_listing_ids": 1})
    ids = (fresh or {}).get("favorite_listing_ids") or []
    items = await db.listings.find(
        {"id": {"$in": ids}, "deleted_at": None},
        {"_id": 0, "pickup_address": 0, "pickup_instructions": 0, "access_code": 0},
    ).to_list(200)
    return items


@api.get("/listings/mine")
async def my_listings(user: dict = Depends(require("owner", "admin"))):
    items = await db.listings.find({"owner_id": user["id"], "deleted_at": None}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return items


@api.get("/owner/fleet-summary")
async def owner_fleet_summary(user: dict = Depends(require("owner", "admin"))):
    """Per-rig breakdown for the fleet dashboard: earnings, trip count, and a
    rough 30-day utilization estimate for each listing this owner has."""
    listings = await db.listings.find({"owner_id": user["id"], "deleted_at": None}, {"_id": 0}).to_list(200)
    summary = []
    for l in listings:
        bookings = await db.bookings.find({"listing_id": l["id"]}, {"_id": 0}).to_list(500)
        earning_bookings = [b for b in bookings if b["status"] in ("active", "completed")]
        total_earnings = round(sum(b.get("owner_earnings", 0) or 0 for b in earning_bookings), 2)
        booked_days = sum(b.get("estimated_days", 1) or 1 for b in earning_bookings)
        utilization_pct = min(100, round((booked_days / 30) * 100)) if booked_days else 0
        upcoming = [b for b in bookings if b["status"] in ("approved", "active")]
        summary.append({
            "listing_id": l["id"],
            "title": l["title"],
            "photo": l["photos"][0] if l.get("photos") else None,
            "total_earnings": total_earnings,
            "total_trips": len(earning_bookings),
            "utilization_pct": utilization_pct,
            "upcoming_count": len(upcoming),
        })
    summary.sort(key=lambda s: s["total_earnings"], reverse=True)
    return summary


@api.get("/listings/{lid}/availability")
async def listing_availability(lid: str):
    """Booked date ranges for this listing, so the frontend can grey out a calendar."""
    cursor = db.bookings.find(
        {"listing_id": lid, "status": {"$in": ["pending", "approved", "active"]}, "start_date": {"$ne": "TBD"}, "end_date": {"$ne": "TBD"}},
        {"_id": 0, "start_date": 1, "end_date": 1, "status": 1},
    )
    return {"booked_ranges": await cursor.to_list(length=200)}


@api.get("/listings/{lid}")
async def get_listing(lid: str):
    item = await db.listings.find_one(
        {"id": lid, "deleted_at": None},
        {"_id": 0, "pickup_address": 0, "pickup_instructions": 0, "access_code": 0},
    )
    if not item:
        raise HTTPException(status_code=404, detail="Listing not found")
    return item


@api.get("/listings/{lid}/history")
async def listing_history(lid: str, user: Optional[dict] = Depends(get_optional_user)):
    """A per-truck/trailer timeline assembled from data that already exists
    elsewhere (bookings, inspections, disputes, the VIN-decode snapshot) —
    nothing new is entered by hand. The owner/admin sees the full picture
    (who rented it, dispute reasons/resolutions, odometer readings); anyone
    else gets a trimmed, no-names version so a renter can see a rig has a
    clean trip history before booking without exposing other renters' info."""
    listing = await db.listings.find_one({"id": lid}, {"_id": 0})
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")
    is_privileged = bool(user) and (user["role"] == "admin" or user["id"] == listing["owner_id"])

    bookings = await db.bookings.find(
        {"listing_id": lid, "status": {"$in": ["completed", "active", "cancelled"]}}, {"_id": 0}
    ).sort("created_at", 1).to_list(500)

    events = [{"type": "listed", "at": listing["created_at"]}]
    if listing.get("vin_decoded"):
        events.append({"type": "vin_verified", "at": listing["created_at"], "vin_decoded": listing["vin_decoded"]})

    completed_trips = 0
    total_miles_driven = 0
    disputes_resolved = 0
    for b in bookings:
        if b["status"] == "completed":
            completed_trips += 1
        event = {
            "type": "booking",
            "booking_id": b["id"],
            "status": b["status"],
            "start_date": b.get("start_date"),
            "end_date": b.get("end_date"),
            "at": b["created_at"],
        }
        if is_privileged:
            event["renter_name"] = b.get("renter_name")
            event["subtotal"] = b.get("subtotal")
        if b.get("miles_driven") is not None:
            event["miles_driven"] = b["miles_driven"]
            total_miles_driven += b["miles_driven"]
        events.append(event)

        for insp in b.get("inspections", []):
            insp_event = {"type": "inspection", "booking_id": b["id"], "phase": insp["phase"], "at": insp["at"]}
            if insp.get("odometer") is not None:
                insp_event["odometer"] = insp["odometer"]
            if is_privileged:
                insp_event["fuel_level"] = insp.get("fuel_level")
                insp_event["video_path"] = insp.get("video_path")
            events.append(insp_event)

        if b.get("dispute_status") in ("open", "resolved"):
            disp_event = {"type": "dispute", "booking_id": b["id"], "status": b["dispute_status"], "at": b.get("dispute_opened_at")}
            if is_privileged:
                disp_event["reason"] = b.get("dispute_reason")
                disp_event["resolution"] = b.get("dispute_resolution")
                disp_event["resolved_amount"] = b.get("dispute_resolved_amount")
            events.append(disp_event)
            if b["dispute_status"] == "resolved":
                disputes_resolved += 1

    events.sort(key=lambda e: e.get("at") or "")

    summary = {
        "completed_trips": completed_trips,
        "total_miles_driven": total_miles_driven,
        "disputes_resolved": disputes_resolved,
        "vin_verified": bool(listing.get("vin_decoded")),
    }
    if is_privileged:
        summary["insurance_expiry"] = listing.get("insurance_expiry")
        summary["insurance_expired"] = compute_expired(listing.get("insurance_expiry"))
        summary["dot_number"] = listing.get("dot_number")
        summary["mileage"] = listing.get("mileage")

    return {"summary": summary, "events": events}


@api.delete("/listings/{lid}")
async def delete_listing(lid: str, user: dict = Depends(require("owner", "admin"))):
    item = await db.listings.find_one({"id": lid})
    if not item or item["owner_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Listing not found")
    await db.listings.update_one({"id": lid}, {"$set": {"deleted_at": now_iso(), "active": False}})
    if user["role"] == "owner":
        await sync_enterprise_truck_quantity(user)
    return {"ok": True}


# =============================================================== BOOKINGS =====
@api.post("/bookings")
async def create_booking(data: BookingIn, user: dict = Depends(get_current_user)):
    if not user.get("license_verified"):
        raise HTTPException(status_code=403, detail="Driver license must be verified before booking")
    listing = await db.listings.find_one({"id": data.listing_id, "deleted_at": None}, {"_id": 0})
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")
    if listing.get("sample"):
        raise HTTPException(status_code=400, detail="This is a sample listing and cannot be booked")

    # Prevent double-booking: reject if this listing already has a
    # pending/approved/active booking whose dates overlap the requested range.
    if data.start_date != "TBD" and data.end_date != "TBD":
        conflict = await db.bookings.find_one({
            "listing_id": data.listing_id,
            "status": {"$in": ["pending", "approved", "active"]},
            "start_date": {"$ne": "TBD", "$lt": data.end_date},
            "end_date": {"$ne": "TBD", "$gt": data.start_date},
        })
        if conflict:
            raise HTTPException(
                status_code=409,
                detail=f"This rig is already booked {conflict['start_date']} to {conflict['end_date']}. Pick different dates.",
            )

    # Rental commission is 0% — RigRent's revenue on the rental side comes
    # from owner subscriptions instead (see /subscribe), so the owner keeps
    # 100% of every rental. `commission_rate`/`app_cut` fields are kept at 0
    # rather than removed, so nothing downstream that reads them breaks.
    rate = 0.0
    ppm = listing.get("price_per_mile") or 0
    daily_rate = listing.get("daily_rate") or 0
    included_per_day = listing.get("included_miles_per_day")
    days = estimated_trip_days(data.start_date, data.end_date)

    if daily_rate and included_per_day:
        # Hybrid pricing: a day rate covering a mileage allowance, plus an
        # estimated overage charge if the planned trip exceeds it. The
        # overage is an ESTIMATE at booking time — the real amount is
        # settled against actual odometer readings after the trip.
        included_miles = included_per_day * days
        est_overage_miles = max(0, data.estimated_miles - included_miles)
        base_charge = round(daily_rate * days, 2)
        est_overage_charge = round(est_overage_miles * ppm, 2)
        subtotal = round(base_charge + est_overage_charge, 2)
    else:
        # Backward compatible: listings without hybrid pricing set just
        # charge pure per-mile, same as before.
        included_miles = None
        base_charge = 0
        est_overage_charge = 0
        subtotal = round(ppm * data.estimated_miles, 2)

    app_cut = round(subtotal * rate, 2)
    owner_earnings = round(subtotal - app_cut, 2)

    booking = {
        "id": str(uuid.uuid4()),
        "listing_id": listing["id"],
        "listing_title": listing["title"],
        "listing_photo": listing["photos"][0] if listing.get("photos") else None,
        "owner_id": listing["owner_id"],
        "renter_id": user["id"],
        "renter_name": user["name"],
        **data.dict(),
        "price_per_mile": ppm,
        "daily_rate": daily_rate,
        "estimated_days": days,
        "included_miles": included_miles,
        "base_charge": base_charge,
        "estimated_overage_charge": est_overage_charge,
        "refuel_fee": listing.get("refuel_fee"),
        "subtotal": subtotal,
        "commission_rate": rate,
        "app_cut": app_cut,
        "owner_earnings": owner_earnings,
        "status": "pending",
        "reviewed": False,
        "renter_reviewed": False,
        "inspections": [],
        "extra_charges": [],
        "dispute_status": "none",
        # Snapshotted from the listing at booking time, so geofencing can prompt
        # the renter without needing a separate listing lookup later.
        "pickup_latitude": listing.get("latitude"),
        "pickup_longitude": listing.get("longitude"),
        "return_latitude": listing.get("latitude") if data.return_same_location else None,
        "return_longitude": listing.get("longitude") if data.return_same_location else None,
        "created_at": now_iso(),
    }
    await db.bookings.insert_one(dict(booking))
    booking.pop("_id", None)
    await notify(
        listing["owner_id"],
        "New booking request",
        f"{user['name']} wants to book {listing['title']} (~{data.estimated_miles:,} mi).",
        "booking_requested",
        {"booking_id": booking["id"]},
    )
    return booking


def strip_fee(b: dict) -> dict:
    """Renters never see the platform cut — only the total they pay."""
    b.pop("app_cut", None)
    b.pop("commission_rate", None)
    b.pop("owner_earnings", None)
    return b


@api.get("/bookings/mine")
async def my_bookings(user: dict = Depends(get_current_user)):
    items = await db.bookings.find({"renter_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return [strip_fee(b) for b in items]


@api.get("/bookings/incoming")
async def incoming_bookings(user: dict = Depends(require("owner", "admin"))):
    items = await db.bookings.find({"owner_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)
    if user["role"] != "admin":
        for b in items:
            b.pop("app_cut", None)
            b.pop("commission_rate", None)
    return items


@api.get("/bookings/{bid}")
async def get_booking(bid: str, user: dict = Depends(get_current_user)):
    item = await db.bookings.find_one({"id": bid}, {"_id": 0})
    if not item or user["id"] not in (item["owner_id"], item["renter_id"]):
        raise HTTPException(status_code=404, detail="Booking not found")
    if user["id"] == item["renter_id"] and user["role"] != "admin":
        item = strip_fee(item)
    elif user["role"] != "admin":
        # Owners see their own payout but never the platform's exact cut or rate.
        item.pop("app_cut", None)
        item.pop("commission_rate", None)

    # Exact pickup address/instructions/access code are only revealed once the
    # owner has approved the booking — not while it's still just pending.
    if item.get("status") in ("approved", "active", "completed"):
        listing = await db.listings.find_one(
            {"id": item["listing_id"]},
            {"_id": 0, "pickup_address": 1, "pickup_instructions": 1, "access_code": 1},
        )
        if listing:
            item["pickup_address"] = listing.get("pickup_address") or ""
            item["pickup_instructions"] = listing.get("pickup_instructions") or ""
            item["access_code"] = listing.get("access_code") or ""

    return item


@api.post("/bookings/{bid}/status")
async def set_booking_status(bid: str, data: BookingStatusIn, user: dict = Depends(get_current_user)):
    item = await db.bookings.find_one({"id": bid})
    if not item:
        raise HTTPException(status_code=404, detail="Booking not found")
    if user["id"] not in (item["owner_id"], item["renter_id"]):
        raise HTTPException(status_code=403, detail="Not your booking")

    current = item["status"]
    target = data.status

    # A booking can only move forward through a defined sequence, and only the
    # right party can trigger each step — otherwise either side could jump
    # straight from "pending" to "completed" with a raw API call.
    ALLOWED = {
        "pending": {"approved": "owner", "declined": "owner", "cancelled": "either"},
        "approved": {"active": "owner", "cancelled": "either"},
        "active": {"completed": "owner", "cancelled": "either"},
    }
    rule = ALLOWED.get(current, {})
    who = rule.get(target)
    if who is None:
        raise HTTPException(status_code=400, detail=f"Can't move a {current} booking to {target}")
    if who == "owner" and user["id"] != item["owner_id"]:
        raise HTTPException(status_code=403, detail="Only the owner can do that")

    if target == "completed":
        has_after_inspection = any(i.get("phase") == "after" for i in item.get("inspections", []))
        if not has_after_inspection:
            raise HTTPException(status_code=400, detail="Log a return (after) inspection before marking this trip completed.")

    refund_info = None
    if target == "cancelled" and item.get("paid") and item.get("payment_intent_id"):
        listing = await db.listings.find_one({"id": item["listing_id"]}, {"_id": 0, "cancellation_policy": 1})
        policy_key = (listing or {}).get("cancellation_policy", "moderate")
        fraction = compute_refund_fraction(policy_key, item.get("start_date", "TBD"), has_trip_started=(current == "active"))
        if fraction > 0:
            refund_cents = int(round(item["subtotal"] * fraction * 100))

            def _refund():
                return stripe.Refund.create(
                    payment_intent=item["payment_intent_id"],
                    amount=refund_cents,
                    refund_application_fee=True,
                )

            try:
                await run_in_threadpool(_refund)
                refund_info = {"refund_pct": round(fraction * 100), "refund_amount": round(refund_cents / 100, 2)}
            except Exception as e:
                logger.error(f"stripe refund failed: {e}")
                raise HTTPException(status_code=502, detail="Cancellation recorded, but the automatic refund failed — contact support.")
        else:
            refund_info = {"refund_pct": 0, "refund_amount": 0}

    update = {"status": target}
    if refund_info is not None:
        update["refund_pct"] = refund_info["refund_pct"]
        update["refund_amount"] = refund_info["refund_amount"]
        update["refunded_at"] = now_iso()
    await db.bookings.update_one({"id": bid}, {"$set": update})

    title = item["listing_title"]
    if target == "approved":
        await notify(item["renter_id"], "Booking approved", f"Your booking for {title} was approved. Get ready to roll!", "booking_approved", {"booking_id": bid})
    elif target == "declined":
        await notify(item["renter_id"], "Booking declined", f"Your booking for {title} was declined.", "booking_declined", {"booking_id": bid})
    elif target == "active":
        await notify(item["owner_id"], "Rig picked up", f"{item['renter_name']} picked up {title}. The trip has started.", "trip_started", {"booking_id": bid})
    elif target == "completed":
        await notify(item["renter_id"], "Trip completed", f"Your trip with {title} is complete. Safe travels!", "trip_completed", {"booking_id": bid})
        fresh_booking = await db.bookings.find_one({"id": bid}, {"_id": 0})
        if fresh_booking:
            if fresh_booking.get("dispute_status") == "open":
                # Mileage/fuel numbers are disputed — hold automatic billing
                # until an admin reviews and decides the real charge, rather
                # than charging a number either side has flagged as wrong.
                await notify(item["owner_id"], "Extras billing on hold", f"{title} has an open dispute \u2014 mileage/fuel charges are held until an admin resolves it.", "extra_charge_held", {"booking_id": bid})
            else:
                await charge_trip_extras(fresh_booking)
    elif target == "cancelled":
        other = item["renter_id"] if user["id"] == item["owner_id"] else item["owner_id"]
        msg = f"The booking for {title} was cancelled."
        if refund_info:
            msg += f" ${refund_info['refund_amount']} ({refund_info['refund_pct']}%) refunded." if refund_info["refund_amount"] else " No refund applies per the cancellation policy."
        await notify(other, "Booking cancelled", msg, "booking_cancelled", {"booking_id": bid})
        if refund_info and refund_info["refund_amount"]:
            await notify(item["renter_id"], "Refund issued", f"${refund_info['refund_amount']} refunded for {title}.", "refund_issued", {"booking_id": bid})
    return {"ok": True, "status": target, **({"refund": refund_info} if refund_info else {})}


async def bill_extra_charges(booking: dict, charges: list, note: str = ""):
    """Shared billing logic: takes a list of {label, amount} line items,
    charges the renter's saved card off-session, records it, and notifies
    both sides. Used both for the automatic post-trip charge and for a
    dispute an admin has resolved."""
    if not charges:
        return None
    total = round(sum(c["amount"] for c in charges), 2)
    total_cents = int(round(total * 100))

    if total_cents == 0:
        await db.bookings.update_one(
            {"id": booking["id"]},
            {"$push": {"extra_charges": {"charges": charges, "total": 0, "billed": True, "note": note, "at": now_iso()}}},
        )
        return {"charges": charges, "total": 0, "billed": True}

    customer_id = booking.get("stripe_customer_id")
    payment_method_id = booking.get("stripe_payment_method_id")
    if not STRIPE_SECRET_KEY or not customer_id or not payment_method_id:
        await notify(
            booking["owner_id"],
            "Extra charges couldn't be billed automatically",
            f"{booking['listing_title']} has ${total} in charges, but no saved payment method to charge. Contact the renter directly.",
            "extra_charge_failed",
            {"booking_id": booking["id"]},
        )
        return {"charges": charges, "total": total, "billed": False}

    # Rental commission is 0% — no application fee on extras billing either.
    owner_user = await db.users.find_one({"id": booking["owner_id"]}, {"_id": 0, "stripe_account_id": 1})
    owner_stripe_account = (owner_user or {}).get("stripe_account_id")
    if not owner_stripe_account:
        return {"charges": charges, "total": total, "billed": False}

    def _charge():
        return stripe.PaymentIntent.create(
            amount=total_cents,
            currency="usd",
            customer=customer_id,
            payment_method=payment_method_id,
            off_session=True,
            confirm=True,
            transfer_data={"destination": owner_stripe_account},
            metadata={"booking_id": booking["id"], "kind": "trip_extras"},
        )

    try:
        pi = await run_in_threadpool(_charge)
        billed = pi.get("status") == "succeeded"
    except Exception as e:
        logger.error(f"extra charge failed: {e}")
        billed = False

    await db.bookings.update_one(
        {"id": booking["id"]},
        {"$push": {"extra_charges": {"charges": charges, "total": total, "billed": billed, "note": note, "at": now_iso()}}},
    )

    if billed:
        await notify(booking["renter_id"], "Extra charges billed", f"${total} charged for {booking['listing_title']}.", "extra_charge_billed", {"booking_id": booking["id"]})
        await notify(booking["owner_id"], "Extra charges billed", f"${total} in charges billed for {booking['listing_title']}.", "extra_charge_billed", {"booking_id": booking["id"]})
    else:
        await notify(booking["owner_id"], "Extra charge failed", f"${total} in charges for {booking['listing_title']} couldn't be billed \u2014 the card may have been declined. Contact the renter directly.", "extra_charge_failed", {"booking_id": booking["id"]})

    return {"charges": charges, "total": total, "billed": billed}


FUEL_ORDER = {"empty": 0, "1/4": 1, "1/2": 2, "3/4": 3, "full": 4}


async def charge_trip_extras(booking: dict):
    """Called when a trip is marked completed (and not disputed). Charges the
    renter's saved card for any real mileage overage (beyond the listing's
    included allowance) and a flat refuel fee if it came back with less fuel
    than it left with. Best-effort — a failed charge never blocks completion."""
    charges = []

    miles_driven = booking.get("miles_driven")
    included_miles = booking.get("included_miles")
    ppm = booking.get("price_per_mile") or 0
    if miles_driven is not None and included_miles is not None:
        real_overage_miles = max(0, miles_driven - included_miles)
        if real_overage_miles > 0 and ppm > 0:
            charges.append({"label": f"{real_overage_miles} mi over the included allowance", "amount": round(real_overage_miles * ppm, 2)})

    inspections = booking.get("inspections", [])
    before = next((i for i in inspections if i["phase"] == "before" and i.get("fuel_level")), None)
    after = next((i for i in inspections if i["phase"] == "after" and i.get("fuel_level")), None)
    refuel_fee = booking.get("refuel_fee")
    if before and after and refuel_fee:
        if FUEL_ORDER.get(after["fuel_level"], 4) < FUEL_ORDER.get(before["fuel_level"], 4):
            charges.append({"label": "Refueling fee (returned with less fuel)", "amount": refuel_fee})

    return await bill_extra_charges(booking, charges)


@api.post("/bookings/{bid}/dispute")
async def file_dispute(bid: str, data: DisputeIn, user: dict = Depends(get_current_user)):
    """Either the owner or renter can flag that the mileage/fuel numbers (or
    anything else about the trip's billing) look wrong. This holds automatic
    extras billing until an admin reviews it, instead of charging a number
    either side has already flagged as disputed."""
    item = await db.bookings.find_one({"id": bid})
    if not item or user["id"] not in (item["owner_id"], item["renter_id"]):
        raise HTTPException(status_code=404, detail="Booking not found")
    if item["status"] not in ("active", "completed"):
        raise HTTPException(status_code=400, detail="Disputes can only be filed on an active or completed trip")
    if item.get("dispute_status") == "open":
        raise HTTPException(status_code=400, detail="This trip already has an open dispute")

    await db.bookings.update_one(
        {"id": bid},
        {"$set": {
            "dispute_status": "open",
            "dispute_reason": data.reason,
            "dispute_opened_by": user["id"],
            "dispute_opened_at": now_iso(),
        }},
    )
    other = item["renter_id"] if user["id"] == item["owner_id"] else item["owner_id"]
    await notify(other, "Dispute filed", f"{user['name']} flagged an issue with {item['listing_title']}: {data.reason[:100]}", "dispute_filed", {"booking_id": bid})
    async for admin in db.users.find({"role": "admin"}, {"_id": 0, "id": 1}):
        await notify(admin["id"], "New dispute to review", f"{item['listing_title']}: {data.reason[:100]}", "dispute_filed", {"booking_id": bid})
    return {"ok": True}


@api.get("/admin/disputes")
async def list_disputes(user: dict = Depends(require("admin"))):
    items = await db.bookings.find({"dispute_status": "open"}, {"_id": 0}).sort("dispute_opened_at", -1).to_list(200)
    return items


@api.post("/admin/disputes/{bid}/resolve")
async def resolve_dispute(bid: str, data: DisputeResolveIn, user: dict = Depends(require("admin"))):
    booking = await db.bookings.find_one({"id": bid}, {"_id": 0})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.get("dispute_status") != "open":
        raise HTTPException(status_code=400, detail="No open dispute on this booking")

    result = None
    if data.charge_amount > 0:
        result = await bill_extra_charges(booking, [{"label": "Dispute resolution", "amount": data.charge_amount}], note=data.resolution)

    await db.bookings.update_one(
        {"id": bid},
        {"$set": {
            "dispute_status": "resolved",
            "dispute_resolution": data.resolution,
            "dispute_resolved_amount": data.charge_amount,
            "dispute_resolved_by": user["id"],
            "dispute_resolved_at": now_iso(),
        }},
    )
    msg = f"Resolution: {data.resolution}" + (f" \u2014 ${data.charge_amount} charged." if data.charge_amount > 0 else " \u2014 no charge.")
    await notify(booking["renter_id"], "Dispute resolved", msg, "dispute_resolved", {"booking_id": bid})
    await notify(booking["owner_id"], "Dispute resolved", msg, "dispute_resolved", {"booking_id": bid})
    return {"ok": True, "billed": result}


@api.post("/bookings/{bid}/inspection")
async def add_inspection(bid: str, data: InspectionIn, user: dict = Depends(get_current_user)):
    item = await db.bookings.find_one({"id": bid})
    if not item or user["id"] not in (item["owner_id"], item["renter_id"]):
        raise HTTPException(status_code=404, detail="Booking not found")
    entry = {
        "phase": data.phase,
        "video_path": data.video_path,
        "odometer": data.odometer,
        "fuel_level": data.fuel_level,
        "by": user["id"],
        "at": now_iso(),
    }
    await db.bookings.update_one({"id": bid}, {"$push": {"inspections": entry}})

    # Once both a "before" and "after" inspection exist with odometer readings,
    # compute actual miles driven and flag if it exceeded the booking estimate.
    fresh = await db.bookings.find_one({"id": bid}, {"_id": 0})
    inspections = fresh.get("inspections", [])
    before = next((i for i in inspections if i["phase"] == "before" and i.get("odometer") is not None), None)
    after = next((i for i in inspections if i["phase"] == "after" and i.get("odometer") is not None), None)
    if before and after:
        miles_driven = after["odometer"] - before["odometer"]
        overage = max(0, miles_driven - fresh.get("estimated_miles", 0))
        update = {"miles_driven": miles_driven, "mileage_overage": overage}

        # Sanity-check against elapsed time: one driver is legally capped at
        # ~11 hours of driving per day (FMCSA hours-of-service), so a claim
        # far beyond that is either a typo or worth a second look — flag it
        # rather than silently trust the number.
        try:
            elapsed_days = max((dateparser.parse(after["at"]) - dateparser.parse(before["at"])).total_seconds() / 86400, 0.1)
            implied_miles_per_day = miles_driven / elapsed_days
        except Exception:
            implied_miles_per_day = None

        mileage_flagged = implied_miles_per_day is not None and implied_miles_per_day > 800
        update["mileage_flagged"] = mileage_flagged
        if mileage_flagged:
            update["mileage_flag_reason"] = f"Claimed {miles_driven} mi over ~{elapsed_days:.1f} days ({implied_miles_per_day:.0f} mi/day) \u2014 beyond what one driver can legally drive under FMCSA hours-of-service rules. Worth double-checking before completing."

        await db.bookings.update_one({"id": bid}, {"$set": update})

        if mileage_flagged:
            await notify(fresh["owner_id"], "Mileage looks unusual", update["mileage_flag_reason"], "mileage_flagged", {"booking_id": bid})
        elif overage > 0:
            await notify(
                fresh["owner_id"],
                "Mileage overage",
                f"{fresh['listing_title']} was driven {overage} mi over the estimate.",
                "mileage_overage",
                {"booking_id": bid},
            )

    return {"ok": True, "inspection": entry}


@api.post("/bookings/{bid}/review")
async def review_booking(bid: str, data: BookingReviewIn, user: dict = Depends(get_current_user)):
    item = await db.bookings.find_one({"id": bid})
    if not item or item["renter_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Booking not found")
    if item["status"] != "completed":
        raise HTTPException(status_code=400, detail="You can leave a review once the trip is completed")
    if item.get("reviewed"):
        raise HTTPException(status_code=400, detail="You already reviewed this trip")
    review = {
        "id": str(uuid.uuid4()),
        "listing_id": item["listing_id"],
        "booking_id": bid,
        "renter_id": user["id"],
        "renter_name": user["name"],
        "rating": data.rating,
        "comment": data.comment,
        "created_at": now_iso(),
    }
    await db.reviews.insert_one(dict(review))
    await db.bookings.update_one({"id": bid}, {"$set": {"reviewed": True}})

    listing = await db.listings.find_one({"id": item["listing_id"]})
    if listing:
        old_count = listing.get("rating_count", 0)
        old_avg = listing.get("rating", 0)
        new_count = old_count + 1
        new_avg = round((old_avg * old_count + data.rating) / new_count, 2)
        await db.listings.update_one({"id": item["listing_id"]}, {"$set": {"rating": new_avg, "rating_count": new_count}})
        await notify(
            listing["owner_id"],
            "New review",
            f"{user['name']} rated {listing['title']} {data.rating}/5.",
            "review_received",
            {"listing_id": listing["id"]},
        )
    review.pop("_id", None)
    return review


@api.get("/listings/{lid}/reviews")
async def listing_reviews(lid: str):
    items = await db.reviews.find({"listing_id": lid}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return items


@api.post("/bookings/{bid}/review-renter")
async def review_renter(bid: str, data: RenterReviewIn, user: dict = Depends(get_current_user)):
    """The owner rates the renter after a completed trip — the other half of
    trust in the marketplace, so owners have a way to flag (or vouch for) who
    they're handing a rig to."""
    item = await db.bookings.find_one({"id": bid})
    if not item or item["owner_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Booking not found")
    if item["status"] != "completed":
        raise HTTPException(status_code=400, detail="You can rate the renter once the trip is completed")
    if item.get("renter_reviewed"):
        raise HTTPException(status_code=400, detail="You already reviewed this renter for this trip")

    review = {
        "id": str(uuid.uuid4()),
        "renter_id": item["renter_id"],
        "booking_id": bid,
        "owner_id": user["id"],
        "owner_name": user["name"],
        "rating": data.rating,
        "comment": data.comment,
        "created_at": now_iso(),
    }
    await db.renter_reviews.insert_one(dict(review))
    await db.bookings.update_one({"id": bid}, {"$set": {"renter_reviewed": True}})

    renter = await db.users.find_one({"id": item["renter_id"]})
    if renter:
        old_count = renter.get("renter_rating_count", 0)
        old_avg = renter.get("renter_rating", 0)
        new_count = old_count + 1
        new_avg = round((old_avg * old_count + data.rating) / new_count, 2)
        await db.users.update_one({"id": item["renter_id"]}, {"$set": {"renter_rating": new_avg, "renter_rating_count": new_count}})
        await notify(
            item["renter_id"],
            "You were rated",
            f"{user['name']} rated you {data.rating}/5 for {item['listing_title']}.",
            "renter_review_received",
            {"booking_id": bid},
        )
    review.pop("_id", None)
    return review


@api.get("/users/{uid}/rating")
async def get_renter_rating(uid: str):
    """Public renter track record — lets an owner check a renter's history
    before approving a booking request, and vice versa isn't needed here
    since listing ratings already cover the owner's side."""
    user = await db.users.find_one({"id": uid}, {"_id": 0, "renter_rating": 1, "renter_rating_count": 1, "name": 1})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {
        "name": user.get("name"),
        "rating": user.get("renter_rating", 0),
        "rating_count": user.get("renter_rating_count", 0),
    }


# =============================================================== SETTINGS =====
@api.post("/stripe/connect")
async def stripe_connect_onboard(user: dict = Depends(require("owner", "vendor", "admin"))):
    """Owners/vendors connect a Stripe Standard account to receive payouts."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Payments are not configured yet. Ask the admin to add STRIPE_SECRET_KEY.")

    def _create():
        acct_id = user.get("stripe_account_id")
        if not acct_id:
            acct = stripe.Account.create(type="standard", email=user.get("email"))
            acct_id = acct.id
        link = stripe.AccountLink.create(
            account=acct_id,
            refresh_url=f"{FRONTEND_URL}/profile",
            return_url=f"{FRONTEND_URL}/profile",
            type="account_onboarding",
        )
        return acct_id, link.url

    try:
        acct_id, url = await run_in_threadpool(_create)
    except Exception as e:
        logger.error(f"stripe connect failed: {e}")
        raise HTTPException(status_code=502, detail="Could not start Stripe onboarding")
    await db.users.update_one({"id": user["id"]}, {"$set": {"stripe_account_id": acct_id}})
    return {"onboarding_url": url}


@api.get("/stripe/status")
async def stripe_status(user: dict = Depends(get_current_user)):
    fresh = await db.users.find_one({"id": user["id"]}, {"_id": 0})
    acct_id = fresh.get("stripe_account_id") if fresh else None
    if not acct_id or not STRIPE_SECRET_KEY:
        return {"connected": False, "charges_enabled": False}

    def _fetch():
        return stripe.Account.retrieve(acct_id)

    try:
        acct = await run_in_threadpool(_fetch)
    except Exception as e:
        logger.error(f"stripe status failed: {e}")
        return {"connected": True, "charges_enabled": False}
    return {"connected": True, "charges_enabled": bool(acct["charges_enabled"])}


@api.post("/bookings/{bid}/pay")
async def pay_booking(bid: str, user: dict = Depends(get_current_user)):
    """Renter pays for an owner-approved booking via Stripe Checkout. The
    platform's commission is deducted automatically as a Connect application fee."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Payments are not configured yet")
    booking = await db.bookings.find_one({"id": bid}, {"_id": 0})
    if not booking or booking["renter_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking["status"] != "approved":
        raise HTTPException(status_code=400, detail="Booking must be approved by the owner before payment")

    owner = await db.users.find_one({"id": booking["owner_id"]}, {"_id": 0})
    owner_acct = owner.get("stripe_account_id") if owner else None
    if not owner_acct:
        raise HTTPException(status_code=400, detail="Owner hasn't connected a payout account yet")

    subtotal_cents = int(round(booking["subtotal"] * 100))
    # No application fee — rental commission is 0%, owner gets the full
    # transfer. RigRent's cut of the rental side comes from the owner's
    # subscription instead (see /subscribe), not a per-booking cut.

    def _create_session():
        return stripe.checkout.Session.create(
            mode="payment",
            customer_creation="always",
            line_items=[{
                "price_data": {
                    "currency": "usd",
                    "product_data": {"name": booking["listing_title"]},
                    "unit_amount": subtotal_cents,
                },
                "quantity": 1,
            }],
            payment_intent_data={
                "transfer_data": {"destination": owner_acct},
                "setup_future_usage": "off_session",
            },
            success_url=f"{FRONTEND_URL}/booking/{bid}?paid=1",
            cancel_url=f"{FRONTEND_URL}/booking/{bid}",
            metadata={"booking_id": bid},
        )

    try:
        session = await run_in_threadpool(_create_session)
    except Exception as e:
        logger.error(f"stripe checkout failed: {e}")
        raise HTTPException(status_code=502, detail="Could not start checkout")
    return {"checkout_url": session.url}


@api.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Stripe calls this when a checkout session completes. Register this URL
    (https://<your-railway-domain>/api/stripe/webhook) in the Stripe dashboard."""
    if not STRIPE_WEBHOOK_SECRET:
        # An empty secret would let anyone forge a valid signature.
        raise HTTPException(status_code=503, detail="Webhook not configured")
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")

    def _verify():
        return stripe.Webhook.construct_event(payload, sig, STRIPE_WEBHOOK_SECRET)

    try:
        event = await run_in_threadpool(_verify)
    except Exception as e:
        logger.error(f"stripe webhook verify failed: {e}")
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    if event["type"] == "checkout.session.completed":
        # Stripe objects (the SDK's `Account`/`Session`/etc. classes) stopped
        # supporting dict-style `.get()` in newer stripe-python versions —
        # only `[]` and attribute access work on them now. Converting to a
        # plain dict immediately keeps every `.get(...)` call below working
        # the way it always has, instead of rewriting each call site.
        session = event["data"]["object"].to_dict()
        bid = (session.get("metadata") or {}).get("booking_id")
        if bid:
            pi_id = session.get("payment_intent")

            def _get_payment_method():
                pi = stripe.PaymentIntent.retrieve(pi_id)
                return pi.to_dict().get("payment_method")

            payment_method_id = None
            if pi_id:
                try:
                    payment_method_id = await run_in_threadpool(_get_payment_method)
                except Exception as e:
                    logger.error(f"could not retrieve payment method: {e}")

            await db.bookings.update_one(
                {"id": bid},
                {"$set": {
                    "status": "active",
                    "paid": True,
                    "paid_at": now_iso(),
                    "payment_intent_id": pi_id,
                    "stripe_customer_id": session.get("customer"),
                    "stripe_payment_method_id": payment_method_id,
                }},
            )
            booking = await db.bookings.find_one({"id": bid}, {"_id": 0})
            if booking:
                await notify(
                    booking["owner_id"],
                    "Payment received",
                    f"Payment for {booking['listing_title']} is complete.",
                    "payment_received",
                    {"booking_id": bid},
                )

        request_id = (session.get("metadata") or {}).get("request_id")
        bid_id = (session.get("metadata") or {}).get("bid_id")
        if request_id and bid_id:
            await db.requests.update_one({"id": request_id}, {"$set": {"status": "awarded", "accepted_bid_id": bid_id}})
            await db.bids.update_one({"id": bid_id}, {"$set": {"status": "accepted", "paid": True}})
            await db.bids.update_many({"request_id": request_id, "id": {"$ne": bid_id}}, {"$set": {"status": "rejected"}})
            won_bid = await db.bids.find_one({"id": bid_id}, {"_id": 0})
            req = await db.requests.find_one({"id": request_id}, {"_id": 0})
            if won_bid and req:
                await notify(
                    won_bid["vendor_id"],
                    "Job paid and accepted",
                    f"You won and were paid for: {req['title']}. Head to the job.",
                    "bid_accepted",
                    {"request_id": request_id},
                )

        job_id = (session.get("metadata") or {}).get("job_id")
        application_id = (session.get("metadata") or {}).get("application_id")
        if job_id and application_id:
            await db.driver_jobs.update_one({"id": job_id}, {"$set": {"status": "filled", "hired_application_id": application_id}})
            await db.driver_applications.update_one({"id": application_id}, {"$set": {"status": "hired"}})
            await db.driver_applications.update_many({"job_id": job_id, "id": {"$ne": application_id}}, {"$set": {"status": "not_selected"}})
            application = await db.driver_applications.find_one({"id": application_id}, {"_id": 0})
            job = await db.driver_jobs.find_one({"id": job_id}, {"_id": 0})
            if application and job:
                await notify(application["driver_id"], "You were hired!", f"{job['poster_name']} hired you for {job['title']}. Reach out to coordinate next steps.", "driver_hired", {"job_id": job_id})
                # Add the driver to the owner's roster — this is what starts
                # the $2.99/mo recurring driver-seat billing (to the OWNER,
                # not the driver). The driver's own app access is completely
                # unaffected either way: they can browse/apply to jobs and
                # rent trucks/trailers as a renter whether or not they're on
                # anyone's roster.
                existing = await db.roster.find_one({"owner_id": job["poster_id"], "driver_id": application["driver_id"], "status": "active"})
                if not existing:
                    await db.roster.insert_one({
                        "id": str(uuid.uuid4()),
                        "owner_id": job["poster_id"],
                        "driver_id": application["driver_id"],
                        "driver_name": application.get("driver_name", ""),
                        "source_job_id": job_id,
                        "status": "active",
                        "hired_at": now_iso(),
                        "removed_at": None,
                    })
                    owner = await db.users.find_one({"id": job["poster_id"]}, {"_id": 0})
                    if owner:
                        settings = await get_settings()
                        result = await ensure_driver_seat_subscription(owner, settings)
                        if result and result.get("checkout_url"):
                            await notify(
                                owner["id"],
                                "Set up driver-seat billing",
                                "You hired a driver — add a payment method to start driver-seat billing ($2.99/mo per hired driver).",
                                "driver_seat_billing_needed",
                                {"checkout_url": result["checkout_url"]},
                            )

        # Owner truck-tier subscription (Starter/Growth/Enterprise) checkout completed.
        purpose = (session.get("metadata") or {}).get("purpose")
        owner_id = (session.get("metadata") or {}).get("owner_id")
        if purpose == "subscription_tier" and owner_id:
            tier_key = (session.get("metadata") or {}).get("tier")
            sub_id = session.get("subscription")

            def _get_sub():
                return stripe.Subscription.retrieve(sub_id)

            item_id = None
            if sub_id:
                try:
                    sub = await run_in_threadpool(_get_sub)
                    item_id = sub["items"]["data"][0]["id"]
                except Exception as e:
                    logger.error(f"could not retrieve subscription items: {e}")
            await db.users.update_one(
                {"id": owner_id},
                {"$set": {
                    "subscription_status": "active",
                    "subscription_tier": tier_key,
                    "subscription_id": sub_id,
                    "subscription_item_id": item_id,
                    "stripe_customer_id": session.get("customer"),
                }},
            )
            owner = await db.users.find_one({"id": owner_id}, {"_id": 0})
            # Unhide any listings that were hidden while the owner had no
            # active subscription (e.g. a lapsed plan that's now renewed).
            await db.listings.update_many({"owner_id": owner_id}, {"$set": {"hidden": False}})
            if owner:
                await sync_enterprise_truck_quantity(owner)
                await notify(owner_id, "Subscription active", f"Your {tier_key} plan is now active.", "subscription_active", {})

        if purpose == "driver_seats" and owner_id:
            sub_id = session.get("subscription")

            def _get_sub2():
                return stripe.Subscription.retrieve(sub_id)

            item_id = None
            if sub_id:
                try:
                    sub = await run_in_threadpool(_get_sub2)
                    item_id = sub["items"]["data"][0]["id"]
                except Exception as e:
                    logger.error(f"could not retrieve driver-seat subscription items: {e}")
            await db.users.update_one(
                {"id": owner_id},
                {"$set": {
                    "driver_subscription_id": sub_id,
                    "driver_subscription_item_id": item_id,
                    "stripe_customer_id": session.get("customer"),
                }},
            )

    elif event["type"] == "customer.subscription.updated":
        sub = event["data"]["object"].to_dict()
        sub_id = sub["id"]
        status = sub.get("status")
        owner = await db.users.find_one({"subscription_id": sub_id}, {"_id": 0})
        if owner:
            if status == "active":
                await db.users.update_one({"id": owner["id"]}, {"$set": {"subscription_status": "active"}})
                await db.listings.update_many({"owner_id": owner["id"]}, {"$set": {"hidden": False}})
            elif status in ("past_due", "unpaid", "incomplete_expired", "canceled"):
                await db.users.update_one({"id": owner["id"]}, {"$set": {"subscription_status": status}})
                await db.listings.update_many({"owner_id": owner["id"]}, {"$set": {"hidden": True}})
                await notify(owner["id"], "Subscription payment issue", "Your RigRent subscription payment failed or lapsed — your listings are hidden until it's resolved.", "subscription_lapsed", {})

    elif event["type"] == "customer.subscription.deleted":
        sub = event["data"]["object"].to_dict()
        sub_id = sub["id"]
        owner = await db.users.find_one({"subscription_id": sub_id}, {"_id": 0})
        if owner:
            await db.users.update_one(
                {"id": owner["id"]},
                {"$set": {"subscription_status": "canceled", "subscription_tier": None, "subscription_item_id": None}},
            )
            await db.listings.update_many({"owner_id": owner["id"]}, {"$set": {"hidden": True}})
            await notify(owner["id"], "Subscription cancelled", "Your RigRent subscription has ended — your listings are hidden until you subscribe again.", "subscription_cancelled", {})

    return {"received": True}


@api.get("/cancellation-policies")
async def cancellation_policies():
    return {k: {"label": v["label"], "description": v["description"]} for k, v in CANCELLATION_POLICIES.items()}


@api.get("/settings")
async def settings_get(user: dict = Depends(require("admin"))):
    s = await get_settings()
    return {
        "commission_rate": s["commission_rate"],
        "roadside_commission_rate": s.get("roadside_commission_rate", 0.08),
        "driver_placement_fee": s.get("driver_placement_fee", 49.0),
    }


@api.post("/settings")
async def settings_set(data: SettingsIn, user: dict = Depends(require("admin"))):
    updates = {k: v for k, v in data.dict().items() if v is not None}
    if updates:
        await db.settings.update_one({"id": "global"}, {"$set": updates}, upsert=True)
    return await settings_get(user)


# ====================================================== SUBSCRIPTIONS ========
@api.get("/subscription/tiers")
async def get_subscription_tiers():
    """Public — shown to any owner picking a plan."""
    s = await get_settings()
    return {"tiers": s["subscription_tiers"], "driver_seat_price": s.get("driver_seat_price", DEFAULT_DRIVER_SEAT_PRICE)}


@api.post("/admin/subscription-tiers/{tier_key}")
async def set_subscription_tier(tier_key: str, data: SubscriptionTierIn, user: dict = Depends(require("admin"))):
    s = await get_settings()
    tiers = dict(s["subscription_tiers"])
    if tier_key not in tiers:
        raise HTTPException(status_code=404, detail="Unknown tier")
    current = dict(tiers[tier_key])
    updates = {k: v for k, v in data.dict().items() if v is not None}
    current.update(updates)
    tiers[tier_key] = current
    await db.settings.update_one({"id": "global"}, {"$set": {"subscription_tiers": tiers}})
    return {"tiers": tiers}


@api.post("/admin/driver-seat-price")
async def set_driver_seat_price(data: DriverSeatPriceIn, user: dict = Depends(require("admin"))):
    """Changes the price for NEW driver-seat subscriptions going forward.
    Existing active subscriptions keep whatever unit price they were created
    with — Stripe subscription item quantity updates don't change price, so
    this doesn't retroactively re-price owners who already have one running."""
    await db.settings.update_one({"id": "global"}, {"$set": {"driver_seat_price": data.driver_seat_price}})
    return {"driver_seat_price": data.driver_seat_price}


@api.get("/subscription/status")
async def subscription_status(user: dict = Depends(get_current_user)):
    truck_count = await db.listings.count_documents({"owner_id": user["id"], "deleted_at": None})
    roster_count = await active_roster_count(user["id"])
    return {
        "subscription_status": user.get("subscription_status", "none"),
        "subscription_tier": user.get("subscription_tier"),
        "truck_count": truck_count,
        "roster_count": roster_count,
        "driver_subscription_active": bool(user.get("driver_subscription_item_id")),
    }


@api.post("/subscribe")
async def subscribe(data: SubscribeIn, user: dict = Depends(require("owner", "admin"))):
    """Starts (or switches) an owner's truck-tier subscription.
    Starter/Growth are flat monthly fees up to their truck_limit. Enterprise
    has no cap and instead bills $/truck via a quantity-based subscription
    item, whose quantity is kept in sync with the owner's live truck count
    (see sync_enterprise_truck_quantity)."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Payments are not configured yet")
    settings = await get_settings()
    tiers = settings["subscription_tiers"]
    tier = tiers.get(data.tier)
    if not tier:
        raise HTTPException(status_code=404, detail="Unknown plan")

    if data.tier == "enterprise":
        truck_count = await db.listings.count_documents({"owner_id": user["id"], "deleted_at": None})
        qty = max(truck_count, 1)
        unit_amount = int(round(tier["price_per_truck"] * 100))
        product_name = f"RigRent {tier['name']} plan ($/truck)"
    else:
        qty = 1
        unit_amount = int(round(tier["price"] * 100))
        product_name = f"RigRent {tier['name']} plan"

    def _create_session():
        kwargs = dict(
            mode="subscription",
            line_items=[{
                "price_data": {
                    "currency": "usd",
                    "product_data": {"name": product_name},
                    "unit_amount": unit_amount,
                    "recurring": {"interval": "month"},
                },
                "quantity": qty,
            }],
            success_url=f"{FRONTEND_URL}/profile?subscribed=1",
            cancel_url=f"{FRONTEND_URL}/subscribe",
            metadata={"purpose": "subscription_tier", "owner_id": user["id"], "tier": data.tier},
        )
        if user.get("stripe_customer_id"):
            kwargs["customer"] = user["stripe_customer_id"]
        return stripe.checkout.Session.create(**kwargs)

    try:
        session = await run_in_threadpool(_create_session)
    except Exception as e:
        logger.error(f"stripe subscription checkout failed: {e}")
        raise HTTPException(status_code=502, detail="Could not start checkout")
    return {"checkout_url": session.url}


@api.post("/subscription/cancel")
async def cancel_subscription(user: dict = Depends(require("owner", "admin"))):
    sub_id = user.get("subscription_id")
    if not sub_id:
        raise HTTPException(status_code=400, detail="No active subscription")

    def _cancel():
        stripe.Subscription.delete(sub_id)

    try:
        await run_in_threadpool(_cancel)
    except Exception as e:
        logger.error(f"failed to cancel subscription: {e}")
        raise HTTPException(status_code=502, detail="Could not cancel subscription")
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"subscription_status": "canceled", "subscription_tier": None, "subscription_item_id": None}},
    )
    await db.listings.update_many({"owner_id": user["id"]}, {"$set": {"hidden": True}})
    return {"ok": True}


# ============================================================ ROSTER =========
@api.get("/roster/mine")
async def my_roster(user: dict = Depends(require("owner", "admin"))):
    """Drivers currently hired onto this owner's roster — this is what the
    $2.99/mo per-driver billing is based on. A driver being on/off a roster
    never affects that driver's own ability to use RigRent."""
    items = await db.roster.find({"owner_id": user["id"], "status": "active"}, {"_id": 0}).sort("hired_at", -1).to_list(500)
    return items


@api.post("/roster/{driver_id}/remove")
async def remove_from_roster(driver_id: str, user: dict = Depends(require("owner", "admin"))):
    """Removing a driver from the roster stops billing that $2.99/mo seat
    (down to cancelling the whole driver-seat subscription if this was the
    owner's last hired driver). The driver keeps full, unaffected use of
    RigRent — this only changes the owner's roster and billing."""
    entry = await db.roster.find_one({"owner_id": user["id"], "driver_id": driver_id, "status": "active"})
    if not entry:
        raise HTTPException(status_code=404, detail="Driver not found on your roster")
    await db.roster.update_one({"id": entry["id"]}, {"$set": {"status": "removed", "removed_at": now_iso()}})
    await sync_driver_seat_quantity(user["id"])
    await notify(driver_id, "Removed from roster", f"{user['name']} removed you from their active roster.", "roster_removed", {})
    return {"ok": True}


# ========================================================= NOTIFICATIONS ======
@api.get("/notifications")
async def list_notifications(user: dict = Depends(get_current_user)):
    items = await db.notifications.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return items


@api.get("/notifications/unread-count")
async def unread_count(user: dict = Depends(get_current_user)):
    n = await db.notifications.count_documents({"user_id": user["id"], "read": False})
    return {"count": n}


@api.post("/notifications/{nid}/read")
async def mark_read(nid: str, user: dict = Depends(get_current_user)):
    await db.notifications.update_one({"id": nid, "user_id": user["id"]}, {"$set": {"read": True}})
    return {"ok": True}


@api.post("/notifications/read-all")
async def mark_all_read(user: dict = Depends(get_current_user)):
    await db.notifications.update_many({"user_id": user["id"], "read": False}, {"$set": {"read": True}})
    return {"ok": True}


@api.post("/push/register")
async def register_push_token(data: PushTokenIn, user: dict = Depends(get_current_user)):
    """Called once per device after the user grants notification permission."""
    await db.users.update_one({"id": user["id"]}, {"$addToSet": {"push_tokens": data.token}})
    return {"ok": True}


@api.post("/push/unregister")
async def unregister_push_token(data: PushTokenIn, user: dict = Depends(get_current_user)):
    await db.users.update_one({"id": user["id"]}, {"$pull": {"push_tokens": data.token}})
    return {"ok": True}


# ===================================================== ACCOUNT DELETION ======
# Required by Apple (App Review Guideline 5.1.1(v)): any app that lets people
# create an account must let them delete it from inside the app, along with
# their personal data.
#
# What happens: the person's personal data and uploaded files are erased and
# their login is closed for good. Records that also belong to *other* people —
# bookings, payments, reviews, messages, job/bid history — are kept so the
# other party's history isn't broken, but they're stripped of this person's
# name (shown as "Deleted user"). The privacy policy (frontend/public/
# privacy.html) describes exactly this, so keep the two in sync.
DELETED_NAME = "Deleted user"

# (collection, id field, display-name field): everywhere a user's name was
# copied onto another record when it was written.
_NAME_COPIES = [
    ("listings", "owner_id", "owner_name"),
    ("bookings", "owner_id", "owner_name"),
    ("bookings", "renter_id", "renter_name"),
    ("reviews", "renter_id", "renter_name"),
    ("renter_reviews", "owner_id", "owner_name"),
    ("messages", "sender_id", "sender_name"),
    ("driver_jobs", "poster_id", "poster_name"),
    ("driver_applications", "driver_id", "driver_name"),
    ("roster", "driver_id", "driver_name"),
    ("requests", "poster_id", "poster_name"),
    ("bids", "vendor_id", "vendor_name"),
]

# Fields on the user record that hold personal data or links to billing
# accounts. All removed; the record itself stays as a bare tombstone.
_USER_FIELDS_TO_ERASE = [
    "password_hash", "license_info", "insurance_info", "license_note", "insurance_note",
    "driver_profile", "push_tokens", "favorite_listing_ids",
    "service_latitude", "service_longitude", "service_radius_mi",
    "stripe_account_id", "stripe_customer_id",
    "subscription_id", "subscription_item_id", "subscription_tier",
    "driver_subscription_id", "driver_subscription_item_id",
    "apple_sub", "apple_refresh_token", "password_set", "auth_provider",
]


async def _delete_stored_files(user_id: str) -> None:
    """Erase every file this user uploaded (license/insurance photos, rig
    photos, inspection videos, résumé) from GridFS, plus the upload index."""
    prefix = f"{APP_NAME}/uploads/{user_id}/"
    cursor = fs_bucket.find({"filename": {"$regex": "^" + re.escape(prefix)}})
    for f in await cursor.to_list(length=None):
        await fs_bucket.delete(f["_id"])
    await db.uploads.delete_many({"owner_id": user_id})


@api.post("/account/delete")
async def delete_account(data: DeleteAccountIn, user: dict = Depends(get_current_user)):
    uid = user["id"]
    if user["role"] == "admin":
        raise HTTPException(status_code=403, detail="Administrator accounts can't be deleted from the app. Contact support.")
    if user.get("password_set", True) is not False:  # Apple-only accounts have no password to check
        if not data.password or not user.get("password_hash") or not pwd_context.verify(data.password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Incorrect password")

    # 1. Never strand a trip in progress, a payment, or an unresolved dispute.
    party = {"$or": [{"owner_id": uid}, {"renter_id": uid}]}
    in_progress = await db.bookings.count_documents({**party, "status": {"$in": ["approved", "active"]}})
    open_disputes = await db.bookings.count_documents({**party, "dispute_status": "open"})
    if in_progress or open_disputes:
        raise HTTPException(
            status_code=409,
            detail="Finish or cancel your approved/active bookings and resolve any open disputes before deleting your account.",
        )

    # 1b. Apple requires revoking the Sign in with Apple link when an account is deleted.
    await apple_revoke(user.get("apple_refresh_token"))

    # 2. Stop all billing first — never delete someone who is still being charged.
    #    Each id is cleared as soon as its subscription is gone, so a retry
    #    after a partial failure doesn't try to cancel it twice.
    if STRIPE_SECRET_KEY:
        subs = []
        if user.get("subscription_id") and user.get("subscription_status") != "canceled":
            subs.append(("subscription_id", user["subscription_id"]))
        if user.get("driver_subscription_id"):
            subs.append(("driver_subscription_id", user["driver_subscription_id"]))
        for field, sub_id in subs:
            def _cancel(sid=sub_id):
                stripe.Subscription.delete(sid)

            try:
                await run_in_threadpool(_cancel)
            except Exception as e:
                if getattr(e, "code", None) != "resource_missing":  # already gone at Stripe is fine
                    logger.error(f"account delete: could not cancel {field} for {uid}: {e}")
                    raise HTTPException(
                        status_code=502,
                        detail="We couldn't cancel your subscription billing, so your account was not deleted. Please try again.",
                    )
            await db.users.update_one({"id": uid}, {"$unset": {field: ""}})

    now = now_iso()

    # 3. Roster: end every seat this person holds or is billed for.
    hired_by = await db.roster.find({"driver_id": uid, "status": "active"}, {"_id": 0, "owner_id": 1}).to_list(500)
    await db.roster.update_many({"owner_id": uid, "status": "active"}, {"$set": {"status": "removed", "removed_at": now}})
    await db.roster.update_many({"driver_id": uid, "status": "active"}, {"$set": {"status": "removed", "removed_at": now}})
    for owner_id in {r["owner_id"] for r in hired_by}:
        await sync_driver_seat_quantity(owner_id)  # their per-driver billing drops by one

    # 4. Close out anything still open, and tell the other side.
    pending = await db.bookings.find({**party, "status": "pending"}, {"_id": 0, "id": 1, "owner_id": 1, "renter_id": 1, "listing_title": 1}).to_list(500)
    await db.bookings.update_many({**party, "status": "pending"}, {"$set": {"status": "cancelled"}})
    for b in pending:
        other = b["renter_id"] if b["owner_id"] == uid else b["owner_id"]
        await notify(other, "Booking request cancelled", f"A request for {b.get('listing_title', 'a rig')} was cancelled because the other account was deleted.", "booking_cancelled", {"booking_id": b["id"]})
    await db.requests.update_many({"poster_id": uid, "status": "open"}, {"$set": {"status": "cancelled"}})
    await db.driver_jobs.update_many({"poster_id": uid, "status": "open"}, {"$set": {"status": "closed"}})
    await db.bids.update_many({"vendor_id": uid, "status": "pending"}, {"$set": {"status": "withdrawn"}})
    await db.driver_applications.update_many({"driver_id": uid, "status": "pending"}, {"$set": {"status": "withdrawn"}})
    # Free-text a person typed on records that stay behind
    await db.bids.update_many({"vendor_id": uid}, {"$set": {"note": ""}})
    await db.driver_applications.update_many({"driver_id": uid}, {"$set": {"note": ""}})

    # 5. Listings stay only as a hollow history stub for bookings that
    #    referenced them: hidden, and stripped of anything revealing.
    await db.listings.update_many(
        {"owner_id": uid},
        {"$set": {
            "deleted_at": now, "active": False, "hidden": True,
            "photos": [], "pickup_address": "", "pickup_instructions": "",
            "access_code": "", "plate": "", "insurance_policy": "",
        }},
    )

    # 6. Erase personal data outright. Files first: if storage fails we stop
    #    here (account still intact, so the person can simply try again)
    #    rather than leave their documents behind.
    try:
        await _delete_stored_files(uid)
    except Exception as e:
        logger.error(f"account delete: file cleanup failed for {uid}: {e}")
        raise HTTPException(status_code=502, detail="We couldn't remove your uploaded files, so your account was not deleted. Please try again.")
    await db.verifications.delete_many({"user_id": uid})
    await db.notifications.delete_many({"user_id": uid})

    # 7. Other people's records stop showing this person's name.
    for coll, id_field, name_field in _NAME_COPIES:
        await db[coll].update_many({id_field: uid}, {"$set": {name_field: DELETED_NAME}})

    # 8. Close the login for good and blank the account down to a tombstone.
    #    (The email is replaced, not just freed, so it can never match a
    #    future sign-in; the same address may sign up again as a new account.)
    await db.users.update_one(
        {"id": uid},
        {
            "$set": {
                "name": DELETED_NAME,
                "email": f"deleted-{uid}@deleted.invalid",
                "active": False,
                "deleted_at": now,
                "license_verified": False, "insurance_verified": False,
                "license_status": "not_submitted", "insurance_status": "not_submitted",
                "subscription_status": "none",
            },
            "$unset": {f: "" for f in _USER_FIELDS_TO_ERASE},
        },
    )
    logger.info(f"account deleted: {uid}")
    return {"ok": True}


# ============================================================== MESSAGES ======
async def _thread_participants(context_type: str, context_id: str) -> Optional[set]:
    """Who is allowed to read/write this conversation. None if the underlying
    booking/request doesn't exist."""
    if context_type == "booking":
        b = await db.bookings.find_one({"id": context_id}, {"_id": 0, "owner_id": 1, "renter_id": 1})
        if not b:
            return None
        return {b["owner_id"], b["renter_id"]}
    if context_type == "request":
        r = await db.requests.find_one({"id": context_id}, {"_id": 0, "poster_id": 1})
        if not r:
            return None
        parts = {r["poster_id"]}
        async for bid in db.bids.find({"request_id": context_id}, {"_id": 0, "vendor_id": 1}):
            parts.add(bid["vendor_id"])
        return parts
    if context_type == "job":
        j = await db.driver_jobs.find_one({"id": context_id}, {"_id": 0, "poster_id": 1})
        if not j:
            return None
        parts = {j["poster_id"]}
        async for app in db.driver_applications.find({"job_id": context_id}, {"_id": 0, "driver_id": 1}):
            parts.add(app["driver_id"])
        return parts
    return None


@api.post("/messages")
async def send_message(data: MessageIn, user: dict = Depends(get_current_user)):
    participants = await _thread_participants(data.context_type, data.context_id)
    if participants is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if user["id"] not in participants:
        raise HTTPException(status_code=403, detail="You're not part of this conversation")

    body = data.body.strip()
    msg = {
        "id": str(uuid.uuid4()),
        "context_type": data.context_type,
        "context_id": data.context_id,
        "sender_id": user["id"],
        "sender_name": user["name"],
        "body": body,
        "read_by": [user["id"]],
        "created_at": now_iso(),
    }
    await db.messages.insert_one(dict(msg))
    msg.pop("_id", None)

    for pid in participants:
        if pid != user["id"]:
            await notify(
                pid,
                f"New message from {user['name']}",
                body[:120],
                "message",
                {"context_type": data.context_type, "context_id": data.context_id},
            )
    return msg


@api.get("/messages/{context_type}/{context_id}")
async def get_thread(context_type: str, context_id: str, user: dict = Depends(get_current_user)):
    participants = await _thread_participants(context_type, context_id)
    if participants is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if user["id"] not in participants:
        raise HTTPException(status_code=403, detail="You're not part of this conversation")

    msgs = await db.messages.find(
        {"context_type": context_type, "context_id": context_id}, {"_id": 0}
    ).sort("created_at", 1).to_list(500)

    await db.messages.update_many(
        {"context_type": context_type, "context_id": context_id, "read_by": {"$ne": user["id"]}},
        {"$addToSet": {"read_by": user["id"]}},
    )
    return {"messages": msgs}


@api.get("/messages/threads")
async def list_threads(user: dict = Depends(get_current_user)):
    """Every conversation this user is part of, newest first, with a preview
    and unread count — powers a Messages inbox screen."""
    threads = []

    async for b in db.bookings.find(
        {"$or": [{"owner_id": user["id"]}, {"renter_id": user["id"]}]},
        {"_id": 0, "id": 1, "listing_title": 1, "owner_id": 1, "renter_id": 1, "owner_name": 1, "renter_name": 1},
    ):
        last = await db.messages.find_one(
            {"context_type": "booking", "context_id": b["id"]}, {"_id": 0}, sort=[("created_at", -1)]
        )
        if not last:
            continue
        unread = await db.messages.count_documents(
            {"context_type": "booking", "context_id": b["id"], "read_by": {"$ne": user["id"]}}
        )
        other_name = b.get("renter_name") if user["id"] == b["owner_id"] else (b.get("owner_name") or "Owner")
        threads.append({
            "context_type": "booking", "context_id": b["id"], "title": b["listing_title"],
            "with_name": other_name, "last_message": last["body"], "last_at": last["created_at"], "unread": unread,
        })

    vendor_request_ids = [
        bid["request_id"] async for bid in db.bids.find({"vendor_id": user["id"]}, {"_id": 0, "request_id": 1})
    ]
    async for r in db.requests.find(
        {"$or": [{"poster_id": user["id"]}, {"id": {"$in": vendor_request_ids}}]},
        {"_id": 0, "id": 1, "title": 1, "poster_id": 1, "poster_name": 1},
    ):
        last = await db.messages.find_one(
            {"context_type": "request", "context_id": r["id"]}, {"_id": 0}, sort=[("created_at", -1)]
        )
        if not last:
            continue
        unread = await db.messages.count_documents(
            {"context_type": "request", "context_id": r["id"], "read_by": {"$ne": user["id"]}}
        )
        with_name = r.get("poster_name") if user["id"] != r["poster_id"] else "Bidders"
        threads.append({
            "context_type": "request", "context_id": r["id"], "title": r["title"],
            "with_name": with_name, "last_message": last["body"], "last_at": last["created_at"], "unread": unread,
        })

    driver_job_ids = [
        app["job_id"] async for app in db.driver_applications.find({"driver_id": user["id"]}, {"_id": 0, "job_id": 1})
    ]
    async for j in db.driver_jobs.find(
        {"$or": [{"poster_id": user["id"]}, {"id": {"$in": driver_job_ids}}]},
        {"_id": 0, "id": 1, "title": 1, "poster_id": 1, "poster_name": 1},
    ):
        last = await db.messages.find_one(
            {"context_type": "job", "context_id": j["id"]}, {"_id": 0}, sort=[("created_at", -1)]
        )
        if not last:
            continue
        unread = await db.messages.count_documents(
            {"context_type": "job", "context_id": j["id"], "read_by": {"$ne": user["id"]}}
        )
        with_name = j.get("poster_name") if user["id"] != j["poster_id"] else "Applicants"
        threads.append({
            "context_type": "job", "context_id": j["id"], "title": j["title"],
            "with_name": with_name, "last_message": last["body"], "last_at": last["created_at"], "unread": unread,
        })

    threads.sort(key=lambda t: t["last_at"], reverse=True)
    return {"threads": threads}


# ========================================================= ROADSIDE / BIDS ====
@api.post("/vendor/service-area")
async def set_service_area(data: ServiceAreaIn, user: dict = Depends(require("vendor", "admin"))):
    """A vendor's base location + how far they're willing to travel — this
    is what determines which roadside jobs they get notified about."""
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"service_latitude": data.latitude, "service_longitude": data.longitude, "service_radius_mi": data.radius_mi}},
    )
    return {"ok": True}


@api.post("/requests")
async def create_request(data: RequestIn, user: dict = Depends(get_current_user)):
    req = {
        "id": str(uuid.uuid4()),
        "poster_id": user["id"],
        "poster_name": user["name"],
        **data.dict(),
        "status": "open",
        "accepted_bid_id": None,
        "created_at": now_iso(),
    }
    await db.requests.insert_one(dict(req))
    req.pop("_id", None)

    # Auto-notify every vendor whose own declared service area actually
    # covers this job — not a blast to every vendor nationwide.
    if data.latitude is not None and data.longitude is not None:
        vendors = await db.users.find(
            {"role": "vendor", "service_latitude": {"$exists": True}, "service_longitude": {"$exists": True}, "service_radius_mi": {"$exists": True}},
            {"_id": 0, "id": 1, "service_latitude": 1, "service_longitude": 1, "service_radius_mi": 1},
        ).to_list(1000)
        for v in vendors:
            dist = haversine_miles(data.latitude, data.longitude, v["service_latitude"], v["service_longitude"])
            if dist <= v["service_radius_mi"]:
                await notify(
                    v["id"],
                    f"New {data.category} job {round(dist)} mi away",
                    f"{req['title']} \u2014 {data.location}",
                    "new_roadside_job",
                    {"request_id": req["id"]},
                )
    return req


@api.get("/requests")
async def list_requests(user: dict = Depends(get_current_user)):
    # vendors see open requests within their own service area (if they've set
    # one), sorted nearest-first; others see their own posted requests.
    if user["role"] in ("vendor", "admin"):
        items = await db.requests.find({"status": "open"}, {"_id": 0}).sort("created_at", -1).to_list(200)
        fresh = await db.users.find_one({"id": user["id"]}, {"_id": 0, "service_latitude": 1, "service_longitude": 1, "service_radius_mi": 1})
        if fresh and fresh.get("service_latitude") is not None:
            in_range = []
            for r in items:
                if r.get("latitude") is not None:
                    dist = haversine_miles(fresh["service_latitude"], fresh["service_longitude"], r["latitude"], r["longitude"])
                    if dist <= fresh["service_radius_mi"]:
                        r["distance_mi"] = round(dist, 1)
                        in_range.append(r)
                else:
                    in_range.append(r)  # no coordinates on this request — can't filter, show it anyway
            in_range.sort(key=lambda r: r.get("distance_mi", 999999))
            items = in_range
    else:
        items = await db.requests.find({"poster_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)
    for it in items:
        it["bid_count"] = await db.bids.count_documents({"request_id": it["id"]})
    return items


@api.get("/requests/{rid}")
async def get_request(rid: str, user: dict = Depends(get_current_user)):
    req = await db.requests.find_one({"id": rid}, {"_id": 0})
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")
    bids = await db.bids.find({"request_id": rid}, {"_id": 0}).sort("price", 1).to_list(200)
    req["bids"] = bids
    return req


@api.post("/requests/{rid}/bids")
async def create_bid(rid: str, data: BidIn, user: dict = Depends(require("vendor", "admin"))):
    req = await db.requests.find_one({"id": rid})
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")
    if req["status"] != "open":
        raise HTTPException(status_code=400, detail="This request is no longer open")
    bid = {
        "id": str(uuid.uuid4()),
        "request_id": rid,
        "vendor_id": user["id"],
        "vendor_name": user["name"],
        **data.dict(),
        "status": "pending",
        "created_at": now_iso(),
    }
    await db.bids.insert_one(dict(bid))
    bid.pop("_id", None)
    await notify(
        req["poster_id"],
        "New bid received",
        f"{user['name']} bid ${data.price:g} on {req['title']} (ETA {data.eta}).",
        "bid_received",
        {"request_id": rid},
    )
    return bid


@api.post("/requests/{rid}/accept")
async def accept_bid(rid: str, data: AcceptBidIn, user: dict = Depends(get_current_user)):
    """Accepting a bid now means paying for it — same pattern as booking
    payment. This creates a Stripe Checkout session; the bid/request only
    actually move to 'accepted'/'awarded' once the webhook confirms payment."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Payments are not configured yet")
    req = await db.requests.find_one({"id": rid})
    if not req or req["poster_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Request not found")
    if req["status"] != "open":
        raise HTTPException(status_code=400, detail="This job is no longer open")
    bid = await db.bids.find_one({"id": data.bid_id, "request_id": rid})
    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")

    vendor = await db.users.find_one({"id": bid["vendor_id"]}, {"_id": 0, "stripe_account_id": 1})
    vendor_acct = (vendor or {}).get("stripe_account_id")
    if not vendor_acct:
        raise HTTPException(status_code=400, detail="This vendor hasn't connected a payout account yet")

    settings = await get_settings()
    rate = settings.get("roadside_commission_rate", 0.08)
    price_cents = int(round(bid["price"] * 100))
    app_cut_cents = int(round(price_cents * rate))

    def _create_session():
        return stripe.checkout.Session.create(
            mode="payment",
            customer_creation="always",
            line_items=[{
                "price_data": {"currency": "usd", "product_data": {"name": req["title"]}, "unit_amount": price_cents},
                "quantity": 1,
            }],
            payment_intent_data={
                "application_fee_amount": app_cut_cents,
                "transfer_data": {"destination": vendor_acct},
            },
            success_url=f"{FRONTEND_URL}/request/{rid}?paid=1",
            cancel_url=f"{FRONTEND_URL}/request/{rid}",
            metadata={"request_id": rid, "bid_id": data.bid_id},
        )

    try:
        session = await run_in_threadpool(_create_session)
    except Exception as e:
        logger.error(f"stripe checkout failed: {e}")
        raise HTTPException(status_code=502, detail="Could not start checkout")
    return {"checkout_url": session.url}


# ========================================================= DRIVER HIRING ======
# A completely separate marketplace from truck/trailer rental: owners post
# open driving jobs (free — RigRent doesn't charge employers to post), and
# truckers who opt in build a simple profile and apply. Structurally the
# same shape as the roadside requests/bids system above (poster + applicants).
@api.post("/driver-profile")
async def update_driver_profile(data: DriverProfileIn, user: dict = Depends(require("renter", "admin"))):
    # Merge rather than overwrite — a profile edit shouldn't wipe out
    # last_location/last_location_at, which are written separately by the
    # live GPS reporting endpoint below.
    existing = (user.get("driver_profile") or {})
    merged = {**data.dict(), "last_location": existing.get("last_location"), "last_location_at": existing.get("last_location_at")}
    await db.users.update_one({"id": user["id"]}, {"$set": {"driver_profile": merged}})
    return {"ok": True, "driver_profile": merged}


@api.post("/driver-profile/location")
async def report_driver_location(data: DriverLocationIn, user: dict = Depends(require("renter", "admin"))):
    """Live GPS ping from a driver's app, sent periodically while the app is
    open (foreground only — not a background task). Stored in MongoDB with a
    2dsphere index, same geospatial approach already used for listings'
    "near me" search and vendor service areas — no Google Maps/Places and no
    separate location-store service (Redis) needed. A driver only shows up
    to owners browsing /drivers if they're also open_to_work; this endpoint
    itself doesn't gate on that, so toggling it off still just hides them
    from search rather than silently going stale."""
    if not user.get("driver_profile"):
        raise HTTPException(status_code=400, detail="Set up your driver profile first")
    point = {"type": "Point", "coordinates": [data.longitude, data.latitude]}
    await db.users.update_one(
        {"id": user["id"]},
        {"$set": {"driver_profile.last_location": point, "driver_profile.last_location_at": now_iso()}},
    )
    return {"ok": True}


@api.get("/drivers")
async def list_drivers(
    cdl_class: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    radius_mi: Optional[float] = None,
    user: dict = Depends(require("owner", "admin")),
):
    """Owners browse truckers who've opted in to being found for hire.
    Phone numbers are intentionally left out of the list view — shown only
    on an individual driver's profile page, where there's clear intent to
    actually reach out, not on a casual scroll. Each driver's last_location
    (if they've had the app open recently) is included so an owner can see
    roughly where available drivers currently are, and lat/lng sorts by
    real distance via the same MongoDB geospatial approach used for
    listings' "near me" search."""
    query = {"role": "renter", "driver_profile.open_to_work": True}
    if cdl_class:
        query["driver_profile.cdl_class"] = cdl_class

    if lat is not None and lng is not None:
        geo_query = dict(query)
        geo_query["driver_profile.last_location"] = {"$exists": True}
        pipeline = [
            {
                "$geoNear": {
                    "near": {"type": "Point", "coordinates": [lng, lat]},
                    "distanceField": "distance_meters",
                    "spherical": True,
                    "key": "driver_profile.last_location",
                    "query": geo_query,
                    **({"maxDistance": radius_mi * 1609.34} if radius_mi else {}),
                }
            },
            {"$project": {"_id": 0, "id": 1, "name": 1, "driver_profile": 1, "renter_rating": 1, "renter_rating_count": 1, "license_verified": 1, "distance_meters": 1}},
            {"$limit": 200},
        ]
        items = await db.users.aggregate(pipeline).to_list(200)
        for item in items:
            item["distance_mi"] = round(item.pop("distance_meters", 0) / 1609.34, 1)
    else:
        items = await db.users.find(
            query, {"_id": 0, "id": 1, "name": 1, "driver_profile": 1, "renter_rating": 1, "renter_rating_count": 1, "license_verified": 1}
        ).to_list(200)

    for item in items:
        if item.get("driver_profile"):
            item["driver_profile"].pop("phone_number", None)
    return items


@api.get("/users/{uid}/driver-profile")
async def get_driver_profile(uid: str, user: dict = Depends(get_current_user)):
    target = await db.users.find_one(
        {"id": uid}, {"_id": 0, "id": 1, "name": 1, "driver_profile": 1, "renter_rating": 1, "renter_rating_count": 1, "license_verified": 1}
    )
    if not target:
        raise HTTPException(status_code=404, detail="Driver not found")
    # Contact info only visible to owners/admins with a real reason to reach out.
    if user["role"] not in ("owner", "admin") and target.get("driver_profile"):
        target["driver_profile"].pop("phone_number", None)
    return target


@api.post("/driver-jobs")
async def create_driver_job(data: DriverJobIn, user: dict = Depends(require("owner", "admin"))):
    job = {
        "id": str(uuid.uuid4()),
        "poster_id": user["id"],
        "poster_name": user["name"],
        **data.dict(),
        "status": "open",
        "hired_application_id": None,
        "created_at": now_iso(),
    }
    await db.driver_jobs.insert_one(dict(job))
    job.pop("_id", None)
    return job


@api.get("/driver-jobs")
async def list_driver_jobs(user: dict = Depends(get_current_user)):
    if user["role"] in ("renter", "admin"):
        items = await db.driver_jobs.find({"status": "open"}, {"_id": 0}).sort("created_at", -1).to_list(200)
    else:
        items = await db.driver_jobs.find({"poster_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)
    return items


@api.get("/driver-jobs/{jid}")
async def get_driver_job(jid: str, user: dict = Depends(get_current_user)):
    job = await db.driver_jobs.find_one({"id": jid}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["poster_id"] == user["id"]:
        applications = await db.driver_applications.find({"job_id": jid}, {"_id": 0}).sort("created_at", -1).to_list(200)
        job["applications"] = applications
    else:
        mine = await db.driver_applications.find_one({"job_id": jid, "driver_id": user["id"]}, {"_id": 0})
        job["my_application"] = mine
    return job


@api.post("/driver-jobs/{jid}/apply")
async def apply_to_driver_job(jid: str, data: DriverApplicationIn, user: dict = Depends(require("renter", "admin"))):
    job = await db.driver_jobs.find_one({"id": jid})
    if not job or job["status"] != "open":
        raise HTTPException(status_code=404, detail="Job not found or no longer open")
    existing = await db.driver_applications.find_one({"job_id": jid, "driver_id": user["id"]})
    if existing:
        raise HTTPException(status_code=400, detail="You already applied to this job")

    application = {
        "id": str(uuid.uuid4()),
        "job_id": jid,
        "driver_id": user["id"],
        "driver_name": user["name"],
        "note": data.note,
        "status": "pending",
        "created_at": now_iso(),
    }
    await db.driver_applications.insert_one(dict(application))
    application.pop("_id", None)
    await notify(job["poster_id"], "New driver application", f"{user['name']} applied to {job['title']}.", "driver_application", {"job_id": jid})
    return application


@api.post("/driver-jobs/{jid}/hire")
async def hire_driver(jid: str, data: AcceptBidIn, user: dict = Depends(get_current_user)):
    """Reuses AcceptBidIn's shape ({bid_id}) — here bid_id is the application
    id. Hiring now means paying a flat placement fee — no percentage, since
    there's no structured dollar amount for a driving job the way there is
    for a rental or a repair bid. Posting a job itself is still free; the fee
    only applies once you actually hire someone. The fee goes entirely to
    RigRent (no other party to split it with), so no Connect transfer needed."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Payments are not configured yet")
    job = await db.driver_jobs.find_one({"id": jid})
    if not job or job["poster_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "open":
        raise HTTPException(status_code=400, detail="This job is no longer open")
    application = await db.driver_applications.find_one({"id": data.bid_id, "job_id": jid})
    if not application:
        raise HTTPException(status_code=404, detail="Application not found")

    settings = await get_settings()
    fee = settings.get("driver_placement_fee", 49.0)
    fee_cents = int(round(fee * 100))

    def _create_session():
        return stripe.checkout.Session.create(
            mode="payment",
            customer_creation="always",
            line_items=[{
                "price_data": {"currency": "usd", "product_data": {"name": f"Placement fee \u2014 {job['title']}"}, "unit_amount": fee_cents},
                "quantity": 1,
            }],
            success_url=f"{FRONTEND_URL}/driver-jobs/{jid}?hired=1",
            cancel_url=f"{FRONTEND_URL}/driver-jobs/{jid}",
            metadata={"job_id": jid, "application_id": data.bid_id},
        )

    try:
        session = await run_in_threadpool(_create_session)
    except Exception as e:
        logger.error(f"stripe checkout failed: {e}")
        raise HTTPException(status_code=502, detail="Could not start checkout")
    return {"checkout_url": session.url}


# ================================================================= ADMIN ======
@api.post("/admin/reseed-listings")
async def admin_reseed_listings(user: dict = Depends(require("admin"))):
    """Wipes the demo listings and re-inserts them fresh from the current seed
    data (e.g. after updating a demo listing's photos in code)."""
    if not demo_seed_enabled():
        raise HTTPException(status_code=403, detail="Demo data is disabled")
    result = await db.listings.delete_many({})
    await seed()
    count = await db.listings.count_documents({})
    return {"ok": True, "deleted": result.deleted_count, "reseeded": count}


@api.get("/admin/verifications")
async def admin_verifications(user: dict = Depends(require("admin"))):
    items = await db.verifications.find({}, {"_id": 0, "extracted": 1, "id": 1, "user_id": 1, "doc_type": 1, "status": 1, "expired": 1, "storage_path": 1, "admin_reviewed": 1, "admin_note": 1, "created_at": 1}).sort("created_at", -1).to_list(200)
    return items


@api.post("/admin/verifications/{vid}/review")
async def review_verification(vid: str, data: ReviewIn, user: dict = Depends(require("admin"))):
    rec = await db.verifications.find_one({"id": vid})
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    decision = data.decision or ("approve" if data.approved else "reject")
    new_status = {"approve": "verified", "reject": "rejected", "request_resubmission": "resubmission_requested"}[decision]
    passed = decision == "approve"
    await db.verifications.update_one({"id": vid}, {"$set": {"status": new_status, "admin_reviewed": True, "admin_note": data.note}})
    bool_field = "license_verified" if rec["doc_type"] == "license" else "insurance_verified"
    status_field = "license_status" if rec["doc_type"] == "license" else "insurance_status"
    note_field = "license_note" if rec["doc_type"] == "license" else "insurance_note"
    await db.users.update_one(
        {"id": rec["user_id"]},
        {"$set": {bool_field: passed, status_field: new_status, note_field: data.note or None}},
    )
    await notify(
        rec["user_id"],
        "Verification update" if passed else ("Resubmission requested" if decision == "request_resubmission" else "Verification rejected"),
        data.note or (f"Your {rec['doc_type']} is now verified." if passed else f"Your {rec['doc_type']} needs attention."),
        "verification_update",
        {"verification_id": vid, "status": new_status},
    )
    return {"ok": True, "status": new_status}


# ================================================================= SEED ========
DEMO_ACCOUNTS = [
    ("RigRent Admin", "admin@rigrent.com", "Admin12345!", "admin"),
    ("Titan Fleet Co.", "owner@rigrent.com", "Owner12345!", "owner"),
    ("John Trucker", "renter@rigrent.com", "Renter12345!", "renter"),
    ("RoadHelp Towing", "vendor@rigrent.com", "Vendor12345!", "vendor"),
]


def demo_seed_enabled() -> bool:
    """Demo accounts/listings (with publicly known passwords) are created only
    when SEED_DEMO_DATA is explicitly set to a truthy value."""
    return os.environ.get("SEED_DEMO_DATA", "").strip().lower() in ("1", "true", "yes", "on")


async def bootstrap_admin():
    """Create or update the real admin from ADMIN_EMAIL / ADMIN_PASSWORD."""
    email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", "")
    if not email or not password:
        return
    if len(password) < 10:
        logger.error("ADMIN_PASSWORD must be at least 10 characters; admin not bootstrapped")
        return
    u = await db.users.find_one({"email": email})
    if u:
        updates = {"role": "admin", "active": True}
        try:
            same = pwd_context.verify(password, u.get("password_hash") or "")
        except Exception:
            same = False
        if not same:
            updates["password_hash"] = pwd_context.hash(password)
        await db.users.update_one({"id": u["id"]}, {"$set": updates})
        return
    await db.users.insert_one({
        "id": str(uuid.uuid4()),
        "name": "RigRent Admin",
        "email": email,
        "password_hash": pwd_context.hash(password),
        "role": "admin",
        "active": True,
        "license_verified": False,
        "insurance_verified": False,
        "license_info": None,
        "insurance_info": None,
        "license_status": "not_submitted",
        "insurance_status": "not_submitted",
        "license_note": None,
        "insurance_note": None,
        "created_at": now_iso(),
    })
    logger.info("admin bootstrapped")


async def retire_demo_accounts():
    """When demo data is off, disable any demo account that still uses its
    published password, and hide the demo owner's listings."""
    admin_email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    for _name, email, password, _role in DEMO_ACCOUNTS:
        if email == admin_email:
            continue
        u = await db.users.find_one({"email": email})
        if not u or not u.get("active", True):
            continue
        try:
            still_public = pwd_context.verify(password, u.get("password_hash") or "")
        except Exception:
            still_public = False
        if still_public:
            await db.users.update_one({"id": u["id"]}, {"$set": {"active": False}})
            await db.listings.update_many({"owner_id": u["id"]}, {"$set": {"active": False}})
            logger.warning(f"disabled demo account {email}")


SAMPLE_OWNER_EMAIL = "sample-fleet@rigrent.invalid"


def sample_listings_enabled() -> bool:
    return os.environ.get("SEED_SAMPLE_LISTINGS", "").strip().lower() in ("1", "true", "yes", "on")


async def seed_sample_listings():
    """A few clearly-labelled sample listings so the marketplace is not empty
    (e.g. for App Store review). They belong to a non-loginable sample owner
    and cannot be booked (see create_booking)."""
    import secrets
    owner = await db.users.find_one({"email": SAMPLE_OWNER_EMAIL})
    if not owner:
        owner = {
            "id": str(uuid.uuid4()),
            "name": "RigRent Sample Fleet",
            "email": SAMPLE_OWNER_EMAIL,
            "password_hash": pwd_context.hash(secrets.token_urlsafe(32)),
            "role": "owner",
            "active": True,
            "license_verified": True,
            "insurance_verified": True,
            "license_info": None,
            "insurance_info": None,
            "license_status": "verified",
            "insurance_status": "verified",
            "license_note": None,
            "insurance_note": None,
            "created_at": now_iso(),
        }
        await db.users.insert_one(dict(owner))
    if await db.listings.count_documents({"sample": True, "deleted_at": None}) > 0:
        return
    samples = [
        ("Sample: Freightliner Cascadia Sleeper", "truck", "Semi", "Dallas, TX", 32.7767, -96.7970, 320, 2022, "Freightliner", "80,000 lb GVWR", "Long-haul sleeper cab, APU equipped. Sample listing for demonstration only.", "https://images.unsplash.com/photo-1779583074717-e60fa13131ce?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200", 2.20),
        ("Sample: 53ft Flatbed Trailer", "trailer", "Flatbed", "Phoenix, AZ", 33.4484, -112.0740, 110, 2020, "Fontaine", "48,000 lb", "Aluminum flatbed with straps and tarps. Sample listing for demonstration only.", "https://images.unsplash.com/photo-1740774017942-23f80f6477c5?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200", 1.75),
        ("Sample: Box Truck 26ft w/ Liftgate", "truck", "Box", "Chicago, IL", 41.8781, -87.6298, 180, 2023, "Isuzu", "12,000 lb", "Non-CDL box truck with liftgate. Sample listing for demonstration only.", "https://images.unsplash.com/photo-1592838064575-70ed626d3a0e?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200", 1.40),
    ]
    for i, (title, kind, cat, loc, lat, lng, rate, year, make, cap, desc, photo, ppm) in enumerate(samples):
        await db.listings.insert_one({
            "id": str(uuid.uuid4()),
            "owner_id": owner["id"],
            "owner_name": owner["name"],
            "title": title, "kind": kind, "category": cat, "location": loc,
            "latitude": lat, "longitude": lng,
            "geo": {"type": "Point", "coordinates": [lng, lat]},
            "daily_rate": rate, "year": year, "make": make, "capacity": cap,
            "description": desc, "photos": [photo],
            "price_per_mile": ppm,
            "rating": 0, "rating_count": 0,
            "dot_number": "SAMPLE", "mc_number": "", "vin": "", "plate": "",
            "insurance_provider": "Sample", "insurance_policy": "SAMPLE",
            "insurance_expiry": "2099-12-31",
            "sample": True,
            "active": True, "deleted_at": None, "created_at": now_iso(),
        })
    logger.info("sample listings created")


async def seed():
    await db.users.create_index("email", unique=True)
    await get_settings()
    await bootstrap_admin()
    if sample_listings_enabled():
        await seed_sample_listings()
    if not demo_seed_enabled():
        await retire_demo_accounts()
        logger.info("seed complete (demo data disabled)")
        return

    async def ensure_user(name, email, password, role):
        u = await db.users.find_one({"email": email})
        if u:
            return u
        doc = {
            "id": str(uuid.uuid4()),
            "name": name,
            "email": email,
            "password_hash": pwd_context.hash(password),
            "role": role,
            "active": True,
            "license_verified": role in ("owner", "vendor"),
            "insurance_verified": role in ("owner", "vendor"),
            "license_info": None,
            "insurance_info": None,
            "license_status": "verified" if role in ("owner", "vendor") else "not_submitted",
            "insurance_status": "verified" if role in ("owner", "vendor") else "not_submitted",
            "license_note": None,
            "insurance_note": None,
            "created_at": now_iso(),
        }
        await db.users.insert_one(dict(doc))
        return doc

    owner = None
    for _n, _e, _p, _r in DEMO_ACCOUNTS:
        _u = await ensure_user(_n, _e, _p, _r)
        if _r == "owner":
            owner = _u

    if await db.listings.count_documents({}) == 0:
        demo = [
            {
                "title": "Freightliner Cascadia Sleeper",
                "kind": "truck", "category": "Semi", "location": "Dallas, TX",
                "latitude": 32.7767, "longitude": -96.7970,
                "daily_rate": 320, "year": 2022, "make": "Freightliner", "capacity": "80,000 lb GVWR",
                "description": "Long-haul sleeper cab, APU equipped, fresh service. Ready for OTR.",
                "photos": ["https://images.unsplash.com/photo-1779583074717-e60fa13131ce?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200"],
            },
            {
                "title": "48ft Reefer Trailer",
                "kind": "trailer", "category": "Reefer", "location": "Atlanta, GA",
                "latitude": 33.7490, "longitude": -84.3880,
                "daily_rate": 145, "year": 2021, "make": "Utility", "capacity": "44,000 lb",
                "description": "Carrier reefer unit, continuous run, temp logging. Perfect for cold chain loads.",
                "photos": ["https://images.unsplash.com/photo-1601467995997-ac1ae9a8fff4?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200"],
            },
            {
                "title": "53ft Flatbed Trailer",
                "kind": "trailer", "category": "Flatbed", "location": "Phoenix, AZ",
                "latitude": 33.4484, "longitude": -112.0740,
                "daily_rate": 110, "year": 2020, "make": "Fontaine", "capacity": "48,000 lb",
                "description": "Aluminum flatbed with straps, chains and tarps included. Steel/lumber ready.",
                "photos": ["https://images.unsplash.com/photo-1740774017942-23f80f6477c5?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200"],
            },
            {
                "title": "Box Truck 26ft w/ Liftgate",
                "kind": "truck", "category": "Box", "location": "Chicago, IL",
                "latitude": 41.8781, "longitude": -87.6298,
                "daily_rate": 180, "year": 2023, "make": "Isuzu", "capacity": "12,000 lb",
                "description": "Non-CDL box truck, liftgate, e-track. Great for last mile and moves.",
                "photos": ["https://images.unsplash.com/photo-1592838064575-70ed626d3a0e?crop=entropy&cs=srgb&fm=jpg&q=85&w=1200"],
            },
        ]
        ppm_list = [2.20, 1.90, 1.75, 1.40]
        for i, d in enumerate(demo):
            lat, lng = d.pop("latitude", None), d.pop("longitude", None)
            geo = {"type": "Point", "coordinates": [lng, lat]} if lat is not None and lng is not None else None
            await db.listings.insert_one({
                "id": str(uuid.uuid4()),
                "owner_id": owner["id"],
                "owner_name": owner["name"],
                **d,
                "latitude": lat,
                "longitude": lng,
                **({"geo": geo} if geo else {}),
                "price_per_mile": ppm_list[i % len(ppm_list)],
                "rating": 0,
                "rating_count": 0,
                "dot_number": f"DOT-{3900000 + i * 137}",
                "mc_number": f"MC-{800000 + i * 91}",
                "vin": f"1FUJA6CG{i}7LME0000{i}",
                "plate": f"TX-RIG{i}00",
                "insurance_provider": ["Progressive Commercial", "Sentry", "Nationwide", "Great West"][i % 4],
                "insurance_policy": f"POL-{20260000 + i}",
                "insurance_expiry": "2027-03-31",
                "active": True,
                "deleted_at": None,
                "created_at": now_iso(),
            })
    logger.info("seed complete")


@app.on_event("startup")
async def on_startup():
    try:
        await seed()
    except Exception as e:
        logger.error(f"seed failed: {e}")
    try:
        await db.listings.create_index([("geo", "2dsphere")])
    except Exception as e:
        logger.error(f"geo index creation failed: {e}")
    try:
        await db.roster.create_index([("owner_id", 1), ("status", 1)])
        await db.roster.create_index([("owner_id", 1), ("driver_id", 1), ("status", 1)])
        await db.users.create_index([("subscription_id", 1)])
    except Exception as e:
        logger.error(f"roster/subscription index creation failed: {e}")
    try:
        await db.users.create_index([("driver_profile.last_location", "2dsphere")])
    except Exception as e:
        logger.error(f"driver location index creation failed: {e}")


@app.on_event("shutdown")
async def on_shutdown():
    client.close()


app.include_router(api)

_extra_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]
ALLOWED_ORIGINS = list({
    FRONTEND_URL.rstrip("/"),
    "https://truckxchange-frontend.vercel.app",
    "http://localhost:8081", "http://localhost:19006", "http://localhost:3000",
    *_extra_origins,
})
# The app authenticates with a bearer token (not cookies), and native apps ignore
# CORS, so only the known web origins need to be allowed.
app.add_middleware(
    CORSMiddleware,
    allow_credentials=False,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response
