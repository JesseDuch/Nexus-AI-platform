"""Public developer API — drop-in OpenAI-compatible endpoints (API-key auth)."""
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from .. import agent_service, chat_service, glm, image_service, orchestrator, quota, sandbox_service, video_service
from ..database import SessionLocal, get_db
from ..deps import get_api_key_context
from ..models import ApiKey, UsageRecord, User
from ..rate_limit import check_rate_limit
from ..schemas import ChatCompletionRequest, ChatMessage, ImageGenerationRequest

router = APIRouter(prefix="/v1", tags=["openai-compatible"])

PUBLIC_MODELS = ["nexus-chat", "nexus-code", "glm-4-flash", "glm-4-flashx", "glm-4-air", "glm-4-plus", "glm-4-long"]


@router.get("/models")
def list_models(ctx: tuple[User, ApiKey] = Depends(get_api_key_context)):
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": 1700000000, "owned_by": "nexusai"} for m in PUBLIC_MODELS
        ],
    }


@router.get("/agents")
def list_agents(ctx: tuple[User, ApiKey] = Depends(get_api_key_context)):
    """Available orchestration tools and the active routing policy (roadmap 3.1)."""
    return {
        "object": "list",
        "data": [
            {"id": a, "object": "agent", "description": d}
            for a, d in [
                ("chat", "Conversational text completion via GLM"),
                ("code_exec", "Generate code and run it in the isolated sandbox with self-fix"),
                ("image_gen", "Text-to-image generation (CogView / TF diffusion)"),
                ("video_gen", "Text-to-video generation (CogVideoX / TF diffusion)"),
            ]
        ],
        "routing": {
            "policy": "tf-agents" if agent_service._tf_policy.available else "rules-v1",
            "tf_agent_policy_path": agent_service.settings.tf_agent_policy_path,
            "self_reflect_ratio": agent_service.settings.self_reflect_ratio,
        },
    }


@router.post("/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    ctx: tuple[User, ApiKey] = Depends(get_api_key_context),
    db: Session = Depends(get_db),
):
    user, api_key = ctx
    check_rate_limit(f"key:{api_key.id}")

    if not body.messages:
        raise HTTPException(
            status_code=400,
            detail={"error": {"message": "messages must be a non-empty array", "type": "invalid_request_error", "code": "invalid_messages"}},
        )

    # --- Phase-3: central routing (TF-Agents / rule policy) ---
    last_user_text = next(
        (m.content for m in reversed(body.messages) if m.role == "user" and isinstance(m.content, str)), ""
    )
    decision = orchestrator.route_request(
        db,
        user_id=user.id,
        user_text=last_user_text or "",
        conversation_len=len(body.messages),
        explicit={
            "code": bool(body.enable_code_execution),
            "video": bool(body.enable_video),
            "image": bool(body.enable_image),
        },
    )
    wants_code = decision["action"] == "code_exec"
    wants_video = decision["action"] == "video_gen"
    wants_image = decision["action"] == "image_gen"

    # Phase-7 daily quota enforcement.
    quota.check_quota(db, user.id, "tokens")
    if wants_code:
        quota.check_quota(db, user.id, "code_exec")
    if wants_video or wants_image:
        quota.check_quota(db, user.id, "media")

    if body.stream:
        state: dict = {"text_parts": [], "usage": None}
        user_id, api_key_id = user.id, api_key.id
        model_name = body.model or "nexus-chat"

        async def event_stream():
            if wants_code:
                try:
                    tool = await orchestrator.run_code_tool(
                        db, user_id=user_id, api_key_id=api_key_id, user_text=last_user_text or "run code"
                    )
                    body.messages.append(_code_followup_message(tool))
                    _log_usage(db, user_id, api_key_id, "/internal/code_sandbox", model_name,
                               {"media_count": 1, "media_type": "code_exec"})
                    yield _sse_delta(_code_tool_markdown(tool) + "\n\n")
                except Exception as exc:
                    yield _sse_delta(f"⚠️ Code execution failed: {str(exc)[:300]}\n\n")
            elif wants_video:
                try:
                    info = await orchestrator.run_video_tool(
                        db, user_id=user_id, api_key_id=api_key_id, user_text=last_user_text or "video"
                    )
                    body.messages.append(_video_followup_message(info["prompt"]))
                    _log_usage(db, user_id, api_key_id, "/internal/tf_video_gen", model_name,
                               {"media_count": 1, "media_type": "video"})
                    yield _sse_delta(info["markdown"] + "\n\n")
                except video_service.VideoBackendError as exc:
                    yield _sse_delta(f"⚠️ Video generation failed: {exc}\n\n")
            elif wants_image:
                try:
                    info = await orchestrator.run_image_tool(
                        db, user_id=user_id, api_key_id=api_key_id, user_text=last_user_text or "image"
                    )
                    body.messages.append(_image_followup_message(info["prompt"]))
                    _log_usage(db, user_id, api_key_id, "/internal/tf_image_gen", model_name,
                               {"media_count": 1, "media_type": "image"})
                    yield _sse_delta(info["markdown"] + "\n\n")
                except image_service.ImageBackendError as exc:
                    yield _sse_delta(f"⚠️ Image generation failed: {exc}\n\n")
            try:
                async for line in chat_service.run_stream(body, state):
                    yield line
            except glm.GlmUpstreamError as exc:
                yield f"data: {json.dumps({'error': {'message': f'Upstream model error: {exc.message}', 'type': 'upstream_error'}})}\n\n"
                yield "data: [DONE]\n\n"
                return
            # Fresh session: the request-scoped one is closed once streaming starts.
            with SessionLocal() as s:
                _log_usage(s, user_id, api_key_id, "/v1/chat/completions", model_name, state["usage"] or {})

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    media_md = ""
    if wants_code:
        try:
            tool = await orchestrator.run_code_tool(
                db, user_id=user.id, api_key_id=api_key.id, user_text=last_user_text or "run code"
            )
            media_md = _code_tool_markdown(tool) + "\n\n"
            body.messages.append(_code_followup_message(tool))
            _log_usage(db, user.id, api_key.id, "/internal/code_sandbox", body.model or "nexus-chat",
                       {"media_count": 1, "media_type": "code_exec"})
        except Exception as exc:
            media_md = f"⚠️ Code execution failed: {str(exc)[:300]}\n\n"
    elif wants_video:
        try:
            info = await orchestrator.run_video_tool(
                db, user_id=user.id, api_key_id=api_key.id, user_text=last_user_text or "video"
            )
            media_md = info["markdown"] + "\n\n"
            body.messages.append(_video_followup_message(info["prompt"]))
            _log_usage(db, user.id, api_key.id, "/internal/tf_video_gen", body.model or "nexus-chat",
                       {"media_count": 1, "media_type": "video"})
        except video_service.VideoBackendError as exc:
            media_md = f"⚠️ Video generation failed: {exc}\n\n"
    elif wants_image:
        try:
            info = await orchestrator.run_image_tool(
                db, user_id=user.id, api_key_id=api_key.id, user_text=last_user_text or "image"
            )
            media_md = info["markdown"] + "\n\n"
            body.messages.append(_image_followup_message(info["prompt"]))
            _log_usage(db, user.id, api_key.id, "/internal/tf_image_gen", body.model or "nexus-chat",
                       {"media_count": 1, "media_type": "image"})
        except image_service.ImageBackendError as exc:
            media_md = f"⚠️ Image generation failed: {exc}\n\n"

    try:
        response, usage, _text = await chat_service.run_non_stream(body)
    except glm.GlmUpstreamError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": {"message": f"Upstream model error: {exc.message}", "type": "upstream_error", "code": "glm_upstream"}},
        )
    if media_md and response.get("choices"):
        response["choices"][0]["message"]["content"] = media_md + (
            response["choices"][0].get("message", {}).get("content") or ""
        )
    response["routing"] = {"action": decision["action"], "policy": decision["policy"], "reason": decision["reason"]}
    _log_usage(db, user.id, api_key.id, "/v1/chat/completions", body.model or "nexus-chat", usage)
    return response


def _sse_delta(content: str) -> str:
    chunk = {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": content}}]}
    return f"data: {json.dumps(chunk)}\n\n"


def _image_followup_message(prompt: str) -> ChatMessage:
    return ChatMessage(
        role="system",
        content=(
            f'An image was generated for the user\'s request (prompt: "{prompt}") and its '
            "markdown is already included in your reply. Add one brief sentence about it."
        ),
    )


def _video_followup_message(prompt: str) -> ChatMessage:
    return ChatMessage(
        role="system",
        content=(
            f'A video was generated for the user\'s request (prompt: "{prompt}") and its '
            "markdown is already included in your reply. Add one brief sentence about it."
        ),
    )


def _code_followup_message(tool: dict) -> ChatMessage:
    r = tool["result"]
    out = (r["stdout"] or "")[:1000].strip()
    err = (r["stderr"] or "")[:800].strip()
    n_files = len(r["output_files"])
    status = "succeeded" if r["success"] else f"failed (exit {r['exit_code']})"
    return ChatMessage(
        role="system",
        content=(
            f"A {'Python' if tool['language'] == 'python' else 'JavaScript'} program was written for the user's "
            f"request and executed in a sandbox. Execution {status} after {tool['attempts_used']} attempt(s).\n"
            f"STDOUT:\n{out or '(empty)'}\n"
            + (f"STDERR:\n{err}\n" if err else "")
            + (f"{n_files} output image file(s) are already displayed.\n" if n_files else "")
            + "The final code and sandbox results are already shown to the user. Reply with one brief sentence "
            "interpreting the result — do not repeat the code."
        ),
    )


def _code_tool_markdown(tool: dict) -> str:
    fence = "python" if tool["language"] == "python" else "javascript"
    parts = [f"**Generated code**\n```{fence}\n{tool['code']}\n```"]
    parts.append(sandbox_service.format_result_markdown(tool["result"], tool["language"]))
    if tool["attempts_used"] > 1:
        parts.append(f"_Self-corrected after {tool['attempts_used']} sandbox attempts._")
    return "\n\n".join(parts)


@router.post("/images/generations")
async def images_generations(
    body: ImageGenerationRequest,
    request: Request,
    ctx: tuple[User, ApiKey] = Depends(get_api_key_context),
    db: Session = Depends(get_db),
):
    """OpenAI-compatible image generation endpoint."""
    user, api_key = ctx
    check_rate_limit(f"key:{api_key.id}")
    quota.check_quota(db, user.id, "media")
    results = []
    for _ in range(body.n or 1):
        try:
            info = await orchestrator.run_image_tool(
                db, user_id=user.id, api_key_id=api_key.id, user_text=body.prompt, size=body.size or "1024x1024"
            )
        except image_service.ImageBackendError as exc:
            raise HTTPException(
                status_code=502,
                detail={"error": {"message": f"Image backend error: {exc}", "type": "upstream_error"}},
            )
        results.append({"url": str(request.base_url).rstrip("/") + info["url"], "revised_prompt": info["prompt"]})
    _log_usage(db, user.id, api_key.id, "/v1/images/generations", body.model or "nexus-image",
               {"media_count": len(results), "media_type": "image"})
    import time as _time

    return {"created": int(_time.time()), "data": results}


def _log_usage(db: Session, user_id: int, api_key_id: int, endpoint: str, model: str, usage: dict) -> None:
    db.add(
        UsageRecord(
            user_id=user_id,
            api_key_id=api_key_id,
            endpoint=endpoint,
            model=model,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            total_tokens=int(usage.get("total_tokens", 0)),
            media_count=int(usage.get("media_count", 0)),
            media_type=usage.get("media_type", "") or "",
        )
    )
    db.commit()
