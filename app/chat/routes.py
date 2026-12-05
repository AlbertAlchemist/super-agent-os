"""聊天 API：/api/chat（SSE）、/api/conversations、/api/tools。"""
from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any

from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.chat.loop import TurnRunner
from app.chat.provider import AnthropicProvider
from app.config import Settings, get_settings
from app.db import SessionLocal, get_db
from app.models import Conversation, Message
from app.tools.registry import build_toolset, enabled_tools

log = logging.getLogger("agentos.chat")

router = APIRouter(prefix="/api", tags=["chat"])


# ------------------------------------------------------------------ schemas
class ConversationCreate(BaseModel):
    model: str | None = None
    secondary_model: str | None = None
    enabled_tool_slugs: list[str] = Field(default_factory=list)
    autonomous: bool = True
    critic_enabled: bool = True


class ChatRequest(BaseModel):
    conversation_uuid: str | None = None
    text: str = ""
    attachment_uuids: list[str] = Field(default_factory=list)
    enabled_tools: list[str] = Field(default_factory=list)
    model: str | None = None
    secondary_model: str | None = None
    # 自主选择：模型可以用全部已启用的工具；关掉就只能用 enabled_tools 里点名的
    autonomous: bool = True
    critic_enabled: bool = True


# ------------------------------------------------------------------ helpers
def _conversation_summary(c: Conversation) -> dict[str, Any]:
    return {
        "uuid": c.uuid,
        "title": c.title,
        "model": c.model,
        "secondary_model": c.secondary_model,
        "autonomous": bool(c.autonomous),
        "critic_enabled": bool(c.critic_enabled),
        "enabled_tool_slugs": c.enabled_tool_slugs or [],
        "updated_at": c.updated_at.isoformat() + "Z",
    }


def _attachment_json(att: Any) -> dict[str, Any]:
    return {
        "uuid": att.uuid,
        "filename": att.filename,
        "mimetype": att.mimetype,
        "size": att.size,
        "source": att.source,
        "url": f"/api/attachments/{att.uuid}",
    }


def _message_json(m: Message) -> dict[str, Any]:
    return {
        "uuid": m.uuid,
        "role": m.role,
        "content": m.content,
        "tool_name": m.tool_name,
        "tool_args": m.tool_args,
        "created_by_tool": m.created_by_tool,
        "status": m.status,
        "token_count": m.token_count,
        "created_at": m.created_at.isoformat() + "Z",
        "attachments": [_attachment_json(a) for a in m.attachments],
    }


def _get_conversation(db: Session, uuid: str) -> Conversation:
    conv = db.scalar(select(Conversation).where(Conversation.uuid == uuid))
    if conv is None:
        raise HTTPException(status_code=404, detail="没有这个会话。")
    return conv


def _sse(event: dict[str, Any]) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


# ------------------------------------------------------------------- routes
@router.get("/tools")
def list_tools(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    """工具选择器。附件的 accept 列表要按当前勾选动态算，所以把 mimetype 一起给前端。"""
    out = []
    for tool in enabled_tools(db):
        if tool.slug == "critic":
            continue  # critic 在界面上是独立开关，不混在工具列表里
        ts = build_toolset(tool)
        spec = tool.spec or {}
        out.append(
            {
                "slug": tool.slug,
                "name": tool.name,
                "kind": tool.kind,
                "functions": [f.name for f in ts.functions],
                "importable_mimetypes": spec.get("importable_mimetypes", []) if tool.kind == "cli" else [],
            }
        )
    return out


@router.get("/conversations")
def list_conversations(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    rows = db.scalars(select(Conversation).order_by(Conversation.updated_at.desc()).limit(200))
    return [_conversation_summary(c) for c in rows]


@router.post("/conversations")
def create_conversation(
    body: ConversationCreate,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    conv = Conversation(
        model=body.model or settings.model,
        secondary_model=body.secondary_model or settings.secondary_model,
        enabled_tool_slugs=body.enabled_tool_slugs,
        autonomous=body.autonomous,
        critic_enabled=body.critic_enabled,
    )
    db.add(conv)
    db.commit()
    return _conversation_summary(conv)


@router.get("/conversations/{uuid}")
def get_conversation(uuid: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = _get_conversation(db, uuid)
    data = _conversation_summary(conv)
    data["messages"] = [_message_json(m) for m in conv.messages]
    return data


@router.delete("/conversations/{uuid}", status_code=204, response_class=Response)
def delete_conversation(uuid: str, db: Session = Depends(get_db)) -> Response:
    conv = _get_conversation(db, uuid)
    db.delete(conv)
    db.commit()
    return Response(status_code=204)


@router.post("/chat")
def chat(body: ChatRequest, settings: Settings = Depends(get_settings)) -> StreamingResponse:
    """一轮对话。SSE 把增量推给浏览器。

    这里刻意用同步生成器：SQLAlchemy 与 anthropic 都是同步的，
    starlette 会把它放进线程池，比到处 async 简单也更不容易出错。
    """
    text = (body.text or "").strip()

    def event_stream() -> Iterator[str]:
        db = SessionLocal()
        try:
            if body.conversation_uuid:
                conv = db.scalar(
                    select(Conversation).where(Conversation.uuid == body.conversation_uuid)
                )
                if conv is None:
                    yield _sse({"type": "error", "message": "没有这个会话。"})
                    return
            else:
                conv = Conversation(
                    model=body.model or settings.model,
                    secondary_model=body.secondary_model or settings.secondary_model,
                )
                db.add(conv)
                db.commit()

            if body.model:
                conv.model = body.model
            if body.secondary_model:
                conv.secondary_model = body.secondary_model
            conv.enabled_tool_slugs = body.enabled_tools
            conv.autonomous = body.autonomous
            conv.critic_enabled = body.critic_enabled
            db.commit()

            yield _sse({
                "type": "conversation",
                "uuid": conv.uuid,
                "model": conv.model,
                "secondary_model": conv.secondary_model or settings.secondary_model,
            })

            if not text and not body.attachment_uuids:
                yield _sse({"type": "error", "message": "消息是空的。"})
                return

            user_msg = Message(
                conversation_id=conv.id,
                role="user",
                content=text,
                blocks=[{"type": "text", "text": text}] if text else [],
                enabled_tool_slugs=body.enabled_tools,
                autonomous=body.autonomous,
                critic_enabled=body.critic_enabled,
                status="completed",
            )
            db.add(user_msg)
            db.commit()

            # 附件入站路由在阶段 4 接上（03-agent-loop.md §附件入站）
            from app.chat import attachments as attachments_module

            attachments_module.route_inbound(db, user_msg, body.attachment_uuids, settings)

            yield _sse({"type": "message_saved", "role": "user", "uuid": user_msg.uuid})

            runner = TurnRunner(
                db=db,
                provider=AnthropicProvider(settings),
                settings=settings,
                conversation=conv,
                user_message=user_msg,
            )
            for event in runner.run():
                yield _sse(event)
            yield _sse({"type": "conversation_title", "title": conv.title})
        except Exception as exc:  # 绝不白屏
            log.exception("chat 流出错")
            yield _sse({"type": "error", "message": f"内部错误：{exc}"})
        finally:
            db.close()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─────────────────────────────────────────────────────────────── 附件
@router.post("/attachments")
def upload_attachment(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """上传时**只存盘**。真正决定去向是在建 user message 时按勾选的工具路由。"""
    import shutil
    import tempfile
    import uuid as uuid_module

    from app.chat.attachments import guess_mimetype, store_attachment

    filename = Path(file.filename or "upload.bin").name
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        size = 0
        while chunk := file.file.read(1024 * 1024):
            size += len(chunk)
            if size > settings.max_upload_bytes:
                tmp.close()
                Path(tmp.name).unlink(missing_ok=True)
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"'{filename}' 超过单文件 "
                        f"{settings.max_upload_bytes // (1024 * 1024)} MB 的上限。"
                    ),
                )
            tmp.write(chunk)
        tmp_path = Path(tmp.name)

    mimetype = file.content_type or guess_mimetype(filename)
    if mimetype == "application/octet-stream":
        mimetype = guess_mimetype(filename) or mimetype

    try:
        att = store_attachment(db, settings, tmp_path, filename, mimetype, source="user")
    finally:
        tmp_path.unlink(missing_ok=True)
    return _attachment_json(att)


@router.get("/attachments/{uuid}")
def download_attachment(uuid: str, db: Session = Depends(get_db)) -> FileResponse:
    from app.models import Attachment

    att = db.scalar(select(Attachment).where(Attachment.uuid == uuid))
    if att is None or not Path(att.path).is_file():
        raise HTTPException(status_code=404, detail="没有这个附件。")
    return FileResponse(att.path, media_type=att.mimetype, filename=att.filename)
