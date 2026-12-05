"""Super Agent OS 事件驱动子系统。"""
from __future__ import annotations

from app.events.runtime import SuperAgentRuntime, get_runtime
from app.events.seed import seed_defaults

get_dispatcher = get_runtime

__all__ = ["SuperAgentRuntime", "get_runtime", "get_dispatcher", "seed_defaults"]
