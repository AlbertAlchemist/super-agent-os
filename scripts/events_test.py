#!/usr/bin/env python3
"""Super Agent OS（DeepSeek dsh-superagent × Agent OS）离线全链路验证脚本。

验证内容：
  1. CLI Spec 校验（含 git_inspect.json）
  2. GitHub / IM Webhook 解析与 HMAC-SHA256 校验
  3. 常驻 LLM Router 的 Inbox Batching 与噪音过滤（一次推理批量处理多条事件）
  4. Ticket（WorkItem）+ 并发 Worker 池 + Worker -> Router 汇报闭环
  5. Watchdog 超时自愈
  6. FastAPI HTTP 端点冒烟测试

用法：
    python scripts/events_test.py
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

_TMP_DIR = Path(tempfile.mkdtemp(prefix="super_agent_v2_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP_DIR / 'test.db').as_posix()}"
os.environ["ATTACHMENT_ROOT"] = str(_TMP_DIR / "attachments")
os.environ["WORKSPACE_ROOT"] = str(_TMP_DIR / "workspaces")
os.environ["EVENT_WORKER_ENABLED"] = "false"
os.environ["GITHUB_WEBHOOK_SECRET"] = "test-gh-secret"
os.environ["IM_WEBHOOK_SECRET"] = "test-im-secret"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.chat.provider import FinalMessage, TextDelta  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.events.parsers import (  # noqa: E402
    NormalizedEvent,
    parse_github_webhook,
    parse_im_webhook,
    verify_hmac_sha256,
)
from app.events.runtime import (  # noqa: E402
    SuperAgentRuntime,
    check_watchdog,
    enqueue_event,
    run_router_batch,
    run_worker_ticket,
)
from app.events.seed import seed_defaults  # noqa: E402
from app.main import _ensure_builtin_tools, app  # noqa: E402
from app.models import Base, ExternalEvent, WorkItem, utcnow  # noqa: E402
from app.tools.cli.spec import parse_spec  # noqa: E402

GREEN, RED, DIM, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[0m"
PASSED = FAILED = 0


def check(label: str, passed: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if passed:
        PASSED += 1
        print(f"  {GREEN}ok  {OFF} {label}")
    else:
        FAILED += 1
        print(f"  {RED}FAIL{OFF} {label}")
        if detail:
            print(f"       {DIM}{detail[:400]}{OFF}")


class FakeBlock:
    def __init__(self, **data: Any) -> None:
        self._data = data
        for k, v in data.items():
            setattr(self, k, v)

    def model_dump(self, **_: Any) -> dict[str, Any]:
        return dict(self._data)


@dataclass
class FakeUsage:
    input_tokens: int = 80
    output_tokens: int = 40


@dataclass
class FakeMessage:
    content: list[FakeBlock]
    stop_reason: str
    usage: FakeUsage = field(default_factory=FakeUsage)


class FakeProvider:
    """确定性离线桩：同时模拟 Router（complete）与 Worker（stream）。"""

    router_calls: int = 0

    def complete(self, *, model: str, system: str, messages: list[dict[str, Any]], **_: Any) -> FakeMessage:
        FakeProvider.router_calls += 1
        payload = json.loads(messages[-1]["content"])
        decisions = []
        for ev in payload["events"]:
            eid = ev["event_id"]
            if ev["source"] == "worker_report":
                decisions.append({"event_id": eid, "action": "reply", "reply": f"Summarized report: {ev['title']}"})
            elif ev["source"] == "im" and ev["event_type"] == "im_message":
                decisions.append({"event_id": eid, "action": "ignore", "reply": "Casual chat noise."})
            elif ev["source"] == "github_pr":
                decisions.append({
                    "event_id": eid,
                    "action": "spawn_worker",
                    "agent_slug": "pr-reviewer",
                    "title": f"Review: {ev['title'][:40]}",
                    "goal": ev["body"],
                })
            elif ev["source"] == "ci":
                decisions.append({
                    "event_id": eid,
                    "action": "spawn_worker",
                    "agent_slug": "ci-fixer",
                    "title": f"Fix CI: {ev['title'][:40]}",
                    "goal": ev["body"],
                })
            else:
                decisions.append({"event_id": eid, "action": "ignore", "reply": "Default ignore."})
        return FakeMessage(
            stop_reason="end_turn",
            content=[FakeBlock(type="text", text=json.dumps(decisions, ensure_ascii=False))],
        )

    def stream(self, *, model: str, system: str, messages: list[dict[str, Any]], **_: Any):
        reply = f"[Worker ok] model={model}"
        yield TextDelta(reply)
        yield FinalMessage(FakeMessage(stop_reason="end_turn", content=[FakeBlock(type="text", text=reply)]))

    def generate_title(self, *, model: str, first_user_text: str) -> str | None:
        return None


def test_cli_specs() -> None:
    print("\n1. CLI Spec 校验（含 git_inspect.json）")
    specs_dir = ROOT / "app" / "tools" / "cli" / "specs"
    check("存在 git_inspect.json", (specs_dir / "git_inspect.json").is_file())
    for sf in sorted(specs_dir.glob("*.json")):
        parsed = parse_spec(json.loads(sf.read_text(encoding="utf-8")))
        check(f"spec 校验通过: {sf.name}", bool(parsed.slug))


def test_parsers_and_hmac() -> None:
    print("\n2. Webhook 解析与 HMAC 签名校验")
    body = b'{"hello":"world"}'
    sig = "sha256=" + hmac.new(b"test-gh-secret", body, hashlib.sha256).hexdigest()
    check("正确 HMAC-SHA256 通过", verify_hmac_sha256("test-gh-secret", body, sig))
    check("错误 HMAC-SHA256 被拒", not verify_hmac_sha256("test-gh-secret", body, "sha256=bad"))

    gh_pr = parse_github_webhook(
        "issue_comment",
        "deliv-pr-1",
        {
            "repository": {"full_name": "org/repo"},
            "issue": {"number": 42, "title": "Fix race"},
            "comment": {"body": "please review", "user": {"login": "alice"}},
        },
    )
    check("GitHub PR comment 标准化", gh_pr.source == "github_pr" and gh_pr.thread_key == "github:org/repo#42")

    ch, none_ev = parse_im_webhook({"type": "url_verification", "challenge": "xyz123"})
    check("Slack url_verification 握手", ch == {"challenge": "xyz123"} and none_ev is None)


def test_router_batch_workers_watchdog() -> None:
    print("\n3. 常驻 LLM Router Batching、并发 Worker 池、汇报闭环与 Watchdog")
    Base.metadata.create_all(bind=engine)
    _ensure_builtin_tools()
    settings = get_settings()

    db = SessionLocal()
    try:
        seed_defaults(db)
        ev_noise, c1 = enqueue_event(db, NormalizedEvent(
            delivery_id="b-noise-1", source="im", event_type="im_message",
            thread_key="im:g1", actor="bob", title="闲聊", body="中午吃什么？",
        ))
        ev_noise_dup, c2 = enqueue_event(db, NormalizedEvent(
            delivery_id="b-noise-1", source="im", event_type="im_message",
            thread_key="im:g1", actor="bob", title="闲聊", body="中午吃什么？",
        ))
        check("delivery_id 幂等去重", c1 and not c2 and ev_noise.id == ev_noise_dup.id)

        enqueue_event(db, NormalizedEvent(
            delivery_id="b-pr-1", source="github_pr", event_type="pr_comment",
            thread_key="github:org/repo#10", actor="alice", title="PR #10", body="检查这个 PR",
        ))
        enqueue_event(db, NormalizedEvent(
            delivery_id="b-ci-1", source="ci", event_type="ci_failure",
            thread_key="ci:org/repo:main", actor="actions", title="CI fail", body="pytest failed",
        ))
    finally:
        db.close()

    FakeProvider.router_calls = 0
    handled = run_router_batch(
        session_factory=SessionLocal,
        provider_factory=lambda _s: FakeProvider(),
        settings=settings,
    )
    check("单次 Router 调用批量处理全部 3 条 Inbox 事件", handled == 3 and FakeProvider.router_calls == 1)

    db = SessionLocal()
    try:
        rows = list(db.scalars(select(ExternalEvent).order_by(ExternalEvent.id.asc())))
        tickets = list(db.scalars(select(WorkItem).order_by(WorkItem.id.asc())))
        check(
            "3 条事件共享同一 batch_id，噪音被 ignored，2 条生成 Ticket",
            len({r.batch_id for r in rows}) == 1
            and rows[0].status == "ignored"
            and rows[1].status == "dispatched"
            and rows[2].status == "dispatched"
            and len(tickets) == 2,
        )
        ticket_ids = [t.id for t in tickets]
    finally:
        db.close()

    # 并发执行 2 个 Worker Ticket
    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(run_worker_ticket, tid, session_factory=SessionLocal, provider_factory=lambda _s: FakeProvider(), settings=settings)
            for tid in ticket_ids
        ]
        results = [f.result() for f in futs]

    check(
        "2 个 Worker 并发完成且拥有各自隔离会话",
        all(r is not None and r.status == "completed" for r in results)
        and results[0].conversation_id != results[1].conversation_id,
    )

    # Worker 完成后应自动向 Router Inbox 投递 2 条 worker_report，并在下一轮 Batch 被汇总 reply
    handled_reports = run_router_batch(
        session_factory=SessionLocal,
        provider_factory=lambda _s: FakeProvider(),
        settings=settings,
    )
    check("Worker -> Router 汇报闭环（收到 2 条 worker_report 并批量汇总）", handled_reports == 2)

    # Watchdog 自愈测试
    db = SessionLocal()
    try:
        stuck = WorkItem(
            title="Stuck task",
            goal="hang forever",
            agent_slug="ci-fixer",
            status="running",
            started_at=utcnow() - timedelta(seconds=120),
        )
        db.add(stuck)
        db.commit()
        stuck_id = stuck.id
    finally:
        db.close()

    recovered = check_watchdog(session_factory=SessionLocal, timeout_seconds=30)
    db = SessionLocal()
    try:
        stuck_after = db.get(WorkItem, stuck_id)
        alert = db.scalar(select(ExternalEvent).where(ExternalEvent.event_type == "ticket_timed_out"))
        check(
            "Watchdog 回收超时 Ticket 并向 Router 发送告警",
            recovered == 1 and stuck_after is not None and stuck_after.status == "timed_out" and alert is not None,
        )
    finally:
        db.close()


def test_runtime_and_http() -> None:
    print("\n4. SuperAgentRuntime 生命周期与 HTTP API 冒烟测试")
    rt = SuperAgentRuntime()
    rt.start()
    time.sleep(0.1)
    check("SuperAgentRuntime 启动成功", rt.is_running)
    rt.stop()
    check("SuperAgentRuntime 干净退出", not rt.is_running)

    with TestClient(app) as client:
        h = client.get("/api/health")
        check("GET /api/health 返回 super_agent 状态", h.status_code == 200 and "super_agent" in h.json())

        bad = client.post(
            "/api/events/webhooks/github",
            data=b'{}',
            headers={"X-GitHub-Event": "issue_comment", "X-Hub-Signature-256": "sha256=bad"},
        )
        check("GitHub webhook 错误签名返回 401", bad.status_code == 401)

        sim = client.post("/api/events/simulate/im_noise")
        check("POST /api/events/simulate/im_noise 成功", sim.status_code == 200 and sim.json()["ok"])

        st = client.get("/api/events/status")
        tk = client.get("/api/events/tickets")
        check("GET /api/events/status 与 /tickets 正常", st.status_code == 200 and tk.status_code == 200)


def main() -> int:
    test_cli_specs()
    test_parsers_and_hmac()
    test_router_batch_workers_watchdog()
    test_runtime_and_http()
    print(f"\n{PASSED} ok, {FAILED} failures")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(main())
