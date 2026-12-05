#!/usr/bin/env python3
"""take / preview / image 这条管道，slides 和 libreoffice 两个工具共用。

`take` 是**唯一的跨工具通道**：把别的工具沙箱里的图取过来，
而且只能取**同一个会话**的文件。沙箱布局是 <WORKSPACE_ROOT>/<tool>/<conversation>/，
所以「同一会话」= 目录名相同。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

WORKSPACE_ROOT = Path(os.environ.get("AGENTOS_WORKSPACE_ROOT", "/workspaces"))
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg", ".pdf"}
SOFFICE_TIMEOUT = 170


class ToolError(RuntimeError):
    """带「怎么改」的失败。"""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def die(error: ToolError) -> None:
    print(f"Error: {error}", file=sys.stderr)
    if error.hint:
        print(error.hint, file=sys.stderr)
    sys.exit(1)


def check_relative(*paths: str) -> None:
    for path in paths:
        if not path:
            continue
        if path.startswith(("/", "~")) or ".." in Path(path).parts:
            raise ToolError(
                f"'{path}' is not a bare relative file name.",
                "Everything happens in the current workspace directory.",
            )


def conversation_id() -> str:
    return Path.cwd().resolve().name


def own_slug() -> str:
    return Path.cwd().resolve().parent.name


def take(pairs: list[str]) -> list[dict]:
    """take drawio arch.png mermaid flow.png —— 成对的 (工具 slug, 文件名)。"""
    if not pairs or len(pairs) % 2 != 0:
        raise ToolError(
            "take expects pairs of TOOL FILE.",
            "Example: take drawio arch.png mermaid flow.png",
        )

    conversation = conversation_id()
    results: list[dict] = []
    for index in range(0, len(pairs), 2):
        slug, name = pairs[index], pairs[index + 1]
        if not re.fullmatch(r"[a-z0-9_]{1,32}", slug):
            raise ToolError(f"'{slug}' is not a tool name.",
                            "The first item of each pair is a tool slug, e.g. drawio.")
        check_relative(name)

        source_dir = (WORKSPACE_ROOT / slug / conversation).resolve()
        # 只能取同一会话：目录是按 (工具, 会话) 双重隔离的
        if not str(source_dir).startswith(str(WORKSPACE_ROOT.resolve())):
            raise ToolError(f"refusing to read outside the workspace root ({source_dir}).")
        if not source_dir.is_dir():
            raise ToolError(
                f"the {slug} tool has no workspace in this conversation.",
                f"Ask {slug} to produce the file first (it has to be the same conversation).",
            )
        source = (source_dir / name).resolve()
        if not str(source).startswith(str(source_dir)):
            raise ToolError(f"'{name}' resolves outside the {slug} workspace.")
        if not source.is_file():
            existing = sorted(p.name for p in source_dir.iterdir() if p.is_file())[:20]
            raise ToolError(
                f"'{name}' is not in the {slug} workspace.",
                f"Files there: {', '.join(existing) or '(none)'}",
            )
        if source.suffix.lower() not in IMAGE_SUFFIXES:
            raise ToolError(
                f"take only moves images and PDFs, not '{source.suffix}'.",
                f"Allowed: {', '.join(sorted(IMAGE_SUFFIXES))}",
            )

        target = Path(source.name)
        shutil.copyfile(source, target)
        results.append({"from": f"{slug}/{name}", "file": target.name,
                        "bytes": target.stat().st_size})
    return results


def soffice_convert(path: Path, target_ext: str, outdir: Path) -> Path:
    """用 LibreOffice 转格式。每次用独立的 profile 目录，避免并发时抢同一份配置。"""
    binary = shutil.which("soffice")
    if binary is None:
        raise ToolError("LibreOffice ('soffice') is not installed in this environment.",
                        "Ask an administrator to install it.")
    profile = Path(tempfile.mkdtemp(prefix=".soffice-", dir="."))
    try:
        proc = subprocess.run(
            [
                binary,
                f"-env:UserInstallation=file://{profile.resolve()}",
                "--headless", "--norestore", "--nolockcheck",
                "--convert-to", target_ext,
                "--outdir", str(outdir),
                str(path),
            ],
            capture_output=True, text=True, timeout=SOFFICE_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
        produced = outdir / (path.stem + "." + target_ext.split(":")[0])
        if not produced.is_file():
            detail = "\n".join(
                line for line in (proc.stdout + proc.stderr).splitlines()
                if line.strip() and "javaldx" not in line
            )
            raise ToolError(
                f"LibreOffice could not convert '{path.name}' to {target_ext}.",
                detail[:600] or "no output from LibreOffice",
            )
        return produced
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def render_page_png(document: Path, out: Path, *, page: int = 1, dpi: int = 110) -> dict:
    """任意 LibreOffice 能读的文档 -> 某一页的 PNG（经 PDF 中转）。"""
    check_relative(str(document), str(out))
    if not document.is_file():
        raise ToolError(f"'{document.name}' does not exist in the workspace.")
    if out.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        raise ToolError("the preview output has to be a .png or .jpg file.")
    if page < 1:
        raise ToolError("--slide / --page starts at 1.")

    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm is None:
        raise ToolError("'pdftoppm' (poppler-utils) is not installed in this environment.")

    with tempfile.TemporaryDirectory(dir=".") as tmp:
        tmpdir = Path(tmp)
        pdf = document if document.suffix.lower() == ".pdf" else soffice_convert(
            document, "pdf", tmpdir
        )
        prefix = tmpdir / "page"
        proc = subprocess.run(
            [pdftoppm, "-png", "-r", str(dpi), "-f", str(page), "-l", str(page),
             str(pdf), str(prefix)],
            capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
        )
        rendered = sorted(tmpdir.glob("page*.png"))
        if not rendered:
            total = page_count(pdf)
            raise ToolError(
                f"could not render page {page} of '{document.name}'"
                + (f" (it has {total} page(s))." if total else "."),
                (proc.stderr or "").strip()[:400],
            )
        shutil.copyfile(rendered[0], out)
        return {"file": out.name, "page": page, "bytes": out.stat().st_size,
                "pages_total": page_count(pdf)}


def page_count(pdf: Path) -> int | None:
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo is None:
        return None
    proc = subprocess.run([pdfinfo, str(pdf)], capture_output=True, text=True, timeout=60)
    match = re.search(r"^Pages:\s+(\d+)", proc.stdout, re.M)
    return int(match.group(1)) if match else None
