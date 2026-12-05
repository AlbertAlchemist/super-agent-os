"""MCP 客户端：Streamable HTTP + SSE（规格 06-mcp-client.md）。

实测（两台真实 server）：
  mcp.deepwiki.com/mcp  协议 2025-06-18  无会话  text/event-stream  带 instructions
  gitmcp.io/docs        协议 2025-03-26  返回 mcp-session-id  text/event-stream

最关键的一条：它们用 SSE 帧返回**单个** JSON-RPC 响应，不是普通 JSON body。
按「POST 进去、response.json() 出来」写的客户端，一台都连不上。
另外 notifications/initialized 返回 202 空 body，两台协议版本不同，
所以客户端不能硬性要求某个版本。
"""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

import requests

log = logging.getLogger("agentos.mcp")

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 120
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_LIST_PAGES = 20
PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "agent-os", "version": "0.1"}


class McpError(RuntimeError):
    """已经渲染成模型/管理员能读懂的失败。"""


class McpSsrfError(McpError):
    pass


# ───────────────────────────────────────────────────────── SSRF 防护
def assert_public_host(url: str, *, allow_private_hosts: bool = False) -> None:
    """endpoint 是管理员填的字符串，天然是打进内网的入口。

    **先 DNS 解析再判断**，才拦得住「公网域名解析到 169.254.169.254」。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise McpSsrfError(f"只支持 http/https 的 MCP endpoint，收到 {parsed.scheme!r}。")
    host = parsed.hostname
    if not host:
        raise McpSsrfError(f"URL 里没有主机名：{url}")
    if allow_private_hosts:
        return

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise McpError(f"解析不了主机名 {host}：{exc}") from exc

    for info in infos:
        raw = info[4][0]
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:  # pragma: no cover
            continue
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
            or addr.is_unspecified
        ):
            raise McpSsrfError(
                f"{host} 解析到 {addr}，属于内网/环回/link-local 地址段，默认拒绝连接。"
                f"确实要连内网 server 的话，在工具配置里打开 allow_private_hosts。"
            )


# ─────────────────────────────────────────────────────── SSE 解析
def iter_sse_data(raw: bytes) -> Iterator[bytes]:
    """按**字节**切行再拼帧。

    用 requests 的 iter_lines(decode_unicode=True) 会中招：requests 先解码后按
    str.splitlines() 切行，而 splitlines() 把 U+0085 NEL 当换行；
    text/event-stream 常常没有 charset，requests 回退到 ISO-8859-1，
    于是任何 UTF-8 里含字节 0x85 的字符（✅=E2 9C 85、態=E6 85 8B——中日文里大量存在）
    都会被当成换行，一行 13.6 KB 的 data: 被切成 55 段，JSON 解析失败。
    """
    current: list[bytes] = []
    for line in raw.split(b"\n"):
        line = line.rstrip(b"\r")
        if line == b"":
            if current:
                yield b"\n".join(current)
                current = []
            continue
        if line.startswith(b":"):
            continue  # 注释/心跳
        if line.startswith(b"data:"):
            current.append(line[5:].lstrip(b" "))
    if current:
        yield b"\n".join(current)


def parse_response_body(raw: bytes, content_type: str, request_id: int) -> dict[str, Any] | None:
    """SSE 或普通 JSON 都能吃。返回 id 匹配的那个 JSON-RPC 响应。"""
    if "text/event-stream" in content_type.lower():
        fallback: dict[str, Any] | None = None
        for chunk in iter_sse_data(raw):
            try:
                # SSE 规范就是 UTF-8
                message = json.loads(chunk.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(message, dict):
                continue
            if message.get("id") == request_id:
                return message
            if "result" in message or "error" in message:
                fallback = fallback or message
        return fallback
    if not raw.strip():
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise McpError(f"server 返回的不是合法 JSON：{raw[:200]!r}（{exc}）") from exc


# ───────────────────────────────────────────────────────── endpoint
class McpEndpoint:
    def __init__(
        self,
        url: str,
        token: str | None = None,
        *,
        allow_private_hosts: bool = False,
        session: requests.Session | None = None,
    ) -> None:
        self.url = url.strip()
        self.token = (token or "").strip() or None
        self.allow_private_hosts = allow_private_hosts
        self._http = session or requests.Session()
        self._session_id: str | None = None
        self._initialized = False
        self._next_id = 0
        self.server_info: dict[str, Any] = {}
        self.protocol_version: str | None = None
        self.capabilities: dict[str, Any] = {}
        self.instructions: str = ""

    # ---------------------------------------------------------------- 传输
    def _headers(self) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        if self._session_id:
            headers["mcp-session-id"] = self._session_id
        if self.protocol_version:
            headers["mcp-protocol-version"] = self.protocol_version
        return headers

    def _read_body(self, response: requests.Response) -> bytes:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=16384):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_BODY_BYTES:
                raise McpError(
                    f"server 的响应超过 {MAX_BODY_BYTES // (1024 * 1024)} MB 上限，已中断。"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> Any:
        assert_public_host(self.url, allow_private_hosts=self.allow_private_hosts)

        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        request_id = 0
        if not notify:
            self._next_id += 1
            request_id = self._next_id
            payload["id"] = request_id

        try:
            response = self._http.post(
                self.url,
                json=payload,
                headers=self._headers(),
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                stream=True,
            )
        except requests.exceptions.Timeout as exc:
            raise McpError(f"连接 {self.url} 超时（{method}）。") from exc
        except requests.exceptions.RequestException as exc:
            raise McpError(f"连接 {self.url} 失败：{exc}") from exc

        with response:
            new_session = response.headers.get("mcp-session-id")
            if new_session:
                self._session_id = new_session
            content_type = response.headers.get("content-type", "")
            status = response.status_code

            if status == 202:
                return None  # notifications/initialized 就是这个
            if status >= 400:
                body = self._read_body(response)
                snippet = body[:400].decode("utf-8", errors="replace")
                if status in (400, 404) and self._session_id and "session" in snippet.lower():
                    raise _SessionExpired(snippet)
                raise McpError(f"server 返回 HTTP {status}：{snippet}")

            body = self._read_body(response)

        if notify:
            return None

        message = parse_response_body(body, content_type, request_id)
        if message is None:
            raise McpError(f"{method} 没有拿到任何 JSON-RPC 响应。")
        if "error" in message:
            err = message["error"] or {}
            raise McpError(
                f"server 拒绝了 {method}：{err.get('message', err)} (code {err.get('code')})"
            )
        return message.get("result")

    def _rpc_with_retry(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """会话过期时重新 initialize 一次再重试。"""
        try:
            return self._rpc(method, params)
        except _SessionExpired:
            log.info("MCP 会话过期，重新 initialize：%s", self.url)
            self._session_id = None
            self._initialized = False
            self.initialize()
            return self._rpc(method, params)

    # ------------------------------------------------------------------ API
    def initialize(self) -> dict[str, Any]:
        if self._initialized:
            return {
                "serverInfo": self.server_info,
                "protocolVersion": self.protocol_version,
                "capabilities": self.capabilities,
                "instructions": self.instructions,
            }
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        ) or {}
        self.server_info = result.get("serverInfo") or {}
        # 两台 server 协议版本就不一样，所以只记录，不做硬性要求
        self.protocol_version = result.get("protocolVersion")
        self.capabilities = result.get("capabilities") or {}
        self.instructions = (result.get("instructions") or "").strip()
        self._initialized = True
        try:
            self._rpc("notifications/initialized", {}, notify=True)
        except McpError as exc:
            log.debug("notifications/initialized 失败（不致命）：%s", exc)
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        self.initialize()
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_LIST_PAGES):
            params = {"cursor": cursor} if cursor else {}
            result = self._rpc_with_retry("tools/list", params) or {}
            tools.extend(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.initialize()
        return self._rpc_with_retry("tools/call", {"name": name, "arguments": arguments}) or {}


class _SessionExpired(McpError):
    pass


# ─────────────────────────────────────────────────── 结果渲染
def render_tool_result(result: dict[str, Any], max_chars: int) -> tuple[str, bool]:
    """把 tools/call 的结果渲染成模型能读懂的文本。返回 (text, is_error)。"""
    is_error = bool(result.get("isError"))
    parts: list[str] = []
    for block in result.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append(str(block.get("text", "")))
        elif btype == "resource":
            resource = block.get("resource") or {}
            text = resource.get("text")
            parts.append(str(text) if text else f"[resource {resource.get('uri', '?')}]")
        elif btype == "image":
            parts.append(f"[image {block.get('mimeType', '')} — this server returned an image, "
                         f"which cannot be shown here]")
        else:
            parts.append(f"[{btype}]")

    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False)[:max_chars])

    text = "\n".join(p for p in parts if p).strip() or "(the server returned no content)"
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... [truncated, {len(text) - max_chars} more characters]"
    return text, is_error
