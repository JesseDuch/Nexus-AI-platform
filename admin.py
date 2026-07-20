"""Admin endpoints (roadmap 7.3): platform stats, users, keys, audit logs."""
from fastapi import APIRouter, Depends
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import require_admin
from ..models import ApiKey, AuditLog, MediaAsset, RoutingLog, UsageRecord, User

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/stats")
def stats(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    return {
        "users": db.query(func.count(User.id)).scalar(),
        "api_keys": db.query(func.count(ApiKey.id)).scalar(),
        "requests_total": db.query(func.count(UsageRecord.id)).scalar(),
        "tokens_total": int(db.query(func.coalesce(func.sum(UsageRecord.total_tokens), 0)).scalar()),
        "media_total": db.query(func.count(MediaAsset.id)).scalar(),
        "routing_logs": db.query(func.count(RoutingLog.id)).scalar(),
        "audit_logs": db.query(func.count(AuditLog.id)).scalar(),
    }


@router.get("/users")
def users(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.query(User).order_by(User.id).all()
    out = []
    for u in rows:
        out.append(
            {
                "id": u.id,
                "email": u.email,
                "name": u.name,
                "is_admin": u.is_admin,
                "created_at": u.created_at.isoformat(),
                "api_keys": len(u.api_keys),
                "tokens": int(
                    db.query(func.coalesce(func.sum(UsageRecord.total_tokens), 0))
                    .filter(UsageRecord.user_id == u.id)
                    .scalar()
                ),
            }
        )
    return out


@router.get("/keys")
def keys(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.query(ApiKey).order_by(ApiKey.id.desc()).limit(200).all()
    owners = {u.id: u.email for u in db.query(User).all()}
    return [
        {
            "id": k.id,
            "owner": owners.get(k.user_id, "?"),
            "name": k.name,
            "prefix": k.prefix,
            "revoked": k.revoked,
            "created_at": k.created_at.isoformat(),
            "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
        }
        for k in rows
    ]


@router.get("/audit")
def audit(admin: User = Depends(require_admin), db: Session = Depends(get_db), limit: int = 100):
    rows = db.query(AuditLog).order_by(AuditLog.id.desc()).limit(min(limit, 500)).all()
    return [
        {
            "id": r.id,
            "request_id": r.request_id,
            "user_id": r.user_id,
            "method": r.method,
            "path": r.path,
            "status_code": r.status_code,
            "latency_ms": r.latency_ms,
            "ip": r.ip,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]
