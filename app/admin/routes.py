"""管理后台（规格 09-admin-console.md）：四个画面。

服务端渲染 + HTMX。**不为「行动历史」和「软件清单」建表**——
行动历史完全从 message 读，软件就是 tool 表里 kind=cli 的行 + 运行时探测。
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.admin import versions as versions_module
from app.config import Settings, get_settings
from app.db import get_db
from app.models import (
    AgentProfile,
    Attachment,
    ComputerSkill,
    ComputerSkillRun,
    Conversation,
    ExternalEvent,
    Message,
    Tool,
    WorkItem,
)
from app.security import (
    COOKIE_NAME,
    LOCAL_USER,
    check_password,
    current_user,
    issue_session,
    require_admin_api,
    require_admin_page,
)
from app.templating import templates
from app.tools.cli.spec import SpecError, parse_spec
from app.tools.mcp.toolset import clear_discovery_cache
from app.tools.registry import build_toolset, clear_cache

log = logging.getLogger("agentos.admin")

router = APIRouter(prefix="/admin", tags=["admin"])
api = APIRouter(prefix="/api/admin", tags=["admin-api"])


# ───────────────────────────────────────────────────────────── 登录
@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str = "/admin/tools",
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    if current_user(request, settings):
        return RedirectResponse(url=next, status_code=303)
    return templates.TemplateResponse(
        request,
        "admin/login.html",
        {"next": next, "error": None, "password_configured": bool(settings.admin_password)},
    )


@router.post("/login")
def login_submit(
    request: Request,
    password: str = Form(""),
    next: str = Form("/admin/tools"),
    settings: Settings = Depends(get_settings),
):
    if not check_password(password, settings):
        message = (
            "ADMIN_PASSWORD 未设置，无法登录。请在 .env 里设置后重建容器（docker compose up -d）。"
            if not settings.admin_password
            else "密码不对。"
        )
        return templates.TemplateResponse(
            request,
            "admin/login.html",
            {"next": next, "error": message, "password_configured": bool(settings.admin_password)},
            status_code=401,
        )
    response = RedirectResponse(url=next or "/admin/tools", status_code=303)
    response.set_cookie(COOKIE_NAME, issue_session(settings), httponly=True, samesite="lax", path="/")
    return response


@router.post("/logout")
def logout():
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def admin_home():
    return RedirectResponse(url="/admin/tools", status_code=303)


# ─────────────────────────────────────────────────── 1. 工具管理
def _tool_view(tool: Tool) -> dict[str, Any]:
    toolset = build_toolset(tool)
    spec = tool.spec or {}
    detail = ""
    if tool.kind == "cli":
        detail = spec.get("binary", "")
    elif tool.kind == "mcp":
        detail = spec.get("url", "")
    return {
        "tool": tool,
        "functions": [f.name for f in toolset.functions],
        "detail": detail,
        "spec_json": json.dumps(spec, ensure_ascii=False, indent=2),
    }


def _capability_overlap(views: list[dict[str, Any]]) -> list[str]:
    """同一个能力不要出现两个工具——模型在两条等价路径之间一定挑差的那条。

    这个画面要让这种重复看得见。判据：可交付的扩展名有交集。
    """
    warnings = []
    cli = [v for v in views if v["tool"].kind == "cli" and v["tool"].is_enabled]
    for i, a in enumerate(cli):
        for b in cli[i + 1 :]:
            ext_a = set((a["tool"].spec or {}).get("deliverable_extensions") or [])
            ext_b = set((b["tool"].spec or {}).get("deliverable_extensions") or [])
            shared = ext_a & ext_b
            interesting = shared - {".png", ".pdf", ".svg", ".json", ".txt", ".csv"}
            if interesting:
                warnings.append(
                    f"{a['tool'].slug} 和 {b['tool'].slug} 都能产出 "
                    f"{', '.join(sorted(interesting))}——能力重复时模型一定会挑差的那条，考虑下架一个。"
                )
    return warnings


@router.get("/tools", response_class=HTMLResponse)
def tools_page(
    request: Request,
    admin: str = Depends(require_admin_page),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    tools = list(db.scalars(select(Tool).order_by(Tool.kind, Tool.slug)))
    views = [_tool_view(t) for t in tools]
    return templates.TemplateResponse(
        request,
        "admin/tools.html",
        {
            "admin_user": admin,
            "views": views,
            "active": "tools",
            "overlaps": _capability_overlap(views),
        },
    )


def _get_tool(db: Session, uuid: str) -> Tool:
    tool = db.scalar(select(Tool).where(Tool.uuid == uuid))
    if tool is None:
        raise HTTPException(status_code=404, detail="没有这个工具。")
    return tool


@api.post("/tools/{uuid}/toggle", response_class=HTMLResponse)
def toggle_tool(
    request: Request,
    uuid: str,
    admin: str = Depends(require_admin_api),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """写 is_enabled 的地方只保留这一处（软件管理画面复用同一个接口）。"""
    tool = _get_tool(db, uuid)
    tool.is_enabled = not tool.is_enabled
    db.commit()
    clear_cache()
    return templates.TemplateResponse(
        request, "admin/_toggle.html", {"tool": tool}
    )


@api.post("/tools/{uuid}/spec", response_class=HTMLResponse)
def save_spec(
    request: Request,
    uuid: str,
    spec: str = Form(""),
    admin: str = Depends(require_admin_api),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """校验不过就不许保存，把 SpecError 原文显示出来。"""
    tool = _get_tool(db, uuid)
    try:
        data = json.loads(spec)
    except json.JSONDecodeError as exc:
        return templates.TemplateResponse(
            request,
            "admin/_status.html",
            {"error": f"不是合法 JSON：第 {exc.lineno} 行第 {exc.colno} 列 — {exc.msg}"},
            status_code=422,
        )

    if tool.kind == "cli":
        try:
            parsed = parse_spec(data)
        except SpecError as exc:
            return templates.TemplateResponse(
                request, "admin/_status.html", {"error": str(exc)}, status_code=422
            )
        if parsed.slug != tool.slug:
            return templates.TemplateResponse(
                request,
                "admin/_status.html",
                {"error": f"不能改 slug（现在是 {tool.slug}，spec 里写的是 {parsed.slug}）。"},
                status_code=422,
            )
        tool.name = parsed.name
    elif tool.kind == "mcp":
        if not isinstance(data, dict) or not (data.get("url") or "").strip():
            return templates.TemplateResponse(
                request, "admin/_status.html", {"error": "MCP 的 spec 必须有 url 字段。"},
                status_code=422,
            )

    tool.spec = data
    db.commit()
    clear_cache()
    clear_discovery_cache()
    toolset = build_toolset(tool)
    return templates.TemplateResponse(
        request,
        "admin/_status.html",
        {
            "ok": (
                f"已保存。生成 {len(toolset.functions)} 个函数："
                f"{', '.join(f.name for f in toolset.functions) or '（一个都没有——检查 spec）'}"
            )
        },
    )


@api.post("/tools/reload", response_class=HTMLResponse)
def reload_tools(request: Request, admin: str = Depends(require_admin_api)) -> HTMLResponse:
    clear_cache()
    clear_discovery_cache()
    versions_module.clear_cache()
    return templates.TemplateResponse(
        request, "admin/_status.html", {"ok": "已清掉 toolset 缓存、MCP 发现缓存和版本缓存。"}
    )


@api.post("/tools", response_class=HTMLResponse)
def create_tool(
    request: Request,
    kind: str = Form("cli"),
    spec: str = Form(""),
    slug: str = Form(""),
    name: str = Form(""),
    url: str = Form(""),
    token: str = Form(""),
    admin: str = Depends(require_admin_api),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    if kind == "cli":
        try:
            data = json.loads(spec)
            parsed = parse_spec(data)
        except json.JSONDecodeError as exc:
            return templates.TemplateResponse(
                request, "admin/_status.html", {"error": f"不是合法 JSON：{exc}"}, status_code=422
            )
        except SpecError as exc:
            return templates.TemplateResponse(
                request, "admin/_status.html", {"error": str(exc)}, status_code=422
            )
        target_slug, target_name, target_spec = parsed.slug, parsed.name, data
    else:
        target_slug = (slug or "").strip().lower().replace("-", "_")
        if not target_slug or not url.strip():
            return templates.TemplateResponse(
                request, "admin/_status.html", {"error": "MCP 工具需要 slug 和 url。"},
                status_code=422,
            )
        target_name = name.strip() or target_slug
        target_spec = {
            "url": url.strip(),
            "token": token.strip() or None,
            "allowed_tools": [],
            "allow_private_hosts": False,
        }

    existing = db.scalar(select(Tool).where(Tool.slug == target_slug))
    if existing is not None:
        return templates.TemplateResponse(
            request,
            "admin/_status.html",
            {"error": f"slug '{target_slug}' 已经存在了（{existing.kind}）。改上面那一行的 spec 即可。"},
            status_code=422,
        )

    tool = Tool(slug=target_slug, kind=kind, name=target_name, spec=target_spec, is_enabled=True)
    db.add(tool)
    db.commit()
    clear_cache()
    toolset = build_toolset(tool)
    return templates.TemplateResponse(
        request,
        "admin/_status.html",
        {
            "ok": f"已上架 {target_slug}，生成 {len(toolset.functions)} 个函数。刷新页面看列表。",
            "reload": True,
        },
    )


@api.delete("/tools/{uuid}")
def delete_tool(
    uuid: str, admin: str = Depends(require_admin_api), db: Session = Depends(get_db)
) -> JSONResponse:
    tool = _get_tool(db, uuid)
    db.delete(tool)
    db.commit()
    clear_cache()
    return JSONResponse({"ok": True})


# ─────────────────────────────────────────────── 2. 软件管理
@router.get("/software", response_class=HTMLResponse)
def software_page(
    request: Request,
    admin: str = Depends(require_admin_page),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    rows = []
    for tool in db.scalars(select(Tool).where(Tool.kind == "cli").order_by(Tool.slug)):
        spec = tool.spec or {}
        result = versions_module.probe(spec.get("binary", ""), spec.get("version_args"))
        rows.append({"tool": tool, "probe": result, "binary": spec.get("binary", "")})
    return templates.TemplateResponse(
        request, "admin/software.html", {"admin_user": admin, "rows": rows, "active": "software"}
    )


# ─────────────────────────────────────────────── 3. 行动历史
def _tool_display_names(db: Session) -> dict[str, str]:
    """从 tool_name 的 cli_<slug>_* 前缀反查显示名。"""
    return {t.slug: t.name for t in db.scalars(select(Tool))}


def _slug_of(tool_name: str | None) -> str | None:
    if not tool_name:
        return None
    if tool_name.startswith("cli_"):
        rest = tool_name[4:]
        for action in ("_run", "_ls", "_write", "_import", "_show", "_deliver"):
            if rest.endswith(action):
                return rest[: -len(action)]
        return rest
    if tool_name.startswith("mcp_"):
        return tool_name[4:].split("_")[0]
    if tool_name.startswith("computer_"):
        return "computer"
    return None


def _action_of(tool_name: str | None) -> str:
    if not tool_name:
        return ""
    for action in ("run", "ls", "write", "import", "show", "deliver"):
        if tool_name.endswith("_" + action):
            return action
    return tool_name


@router.get("/actions", response_class=HTMLResponse)
def actions_page(
    request: Request,
    admin: str = Depends(require_admin_page),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """用户列表。单机单组织，所以只有一个本地账号。"""
    conv_count = db.scalar(select(func.count(Conversation.id))) or 0
    tool_calls = db.scalar(select(func.count(Message.id)).where(Message.role == "tool")) or 0
    last = db.scalar(select(func.max(Message.created_at)))
    users = [
        {
            "name": LOCAL_USER,
            "conversations": conv_count,
            "tool_calls": tool_calls,
            "last_active": last,
        }
    ]
    return templates.TemplateResponse(
        request, "admin/actions.html", {"admin_user": admin, "users": users, "active": "actions"}
    )


@router.get("/actions/{user}", response_class=HTMLResponse)
def actions_user_page(
    request: Request,
    user: str,
    admin: str = Depends(require_admin_page),
    db: Session = Depends(get_db),
    tool: str | None = None,
) -> HTMLResponse:
    """某用户的会话列表。tool= 参数按工具名过滤（用到 message(role, tool_name) 索引）。"""
    query = select(Conversation).order_by(Conversation.updated_at.desc()).limit(200)
    conversations = list(db.scalars(query))
    rows = []
    for conv in conversations:
        calls = db.scalar(
            select(func.count(Message.id)).where(
                Message.conversation_id == conv.id, Message.role == "tool"
            )
        ) or 0
        slugs = set()
        for name in db.scalars(
            select(Message.tool_name).where(
                Message.conversation_id == conv.id, Message.role == "tool"
            ).distinct()
        ):
            slug = _slug_of(name)
            if slug:
                slugs.add(slug)
        if tool and tool not in slugs:
            continue
        rows.append({"conversation": conv, "tool_calls": calls, "slugs": sorted(slugs)})

    all_slugs = sorted({s for r in rows for s in r["slugs"]} | set(_tool_display_names(db)))
    return templates.TemplateResponse(
        request,
        "admin/actions_user.html",
        {
            "admin_user": admin,
            "user": user,
            "rows": rows,
            "active": "actions",
            "filter_tool": tool,
            "all_slugs": all_slugs,
            "names": _tool_display_names(db),
        },
    )


@router.get("/actions/{user}/{conversation_uuid}", response_class=HTMLResponse)
def actions_conversation_page(
    request: Request,
    user: str,
    conversation_uuid: str,
    admin: str = Depends(require_admin_page),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """一个会话的事件流。全部从 message 读，不查任何专用表。"""
    conv = db.scalar(select(Conversation).where(Conversation.uuid == conversation_uuid))
    if conv is None:
        raise HTTPException(status_code=404, detail="没有这个会话。")

    messages = list(
        db.scalars(
            select(Message).where(Message.conversation_id == conv.id).order_by(Message.id)
        )
    )
    names = _tool_display_names(db)
    events = []
    for index, msg in enumerate(messages):
        if msg.role != "tool":
            continue
        slug = _slug_of(msg.tool_name)
        # 产物挂在**紧邻的下一条** created_by_tool 消息上，
        # 不是 _deliver 那条 tool 消息本身（它的内容只有一句 Success）
        artifacts: list[Attachment] = []
        nxt = messages[index + 1] if index + 1 < len(messages) else None
        if nxt is not None and nxt.created_by_tool:
            artifacts = list(nxt.attachments)
        content = msg.content or ""
        failed = msg.status == "failed" or content.startswith(("Command failed", "Error:"))
        events.append(
            {
                "time": msg.created_at,
                "software": names.get(slug or "", slug or "—"),
                "action": _action_of(msg.tool_name),
                "function": msg.tool_name,
                "args": json.dumps(msg.tool_args or {}, ensure_ascii=False, indent=2),
                "result": content,
                "failed": failed,
                "artifacts": artifacts,
            }
        )

    return templates.TemplateResponse(
        request,
        "admin/actions_conversation.html",
        {
            "admin_user": admin,
            "user": user,
            "conversation": conv,
            "events": events,
            "message_count": len(messages),
            "active": "actions",
        },
    )


# ─────────────────────────────────────────────── 4. 技能管理
@router.get("/skills", response_class=HTMLResponse)
def skills_page(
    request: Request,
    admin: str = Depends(require_admin_page),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    skills = list(
        db.scalars(select(ComputerSkill).order_by(ComputerSkill.app_identifier, ComputerSkill.slug))
    )
    runs = list(
        db.scalars(
            select(ComputerSkillRun)
            .where(ComputerSkillRun.status == "unconfirmed")
            .order_by(ComputerSkillRun.created_at.desc())
            .limit(100)
        )
    )
    return templates.TemplateResponse(
        request,
        "admin/skills.html",
        {
            "admin_user": admin,
            "skills": skills,
            "runs": runs,
            "active": "skills",
            "bridge_configured": settings.computer_use_configured,
        },
    )


@api.get("/skills")
def list_skills(
    admin: str = Depends(require_admin_api), db: Session = Depends(get_db)
) -> list[dict[str, Any]]:
    out = []
    for skill in db.scalars(select(ComputerSkill).order_by(ComputerSkill.id)):
        out.append(
            {
                "uuid": skill.uuid,
                "app_identifier": skill.app_identifier,
                "app_name": skill.app_name,
                "slug": skill.slug,
                "title": skill.title,
                "params": skill.params,
                "steps": skill.steps,
                "source": skill.source,
                "is_active": skill.is_active,
                "revision": skill.revision,
                "times_used": skill.times_used,
                "failure_count": skill.failure_count,
                "drift_count": skill.drift_count,
                "last_error": skill.last_error,
            }
        )
    return out


@api.post("/skills/{uuid}")
def edit_skill(
    uuid: str,
    payload: dict[str, Any],
    admin: str = Depends(require_admin_api),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """管理员编辑：可改标题 / 调用名 / 备注 / 坐标 / 输入值，source 变成 edited。"""
    skill = db.scalar(select(ComputerSkill).where(ComputerSkill.uuid == uuid))
    if skill is None:
        raise HTTPException(status_code=404, detail="没有这个技能。")
    for field in ("title", "slug"):
        if field in payload and isinstance(payload[field], str) and payload[field].strip():
            setattr(skill, field, payload[field].strip())
    if "is_active" in payload:
        skill.is_active = bool(payload["is_active"])
    if "steps" in payload and isinstance(payload["steps"], list):
        skill.steps = payload["steps"]
    skill.source = "edited"
    skill.revision += 1
    db.commit()
    return JSONResponse({"ok": True, "revision": skill.revision})


@api.delete("/skills/{uuid}")
def delete_skill(
    uuid: str, admin: str = Depends(require_admin_api), db: Session = Depends(get_db)
) -> JSONResponse:
    skill = db.scalar(select(ComputerSkill).where(ComputerSkill.uuid == uuid))
    if skill is None:
        raise HTTPException(status_code=404, detail="没有这个技能。")
    db.delete(skill)
    db.commit()
    return JSONResponse({"ok": True})


@api.post("/skills/runs/{uuid}/promote")
def promote_run(
    uuid: str, admin: str = Depends(require_admin_api), db: Session = Depends(get_db)
) -> JSONResponse:
    """手动昇格：把一条未确认记录变成技能（confirmed_by=admin）。"""
    run = db.scalar(select(ComputerSkillRun).where(ComputerSkillRun.uuid == uuid))
    if run is None:
        raise HTTPException(status_code=404, detail="没有这条记录。")
    try:
        from app.tools.computer.skills.distill import promote_run_to_skill
    except ImportError:
        return JSONResponse(
            {"ok": False, "error": "技能蒸馏还没实现（阶段 9）。"}, status_code=501
        )

    skill, error = promote_run_to_skill(db, run, confirmed_by="admin")
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=422)
    return JSONResponse({"ok": True, "skill_uuid": skill.uuid if skill else None})


# ─────────────────────────────────────────────── 5. 文件管理
def _files_context(request: Request, admin: str, root: str, path: str,
                   query: str = "") -> dict[str, Any]:
    from app.files import service

    context: dict[str, Any] = {
        "admin_user": admin,
        "active": "files",
        "roots": list(service.roots().values()),
        "current_root": root,
        "current_path": path,
        "query": query,
        "stats": service.stats(),
        "human_size": service.human_size,
    }
    crumbs = []
    accumulated = ""
    for part in [p for p in path.split("/") if p]:
        accumulated = f"{accumulated}/{part}".lstrip("/")
        crumbs.append({"name": part, "path": accumulated})
    context["crumbs"] = crumbs
    context["parent_path"] = path.rsplit("/", 1)[0] if "/" in path else ""
    return context


@router.get("/files", response_class=HTMLResponse)
def files_page(
    request: Request,
    admin: str = Depends(require_admin_page),
    root: str = "library",
    path: str = "",
    q: str = "",
) -> HTMLResponse:
    from app.files import service

    context = _files_context(request, admin, root, path, q)
    if q.strip():
        context["results"] = [e for e in service.search(q, limit=300)]
        context["entries"] = []
    else:
        try:
            root_obj, _target, entries = service.listdir(root, path)
            context["entries"] = entries
            context["root_obj"] = root_obj
        except service.FileError as exc:
            context["entries"] = []
            context["error"] = str(exc)
        context["results"] = None
    return templates.TemplateResponse(request, "admin/files.html", context)


@router.get("/files/table", response_class=HTMLResponse)
def files_table(
    request: Request,
    admin: str = Depends(require_admin_page),
    root: str = "library",
    path: str = "",
    q: str = "",
) -> HTMLResponse:
    """HTMX 局部刷新：搜索框每敲一下就换这一块。"""
    from app.files import service

    context = _files_context(request, admin, root, path, q)
    if q.strip():
        context["results"] = service.search(q, limit=300)
        context["entries"] = []
    else:
        try:
            _root_obj, _target, entries = service.listdir(root, path)
            context["entries"] = entries
        except service.FileError as exc:
            context["entries"] = []
            context["error"] = str(exc)
        context["results"] = None
    return templates.TemplateResponse(request, "admin/_files_table.html", context)


@api.post("/files/upload", response_class=HTMLResponse)
def files_upload(
    request: Request,
    root: str = Form("library"),
    path: str = Form(""),
    files: list[UploadFile] = File(...),
    admin: str = Depends(require_admin_api),
) -> HTMLResponse:
    from app.files import service

    saved, failed = [], []
    for item in files:
        try:
            entry = service.save_upload(root, path, item.filename or "upload.bin", item.file)
            saved.append(entry.name)
        except service.FileError as exc:
            failed.append(f"{item.filename}: {exc}")

    if failed and not saved:
        return templates.TemplateResponse(
            request, "admin/_status.html", {"error": "；".join(failed)}, status_code=422
        )
    message = f"已上传 {len(saved)} 个文件：{', '.join(saved)}。agent 现在就能搜到它们。"
    if failed:
        message += f"（{len(failed)} 个失败：{'；'.join(failed)}）"
    return templates.TemplateResponse(
        request, "admin/_status.html", {"ok": message, "reload": True}
    )


@api.post("/files/mkdir", response_class=HTMLResponse)
def files_mkdir(
    request: Request,
    root: str = Form("library"),
    path: str = Form(""),
    name: str = Form(...),
    admin: str = Depends(require_admin_api),
) -> HTMLResponse:
    from app.files import service

    try:
        entry = service.make_directory(root, path, name)
    except service.FileError as exc:
        return templates.TemplateResponse(
            request, "admin/_status.html", {"error": str(exc)}, status_code=422
        )
    return templates.TemplateResponse(
        request, "admin/_status.html", {"ok": f"已建目录 {entry.name}。", "reload": True}
    )


@api.post("/files/delete", response_class=HTMLResponse)
def files_delete(
    request: Request,
    root: str = Form(...),
    path: str = Form(...),
    admin: str = Depends(require_admin_api),
) -> HTMLResponse:
    from app.files import service

    try:
        service.delete(root, path)
    except service.FileError as exc:
        return templates.TemplateResponse(
            request, "admin/_status.html", {"error": str(exc)}, status_code=422
        )
    return templates.TemplateResponse(
        request, "admin/_status.html", {"ok": f"已删除 {path}。", "reload": True}
    )


@api.post("/files/rename", response_class=HTMLResponse)
def files_rename(
    request: Request,
    root: str = Form(...),
    path: str = Form(...),
    name: str = Form(...),
    admin: str = Depends(require_admin_api),
) -> HTMLResponse:
    from app.files import service

    try:
        entry = service.rename(root, path, name)
    except service.FileError as exc:
        return templates.TemplateResponse(
            request, "admin/_status.html", {"error": str(exc)}, status_code=422
        )
    return templates.TemplateResponse(
        request, "admin/_status.html", {"ok": f"已改名为 {entry.name}。", "reload": True}
    )


@router.get("/files/download")
def files_download(
    root: str,
    path: str,
    admin: str = Depends(require_admin_page),
):
    from fastapi.responses import FileResponse

    from app.files import service

    try:
        _root, target = service.resolve(root, path)
    except service.FileError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="没有这个文件。")
    return FileResponse(target, media_type=service.guess_mimetype(target),
                        filename=target.name)


@api.get("/files/search")
def files_search_api(
    q: str,
    limit: int = 100,
    admin: str = Depends(require_admin_api),
) -> list[dict[str, Any]]:
    from app.files import service

    return [entry.as_dict() for entry in service.search(q, limit=limit)]


# ─────────────────────────────────────────────────── 6. 事件驱动 & 常驻 Agent
@router.get("/events", response_class=HTMLResponse)
def events_page(
    request: Request,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin_page),
) -> HTMLResponse:
    from app.events import get_runtime

    rt = get_runtime()
    events = list(db.scalars(select(ExternalEvent).order_by(ExternalEvent.id.desc()).limit(50)))
    tickets = list(db.scalars(select(WorkItem).order_by(WorkItem.id.desc()).limit(30)))
    conv_ids = {e.conversation_id for e in events if e.conversation_id} | {
        t.conversation_id for t in tickets if t.conversation_id
    }
    conv_map: dict[int, str] = {}
    if conv_ids:
        for cid, cuuid in db.execute(
            select(Conversation.id, Conversation.uuid).where(Conversation.id.in_(conv_ids))
        ):
            conv_map[cid] = cuuid
    return templates.TemplateResponse(
        request,
        "admin/events.html",
        {
            "active": "events",
            "router_running": rt.is_running,
            "active_workers": rt.active_workers,
            "events": events,
            "tickets": tickets,
            "conv_map": conv_map,
        },
    )


@api.post("/events/simulate", response_class=HTMLResponse)
def admin_simulate_event(
    request: Request,
    preset: str = Form(...),
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin_api),
) -> HTMLResponse:
    from app.events.routes import simulate_preset

    try:
        ev = simulate_preset(db, preset)
    except HTTPException as exc:
        return templates.TemplateResponse(
            request, "admin/_status.html", {"error": exc.detail}, status_code=400
        )
    return templates.TemplateResponse(
        request,
        "admin/_status.html",
        {"ok": f"已入队事件 {ev.source}/{ev.event_type}（{ev.uuid[:8]}），常驻 LLM Router 已唤醒。", "reload": True},
    )


@router.get("/agents", response_class=HTMLResponse)
def agents_page(
    request: Request,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin_page),
) -> HTMLResponse:
    agents = list(db.scalars(select(AgentProfile).order_by(AgentProfile.slug.asc())))
    return templates.TemplateResponse(
        request,
        "admin/agents.html",
        {"active": "agents", "agents": agents},
    )


@api.post("/agents", response_class=HTMLResponse)
def admin_upsert_agent(
    request: Request,
    slug: str = Form(...),
    name: str = Form(...),
    description: str = Form(""),
    system_prompt: str = Form(""),
    tools: str = Form(""),
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin_api),
) -> HTMLResponse:
    clean_slug = slug.strip().lower()
    if not clean_slug:
        return templates.TemplateResponse(
            request, "admin/_status.html", {"error": "slug 不能为空。"}, status_code=422
        )
    tool_list = [t.strip() for t in tools.split(",") if t.strip()]
    existing = db.scalar(select(AgentProfile).where(AgentProfile.slug == clean_slug))
    if existing is not None:
        existing.name = name.strip() or existing.name
        existing.description = description.strip()
        existing.system_prompt = system_prompt.strip()
        existing.enabled_tool_slugs = tool_list
        db.commit()
        msg = f"已更新常驻 Agent：{clean_slug}"
    else:
        db.add(
            AgentProfile(
                slug=clean_slug,
                name=name.strip() or clean_slug,
                description=description.strip(),
                system_prompt=system_prompt.strip(),
                enabled_tool_slugs=tool_list,
                autonomous=True,
                critic_enabled=False,
                is_enabled=True,
            )
        )
        db.commit()
        msg = f"已创建常驻 Agent：{clean_slug}"
    return templates.TemplateResponse(
        request, "admin/_status.html", {"ok": msg, "reload": True}
    )


@api.post("/agents/{uuid}/toggle", response_class=HTMLResponse)
def admin_toggle_agent(
    request: Request,
    uuid: str,
    db: Session = Depends(get_db),
    admin: str = Depends(require_admin_api),
) -> HTMLResponse:
    agent = db.scalar(select(AgentProfile).where(AgentProfile.uuid == uuid))
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent 不存在。")
    agent.is_enabled = not agent.is_enabled
    db.commit()
    return templates.TemplateResponse(
        request,
        "admin/_status.html",
        {"ok": f"Agent {agent.slug} 已{'启用' if agent.is_enabled else '停用'}。", "reload": True},
    )
