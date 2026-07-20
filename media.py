"""User media gallery — lists generated assets (roadmap 2.3/6.1)."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import MediaAsset, User
from ..schemas import MediaOut

router = APIRouter(prefix="/api/media", tags=["media"])


@router.get("", response_model=list[MediaOut])
def list_media(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    assets = (
        db.query(MediaAsset)
        .filter(MediaAsset.user_id == user.id)
        .order_by(MediaAsset.id.desc())
        .limit(100)
        .all()
    )
    return [
        MediaOut(id=a.id, kind=a.kind, prompt=a.prompt, url=a.url, created_at=a.created_at.isoformat())
        for a in assets
    ]


@router.delete("/{asset_id}", status_code=204)
def delete_media(asset_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    asset = db.query(MediaAsset).filter(MediaAsset.id == asset_id, MediaAsset.user_id == user.id).first()
    if asset is None:
        raise HTTPException(status_code=404, detail="Media not found")
    db.delete(asset)
    db.commit()
