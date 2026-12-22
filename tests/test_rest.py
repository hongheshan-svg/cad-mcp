"""REST API（/v1）：与 MCP 同一套工具、入参校验和返回信封；令牌、Host 校验；OpenAPI 覆盖全部工具。"""
import pytest
from legacy import write_legacy
from starlette.testclient import TestClient

from cadmcp import interface
from cadmcp.gateway.http_auth import build_http_app
from cadmcp.gateway.rest import STATUS
from cadmcp.gateway.server import init

TOKEN = "t0k3n-abcdefghijklmnopqrstuvwxyz0123456789"
AUTH = {"authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def legacy_svc(svc, tmp_path):
    write_legacy(tmp_path / "designs" / "OLD")
    svc.policy.read_allow.append((tmp_path / "designs").resolve())
    return svc


def _client(svc, token=None, base="http://127.0.0.1:8765", public=None):
    return TestClient(build_http_app(init(svc), "127.0.0.1", token, public or []), base_url=base)


def test_discovery_and_openapi(svc):
    with _client(svc) as c:
        tools = c.get("/v1/tools").json()
        names = {t["name"] for t in tools["tools"]}
        assert tools["ok"] and {"cad_build_part", "cad_doc_read"} <= names
        assert c.get("/v1/interface").json()["version"] == interface.INTERFACE_VERSION
        spec = c.get("/v1/openapi.json").json()
    assert spec["openapi"].startswith("3.1") and spec["info"]["version"] == interface.INTERFACE_VERSION
    assert {f"/v1/tools/{n}" for n in names} <= set(spec["paths"])
    assert "get" in spec["paths"]["/v1/tools/cad_doc_read"] and "get" not in spec["paths"]["/v1/tools/cad_doc_set"]
    # 所有 $ref 都能在 components 里找到
    import json
    import re
    refs = set(re.findall(r'"#/components/schemas/([^"]+)"', json.dumps(spec)))
    assert refs <= set(spec["components"]["schemas"]), refs - set(spec["components"]["schemas"])


def test_errors_map_to_status(svc):
    with _client(svc) as c:
        r = c.post("/v1/tools/cad_nope", json={})
        assert r.status_code == 404 and r.json()["error"]["code"] == "TOOL_NOT_FOUND"
        r = c.post("/v1/tools/cad_build_part", json={"spec": {"name": 1}})
        assert r.status_code == 422 and r.json()["error"]["code"] == "SPEC_INVALID" and r.json()["error"]["details"]["errors"]
        r = c.post("/v1/tools/cad_build_part", content=b"{bad json", headers={"content-type": "application/json"})
        assert r.status_code == 422
        assert c.get("/v1/tools/cad_doc_set?file=x").status_code == 405  # 写工具只能 POST
        r = c.post("/v1/tools/cad_doc_read", json={"file": "x.mprt"})  # 没开会话
        assert r.status_code == STATUS[r.json()["error"]["code"]]
    assert set(STATUS) == set(interface.ERRORS)  # 每个错误码都有状态码


def test_same_workflow_as_mcp(legacy_svc, tmp_path):
    src = tmp_path / "designs" / "OLD"
    with _client(legacy_svc) as c:
        assert c.post("/v1/tools/cad_change_begin", json={"project": "OLD", "sources": [str(src)]}).json()["ok"]
        r = c.get("/v1/tools/cad_doc_read", params={"file": "Bracket.mprt"}).json()
        assert r["ok"] and r["document"]["kind"] == "part"
        name = next(p["name"] for p in r["parameters"] if p["kind"] == "dimension" and p["editable"])
        r = c.post("/v1/tools/cad_doc_set", json={"file": "Bracket.mprt", "values": {name: 33}, "dry_run": True})
        assert r.status_code == 200 and r.json()["ok"], r.json()
        assert c.get("/v1/tools/cad_get_interface", params={"full": "true"}).json()["schemas"]


def test_token_and_host(svc):
    with _client(svc, token=TOKEN) as c:
        assert c.get("/v1/tools").status_code == 401
        assert c.get("/v1/tools", headers=AUTH).status_code == 200
        assert c.post("/v1/tools/cad_list_targets", json={}, headers=AUTH).json()["ok"]
    with _client(svc, base="http://evil.example.com") as c:  # DNS 重绑定：非本机 Host 拒绝
        assert c.get("/v1/tools").status_code == 421
    with _client(svc, token=TOKEN, base="https://cad.example.com", public=["cad.example.com"]) as c:
        assert c.get("/v1/tools", headers=AUTH).status_code == 200
