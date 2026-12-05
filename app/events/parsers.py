"""Webhook 签名校验与载荷标准化（GitHub PR / CI / IM 群聊）。"""
from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class NormalizedEvent:
    delivery_id: str
    source: str
    event_type: str
    thread_key: str
    actor: str
    title: str
    body: str
    payload: dict[str, Any] = field(default_factory=dict)
    callback_url: str | None = None


def verify_hmac_sha256(secret: str, raw_body: bytes, signature_header: str) -> bool:
    """常量时间校验 HMAC-SHA256 签名，支持 `sha256=<hex>` 或纯 `<hex>`。"""
    if not secret:
        return True
    sig = (signature_header or "").strip()
    if not sig:
        return False
    if sig.lower().startswith("sha256="):
        sig = sig[7:].strip()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), sig.lower())


def parse_github_webhook(
    event_header: str,
    delivery_id: str,
    payload: dict[str, Any],
) -> NormalizedEvent:
    """将 GitHub Webhook（PR 评论 / PR 事件 / CI workflow_run / check_suite）标准化。"""
    ev = (event_header or "unknown").strip().lower()
    did = (delivery_id or "").strip() or f"gh-{uuid.uuid4()}"
    repo = (payload.get("repository") or {}).get("full_name") or "unknown/repo"
    sender = (payload.get("sender") or {}).get("login") or "github"
    action = str(payload.get("action") or "").strip()

    if ev in {"issue_comment", "pull_request_review_comment"}:
        comment = payload.get("comment") or {}
        issue = payload.get("issue") or payload.get("pull_request") or {}
        number = issue.get("number") or (payload.get("pull_request") or {}).get("number") or "0"
        title_text = issue.get("title") or f"PR #{number}"
        comment_body = str(comment.get("body") or "")
        author = (comment.get("user") or {}).get("login") or sender
        url = comment.get("html_url") or issue.get("html_url") or ""
        return NormalizedEvent(
            delivery_id=did,
            source="github_pr",
            event_type="pr_comment",
            thread_key=f"github:{repo}#{number}",
            actor=author,
            title=f"[{repo}#{number}] PR comment by @{author}: {title_text}",
            body=f"{comment_body}\n\nURL: {url}".strip(),
            payload=payload,
        )

    if ev == "pull_request":
        pr = payload.get("pull_request") or {}
        number = payload.get("number") or pr.get("number") or "0"
        pr_title = pr.get("title") or f"PR #{number}"
        pr_body = str(pr.get("body") or "")
        url = pr.get("html_url") or ""
        return NormalizedEvent(
            delivery_id=did,
            source="github_pr",
            event_type=f"pr_{action or 'updated'}",
            thread_key=f"github:{repo}#{number}",
            actor=sender,
            title=f"[{repo}#{number}] PR {action or 'updated'}: {pr_title}",
            body=f"{pr_body}\n\nURL: {url}".strip(),
            payload=payload,
        )

    if ev in {"workflow_run", "check_suite"}:
        run = payload.get("workflow_run") or payload.get("check_suite") or {}
        name = run.get("name") or (payload.get("workflow") or {}).get("name") or ev
        branch = run.get("head_branch") or "main"
        sha = str(run.get("head_sha") or "")[:8]
        conclusion = str(run.get("conclusion") or action or "unknown").lower()
        event_type = "ci_failure" if conclusion in {"failure", "timed_out", "cancelled"} else f"ci_{conclusion}"
        url = run.get("html_url") or ""
        return NormalizedEvent(
            delivery_id=did,
            source="ci",
            event_type=event_type,
            thread_key=f"ci:{repo}:{branch}",
            actor=sender,
            title=f"[{repo}@{branch}] CI {conclusion}: {name} ({sha})",
            body=f"Workflow: {name}\nBranch: {branch}\nCommit: {sha}\nConclusion: {conclusion}\nURL: {url}".strip(),
            payload=payload,
        )

    return NormalizedEvent(
        delivery_id=did,
        source="github",
        event_type=ev or "unknown",
        thread_key=f"github:{repo}",
        actor=sender,
        title=f"[{repo}] GitHub event: {ev} ({action})",
        body=json.dumps(payload, ensure_ascii=False)[:2000],
        payload=payload,
    )


def _has_agent_mention(text: str, mentions: Any = None) -> bool:
    low = (text or "").lower()
    if any(tok in low for tok in ("@agent", "@superagent", "@bot", "/agent")):
        return True
    if isinstance(mentions, list) and any(
        "agent" in str(m).lower() or "bot" in str(m).lower() for m in mentions
    ):
        return True
    return False


def parse_im_webhook(
    payload: dict[str, Any],
    delivery_id: str = "",
) -> tuple[dict[str, Any] | None, NormalizedEvent | None]:
    """标准化 Slack / 飞书 / Discord / 通用 IM 群聊 Webhook。

    若为平台 URL 验证握手（challenge），返回 (challenge_dict, None)。
    """
    if payload.get("type") == "url_verification" and "challenge" in payload:
        return {"challenge": payload["challenge"]}, None

    did = (
        (delivery_id or "").strip()
        or str(payload.get("event_id") or payload.get("id") or "").strip()
        or f"im-{uuid.uuid4()}"
    )

    # Slack Events API
    if isinstance(payload.get("event"), dict) and "text" in payload["event"]:
        ev = payload["event"]
        channel = str(ev.get("channel") or "slack-general")
        thread_ts = str(ev.get("thread_ts") or ev.get("ts") or "")
        actor = str(ev.get("user") or "slack-user")
        text = str(ev.get("text") or "")
        is_mention = ev.get("type") == "app_mention" or _has_agent_mention(text)
        return None, NormalizedEvent(
            delivery_id=did,
            source="im",
            event_type="im_mention" if is_mention else "im_message",
            thread_key=f"im:{channel}:{thread_ts}" if thread_ts else f"im:{channel}",
            actor=actor,
            title=f"[IM:{channel}] Message from {actor}",
            body=text,
            payload=payload,
            callback_url=payload.get("response_url") or payload.get("callback_url"),
        )

    # 飞书（Feishu / Lark）事件结构
    if isinstance(payload.get("event"), dict) and isinstance(payload["event"].get("message"), dict):
        ev = payload["event"]
        msg = ev["message"]
        channel = str(msg.get("chat_id") or "feishu-group")
        actor = str(((ev.get("sender") or {}).get("sender_id") or {}).get("open_id") or "feishu-user")
        raw_content = msg.get("content") or ""
        text = raw_content
        if isinstance(raw_content, str) and raw_content.strip().startswith("{"):
            try:
                text = str(json.loads(raw_content).get("text") or raw_content)
            except Exception:
                text = raw_content
        mentions = msg.get("mentions") or []
        is_mention = _has_agent_mention(text, mentions) or bool(mentions)
        return None, NormalizedEvent(
            delivery_id=did,
            source="im",
            event_type="im_mention" if is_mention else "im_message",
            thread_key=f"im:{channel}",
            actor=actor,
            title=f"[Feishu:{channel}] Message from {actor}",
            body=str(text),
            payload=payload,
            callback_url=payload.get("callback_url"),
        )

    # 通用 IM 群聊格式
    channel = str(payload.get("channel") or payload.get("group_id") or "general")
    actor = str(payload.get("actor") or payload.get("sender") or payload.get("user") or "im-user")
    text = str(payload.get("text") or payload.get("body") or payload.get("content") or "")
    mentions = payload.get("mentions")
    is_mention = bool(payload.get("is_mention")) or _has_agent_mention(text, mentions)
    return None, NormalizedEvent(
        delivery_id=did,
        source="im",
        event_type="im_mention" if is_mention else "im_message",
        thread_key=str(payload.get("thread_key") or f"im:{channel}"),
        actor=actor,
        title=str(payload.get("title") or f"[IM:{channel}] Message from {actor}"),
        body=text,
        payload=payload,
        callback_url=payload.get("callback_url"),
    )
