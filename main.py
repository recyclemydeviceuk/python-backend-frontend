import asyncio
import os
import time
import json
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Form
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import RedirectResponse, JSONResponse
from pathlib import Path
from typing import Optional

from app.config.settings import settings
from app.config.database import connect_db, close_db
from app.config.constants import (
    EXCELLENT_CRITERIA,
    GOOD_CRITERIA,
    BROKEN_CRITERIA,
)
from app.routers import api_router
from app.utils.logger import logger


# ── Ensure required directories exist ─────────────────────────────────────────
for d in ["logs", "uploads", "uploads/images", "uploads/csv", "exports"]:
    Path(d).mkdir(parents=True, exist_ok=True)


# Mapping of every legacy / human-readable order status name (lower-cased)
# to the canonical workflow value the backend uses for emails + payment flip.
# Used by both the startup migration AND the legacy alias normalizer in
# app/routers/orders.py — keep them in sync.
_LEGACY_TO_CANONICAL_STATUS: dict = {
    "pending":             "RECEIVED",
    "received":            "RECEIVED",
    "new":                 "RECEIVED",
    "collected":           "DEVICE_RECEIVED",
    "received_device":     "DEVICE_RECEIVED",
    "device received":     "DEVICE_RECEIVED",
    "device_received":     "DEVICE_RECEIVED",
    "confirmed":           "INSPECTION_PASSED",
    "under review":        "INSPECTION_PASSED",
    "under_review":        "INSPECTION_PASSED",
    "reviewing":           "INSPECTION_PASSED",
    "inspection passed":   "INSPECTION_PASSED",
    "inspection_passed":   "INSPECTION_PASSED",
    "inspection failed":   "INSPECTION_FAILED",
    "inspection_failed":   "INSPECTION_FAILED",
    "completed":           "PAID",
    "complete":            "PAID",
    "paid":                "PAID",
    # "Cancelled" is retired in favour of "Returned" — map all legacy spellings
    # (and the old canonical CANCELLED value) onto RETURNED so existing orders
    # migrate automatically on the next boot.
    "cancelled":           "RETURNED",
    "canceled":            "RETURNED",
    "returned":            "RETURNED",
    "closed":              "CLOSED",
    "pack sent":           "PACK_SENT",
    "pack_sent":           "PACK_SENT",
    "payout ready":        "PAYOUT_READY",
    "payout_ready":        "PAYOUT_READY",
    "price revised":       "PRICE_REVISED",
    "price_revised":       "PRICE_REVISED",
    # Counter-offer leftover from an earlier admin path
    "counter_offered":     "PRICE_REVISED",
    "counter offered":     "PRICE_REVISED",
}


def _clean_status_string(raw) -> str:
    """Strip Python enum repr prefixes ('OrderStatus.RECEIVED' -> 'RECEIVED')
    AND map any legacy human-readable name back to the canonical value."""
    if raw is None:
        return ""
    s = str(raw).strip()
    for prefix in ("OrderStatus.", "PaymentStatus.", "PostageMethod.",
                   "PaymentMethod.", "OrderSource.", "DeviceGrade.",
                   "CounterOfferStatus."):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    # Note: CANCELLED is intentionally NOT canonical anymore — a stored
    # "CANCELLED" therefore falls through to the legacy map below and becomes
    # RETURNED, migrating old orders on boot.
    canonical = {"RECEIVED", "PACK_SENT", "DEVICE_RECEIVED", "INSPECTION_PASSED",
                 "INSPECTION_FAILED", "PRICE_REVISED", "PAYOUT_READY", "PAID",
                 "CLOSED", "RETURNED"}
    if s.upper() in canonical:
        return s.upper()
    return _LEGACY_TO_CANONICAL_STATUS.get(s.lower(), s)


def _clean_payment_status_string(raw_snake, raw_camel, order_status) -> str:
    """Return the canonical payment status (PENDING / PAID) for an order row.

    Payment status must NEVER go through _LEGACY_TO_CANONICAL_STATUS — that
    map is for ORDER statuses and turns 'pending' into 'RECEIVED', which is
    exactly the corruption an earlier version of this migration wrote into
    every row's payment_status. Prefer whichever stored key already holds a
    valid value; otherwise derive from the workflow status (PAID → PAID).
    """
    for raw in (raw_snake, raw_camel):
        if raw is None:
            continue
        s = str(raw).strip()
        for prefix in ("PaymentStatus.", "OrderStatus."):
            if s.startswith(prefix):
                s = s[len(prefix):]
        s = s.upper()
        if s in {"PENDING", "PAID"}:
            # The app flips payment to PAID when the order is marked PAID —
            # honour that even if a stale PENDING is stored.
            if s == "PENDING" and str(order_status or "").upper() == "PAID":
                return "PAID"
            return s
    return "PAID" if str(order_status or "").upper() == "PAID" else "PENDING"


async def _seed_workflow_statuses():
    """End-to-end status migration. Runs on every startup, idempotent.

    1. CLEAN: any order whose `status` is a Python enum repr like
       'OrderStatus.RECEIVED' or a legacy name like 'Confirmed' is rewritten
       to the canonical workflow value (RECEIVED / INSPECTION_PASSED / etc.).
       Same treatment for payment_status.
    2. PRUNE: legacy OrderStatus rows ('Pending', 'Confirmed', 'Collected',
       'Under Review', 'Completed', etc.) are deleted so the admin Order
       Progress timeline only shows the canonical 10-step workflow.
    3. SEED: canonical OrderStatus + PaymentStatus rows are upserted with
       proper colours and sort order, so the React admin panel renders a
       clean, ordered, clickable progress bar.
    """
    from app.models.order import Order
    from app.models.order_status import OrderStatus
    from app.models.payment_status import PaymentStatus

    # ── 1. CLEAN existing order rows ───────────────────────────────────
    orders_coll = Order.get_motor_collection()
    cleaned = 0
    cursor = orders_coll.find({"status": {"$exists": True}})
    async for doc in cursor:
        raw_status = doc.get("status")
        new_status = _clean_status_string(raw_status) if raw_status else raw_status
        # Payment status gets its own cleaner (NOT the order-status legacy
        # map) and is written under BOTH key styles so legacy camelCase rows
        # and Python snake_case rows can never diverge again.
        new_pay = _clean_payment_status_string(
            doc.get("payment_status"), doc.get("paymentStatus"),
            new_status or raw_status,
        )
        updates = {}
        if new_status and new_status != raw_status:
            updates["status"] = new_status
        if new_pay != doc.get("payment_status") or new_pay != doc.get("paymentStatus"):
            updates["payment_status"] = new_pay
            updates["paymentStatus"] = new_pay
        if updates:
            await orders_coll.update_one({"_id": doc["_id"]}, {"$set": updates})
            cleaned += 1
    if cleaned:
        logger.info(f"[Status migration] Cleaned status on {cleaned} order row(s)")

    # ── 2. PRUNE legacy OrderStatus rows ───────────────────────────────
    canonical_values = {
        "RECEIVED", "PACK_SENT", "DEVICE_RECEIVED", "INSPECTION_PASSED",
        "INSPECTION_FAILED", "PRICE_REVISED", "PAYOUT_READY", "PAID",
        "CLOSED", "RETURNED",
    }
    existing_rows = await OrderStatus.find().to_list()
    removed = 0
    for row in existing_rows:
        row_value = (row.value or "").strip().upper()
        # Delete anything that isn't a canonical workflow value
        if row_value not in canonical_values:
            await row.delete()
            removed += 1
    if removed:
        logger.info(f"[Status migration] Removed {removed} legacy OrderStatus row(s)")

    # Also dedupe canonical rows (in case a previous seed inserted twice)
    by_value: dict = {}
    for row in await OrderStatus.find().to_list():
        v = (row.value or "").strip().upper()
        if v in by_value:
            await row.delete()
        else:
            by_value[v] = row

    # ── 3. SEED canonical OrderStatus rows (upsert) ────────────────────
    canonical_order_statuses = [
        ("Received",            "RECEIVED",            "bg-blue-100 text-blue-700",       1),
        ("Pack Sent",           "PACK_SENT",           "bg-indigo-100 text-indigo-700",   2),
        ("Device Received",     "DEVICE_RECEIVED",     "bg-purple-100 text-purple-700",   3),
        ("Inspection Passed",   "INSPECTION_PASSED",   "bg-emerald-100 text-emerald-700", 4),
        ("Inspection Failed",   "INSPECTION_FAILED",   "bg-rose-100 text-rose-700",       5),
        ("Price Revised",       "PRICE_REVISED",       "bg-amber-100 text-amber-700",     6),
        ("Payout Ready",        "PAYOUT_READY",        "bg-teal-100 text-teal-700",       7),
        ("Paid",                "PAID",                "bg-green-100 text-green-700",     8),
        ("Closed",              "CLOSED",              "bg-gray-100 text-gray-700",       9),
        ("Returned",            "RETURNED",            "bg-red-100 text-red-700",        10),
    ]
    for name, value, color, sort_order in canonical_order_statuses:
        existing = await OrderStatus.find_one(OrderStatus.value == value)
        if not existing:
            await OrderStatus(
                name=name, value=value, color=color,
                sort_order=sort_order, is_active=True,
            ).insert()
            logger.info(f"[Status seed] Created OrderStatus: {value}")
        else:
            # Keep name / colour / sort_order aligned with code on every boot
            existing.name = name
            existing.color = color
            existing.sort_order = sort_order
            existing.is_active = True
            await existing.save()

    # ── 4. PRUNE + SEED PaymentStatus collection ───────────────────────
    canonical_pay_values = {"PENDING", "PAID"}
    for row in await PaymentStatus.find().to_list():
        if (row.value or "").strip().upper() not in canonical_pay_values:
            await row.delete()

    canonical_payment_statuses = [
        ("Pending", "PENDING", "bg-amber-100 text-amber-700", 1),
        ("Paid",    "PAID",    "bg-green-100 text-green-700", 2),
    ]
    for name, value, color, sort_order in canonical_payment_statuses:
        existing = await PaymentStatus.find_one(PaymentStatus.value == value)
        if not existing:
            await PaymentStatus(
                name=name, value=value, color=color,
                sort_order=sort_order, is_active=True,
            ).insert()
            logger.info(f"[Status seed] Created PaymentStatus: {value}")
        else:
            existing.name = name
            existing.color = color
            existing.sort_order = sort_order
            existing.is_active = True
            await existing.save()


async def _seed_admins():
    from app.models.admin import Admin
    from app.config.constants import AdminRole
    # Admin login emails come from ADMIN_LOGIN_EMAILS in .env (comma-separated)
    for email in settings.admin_login_emails_list:
        exists = await Admin.find_one(Admin.email == email)
        if not exists:
            username = email.split("@")[0]
            await Admin(email=email, username=username, role=AdminRole.ADMIN, is_active=True).insert()
            logger.info(f"[Admin seed] Created admin: {email}")
        else:
            # Ensure existing admin is active
            if not exists.is_active or exists.role != AdminRole.ADMIN:
                exists.is_active = True
                exists.role = AdminRole.ADMIN
                await exists.save()
                logger.info(f"[Admin seed] Updated admin to active: {email}")
            else:
                logger.info(f"[Admin seed] Already exists: {email}")


# Standard buyback ratios used to derive missing grade prices.
# Apple / Samsung wholesale market averages: New ≈ 1.15× Good, Broken ≈ 0.4× Good.
PRICING_RATIO_NEW_OVER_GOOD = 1.15
PRICING_RATIO_BROKEN_OVER_GOOD = 0.40


def _compute_hierarchy(raw_new: float, raw_good: float, raw_broken: float) -> Optional[dict]:
    """Given the three raw grade prices off a Pricing row, return the
    canonical {gradeNew, gradeGood, gradeBroken} dict that satisfies
    gradeNew >= gradeGood >= gradeBroken.

    Strategy:
      • Drop zeros; sort the remaining values descending.
      • 3 non-zero values  → assign descending (highest→New, lowest→Broken)
      • 2 non-zero values  → assign highest→New, next→Good, derive Broken
      • 1 non-zero value   → use as Good anchor, derive New (×1.15), Broken (×0.4)
      • 0 non-zero values  → return None (row has no pricing, leave alone)
    """
    non_zero = sorted([p for p in (raw_new, raw_good, raw_broken) if p > 0],
                      reverse=True)
    if len(non_zero) >= 3:
        return {
            "gradeNew":    round(non_zero[0], 2),
            "gradeGood":   round(non_zero[1], 2),
            "gradeBroken": round(non_zero[2], 2),
        }
    if len(non_zero) == 2:
        return {
            "gradeNew":    round(non_zero[0], 2),
            "gradeGood":   round(non_zero[1], 2),
            "gradeBroken": round(non_zero[1] * PRICING_RATIO_BROKEN_OVER_GOOD, 2),
        }
    if len(non_zero) == 1:
        anchor = non_zero[0]
        return {
            "gradeNew":    round(anchor * PRICING_RATIO_NEW_OVER_GOOD, 2),
            "gradeGood":   round(anchor, 2),
            "gradeBroken": round(anchor * PRICING_RATIO_BROKEN_OVER_GOOD, 2),
        }
    return None


async def _seed_device_conditions():
    """Force the DeviceCondition collection to hold EXACTLY the three
    canonical conditions the customer-facing site uses, in the right
    sort-order so the admin pricing grid columns line up with the public
    condition page:

        sort_order=1  ->  name='New / Excellent'   value='NEW'
        sort_order=2  ->  name='Good'              value='GOOD'
        sort_order=3  ->  name='Broken / Faulty'   value='BROKEN'

    Why:
      Legacy seed data left the collection with rows like
      [Broken, Poor, Good]. Combined with the AdminPricing.tsx bug that
      mapped each condition column to gradeNew/gradeGood/gradeBroken by
      sort-order index, the admin entering "Broken=160" actually wrote
      gradeNew=160 — flipping the entire MSP feed so it showed
      NEW=160, BROKEN=695 (totally inverted).

      Once these three canonical rows exist with the right sort_order AND
      the AdminPricing column→field mapping is moved to name-based
      (separate commit on the admin panel), the admin grid columns match
      the customer-facing labels exactly and the feed exposes the right
      hierarchy.

    Idempotent. Safe to run on every boot.
    """
    from app.models.device_condition import DeviceCondition

    canonical = [
        ("NEW",    "New / Excellent", EXCELLENT_CRITERIA, 1),
        ("GOOD",   "Good",            GOOD_CRITERIA,      2),
        ("BROKEN", "Broken / Faulty", BROKEN_CRITERIA,    3),
    ]
    canonical_values = {v for v, _, _, _ in canonical}

    # 1. Remove every legacy row (e.g. 'Poor', 'Mint', 'Used') so admins
    #    never see them in the pricing grid again.
    removed = 0
    for row in await DeviceCondition.find().to_list():
        if (row.value or "").strip().upper() not in canonical_values:
            await row.delete()
            removed += 1
    if removed:
        logger.info(f"[DeviceCondition seed] Removed {removed} legacy condition row(s)")

    # 2. Deduplicate canonical rows (a previous seed may have inserted twice)
    seen: dict = {}
    for row in await DeviceCondition.find().to_list():
        v = (row.value or "").strip().upper()
        if v in seen:
            await row.delete()
        else:
            seen[v] = row

    # 3. Upsert the canonical rows with the right name, description and sort_order
    for value, name, description, sort_order in canonical:
        existing = await DeviceCondition.find_one(DeviceCondition.value == value)
        if not existing:
            await DeviceCondition(
                name=name, value=value, description=description,
                sort_order=sort_order, is_active=True,
            ).insert()
            logger.info(f"[DeviceCondition seed] Created: {value} ({name})")
        else:
            existing.name = name
            existing.description = description
            existing.sort_order = sort_order
            existing.is_active = True
            await existing.save()


async def _migrate_pricing_hierarchy() -> dict:
    """Rewrite every Pricing row so gradeNew >= gradeGood >= gradeBroken.

    Aggressive — fixes EVERY row that has at least one non-zero grade
    price, not just rows that happen to be out of order. This is what
    the customer-facing condition page now relies on:
        New / Excellent  → always the highest price
        Good             → always the middle price
        Broken / Faulty  → always the lowest price

    For rows where only one or two columns were populated, derives the
    missing values using the standard buyback ratios (New = Good × 1.15,
    Broken = Good × 0.4) so admins see sensible prices in every column
    instead of zeros.

    Writes both camelCase (`gradeNew`) and snake_case (`grade_new`) keys
    so every legacy reader (Beanie alias, CSV exporter, ssr template)
    stays in sync.

    Idempotent: already-canonical rows are detected and skipped. Returns
    a small stats dict that the boot logs print, useful for verifying the
    migration actually ran in production.
    """
    from app.models.pricing import Pricing
    coll = Pricing.get_motor_collection()
    examined = fixed = skipped_empty = 0
    cursor = coll.find({})
    async for doc in cursor:
        examined += 1
        new    = float(doc.get("gradeNew")    or doc.get("grade_new")    or 0)
        good   = float(doc.get("gradeGood")   or doc.get("grade_good")   or 0)
        broken = float(doc.get("gradeBroken") or doc.get("grade_broken") or 0)

        canonical = _compute_hierarchy(new, good, broken)
        if canonical is None:
            skipped_empty += 1
            continue

        # Skip if the row already has these exact canonical values stored
        # under both naming conventions — saves a Mongo round trip.
        already_canonical = (
            float(doc.get("gradeNew",    0) or 0) == canonical["gradeNew"]    and
            float(doc.get("gradeGood",   0) or 0) == canonical["gradeGood"]   and
            float(doc.get("gradeBroken", 0) or 0) == canonical["gradeBroken"] and
            float(doc.get("grade_new",    0) or 0) == canonical["gradeNew"]    and
            float(doc.get("grade_good",   0) or 0) == canonical["gradeGood"]   and
            float(doc.get("grade_broken", 0) or 0) == canonical["gradeBroken"]
        )
        if already_canonical:
            continue

        await coll.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "gradeNew":     canonical["gradeNew"],
                "gradeGood":    canonical["gradeGood"],
                "gradeBroken":  canonical["gradeBroken"],
                "grade_new":    canonical["gradeNew"],
                "grade_good":   canonical["gradeGood"],
                "grade_broken": canonical["gradeBroken"],
            }},
        )
        fixed += 1

    stats = {"examined": examined, "fixed": fixed, "skipped_empty": skipped_empty}
    if fixed:
        logger.info(
            f"[Pricing migration] Enforced NEW>=GOOD>=BROKEN on {fixed} of "
            f"{examined} pricing row(s); skipped {skipped_empty} empty row(s)"
        )
    else:
        logger.info(
            f"[Pricing migration] All {examined - skipped_empty} priced row(s) "
            f"already satisfy NEW>=GOOD>=BROKEN; skipped {skipped_empty} empty"
        )
    return stats


# Partner source IPs we record in the whitelist. RECORDED, NOT ENFORCED — the
# API gateway deliberately does not block un-whitelisted callers (see
# app/middleware/partner_auth.py). These entries drive the `ip_whitelisted`
# flag on ApiLog and the /api/gateway/test response, which is what lets a
# partner confirm we see them arriving from the ranges they told us about.
_SEED_WHITELIST_IPS: list = [
    # MONY Group (MoneySuperMarket) AWS Landing Zone — supplied 20/08/2026 for
    # the Mobile Recycling ordering-system re-platform. Used for BOTH their
    # test and live environments.
    ("91.102.184.0/24", "MONY Group AWS Landing Zone (primary)"),
    ("91.102.185.0/24", "MONY Group AWS Landing Zone (backup)"),
    # DecisionTech DOP test IPs, per their existing integration guide.
    ("35.189.124.202", "DecisionTech DOP test"),
    ("109.176.94.116", "DecisionTech DOP test"),
    ("109.176.117.84", "DecisionTech DOP test"),
    ("35.197.205.228", "DecisionTech DOP test"),
]


async def _seed_ip_whitelist():
    """Insert known partner source IPs / ranges. Idempotent — runs every boot."""
    from app.models.ip_whitelist import IpWhitelist

    added = 0
    for ip_address, label in _SEED_WHITELIST_IPS:
        try:
            if not IpWhitelist.is_valid(ip_address):
                logger.warning(f"Skipping invalid whitelist seed entry: {ip_address}")
                continue
            existing = await IpWhitelist.find_one(IpWhitelist.ip_address == ip_address)
            if existing:
                continue
            await IpWhitelist(
                ip_address=ip_address,
                label=label,
                description="Seeded at startup. Recorded for logging only — not enforced.",
            ).insert()
            added += 1
        except Exception as e:
            logger.warning(f"Could not seed whitelist entry {ip_address}: {e}")

    if added:
        logger.info(f"IP whitelist seeded: {added} new entr{'y' if added == 1 else 'ies'}.")


# ── Lifespan (startup / shutdown) ─────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("=================================")
    logger.info(f"  {settings.APP_NAME} v{settings.APP_VERSION}")
    logger.info(f"  Environment : {settings.ENVIRONMENT}")
    logger.info(f"  Port        : {settings.PORT}")
    logger.info("=================================")
    await connect_db()
    await _seed_admins()
    await _seed_workflow_statuses()
    await _seed_device_conditions()
    await _seed_ip_whitelist()
    await _migrate_pricing_hierarchy()
    # Warm the home/sell device list so the first visitor isn't the one waiting.
    asyncio.create_task(_refresh_devices_cache_quietly())
    yield
    await close_db()
    logger.info("Server shut down gracefully.")


# ── FastAPI App ────────────────────────────────────────────────────────────────
app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="CashMyMobile REST API — FastAPI / Python backend",
    docs_url="/docs" if settings.NODE_ENV != "production" else None,
    redoc_url="/redoc" if settings.NODE_ENV != "production" else None,
    lifespan=lifespan,
)

# ── Custom Middleware ──────────────────────────────────────────────────────────
# ── CORS ───────────────────────────────────────────────────────────────────────
# Add CORS last so it runs FIRST (Starlette runs middleware in reverse order)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=86400,  # Cache preflight for 24 hours
)

# ── Static Files ───────────────────────────────────────────────────────────────
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")
app.mount("/exports", StaticFiles(directory="exports"), name="exports")

# ── Global validation-error handler ────────────────────────────────────────────
# Pydantic body validation failures normally return an opaque 422 — partners
# integrating against /api/gateway only see "UnprocessableEntity" and have no
# way to know which field was wrong. This handler always returns a parseable
# JSON body that names the offending field(s).
@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors() or []
    # Build a human-readable summary of what went wrong
    summary_parts = []
    for err in errors:
        loc = ".".join(str(p) for p in err.get("loc", []) if p not in ("body",))
        msg = err.get("msg", "invalid")
        summary_parts.append(f"{loc}: {msg}" if loc else msg)
    summary = "; ".join(summary_parts) or "Request validation failed."

    # Best-effort: log gateway validation failures into the API log so admins
    # can debug what partners are actually sending.
    if request.url.path.startswith("/api/gateway"):
        try:
            from app.models.api_log import ApiLog
            raw_body = ""
            try:
                raw_bytes = await request.body()
                raw_body = raw_bytes.decode("utf-8", errors="replace")[:4000]
            except Exception:
                pass
            await ApiLog(
                method=request.method,
                endpoint=str(request.url.path),
                status_code=422,
                source_ip=request.client.host if request.client else "unknown",
                payload=raw_body or json.dumps({"errors": errors}, default=str)[:4000],
                error=summary,
                response_time=0,
                success=False,
                order_number=None,
            ).insert()
        except Exception:
            pass

    return JSONResponse(
        status_code=422,
        content={
            "success": False,
            "error": summary,
            "message": summary,
            "errors": [
                {
                    "field": ".".join(str(p) for p in e.get("loc", []) if p not in ("body",)),
                    "message": e.get("msg"),
                    "type": e.get("type"),
                }
                for e in errors
            ],
        },
    )


# ── API Routes ─────────────────────────────────────────────────────────────────
app.include_router(api_router, prefix="/api")

# ── Admin Panel SSR Routes ──────────────────────────────────────────────────────
from app.routers.admin_panel import router as admin_panel_router
app.include_router(admin_panel_router)

# ── Frontend Static Files ──────────────────────────────────────────────────────
_frontend_dir = Path(__file__).parent / "corefrontend"
_templates_dir = _frontend_dir / "templates"

if _frontend_dir.exists():
    _css_dir = _frontend_dir / "css"
    _js_dir = _frontend_dir / "js"
    if _css_dir.exists():
        app.mount("/css", StaticFiles(directory=str(_css_dir)), name="frontend-css")
    if _js_dir.exists():
        app.mount("/js", StaticFiles(directory=str(_js_dir)), name="frontend-js")
    app.mount("/static-frontend", StaticFiles(directory=str(_frontend_dir)), name="frontend-static")

templates = Jinja2Templates(directory=str(_templates_dir))

# Expose support contact details to every template so we can change them in
# one place (settings.SUPPORT_EMAIL / OFFICE_HOURS) without hunting through the
# templates. There is deliberately no support_phone global: every enquiry is
# handled by email, and the click-to-call CTAs were removed from the public
# site (contact, footer, counter-offer, complaint, sell-success pages).
templates.env.globals["support_email"] = settings.SUPPORT_EMAIL or "support@cashmymobile.co.uk"
templates.env.globals["office_hours"] = settings.OFFICE_HOURS
templates.env.globals["office_hours_note"] = settings.OFFICE_HOURS_NOTE


# ── Shared helpers ─────────────────────────────────────────────────────────
def _pricing_query_for_device(device_id: str) -> dict:
    """Build a MongoDB `$or` filter that matches a pricing row's device_id
    regardless of which field-name convention or value-type was used when
    the row was inserted.

    Beanie's Pricing model has `device_id` with alias `deviceId` — so some
    rows in the DB carry `device_id` (snake), some `deviceId` (camel), and
    the value may be either a stringified ObjectId or an actual ObjectId.
    Querying only `{"deviceId": ObjectId(...)}` (the previous code) missed
    every row inserted via the CSV importer or via `device_id` snake case,
    which is why the public sell flow showed "No storage options available"
    for every device.
    """
    from bson import ObjectId
    sid = str(device_id)
    or_clauses = [{"device_id": sid}, {"deviceId": sid}]
    try:
        oid = ObjectId(sid)
        or_clauses.extend([{"device_id": oid}, {"deviceId": oid}])
    except Exception:
        pass
    return {"$or": or_clauses}


async def _pricing_for_device(device_id: str, extra_filters: Optional[dict] = None) -> list:
    """Fetch raw pricing rows for a device, tolerating every legacy field
    naming convention. `extra_filters` may be e.g. {"storage": "256GB"}."""
    from app.models.pricing import Pricing
    query: dict = _pricing_query_for_device(device_id)
    if extra_filters:
        query = {"$and": [query, extra_filters]}
    return await Pricing.get_motor_collection().find(query).to_list(length=None)


# The home and /sell pages both need every active device plus its best price.
# Building that read all devices (full model validation) and every pricing row
# on EVERY page view, which made the homepage take ~7s. Pricing changes rarely,
# so the result is cached briefly and rebuilt from a slim projection.
_DEVICES_CACHE_TTL = 60  # seconds; admin price edits show up within a minute
_devices_cache: dict = {"at": 0.0, "data": None}
_devices_cache_lock = asyncio.Lock()


async def _refresh_devices_cache():
    async with _devices_cache_lock:
        # Another task may have refreshed it while this one waited.
        if _devices_cache["data"] is not None and time.monotonic() - _devices_cache["at"] < _DEVICES_CACHE_TTL:
            return _devices_cache["data"]
        data = await _build_devices_with_prices()
        _devices_cache["data"] = data
        _devices_cache["at"] = time.monotonic()
        return data


async def _refresh_devices_cache_quietly():
    try:
        await _refresh_devices_cache()
    except Exception as e:  # keep serving the stale copy
        logger.warning(f"Background device cache refresh failed: {e}")


async def _get_devices_with_prices():
    # Stale-while-revalidate: once warm, visitors never wait for a rebuild.
    # An expired copy is served immediately and refreshed in the background.
    if _devices_cache["data"] is not None:
        if time.monotonic() - _devices_cache["at"] >= _DEVICES_CACHE_TTL and not _devices_cache_lock.locked():
            asyncio.create_task(_refresh_devices_cache_quietly())
        return _devices_cache["data"]
    return await _refresh_devices_cache()


async def _build_devices_with_prices():
    from app.models.device import Device
    from app.models.pricing import Pricing
    devices = await Device.find(Device.is_active == True).sort(-Device.created_at).to_list()
    # Read from the raw collection so we handle every legacy field naming
    # convention (deviceId vs device_id, gradeNew vs grade_new, etc.) that
    # the various CSV importers wrote at different times. Only the price and
    # id fields are fetched, not whole documents.
    pricing_coll = Pricing.get_motor_collection()
    price_fields = {
        "deviceId": 1, "device_id": 1,
        "gradeNew": 1, "grade_new": 1,
        "gradeGood": 1, "grade_good": 1,
        "gradeBroken": 1, "grade_broken": 1,
    }
    all_pricing = await pricing_coll.find({}, price_fields).to_list(length=None)
    max_prices: dict = {}
    for p in all_pricing:
        raw_did = p.get("deviceId") or p.get("device_id")
        if not raw_did:
            continue
        did = str(raw_did)
        new_price = float(p.get("gradeNew") or p.get("grade_new") or 0)
        good_price = float(p.get("gradeGood") or p.get("grade_good") or 0)
        broken_price = float(p.get("gradeBroken") or p.get("grade_broken") or 0)
        price = max(new_price, good_price, broken_price)
        if price > max_prices.get(did, 0):
            max_prices[did] = price
    devices_data = []
    for d in devices:
        did = str(d.id)
        devices_data.append({
            "id": did,
            "name": d.name,
            "full_name": d.full_name or d.name,
            "brand": d.brand.lower(),
            "image_url": d.image_url or "",
            "max_price": max_prices.get(did, 0),
        })
    return devices_data


# ── Root & Health ──────────────────────────────────────────────────────────────
@app.get("/", tags=["Root"])
async def root(request: Request):
    if not (_templates_dir.exists() and (_templates_dir / "index.html").exists()):
        return {
            "success": True,
            "message": settings.APP_NAME,
            "version": settings.APP_VERSION,
            "endpoints": {"health": "/health", "api": "/api", "docs": "/docs"},
        }
    devices_data = await _get_devices_with_prices()
    apple_devices = [d for d in devices_data if d["brand"] == "apple"][:8]
    samsung_devices = [d for d in devices_data if d["brand"] == "samsung"][:8]
    return templates.TemplateResponse("index.html", {
        "request": request,
        "active_page": "home",
        "apple_devices": apple_devices,
        "samsung_devices": samsung_devices,
    })


@app.get("/about", tags=["Frontend"])
async def about(request: Request):
    return templates.TemplateResponse("about.html", {"request": request, "active_page": "about"})


@app.get("/contact", tags=["Frontend"])
async def contact(request: Request):
    return templates.TemplateResponse("contact.html", {"request": request, "active_page": "contact"})


@app.get("/complaint", tags=["Frontend"])
async def complaint_get(request: Request):
    return templates.TemplateResponse("complaint.html", {"request": request, "active_page": "complaint", "submitted": False})


@app.post("/complaint", tags=["Frontend"])
async def complaint_post(request: Request):
    return templates.TemplateResponse("complaint.html", {"request": request, "active_page": "complaint", "submitted": True})


@app.get("/faq", tags=["Frontend"])
async def faq(request: Request):
    return templates.TemplateResponse("faq.html", {"request": request, "active_page": "faq"})


@app.get("/how-it-works", tags=["Frontend"])
async def how_it_works(request: Request):
    return templates.TemplateResponse("how-it-works.html", {"request": request, "active_page": "how"})


@app.get("/sell", tags=["Frontend"])
async def sell(request: Request, brand: str = "all", q: str = ""):
    devices_data = await _get_devices_with_prices()
    q_lower = q.strip().lower()
    def match(d):
        if q_lower and q_lower not in d["full_name"].lower() and q_lower not in d["name"].lower():
            return False
        return True
    apple_devices = [d for d in devices_data if d["brand"] == "apple" and match(d)]
    samsung_devices = [d for d in devices_data if d["brand"] == "samsung" and match(d)]
    if brand == "apple":
        samsung_devices = []
    elif brand == "samsung":
        apple_devices = []
    return templates.TemplateResponse("sell.html", {
        "request": request,
        "active_page": "sell",
        "apple_devices": apple_devices,
        "samsung_devices": samsung_devices,
        "brand": brand,
        "q": q,
    })


# ── Multi-page sell flow (no-JS) ────────────────────────────────────────────────────
@app.get("/sell/storage", tags=["Frontend"])
async def sell_storage(request: Request, device_id: str, device_name: str):
    pricing_docs = await _pricing_for_device(device_id)
    storage_set = sorted(set(p["storage"] for p in pricing_docs if p.get("storage")),
                         key=lambda v: int("".join(filter(str.isdigit, v)) or "0") * (1024 if "tb" in v.lower() else 1))
    storage_max = {}
    for p in pricing_docs:
        s = p.get("storage", "")
        mx = max(p.get("gradeNew", 0), p.get("gradeGood", 0), p.get("gradeBroken", 0))
        if mx > storage_max.get(s, 0):
            storage_max[s] = mx
    storage_options = [{"value": s, "max_price": storage_max.get(s, 0)} for s in storage_set]
    return templates.TemplateResponse("sell_storage.html", {
        "request": request, "active_page": "sell",
        "device_id": device_id, "device_name": device_name,
        "storage_options": storage_options,
    })


@app.get("/sell/network", tags=["Frontend"])
async def sell_network(request: Request, device_id: str, device_name: str, storage: str):
    pricing_docs = await _pricing_for_device(device_id, {"storage": storage})
    network_set = sorted(set(p["network"] for p in pricing_docs if p.get("network")))
    network_max = {}
    for p in pricing_docs:
        n = p.get("network", "")
        mx = max(p.get("gradeNew", 0), p.get("gradeGood", 0), p.get("gradeBroken", 0))
        if mx > network_max.get(n, 0):
            network_max[n] = mx
    network_options = [{"value": n, "max_price": network_max.get(n, 0)} for n in network_set]
    return templates.TemplateResponse("sell_network.html", {
        "request": request, "active_page": "sell",
        "device_id": device_id, "device_name": device_name,
        "storage": storage, "network_options": network_options,
    })


@app.get("/sell/condition", tags=["Frontend"])
async def sell_condition(request: Request, device_id: str, device_name: str, storage: str, network: str):
    from app.models.device_condition import DeviceCondition
    pricing_docs = await _pricing_for_device(
        device_id, {"storage": storage, "network": network}
    )
    price_row = pricing_docs[0] if pricing_docs else {}

    # Read stored grade prices (support both camelCase aliases and snake_case)
    raw_new = float(price_row.get("gradeNew") or price_row.get("grade_new") or 0)
    raw_good = float(price_row.get("gradeGood") or price_row.get("grade_good") or 0)
    raw_broken = float(price_row.get("gradeBroken") or price_row.get("grade_broken") or 0)

    # Use the SAME hierarchy enforcer the startup migration uses, so the
    # number shown to the customer is identical to what's stored on the row.
    canonical = _compute_hierarchy(raw_new, raw_good, raw_broken)
    if canonical:
        derived = {
            "NEW":    round(canonical["gradeNew"]),
            "GOOD":   round(canonical["gradeGood"]),
            "BROKEN": round(canonical["gradeBroken"]),
        }
    else:
        derived = {"NEW": 0, "GOOD": 0, "BROKEN": 0}

    # Always offer all three grades — use DeviceCondition entries only as
    # optional name/description overrides keyed by NEW/GOOD/BROKEN.
    default_grades = [
        ("NEW",    "New / Excellent",  EXCELLENT_CRITERIA),
        ("GOOD",   "Good",             GOOD_CRITERIA),
        ("BROKEN", "Broken / Faulty",  BROKEN_CRITERIA),
    ]
    overrides: dict = {}
    try:
        all_conds = await DeviceCondition.find(
            DeviceCondition.is_active == True
        ).sort(DeviceCondition.sort_order).to_list()
        for c in all_conds:
            key = (c.value or "").strip().upper()
            if key in ("NEW", "GOOD", "BROKEN") and key not in overrides:
                overrides[key] = {"name": c.name, "description": c.description or ""}
    except Exception:
        pass

    conditions = []
    for grade_key, default_label, default_desc in default_grades:
        price = derived.get(grade_key, 0)
        if price > 0:
            override = overrides.get(grade_key) or {}
            conditions.append({
                "name": override.get("name") or default_label,
                "value": grade_key,
                "description": override.get("description") or default_desc,
                "price": price,
            })
    return templates.TemplateResponse("sell_condition.html", {
        "request": request, "active_page": "sell",
        "device_id": device_id, "device_name": device_name,
        "storage": storage, "network": network, "conditions": conditions,
    })


@app.get("/sell/details", tags=["Frontend"])
async def sell_details(request: Request, device_id: str, device_name: str, storage: str, network: str, condition: str, price: float):
    return templates.TemplateResponse("sell_details.html", {
        "request": request, "active_page": "sell",
        "device_id": device_id, "device_name": device_name,
        "storage": storage, "network": network,
        "condition": condition, "price": price,
    })


@app.post("/sell/submit", tags=["Frontend"])
async def sell_submit(
    request: Request,
    device_id: str = Form(...),
    device_name: str = Form(...),
    storage: str = Form(...),
    network: str = Form(...),
    condition: str = Form(...),
    price: float = Form(...),
    full_name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(...),
    address: str = Form(...),
    city: str = Form(""),
    postcode: str = Form(...),
    account_name: str = Form(...),
    sort_code: str = Form(...),
    account_number: str = Form(...),
    postage_method: str = Form("label"),
):
    from app.models.order import Order, PayoutDetails
    from app.utils.order_number import generate_unique_order_number
    from app.config.constants import OrderSource
    from app.services.email_service import send_order_confirmation
    from app.utils.customer_validation import validate_customer_form

    # Server-side validation: character limits + format rules on every
    # customer field. The HTML form enforces the same rules client-side, but
    # anyone can bypass that, so nothing is stored until this passes.
    cleaned, errors = validate_customer_form({
        "full_name": full_name, "email": email, "phone": phone,
        "address": address, "city": city, "postcode": postcode,
        "account_name": account_name, "sort_code": sort_code,
        "account_number": account_number,
    })
    if postage_method not in ("label", "postbag"):
        postage_method = "label"
    if errors:
        logger.warning(
            f"[sell/submit] Rejected order form ({len(errors)} invalid field(s)): "
            f"{', '.join(errors.keys())}"
        )
        return templates.TemplateResponse("sell_details.html", {
            "request": request, "active_page": "sell",
            "device_id": device_id, "device_name": device_name,
            "storage": storage, "network": network,
            "condition": condition, "price": price,
            "errors": errors, "values": cleaned,
            "postage_method": postage_method,
        }, status_code=422)

    order_number = await generate_unique_order_number()
    order = Order(
        order_number=order_number,
        source=OrderSource.WEBSITE,
        customer_name=cleaned["full_name"],
        customer_phone=cleaned["phone"],
        customer_email=cleaned["email"],
        customer_address=cleaned["address"],
        city=cleaned["city"],
        postcode=cleaned["postcode"],
        device_id=device_id,
        device_name=device_name,
        network=network,
        device_grade=condition,
        storage=storage,
        offered_price=price,
        postage_method=postage_method,
        payment_method="bank",
        payout_details=PayoutDetails(
            account_name=cleaned["account_name"],
            sort_code=cleaned["sort_code"],
            account_number=cleaned["account_number"],
        ),
    )
    await order.insert()
    if order.customer_email:
        await send_order_confirmation(order)
    return RedirectResponse(url=f"/sell/success?order_number={order.order_number}&device_name={device_name}&price={price}&postage_method={postage_method}", status_code=303)


@app.get("/sell/success", tags=["Frontend"])
async def sell_success(request: Request, order_number: str, device_name: str, price: float, postage_method: str = "label"):
    return templates.TemplateResponse("sell_success.html", {
        "request": request, "active_page": "sell",
        "order_number": order_number,
        "device_name": device_name,
        "price": price,
        "postage_method": postage_method,
    })


@app.get("/terms", tags=["Frontend"])
async def terms(request: Request):
    return templates.TemplateResponse("terms.html", {"request": request, "active_page": ""})


@app.get("/privacy", tags=["Frontend"])
async def privacy(request: Request):
    return templates.TemplateResponse("privacy.html", {"request": request, "active_page": ""})


@app.get("/counter-offer", tags=["Frontend"])
async def counter_offer(request: Request):
    return templates.TemplateResponse("counter-offer.html", {"request": request, "active_page": ""})


@app.get("/{page_name}.html", tags=["Frontend"])
async def serve_html_legacy(page_name: str, request: Request):
    from fastapi.responses import RedirectResponse
    redirects = {
        "index": "/", "about": "/about", "contact": "/contact",
        "faq": "/faq", "how-it-works": "/how-it-works", "sell": "/sell",
        "terms": "/terms", "privacy": "/privacy", "counter-offer": "/counter-offer",
    }
    if page_name in redirects:
        return RedirectResponse(url=redirects[page_name], status_code=301)
    from fastapi import HTTPException
    raise HTTPException(status_code=404, detail="Page not found")


@app.get("/health", tags=["Root"])
async def health():
    import psutil, time
    return {
        "status": "OK",
        "environment": settings.ENVIRONMENT,
        "uptime_seconds": round(time.time() - psutil.boot_time()),
    }


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    from fastapi.responses import Response
    return Response(status_code=204)


@app.get("/favicon.svg", include_in_schema=False)
async def favicon_svg():
    from fastapi.responses import FileResponse
    _svg = Path(__file__).parent / "corefrontend" / "favicon.svg"
    if _svg.exists():
        return FileResponse(str(_svg), media_type="image/svg+xml")
    from fastapi.responses import Response
    return Response(status_code=204)


# ── Entry Point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=settings.PORT,
        reload=os.environ.get("NODE_ENV", "production") == "development",
        log_level="info",
    )
