"""附件入站路由 + 出站交付（规格 03-agent-loop.md §附件）。

入站：上传时只存盘；真正决定去向是在建 user message 时，
按**这条消息勾选了哪些工具**来路由。
"""
from __future__ import annotations

import base64

import logging
import mimetypes
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import Attachment, Message
from app.tools.registry import toolsets_for

log = logging.getLogger("agentos.attachments")

# 能直接抽成文本塞进 user message 的类型
TEXT_MIMETYPES = {
    "text/plain",
    "text/markdown",
    "text/csv",
    "text/x-markdown",
    "application/json",
    "application/xml",
    "text/xml",
    "application/x-yaml",
    "text/yaml",
}
OOXML_TEXT_MIMETYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
# 模型能直接看的图片类型
NATIVE_IMAGE_MIMETYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}

MAX_EMBEDDED_TEXT_CHARS = 100_000


def guess_mimetype(filename: str, override: dict[str, str] | None = None) -> str:
    ext = Path(filename).suffix.lower()
    if override and ext in override:
        return override[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def route_inbound(
    db: Session,
    message: Message,
    attachment_uuids: list[str],
    settings: Settings,
) -> list[Attachment]:
    """把上传的附件绑到这条消息上，并决定它们的去向。"""
    if not attachment_uuids:
        return []

    rows = list(db.scalars(select(Attachment).where(Attachment.uuid.in_(attachment_uuids))))
    if not rows:
        return []

    toolsets = toolsets_for(db, list(message.enabled_tool_slugs or []))
    extra_blocks: list[dict[str, Any]] = []

    for att in rows:
        att.message_id = message.id
        mimetype = att.mimetype or "application/octet-stream"

        if any(ts.accepts_attachment_mimetype(mimetype) for ts in toolsets):
            # 不进 prompt，等模型调 _import 取
            att.routing = "tool_only"
            extra_blocks.append(
                {
                    "type": "text",
                    "text": (
                        f"[attached file: {att.filename} ({mimetype}, {att.size} bytes), "
                        f"uuid={att.uuid}. It is NOT in any tool workspace yet — "
                        f"copy it in with the matching _import function first.]"
                    ),
                }
            )
        elif mimetype in TEXT_MIMETYPES or mimetype in OOXML_TEXT_MIMETYPES:
            att.routing = "embedded_text"
            text = _extract_text(att)
            extra_blocks.append(
                {
                    "type": "text",
                    "text": f"[attached file: {att.filename}]\n{text}",
                }
            )
        elif mimetype in NATIVE_IMAGE_MIMETYPES:
            att.routing = "native"
            block = _image_block(att)
            if block:
                extra_blocks.append(block)
        else:
            att.routing = "tool_only"
            extra_blocks.append(
                {
                    "type": "text",
                    "text": (
                        f"[attached file: {att.filename} ({mimetype}) — no enabled tool claims "
                        f"this file type, so its contents are not available to you.]"
                    ),
                }
            )

    if extra_blocks:
        blocks = list(message.blocks or [])
        message.blocks = extra_blocks + blocks
        summary = ", ".join(a.filename for a in rows)
        message.content = (message.content or "") + f"\n[附件: {summary}]"
    db.commit()
    return rows


def _extract_text(att: Attachment) -> str:
    path = Path(att.path)
    try:
        if att.mimetype in OOXML_TEXT_MIMETYPES:
            return _extract_ooxml_text(path, att.mimetype)
        raw = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        log.warning("读附件 %s 失败: %s", att.path, exc)
        return f"(无法读取这个文件: {exc})"
    if len(raw) > MAX_EMBEDDED_TEXT_CHARS:
        return raw[:MAX_EMBEDDED_TEXT_CHARS] + f"\n... [截断，原文 {len(raw)} 字符]"
    return raw


def _extract_ooxml_text(path: Path, mimetype: str) -> str:
    """docx / xlsx / pptx 的纯文本抽取。只用标准库的 zipfile + xml。"""
    import re
    import zipfile

    wanted_prefix = {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "word/",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xl/",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": "ppt/slides/",
    }[mimetype]

    chunks: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            names = [n for n in zf.namelist() if n.startswith(wanted_prefix) and n.endswith(".xml")]
            for name in sorted(names)[:200]:
                xml = zf.read(name).decode("utf-8", errors="replace")
                for match in re.findall(r"<(?:w|a|t):t[^>]*>(.*?)</(?:w|a|t):t>", xml, re.S):
                    text = re.sub(r"<[^>]+>", "", match).strip()
                    if text:
                        chunks.append(text)
    except Exception as exc:
        return f"(无法解析这个 Office 文件: {exc})"
    joined = "\n".join(chunks)
    return joined[:MAX_EMBEDDED_TEXT_CHARS] or "(这个文件里没有可抽取的文本)"


def _image_block(att: Attachment) -> dict[str, Any] | None:
    try:
        data = Path(att.path).read_bytes()
    except Exception as exc:
        log.warning("读图片 %s 失败: %s", att.path, exc)
        return None
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": att.mimetype,
            "data": base64.standard_b64encode(data).decode(),
        },
    }


# ══════════════════════════════════════════════════════════════════════════
# 出站：工具产物怎么变成附件（规格 03-agent-loop.md §出站）
#
#  1. 工具立刻返回一个短文本，**不要**在工具里同步建消息。
#  2. 在 callback 里新建一条 role=assistant, created_by_tool=true 的消息，
#     把文件复制进 /data/attachments/ 并绑上去。
#  3. 沙箱里的原文件**不删**，交付后还要能继续改。
# ══════════════════════════════════════════════════════════════════════════

# 长边 > 2000px 或体积 > 4MB 的图会被 API 拒绝，而这个拒绝发生在
# 「工具已经返回之后」，结果是整轮失败而不是这个工具失败。
MAX_IMAGE_EDGE = 2000
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MIN_IMAGE_EDGE = 800

MODEL_IMAGE_MIMETYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

SHOW_INSTRUCTION = (
    "Describe what the image actually shows, then say whether it matches the request. "
    "If it does not, fix the source and rebuild - do not deliver it and do not ask the user first."
)


def store_attachment(
    db: Session,
    settings: Settings,
    source_path: Path,
    filename: str,
    mimetype: str,
    *,
    source: str,
    routing: str | None = None,
) -> Attachment:
    """把一个文件复制进 /data/attachments/<uuid>/<filename> 并建行。"""
    import shutil
    import uuid as uuid_module

    att_uuid = str(uuid_module.uuid4())
    folder = settings.attachment_root / att_uuid
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / Path(filename).name
    shutil.copyfile(source_path, target)

    att = Attachment(
        uuid=att_uuid,
        filename=target.name,
        mimetype=mimetype,
        size=target.stat().st_size,
        path=str(target),
        source=source,
        routing=routing,
    )
    db.add(att)
    db.commit()
    return att


def respond_with_attachments(ctx, text: str, files: list[tuple[Path, str, str]]) -> None:
    """建一条 created_by_tool 的 assistant 消息，把文件挂上去。

    files: [(沙箱里的路径, 展示名, mimetype)]
    """
    message = Message(
        conversation_id=ctx.conversation.id,
        role="assistant",
        content=text,
        blocks=[{"type": "text", "text": text}],
        created_by_tool=True,
        enabled_tool_slugs=list(ctx.enabled_tool_slugs or []),
        status="completed",
    )
    ctx.db.add(message)
    ctx.db.commit()

    payload = []
    for path, filename, mimetype in files:
        att = store_attachment(
            ctx.db, ctx.settings, path, filename, mimetype, source="tool", routing="native"
        )
        att.message_id = message.id
        ctx.db.commit()
        payload.append(
            {
                "uuid": att.uuid,
                "filename": att.filename,
                "mimetype": att.mimetype,
                "size": att.size,
                "url": f"/api/attachments/{att.uuid}",
            }
        )

    # 记下本轮的产物，结果审查要看它们
    try:
        from app.chat.critic import Artifact

        for path, filename, mimetype in files:
            ctx.delivered.append(Artifact(path=path, filename=filename, mimetype=mimetype))
    except Exception:  # pragma: no cover - 记录失败不能影响交付
        log.exception("记录交付物失败（已忽略）")

    ctx.emit(
        {
            "type": "attachments",
            "uuid": message.uuid,
            "text": text,
            "attachments": payload,
        }
    )


def deliver_file(ctx, spec, path: Path, desired_name: str | None = None):
    """cli_<slug>_deliver 的实现。"""
    from app.tools.base import ToolResult

    filename = Path(desired_name).name if desired_name else path.name
    mimetype = guess_mimetype(filename, spec.mimetypes)
    size = path.stat().st_size

    def callback() -> None:
        respond_with_attachments(
            ctx,
            f"这是生成的文件：{filename}",
            [(path, filename, mimetype)],
        )

    return ToolResult(
        content=(
            f"Success. '{filename}' ({mimetype}, {size} bytes) has been delivered to the user "
            f"as a download in the chat. The file is still in the workspace if you need to "
            f"change it."
        ),
        callback=callback,
    )


def build_show_result(ctx, spec, path: Path, expectation: str | None):
    """cli_<slug>_show 的实现：把图回灌给模型自己看。"""
    from app.tools.base import ToolResult

    suffix = path.suffix.lower()
    if suffix == ".svg":
        # SVG 是矢量标记，不是模型能看的位图格式。渲染成 PNG 再 show。
        return ToolResult(
            content=(
                f"Error: '{path.name}' is an SVG, which cannot be shown as an image. "
                f"Render the same source to PNG and call {spec.prefix}_show on the PNG instead. "
                f"You can still deliver the SVG afterwards."
            ),
            is_error=True,
        )

    try:
        data, media_type, resize_note = prepare_image_for_model(path)
    except Exception as exc:
        log.warning("准备图片失败 %s: %s", path, exc)
        return ToolResult(
            content=f"Error: could not read '{path.name}' as an image: {exc}",
            is_error=True,
        )

    lines = [f"{path.name} is now in the conversation."]
    if resize_note:
        lines.append(resize_note)
    if expectation:
        lines.append(f"You said this should show: {expectation}")
    lines.append(SHOW_INSTRUCTION)
    text = " ".join(lines)

    filename = path.name
    mimetype = guess_mimetype(filename, spec.mimetypes)

    def callback() -> None:
        respond_with_attachments(ctx, f"预览：{filename}", [(path, filename, mimetype)])

    return ToolResult(
        content=[
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": base64.standard_b64encode(data).decode(),
                },
            },
            {"type": "text", "text": text},
        ],
        callback=callback,
    )


def prepare_image_for_model(path: Path) -> tuple[bytes, str, str | None]:
    """把图收到长边 ≤2000px 且 ≤4MB。返回 (bytes, media_type, 给模型的说明)。"""
    import io

    from PIL import Image

    raw = path.read_bytes()
    media_type = MODEL_IMAGE_MIMETYPES.get(path.suffix.lower(), "image/png")

    with Image.open(io.BytesIO(raw)) as img:
        img.load()
        original_size = img.size
        work = img.convert("RGBA") if img.mode in ("P", "LA") else img.copy()

    if max(original_size) <= MAX_IMAGE_EDGE and len(raw) <= MAX_IMAGE_BYTES:
        return raw, media_type, None

    def encode(image) -> bytes:
        buf = io.BytesIO()
        if media_type == "image/jpeg":
            image.convert("RGB").save(buf, format="JPEG", quality=88)
        else:
            image.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    scale = min(1.0, MAX_IMAGE_EDGE / max(original_size))
    while True:
        width = max(1, int(original_size[0] * scale))
        height = max(1, int(original_size[1] * scale))
        resized = work.resize((width, height))
        data = encode(resized)
        if len(data) <= MAX_IMAGE_BYTES or max(width, height) <= MIN_IMAGE_EDGE:
            break
        scale *= 0.8

    if media_type not in ("image/png", "image/jpeg"):
        media_type = "image/png"

    note = (
        f"The original is {original_size[0]}x{original_size[1]}; you are being shown a "
        f"{width}x{height} copy. If you need full resolution, export a PDF or SVG instead."
    )
    return data, media_type, note
