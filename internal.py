"""Internal service routes (roadmap 2.1/4.1) — called by the FastAPI orchestration
layer, not by end users. Protected by a shared internal token."""
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import agent_service, image_service, sandbox_service, training_data, video_service
from ..config import get_settings
from ..database import get_db
from ..models import MediaAsset

settings = get_settings()

router = APIRouter(prefix="/internal", tags=["internal-services"])


def verify_internal(x_internal_token: str | None = Header(default=None)):
    if x_internal_token != settings.effective_internal_token():
        raise HTTPException(status_code=403, detail="Invalid internal token")


class ImageGenRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    size: str = "1024x1024"
    user_id: int | None = None
    api_key_id: int | None = None


class ImageGenResponse(BaseModel):
    url: str
    filename: str
    prompt: str
    backend: str


@router.post("/tf_image_gen", response_model=ImageGenResponse, dependencies=[Depends(verify_internal)])
async def tf_image_gen(body: ImageGenRequest, db: Session = Depends(get_db)):
    """Internal image generation service.

    Runs the configured backend (TensorFlow Stable Diffusion when deployed, or
    the CogView fallback), stores the file, returns a public media URL.
    """
    try:
        filename, url = await image_service.generate_image(body.prompt, body.size)
    except image_service.ImageBackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    asset = MediaAsset(
        user_id=body.user_id or 0,
        api_key_id=body.api_key_id,
        kind="image",
        prompt=body.prompt,
        filename=filename,
        url=url,
    )
    db.add(asset)
    db.commit()
    return ImageGenResponse(url=url, filename=filename, prompt=body.prompt, backend=settings.image_backend)


# ---------------- video (roadmap 4.1) ----------------

class VideoGenRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    user_id: int | None = None
    api_key_id: int | None = None


class VideoGenResponse(BaseModel):
    url: str
    filename: str
    prompt: str
    backend: str


@router.post("/tf_video_gen", response_model=VideoGenResponse, dependencies=[Depends(verify_internal)])
async def tf_video_gen(body: VideoGenRequest, db: Session = Depends(get_db)):
    """Internal video generation service (CogVideoX now, TF diffusion when deployed)."""
    try:
        filename, url = await video_service.generate_video(body.prompt)
    except video_service.VideoBackendError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    asset = MediaAsset(
        user_id=body.user_id or 0,
        api_key_id=body.api_key_id,
        kind="video",
        prompt=body.prompt,
        filename=filename,
        url=url,
    )
    db.add(asset)
    db.commit()
    return VideoGenResponse(url=url, filename=filename, prompt=body.prompt, backend=settings.video_backend)


class StitchRequest(BaseModel):
    """Roadmap pipeline #1: compile code-animation frames into an MP4."""
    frame_urls: list[str] = Field(min_length=1, max_length=600)
    fps: int = Field(default=12, ge=1, le=60)
    user_id: int | None = None


@router.post("/video_stitch", response_model=VideoGenResponse, dependencies=[Depends(verify_internal)])
async def video_stitch(body: StitchRequest, db: Session = Depends(get_db)):
    import tempfile
    from pathlib import Path

    import httpx

    with tempfile.TemporaryDirectory() as tmp:
        frames_dir = Path(tmp)
        async with httpx.AsyncClient(timeout=60) as client:
            for i, u in enumerate(body.frame_urls, 1):
                if u.startswith("/media/"):
                    src = video_service.media_dir() / u.removeprefix("/media/")
                    if not src.exists():
                        raise HTTPException(status_code=404, detail=f"Frame not found: {u}")
                    (frames_dir / f"{i:04d}.png").write_bytes(src.read_bytes())
                else:
                    r = await client.get(u)
                    if r.status_code >= 400:
                        raise HTTPException(status_code=502, detail=f"Failed to fetch frame {i}")
                    (frames_dir / f"{i:04d}.png").write_bytes(r.content)
        try:
            filename, url = video_service.stitch_frames(frames_dir, fps=body.fps)
        except video_service.VideoBackendError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
    asset = MediaAsset(
        user_id=body.user_id or 0,
        kind="video",
        prompt=f"stitched from {len(body.frame_urls)} frames @ {body.fps}fps",
        filename=filename,
        url=url,
    )
    db.add(asset)
    db.commit()
    return VideoGenResponse(url=url, filename=filename, prompt=asset.prompt, backend="ffmpeg")


# ---------------- code sandbox (roadmap 5.1) ----------------

class SandboxRunRequest(BaseModel):
    code: str = Field(min_length=1, max_length=50_000)
    language: str = "python"
    timeout_seconds: int | None = None


class SandboxRunResponse(BaseModel):
    success: bool
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: int
    output_files: list[dict]
    backend: str


@router.post("/code_sandbox", response_model=SandboxRunResponse, dependencies=[Depends(verify_internal)])
async def code_sandbox(body: SandboxRunRequest):
    """Execute code in the isolated sandbox (rlimits / docker container, no network)."""
    result = await sandbox_service.execute_code(body.code, body.language, body.timeout_seconds)
    return SandboxRunResponse(**result)


# ---------------- intelligent orchestration (roadmap 3.1) ----------------

class OrchestrateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    conversation_len: int = 0
    quota_remaining: int | None = None
    user_total_requests: int = 0
    explicit: dict = Field(default_factory=dict)


class OrchestrateResponse(BaseModel):
    action: str
    policy: str
    reason: str
    self_reflect: bool
    observation_summary: dict


@router.post("/agent_orchestrator", response_model=OrchestrateResponse, dependencies=[Depends(verify_internal)])
def agent_orchestrator(body: OrchestrateRequest):
    """Central routing decision: which tool chain should handle this request.

    Queries the TF-Agents policy when a trained artifact is deployed, otherwise
    the rule-based policy. Returns the action + reasoning for transparency.
    """
    decision = agent_service.choose_action(
        user_text=body.text,
        conversation_len=body.conversation_len,
        quota_remaining=body.quota_remaining,
        user_total_requests=body.user_total_requests,
        explicit=body.explicit,
    )
    return OrchestrateResponse(**decision)


@router.post("/build_training_data", dependencies=[Depends(verify_internal)])
async def build_training_data():
    """Fetch public datasets and assemble the router training JSONL."""
    return await training_data.build_dataset(include_network=True)
