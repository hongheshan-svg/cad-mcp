"""REST/HTTP API：把 MCP 工具原样以 HTTP 提供，给 MES/PLM/ERP、网页等非 AI 客户端调用。

与 MCP 是同一套工具、同一份入参 JSON Schema、同一个返回信封（ok / error.code / error.hint），行为完全一致：
- `POST /v1/tools/{工具名}`，请求体 = 工具入参（JSON 对象）；
- 只读工具也可 `GET /v1/tools/{工具名}?参数=值`（简单标量参数）；
- `GET /v1/tools` 工具清单，`GET /v1/interface` 接口规范（同 cad_get_interface(full=true)），`GET /v1/openapi.json` OpenAPI 3.1；
- 返回体永远是信封；HTTP 状态码按 error.code 映射（STATUS），方便网关/监控，客户端以信封为准。"""
from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from ..errors import SPEC_INVALID, TOOL_NOT_FOUND, CadError

PREFIX = "/v1"

STATUS = {
    "SPEC_INVALID": 422, "PARAM_NOT_FOUND": 422, "REF_NOT_FOUND": 422, "CHECKS_NOT_PASSED": 422, "REGEN_FAILED": 422,
    "DOC_NOT_FOUND": 404, "TOOL_NOT_FOUND": 404,
    "POLICY_DENIED": 403, "VERSION_DOWNGRADE_RISK": 409, "VERSION_UPGRADE_BLOCKED": 409, "CAD_MISMATCH": 409,
    "NO_CHANGE_SESSION": 409, "TARGET_BUSY": 409,
    "CAPABILITY_UNSUPPORTED": 501, "TARGET_UNAVAILABLE": 503,
    "CAD_TIMEOUT": 504, "CAD_CRASHED": 502, "NATIVE_ERROR": 500,
}


def status_for(result: Any) -> int:
    if isinstance(result, dict) and result.get("ok") is False:
        return STATUS.get(str((result.get("error") or {}).get("code")), 500)
    return 200


def _error(code: str, message: str, hint: str | None = None, details: Any = None) -> dict[str, Any]:
    return CadError(code, message, hint=hint, details=details).to_dict()


async def call_tool(server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """按名字调用 MCP 工具（同一入参校验，同步工具在线程池执行）；返回信封。"""
    tool = server._tool_manager.get_tool(name)
    if tool is None:
        return _error(TOOL_NOT_FOUND, f"没有工具 {name}", hint=f"GET {PREFIX}/tools 查看工具清单")
    if not isinstance(arguments, dict):
        return _error(SPEC_INVALID, "请求体应为 JSON 对象（工具入参）")
    try:
        validated = tool.fn_metadata.validate_arguments(arguments)
    except ValidationError as exc:
        errs = [{"loc": ".".join(map(str, e["loc"])), "msg": e["msg"]} for e in exc.errors()[:20]]
        return _error(SPEC_INVALID, f"{name} 入参不合法：{len(exc.errors())} 处", details={"errors": errs},
                      hint=f"入参 JSON Schema 见 GET {PREFIX}/openapi.json 或 {PREFIX}/interface")
    result = await tool.fn_metadata.call_fn(tool.fn, tool.is_async, validated)
    if hasattr(result, "model_dump"):
        result = result.model_dump(mode="json")
    return result


def _query_args(params: dict[str, str]) -> dict[str, Any]:
    """GET 查询参数：字符串交给 pydantic 宽松转换；形如 JSON 数组/对象的值先解析。"""
    out: dict[str, Any] = {}
    for k, v in params.items():
        if v[:1] in "[{":
            try:
                out[k] = json.loads(v)
                continue
            except ValueError:
                pass
        out[k] = v
    return out


def openapi(d: dict[str, Any]) -> dict[str, Any]:
    """由标准接口规范 d（interface.describe()）生成 OpenAPI 3.1：每个工具一条 POST（只读工具另有 GET）。"""
    from ..interface import ENVELOPE

    defs: dict[str, Any] = {"Success": ENVELOPE["success"], "Error": ENVELOPE["error"]}
    paths: dict[str, Any] = {}
    responses = {
        "200": {"description": "成功（ok=true）", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Success"}}}},
        "default": {"description": "失败（ok=false），状态码按 error.code 映射",
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}},
    }
    for t in d["tools"]:
        schema = json.loads(json.dumps(t["input_schema"]).replace("#/$defs/", f"#/components/schemas/{t['name']}__"))
        for k, v in schema.pop("$defs", {}).items():
            defs[f"{t['name']}__{k}"] = v
        ref = f"{t['name']}__input"
        defs[ref] = schema
        summary = (t["description"] or t["name"]).strip().splitlines()[0]
        ops: dict[str, Any] = {"post": {
            "operationId": t["name"], "summary": summary, "description": t["description"],
            "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{ref}"}}}},
            "responses": responses, "x-mcp-annotations": t["annotations"],
            "x-stability": t.get("stability", "experimental")}}
        if t["annotations"].get("readOnlyHint"):
            ops["get"] = {"operationId": f"{t['name']}__get", "summary": summary,
                          "parameters": [{"name": k, "in": "query", "required": k in schema.get("required", []),
                                          "schema": v} for k, v in schema.get("properties", {}).items()],
                          "responses": responses, "x-stability": t.get("stability", "experimental")}
        paths[f"{PREFIX}/tools/{t['name']}"] = ops
    for p, summary in ((f"{PREFIX}/tools", "工具清单"), (f"{PREFIX}/interface", "接口规范（同 cad_get_interface(full=true)）"),
                       (f"{PREFIX}/openapi.json", "本 OpenAPI 文档")):
        paths[p] = {"get": {"operationId": p.strip("/").replace("/", "_").replace(".", "_"), "summary": summary,
                            "responses": {"200": {"description": "JSON"}}}}
    return {"openapi": "3.1.0",
            "info": {"title": "CAD-MCP REST API", "version": d["version"],
                     "description": "与 MCP 工具一一对应；单位 mm/deg/kg；返回信封 ok/error。错误码见 /v1/interface。"},
            "components": {"schemas": defs,
                           "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
            "security": [{"bearer": []}, {}],
            "paths": paths}


def build_rest_app(server: Any) -> Any:
    """Starlette 子应用，挂在 /v1。"""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    import anyio.to_thread

    from ..interface import describe

    cache: dict[str, Any] = {}

    async def spec_of() -> dict[str, Any]:
        """接口规范在进程内不变：首次在线程里生成（describe 内部自己跑事件循环），之后复用。"""
        if "d" not in cache:
            cache["d"] = await anyio.to_thread.run_sync(describe)
        return cache["d"]

    def reply(body: Any, status: int | None = None) -> JSONResponse:
        return JSONResponse(body, status_code=status if status is not None else status_for(body))

    async def tools(_: Request):
        return reply({"ok": True, "tools": [{"name": t["name"], "summary": (t["description"] or "").strip().split("\n")[0],
                                             "read_only": bool(t["annotations"].get("readOnlyHint"))}
                                            for t in (await spec_of())["tools"]]})

    async def interface(_: Request):
        return reply({"ok": True, **(await spec_of())})

    async def spec(_: Request):
        if "openapi" not in cache:
            cache["openapi"] = openapi(await spec_of())
        return reply(cache["openapi"])

    async def tool(request: Request):
        name = request.path_params["name"]
        if request.method == "GET":
            t = server._tool_manager.get_tool(name)
            if t is not None and not getattr(t.annotations, "read_only_hint", False):
                return reply(_error(SPEC_INVALID, f"{name} 会修改数据，只能用 POST"), 405)
            args = _query_args(dict(request.query_params))
        else:
            raw = await request.body()
            try:
                args = json.loads(raw) if raw.strip() else {}
            except ValueError as exc:
                return reply(_error(SPEC_INVALID, f"请求体不是合法 JSON：{exc}"))
        return reply(await call_tool(server, name, args))

    return Starlette(routes=[
        Route("/tools", tools, methods=["GET"]),
        Route("/interface", interface, methods=["GET"]),
        Route("/openapi.json", spec, methods=["GET"]),
        Route("/tools/{name}", tool, methods=["GET", "POST"]),
    ])
