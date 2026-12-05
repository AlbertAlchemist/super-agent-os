#!/usr/bin/env python3
"""附件进出的验证（规格 11-acceptance.md A4）。

上传走真实的 HTTP 接口，路由与 _import 走真实的代码路径。
「模型会不会自己想到先 _import」是说明书的事，用 drive_chat.py 验。

    python scripts/attachment_test.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.chat.attachments import route_inbound  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Attachment, Conversation, Message, Tool  # noqa: E402
from app.tools.registry import build_toolset  # noqa: E402

BASE_URL = os.environ.get("AGENTOS_INTERNAL_URL", "http://localhost:8080")
GREEN, RED, DIM, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[0m"
PASSED = FAILED = 0


@dataclass
class FakeCtx:
    conversation: Any
    db: Any
    settings: Any
    user: str = "local"
    message: Any = None
    enabled_tool_slugs: list = field(default_factory=list)
    language: str = "zh"
    pending_events: list = field(default_factory=list)

    def emit(self, event: dict) -> None:
        self.pending_events.append(event)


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


def upload(path: Path, mimetype: str | None = None):
    with path.open("rb") as fh:
        files = {"file": (path.name, fh, mimetype)} if mimetype else {"file": (path.name, fh)}
        return requests.post(f"{BASE_URL}/api/attachments", files=files, timeout=300)


def toolset_functions(db, slug):
    tool = db.scalar(select(Tool).where(Tool.slug == slug))
    if tool is None:
        return None
    return {f.name.rsplit("_", 1)[-1]: f for f in build_toolset(tool).functions}


def main() -> int:
    settings = get_settings()
    db = SessionLocal()
    tmp = Path(tempfile.mkdtemp())

    print("\n上传")
    mp4 = tmp / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
         "-i", "testsrc=duration=3:size=640x480:rate=25", "-c:v", "libx264",
         "-pix_fmt", "yuv420p", "-y", str(mp4)],
        check=True, capture_output=True,
    )
    resp = upload(mp4)
    check("上传 mp4 成功", resp.status_code == 200, resp.text[:200])
    mp4_att = resp.json() if resp.status_code == 200 else {}
    if mp4_att:
        check(f"mimetype 猜对了（{mp4_att['mimetype']}）", mp4_att["mimetype"] == "video/mp4")

    big = tmp / "big.bin"
    with big.open("wb") as fh:
        fh.truncate(settings.max_upload_bytes + 1024 * 1024)
    resp = upload(big)
    check("超过 50MB 的文件被拒且提示清楚",
          resp.status_code == 413 and "MB" in resp.text, f"{resp.status_code} {resp.text[:200]}")
    big.unlink()

    print("\n入站路由（按这条消息勾了哪些工具决定去向）")
    conv = Conversation(model=settings.model)
    db.add(conv)
    db.commit()

    def make_message(enabled: list[str]) -> Message:
        msg = Message(
            conversation_id=conv.id, role="user", content="看看这个",
            blocks=[{"type": "text", "text": "看看这个"}],
            enabled_tool_slugs=enabled, status="completed",
        )
        db.add(msg)
        db.commit()
        return msg

    # 勾了认领 video/* 的 ffprobe → tool_only，不进 prompt
    msg = make_message(["ffprobe"])
    route_inbound(db, msg, [mp4_att["uuid"]], settings)
    att = db.scalar(select(Attachment).where(Attachment.uuid == mp4_att["uuid"]))
    check("勾了 ffprobe 时 mp4 走 tool_only", att.routing == "tool_only", str(att.routing))
    blocks = json.dumps(msg.blocks, ensure_ascii=False)
    check("tool_only 的文件内容没有塞进 prompt",
          "_import" in blocks and "base64" not in blocks, blocks[:200])
    check("prompt 里带了 uuid，模型才调得动 _import", mp4_att["uuid"] in blocks)

    # 勾了认领 application/json 的 mermaid → .json 也走 tool_only
    jf = tmp / "workflow.json"
    jf.write_text(json.dumps({"nodes": [], "connections": {}}), encoding="utf-8")
    jresp = upload(jf, "application/json")
    jatt = jresp.json()
    msg = make_message(["mermaid"])
    route_inbound(db, msg, [jatt["uuid"]], settings)
    att = db.scalar(select(Attachment).where(Attachment.uuid == jatt["uuid"]))
    check("勾了认领 .json 的 CLI 工具时，.json 走沙箱通道而不是进 prompt",
          att.routing == "tool_only", str(att.routing))
    check("json 的内容确实没进 prompt", "connections" not in json.dumps(msg.blocks))

    # 不勾任何工具 → 同一个 .json 变成 embedded_text
    jresp2 = upload(jf, "application/json")
    jatt2 = jresp2.json()
    msg = make_message([])
    route_inbound(db, msg, [jatt2["uuid"]], settings)
    att = db.scalar(select(Attachment).where(Attachment.uuid == jatt2["uuid"]))
    check("不勾工具时同一个 .json 变成 embedded_text", att.routing == "embedded_text", str(att.routing))
    check("embedded_text 的内容进了 prompt", "connections" in json.dumps(msg.blocks))

    # 图片 → native
    fns = toolset_functions(db, "mermaid")
    png = tmp / "pic.png"
    from PIL import Image

    Image.new("RGB", (64, 48), "red").save(png)
    presp = upload(png)
    patt = presp.json()
    msg = make_message([])
    route_inbound(db, msg, [patt["uuid"]], settings)
    att = db.scalar(select(Attachment).where(Attachment.uuid == patt["uuid"]))
    check("图片走 native（直接作为 image block 给模型）", att.routing == "native", str(att.routing))
    check("native 的图片确实变成了 image block",
          any(b.get("type") == "image" for b in msg.blocks), str(msg.blocks)[:150])

    print("\n_import → run")
    ff = toolset_functions(db, "ffprobe")
    if ff is None:
        check("ffprobe 已上架", False, "先 register_tool.py --file app/tools/cli/specs/ffprobe.json")
    else:
        ctx = FakeCtx(conversation=conv, db=db, settings=settings, enabled_tool_slugs=["ffprobe"])
        r = ff["import"].execute(ctx, uuid=mp4_att["uuid"])
        check("_import 把附件拷进沙箱", not r.is_error, str(r.content)[:200])
        r = ff["run"].execute(ctx, args=["-show_format", "-show_streams", "clip.mp4"])
        text = r.content if isinstance(r.content, str) else str(r.content)
        check("_run 读出了时长/编码/分辨率",
              not r.is_error and '"duration"' in text and "h264" in text and '"width": 640' in text,
              text[:300])
        r = ff["import"].execute(ctx, uuid="00000000-0000-0000-0000-000000000000")
        check("_import 不存在的 uuid 给出可读提示", r.is_error and "no attachment" in str(r.content))
        r = ff["import"].execute(ctx, uuid=patt["uuid"])
        check("_import 拒绝这个工具不认领的类型（png 给 ffprobe）",
              r.is_error and "does not accept" in str(r.content), str(r.content)[:200])

    print("\n出站下载")
    tool_att = db.scalars(
        select(Attachment).where(Attachment.source == "tool").order_by(Attachment.id.desc())
    ).first()
    if tool_att is None:
        check("有工具产出的附件可下载", False, "先跑 pipeline_test.py")
    else:
        resp = requests.get(f"{BASE_URL}/api/attachments/{tool_att.uuid}", timeout=60)
        check(f"下载 {tool_att.filename} 返回 200", resp.status_code == 200)
        check(f"下载的 Content-Type 是 {tool_att.mimetype}",
              resp.headers.get("content-type", "").startswith(tool_att.mimetype),
              resp.headers.get("content-type", ""))
        check("下载内容非空", len(resp.content) > 0)
    resp = requests.get(f"{BASE_URL}/api/attachments/does-not-exist", timeout=30)
    check("下载不存在的附件返回 404（不是 500）", resp.status_code == 404)

    print("\n前端 accept 列表按勾选动态算")
    tools = requests.get(f"{BASE_URL}/api/tools", timeout=30).json()
    by_slug = {t["slug"]: t for t in tools}
    check("/api/tools 带出了 importable_mimetypes（前端据此算 accept）",
          bool(by_slug.get("ffprobe", {}).get("importable_mimetypes")),
          json.dumps(by_slug.get("ffprobe", {}))[:200])
    # 前端的 accept 列表是按**当前勾选的工具**算的（app.js: updateAcceptList）。
    # 所以要分两种情况验，而不是看「注册过的所有工具」。
    def accept_for(enabled: set[str]) -> set[str]:
        mimes = {"image/*", "text/*", "application/json", "application/pdf"}
        for tool in tools:
            if tool["slug"] in enabled:
                mimes.update(tool["importable_mimetypes"])
        return mimes

    check("不勾任何 CLI 工具时，model/3mf 不在可选类型里",
          not any(m.startswith("model/") for m in accept_for(set())),
          str(sorted(accept_for(set()))))
    if "model3d" in by_slug:
        check("勾了 model3d 之后 model/* 才出现在可选类型里",
              any(m.startswith("model/") for m in accept_for({"model3d"})),
              str(sorted(accept_for({"model3d"}))))

    db.close()
    print(f"\n{PASSED} ok, {FAILED} failures")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
