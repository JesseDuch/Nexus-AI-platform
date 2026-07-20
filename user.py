"""User profile + usage statistics for the console dashboard."""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import RoutingLog, UsageRecord, User
from ..schemas import UsageSummary, UserOut
from .auth import _user_out

router = APIRouter(prefix="/api/user", tags=["user"])


@router.get("/profile", response_model=UserOut)
def profile(user: User = Depends(get_current_user)):
    return _user_out(user)


@router.get("/usage", response_model=UsageSummary)
def usage(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    totals = db.query(
        func.coalesce(func.sum(UsageRecord.prompt_tokens), 0),
        func.coalesce(func.sum(UsageRecord.completion_tokens), 0),
        func.coalesce(func.sum(UsageRecord.total_tokens), 0),
        func.count(UsageRecord.id),
        func.coalesce(
            func.sum(UsageRecord.media_count).filter(UsageRecord.media_type == "image"), 0
        ),
        func.coalesce(
            func.sum(UsageRecord.media_count).filter(UsageRecord.media_type == "video"), 0
        ),
        func.coalesce(
            func.sum(UsageRecord.media_count).filter(UsageRecord.media_type == "code_exec"), 0
        ),
    ).filter(UsageRecord.user_id == user.id).one()

    # Daily series for the last 14 days (chart-friendly).
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=13)
    rows = (
        db.query(
            func.date(UsageRecord.created_at).label("day"),
            func.coalesce(func.sum(UsageRecord.total_tokens), 0).label("tokens"),
            func.count(UsageRecord.id).label("requests"),
        )
        .filter(UsageRecord.user_id == user.id, UsageRecord.created_at >= datetime.combine(start, datetime.min.time(), timezone.utc))
        .group_by(func.date(UsageRecord.created_at))
        .all()
    )
    by_day = {str(r.day): (int(r.tokens), int(r.requests)) for r in rows}
    daily = []
    for i in range(14):
        d = str(start + timedelta(days=i))
        tokens, requests = by_day.get(d, (0, 0))
        daily.append({"date": d[5:], "tokens": tokens, "requests": requests})

    # Phase-3 routing distribution for the dashboard.
    routing_rows = (
        db.query(RoutingLog.action, func.count(RoutingLog.id))
        .filter(RoutingLog.user_id == user.id)
        .group_by(RoutingLog.action)
        .all()
    )
    routing = {action: int(count) for action, count in routing_rows}

    return UsageSummary(
        total_tokens=int(totals[2]),
        prompt_tokens=int(totals[0]),
        completion_tokens=int(totals[1]),
        request_count=int(totals[3]),
        image_count=int(totals[4]),
        video_count=int(totals[5]),
        code_exec_count=int(totals[6]),
        routing=routing,
        daily=daily,
    )
