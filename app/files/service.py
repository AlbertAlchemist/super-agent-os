"""文件管理与全局搜索。

三个根，权限不同：
  library      /data/library/       管理员上传的共享文件——可读、可写、可删
  attachments  /data/attachments/   聊天里上传的和工具产出的——可读、可删，不可写入新文件
  workspaces   /workspaces/         每个 (工具, 会话) 的沙箱——只读

搜索是 Everything 式的：对**整条路径**做子串匹配，空格分隔的多个词是 AND，
支持 * ? 通配和 ext: 过滤。索引就是一次目录遍历的结果，带 TTL 缓存 +
写操作后立即失效——所以管理员刚传上去的文件，agent 下一次调用就能搜到。
"""
from __future__ import annotations

import fnmatch
import logging
import mimetypes
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings

log = logging.getLogger("agentos.files")

INDEX_TTL = 5.0          # 秒。写操作会立即失效，所以这个值只影响「外部改动」的可见延迟
MAX_INDEX_ENTRIES = 200_000
MAX_TEXT_BYTES = 400_000
SKIP_DIR_NAMES = {".git", "__pycache__", "node_modules", ".n8n", ".config", ".cache",
                  ".local", ".runtime", ".soffice", ".venv"}

TEXTUAL_SUFFIXES = {
    ".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".xml", ".html", ".htm", ".css",
    ".js", ".py", ".sh", ".scad", ".mmd", ".mermaid", ".geojson", ".wkt", ".qml",
    ".drawio", ".svg", ".log", ".ini", ".conf", ".toml",
}


class FileError(ValueError):
    """路径不合法或操作不允许。调用方要渲染成可读文本。"""


@dataclass(frozen=True)
class Root:
    name: str
    path: Path
    writable: bool
    deletable: bool
    label: str
    note: str


@dataclass
class Entry:
    root: str
    rel: str            # 相对 root 的 posix 路径
    name: str
    is_dir: bool
    size: int
    mtime: float
    mimetype: str

    @property
    def key(self) -> str:
        return f"{self.root}:{self.rel}"

    @property
    def modified_iso(self) -> str:
        return datetime.fromtimestamp(self.mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")

    @property
    def parent(self) -> str:
        parent = str(Path(self.rel).parent)
        return "" if parent == "." else parent

    def as_dict(self) -> dict:
        return {
            "root": self.root,
            "path": self.rel,
            "name": self.name,
            "is_dir": self.is_dir,
            "size": self.size,
            "modified": self.modified_iso,
            "mimetype": self.mimetype,
        }


def roots() -> dict[str, Root]:
    settings = get_settings()
    library = Path(os.environ.get("AGENTOS_LIBRARY_ROOT", "/data/library"))
    return {
        "library": Root(
            "library", library, True, True, "共享库",
            "管理员上传的文件。agent 可以搜索、读取、取用。",
        ),
        "attachments": Root(
            "attachments", settings.attachment_root, False, True, "附件",
            "聊天里上传的和工具产出的文件。",
        ),
        "workspaces": Root(
            "workspaces", settings.workspace_root, False, False, "工具沙箱",
            "每个 (工具, 会话) 的私有目录，只读。",
        ),
    }


def get_root(name: str) -> Root:
    found = roots().get(name)
    if found is None:
        raise FileError(f"没有名为 '{name}' 的存储区。可用：{', '.join(roots())}")
    found.path.mkdir(parents=True, exist_ok=True)
    return found


def resolve(root_name: str, rel: str) -> tuple[Root, Path]:
    """把 (root, 相对路径) 解析成真实路径，并保证它落在 root 里面。

    resolve() 会跟随符号链接，所以沙箱里种下的软链也逃不出去。
    """
    root = get_root(root_name)
    rel = (rel or "").strip()
    if rel.startswith("/"):
        raise FileError(
            f"'{rel}' 是绝对路径。这里的路径都是相对某个存储区的，"
            f"例如 'reports/2026.csv'。"
        )
    if rel.startswith("~"):
        raise FileError(f"'{rel}' 不是合法的相对路径。")
    if ".." in Path(rel).parts:
        raise FileError(f"'{rel}' 里有 '..'，不允许。")
    base = root.path.resolve()
    candidate = (base / rel).resolve() if rel else base
    if candidate != base and base not in candidate.parents:
        raise FileError(f"'{rel}' 解析后落在 {root.label} 外面，拒绝访问。")
    return root, candidate


def guess_mimetype(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


# ─────────────────────────────────────────────────────── 索引
_INDEX: list[Entry] = []
_INDEX_AT = 0.0
_LOCK = threading.Lock()


def invalidate_index() -> None:
    """写操作之后立刻调用——这就是「新增的文件 agent 马上能访问」的保证。"""
    global _INDEX_AT
    with _LOCK:
        _INDEX_AT = 0.0


def build_index() -> list[Entry]:
    entries: list[Entry] = []
    for root in roots().values():
        root.path.mkdir(parents=True, exist_ok=True)
        base = root.path.resolve()
        for current, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIR_NAMES and not d.startswith(".soffice-")
            ]
            current_path = Path(current)
            for name in dirnames:
                target = current_path / name
                try:
                    stat = target.stat()
                except OSError:
                    continue
                entries.append(Entry(root.name, target.relative_to(base).as_posix(), name,
                                     True, 0, stat.st_mtime, "inode/directory"))
            for name in filenames:
                target = current_path / name
                try:
                    stat = target.stat()
                except OSError:
                    continue
                entries.append(Entry(root.name, target.relative_to(base).as_posix(), name,
                                     False, stat.st_size, stat.st_mtime,
                                     guess_mimetype(target)))
                if len(entries) >= MAX_INDEX_ENTRIES:
                    log.warning("文件索引达到上限 %d，后面的不再索引", MAX_INDEX_ENTRIES)
                    return entries
    return entries


def index(force: bool = False) -> list[Entry]:
    global _INDEX, _INDEX_AT
    now = time.monotonic()
    with _LOCK:
        if force or now - _INDEX_AT > INDEX_TTL:
            started = time.monotonic()
            _INDEX = build_index()
            _INDEX_AT = time.monotonic()
            log.debug("文件索引重建：%d 条，用时 %.0f ms",
                      len(_INDEX), (_INDEX_AT - started) * 1000)
        return _INDEX


# ─────────────────────────────────────────────────── 搜索
_EXT_RE = re.compile(r"^ext:(\.?[A-Za-z0-9]+)$", re.I)
_ROOT_RE = re.compile(r"^(?:root|in):([a-z]+)$", re.I)


@dataclass
class Query:
    terms: list[str]
    globs: list[str]
    extensions: set[str]
    root: str | None
    files_only: bool


def parse_query(text: str) -> Query:
    terms: list[str] = []
    globs: list[str] = []
    extensions: set[str] = set()
    root: str | None = None
    files_only = False

    for token in (text or "").split():
        ext_match = _EXT_RE.match(token)
        if ext_match:
            extensions.add("." + ext_match.group(1).lstrip(".").lower())
            continue
        root_match = _ROOT_RE.match(token)
        if root_match:
            root = root_match.group(1).lower()
            continue
        if token.lower() in ("files:", "file:"):
            files_only = True
            continue
        if any(ch in token for ch in "*?["):
            globs.append(token.lower())
            continue
        terms.append(token.lower())
    return Query(terms, globs, extensions, root, files_only)


def search(text: str, *, limit: int = 200, root: str | None = None) -> list[Entry]:
    """Everything 式：对整条路径做大小写不敏感的子串匹配，多个词是 AND。"""
    query = parse_query(text)
    wanted_root = root or query.root
    results: list[Entry] = []

    for entry in index():
        if wanted_root and entry.root != wanted_root:
            continue
        if query.files_only and entry.is_dir:
            continue
        if query.extensions and Path(entry.name).suffix.lower() not in query.extensions:
            continue
        haystack = f"{entry.root}/{entry.rel}".lower()
        if any(term not in haystack for term in query.terms):
            continue
        if any(not fnmatch.fnmatch(entry.name.lower(), pattern)
               and not fnmatch.fnmatch(haystack, pattern) for pattern in query.globs):
            continue
        results.append(entry)

    # 文件排在目录前面，再按修改时间倒序——找刚加进来的东西最顺手
    results.sort(key=lambda e: (e.is_dir, -e.mtime))
    return results[:limit]


def listdir(root_name: str, rel: str = "") -> tuple[Root, Path, list[Entry]]:
    root, target = resolve(root_name, rel)
    if not target.exists():
        raise FileError(f"'{rel or '/'}' 在{root.label}里不存在。")
    if not target.is_dir():
        raise FileError(f"'{rel}' 是一个文件，不是目录。")
    base = root.path.resolve()
    entries: list[Entry] = []
    for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if child.name in SKIP_DIR_NAMES or child.name.startswith(".soffice-"):
            continue
        try:
            stat = child.stat()
        except OSError:
            continue
        entries.append(Entry(
            root.name, child.relative_to(base).as_posix(), child.name, child.is_dir(),
            0 if child.is_dir() else stat.st_size, stat.st_mtime,
            "inode/directory" if child.is_dir() else guess_mimetype(child),
        ))
    return root, target, entries


# ─────────────────────────────────────────────────── 写操作
def save_upload(root_name: str, rel_dir: str, filename: str, stream) -> Entry:
    root, directory = resolve(root_name, rel_dir)
    if not root.writable:
        raise FileError(f"{root.label}是只读的，不能往里面上传文件。")
    directory.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename or "upload.bin").name
    if not safe_name or safe_name in (".", ".."):
        raise FileError("文件名不合法。")
    target = directory / safe_name
    settings = get_settings()

    written = 0
    with target.open("wb") as handle:
        while chunk := stream.read(1024 * 1024):
            written += len(chunk)
            if written > settings.max_upload_bytes:
                handle.close()
                target.unlink(missing_ok=True)
                raise FileError(
                    f"'{safe_name}' 超过单文件 "
                    f"{settings.max_upload_bytes // (1024 * 1024)} MB 的上限。"
                )
            handle.write(chunk)

    invalidate_index()
    stat = target.stat()
    base = root.path.resolve()
    return Entry(root.name, target.relative_to(base).as_posix(), target.name, False,
                 stat.st_size, stat.st_mtime, guess_mimetype(target))


def make_directory(root_name: str, rel_dir: str, name: str) -> Entry:
    root, parent = resolve(root_name, rel_dir)
    if not root.writable:
        raise FileError(f"{root.label}是只读的，不能在里面建目录。")
    safe = Path(name or "").name
    if not safe or safe in (".", ".."):
        raise FileError("目录名不合法。")
    target = parent / safe
    if target.exists():
        raise FileError(f"'{safe}' 已经存在了。")
    target.mkdir(parents=True)
    invalidate_index()
    base = root.path.resolve()
    return Entry(root.name, target.relative_to(base).as_posix(), safe, True, 0,
                 target.stat().st_mtime, "inode/directory")


def delete(root_name: str, rel: str) -> str:
    root, target = resolve(root_name, rel)
    if not root.deletable:
        raise FileError(f"{root.label}不允许删除。")
    if target == root.path.resolve():
        raise FileError("不能删掉存储区本身。")
    if not target.exists():
        raise FileError(f"'{rel}' 不存在。")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    invalidate_index()
    return rel


def rename(root_name: str, rel: str, new_name: str) -> Entry:
    root, target = resolve(root_name, rel)
    if not root.writable:
        raise FileError(f"{root.label}是只读的，不能改名。")
    safe = Path(new_name or "").name
    if not safe or safe in (".", ".."):
        raise FileError("新名字不合法。")
    destination = target.parent / safe
    if destination.exists():
        raise FileError(f"'{safe}' 已经存在了。")
    target.rename(destination)
    invalidate_index()
    base = root.path.resolve()
    stat = destination.stat()
    return Entry(root.name, destination.relative_to(base).as_posix(), safe,
                 destination.is_dir(), 0 if destination.is_dir() else stat.st_size,
                 stat.st_mtime, guess_mimetype(destination))


def read_text(root_name: str, rel: str, max_chars: int = 20000) -> tuple[str, bool]:
    _, target = resolve(root_name, rel)
    if not target.is_file():
        raise FileError(f"'{rel}' 不是文件。")
    if target.stat().st_size > MAX_TEXT_BYTES:
        raise FileError(
            f"'{target.name}' 有 {target.stat().st_size} 字节，太大了，不能当文本读。"
        )
    raw = target.read_bytes()
    if b"\x00" in raw[:4096]:
        raise FileError(f"'{target.name}' 看起来是二进制文件，不能当文本读。")
    text = raw.decode("utf-8", errors="replace")
    truncated = len(text) > max_chars
    return (text[:max_chars], truncated)


def stage_into(root_name: str, rel: str, tool_slug: str, conversation_uuid: str,
               as_name: str | None = None) -> Path:
    """把一个文件拷进某个工具的本会话沙箱——agent 用它的入口。"""
    if not re.fullmatch(r"[a-z0-9_]{1,32}", tool_slug or ""):
        raise FileError(f"'{tool_slug}' 不是合法的工具 slug。")
    _, source = resolve(root_name, rel)
    if not source.is_file():
        raise FileError(f"'{rel}' 不是文件。")

    from app.tools.cli.workspace import workspace_for

    workspace = workspace_for(tool_slug, conversation_uuid)
    safe_name = Path(as_name or source.name).name
    if not safe_name or safe_name in (".", ".."):
        raise FileError("目标文件名不合法。")
    target = workspace / safe_name
    shutil.copyfile(source, target)
    invalidate_index()
    return target


def stats() -> dict:
    entries = index()
    per_root: dict[str, dict] = {}
    for root in roots().values():
        mine = [e for e in entries if e.root == root.name]
        per_root[root.name] = {
            "label": root.label,
            "files": sum(1 for e in mine if not e.is_dir),
            "directories": sum(1 for e in mine if e.is_dir),
            "bytes": sum(e.size for e in mine if not e.is_dir),
        }
    return {"total": len(entries), "roots": per_root}


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{size} B"
