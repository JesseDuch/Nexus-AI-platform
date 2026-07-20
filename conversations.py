"""Conversation history + web-console chat (streams GLM via SSE, persists history)."""
import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from .. import chat_service, glm, image_service, orchestrator, quota, sandbox_service, video_service
from ..database import SessionLocal, get_db
from ..deps import get_current_user
from ..models import Conversation, Message, UsageRecord, User
from ..rate_limit import check_rate_limit
from ..schemas import (
    ChatCompletionRequest,
    ChatMessage,
    ConsoleChatRequest,
    ConversationDetail,
    ConversationOut,
    ConversationRename,
    MessageOut,
)

router = APIRouter(prefix="/api", tags=["conversations"])


def _conv_out(c: Conversation) -> ConversationOut:
    return ConversationOut(
        id=c.id,
        title=c.title,
        model=c.model,
        created_at=c.created_at.isoformat(),
        updated_at=c.updated_at.isoformat(),
        message_count=len(c.messages),
    )


# ---------------- history CRUD ----------------

@router.get("/conversations", response_model=list[ConversationOut])
def list_conversations(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    convs = (
        db.query(Conversation)
        .filter(Conversation.user_id == user.id)
        .order_by(Conversation.updated_at.desc())
        .all()
    )
    return [_conv_out(c) for c in convs]


@router.get("/conversations/{conv_id}", response_model=ConversationDetail)
def get_conversation(conv_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.user_id == user.id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return ConversationDetail(
        **_conv_out(conv).model_dump(),
        messages=[
            MessageOut(id=m.id, role=m.role, content=m.content, created_at=m.created_at.isoformat())
            for m in conv.messages
        ],
    )


@router.patch("/conversations/{conv_id}", response_model=ConversationOut)
def rename_conversation(
    conv_id: int, body: ConversationRename, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.user_id == user.id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.title = body.title
    db.commit()
    db.refresh(conv)
    return _conv_out(conv)


@router.delete("/conversations/{conv_id}", status_code=204)
def delete_conversation(conv_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    conv = db.query(Conversation).filter(Conversation.id == conv_id, Conversation.user_id == user.id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    db.delete(conv)
    db.commit()


# ---------------- console chat ----------------

def _log_usage(db: Session, user_id: int, endpoint: str, model: str, usage: dict) -> None:
    db.add(
        UsageRecord(
            user_id=user_id,
            api_key_id=None,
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


def _sse_delta(content: str) -> str:
    """Wrap arbitrary text as an OpenAI-standard streaming chunk SSE line."""
    chunk = {"object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": content}}]}
    return f"data: {json.dumps(chunk)}\n\n"


def _image_followup_message(prompt: str) -> ChatMessage:
    return ChatMessage(
        role="system",
        content=(
            f'An image was generated for the user\'s request (prompt: "{prompt}") and is '
            "already displayed to them. Reply with one or two brief sentences about it — "
            "do not explain how to generate images."
        ),
    )


def _video_followup_message(prompt: str) -> ChatMessage:
    return ChatMessage(
        role="system",
        content=(
            f'A video was generated for the user\'s request (prompt: "{prompt}") and is '
            "already playable for them. Reply with one or two brief sentences about it — "
            "do not explain how to generate videos."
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
            + (f"{n_files} output image file(s) were produced and are already displayed.\n" if n_files else "")
            + "The final code and sandbox results are already shown to the user. Reply with one or two brief "
            "sentences interpreting the result — do not repeat the code."
        ),
    )


def _code_tool_markdown(tool: dict) -> str:
    """Human-readable block for the chat transcript."""
    fence = "python" if tool["language"] == "python" else "javascript"
    parts = [f"**Generated code**\n```{fence}\n{tool['code']}\n```"]
    parts.append(sandbox_service.format_result_markdown(tool["result"], tool["language"]))
    if tool["attempts_used"] > 1:
        parts.append(f"_Self-corrected after {tool['attempts_used']} sandbox attempts._")
    return "\n\n".join(parts)


@router.post("/chat")
async def console_chat(body: ConsoleChatRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    check_rate_limit(f"user:{user.id}")

    # Get or create the conversation and persist the user's message.
    if body.conversation_id is not None:
        conv = db.query(Conversation).filter(
            Conversation.id == body.conversation_id, Conversation.user_id == user.id
        ).first()
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        conv = Conversation(user_id=user.id, title=body.message[:60], model=body.model or "nexus-chat")
        db.add(conv)
        db.commit()
        db.refresh(conv)

    history = [
        ChatMessage(role=m.role, content=m.content)  # type: ignore[arg-type]
        for m in conv.messages
        if m.role in ("system", "user", "assistant")
    ]
    history.append(ChatMessage(role="user", content=body.message))
    db.add(Message(conversation_id=conv.id, role="user", content=body.message))
    db.commit()

    req = ChatCompletionRequest(
        model=body.model or conv.model or "nexus-chat",
        messages=history,
        stream=body.stream,
        enable_image=body.enable_image,
        enable_video=body.enable_video,
        enable_code_execution=body.enable_code_execution,
    )

    if not body.stream:
        return await _console_chat_unary(req, conv, user, db, body.message)

    conv_id = conv.id
    user_id = user.id
    model_name = req.model or "nexus-chat"

    # --- Phase-3: central routing decision (TF-Agents / rule policy) ---
    decision = orchestrator.route_request(
        db,
        user_id=user_id,
        user_text=body.message,
        conversation_len=len(history),
        explicit={
            "code": bool(body.enable_code_execution),
            "video": bool(body.enable_video),
            "image": bool(body.enable_image),
        },
    )
    wants_code = decision["action"] == "code_exec"
    wants_video = decision["action"] == "video_gen"
    wants_image = decision["action"] == "image_gen"

    # Phase-7 daily quota enforcement (tokens always; media/code per routed action).
    quota.check_quota(db, user_id, "tokens")
    if wants_code:
        quota.check_quota(db, user_id, "code_exec")
    if wants_video or wants_image:
        quota.check_quota(db, user_id, "media")

    state: dict = {"text_parts": [], "usage": None}

    async def event_stream():
        # First frames: conversation id + routing transparency (agent/tool/why).
        yield f"data: {json.dumps({'meta': {'conversation_id': conv_id}})}\n\n"
        yield f"data: {json.dumps({'meta': {'routing': {'action': decision['action'], 'policy': decision['policy'], 'reason': decision['reason'], 'self_reflect': decision['self_reflect']}}})}\n\n"
        media_md = ""

        # --- Phase-5: code generation → sandbox → self-fix loop ---
        if wants_code:
            with SessionLocal() as s:
                try:
                    yield f"data: {json.dumps({'meta': {'status': 'writing_code'}})}\n\n"
                    tool = await orchestrator.run_code_tool(
                        s, user_id=user_id, api_key_id=None, user_text=body.message,
                        status_cb=None,
                    )
                    media_md = _code_tool_markdown(tool)
                    _log_usage(s, user_id, "/internal/code_sandbox", model_name,
                               {"media_count": 1, "media_type": "code_exec"})
                    req.messages.append(_code_followup_message(tool))
                    yield _sse_delta(media_md + "\n\n")
                except Exception as exc:
                    yield _sse_delta(f"⚠️ Code execution failed: {str(exc)[:300]}\n\n")

        # --- Phase-4 orchestration stub: video tool routing ---
        if wants_video:
            with SessionLocal() as s:
                try:
                    yield f"data: {json.dumps({'meta': {'status': 'generating_video'}})}\n\n"
                    info = await orchestrator.run_video_tool(s, user_id=user_id, api_key_id=None, user_text=body.message)
                    media_md = info["markdown"]
                    _log_usage(s, user_id, "/internal/tf_video_gen", model_name,
                               {"media_count": 1, "media_type": "video"})
                    req.messages.append(_video_followup_message(info["prompt"]))
                    yield _sse_delta(media_md + "\n\n")
                except video_service.VideoBackendError as exc:
                    yield _sse_delta(f"⚠️ Video generation failed: {exc}\n\n")

        # --- Phase-2 orchestration stub: image tool routing ---
        if wants_image:
            with SessionLocal() as s:
                try:
                    yield f"data: {json.dumps({'meta': {'status': 'generating_image'}})}\n\n"
                    info = await orchestrator.run_image_tool(s, user_id=user_id, api_key_id=None, user_text=body.message)
                    media_md = info["markdown"]
                    _log_usage(s, user_id, "/internal/tf_image_gen", model_name,
                               {"media_count": 1, "media_type": "image"})
                    req.messages.append(_image_followup_message(info["prompt"]))
                    yield _sse_delta(media_md + "\n\n")
                except image_service.ImageBackendError as exc:
                    yield _sse_delta(f"⚠️ Image generation failed: {exc}\n\n")

        try:
            async for line in chat_service.run_stream(req, state):
                yield line
        except glm.GlmUpstreamError as exc:
            yield f"data: {json.dumps({'error': {'message': f'Upstream model error: {exc.message}', 'type': 'upstream_error'}})}\n\n"
            yield "data: [DONE]\n\n"
            return
        # Persist assistant reply + usage after the stream completes.
        # Fresh session: the request-scoped one is closed once streaming starts.
        with SessionLocal() as s:
            assistant_text = (media_md + "\n\n" if media_md else "") + "".join(state["text_parts"])
            if assistant_text.strip():
                s.add(Message(conversation_id=conv_id, role="assistant", content=assistant_text))
                s.commit()
            _log_usage(s, user_id, "/api/chat", model_name, state["usage"] or {})

    return StreamingResponse(event_stream(), media_type="text/event-stream")


async def _console_chat_unary(
    req: ChatCompletionRequest, conv: Conversation, user: User, db: Session, raw_message: str
):
    # Phase-3: central routing decision.
    decision = orchestrator.route_request(
        db,
        user_id=user.id,
        user_text=raw_message,
        conversation_len=len(req.messages),
        explicit={
            "code": bool(req.enable_code_execution),
            "video": bool(req.enable_video),
            "image": bool(req.enable_image),
        },
    )
    quota.check_quota(db, user.id, "tokens")
    if decision["action"] == "code_exec":
        quota.check_quota(db, user.id, "code_exec")
    if decision["action"] in ("video_gen", "image_gen"):
        quota.check_quota(db, user.id, "media")
    media_md = ""
    if decision["action"] == "code_exec":
        try:
            tool = await orchestrator.run_code_tool(db, user_id=user.id, api_key_id=None, user_text=raw_message)
            media_md = _code_tool_markdown(tool)
            _log_usage(db, user.id, "/internal/code_sandbox", req.model or "nexus-chat",
                       {"media_count": 1, "media_type": "code_exec"})
            req.messages.append(_code_followup_message(tool))
        except Exception as exc:
            media_md = f"⚠️ Code execution failed: {str(exc)[:300]}"
    elif decision["action"] == "video_gen":
        try:
            info = await orchestrator.run_video_tool(db, user_id=user.id, api_key_id=None, user_text=raw_message)
            media_md = info["markdown"]
            _log_usage(db, user.id, "/internal/tf_video_gen", req.model or "nexus-chat",
                       {"media_count": 1, "media_type": "video"})
            req.messages.append(_video_followup_message(info["prompt"]))
        except video_service.VideoBackendError as exc:
            media_md = f"⚠️ Video generation failed: {exc}"
    elif decision["action"] == "image_gen":
        try:
            info = await orchestrator.run_image_tool(db, user_id=user.id, api_key_id=None, user_text=raw_message)
            media_md = info["markdown"]
            _log_usage(db, user.id, "/internal/tf_image_gen", req.model or "nexus-chat",
                       {"media_count": 1, "media_type": "image"})
            req.messages.append(_image_followup_message(info["prompt"]))
        except image_service.ImageBackendError as exc:
            media_md = f"⚠️ Image generation failed: {exc}"
    try:
        response, usage, text = await chat_service.run_non_stream(req)
    except glm.GlmUpstreamError as exc:
        raise HTTPException(status_code=502, detail=f"Upstream model error: {exc.message}")
    full_text = (media_md + "\n\n" if media_md else "") + text
    if full_text.strip():
        db.add(Message(conversation_id=conv.id, role="assistant", content=full_text))
        db.commit()
    if media_md and response.get("choices"):
        response["choices"][0]["message"]["content"] = full_text
    response["routing"] = {"action": decision["action"], "policy": decision["policy"], "reason": decision["reason"]}
    _log_usage(db, user.id, "/api/chat", req.model or "nexus-chat", usage)
    response["conversation_id"] = conv.id
    return response
