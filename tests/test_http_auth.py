"""HTTP 模式访问控制：Bearer 令牌、/mcp/<令牌> 路径（ChatGPT 自定义连接器“不认证”选项）、公网域名放行、对外无令牌拒绝启动。"""
from starlette.testclient import TestClient

from cadmcp.cli import main
from cadmcp.gateway.http_auth import build_http_app, needs_token
from cadmcp.gateway.server import init

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HDR = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
TOKEN = "t0k3n-abcdefghijklmnopqrstuvwxyz0123456789"


def _client(svc, public=None, base="http://127.0.0.1:8765"):
    return TestClient(build_http_app(init(svc), "127.0.0.1", TOKEN, public or []), base_url=base)


def test_bearer_and_path_token(svc):
    with _client(svc) as c:
        assert c.post("/mcp", json=INIT, headers=HDR).status_code == 401
        assert c.post("/mcp", json=INIT, headers={**HDR, "authorization": "Bearer wrong"}).status_code == 401
        ok = c.post("/mcp", json=INIT, headers={**HDR, "authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200 and "cadmcp" in ok.text
        assert c.post(f"/mcp/{TOKEN}", json=INIT, headers=HDR).status_code == 200
        assert c.post("/mcp/wrong", json=INIT, headers=HDR).status_code == 404
        assert c.get("/").status_code == 404


def test_discovery_probe_with_right_token_is_not_logged_as_refused(svc, caplog):
    """客户端会在地址后面拼 .well-known 探测 OAuth；令牌是对的，不能让用户以为接错了。"""
    with _client(svc) as c:
        assert c.get(f"/mcp/{TOKEN}/.well-known/openid-configuration").status_code == 404
        assert "拒绝" not in caplog.text
        assert c.get("/mcp/wrong/.well-known/openid-configuration").status_code == 404
        assert "令牌不对" in caplog.text and TOKEN not in caplog.text


def test_public_host_allowed_only_when_listed(svc):
    with _client(svc, base="https://cad.example.com") as c:  # 隧道转来的公网 Host：未放行被 SDK 拒绝
        assert c.post(f"/mcp/{TOKEN}", json=INIT, headers=HDR).status_code != 200
    with _client(svc, public=["cad.example.com"], base="https://cad.example.com") as c:
        assert c.post(f"/mcp/{TOKEN}", json=INIT, headers=HDR).status_code == 200


def test_exposed_http_requires_token(monkeypatch, capsys):
    monkeypatch.delenv("CADMCP_HTTP_TOKEN", raising=False)
    monkeypatch.delenv("CADMCP_PUBLIC_HOST", raising=False)
    assert needs_token("0.0.0.0", []) and needs_token("127.0.0.1", ["cad.example.com"]) and not needs_token("127.0.0.1", [])
    assert main(["serve", "--http", "0.0.0.0:8765"]) == 2
    assert main(["serve", "--http", "127.0.0.1:8765", "--public-host", "cad.example.com"]) == 2
    assert "令牌" in capsys.readouterr().err
    assert main(["token"]) == 0 and len(capsys.readouterr().out.strip()) >= 40
