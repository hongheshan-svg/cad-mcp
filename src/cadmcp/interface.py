"""CAD-MCP 标准接口规范（机器可读）。

接口 = MCP 工具清单（名称、入参 JSON Schema、读写标注）+ 设计规格 spec 的 JSON Schema + 统一错误码 + 能力项 + 返回信封。
版本按语义化版本管理。元素分稳定 / 实验性（登记表 data/interface_stability.yaml，不在表里的一律实验性）：
稳定元素同一主版本内只加不删——
- 不能删工具、删入参、删错误码/能力项、删枚举值、改类型，不能把可选入参改成必填，不能把只读工具改成写；
- 新增工具、可选入参、枚举值、错误码、能力项算次版本（MINOR +1）；
- 破坏性变更必须升主版本（MAJOR +1），并另起 interface/v<N>/ 快照。
实验性元素（未经 SolidWorks 或 Creo 真机验证）允许修改/删除，但同样要升次版本并在 interface/v<N>/CHANGELOG.md 记一条。
快照在 interface/v1/，tests/test_interface.py 拦截与快照不兼容的改动；导出：`cadmcp interface export`。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

INTERFACE_VERSION = "1.690.0"

ERRORS = {
    "TARGET_UNAVAILABLE": "目标 CAD 未配置、未安装/未授权或版本不符",
    "TARGET_BUSY": "目标 CAD 正被其他调用或后台任务占用，稍后重试",
    "CAPABILITY_UNSUPPORTED": "该目标不支持此能力（先用 cad_get_capabilities 查询）",
    "NO_CHANGE_SESSION": "需要先用 cad_change_begin 开启变更会话",
    "POLICY_DENIED": "策略禁止（路径不在允许范围、文件已定版等）",
    "VERSION_DOWNGRADE_RISK": "文件比目标 CAD 新，打开会有降版风险",
    "VERSION_UPGRADE_BLOCKED": "写入会把文件升级到更高 CAD 版本，策略禁止",
    "CAD_MISMATCH": "文件类型与目标 CAD 不符",
    "DOC_NOT_FOUND": "文件或模型名不存在",
    "PARAM_NOT_FOUND": "参数/尺寸名不存在",
    "REF_NOT_FOUND": "引用的基准、组件或特征不存在",
    "SPEC_INVALID": "设计规格或参数不合法（看 hint 修正）",
    "REGEN_FAILED": "CAD 重建失败",
    "CHECKS_NOT_PASSED": "规则或出图检查未通过",
    "CAD_TIMEOUT": "CAD 操作超时",
    "CAD_CRASHED": "CAD 进程崩溃",
    "NATIVE_ERROR": "CAD 原生 API 报错（native_code 为原始信息）",
    "TOOL_NOT_FOUND": "没有这个工具（REST 调用了不存在的工具名）",
}

CAPABILITY_MEANINGS = {
    "build_part.extrude": "拉伸类零件（板、块）从 spec 建模",
    "build_part.material_density": "按规格写入明确的零件材料密度，并据此计算模型质量",
    "build_part.shaft": "回转类零件（轴、套、盘）从 spec 建模",
    "build_part.sheet_metal": "钣金件从 spec 建模",
    "build_assembly": "从 spec 建装配（命名坐标系定位）",
    "build_assembly.offset_csys": "装配偏移坐标系可在原生文件中修改",
    "build_drawing": "从出图规划生成原生工程图",
    "open_existing": "打开已有文件（带版本保护）",
    "set_parameters_existing": "修改已有模型的尺寸/变量/属性",
    "revise_plate_holes": "原位修改板件孔位并更新工程图",
    "replace_component": "装配中替换组件",
    "interference.exact": "实体干涉检查",
    "mass_properties": "质量属性回读",
    "native_readback": "原生回读（包围盒、体积、特征、引用、图纸标注）",
    "drawing.native_tolerances": "工程图原生公差/配合标注",
    "drawing.native_layout": "工程图原生视图排布回读",
    "export.step": "导出 STEP",
    "export.pdf": "导出工程图 PDF",
    "export.dxf": "导出 DXF（工程图或钣金展开）",
    "screenshot": "模型截图",
    "export.svg": "导出工程图 SVG",
}

LEVELS = {"full": "完整支持并通过契约测试", "partial": "支持但有已知限制", "none": "不支持（调用返回 CAPABILITY_UNSUPPORTED）"}

ENVELOPE = {
    "success": {"type": "object", "required": ["ok"], "properties": {"ok": {"const": True}},
                "additionalProperties": True, "description": "成功：ok=true，其余字段由各工具定义"},
    "error": {"type": "object", "required": ["ok", "error"],
              "properties": {"ok": {"const": False},
                             "error": {"type": "object", "required": ["code", "message"],
                                       "properties": {"code": {"type": "string", "enum": sorted(ERRORS)},
                                                      "message": {"type": "string"},
                                                      "hint": {"type": "string", "description": "写给调用方的下一步建议"},
                                                      "native_code": {"description": "CAD 原生错误信息"},
                                                      "details": {"type": "object"}}}}},
}

UNITS = {"length": "mm", "angle": "deg", "mass": "kg", "force": "N", "torque": "N·m", "time": "s"}


def spec_schemas() -> dict[str, Any]:
    from .ir import AssemblySpec, DrawingSpec, PartSpec

    return {m.__name__: m.model_json_schema(mode="validation") for m in (PartSpec, AssemblySpec, DrawingSpec)}


def model_schemas() -> dict[str, Any]:
    """统一原语返回的数据模型（cad_doc_read 的 document / parameters；适配器 inspect 契约）。"""
    from .primitives import DocumentInfo, Parameter

    return {m.__name__: m.model_json_schema(mode="serialization") for m in (DocumentInfo, Parameter)}


def tool_list() -> list[dict[str, Any]]:
    import anyio

    from .gateway.server import mcp

    tools = anyio.run(mcp.list_tools)
    out = []
    for t in sorted(tools, key=lambda t: t.name):
        d = t.model_dump(by_alias=True, exclude_none=True)
        out.append({"name": d["name"], "description": d.get("description", ""), "input_schema": d["inputSchema"],
                    "annotations": d.get("annotations", {})})
    return out


STABILITY_RULE = ("稳定元素同一主版本内只加不删；未登记的元素一律为实验性——验证前允许调整，调整记入 interface/v1/CHANGELOG.md。"
                  "不碰适配器的平台约定经绊线测试后登记稳定；触碰 CAD 的元素要有 SolidWorks 或 Creo 真机证据才能升稳定。")


def _registry_data() -> dict[str, Any]:
    from importlib import resources

    import yaml

    text = resources.files("cadmcp.data").joinpath("interface_stability.yaml").read_text(encoding="utf-8")
    return yaml.safe_load(text) or {}


ELEMENT_KINDS = ("tool", "capability", "schema", "model", "sdk", "platform")


def stability_registry() -> list[str]:
    """稳定元素白名单（src/cadmcp/data/interface_stability.yaml 的 stable 列表）。"""
    stable = sorted(str(x) for x in _registry_data().get("stable", []))
    for e in stable:
        kind, _, rest = e.partition(":")
        if kind not in ELEMENT_KINDS or not rest:
            raise RuntimeError(f"稳定性登记写法不对：{e}（支持 {'/'.join(ELEMENT_KINDS)}:…）")
    return stable


def stability_tripwire() -> list[str]:
    """由绊线测试保证“不碰适配器”的稳定元素（登记表 tripwire 列表）；这些元素升稳定不需要真机证据。"""
    return sorted(str(x) for x in _registry_data().get("tripwire", []))


def describe() -> dict[str, Any]:
    from .adapters.base import CAPABILITIES

    missing = set(CAPABILITIES) - set(CAPABILITY_MEANINGS)
    if missing:
        raise RuntimeError(f"能力项缺少说明：{sorted(missing)}（补到 interface.CAPABILITY_MEANINGS）")
    from . import errors

    codes = {v for k, v in vars(errors).items() if k.isupper() and isinstance(v, str)}
    if codes - set(ERRORS):
        raise RuntimeError(f"错误码缺少说明：{sorted(codes - set(ERRORS))}（补到 interface.ERRORS）")
    stable = stability_registry()
    tools = tool_list()
    for t in tools:
        t["stability"] = "stable" if f"tool:{t['name']}" in stable else "experimental"
    return {"name": "cadmcp", "version": INTERFACE_VERSION, "units": UNITS, "envelope": ENVELOPE,
            "errors": [{"code": k, "meaning": v} for k, v in sorted(ERRORS.items())],
            "capabilities": [{"name": k, "meaning": CAPABILITY_MEANINGS[k]} for k in CAPABILITIES],
            "capability_levels": LEVELS, "tools": tools,
            "stability": {"default": "experimental", "rule": STABILITY_RULE, "stable": stable}, "schemas": spec_schemas(),
            "models": model_schemas(), "rest": rest_binding(),
            "sdk": sdk_binding()}


def sdk_binding() -> dict[str, Any]:
    """适配器 SDK（cadmcp.sdk）：第三方 CAD 接入的插件接口（真机验证前是实验性）。"""
    from . import sdk

    return sdk.describe()


def rest_binding() -> dict[str, Any]:
    """REST/HTTP 绑定：与 MCP 同一套工具和信封（gateway/rest.py）。"""
    from .gateway.rest import PREFIX, STATUS

    return {"base_path": PREFIX, "call": f"POST {PREFIX}/tools/{{name}}，请求体 = 工具入参",
            "read_only_get": f"GET {PREFIX}/tools/{{name}}?参数=值（只读工具）",
            "discovery": [f"GET {PREFIX}/tools", f"GET {PREFIX}/interface", f"GET {PREFIX}/openapi.json"],
            "auth": "Authorization: Bearer <令牌>（监听非本机地址时必须）", "status": dict(sorted(STATUS.items()))}


# ---------------- 兼容性检查 ----------------
def _resolve(schema: dict, root: dict) -> dict:
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 20:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = root.get("$defs", {}).get(name, {})
        seen += 1
    return schema


def _types(schema: dict, root: dict) -> set[str]:
    schema = _resolve(schema, root)
    if "anyOf" in schema or "oneOf" in schema:
        out = set()
        for s in schema.get("anyOf", schema.get("oneOf", [])):
            out |= _types(s, root)
        return out
    if "const" in schema:
        return {f"const:{json.dumps(schema['const'], ensure_ascii=False)}"}
    if "enum" in schema:
        return {f"const:{json.dumps(v, ensure_ascii=False)}" for v in schema["enum"]}
    t = schema.get("type")
    if isinstance(t, list):
        return set(t)
    return {t} if t else {"any"}


MAX_SCHEMA_DEPTH = 32  # _schema_breaks 递归上限（防 $ref 成环）；超过就不再往下比，测试核对真实 schema 没走到这一层


def _covers(stable: set[str] | None, elem: str) -> bool:
    """elem 是否被稳定集合覆盖。stable=None（旧快照无 stability 段）= 全部稳定。
    覆盖规则：精确匹配；tool:x 覆盖 tool:x#入参；schema:M.* / model:M.* 覆盖该模型全部字段；<类>:* 覆盖该类全部。"""
    if stable is None or elem in stable:
        return True
    kind, _, rest = elem.partition(":")
    if f"{kind}:*" in stable:
        return True
    if kind == "tool" and "#" in rest:
        return f"tool:{rest.split('#', 1)[0]}" in stable
    if kind in ("schema", "model") and "." in rest:
        return f"{kind}:{rest.split('.', 1)[0]}.*" in stable
    return False


def _any_stable(stable: set[str] | None, prefix: str) -> bool:
    """集合里是否有以 prefix 开头的稳定元素（含 <类>:* 通配）。"""
    return stable is None or any(e.startswith(prefix) or e == f"{prefix.split(':', 1)[0]}:*" for e in stable)


def _resolve_named(schema: dict, root: dict) -> tuple[dict, str | None]:
    name = None
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 20:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = root.get("$defs", {}).get(name, {})
        seen += 1
    return schema, name


def _schema_breaks(old: dict, new: dict, old_root: dict, new_root: dict, where: str, out: list[str], depth=0, *,
                   stable: set[str] | None = None, kind: str = "tool", owner: str = "", model: str | None = None,
                   live: bool = True, top: bool = True) -> None:
    """kind=tool：owner=工具名，稳定粒度 tool:<名> / tool:<名>#<入参>；kind=schema：owner=spec 模型名，
    递归时带上当前 $defs 名（model），粒度 schema:<模型>.<字段>；kind=plain：整段都按 live 判定。
    只有落在稳定元素上的改动才报。live = 当前位置是否稳定。"""
    if depth > MAX_SCHEMA_DEPTH:
        return
    old, oname = _resolve_named(old, old_root)
    new, _ = _resolve_named(new, new_root)
    if oname and kind == "schema":
        model = oname
    ot, nt = _types(old, old_root), _types(new, new_root)
    if "any" not in nt and live:
        # 旧版接受的取值，新版必须仍接受（枚举值/类型只增不减；integer 放宽为 number 算兼容）
        lost = {t for t in ot - nt if t != "any" and not (t == "integer" and "number" in nt)
                and not (t.startswith("const:") and _const_type(t) in nt)}
        if lost:
            out.append(f"{where}: 不再接受 {sorted(lost)}")
    sub = dict(stable=stable, kind=kind, owner=owner, model=model, live=live, top=False)
    # 联合：anyOf 与 oneOf 一起看（普通联合改成判别联合时 anyOf 会变成 oneOf）。
    # 具名分支（$ref → $defs 名）按名配对，并把 $ref 原样往下传，嵌套模型的字段才会按它自己的 $defs 名判定；
    # 按位置配对的话，联合里插入/删除一个分支就全部错位，删末尾分支还查不出来。
    o_alts = [*(old.get("anyOf") or []), *(old.get("oneOf") or [])]
    n_alts = [*(new.get("anyOf") or []), *(new.get("oneOf") or [])]
    if o_alts and n_alts:
        (o_named, o_rest), (n_named, n_rest) = _branches(o_alts), _branches(n_alts)
        for name, a in o_named.items():
            if name in n_named:
                _schema_breaks(a, n_named[name], old_root, new_root, f"{where}<{name}>", out, depth + 1, **sub)
            elif live or (kind == "schema" and _any_stable(stable, f"schema:{name}.")):
                out.append(f"{where}: 不再接受 {name}（分支被删除或 $defs 改名）")
        for i, (a, b) in enumerate(zip(o_rest, n_rest)):
            _schema_breaks(a, b, old_root, new_root, f"{where}<{i}>", out, depth + 1, **sub)
    # 可选化：旧版是对象、新版包进联合（Pydantic 的 Optional[对象]），原有字段和必填项仍按对象分支比
    for key in ("anyOf", "oneOf"):
        if not o_alts and old.get("type") == "object" and len(new.get(key, [])) == 2 and not (
                "properties" in new or "required" in new):
            arms = [_resolve(s, new_root) for s in new[key]]
            # A disjunction that keeps the original object verbatim accepts
            # every old instance. Still compare its nested references against
            # the new definitions. This argument does not hold for oneOf.
            if key == "anyOf" and set(new) <= {"anyOf", "title", "description"} and old in arms:
                new = arms[arms.index(old)]
                break
            if {arm.get("type") for arm in arms if isinstance(arm.get("type"), str)} == {"object", "null"}:
                new = next(arm for arm in arms if arm["type"] == "object")
                break
    op, np_ = old.get("properties", {}), new.get("properties", {})
    if op or np_:
        def child_live(name: str) -> bool:
            if kind == "tool":
                return _covers(stable, f"tool:{owner}#{name}") if top else live
            if kind == "schema":
                return _covers(stable, f"schema:{model or owner}.{name}")
            return live

        for name in op:
            cl = child_live(name)
            if name not in np_:
                if cl:
                    out.append(f"{where}.{name}: 字段被删除")
            else:
                _schema_breaks(op[name], np_[name], old_root, new_root, f"{where}.{name}", out, depth + 1,
                               **{**sub, "live": cl})
        if kind == "tool":
            req_live = live or (top and _any_stable(stable, f"tool:{owner}#"))
        elif kind == "schema":
            req_live = _any_stable(stable, f"schema:{model or owner}.")
        else:
            req_live = live
        if req_live:
            for name in set(new.get("required", [])) - set(old.get("required", [])):
                out.append(f"{where}.{name}: 新增必填字段")
    if "items" in old and "items" in new and isinstance(old["items"], dict) and isinstance(new["items"], dict):
        _schema_breaks(old["items"], new["items"], old_root, new_root, f"{where}[]", out, depth + 1, **sub)
    # 元组（prefixItems，如 [x, y]）各项与字典取值（additionalProperties）的类型也要比
    for i, (a, b) in enumerate(zip(old.get("prefixItems") or [], new.get("prefixItems") or [])):
        if isinstance(a, dict) and isinstance(b, dict):
            _schema_breaks(a, b, old_root, new_root, f"{where}[{i}]", out, depth + 1, **sub)
    oa, na = old.get("additionalProperties"), new.get("additionalProperties")
    if isinstance(oa, dict) and isinstance(na, dict):
        _schema_breaks(oa, na, old_root, new_root, f"{where}{{}}", out, depth + 1, **sub)


def _const_type(t: str) -> str:
    v = json.loads(t[6:])
    return {bool: "boolean", int: "integer", float: "number", str: "string"}.get(type(v), "any")


def _branches(items: list) -> tuple[dict[str, dict], list[dict]]:
    """anyOf/oneOf 的分支拆成（具名：$defs 名 → 原 $ref 分支，其余：按出现顺序）。"""
    named: dict[str, dict] = {}
    rest: list[dict] = []
    for s in items:
        if isinstance(s, dict) and "$ref" in s:
            named[s["$ref"].rsplit("/", 1)[-1]] = s
        elif isinstance(s, dict):
            rest.append(s)
    return named, rest


def breaking_changes(old: dict, new: dict) -> list[str]:
    """new 相对 old 的不兼容改动；空列表 = 向后兼容。

    稳定性从**旧快照**读：旧快照没有 stability 段 = 全部稳定；只对稳定元素报不兼容，实验性元素的改/删放行；
    稳定元素降回实验性也算不兼容。元素写法见 interface_stability.yaml。"""
    out: list[str] = []
    stable: set[str] | None = set(old["stability"]["stable"]) if old.get("stability") else None
    if stable is not None:
        new_stable = set(new.get("stability", {}).get("stable", []))
        out += [f"稳定元素 {e} 被降回实验性或移出登记表" for e in sorted(stable) if not _covers(new_stable, e)]
    cov = lambda e: _covers(stable, e)  # noqa: E731
    if cov("platform:units"):
        for k, v in old.get("units", {}).items():
            if new.get("units", {}).get(k) != v:
                out.append(f"单位 {k} 由 {v} 改为 {new.get('units', {}).get(k)}")
    if cov("platform:envelope") and old.get("envelope"):
        for k, sch in old["envelope"].items():
            _schema_breaks(sch, new.get("envelope", {}).get(k, {}), sch, new.get("envelope", {}).get(k, {}),
                           f"envelope.{k}", out, kind="plain")
    old_tools = {t["name"]: t for t in old["tools"]}
    new_tools = {t["name"]: t for t in new["tools"]}
    for name, t in old_tools.items():
        tool_live = cov(f"tool:{name}")
        if name not in new_tools:
            if tool_live or _any_stable(stable, f"tool:{name}#"):
                out.append(f"工具 {name} 被删除")
            continue
        n = new_tools[name]
        _schema_breaks(t["input_schema"], n["input_schema"], t["input_schema"], n["input_schema"], name, out,
                       stable=stable, kind="tool", owner=name, live=tool_live)
        if tool_live:
            if t["annotations"].get("readOnlyHint") and not n["annotations"].get("readOnlyHint"):
                out.append(f"工具 {name} 由只读变为写入")
            if not t["annotations"].get("destructiveHint") and n["annotations"].get("destructiveHint"):
                out.append(f"工具 {name} 变为破坏性操作")
    if cov("platform:errors"):
        gone = {e["code"] for e in old["errors"]} - {e["code"] for e in new["errors"]}
        out += [f"errors {g} 被删除" for g in sorted(gone)]
    gone = {e["name"] for e in old["capabilities"]} - {e["name"] for e in new["capabilities"]}
    out += [f"capabilities {g} 被删除" for g in sorted(gone) if cov(f"capability:{g}")]
    for name, schema in old.get("models", {}).items():
        if name not in new.get("models", {}):
            if _any_stable(stable, f"model:{name}."):
                out.append(f"返回模型 {name} 被删除")
        else:
            new_schema = new["models"][name]
            for field in schema.get("properties", {}):
                if field not in new_schema.get("properties", {}) and cov(f"model:{name}.{field}"):
                    out.append(f"返回模型 {name}.{field} 被删除")
    if (old_rest := old.get("rest")) and cov("platform:rest"):
        new_rest = new.get("rest") or {}
        if new_rest.get("base_path") != old_rest["base_path"]:
            out.append(f"REST 路径 {old_rest['base_path']} 被改为 {new_rest.get('base_path')}")
        for code, st in old_rest.get("status", {}).items():
            if new_rest.get("status", {}).get(code) != st:
                out.append(f"REST 错误码 {code} 的状态码由 {st} 改为 {new_rest.get('status', {}).get(code)}")
    if old_sdk := old.get("sdk"):
        new_sdk = new.get("sdk") or {}
        if cov("sdk:*") or stable is None:
            if new_sdk.get("entry_point_group") != old_sdk["entry_point_group"]:
                out.append(f"SDK 入口点组 {old_sdk['entry_point_group']} 被改为 {new_sdk.get('entry_point_group')}")
            out += [f"SDK 导出 {n} 被删除" for n in sorted(set(old_sdk["exports"]) - set(new_sdk.get("exports", [])))]
        if _any_stable(stable, "sdk:"):
            # 新增必需方法 = 已有第三方适配器无法实例化
            out += [f"SDK 新增必需方法 {n}（已有适配器会失效，应提供默认实现做成可选方法）"
                    for n in sorted(set(new_sdk.get("required_methods", {})) - set(old_sdk["required_methods"]))]
        for n, sig in old_sdk["required_methods"].items():
            if cov(f"sdk:{n}") and n in new_sdk.get("required_methods", {}) and new_sdk["required_methods"][n] != sig:
                out.append(f"SDK 必需方法 {n} 签名由 {sig} 改为 {new_sdk['required_methods'][n]}")
        for n, sig in old_sdk.get("optional_methods", {}).items():
            got = new_sdk.get("optional_methods", {}).get(n)
            if got is not None and got != sig and cov(f"sdk:{n}"):
                out.append(f"SDK 可选方法 {n} 签名由 {sig} 改为 {got}")
    for name, schema in old["schemas"].items():
        if name not in new["schemas"]:
            if _any_stable(stable, f"schema:{name}."):
                out.append(f"spec {name} 被删除")
        else:
            _schema_breaks(schema, new["schemas"][name], schema, new["schemas"][name], name, out,
                           stable=stable, kind="schema", owner=name, model=name, live=_any_stable(stable, f"schema:{name}."))
    return out


EVIDENCE_CADS = ("solidworks", "creo")  # 只认这两个 CAD 的真机证据（其余适配器已冻结）


def evidence_elements(ev: Any) -> set[str]:
    """一份证据覆盖的元素；证据不合格返回空集。合格 = 来自 SolidWorks 或 Creo 真机、带 commit（提交哈希开头）。

    `adapter` 写 CAD 名（solidworks / creo），也可以直接放 scripts/win/verify_interface.py 报告里的 adapter.info()
    （{"cad": ..., "adapter": ...}；其中 adapter=mock 是模拟目标——它的 cad 也叫 solidworks/creo——不算）。
    `elements` 里的 <类>:* 整类通配不算数：一次真机运行验证不了一整类，要逐个列。"""
    if not isinstance(ev, dict) or not re.match(r"[0-9a-f]{7,40}\b", str(ev.get("commit") or "").strip().lower()):
        return set()
    cad = ev.get("adapter")
    if isinstance(cad, dict):
        if str(cad.get("adapter", "")).strip().lower() == "mock":
            return set()
        cad = cad.get("cad")
    if str(cad or "").strip().lower() not in EVIDENCE_CADS:
        return set()
    elements = ev.get("elements")
    return {str(e) for e in elements if not str(e).endswith(":*")} if isinstance(elements, list) else set()


def missing_evidence(stable: list[str], tripwire: list[str], evidence_dir: Path) -> list[str]:
    """登记为稳定、又不在 tripwire 名单（且不是 platform:*）的元素，必须有真机证据：
    evidence_dir/*.json 里有一份合格证据（见 evidence_elements），其 `elements` 含该元素
    （tool:x 覆盖 tool:x#入参，schema:M.* 覆盖 M 的字段）。"""
    covered: set[str] = set()
    for f in sorted(Path(evidence_dir).glob("*.json")) if Path(evidence_dir).is_dir() else []:
        try:
            covered |= evidence_elements(json.loads(f.read_text(encoding="utf-8")))
        except ValueError:
            continue
    exempt = {e for e in tripwire if e.startswith("tool:") and "#" not in e and "*" not in e}  # 绊线只测整个工具
    return [e for e in stable if not e.startswith("platform:") and not _covers(exempt, e) and not _covers(covered, e)]


def _bump(version: str) -> tuple[int, int, int]:
    major, minor, patch = (int(x) for x in version.split("."))
    return major, minor, patch


def export(out_dir: Path) -> dict[str, Any]:
    """写 interface/v<主版本>/interface.json；与已有快照比较：不兼容须升主版本，有新增须升次版本。"""
    current = describe()
    major = _bump(INTERFACE_VERSION)[0]
    target = Path(out_dir) / f"v{major}" / "interface.json"
    result = {"file": str(target), "version": INTERFACE_VERSION, "breaking": [], "changed": False}
    if lacking := missing_evidence(current["stability"]["stable"], stability_tripwire(), target.parent / "evidence"):
        raise ValueError("以下元素登记为稳定，但 interface/v%d/evidence/ 下没有合格真机证据"
                         "（elements 含该元素、adapter 是 solidworks 或 creo 真机而不是 mock、带 commit）：\n  " % major
                         + "\n  ".join(lacking))
    if target.is_file():
        old = json.loads(target.read_text(encoding="utf-8"))
        result["breaking"] = breaking_changes(old, current)
        if result["breaking"]:
            raise ValueError("与已发布的 v%d 不兼容，必须升主版本：\n  " % major + "\n  ".join(result["breaking"]))
        # 内容有变（新增，或实验性元素的修改/删除）必须升“次”版本；只升修订号不算
        if _strip(old) != _strip(current) and _bump(old["version"])[:2] >= _bump(INTERFACE_VERSION)[:2]:
            raise ValueError(f"接口内容有变化（新增，或实验性元素被修改/删除），请先把 INTERFACE_VERSION 从 {old['version']} "
                             f"升次版本号，并在 interface/v{major}/CHANGELOG.md 记一条")
        result["changed"] = old != current
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(current, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    schemas = target.parent / "schemas"
    schemas.mkdir(exist_ok=True)
    from .gateway.rest import openapi

    (target.parent / "openapi.json").write_text(json.dumps(openapi(current), ensure_ascii=False, indent=1, sort_keys=True)
                                                + "\n", encoding="utf-8")
    for name, schema in {**current["schemas"], **current["models"]}.items():
        (schemas / f"{name}.json").write_text(json.dumps(schema, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                                              encoding="utf-8")
    return result


def _strip(d: dict) -> dict:
    """比较“内容是否有变化”时忽略版本号和说明文字。
    只丢值是字符串的 description/meaning/title（说明文字）；名叫 title、description 的字段（值是 schema）要留着比，
    否则 PartSpec.title、cad_change_commit 的 description 入参被改/删时看不出内容变了。"""
    d = json.loads(json.dumps(d))
    d.pop("version", None)

    def walk(x):
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items()
                    if not (k in ("description", "meaning", "title") and isinstance(v, str))}
        if isinstance(x, list):
            return [walk(v) for v in x]
        return x
    return walk(d)
