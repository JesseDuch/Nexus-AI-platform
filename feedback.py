"""User feedback on assistant replies — feeds RL reward shaping (roadmap 3.1/7)."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import Feedback, User

router = APIRouter(prefix="/api/feedback", tags=["feedback"])


class FeedbackRequest(BaseModel):
    conversation_id: int | None = None
    rating: int = Field(ge=-1, le=1)   # +1 thumbs up, -1 thumbs down
    comment: str = Field(default="", max_length=2000)


@router.post("", status_code=201)
def submit_feedback(body: FeedbackRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    fb = Feedback(
        user_id=user.id,
        conversation_id=body.conversation_id,
        rating=body.rating,
        comment=body.comment,
    )
    db.add(fb)
    db.commit()
    db.refresh(fb)
    return {"id": fb.id, "rating": fb.rating}
