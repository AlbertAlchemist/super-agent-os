"""全部 ORM 模型（规格 02-data-model.md）。

约定：每张表都有 id INTEGER PK 和 uuid TEXT UNIQUE，对外只暴露 uuid。
时间统一 UTC。
"""
from __future__ import annotations

import uuid as uuid_module
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_uuid() -> str:
    return str(uuid_module.uuid4())


class Base(DeclarativeBase):
    pass


class UuidMixin:
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, index=True, default=new_uuid)


class Conversation(UuidMixin, Base):
    __tablename__ = "conversation"

    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str] = mapped_column(String(64), default="claude-opus-5")
    # 副模型：给 sub-agent 和结果审查（critic）用，不参与主对话
    secondary_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 本会话勾选的工具 slug 列表。每条消息也冻结一份（见 Message.enabled_tool_slugs）。
    enabled_tool_slugs: Mapped[list[str]] = mapped_column(JSON, default=list)
    # 自主选择：开 = 模型可以用全部已启用的工具；关 = 只能用上面点名的那些。
    autonomous: Mapped[bool] = mapped_column(Boolean, default=True)
    # 结果审查：产出交付物之后跑一遍 critic
    critic_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 事件驱动会话的线程键（如 github:owner/repo#42）与绑定的常驻 Agent slug
    thread_key: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    agent_slug: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation",
        order_by="Message.id",
        cascade="all, delete-orphan",
    )


class Message(UuidMixin, Base):
    __tablename__ = "message"

    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversation.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user / assistant / tool
    content: Mapped[str] = mapped_column(Text, default="")
    # 原样存下发给模型 / 模型返回的 content blocks。重放历史时用这个，不要从 content 反推。
    blocks: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)

    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 从 assistant 的 tool_use block 复制一份过来：审计画面要按「一次工具调用」列参数和结果，
    # 跨行 join 很难写也很难读。
    tool_args: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    created_by_tool: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled_tool_slugs: Mapped[list[str]] = mapped_column(JSON, default=list)
    # 发这条消息时的工具策略，和 enabled_tool_slugs 一样冻结下来（审计与重放都要）
    autonomous: Mapped[bool] = mapped_column(Boolean, default=True)
    critic_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="completed")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")
    attachments: Mapped[list["Attachment"]] = relationship(
        back_populates="message", order_by="Attachment.id"
    )

    __table_args__ = (
        Index("ix_message_conversation_id_id", "conversation_id", "id"),
        Index("ix_message_role_tool_name", "role", "tool_name"),
    )


class Attachment(UuidMixin, Base):
    __tablename__ = "attachment"

    # 先建 attachment 再绑 message，所以可空。
    message_id: Mapped[int | None] = mapped_column(
        ForeignKey("message.id", ondelete="SET NULL"), nullable=True, index=True
    )
    filename: Mapped[str] = mapped_column(Text)
    mimetype: Mapped[str] = mapped_column(String(255), default="application/octet-stream")
    size: Mapped[int] = mapped_column(Integer, default=0)
    path: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16), default="user")  # user / tool
    # native / embedded_text / tool_only，见 03-agent-loop.md
    routing: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    message: Mapped[Message | None] = relationship(back_populates="attachments")


class Tool(UuidMixin, Base):
    """一张表装下三类工具（cli / mcp / computer）。"""

    __tablename__ = "tool"

    slug: Mapped[str] = mapped_column(String(32), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(Text)
    spec: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # updated_at 参与 MCP 发现缓存的 key：管理员一改配置，缓存立即失效。
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (Index("ix_tool_kind_is_enabled", "kind", "is_enabled"),)


class ComputerSkill(UuidMixin, Base):
    __tablename__ = "computer_skill"

    # 回放时必须用 bundle id：本地化的应用名 open -a 解析不了。
    app_identifier: Mapped[str] = mapped_column(String(255))
    app_name: Mapped[str] = mapped_column(Text, default="")
    slug: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(Text, default="")
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # 只有出现在用户原话里的字符串才成为参数（08-skills.md）。
    params: Mapped[list[str]] = mapped_column(JSON, default=list)
    signature: Mapped[str] = mapped_column(String(64), default="")
    window: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(16), default="learned")  # learned/edited/admin
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    times_recorded: Mapped[int] = mapped_column(Integer, default=0)
    times_used: Mapped[int] = mapped_column(Integer, default=0)
    failure_count: Mapped[int] = mapped_column(Integer, default=0)
    drift_count: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        UniqueConstraint("app_identifier", "slug", name="uq_computer_skill_app_slug"),
    )


class ComputerSkillRun(UuidMixin, Base):
    """一轮对话中针对一个 App 的原始操作日志。未确认的记录对模型完全不可见。"""

    __tablename__ = "computer_skill_run"

    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversation.id", ondelete="SET NULL"), nullable=True
    )
    turn_message_id: Mapped[int | None] = mapped_column(
        ForeignKey("message.id", ondelete="SET NULL"), nullable=True
    )
    app_identifier: Mapped[str] = mapped_column(String(255), default="")
    app_name: Mapped[str] = mapped_column(Text, default="")
    goal: Mapped[str] = mapped_column(Text, default="")
    actions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="unconfirmed")
    confidence: Mapped[str | None] = mapped_column(String(16), nullable=True)
    confirmed_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    skill_id: Mapped[int | None] = mapped_column(
        ForeignKey("computer_skill.id", ondelete="SET NULL"), nullable=True
    )
    replayed_skill_id: Mapped[int | None] = mapped_column(
        ForeignKey("computer_skill.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_computer_skill_run_status_created_at", "status", "created_at"),
    )


class AgentProfile(UuidMixin, Base):
    """常驻 Agent 画像：定义角色人设、默认工具集与模型策略。"""

    __tablename__ = "agent_profile"

    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text, default="")
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    secondary_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled_tool_slugs: Mapped[list[str]] = mapped_column(JSON, default=list)
    autonomous: Mapped[bool] = mapped_column(Boolean, default=True)
    critic_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class EventRule(UuidMixin, Base):
    """事件路由规则：将外部事件（IM/PR/CI/Agent）按优先级与正则路由到常驻 Agent。"""

    __tablename__ = "event_rule"

    name: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(32), index=True)
    event_type: Mapped[str] = mapped_column(String(64), default="*")
    match_pattern: Mapped[str] = mapped_column(Text, default="")
    agent_slug: Mapped[str] = mapped_column(String(64), index=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ExternalEvent(UuidMixin, Base):
    """外部事件队列与执行审计日志。"""

    __tablename__ = "external_event"

    delivery_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    source: Mapped[str] = mapped_column(String(32), index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    thread_key: Mapped[str] = mapped_column(String(255), index=True, default="")
    actor: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    callback_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), index=True, default="pending")
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    router_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    work_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("work_item.id", ondelete="SET NULL"), nullable=True
    )
    matched_rule_id: Mapped[int | None] = mapped_column(
        ForeignKey("event_rule.id", ondelete="SET NULL"), nullable=True
    )
    agent_slug: Mapped[str | None] = mapped_column(String(64), nullable=True)
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversation.id", ondelete="SET NULL"), nullable=True
    )
    result_summary: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkItem(UuidMixin, Base):
    """Super Agent Ticket：由常驻 LLM Router 创建，交给并发 Worker 池在隔离会话中执行。"""

    __tablename__ = "work_item"

    title: Mapped[str] = mapped_column(Text)
    goal: Mapped[str] = mapped_column(Text)
    agent_slug: Mapped[str] = mapped_column(String(64), index=True)
    thread_key: Mapped[str] = mapped_column(String(255), default="", index=True)
    tools: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversation.id", ondelete="SET NULL"), nullable=True
    )
    source_event_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    result_summary: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
