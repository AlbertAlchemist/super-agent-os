#!/usr/bin/env python3
"""computer use 桥 —— 跑在**宿主 macOS 上**，不在容器里。

    export COMPUTER_USE_BRIDGE_TOKEN=$(openssl rand -hex 16)
    ./bridge/bridge.py

为什么必须在宿主：macOS 的 TCC 把辅助功能和屏幕录制权限授给**持有进程的那个 App**
（也就是你启动它的 Terminal / iTerm），Linux 容器拿不到。所以执行引擎留在宿主，
后端通过一个带 token 的极简 HTTP 接口调它。

**权限变更只对新启动的进程生效——改完要重启这个桥。**

接口只有两个：
    GET  /health                                    -> {"ok": true, ...}
    POST /call  {"name": ..., "arguments": {...}}    -> {"content": "...", "isError": false}
两个都要求 X-Bridge-Token 头。

桥自己不实现任何操作逻辑，只把请求转成 MCP JSON-RPC 走 stdio 发给 agentos-computer，
再把结果转回 JSON。执行程序常驻，崩了自动重启。
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXECUTABLE = HERE / "agentos-computer"
SOURCE = HERE / "executor.swift"
# 必须绑在容器够得着的地址上：host.docker.internal 走的是宿主网关 IP，
# 只绑 127.0.0.1 的话容器根本连不上。默认 0.0.0.0，靠 token 保护——
# 想更紧的话设 COMPUTER_USE_BRIDGE_HOST 为 Docker 网关那一个地址。
HOST = os.environ.get("COMPUTER_USE_BRIDGE_HOST", "0.0.0.0")
PORT = int(os.environ.get("COMPUTER_USE_BRIDGE_PORT", "8799"))
TOKEN = os.environ.get("COMPUTER_USE_BRIDGE_TOKEN", "")
CALL_TIMEOUT = float(os.environ.get("COMPUTER_USE_CALL_TIMEOUT", "90"))


def log(message: str) -> None:
    print(f"[bridge] {message}", flush=True)


class Executor:
    """常驻的 MCP over stdio 子进程。崩了就重启。"""

    def __init__(self) -> None:
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self.restarts = 0

    def _spawn(self) -> subprocess.Popen:
        if not EXECUTABLE.exists():
            raise RuntimeError(
                f"{EXECUTABLE} 不存在。先编译：\n"
                f"    swiftc -O {SOURCE} -o {EXECUTABLE}"
            )
        log(f"启动执行程序 {EXECUTABLE}")
        process = subprocess.Popen(
            [str(EXECUTABLE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._rpc(process, "initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "agentos-bridge", "version": "0.1"},
        })
        return process

    def _ensure(self) -> subprocess.Popen:
        if self._process is None or self._process.poll() is not None:
            if self._process is not None:
                self.restarts += 1
                log(f"执行程序退出了（第 {self.restarts} 次），重启")
            self._process = self._spawn()
        return self._process

    def _rpc(self, process: subprocess.Popen, method: str, params: dict) -> dict:
        self._next_id += 1
        request = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        assert process.stdin and process.stdout
        process.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
        process.stdin.flush()

        deadline = time.monotonic() + CALL_TIMEOUT
        while time.monotonic() < deadline:
            line = process.stdout.readline()
            if not line:
                raise RuntimeError("执行程序在响应之前就退出了")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") == self._next_id:
                if "error" in message:
                    raise RuntimeError(str(message["error"]))
                return message.get("result") or {}
        raise TimeoutError(f"执行程序 {CALL_TIMEOUT:.0f} 秒内没有响应 {method}")

    def call(self, name: str, arguments: dict) -> tuple[str, bool]:
        with self._lock:
            try:
                process = self._ensure()
                result = self._rpc(process, "tools/call",
                                   {"name": name, "arguments": arguments})
            except (RuntimeError, TimeoutError, BrokenPipeError, OSError) as exc:
                # 挂了就杀掉，下一次调用会重新拉起来
                if self._process is not None:
                    self._process.kill()
                    self._process = None
                return (f"Error: the macOS executor failed: {exc}", True)

        blocks = result.get("content") or []
        text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        return (text or "(no output)", bool(result.get("isError")))

    def tools(self) -> list[str]:
        with self._lock:
            process = self._ensure()
            result = self._rpc(process, "tools/list", {})
        return [t.get("name", "") for t in (result.get("tools") or [])]

    def stop(self) -> None:
        with self._lock:
            if self._process is not None:
                self._process.terminate()
                self._process = None


EXECUTOR = Executor()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # 静默默认访问日志
        pass

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self) -> bool:
        if not TOKEN:
            self._send(500, {"error": "桥没有配置 COMPUTER_USE_BRIDGE_TOKEN，拒绝一切请求。"})
            return False
        if self.headers.get("X-Bridge-Token") != TOKEN:
            self._send(401, {"error": "X-Bridge-Token 不对。"})
            return False
        return True

    def do_GET(self) -> None:
        if self.path.split("?")[0] != "/health":
            self._send(404, {"error": "只有 /health 和 /call。"})
            return
        if not self._authorised():
            return
        self._send(200, {
            "ok": True,
            "executor": str(EXECUTABLE),
            "executor_running": EXECUTOR._process is not None
                                and EXECUTOR._process.poll() is None,
            "restarts": EXECUTOR.restarts,
        })

    def do_POST(self) -> None:
        if self.path.split("?")[0] != "/call":
            self._send(404, {"error": "只有 /health 和 /call。"})
            return
        if not self._authorised():
            return
        length = int(self.headers.get("content-length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            self._send(400, {"error": f"请求体不是合法 JSON：{exc}"})
            return

        name = payload.get("name")
        if not name:
            self._send(400, {"error": "缺少 name。"})
            return
        started = time.monotonic()
        text, is_error = EXECUTOR.call(name, payload.get("arguments") or {})
        elapsed = time.monotonic() - started
        log(f"{name} {'FAIL' if is_error else 'ok'} {elapsed:.2f}s")
        self._send(200, {"content": text, "isError": is_error,
                         "elapsed_seconds": round(elapsed, 3)})


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> int:
    if not TOKEN:
        print("COMPUTER_USE_BRIDGE_TOKEN 没设置。先生成一个：", file=sys.stderr)
        print("    export COMPUTER_USE_BRIDGE_TOKEN=$(openssl rand -hex 16)", file=sys.stderr)
        print("同一个值也要写进 agent-os/.env，后端才连得上。", file=sys.stderr)
        return 2

    if not EXECUTABLE.exists():
        if shutil.which("swiftc") is None:
            print(f"{EXECUTABLE} 不存在，而且这台机器上没有 swiftc。", file=sys.stderr)
            return 2
        log("执行程序还没编译，现在编译…")
        result = subprocess.run(["swiftc", "-O", str(SOURCE), "-o", str(EXECUTABLE)],
                                capture_output=True, text=True)
        if result.returncode != 0:
            print(result.stderr[-2000:], file=sys.stderr)
            return 2

    log(f"监听 http://{HOST}:{PORT}  （容器里用 host.docker.internal:{PORT}）")
    log("提示：辅助功能/屏幕录制权限是授给启动本进程的那个终端 App 的；改过权限要重启本进程。")
    if HOST == "0.0.0.0":
        log("注意：绑在 0.0.0.0，同一网络里的人只要拿到 token 就能操作这台 Mac。"
            "不在可信网络里就设 COMPUTER_USE_BRIDGE_HOST。")

    server = Server((HOST, PORT), Handler)

    def shutdown(_signum, _frame):
        log("收到退出信号，停止执行程序")
        EXECUTOR.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        server.serve_forever()
    finally:
        EXECUTOR.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
