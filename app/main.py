"""FastAPI 入口、路由挂载。"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.admin.routes import api as admin_api_router
from app.admin.routes import router as admin_router
from app.chat.routes import router as chat_router
from app.config import Settings, get_settings
from app.db import get_db
from app.events import get_runtime, seed_defaults
from app.events.routes import router as events_router
from app.security import current_user
from app.templating import templates

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("agentos")

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="Super Agent OS", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
app.include_router(admin_router)
app.include_router(admin_api_router)
app.include_router(chat_router)
app.include_router(events_router)


@app.on_event("startup")
def _startup() -> None:
    settings = get_settings()
    for directory in (settings.attachment_root, settings.workspace_root):
        directory.mkdir(parents=True, exist_ok=True)
    _ensure_builtin_tools()
    if settings.event_worker_enabled:
        get_runtime().start()
    if not settings.model_configured:
        log.warning(
            "ANTHROPIC_API_KEY 未设置：界面、工具与管理后台可用，但调用模型会返回可读错误。"
        )
    if not settings.admin_password:
        log.warning("ADMIN_PASSWORD 未设置：管理后台无法登录。")


@app.on_event("shutdown")
def _shutdown() -> None:
    get_runtime().stop()


@app.get("/api/health")
def health(db: Session = Depends(get_db), settings: Settings = Depends(get_settings)) -> JSONResponse:
    """A0 验收点。数据库不通也要返回可读内容，不要 500。"""
    db_ok = True
    db_error = None
    try:
        db.execute(text("select 1"))
    except Exception as exc:  # pragma: no cover - 只有数据库真挂了才走到
        db_ok = False
        db_error = str(exc)

    rt = get_runtime()
    body = {
        "status": "ok" if db_ok else "degraded",
        "database": {"ok": db_ok, "url": settings.database_url, "error": db_error},
        "model": {"configured": settings.model_configured, "default": settings.model},
        "computer_use": {"configured": settings.computer_use_configured},
        "super_agent": {"router_running": rt.is_running, "active_workers": rt.active_workers},
    }
    return JSONResponse(body, status_code=200 if db_ok else 503)


@app.get("/", response_class=HTMLResponse)
def index(request: Request, settings: Settings = Depends(get_settings)) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "chat.html",
        {
            "models": settings.available_models,
            "default_model": settings.model,
            "default_secondary": settings.secondary_model,
            "model_configured": settings.model_configured,
            "admin_user": current_user(request, settings),
        },
    )


def _ensure_builtin_tools() -> None:
    """内建工具（文件管理）不需要管理员上架，启动时保证它在工具表里。"""
    from sqlalchemy import select

    from app.config import get_settings
    from app.db import session_scope
    from app.models import Tool

    settings = get_settings()

    try:
        with session_scope() as db:
            builtins = [
                ("files", "文件管理（搜索与取用）"),
                ("critic", "结果审查（副模型）"),
                ("subagent", "子 agent（副模型）"),
                ("events", "事件总线与 Agent 协同"),
            ]
            if settings.computer_use_configured:
                if db.scalar(select(Tool).where(Tool.slug == "computer")) is None:
                    db.add(Tool(slug="computer", kind="computer", name="Computer use (macOS)",
                                spec={"bridge": settings.computer_use_bridge_url},
                                is_enabled=True))
                    log.info("已注册 computer use 工具")
            for slug, name in builtins:
                if db.scalar(select(Tool).where(Tool.slug == slug)) is None:
                    db.add(Tool(slug=slug, kind="builtin", name=name,
                                spec={"builtin": slug}, is_enabled=True))
                    log.info("已注册内建工具 %s", slug)
            seed_defaults(db)
    except Exception:  # pragma: no cover - 启动期不能因为这个挂掉
        log.exception("注册内建工具失败")
