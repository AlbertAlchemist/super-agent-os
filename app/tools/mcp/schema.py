"""把 MCP 的 schema 收窄到通用子集（规格 06-mcp-client.md §schema.py）。

MCP server 发的是完整 draft-07（$schema / $ref / anyOf / additionalProperties /
厂商 x- 键）。直接透传给模型 API 会出事：**一个 schema 被拒，整轮所有工具一起失败**。
（实测 deepwiki 的 repoName 就是 anyOf，outputSchema 里还有 x-fastmcp-wrap-result。）
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

KEEP_KEYS = {"type", "description", "properties", "items", "required", "enum", "default"}
MAX_DEPTH = 8
MAX_FUNCTION_NAME = 64
VALID_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}


def narrow_schema(schema: Any, depth: int = 0) -> dict[str, Any]:
    """白名单式收窄。拿不准的一律降级成 string，保住 description。"""
    if not isinstance(schema, dict):
        return {"type": "string"}

    description = schema.get("description")

    if depth >= MAX_DEPTH:
        return _with_description({"type": "string"}, description)

    # $ref 降级成 string，保住 description
    if "$ref" in schema:
        return _with_description({"type": "string"}, description)

    # anyOf / oneOf / allOf：取第一个非 null 分支
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema and isinstance(schema[key], list):
            for branch in schema[key]:
                if isinstance(branch, dict) and branch.get("type") != "null":
                    narrowed = narrow_schema(branch, depth + 1)
                    return _with_description(narrowed, description or branch.get("description"))
            return _with_description({"type": "string"}, description)

    out: dict[str, Any] = {}
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        raw_type = next((t for t in raw_type if t != "null"), None)
    if isinstance(raw_type, str) and raw_type in VALID_TYPES:
        out["type"] = raw_type

    if description is not None:
        out["description"] = str(description)

    if "enum" in schema and isinstance(schema["enum"], list):
        out["enum"] = [e for e in schema["enum"] if isinstance(e, (str, int, float, bool))]
        if not out["enum"]:
            del out["enum"]
    if "default" in schema and isinstance(schema["default"], (str, int, float, bool)):
        out["default"] = schema["default"]

    if out.get("type") == "object" or "properties" in schema:
        out["type"] = "object"
        props = schema.get("properties")
        narrowed_props: dict[str, Any] = {}
        if isinstance(props, dict):
            for name, sub in props.items():
                if not isinstance(name, str):
                    continue
                narrowed_props[name] = narrow_schema(sub, depth + 1)
        out["properties"] = narrowed_props
        required = [
            r for r in (schema.get("required") or []) if isinstance(r, str) and r in narrowed_props
        ]
        if required:
            out["required"] = required

    if out.get("type") == "array" or "items" in schema:
        out["type"] = "array"
        out["items"] = narrow_schema(schema.get("items", {"type": "string"}), depth + 1)

    if "type" not in out:
        out["type"] = "object" if depth == 0 else "string"
        if out["type"] == "object":
            out.setdefault("properties", {})

    return out


def _with_description(schema: dict[str, Any], description: Any) -> dict[str, Any]:
    if description and "description" not in schema:
        schema["description"] = str(description)
    return schema


def narrow_input_schema(schema: Any) -> dict[str, Any]:
    """顶层必须是 object，模型 API 只接受这个形状。"""
    narrowed = narrow_schema(schema)
    if narrowed.get("type") != "object":
        narrowed = {"type": "object", "properties": {}}
    narrowed.setdefault("properties", {})
    return narrowed


_SAFE = re.compile(r"[^a-z0-9_]+")


def function_name(server_slug: str, tool_name: str) -> str:
    """mcp_<server_slug>_<tool_name>。

    **必须命名空间化**：MCP 工具名只在单台 server 内唯一，
    两台 server 都叫 search 会互相覆盖。
    超过 64 字符时截断 + 6 位 hash 保持可区分。
    """
    slug = _SAFE.sub("_", server_slug.strip().lower()).strip("_") or "mcp"
    tool = _SAFE.sub("_", tool_name.strip().lower()).strip("_") or "tool"
    name = f"mcp_{slug}_{tool}"
    if len(name) <= MAX_FUNCTION_NAME:
        return name
    digest = hashlib.sha256(f"{server_slug}/{tool_name}".encode()).hexdigest()[:6]
    keep = MAX_FUNCTION_NAME - len(digest) - 1
    return f"{name[:keep]}_{digest}"
