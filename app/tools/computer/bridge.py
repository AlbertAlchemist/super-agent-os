"""调宿主桥的客户端。

这里**只做**四件事：拼 URL、加 token、超时、把失败渲染成模型读得懂的话。
所有操作逻辑都在宿主的执行程序里——容器拿不到 macOS 的辅助功能权限。
"""
from __future__ import annotations

import logging
from typing import Any

import requests

from app.config import Settings

log = logging.getLogger("agentos.computer.bridge")

CONNECT_TIMEOUT = 5
READ_TIMEOUT = 120


class BridgeUnavailable(RuntimeError):
    """桥连不上。信息是给模型看的，所以要说清楚人该做什么。"""


def _not_running_message(settings: Settings, detail: str = "") -> str:
    return (
        "Error: the macOS bridge is not running, so nothing on the Mac can be touched.\n"
        f"Ask the user to start it in a terminal on the host:\n"
        f"    cd ~/agent-os && COMPUTER_USE_BRIDGE_TOKEN=<token> "
        f"COMPUTER_USE_BRIDGE_PORT=8800 ./bridge/bridge.py\n"
        f"(bridge url configured here: {settings.computer_use_bridge_url or '(none)'})"
        + (f"\nDetail: {detail}" if detail else "")
    )


class BridgeClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.base = (settings.computer_use_bridge_url or "").rstrip("/")
        self.token = settings.computer_use_bridge_token

    @property
    def configured(self) -> bool:
        return bool(self.base and self.token)

    def _headers(self) -> dict[str, str]:
        return {"X-Bridge-Token": self.token, "content-type": "application/json"}

    def health(self) -> dict[str, Any]:
        if not self.configured:
            raise BridgeUnavailable(
                "Error: computer use is not configured "
                "(COMPUTER_USE_BRIDGE_URL / _TOKEN are empty in .env)."
            )
        try:
            response = requests.get(
                f"{self.base}/health", headers=self._headers(),
                timeout=(CONNECT_TIMEOUT, 15),
            )
        except requests.exceptions.RequestException as exc:
            raise BridgeUnavailable(_not_running_message(self.settings, str(exc))) from exc
        if response.status_code == 401:
            raise BridgeUnavailable(
                "Error: the bridge rejected our token. COMPUTER_USE_BRIDGE_TOKEN in .env has "
                "to match the one the bridge was started with."
            )
        if response.status_code >= 400:
            raise BridgeUnavailable(
                _not_running_message(self.settings, f"HTTP {response.status_code}")
            )
        return response.json()

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[str, bool]:
        """返回 (文本, 是否失败)。永远不抛给上层，除非桥根本不可用。"""
        if not self.configured:
            return (
                "Error: computer use is not configured on this server "
                "(COMPUTER_USE_BRIDGE_URL / COMPUTER_USE_BRIDGE_TOKEN are empty).",
                True,
            )
        try:
            response = requests.post(
                f"{self.base}/call",
                json={"name": name, "arguments": arguments or {}},
                headers=self._headers(),
                timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            )
        except requests.exceptions.ConnectionError as exc:
            return (_not_running_message(self.settings, str(exc)[:200]), True)
        except requests.exceptions.Timeout:
            return (
                f"Error: the Mac did not answer within {READ_TIMEOUT} seconds for '{name}'. "
                f"Something on screen may be waiting for a human (a dialog, a save sheet). "
                f"Ask the user to look at the screen.",
                True,
            )
        except requests.exceptions.RequestException as exc:
            return (_not_running_message(self.settings, str(exc)[:200]), True)

        if response.status_code == 401:
            return (
                "Error: the bridge rejected our token; ask an administrator to line up "
                "COMPUTER_USE_BRIDGE_TOKEN on both sides.",
                True,
            )
        if response.status_code >= 400:
            return (f"Error: the bridge returned HTTP {response.status_code}: "
                    f"{response.text[:300]}", True)

        try:
            payload = response.json()
        except ValueError:
            return (f"Error: the bridge returned something that is not JSON: "
                    f"{response.text[:200]}", True)
        return (str(payload.get("content") or "(no output)"), bool(payload.get("isError")))
