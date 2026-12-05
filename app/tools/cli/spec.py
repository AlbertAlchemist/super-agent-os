"""CliToolSpec 的解析与校验（规格 04-cli-adapter.md）。

**解析时遇到未知 key 必须报错**——`allowed_subcommand` 这种拼写错误
否则会静默关掉白名单，是最危险的一类 spec bug。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SLUG_RE = re.compile(r"^[a-z0-9_]{1,32}$")

TIMEOUT_DEFAULT, TIMEOUT_MAX = 120, 600
CALLS_DEFAULT, CALLS_MAX = 20, 60
OUTPUT_DEFAULT, OUTPUT_MAX = 8000, 40000

WRITE_MAX_CHARS = 100_000
IMPORT_MAX_BYTES = 50 * 1024 * 1024


class SpecError(ValueError):
    """坏 spec。信息要具体到字段名——管理画面会把这段原文显示给人看。"""


_STR_FIELDS = {"slug", "name", "binary", "usage"}
_LIST_FIELDS = {
    "base_args",
    "allowed_subcommands",
    "writable_extensions",
    "importable_mimetypes",
    "visual_extensions",
    "deliverable_extensions",
    "blocked_deliverable_extensions",
    "env_passthrough",
    "version_args",
}
_DICT_FIELDS = {"env", "mimetypes"}
_INT_FIELDS = {"timeout_seconds", "max_consecutive_calls", "max_output_chars"}
_ALL_FIELDS = _STR_FIELDS | _LIST_FIELDS | _DICT_FIELDS | _INT_FIELDS


@dataclass(frozen=True)
class CliToolSpec:
    slug: str
    name: str
    binary: str
    base_args: list[str] = field(default_factory=list)
    allowed_subcommands: list[str] = field(default_factory=list)
    usage: str = ""
    timeout_seconds: int = TIMEOUT_DEFAULT
    max_consecutive_calls: int = CALLS_DEFAULT
    max_output_chars: int = OUTPUT_DEFAULT
    writable_extensions: list[str] = field(default_factory=list)
    importable_mimetypes: list[str] = field(default_factory=list)
    visual_extensions: list[str] = field(default_factory=list)
    deliverable_extensions: list[str] = field(default_factory=list)
    blocked_deliverable_extensions: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    env_passthrough: list[str] = field(default_factory=list)
    mimetypes: dict[str, str] = field(default_factory=dict)
    version_args: list[str] = field(default_factory=lambda: ["--version"])

    # ------------------------------------------------------------ 生成条件
    @property
    def prefix(self) -> str:
        return f"cli_{self.slug}"

    @property
    def has_write(self) -> bool:
        return bool(self.writable_extensions)

    @property
    def has_import(self) -> bool:
        return bool(self.importable_mimetypes)

    @property
    def has_show(self) -> bool:
        return bool(self.visual_extensions)

    # ------------------------------------------------------------------ env
    def resolved_env(self, workspace: Path) -> dict[str, str]:
        """把 $WORKSPACE 替换成沙箱路径。"""
        return {k: v.replace("$WORKSPACE", str(workspace)) for k, v in self.env.items()}

    def accepts_mimetype(self, mimetype: str) -> bool:
        """支持 `audio/*` 前缀与 `*`。"""
        mimetype = (mimetype or "").lower()
        for pattern in self.importable_mimetypes:
            pattern = pattern.lower()
            if pattern == "*":
                return True
            if pattern.endswith("/*") and mimetype.startswith(pattern[:-1]):
                return True
            if pattern == mimetype:
                return True
        return False

    def can_deliver(self, filename: str) -> tuple[bool, str]:
        """空的 deliverable_extensions = 除黑名单外都行。"""
        ext = Path(filename).suffix.lower()
        if ext in {e.lower() for e in self.blocked_deliverable_extensions}:
            return False, (
                f"Error: '{filename}' cannot be delivered: {ext} files are an intermediate "
                f"artifact for this tool, not a deliverable. Deliver the rendered output instead."
            )
        allowed = {e.lower() for e in self.deliverable_extensions}
        if allowed and ext not in allowed:
            return False, (
                f"Error: '{filename}' cannot be delivered: this tool only delivers "
                f"{', '.join(sorted(allowed))}."
            )
        return True, ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"slug": self.slug, "name": self.name, "binary": self.binary}
        defaults = CliToolSpec(slug=self.slug, name=self.name, binary=self.binary)
        for key in sorted(_ALL_FIELDS - {"slug", "name", "binary"}):
            value = getattr(self, key)
            if value != getattr(defaults, key):
                out[key] = value
        return out


def _require_type(data: dict, key: str, kind: type, label: str) -> None:
    if key in data and not isinstance(data[key], kind):
        raise SpecError(f"字段 '{key}' 必须是{label}，实际是 {type(data[key]).__name__}。")


def parse_spec(data: Any) -> CliToolSpec:
    if not isinstance(data, dict):
        raise SpecError("spec 必须是一个 JSON 对象。")

    unknown = sorted(set(data) - _ALL_FIELDS)
    if unknown:
        raise SpecError(
            f"spec 里有未知字段: {', '.join(unknown)}。"
            f"（拼错的字段会静默关掉白名单之类的保护，所以这里直接报错。）"
            f" 可用字段: {', '.join(sorted(_ALL_FIELDS))}"
        )

    for key in ("slug", "name", "binary"):
        if not data.get(key):
            raise SpecError(f"缺少必填字段 '{key}'。")

    for key in _STR_FIELDS:
        _require_type(data, key, str, "字符串")
    for key in _LIST_FIELDS:
        _require_type(data, key, list, "字符串数组")
        for item in data.get(key, []):
            if not isinstance(item, str):
                raise SpecError(f"字段 '{key}' 的元素必须都是字符串，出现了 {type(item).__name__}。")
    for key in _DICT_FIELDS:
        _require_type(data, key, dict, "字符串到字符串的对象")
        for k, v in (data.get(key) or {}).items():
            if not isinstance(v, str):
                raise SpecError(f"字段 '{key}' 里 '{k}' 的值必须是字符串。")
    for key in _INT_FIELDS:
        if key in data and (isinstance(data[key], bool) or not isinstance(data[key], int)):
            raise SpecError(f"字段 '{key}' 必须是整数。")

    slug = str(data["slug"]).strip().lower().replace("-", "_")
    if not SLUG_RE.match(slug):
        raise SpecError(
            f"slug '{data['slug']}' 不合法：归一化后是 '{slug}'，"
            f"必须匹配 {SLUG_RE.pattern}（只能小写字母、数字、下划线，最长 32）。"
        )

    timeout = _clamp(data.get("timeout_seconds", TIMEOUT_DEFAULT), 1, TIMEOUT_MAX, "timeout_seconds")
    calls = _clamp(data.get("max_consecutive_calls", CALLS_DEFAULT), 1, CALLS_MAX, "max_consecutive_calls")
    output = _clamp(data.get("max_output_chars", OUTPUT_DEFAULT), 1, OUTPUT_MAX, "max_output_chars")

    for key in (
        "writable_extensions",
        "visual_extensions",
        "deliverable_extensions",
        "blocked_deliverable_extensions",
    ):
        for ext in data.get(key, []):
            if not ext.startswith("."):
                raise SpecError(f"字段 '{key}' 里的 '{ext}' 必须以点开头，例如 '.png'。")

    for ext in (data.get("mimetypes") or {}):
        if not ext.startswith("."):
            raise SpecError(f"mimetypes 的键 '{ext}' 必须是扩展名，以点开头。")

    return CliToolSpec(
        slug=slug,
        name=data["name"].strip(),
        binary=data["binary"].strip(),
        base_args=list(data.get("base_args", [])),
        allowed_subcommands=list(data.get("allowed_subcommands", [])),
        usage=data.get("usage", ""),
        timeout_seconds=timeout,
        max_consecutive_calls=calls,
        max_output_chars=output,
        writable_extensions=[e.lower() for e in data.get("writable_extensions", [])],
        importable_mimetypes=list(data.get("importable_mimetypes", [])),
        visual_extensions=[e.lower() for e in data.get("visual_extensions", [])],
        deliverable_extensions=[e.lower() for e in data.get("deliverable_extensions", [])],
        blocked_deliverable_extensions=[
            e.lower() for e in data.get("blocked_deliverable_extensions", [])
        ],
        env=dict(data.get("env", {})),
        env_passthrough=list(data.get("env_passthrough", [])),
        mimetypes={k.lower(): v for k, v in (data.get("mimetypes") or {}).items()},
        version_args=list(data.get("version_args", ["--version"])),
    )


def _clamp(value: int, low: int, high: int, key: str) -> int:
    if value < low or value > high:
        raise SpecError(f"字段 '{key}' 必须在 {low}–{high} 之间，实际是 {value}。")
    return value
