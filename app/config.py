"""环境变量读取（规格 10-packaging.md 的表）。

这里是唯一读 os.environ 的地方（凭据透传除外，见 tools/cli/runner.py）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

DEFAULT_MODEL = "claude-opus-5"
# 副模型：sub-agent 与 critic 用。要有视觉能力（critic 要看图），但不必是最贵的那个。
DEFAULT_SECONDARY_MODEL = "claude-sonnet-5"
AVAILABLE_MODELS = ["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5"]


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    anthropic_api_key: str = ""
    model: str = DEFAULT_MODEL
    secondary_model: str = DEFAULT_SECONDARY_MODEL
    database_url: str = "sqlite:////data/agentos.db"
    attachment_root: Path = Path("/data/attachments")
    workspace_root: Path = Path("/workspaces")
    admin_password: str = ""
    session_secret: str = ""
    computer_use_bridge_url: str = ""
    computer_use_bridge_token: str = ""
    github_webhook_secret: str = ""
    im_webhook_secret: str = ""
    event_worker_enabled: bool = True
    event_poll_interval: float = 1.0
    router_batch_size: int = 16
    worker_max_concurrency: int = 4
    worker_timeout_seconds: int = 600
    language: str = "zh"
    max_upload_bytes: int = 50 * 1024 * 1024
    max_uploads_per_message: int = 30
    available_models: list[str] = field(default_factory=lambda: list(AVAILABLE_MODELS))

    @property
    def model_configured(self) -> bool:
        return bool(self.anthropic_api_key)

    @property
    def computer_use_configured(self) -> bool:
        return bool(self.computer_use_bridge_url and self.computer_use_bridge_token)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        anthropic_api_key=_env("ANTHROPIC_API_KEY"),
        model=_env("AGENTOS_MODEL", DEFAULT_MODEL),
        secondary_model=_env("AGENTOS_SECONDARY_MODEL", DEFAULT_SECONDARY_MODEL),
        database_url=_env("DATABASE_URL", "sqlite:////data/agentos.db"),
        attachment_root=Path(_env("ATTACHMENT_ROOT", "/data/attachments")),
        workspace_root=Path(_env("WORKSPACE_ROOT", "/workspaces")),
        admin_password=_env("ADMIN_PASSWORD"),
        # 没设就每次启动随机，重启即掉登录态——单机开发够用，也避免写死一个默认密钥。
        session_secret=_env("AGENTOS_SESSION_SECRET") or os.urandom(32).hex(),
        computer_use_bridge_url=_env("COMPUTER_USE_BRIDGE_URL"),
        computer_use_bridge_token=_env("COMPUTER_USE_BRIDGE_TOKEN"),
        github_webhook_secret=_env("GITHUB_WEBHOOK_SECRET"),
        im_webhook_secret=_env("IM_WEBHOOK_SECRET"),
        event_worker_enabled=_env_bool("EVENT_WORKER_ENABLED", True),
        event_poll_interval=float(_env("EVENT_POLL_INTERVAL", "1.0") or "1.0"),
        router_batch_size=int(_env("ROUTER_BATCH_SIZE", "16") or "16"),
        worker_max_concurrency=int(_env("WORKER_MAX_CONCURRENCY", "4") or "4"),
        worker_timeout_seconds=int(_env("WORKER_TIMEOUT_SECONDS", "600") or "600"),
        language=_env("AGENTOS_LANGUAGE", "zh"),
    )
