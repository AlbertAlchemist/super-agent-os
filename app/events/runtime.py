"""Super Agent 核心运行时：常驻 LLM Router（Inbox Batching）+ Ticket 并发 Worker 池 + Watchdog。"""
from __future__ import annotations

import json
import logging
import re
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.chat.loop import TurnRunner
from app.chat.provider import AnthropicProvider, ProviderError
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.events.parsers import NormalizedEvent
from app.models import AgentProfile, Conversation, ExternalEvent, Message, WorkItem, utcnow

log = logging.getLogger("agentos.super_agent")

ROUTER_SYSTEM_PROMPT = """You are the persistent Router of Super Agent OS (DeepSeek dsh-superagent architecture).
You receive a batch of external events (IM group chats, GitHub PR comments, CI results, and worker completion reports).
Decide for EACH event_id one action:
- "ignore": noise, casual chat, or no action needed.
- "reply": short direct acknowledgement or summary (e.g. summarizing a worker_report).
- "spawn_worker": create an isolated Ticket (WorkItem) for a specialist agent to execute using CLI/MCP tools.

Output ONLY valid JSON (array of objects or {"decisions": [...]}). Each item MUST have:
{"event_id": <int>, "action": "ignore"|"reply"|"spawn_worker", "agent_slug": "<slug if spawn_worker>", "title": "<short ticket title>", "goal": "<clear self-contained task>", "reply": "<text if reply or reason if ignore>"}"""


def enqueue_event(db: Session, norm: NormalizedEvent) -> tuple[ExternalEvent, bool]:
    """按 delivery_id 幂等入队到 Router Inbox。"""
    existing = db.scalar(select(ExternalEvent).where(ExternalEvent.delivery_id == norm.delivery_id))
    if existing is not None:
        return existing, False
    row = ExternalEvent(
        delivery_id=norm.delivery_id,
        source=norm.source,
        event_type=norm.event_type,
        thread_key=norm.thread_key,
        actor=norm.actor,
        title=norm.title,
        body=norm.body,
        payload=norm.payload,
        callback_url=norm.callback_url,
        status="pending",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, True


def _extract_text(response: Any) -> str:
    parts = []
    for block in getattr(response, "content", None) or []:
        if getattr(block, "type", "") == "text":
            parts.append(getattr(block, "text", ""))
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(parts).strip()


def _parse_router_decisions(raw_text: str) -> list[dict[str, Any]]:
    text = (raw_text or "").strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    for candidate in (text,):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, list):
                return [x for x in obj if isinstance(x, dict)]
            if isinstance(obj, dict) and isinstance(obj.get("decisions"), list):
                return [x for x in obj["decisions"] if isinstance(x, dict)]
        except Exception:
            pass
    m = re.search(r"(\[[\s\S]*\]|\{[\s\S]*\})", text)
    if m:
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, list):
                return [x for x in obj if isinstance(x, dict)]
            if isinstance(obj, dict) and isinstance(obj.get("decisions"), list):
                return [x for x in obj["decisions"] if isinstance(x, dict)]
        except Exception:
            pass
    return []


def _post_callback(url: str | None, data: dict[str, Any]) -> None:
    target = (url or "").strip()
    if not (target.startswith("http://") or target.startswith("https://")):
        return
    try:
        requests.post(target, json=data, timeout=5)
    except Exception as exc:
        log.warning("回调 %s 失败（已忽略）：%s", target, exc)


def run_router_batch(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    provider_factory: Callable[[Settings], Any] | None = None,
    settings: Settings | None = None,
    submit_worker: Callable[[int], None] | None = None,
) -> int:
    """从 Inbox 抓取一批 pending 事件，单次喂给常驻 LLM Router 批量分流。"""
    cfg = settings or get_settings()
    db = session_factory()
    try:
        events = list(
            db.scalars(
                select(ExternalEvent)
                .where(ExternalEvent.status == "pending")
                .order_by(ExternalEvent.id.asc())
                .limit(max(1, cfg.router_batch_size))
            )
        )
        if not events:
            return 0

        batch_id = str(uuid.uuid4())[:12]
        now = utcnow()
        for ev in events:
            ev.status = "running"
            ev.batch_id = batch_id
            ev.started_at = now
        db.commit()

        agents = {
            a.slug: a
            for a in db.scalars(
                select(AgentProfile).where(AgentProfile.is_enabled.is_(True)).order_by(AgentProfile.slug.asc())
            )
        }
        open_tickets = list(
            db.scalars(
                select(WorkItem)
                .where(WorkItem.status.in_(["queued", "running"]))
                .order_by(WorkItem.id.desc())
                .limit(10)
            )
        )

        prompt_payload = {
            "agents": [
                {"slug": a.slug, "name": a.name, "description": a.description, "tools": a.enabled_tool_slugs}
                for a in agents.values()
            ],
            "active_tickets": [
                {"uuid": t.uuid[:8], "agent": t.agent_slug, "status": t.status, "title": t.title}
                for t in open_tickets
            ],
            "events": [
                {
                    "event_id": ev.id,
                    "source": ev.source,
                    "event_type": ev.event_type,
                    "thread_key": ev.thread_key,
                    "actor": ev.actor,
                    "title": ev.title,
                    "body": ev.body[:800],
                }
                for ev in events
            ],
        }

        provider = provider_factory(cfg) if provider_factory else AnthropicProvider(cfg)
        router_model = cfg.secondary_model or cfg.model
        try:
            resp = provider.complete(
                model=router_model,
                system=ROUTER_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": json.dumps(prompt_payload, ensure_ascii=False)}],
                effort="low",
            )
        except ProviderError as exc:
            for ev in events:
                ev.status = "failed"
                ev.error = str(exc)
                ev.result_summary = str(exc)[:300]
                ev.finished_at = utcnow()
            db.commit()
            return len(events)

        decisions = {d.get("event_id"): d for d in _parse_router_decisions(_extract_text(resp))}
        fallback_slug = next(iter(agents), "im-assistant")
        spawned_ids: list[int] = []

        for ev in events:
            d = decisions.get(ev.id) or {"action": "ignore", "reply": "No action needed (filtered by Router)."}
            action = str(d.get("action") or "ignore").lower()
            if action not in {"ignore", "reply", "spawn_worker"}:
                action = "ignore"
            ev.router_action = action

            if action == "spawn_worker":
                req_slug = str(d.get("agent_slug") or "").strip()
                agent = agents.get(req_slug) or agents.get(fallback_slug)
                if agent is None:
                    ev.status = "failed"
                    ev.error = "No enabled AgentProfile available."
                else:
                    ticket = WorkItem(
                        title=str(d.get("title") or ev.title or ev.event_type)[:200],
                        goal=str(d.get("goal") or f"{ev.title}\n\n{ev.body}"),
                        agent_slug=agent.slug,
                        thread_key=ev.thread_key,
                        tools=list(agent.enabled_tool_slugs or []),
                        status="queued",
                        source_event_ids=[ev.id],
                    )
                    db.add(ticket)
                    db.flush()
                    ev.work_item_id = ticket.id
                    ev.agent_slug = agent.slug
                    ev.status = "dispatched"
                    ev.result_summary = f"Ticket {ticket.uuid[:8]} -> {agent.slug}"
                    spawned_ids.append(ticket.id)
            elif action == "reply":
                ev.status = "completed"
                ev.result_summary = str(d.get("reply") or "Acknowledged.")[:1000]
                _post_callback(
                    ev.callback_url,
                    {"event_uuid": ev.uuid, "status": "completed", "reply": ev.result_summary},
                )
            else:
                ev.status = "ignored"
                ev.result_summary = str(d.get("reply") or "Filtered as noise.")[:500]
            ev.finished_at = utcnow()

        db.commit()
        if submit_worker:
            for tid in spawned_ids:
                submit_worker(tid)
        return len(events)
    except Exception as exc:
        log.exception("Router batch 执行异常")
        db.rollback()
        return 0
    finally:
        db.close()


def run_worker_ticket(
    ticket_id: int,
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    provider_factory: Callable[[Settings], Any] | None = None,
    settings: Settings | None = None,
    on_report: Callable[[], None] | None = None,
) -> WorkItem | None:
    """在独立会话/沙箱中执行单个 Ticket，完成后向 Router Inbox 汇报。"""
    cfg = settings or get_settings()
    db = session_factory()
    try:
        ticket = db.get(WorkItem, ticket_id)
        if ticket is None or ticket.status != "queued":
            return ticket

        ticket.status = "running"
        ticket.started_at = utcnow()
        db.commit()

        agent = db.scalar(select(AgentProfile).where(AgentProfile.slug == ticket.agent_slug))
        if agent is None:
            ticket.status = "failed"
            ticket.error = f"AgentProfile '{ticket.agent_slug}' not found."
            ticket.finished_at = utcnow()
            db.commit()
            return ticket

        conv = None
        if ticket.thread_key:
            conv = db.scalar(
                select(Conversation)
                .where(Conversation.thread_key == ticket.thread_key, Conversation.agent_slug == agent.slug)
                .order_by(Conversation.id.desc())
            )
        if conv is None:
            conv = Conversation(
                title=f"[{agent.slug}] {ticket.title[:48]}",
                model=agent.model or cfg.model,
                secondary_model=agent.secondary_model or cfg.secondary_model,
                enabled_tool_slugs=list(ticket.tools or agent.enabled_tool_slugs or []),
                autonomous=bool(agent.autonomous),
                critic_enabled=bool(agent.critic_enabled),
                thread_key=ticket.thread_key or None,
                agent_slug=agent.slug,
            )
            db.add(conv)
            db.commit()
            db.refresh(conv)

        user_msg = Message(
            conversation_id=conv.id,
            role="user",
            content=ticket.goal,
            blocks=[{"type": "text", "text": ticket.goal}],
            enabled_tool_slugs=list(conv.enabled_tool_slugs or []),
            autonomous=bool(conv.autonomous),
            critic_enabled=bool(conv.critic_enabled),
        )
        db.add(user_msg)
        db.commit()
        db.refresh(user_msg)

        ticket.conversation_id = conv.id
        for eid in ticket.source_event_ids or []:
            ev = db.get(ExternalEvent, eid)
            if ev is not None:
                ev.conversation_id = conv.id
        db.commit()

        provider = provider_factory(cfg) if provider_factory else AnthropicProvider(cfg)
        runner = TurnRunner(db, provider, cfg, conv, user_msg, agent_persona=agent.system_prompt)
        texts: list[str] = []
        errors: list[str] = []
        for item in runner.run():
            if item.get("type") == "text":
                texts.append(item.get("delta", ""))
            elif item.get("type") == "error":
                errors.append(str(item.get("message") or "unknown error"))

        if errors:
            ticket.status = "failed"
            ticket.error = "; ".join(errors)
            ticket.result_summary = ticket.error[:500]
        else:
            ticket.status = "completed"
            ticket.result_summary = ("".join(texts).strip() or "(completed)")[:1000]
        ticket.finished_at = utcnow()
        db.commit()

        # Worker -> Router 汇报闭环
        enqueue_event(
            db,
            NormalizedEvent(
                delivery_id=f"report-{ticket.uuid}-{uuid.uuid4().hex[:6]}",
                source="worker_report",
                event_type=f"ticket_{ticket.status}",
                thread_key=ticket.thread_key,
                actor=f"worker:{agent.slug}",
                title=f"[Worker Report] {ticket.title}",
                body=ticket.result_summary or ticket.error or "",
                payload={"ticket_uuid": ticket.uuid, "conversation_uuid": conv.uuid, "status": ticket.status},
            ),
        )
        if on_report:
            on_report()
        return ticket
    except Exception as exc:
        log.exception("Worker 执行 Ticket id=%s 异常", ticket_id)
        db.rollback()
        return None
    finally:
        db.close()


def check_watchdog(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    timeout_seconds: int | None = None,
    on_alert: Callable[[], None] | None = None,
) -> int:
    """Watchdog 自愈：回收超时卡死的 Worker Ticket，并向 Router Inbox 发送告警。"""
    timeout = timeout_seconds if timeout_seconds is not None else get_settings().worker_timeout_seconds
    cutoff = utcnow() - timedelta(seconds=max(1, timeout))
    db = session_factory()
    recovered = 0
    try:
        stuck = list(
            db.scalars(
                select(WorkItem).where(WorkItem.status == "running", WorkItem.started_at < cutoff)
            )
        )
        for ticket in stuck:
            ticket.status = "timed_out"
            ticket.error = f"Worker exceeded timeout ({timeout}s)"
            ticket.finished_at = utcnow()
            recovered += 1
            enqueue_event(
                db,
                NormalizedEvent(
                    delivery_id=f"watchdog-{ticket.uuid}",
                    source="worker_report",
                    event_type="ticket_timed_out",
                    thread_key=ticket.thread_key,
                    actor="watchdog",
                    title=f"[Watchdog] Ticket timed out: {ticket.title}",
                    body=ticket.error,
                    payload={"ticket_uuid": ticket.uuid, "agent_slug": ticket.agent_slug},
                ),
            )
        if recovered:
            db.commit()
            if on_alert:
                on_alert()
        return recovered
    finally:
        db.close()


class SuperAgentRuntime:
    """常驻后台 Router 线程 + 并发 Worker 线程池 + Watchdog。"""

    def __init__(self) -> None:
        self._wakeup = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._futures: set[Future[Any]] = set()
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    @property
    def active_workers(self) -> int:
        with self._lock:
            self._futures = {f for f in self._futures if not f.done()}
            return len(self._futures)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wakeup.clear()
            max_w = max(1, get_settings().worker_max_concurrency)
            self._pool = ThreadPoolExecutor(max_workers=max_w, thread_name_prefix="sa-worker")
            self._thread = threading.Thread(target=self._run_loop, name="sa-router", daemon=True)
            self._thread.start()
            log.info("SuperAgentRuntime 已启动（并发 Worker=%d）", max_w)

    def stop(self, timeout: float = 3.0) -> None:
        with self._lock:
            self._stop.set()
            self._wakeup.set()
            t, pool = self._thread, self._pool
            self._thread, self._pool = None, None
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        if pool is not None:
            pool.shutdown(wait=False)
        log.info("SuperAgentRuntime 已停止")

    def notify(self) -> None:
        self._wakeup.set()

    def _submit_worker(self, ticket_id: int) -> None:
        with self._lock:
            if self._pool is None:
                return
            fut = self._pool.submit(run_worker_ticket, ticket_id, on_report=self.notify)
            self._futures.add(fut)

    def drain_once(
        self,
        *,
        session_factory: Callable[[], Session] = SessionLocal,
        provider_factory: Callable[[Settings], Any] | None = None,
        settings: Settings | None = None,
    ) -> int:
        """同步跑完一轮 Router Batch + 全部已入队 Ticket（测试/离线验证用）。"""
        handled = run_router_batch(
            session_factory=session_factory,
            provider_factory=provider_factory,
            settings=settings,
        )
        db = session_factory()
        try:
            queued = list(db.scalars(select(WorkItem.id).where(WorkItem.status == "queued").order_by(WorkItem.id.asc())))
        finally:
            db.close()
        for tid in queued:
            run_worker_ticket(
                tid,
                session_factory=session_factory,
                provider_factory=provider_factory,
                settings=settings,
            )
        return handled

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                check_watchdog(on_alert=self.notify)
                while not self._stop.is_set():
                    n = run_router_batch(submit_worker=self._submit_worker)
                    if n == 0:
                        break
            except Exception:
                log.exception("SuperAgentRuntime 主循环异常")
            interval = max(0.2, float(get_settings().event_poll_interval or 1.0))
            self._wakeup.wait(timeout=interval)
            self._wakeup.clear()


_RUNTIME = SuperAgentRuntime()


def get_runtime() -> SuperAgentRuntime:
    return _RUNTIME
