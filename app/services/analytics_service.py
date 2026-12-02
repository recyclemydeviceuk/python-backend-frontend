from datetime import datetime, timedelta, timezone
from app.models.order import Order, NOT_TEST_FILTER
from app.models.device import Device
from app.models.contact_submission import ContactSubmission
from app.utils.logger import logger


# Orders in the database mix snake_case and camelCase keys (all current rows
# use createdAt / finalPrice / offeredPrice), so every query below reads both.
def _since(dt) -> dict:
    return {"$or": [{"created_at": {"$gte": dt}}, {"createdAt": {"$gte": dt}}]}


def _status_is(*values: str) -> dict:
    """Match a status however it was stored ('PAID', 'OrderStatus.PAID', 'paid')."""
    from app.routers.orders import _enum_regex
    return {"$or": [{"status": {"$regex": _enum_regex(v), "$options": "i"}} for v in values]}


PRICE_EXPR = {"$ifNull": ["$finalPrice", {"$ifNull": ["$final_price", {"$ifNull": ["$offeredPrice", {"$ifNull": ["$offered_price", 0]}]}]}]}
OFFERED_EXPR = {"$ifNull": ["$offeredPrice", {"$ifNull": ["$offered_price", 0]}]}
CREATED_EXPR = {"$ifNull": ["$createdAt", "$created_at"]}


async def get_dashboard_stats() -> dict:
    """Aggregate stats for the admin dashboard.

    Every query excludes UAT/test orders (NOT_TEST_FILTER) so a partner's test
    run can never move the numbers the business reads.
    """
    now = datetime.now(timezone.utc)
    thirty_days_ago = now - timedelta(days=30)
    seven_days_ago = now - timedelta(days=7)

    total_orders = await Order.find(NOT_TEST_FILTER).count()
    orders_this_month = await Order.find({"$and": [NOT_TEST_FILTER, _since(thirty_days_ago)]}).count()
    orders_this_week = await Order.find({"$and": [NOT_TEST_FILTER, _since(seven_days_ago)]}).count()

    # Compare against the canonical .value strings (not the enum object) so
    # the Mongo query matches what's actually stored on each order row.
    pending = await Order.find({"$and": [NOT_TEST_FILTER, _status_is("RECEIVED")]}).count()
    completed = await Order.find({"$and": [NOT_TEST_FILTER, _status_is("PAID")]}).count()
    # "Cancelled" renamed to "Returned" — count both across the migration.
    cancelled = await Order.find({"$and": [NOT_TEST_FILTER, _status_is("RETURNED", "CANCELLED")]}).count()

    # Revenue
    pipeline = [
        {"$match": {"$and": [NOT_TEST_FILTER, _status_is("PAID")]}},
        {"$group": {"_id": None, "total": {"$sum": PRICE_EXPR}}},
    ]
    result = await Order.aggregate(pipeline).to_list()
    total_revenue = result[0]["total"] if result else 0

    total_devices = await Device.count()
    active_devices = await Device.find(Device.is_active == True).count()

    unread_contacts = await ContactSubmission.find(
        ContactSubmission.status == "new"
    ).count()

    # Orders by status
    status_pipeline = [
        {"$match": NOT_TEST_FILTER},
        {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    status_breakdown = await Order.aggregate(status_pipeline).to_list()

    # Recent orders (last 7 days by day)
    daily_pipeline = [
        {"$match": {"$and": [NOT_TEST_FILTER, _since(seven_days_ago)]}},
        {
            "$group": {
                "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": CREATED_EXPR}},
                "count": {"$sum": 1},
                "revenue": {"$sum": OFFERED_EXPR},
            }
        },
        {"$sort": {"_id": 1}},
    ]
    daily_stats = await Order.aggregate(daily_pipeline).to_list()

    return {
        "orders": {
            "total": total_orders,
            "this_month": orders_this_month,
            "this_week": orders_this_week,
            "pending": pending,
            "completed": completed,
            "cancelled": cancelled,
            "status_breakdown": status_breakdown,
        },
        "revenue": {
            "total": total_revenue,
        },
        "devices": {
            "total": total_devices,
            "active": active_devices,
        },
        "contacts": {
            "unread": unread_contacts,
        },
        "daily_stats": daily_stats,
    }
