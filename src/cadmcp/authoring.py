"""Generate and check a work-order submission using a tool-free model completion."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from .acceptance_case import CommercialSubmission, WORK_ORDER_PAD_COUNTS
from .errors import CadError


SYSTEM_PROMPT = """你编写机械设计规格。根据工单返回一个符合提供的 JSON Schema 的完整 JSON 对象。
使用工单指定的初始尺寸，保留用来改参的表达式。显式填写 base.type、profile.shape 和 feature。
驱动参数的初值登记在 parameters，使用它的字段必须填参数名字符串。例如有 parameters={"Travel":15} 时，受控位移写作 [0,0,"Travel"]。
工单中板厚参数用于 plate.base.thickness，轴首段参数用于 shaft.base.steps[0].length，垫块高度位置参数用于 pad 组件偏移的第三项。
普通通孔用 type="simple"，直径填 size。轴的同轴通孔写入 base.bores。
装配有两个组件定义，先写 base 引用 plate，后写 pad 引用 pad。source 的 part: 后面是前面对应零件的 name。base 省略 place，pad 的 place.to 为 base.CS_Origin，place.offset 为 [0,0,"Seat"]。使用两个垫块时，在同一个 pad 组件上写 array，step 第一项为工单的 X 节距。使用一个垫块时省略 array。
图纸的 model 填相应模型名，文件名由平台生成。第一角投影、自动尺寸、孔标注、公差偏差、明细表与序号采用平台默认值。轴的全长纵剖使用 broken_view=false，平台会自动规划纵剖。只有 Solid Edge 总装图需要按工单填写 sections。
如果收到校核失败信息，保留已满足工单的字段，返回修正后的完整 JSON 对象。"""

CAD_NAMES = {"solidworks": "SolidWorks", "creo": "Creo", "inventor": "Autodesk Inventor",
             "nx": "Siemens NX", "solidedge": "Solid Edge"}


def _json(data):
    return json.dumps(data, ensure_ascii=False, indent=2)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _endpoint(base_url):
    url = urlsplit(base_url)
    if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("Model URL must be an HTTP(S) API base URL without credentials, query, or fragment")
    return base_url.rstrip("/") + "/chat/completions"


def _object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _tuple_schema(*items):
    return {"type": "array", "prefixItems": list(items), "minItems": len(items), "maxItems": len(items)}


def _assembly_schema(definitions, pad_count):
    part_source = {"type": "string", "pattern": "^part:[A-Za-z0-9][A-Za-z0-9_-]{0,30}$"}
    definitions["BaseComponentSpec"] = _object_schema({
        "id": {"const": "base"},
        "source": {**part_source, "description": "part: 后接 plate.name"},
    })
    pad = {
        "id": {"const": "pad"},
        "source": {**part_source, "description": "part: 后接 pad.name"},
        "place": _object_schema({
            "to": {"const": "base.CS_Origin"},
            "offset": _tuple_schema({"const": 0}, {"const": 0}, {"const": "Seat"}),
        }),
    }
    if pad_count > 1:
        pad["array"] = _object_schema({
            "count": {"const": pad_count},
            "step": _tuple_schema({"type": "number", "description": "从工单取得 X 方向的阵列节距，单位 mm"},
                                  {"const": 0}, {"const": 0}),
        })
    definitions["PadComponentSpec"] = _object_schema(pad)
    assembly = definitions["AssemblySpec"]["properties"]
    assembly["parameters"] = _object_schema({"Seat": {"type": "number", "description": "工单的初始 Z 位移，单位 mm"}})
    assembly["components"] = _tuple_schema({"$ref": "#/$defs/BaseComponentSpec"}, {"$ref": "#/$defs/PadComponentSpec"})


def _work_order_schema(cad):
    """Present the unchanged IR fields used to express this work order."""
    schema = CommercialSubmission.model_json_schema()
    definitions = schema["$defs"]
    fields = {
        "FixtureDrawings": definitions["FixtureDrawings"]["properties"],
        "PartSpec": ("name", "part_no", "title", "material", "surface_treatment", "parameters", "base", "features"),
        "ExtrudeBase": ("type", "profile", "thickness"),
        "Rect": ("shape", "width", "height", "center"),
        "Hole": ("feature", "name", "face", "type", "size", "positions"),
        "ShaftBase": ("type", "steps", "bores"),
        "ShaftStep": ("length", "diameter"),
        "ShaftBore": ("diameter", "tolerance"),
        "AssemblySpec": ("name", "part_no", "title", "parameters", "components"),
        "DrawingSpec": ("model", "title_block"),
    }
    schema["$defs"] = {name: {**definitions[name],
                              "properties": {key: definitions[name]["properties"][key] for key in keys}}
                       for name, keys in fields.items()}
    selected = schema["$defs"]
    _assembly_schema(selected, WORK_ORDER_PAD_COUNTS[cad])
    extrude = selected["ExtrudeBase"]
    extrude["properties"]["profile"] = {"$ref": "#/$defs/Rect"}
    selected["PlateBase"] = {**extrude, "properties": {
        **extrude["properties"], "thickness": {"type": "string", "const": "Thickness"}},
        "required": [*extrude["required"], "type"],
    }
    step = selected["ShaftStep"]
    selected["DrivenShaftStep"] = {**step, "properties": {
        **step["properties"], "length": {"type": "string", "const": "SeatLength"}},
    }
    step["properties"]["length"] = {"type": "number", "description": "本轴段的固定长度，单位 mm"}
    selected["ShaftBase"]["properties"]["steps"] = _tuple_schema(
        {"$ref": "#/$defs/DrivenShaftStep"}, {"$ref": "#/$defs/ShaftStep"}, {"$ref": "#/$defs/ShaftStep"})
    part = selected.pop("PartSpec")
    for role, base, extra in (("plate", "PlateBase", ("parameters", "features")),
                              ("pad", "ExtrudeBase", ()), ("shaft", "ShaftBase", ("parameters",))):
        properties = {key: value for key, value in part["properties"].items() if key != "features"}
        properties["base"] = {"$ref": f"#/$defs/{base}"}
        if role == "plate":
            properties["features"] = {"type": "array", "items": {"$ref": "#/$defs/Hole"}}
        control = {"plate": ("Thickness", 8), "shaft": ("SeatLength", 20)}.get(role)
        if control:
            driver, initial = control
            properties["parameters"] = _object_schema({
                driver: {"type": "number", "const": initial, "description": "工单中的初始值，单位 mm"},
            })
        name = f"{role.capitalize()}Spec"
        selected[name] = {**part, "properties": properties, "required": [*part["required"], "surface_treatment", *extra]}
        schema["properties"][role] = {"$ref": f"#/$defs/{name}"}
    for name, keys in (("ExtrudeBase", ("type",)), ("Rect", ("shape",)), ("ShaftBase", ("type", "bores")),
                       ("Hole", ("feature", "positions")), ("ShaftBore", ("tolerance",)),
                       ("AssemblySpec", ("parameters",)), ("DrawingSpec", ("title_block",))):
        selected[name]["required"] = [*selected[name]["required"], *keys]
    drawing = selected["DrawingSpec"]
    drawing["properties"]["title_block"] = {
        "type": "object", "properties": {"designer": {"type": "string"}},
        "required": ["designer"], "additionalProperties": False,
    }
    selected["ShaftDrawingSpec"] = {**drawing, "properties": {
        **drawing["properties"], "broken_view": {"type": "boolean", "const": False}},
        "required": [*drawing["required"], "broken_view"]}
    selected["FixtureDrawings"]["properties"]["shaft"] = {"$ref": "#/$defs/ShaftDrawingSpec"}
    if cad == "solidedge":
        selected["SectionSpec"] = _object_schema({
            "kind": {"const": "full"},
            "view": {"const": "front"},
            "at": _tuple_schema({"type": "number", "description": "从工单取得剖切面 Y 坐标，单位 mm"}),
            "label": {"const": "B"},
        })
        selected["AssemblyDrawingSpec"] = {**drawing, "properties": {
            **drawing["properties"], "sections": {"type": "array", "items": {"$ref": "#/$defs/SectionSpec"},
                                                 "minItems": 1, "maxItems": 1}},
            "required": [*drawing["required"], "sections"]}
        selected["FixtureDrawings"]["properties"]["assembly"] = {"$ref": "#/$defs/AssemblyDrawingSpec"}
    return schema


def _messages(brief, cad, schema):
    requirements = brief.split("\n## 提交规格", 1)[0].strip()
    guide = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    return [
        {"role": "system", "content": f"{SYSTEM_PROMPT}\n\n提交格式 JSON Schema\n{guide}"},
        {"role": "user", "content": f"目标 CAD 为 {CAD_NAMES[cad]}，本次使用 {WORK_ORDER_PAD_COUNTS[cad]} 个垫块。\n\n{requirements}\n\n"
         "现在把工单编写成规格实例，输出一个 JSON 对象。顶层字段为 plate、pad、assembly、shaft、drawings。\n"
         "绘制四张工程图，drawings 中分别填写这四个角色的图纸规格。只填写生成本工单所需的字段。"},
    ]


def _feedback(text, cad):
    try:
        submission = CommercialSubmission.model_validate_json(text)
        submission.check_work_order(WORK_ORDER_PAD_COUNTS[cad], cad=cad)
    except ValidationError as exc:
        return _json([{"field": ".".join(map(str, err["loc"])) or "submission", "message": err["msg"]}
                      for err in exc.errors(include_url=False, include_context=False, include_input=False)[:8]])
    except (CadError, ValueError) as exc:
        return str(exc)
    return None


def _response(client, endpoint, model, key, messages, response_format):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        reply = client.post(endpoint, headers=headers, json={
            "model": model, "messages": messages, "response_format": response_format,
            "max_completion_tokens": 5000,
        })
        reply.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"Model endpoint returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise RuntimeError(f"Unable to reach or complete model request ({type(exc).__name__})") from exc
    try:
        body = reply.json()
        choice = body["choices"][0]
        message = choice["message"]
        text = message.get("content")
        if text is not None and not isinstance(text, str):
            raise ValueError
        return body, choice.get("finish_reason"), message.get("refusal"), text or ""
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise RuntimeError("Model endpoint returned an invalid chat completion") from exc


def author_submission(brief: str, *, cad: str, model: str, base_url: str, output: Path, client: httpx.Client,
                      api_key: str | None = None, attempts: int = 3, json_schema: bool = False) -> dict:
    """Keep each original draft and only promote a submission that passes the work order."""
    endpoint = _endpoint(base_url)
    if cad not in WORK_ORDER_PAD_COUNTS or not model.strip() or attempts < 1:
        raise ValueError("A supported CAD target, model name, and positive attempt count are required")
    schema = _work_order_schema(cad)
    base = _messages(brief, cad, schema)
    if json_schema:
        response_format = {"type": "json_schema", "json_schema": {"name": "commercial_submission", "schema": schema}}
    else:
        response_format = {"type": "json_object"}
    output.mkdir(parents=True, exist_ok=False)
    prompt_file = output / "author-prompt.json"
    prompt_bytes = _json(base).encode("utf-8")
    prompt_file.write_bytes(prompt_bytes)
    report = {"cad": cad, "requested_model": model, "endpoint": endpoint, "attempts": [], "response_format": response_format["type"],
              "prompt": {"file": prompt_file.name, "sha256": _digest(prompt_bytes)},
              "brief_sha256": _digest(brief.encode("utf-8")), "status": "failed"}
    started = time.monotonic()
    messages = base
    try:
        for index in range(1, attempts + 1):
            attempt = {"number": index}
            report["attempts"].append(attempt)
            try:
                reply, finish, refusal, text = _response(client, endpoint, model, api_key, messages, response_format)
            except RuntimeError as exc:
                attempt.update(status="request_failed", feedback=str(exc))
                break
            raw = text.encode("utf-8")
            draft = output / f"attempt-{index:02d}.txt"
            draft.write_bytes(raw)
            usage = reply.get("usage")
            if not isinstance(usage, dict):
                usage = {}
            attempt.update(file=draft.name, sha256=_digest(raw), response_id=reply.get("id"),
                           model=reply.get("model"), finish_reason=finish,
                           usage={key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                                  if isinstance(usage.get(key), int)})
            if refusal:
                attempt.update(status="refused", feedback="Model refused the work order")
                break
            if finish == "length":
                feedback = "模型回复超出长度限制。请省略可选字段，返回简洁而完整的 JSON。"
            else:
                feedback = _feedback(text, cad)
            if feedback is None:
                submission = output / "submission.json"
                submission.write_bytes(raw)
                attempt["status"] = "accepted"
                report.update(status="accepted", submission={"file": submission.name, "sha256": _digest(raw)})
                break
            attempt.update(status="validation_failed", feedback=feedback)
            messages = [*base, {"role": "assistant", "content": text},
                        {"role": "user", "content": f"校核失败。请修正以下问题并重新提交完整 JSON。\n{feedback}"}]
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        if report["attempts"]:
            report["attempts"][-1].setdefault("status", "interrupted")
    finally:
        report["first_pass"] = report["status"] == "accepted" and len(report["attempts"]) == 1
        report["rework_attempts"] = max(0, len(report["attempts"]) - 1)
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        (output / "authoring.json").write_text(_json(report) + "\n", encoding="utf-8")
    return report


def verify_authoring_evidence(directory: Path, brief: str) -> tuple[CommercialSubmission, dict, dict[str, bytes]]:
    """Read the exact accepted model output and the work-order evidence that accompanied it."""
    root = directory.resolve()
    files: dict[str, bytes] = {}

    def read(name):
        path = root / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Missing or redirected authoring evidence: {name}")
        files[name] = path.read_bytes()
        return files[name]

    def recorded(row, name):
        data = read(name)
        if row["file"] != name or row["sha256"] != _digest(data):
            raise ValueError(f"Authoring evidence checksum differs for {name}")
        return data

    try:
        report = json.loads(read("authoring.json"))
        cad, attempts = report["cad"], report["attempts"]
        requested_model = report["requested_model"]
        if (report["status"] != "accepted" or cad not in WORK_ORDER_PAD_COUNTS or not isinstance(attempts, list) or not attempts
                or not isinstance(requested_model, str) or not requested_model.strip()):
            raise ValueError("Authoring evidence has no accepted commercial CAD submission")
        if report["first_pass"] is not (len(attempts) == 1) or report["rework_attempts"] != len(attempts) - 1:
            raise ValueError("Authoring evidence has inconsistent attempt counts")
        prompt = json.loads(recorded(report["prompt"], "author-prompt.json"))
        if report["brief_sha256"] != _digest(brief.encode("utf-8")) or prompt != _messages(brief, cad, _work_order_schema(cad)):
            raise ValueError("Authoring prompt does not match the current commercial work order and CAD target")
        for index, attempt in enumerate(attempts, 1):
            expected_status = "accepted" if index == len(attempts) else "validation_failed"
            if attempt["number"] != index or attempt["status"] != expected_status:
                raise ValueError(f"Invalid authoring status or sequence for attempt {index}")
            recorded(attempt, f"attempt-{index:02d}.txt")
        submission = recorded(report["submission"], "submission.json")
        if submission != files[f"attempt-{len(attempts):02d}.txt"] or attempts[-1]["finish_reason"] == "length":
            raise ValueError("The submitted specification differs from the accepted model output")
        spec = CommercialSubmission.model_validate_json(submission)
        spec.check_work_order(WORK_ORDER_PAD_COUNTS[cad], cad=cad)
    except (OSError, TypeError, KeyError, AttributeError, ValueError, CadError) as exc:
        raise ValueError(f"Cannot verify authoring evidence at {root}: {exc}") from exc
    return spec, report, files
