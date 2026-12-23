"""HTTP 模式的访问控制：远程客户端（ChatGPT 自定义连接器、走 HTTP 的 Claude Code / Codex 等）连接时校验令牌。

两种带令牌的方式，任选其一：
- 请求头 `Authorization: Bearer <令牌>`：支持自定义请求头的客户端；
- 地址路径 `/mcp/<令牌>`：ChatGPT 自定义连接器只有 OAuth / 不认证两种选项，选“不认证”时把令牌放进地址，
  地址本身即密钥（只经 HTTPS 传输，不要贴到公开场合）。

走反向代理或隧道时，Host 头是公网域名，需用 public_hosts 放行（MCP SDK 默认只认 localhost，防 DNS 重绑定）。"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import secrets
from typing import Any

from mcp.server.transport_security import TransportSecuritySettings

from .calllog import watch_rejected

MCP_PATH = "/mcp"
REST_PATH = "/v1"
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def new_token() -> str:
    """随机令牌（43 字符 URL 安全），可直接放进地址路径。"""
    return secrets.token_urlsafe(32)


def is_loopback(host: str) -> bool:
    if host in LOOPBACK:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def needs_token(host: str, public_hosts: list[str]) -> bool:
    """监听非本机地址，或经隧道/反向代理对外（给了公网域名）时必须带令牌：隧道把公网请求转到 127.0.0.1，只看监听地址不够。"""
    return bool(public_hosts) or not is_loopback(host)


def transport_security(host: str, public_hosts: list[str]) -> TransportSecuritySettings | None:
    """本机：沿用 SDK 默认（只认 localhost）；给了公网域名：localhost 之外再放行这些域名（含带端口写法）。"""
    if not public_hosts:
        return None
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for h in public_hosts:
        hosts += [h, f"{h}:*"]
        origins += [f"https://{h}", f"https://{h}:*"]
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins)


class TokenGuard:
    """ASGI 包装：/mcp 与 REST（/v1/...）要求 Bearer 令牌；/mcp/<令牌> 校验后改写成 /mcp 交给 MCP 应用；其余一律拒绝。"""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token.encode()

    def _ok(self, got: str) -> bool:
        return hmac.compare_digest(got.encode(), self.token)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # lifespan 等
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path.startswith(MCP_PATH + "/"):
            tok = path[len(MCP_PATH) + 1:].rstrip("/")
            if tok and "/" not in tok and self._ok(tok):
                scope = {**scope, "path": MCP_PATH, "raw_path": MCP_PATH.encode()}
                return await self.app(scope, receive, send)
            if self._ok(tok.partition("/")[0]):  # 令牌对，只是在后面拼了别的路径（如探测 OAuth 的 .well-known/…），不是接错
                return await _deny(send, 404)
            _refused("地址里的令牌不对")
            return await _deny(send, 404)
        if path in (MCP_PATH, MCP_PATH + "/") or path == REST_PATH or path.startswith(REST_PATH + "/"):
            auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
            if auth.lower().startswith("bearer ") and self._ok(auth[7:].strip()):
                return await self.app(scope, receive, send)
            _refused("请求头里没有令牌，或令牌不对")
            return await _deny(send, 401)
        return await _deny(send, 404)


def _refused(why: str) -> None:  # 不记地址和请求头：里面可能有令牌
    logging.getLogger("cadmcp").warning("拒绝了一次客户端连接：%s。请按“客户端接入”页重新复制配置", why)


async def _deny(send, status: int) -> None:
    body = {401: b'{"error":"unauthorized"}', 421: b'{"error":"host not allowed"}'}.get(status, b'{"error":"not found"}')
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if status == 401:
        headers.append((b"www-authenticate", b"Bearer"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class WithRest:
    """同一端口：/v1/... 交给 REST 子应用，其余（含 lifespan）交给 MCP 应用。
    REST 也做 Host 校验（只认本机与 public_hosts），防浏览器经 DNS 重绑定调本机写入接口。"""

    def __init__(self, mcp_app: Any, rest_app: Any, public_hosts: list[str]):
        self.mcp_app, self.rest_app = mcp_app, rest_app
        self.hosts = {*LOOPBACK, *public_hosts}

    def _host_ok(self, scope) -> bool:
        raw = dict(scope.get("headers") or []).get(b"host", b"").decode("latin-1")
        name = raw[1:].partition("]")[0] if raw.startswith("[") else raw.rpartition(":")[0] if raw.count(":") == 1 else raw
        return name in self.hosts

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if path == REST_PATH or path.startswith(REST_PATH + "/"):
            if not self._host_ok(scope):
                return await _deny(send, 421)
            sub = path[len(REST_PATH):] or "/"
            scope = {**scope, "path": sub, "raw_path": sub.encode(), "root_path": scope.get("root_path", "") + REST_PATH}
            return await self.rest_app(scope, receive, send)
        return await self.mcp_app(scope, receive, send)


def build_http_app(server: Any, host: str, token: str | None, public_hosts: list[str], rest: bool = True,
                   rest_server: Any = None) -> Any:
    """MCP Streamable HTTP 应用（/mcp）+ REST API（/v1，见 rest.py），给了令牌时套上 TokenGuard。"""
    watch_rejected(server)
    app = server.streamable_http_app(streamable_http_path=MCP_PATH, host=host,
                                     transport_security=transport_security(host, public_hosts))
    if rest:
        from .rest import build_rest_app
        app = WithRest(app, build_rest_app(rest_server or server), public_hosts)
    return TokenGuard(app, token) if token else app
