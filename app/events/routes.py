"""事件驱动 Webhook 与状态查询 API：/api/events/*。"""
from __future__ import annotations

import json
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.events.parsers import (
    NormalizedEvent,
    parse_github_webhook,
    parse_im_webhook,
    verify_hmac_sha256,
)
from app.events.runtime import enqueue_event, get_runtime
from app.models import AgentProfile, ExternalEvent, WorkItem

router = APIRouter(prefix="/api/events", tags=["events"])


class IngestRequest(BaseModel):
    source: str = "custom"
    event_type: str = "custom"
    thread_key: str = ""
    actor: str = "api"
    title: str = ""
    body: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    delivery_id: str | None = None
    callback_url: str | None = None


def _event_json(ev: ExternalEvent) -> dict[str, Any]:
    return {
        "uuid": ev.uuid,
        "delivery_id": ev.delivery_id,
        "batch_id": ev.batch_id,
        "source": ev.source,
        "event_type": ev.event_type,
        "router_action": ev.router_action,
        "thread_key": ev.thread_key,
        "actor": ev.actor,
        "title": ev.title,
        "body": ev.body[:300],
        "status": ev.status,
        "agent_slug": ev.agent_slug,
        "result_summary": ev.result_summary,
        "error": ev.error,
        "created_at": ev.created_at.isoformat() + "Z",
    }


def _ticket_json(t: WorkItem) -> dict[str, Any]:
    return {
        "uuid": t.uuid,
        "title": t.title,
        "agent_slug": t.agent_slug,
        "thread_key": t.thread_key,
        "tools": list(t.tools or []),
        "status": t.status,
        "result_summary": t.result_summary,
        "error": t.error,
        "created_at": t.created_at.isoformat() + "Z",
    }


def _agent_json(a: AgentProfile) -> dict[str, Any]:
    return {
        "uuid": a.uuid,
        "slug": a.slug,
        "name": a.name,
        "description": a.description,
        "enabled_tool_slugs": list(a.enabled_tool_slugs or []),
        "is_enabled": bool(a.is_enabled),
    }


@router.post("/webhooks/github")
async def github_webhook(
    request: Request,
    x_github_event: str = Header(default="unknown"),
    x_github_delivery: str = Header(default=""),
    x_hub_signature_256: str = Header(default=""),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    raw = await request.body()
    if settings.github_webhook_secret and not verify_hmac_sha256(
        settings.github_webhook_secret, raw, x_hub_signature_256
    ):
        raise HTTPException(status_code=401, detail="Invalid X-Hub-Signature-256")
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

    norm = parse_github_webhook(x_github_event, x_github_delivery, payload)
    row, created = enqueue_event(db, norm)
    if created:
        get_runtime().notify()
    return {
        "ok": True,
        "deduplicated": not created,
        "event_uuid": row.uuid,
        "status": row.status,
        "source": row.source,
        "event_type": row.event_type,
    }


@router.post("/webhooks/im")
async def im_webhook(
    request: Request,
    x_im_signature: str = Header(default=""),
    x_im_delivery: str = Header(default=""),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    raw = await request.body()
    if settings.im_webhook_secret and not verify_hmac_sha256(
        settings.im_webhook_secret, raw, x_im_signature
    ):
        raise HTTPException(status_code=401, detail="Invalid X-IM-Signature")
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

    challenge, norm = parse_im_webhook(payload, delivery_id=x_im_delivery)
    if challenge is not None:
        return challenge
    assert norm is not None
    row, created = enqueue_event(db, norm)
    if created:
        get_runtime().notify()
    return {
        "ok": True,
        "deduplicated": not created,
        "event_uuid": row.uuid,
        "status": row.status,
        "source": row.source,
        "event_type": row.event_type,
    }


@router.post("/ingest")
def ingest_event(body: IngestRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    norm = NormalizedEvent(
        delivery_id=(body.delivery_id or "").strip() or f"ingest-{uuid.uuid4()}",
        source=body.source.strip() or "custom",
        event_type=body.event_type.strip() or "custom",
        thread_key=body.thread_key.strip(),
        actor=body.actor.strip() or "api",
        title=body.title.strip() or f"{body.source}:{body.event_type}",
        body=body.body,
        payload=body.payload,
        callback_url=body.callback_url,
    )
    row, created = enqueue_event(db, norm)
    if created:
        get_runtime().notify()
    return {
        "ok": True,
        "deduplicated": not created,
        "event_uuid": row.uuid,
        "status": row.status,
        "source": row.source,
        "event_type": row.event_type,
    }


def simulate_preset(db: Session, preset: str) -> ExternalEvent:
    """生成预置的 IM 噪音 / IM 需求 / PR 评论 / CI 失败事件并入队唤醒常驻 Router。"""
    uid = str(uuid.uuid4())[:8]
    presets = {
        "im_noise": NormalizedEvent(
            delivery_id=f"sim-noise-{uid}",
            source="im",
            event_type="im_message",
            thread_key="im:dev-group-01",
            actor="bob",
            title="[IM:dev-group-01] 闲聊消息",
            body="大家中午吃什么？楼下新开了家拉面馆。",
            payload={"channel": "dev-group-01", "sender": "bob", "preset": preset},
        ),
        "im_mention": NormalizedEvent(
            delivery_id=f"sim-im-{uid}",
            source="im",
            event_type="im_mention",
            thread_key="im:dev-group-01",
            actor="alice",
            title="[IM:dev-group-01] @agent 请生成本周发布流程图",
            body="@agent 请用 Mermaid 画一张 PR 合入到 CI 部署的流程图。",
            payload={"channel": "dev-group-01", "sender": "alice", "preset": preset},
        ),
        "pr_comment": NormalizedEvent(
            delivery_id=f"sim-pr-{uid}",
            source="github_pr",
            event_type="pr_comment",
            thread_key="github:super-agent/core#42",
            actor="reviewer-bob",
            title="[super-agent/core#42] PR comment by @reviewer-bob: Add event bus",
            body="请检查这个 PR 的改动和潜在并发问题。",
            payload={"repository": {"full_name": "super-agent/core"}, "number": 42, "preset": preset},
        ),
        "ci_failure": NormalizedEvent(
            delivery_id=f"sim-ci-{uid}",
            source="ci",
            event_type="ci_failure",
            thread_key="ci:super-agent/core:main",
            actor="github-actions",
            title="[super-agent/core@main] CI failure: pytest-integration (a1b2c3d4)",
            body="Workflow: pytest-integration\nBranch: main\nConclusion: failure\nError: AssertionError in test_webhook_routing",
            payload={"workflow": "pytest-integration", "conclusion": "failure", "preset": preset},
        ),
    }
    norm = presets.get(preset)
    if norm is None:
        raise HTTPException(status_code=404, detail=f"未知模拟预设: {preset}")

    row, created = enqueue_event(db, norm)
    if created:
        get_runtime().notify()
    return row


@router.post("/simulate/{preset}")
def simulate_event_endpoint(preset: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    row = simulate_preset(db, preset)
    return {"ok": True, "event": _event_json(row)}


@router.get("/status")
def runtime_status(db: Session = Depends(get_db)) -> dict[str, Any]:
    rt = get_runtime()
    pending = db.scalar(select(func.count()).select_from(ExternalEvent).where(ExternalEvent.status == "pending")) or 0
    running_tickets = db.scalar(select(func.count()).select_from(WorkItem).where(WorkItem.status == "running")) or 0
    return {
        "router_running": rt.is_running,
        "active_workers": rt.active_workers,
        "pending_events": pending,
        "running_tickets": running_tickets,
    }


@router.get("/tickets")
def list_tickets(limit: int = 50, db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    rows = db.scalars(select(WorkItem).order_by(WorkItem.id.desc()).limit(max(1, min(limit, 200))))
    return [_ticket_json(r) for r in rows]


@router.get("")
def list_events(limit: int = 50, db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    rows = db.scalars(select(ExternalEvent).order_by(ExternalEvent.id.desc()).limit(max(1, min(limit, 200))))
    return [_event_json(r) for r in rows]


@router.get("/agents")
def list_agents(db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    rows = db.scalars(select(AgentProfile).order_by(AgentProfile.slug.asc()))
    return [_agent_json(r) for r in rows]
