"""初始化默认的常驻 Agent 画像（由常驻 LLM Router 动态派发）。"""
from __future__ import annotations

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AgentProfile

log = logging.getLogger("agentos.events.seed")

DEFAULT_AGENTS = [
    {
        "slug": "pr-reviewer",
        "name": "PR Review Agent",
        "description": "负责 GitHub PR 评论与代码变更审查，可调用 git_inspect 检查仓库差异。",
        "system_prompt": (
            "You are the PR Review Worker Agent. Inspect repository state/diffs with `cli_git_inspect_run` "
            "when available, analyze the PR context, and produce concise, actionable review feedback."
        ),
        "enabled_tool_slugs": ["git_inspect", "files", "subagent", "events"],
        "autonomous": True,
        "critic_enabled": False,
    },
    {
        "slug": "ci-fixer",
        "name": "CI Failure Triage Agent",
        "description": "负责诊断 CI 构建/测试失败，定位根因并在需要时通过 event_emit 协同下游处理。",
        "system_prompt": (
            "You are the CI Failure Triage Worker Agent. Diagnose failing workflows, inspect git history "
            "or files, summarize root causes, and emit follow-up events via `event_emit` if needed."
        ),
        "enabled_tool_slugs": ["git_inspect", "n8n", "files", "subagent", "events"],
        "autonomous": True,
        "critic_enabled": False,
    },
    {
        "slug": "im-assistant",
        "name": "IM Group Chat Assistant",
        "description": "负责响应团队群聊需求，调用 Mermaid/Slides/LibreOffice 等 CLI 工具生成产物。",
        "system_prompt": (
            "You are the IM Group Chat Worker Agent. Drive real CLI tools (mermaid, slides, libreoffice, etc.) "
            "to fulfill team requests and return concise, verified results."
        ),
        "enabled_tool_slugs": ["mermaid", "slides", "files", "subagent", "events"],
        "autonomous": True,
        "critic_enabled": False,
    },
    {
        "slug": "workflow-orchestrator",
        "name": "Multi-Agent Workflow Orchestrator",
        "description": "负责跨工具、跨 Agent 的多步骤自动化工作流编排（n8n / mermaid / files）。",
        "system_prompt": (
            "You are the Multi-Agent Workflow Orchestrator Worker. Coordinate multi-step automation "
            "across CLI tools (n8n, mermaid, files) for complex handoff tasks."
        ),
        "enabled_tool_slugs": ["n8n", "mermaid", "files", "subagent", "events"],
        "autonomous": True,
        "critic_enabled": False,
    },
]


def seed_defaults(db: Session) -> None:
    """幂等写入默认常驻 Agent（仅在表为空时填充）。"""
    if (db.scalar(select(func.count()).select_from(AgentProfile)) or 0) == 0:
        for item in DEFAULT_AGENTS:
            db.add(AgentProfile(**item))
        db.commit()
        log.info("已初始化 %d 个默认常驻 Agent", len(DEFAULT_AGENTS))
