"""Self-service API key management for developers (JWT auth)."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import ApiKey, User
from ..schemas import ApiKeyCreate, ApiKeyCreated, ApiKeyOut
from ..security import generate_api_key, hash_api_key, key_prefix

router = APIRouter(prefix="/api/keys", tags=["api-keys"])


def _out(key: ApiKey) -> ApiKeyOut:
    return ApiKeyOut(
        id=key.id,
        name=key.name,
        prefix=key.prefix,
        revoked=key.revoked,
        created_at=key.created_at.isoformat(),
        last_used_at=key.last_used_at.isoformat() if key.last_used_at else None,
    )


@router.get("", response_model=list[ApiKeyOut])
def list_keys(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    keys = db.query(ApiKey).filter(ApiKey.user_id == user.id).order_by(ApiKey.id.desc()).all()
    return [_out(k) for k in keys]


@router.post("", response_model=ApiKeyCreated, status_code=201)
def create_key(
    body: ApiKeyCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    secret = generate_api_key()
    key = ApiKey(
        user_id=user.id,
        name=body.name,
        prefix=key_prefix(secret),
        key_hash=hash_api_key(secret),
    )
    db.add(key)
    db.commit()
    db.refresh(key)
    return ApiKeyCreated(**_out(key).model_dump(), key=secret)


@router.delete("/{key_id}", status_code=204)
def revoke_key(key_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    key = db.query(ApiKey).filter(ApiKey.id == key_id, ApiKey.user_id == user.id).first()
    if key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    key.revoked = True
    db.commit()


@router.post("/{key_id}/reset", response_model=ApiKeyCreated)
def reset_key(key_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    key = db.query(ApiKey).filter(ApiKey.id == key_id, ApiKey.user_id == user.id).first()
    if key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    secret = generate_api_key()
    key.prefix = key_prefix(secret)
    key.key_hash = hash_api_key(secret)
    key.revoked = False
    db.commit()
    db.refresh(key)
    return ApiKeyCreated(**_out(key).model_dump(), key=secret)
