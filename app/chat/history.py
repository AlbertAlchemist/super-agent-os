"""从 DB 重建 provider 的 messages 数组（规格 03-agent-loop.md §会话历史的重建）。

**不要**从 content 文本反推 block 结构——工具调用参数里的转义会在往返中损坏。
一律用 message.blocks。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Conversation, Message


def _blocks_or_text(message: Message) -> list[dict[str, Any]]:
    if message.blocks:
        return list(message.blocks)
    return [{"type": "text", "text": message.content or ""}]


def rebuild_messages(db: Session, conversation: Conversation) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.id)
        )
    )
    return messages_from_rows(rows)


def messages_from_rows(rows: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pending_tool_results: list[dict[str, Any]] = []

    def flush_tool_results() -> None:
        # 硬规则：一轮里所有 tool_result 必须放进**同一条** user message。
        if pending_tool_results:
            out.append({"role": "user", "content": list(pending_tool_results)})
            pending_tool_results.clear()

    for row in rows:
        if row.status == "abandoned":
            continue

        if row.role == "tool":
            pending_tool_results.extend(_blocks_or_text(row))
            continue

        flush_tool_results()

        if row.role == "user":
            content = _blocks_or_text(row)
            if content:
                out.append({"role": "user", "content": content})
        elif row.role == "assistant":
            content = [b for b in _blocks_or_text(row) if b.get("type") != "image"]
            if not content:
                continue
            if row.created_by_tool:
                # 工具产出的附件消息：图片内容块只有 user 角色能带，
                # 所以这里只回灌一句说明，图片本身在 _show 的 tool_result 里。
                out.append({"role": "assistant", "content": content})
            else:
                out.append({"role": "assistant", "content": content})

    flush_tool_results()
    return _drop_leading_non_user(out)


def _drop_leading_non_user(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """API 要求第一条必须是 user。"""
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    return messages
