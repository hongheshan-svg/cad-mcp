"""标准接口 v1：当前代码必须与已发布快照兼容；有新增时快照要同步（cadmcp interface export）。"""
import copy
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from design_flow import NO_PACKS

from cadmcp import interface

SNAPSHOT = Path(__file__).resolve().parents[1] / "interface" / "v1" / "interface.json"


@pytest.fixture(scope="module")
def current():
    return interface.describe()


@pytest.fixture(scope="module")
def published():
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def test_current_is_backward_compatible_with_published_v1(current, published):
    assert interface.breaking_changes(published, current) == []


# 虚构的项目包：只多注册一个工具
EXAMPLE_PACK = """
from cadmcp.projects import ProjectPack

def register(server):
    @server.mcp.tool(annotations={"readOnlyHint": True})
    def cad_example_pack_tool() -> dict:
        return {}

PACK = ProjectPack(name="example", register=register)
"""
WITH_EXAMPLE_PACK = """
import importlib.metadata, sys
sys.path.insert(0, sys.argv[1])
_real = importlib.metadata.entry_points
_pack = importlib.metadata.EntryPoint("example", "cadmcp_example:PACK", "cadmcp.projects")
importlib.metadata.entry_points = lambda **kw: [_pack] if kw.get("group") == "cadmcp.projects" else _real(**kw)
"""


def described(preamble, *args):
    code = preamble + "\nimport json\nfrom cadmcp import interface\nprint(json.dumps(interface.describe()))"
    done = subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, encoding="utf-8",
                          check=True, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    return json.loads(done.stdout)


def test_without_project_packs_only_their_tools_are_missing(published, tmp_path):
    """发布的快照不含任何项目包内容：没装时与快照一致，装了包只多出它注册的工具。"""
    (tmp_path / "cadmcp_example.py").write_text(EXAMPLE_PACK, encoding="utf-8")
    without = described(NO_PACKS)
    assert interface.breaking_changes(published, without) == []
    assert {t["name"] for t in without["tools"]} == {t["name"] for t in published["tools"]}
    with_pack = described(WITH_EXAMPLE_PACK, str(tmp_path))
    breaks = interface.breaking_changes(_all_stable(with_pack), without)  # 按全部稳定比，才看得出差在哪
    assert [re.search(r"cad_\w+", line)[0] for line in breaks] == ["cad_example_pack_tool"]
    assert all("被删除" in line for line in breaks)


def test_object_alternative_preserves_original_and_checks_definitions():
    old = {"type": "object", "properties": {"size": {"$ref": "#/$defs/Size"}}}
    root = {"$defs": {"Size": {"type": "number"}}}
    arms = [{"type": "object", "properties": {"other": {"type": "string"}}}, old]
    issues = []
    interface._schema_breaks(old, {"anyOf": arms}, root, root, "item", issues)
    assert not issues
    changed = {"$defs": {"Size": {"type": "string"}}}
    interface._schema_breaks(old, {"anyOf": arms}, root, changed, "item", issues)
    assert issues and "item.size" in issues[0]
    issues.clear()
    interface._schema_breaks(old, {"oneOf": arms}, root, root, "item", issues)
    assert issues


def test_nullable_object_still_checks_its_nested_contract():
    old = {"type": "object", "properties": {"height": {"type": "number"}}}
    new = {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/Space"}]}
    space = copy.deepcopy(old)
    errors = []
    root = {"$defs": {"Space": space}}
    interface._schema_breaks(old, new, {}, root, "side", errors)
    assert not errors
    space.update(properties={"width": {"type": "number"}}, required=["width"])
    interface._schema_breaks(old, new, {}, root, "side", errors)
    assert errors == ["side.height: 字段被删除", "side.width: 新增必填字段"]


def test_snapshot_is_up_to_date(current, published):
    assert published["version"] == interface.INTERFACE_VERSION
    current, published = copy.deepcopy(current), copy.deepcopy(published)
    # MCP versions differ in whether multiline docstrings retain source indentation.
    for description in (current, published):
        for tool in description["tools"]:
            tool["description"] = inspect.cleandoc(tool["description"])
    assert json.loads(json.dumps(current, sort_keys=True)) == published, \
        "接口有改动：升 INTERFACE_VERSION 次版本号后运行 `uv run cadmcp interface export` 并提交 interface/"


def _committed_snapshot():
    """git HEAD 里的快照；没有 git、HEAD 里还没有这个文件或读不出来时返回 None。"""
    import subprocess

    root = SNAPSHOT.parents[2]
    try:
        r = subprocess.run(["git", "show", f"HEAD:{SNAPSHOT.relative_to(root).as_posix()}"], cwd=root,
                           capture_output=True, timeout=30, check=False)
        return json.loads(r.stdout.decode("utf-8")) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def test_current_is_compatible_with_committed_snapshot(current):
    """对照 git HEAD 里的快照再比一遍：工作区的快照文件可以被手改、或删掉重新导出来绕过门禁，HEAD 里的改不了。"""
    committed = _committed_snapshot()
    if committed is None or committed["version"].split(".")[0] != interface.INTERFACE_VERSION.split(".")[0]:
        pytest.skip("没有可比的已提交快照")
    assert interface.breaking_changes(committed, current) == []
    if interface._strip(committed) != interface._strip(current):
        assert interface._bump(interface.INTERFACE_VERSION)[:2] > interface._bump(committed["version"])[:2], \
            f"接口内容相对已提交的 {committed['version']} 有变化，要升次版本并记 CHANGELOG"


def test_interface_covers_tools_errors_and_capabilities(current):
    names = {t["name"] for t in current["tools"]}
    assert {"cad_build_part", "cad_build_drawing", "cad_get_interface", "cad_find_similar"} <= names
    assert all(t["annotations"] for t in current["tools"])
    assert {"PartSpec", "AssemblySpec", "DrawingSpec"} == set(current["schemas"])
    assert "SPEC_INVALID" in {e["code"] for e in current["errors"]}
    assert current["units"]["length"] == "mm"


def _all_stable(d):
    d = copy.deepcopy(d)
    d.pop("stability", None)
    return d


def _tool(d, name):
    return next(t for t in d["tools"] if t["name"] == name)


@pytest.mark.parametrize("mutate, expect", [
    (lambda d: d["tools"].pop(0), "被删除"),
    (lambda d: _tool(d, "cad_export")["input_schema"]["required"].append("background"), "新增必填字段"),
    (lambda d: _tool(d, "cad_export")["input_schema"]["properties"].pop("background"), "字段被删除"),
    (lambda d: _tool(d, "cad_export")["input_schema"]["properties"]["format"].update(enum=["step", "pdf"]), "不再接受"),
    (lambda d: _tool(d, "cad_get_model")["annotations"].update(readOnlyHint=False), "由只读变为写入"),
    (lambda d: d["errors"].pop(), "被删除"),
    (lambda d: d["schemas"]["DrawingSpec"]["properties"]["sheet"].update(enum=["A3"]), "不再接受"),
    (lambda d: d["schemas"]["DrawingSpec"]["properties"]["general_tolerance"].update(type="integer"), "不再接受"),
    (lambda d: d["rest"]["status"].update(SPEC_INVALID=400), "状态码"),
    (lambda d: d["rest"].update(base_path="/api"), "REST 路径"),
    (lambda d: d["sdk"]["required_methods"].update(new_hook="(self)"), "新增必需方法"),
    (lambda d: d["sdk"]["exports"].remove("CadAdapter"), "SDK 导出"),
    (lambda d: d["sdk"]["required_methods"].update(export="(self, path)"), "签名"),
])
def test_breaking_changes_are_detected(current, mutate, expect):
    """夹具：旧快照无 stability 段 = 全部稳定。"""
    old = _all_stable(current)
    new = copy.deepcopy(old)
    mutate(new)
    breaks = interface.breaking_changes(old, new)
    assert any(expect in b for b in breaks), breaks


def test_additions_are_compatible(current):
    new = copy.deepcopy(_all_stable(current))
    current = _all_stable(current)
    new["tools"].append({"name": "cad_new", "description": "", "input_schema": {"type": "object", "properties": {}},
                         "annotations": {"readOnlyHint": True}})
    _tool(new, "cad_export")["input_schema"]["properties"]["dpi"] = {"type": "integer", "default": 300}
    _tool(new, "cad_export")["input_schema"]["properties"]["format"]["enum"].append("iges")
    new["errors"].append({"code": "NEW_CODE", "meaning": ""})
    assert interface.breaking_changes(current, new) == []


def test_export_refuses_breaks_and_unbumped_additions(tmp_path, current, monkeypatch):
    interface.export(tmp_path)
    snap = tmp_path / "v1" / "interface.json"
    old = json.loads(snap.read_text(encoding="utf-8"))
    old["tools"].append({"name": "cad_removed", "description": "", "input_schema": {"type": "object"}, "annotations": {}})
    old["stability"]["stable"].append("tool:cad_removed")  # 稳定工具被删才是不兼容
    snap.write_text(json.dumps(old), encoding="utf-8")
    with pytest.raises(ValueError, match="主版本"):
        interface.export(tmp_path)
    old["tools"] = [t for t in old["tools"] if t["name"] not in ("cad_removed", "cad_find_similar")]
    old["stability"]["stable"].remove("tool:cad_removed")
    snap.write_text(json.dumps(old), encoding="utf-8")
    with pytest.raises(ValueError, match="次版本"):
        interface.export(tmp_path)
    major, minor, _ = interface.INTERFACE_VERSION.split(".")
    monkeypatch.setattr(interface, "INTERFACE_VERSION", f"{major}.{int(minor) + 1}.0")
    assert interface.export(tmp_path)["changed"]


def test_mcp_tool_returns_interface():
    from cadmcp.gateway.server import cad_get_interface

    r = cad_get_interface()
    assert r["ok"] and r["version"] == interface.INTERFACE_VERSION and "cad_build_part" in r["tools"]
    assert "schemas" in cad_get_interface(full=True)


# ---------------- 稳定性登记 ----------------
def test_every_tool_has_stability_classification(current):
    assert len(current["tools"]) >= 41
    assert all(t["stability"] in ("stable", "experimental") for t in current["tools"])
    stable = set(current["stability"]["stable"])
    assert {t["name"] for t in current["tools"] if t["stability"] == "stable"} == \
        {e[5:] for e in stable if e.startswith("tool:") and "#" not in e}
    assert set(interface.stability_tripwire()) <= stable
    assert current["stability"]["default"] == "experimental"
    # 登记表里不能有拼错/已删除的元素（登记了一个不存在的元素 = 以为受保护、其实什么都没保护）
    assert [e for e in stable if not _exists(current, e)] == []


def _exists(d, element) -> bool:
    """登记的元素在接口里是否真的存在。"""
    kind, _, rest = element.partition(":")
    if kind == "platform":
        return rest in ("envelope", "units", "errors", "rest")
    if rest == "*":
        return kind in ("tool", "capability", "schema", "model", "sdk")
    if kind == "tool":
        name, _, param = rest.partition("#")
        tool = next((t for t in d["tools"] if t["name"] == name), None)
        return tool is not None and (not param or param in tool["input_schema"].get("properties", {}))
    if kind == "capability":
        return rest in {c["name"] for c in d["capabilities"]}
    if kind == "sdk":
        return rest in d["sdk"]["required_methods"] or rest in d["sdk"].get("optional_methods", {})
    if kind in ("schema", "model"):
        models = dict(d["models"]) if kind == "model" else {}
        for name, schema in (d["schemas"].items() if kind == "schema" else ()):
            models[name] = schema
            models.update(schema.get("$defs", {}))
        model, _, field = rest.partition(".")
        return model in models and (field == "*" or field in models[model].get("properties", {}))
    return False


def test_registry_element_existence_check(current):
    for good in ("tool:cad_calc", "tool:cad_export#format", "capability:export.step", "schema:PartSpec.*",
                 "schema:PartSpec.material", "schema:Hole.at", "model:Parameter.name", "platform:units", "sdk:*",
                 f"sdk:{next(iter(current['sdk']['required_methods']))}"):
        assert _exists(current, good), good
    for bad in ("tool:cad_nope", "tool:cad_export#nope", "capability:nope", "schema:PartSpec.nope", "schema:Nope.*",
                "model:Parameter.nope", "model:Hole.at", "platform:nope", "sdk:nope", "nope:x"):
        assert not _exists(current, bad), bad


def test_rest_openapi_marks_stability(current):
    from cadmcp.gateway.rest import openapi

    doc = openapi(current)
    op = doc["paths"]["/v1/tools/cad_get_interface"]["post"]
    assert op["x-stability"] == "stable"
    assert doc["paths"]["/v1/tools/cad_build_part"]["post"]["x-stability"] == "experimental"


class _Tripwire:
    """除 info()、capabilities() 外，任何属性/方法被访问即记录并抛错。"""

    def __init__(self):
        object.__setattr__(self, "touched", [])

    def info(self):
        return {"cad": "tripwire", "version": "0"}

    def capabilities(self):
        return {}

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError(f"稳定工具触碰了适配器：{name}")


def _trip_spec():
    from cadmcp.ir import PartSpec

    return PartSpec.model_validate({"name": "TRIP_PLATE", "title": "板", "part_no": "T-1", "material": "Q235",
                                    "base": {"type": "extrude", "thickness": 10,
                                             "profile": {"shape": "rect", "width": 60, "height": 40}}})


def test_stable_tools_never_touch_the_adapter(svc, current):
    """绊线测试：tripwire 名单里的工具在“碰适配器就炸”的适配器上必须全部成功、零触碰。

    只调一组省事的入参拦不住“只在某些入参或某种会话状态下才碰 CAD”的工具（如 cad_change_begin 不给 sources、
    空会话里的 cad_validate 都不碰适配器），所以：每个工具的调用合起来必须用到它的**全部入参**，每次调用都要 ok=true，
    并且在三种状态下各跑一遍——没有变更会话、空会话、会话里已有建好的模型。
    往名单里加工具时照这个标准补调用，不要删这些断言。"""
    from cadmcp.gateway import server
    from cadmcp.gateway.service import Target
    from cadmcp.registry import catalog

    wire = _Tripwire()
    tid = svc.active_target
    real, wired = dict(svc.targets), {tid: Target(tid, wire)}
    svc.targets = wired
    server.init(svc)
    job = server._jobs.submit("noop", {}, lambda: {"ok": True})
    server._jobs.wait(job["job_id"])
    calls = {
        "cad_get_interface": [{}, {"full": True}],
        "cad_get_workflow": [{}, {"topics": ["shaft"]}, {"include_all": True}],
        "cad_list_targets": [{}],
        "cad_select_target": [{"target": tid}],
        "cad_get_capabilities": [{}, {"target": tid}],
        "cad_search_library": [{"query": "cyl"}, {"query": "", "category": "standard", "include_archive": True}],
        "cad_job_status": [{}, {"job_id": job["job_id"]}],
        "cad_job_cancel": [{"job_id": job["job_id"]}],
        "cad_get_conventions": [{}, {"category": "drawing"}],
        "cad_find_similar": [{"text": "plate"}, {"kind": "part", "bbox_mm": [100, 50, 10], "material": "Q235", "limit": 3},
                             {"drawing_code": "T-1", "revision": "A", "source_dir": str(Path("/nonexistent").resolve())}],
    }
    methods = catalog.catalog().methods
    read = {i: m for i, m in methods.items() if m.effect == "read"}
    assert read and all(m.example for m in read.values()), "只读方法要带示例，cad_run 的绊线才测得到"
    card = next(e for e in catalog.catalog().entries if e.startswith("card/"))
    calls |= {
        "cad_find": [{}, {"query": "cylinder", "kind": "method", "limit": 3,
                          "filters": server.generic.FindFilters(stage="concept", facts={"load_kg": 1})}],
        "cad_describe": [{"id": "method/calc-bolt"}, {"id": "data/part-spec", "part": "Hole"}],
        "cad_read": [{"ref": card}, {"ref": card, "section": server.cad_describe(card)["sections"][0],
                                     "offset": 0, "limit": 100}],
        # 内置的每个只读方法都在绊线适配器上跑一遍
        "cad_run": [{"id": i, "input": m.example} for i, m in read.items()]
                   + [{"id": "method/calc-bolt", "input": read["method/calc-bolt"].example, "dry_run": True}],
    }
    tripwire = interface.stability_tripwire()
    assert all(re.fullmatch(r"tool:\w+", e) for e in tripwire), "tripwire 名单只能登记整个工具（tool:<名>），不能写入参或通配"
    tools = sorted(e[5:] for e in tripwire)
    assert set(tools) <= set(calls), f"稳定工具缺少绊线入参：{set(tools) - set(calls)}"
    for name in tools:
        params = set(_tool(current, name)["input_schema"].get("properties", {}))
        used = set().union(*calls[name])
        assert used == params, f"{name} 的绊线调用要覆盖全部入参：缺 {sorted(params - used)}，多 {sorted(used - params)}"
    for state in ("没有会话", "空会话", "会话里有模型"):
        if state == "空会话":
            assert server.cad_change_begin(project="TRIPWIRE").get("ok") is True
        if state == "会话里有模型":  # 模型只能在真适配器（这里是 mock）上建，建完再换回绊线
            svc.targets = real
            built = server.cad_build_part(_trip_spec())
            assert built.get("ok") is True, built
            svc.targets = wired
        assert wire.touched == [], (state, wire.touched)
        for name in tools:
            for kwargs in calls[name]:
                r = getattr(server, name)(**kwargs)
                assert r.get("ok") is True, (name, kwargs, state, r)
                assert wire.touched == [], (name, kwargs, state, wire.touched)


def test_tripwire_adapter_trips_on_cad_tools(svc):
    """绊线本身有效：碰 CAD 的工具在绊线适配器上会被记下来（防止绊线测试因接线方式变了而空转）。"""
    from cadmcp.gateway import server
    from cadmcp.gateway.service import Target

    wire = _Tripwire()
    tid = svc.active_target
    svc.targets = {tid: Target(tid, wire)}
    server.init(svc)
    assert server.cad_change_begin(project="TRIPWIRE").get("ok") is True
    r = server.cad_build_part(_trip_spec())
    assert r.get("ok") is not True and wire.touched, (r, wire.touched)


# ---------------- 稳定性门禁 ----------------
def _with_stable(d, *elements):
    d = copy.deepcopy(d)
    d["stability"] = {"default": "experimental", "rule": "", "stable": sorted(elements)}
    return d


def test_experimental_tool_may_change_or_vanish(current):
    old = _with_stable(current, "tool:cad_calc")
    new = copy.deepcopy(old)
    new["tools"] = [t for t in new["tools"] if t["name"] != "cad_export"]
    _tool(new, "cad_build_part")["input_schema"]["properties"].pop("background", None)
    _tool(new, "cad_get_model")["annotations"].update(readOnlyHint=False)
    new["errors"].pop()
    assert interface.breaking_changes(old, new) == []


def test_stable_tool_removal_and_param_removal_break(current):
    old = _with_stable(current, "tool:cad_calc", "tool:cad_export#format")
    new = copy.deepcopy(old)
    new["tools"] = [t for t in new["tools"] if t["name"] != "cad_calc"]
    assert any("cad_calc" in b for b in interface.breaking_changes(old, new))
    new = copy.deepcopy(old)
    _tool(new, "cad_export")["input_schema"]["properties"].pop("format")
    assert any("cad_export.format" in b for b in interface.breaking_changes(old, new))
    new = copy.deepcopy(old)  # 同一工具的其他入参仍是实验性
    _tool(new, "cad_export")["input_schema"]["properties"].pop("background")
    assert interface.breaking_changes(old, new) == []


def test_demoting_stable_to_experimental_breaks(current):
    old = _with_stable(current, "tool:cad_calc", "platform:units")
    new = _with_stable(current, "platform:units")
    assert any("cad_calc" in b and "实验性" in b for b in interface.breaking_changes(old, new))
    assert interface.breaking_changes(new, old) == []  # 升稳定本身兼容


def test_old_snapshot_without_stability_means_all_stable(current):
    old = _all_stable(current)
    assert interface.breaking_changes(old, current) == []
    new = copy.deepcopy(current)
    new["tools"] = [t for t in new["tools"] if t["name"] != "cad_export"]
    assert any("cad_export" in b for b in interface.breaking_changes(old, new))


def test_schema_field_stability_by_defs_name(current):
    props = current["schemas"]["DrawingSpec"]["properties"]
    assert "sheet" in props
    old = _with_stable(current, "schema:DrawingSpec.sheet")
    new = copy.deepcopy(old)
    new["schemas"]["DrawingSpec"]["properties"]["sheet"].update(enum=["A3"])
    assert any("DrawingSpec.sheet" in b for b in interface.breaking_changes(old, new))
    new = copy.deepcopy(old)
    new["schemas"]["DrawingSpec"]["properties"].pop("general_tolerance")  # 实验性字段
    assert interface.breaking_changes(old, new) == []
    new["schemas"]["DrawingSpec"]["properties"].pop("sheet")
    assert any("DrawingSpec.sheet" in b for b in interface.breaking_changes(old, new))
    # 通配 + 嵌套 $defs 名
    old = _with_stable(current, "schema:DrawingSpec.*")
    new = copy.deepcopy(old)
    new["schemas"]["DrawingSpec"]["properties"].pop("general_tolerance")
    assert any("general_tolerance" in b for b in interface.breaking_changes(old, new))


def test_nested_defs_use_their_own_model_name(current):
    def root(enum):
        return {"$defs": {"Inner": {"type": "object", "properties": {"k": {"type": "string", "enum": enum}}}},
                "type": "object", "properties": {"inner": {"$ref": "#/$defs/Inner"}}}
    old = _with_stable(current, "schema:Root.inner")
    old["schemas"]["Root"] = root(["a", "b"])
    new = copy.deepcopy(old)
    new["schemas"]["Root"] = root(["a"])
    assert interface.breaking_changes(old, new) == []  # Inner.k 未登记
    old["stability"]["stable"].append("schema:Inner.k")
    new["stability"]["stable"].append("schema:Inner.k")
    assert any("Root.inner.k" in b for b in interface.breaking_changes(old, new))


def test_model_and_capability_stability(current):
    old = _with_stable(current, "capability:export.step", "model:Parameter.name")
    new = copy.deepcopy(old)
    new["capabilities"] = [c for c in new["capabilities"] if c["name"] != "export.pdf"]
    new["models"]["Parameter"]["properties"].pop("value", None)
    assert interface.breaking_changes(old, new) == []
    new["capabilities"] = [c for c in new["capabilities"] if c["name"] != "export.step"]
    new["models"]["Parameter"]["properties"].pop("name")
    breaks = interface.breaking_changes(old, new)
    assert any("export.step" in b for b in breaks) and any("Parameter.name" in b for b in breaks)


def test_units_change_breaks_only_when_stable(current):
    old = _with_stable(current, "platform:units")
    new = copy.deepcopy(old)
    new["units"]["length"] = "m"
    assert any("单位 length" in b for b in interface.breaking_changes(old, new))
    old = _with_stable(current, "tool:cad_calc")
    new = copy.deepcopy(old)
    new["units"]["length"] = "m"
    assert interface.breaking_changes(old, new) == []


def test_sdk_method_stability(current):
    method = next(iter(current["sdk"]["required_methods"]))
    old = _with_stable(current, f"sdk:{method}")
    new = copy.deepcopy(old)
    new["sdk"]["required_methods"][method] = "(self, x, y, z)"
    assert any("签名" in b for b in interface.breaking_changes(old, new))
    old = _with_stable(current, "tool:cad_calc")
    new = copy.deepcopy(old)
    new["sdk"]["required_methods"][method] = "(self, x, y, z)"
    assert interface.breaking_changes(old, new) == []


def _evidence(dirpath, **kw):
    dirpath.mkdir(parents=True, exist_ok=True)
    ev = {"adapter": "solidworks", "commit": "abc1234", "elements": ["tool:cad_build_part"], **kw}
    (dirpath / "e1.json").write_text(json.dumps(ev), encoding="utf-8")


def test_promoting_cad_element_requires_real_evidence(tmp_path, monkeypatch):
    reg = interface.stability_registry() + ["tool:cad_build_part"]
    monkeypatch.setattr(interface, "stability_registry", lambda: reg)
    with pytest.raises(ValueError, match="evidence"):
        interface.export(tmp_path)
    ev = tmp_path / "v1" / "evidence"
    _evidence(ev, adapter="mock")
    with pytest.raises(ValueError, match="evidence"):
        interface.export(tmp_path)
    _evidence(ev, commit="")
    with pytest.raises(ValueError, match="evidence"):
        interface.export(tmp_path)
    _evidence(ev, elements=["tool:cad_export"])
    with pytest.raises(ValueError, match="evidence"):
        interface.export(tmp_path)
    _evidence(ev)
    assert interface.export(tmp_path)["breaking"] == []


@pytest.mark.parametrize("fields,ok", [
    ({}, True),
    ({"adapter": "creo"}, True),
    ({"adapter": "SolidWorks"}, True),
    # verify_interface.py 报告里的 adapter.info()：真机算，模拟目标（cad 也叫 solidworks）不算
    ({"adapter": {"cad": "solidworks", "version": "2024", "adapter": "com"}}, True),
    ({"adapter": {"cad": "creo", "version": "10", "adapter": "creoson+toolkit"}}, True),
    ({"adapter": {"cad": "solidworks", "version": "2024", "adapter": "mock", "revision": "mock-2024"}}, False),
    ({"adapter": "mock"}, False),
    ({"adapter": ""}, False),
    ({"adapter": "freecad"}, False),          # 只认 SolidWorks / Creo
    ({"adapter": {"cad": "inventor", "adapter": "com"}}, False),
    ({"commit": ""}, False),
    ({"commit": "TODO"}, False),              # 要以提交哈希开头
    ({"commit": "1a2b3c4 示例：调整一处断言"}, True),   # git log --oneline -1 的写法
    ({"elements": ["tool:*"]}, False),        # 整类通配不算证据
    ({"elements": "tool:cad_build_part"}, False),
    ({"elements": ["tool:cad_build_part#spec"]}, False),   # 只验了一个入参，盖不住整个工具
])
def test_evidence_must_come_from_real_solidworks_or_creo(tmp_path, fields, ok):
    _evidence(tmp_path, **fields)
    missing = interface.missing_evidence(["tool:cad_build_part"], [], tmp_path)
    assert (missing == []) is ok, (fields, missing)


def test_evidence_coverage_rules(tmp_path):
    _evidence(tmp_path, elements=["tool:cad_build_part", "schema:PartSpec.*", "capability:export.step"])
    need = ["tool:cad_build_part#spec", "schema:PartSpec.material", "capability:export.step", "platform:units",
            "schema:Hole.at", "tool:cad_export", "capability:export.pdf", "sdk:build_part"]
    assert interface.missing_evidence(need, [], tmp_path) == ["schema:Hole.at", "tool:cad_export", "capability:export.pdf",
                                                              "sdk:build_part"]


def test_tripwire_and_platform_elements_need_no_evidence():
    stable = ["platform:units", "platform:rest", "tool:cad_calc", "tool:cad_calc#kind", "tool:cad_build_part"]
    assert interface.missing_evidence(stable, ["tool:cad_calc"], Path("/nonexistent")) == ["tool:cad_build_part"]
    # tripwire 名单只认整个工具：写通配或入参不能免证据
    assert interface.missing_evidence(["tool:cad_build_part", "schema:PartSpec.name"],
                                      ["tool:*", "schema:*", "tool:cad_build_part#spec"], Path("/nonexistent")) \
        == ["tool:cad_build_part", "schema:PartSpec.name"]


def test_registered_stable_elements_have_evidence():
    """真实登记表：稳定元素除 platform:* 和 tripwire 名单外，都要在 interface/v1/evidence/ 有合格真机证据。
    export 也拦这一条；这里再拦一道，防止不经 export、手改快照让登记表混过去。"""
    assert interface.missing_evidence(interface.stability_registry(), interface.stability_tripwire(),
                                      SNAPSHOT.parent / "evidence") == []


def test_changelog_has_entry_for_current_version():
    """升了版本就要在 CHANGELOG 记一条（实验性元素的修改/删除只有这里留痕）。"""
    text = (SNAPSHOT.parent / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## {re.escape(interface.INTERFACE_VERSION)}\s*$", text, re.MULTILINE), \
        f"interface/v1/CHANGELOG.md 缺 “## {interface.INTERFACE_VERSION}” 一节"


def test_export_allows_modifying_experimental_with_minor_bump(tmp_path, monkeypatch):
    interface.export(tmp_path)
    snap = tmp_path / "v1" / "interface.json"
    old = json.loads(snap.read_text(encoding="utf-8"))
    old["tools"].append({"name": "cad_gone", "description": "", "input_schema": {"type": "object"}, "annotations": {}})
    snap.write_text(json.dumps(old), encoding="utf-8")
    # 删实验性工具：不报不兼容，但内容变了仍须升次版本
    with pytest.raises(ValueError, match="次版本"):
        interface.export(tmp_path)
    major, minor, patch = interface.INTERFACE_VERSION.split(".")
    monkeypatch.setattr(interface, "INTERFACE_VERSION", f"{major}.{minor}.{int(patch) + 1}")
    with pytest.raises(ValueError, match="次版本"):  # 只升修订号不算
        interface.export(tmp_path)
    monkeypatch.setattr(interface, "INTERFACE_VERSION", f"{major}.{int(minor) + 1}.0")
    assert interface.export(tmp_path)["breaking"] == []


def test_content_change_detection_keeps_fields_named_like_annotations(current):
    """_strip 只忽略说明文字；名叫 title / description 的字段、入参被改或删，仍算内容有变（要升次版本）。"""
    base = interface._strip(current)
    new = copy.deepcopy(current)
    assert "title" in new["schemas"]["PartSpec"]["properties"]
    new["schemas"]["PartSpec"]["properties"].pop("title")
    assert interface._strip(new) != base
    new = copy.deepcopy(current)
    assert "description" in _tool(new, "cad_change_commit")["input_schema"]["properties"]
    _tool(new, "cad_change_commit")["input_schema"]["properties"]["description"]["type"] = "integer"
    assert interface._strip(new) != base
    new = copy.deepcopy(current)  # 纯说明文字不算
    _tool(new, "cad_export")["description"] = "改了说明"
    new["schemas"]["PartSpec"]["properties"]["name"]["description"] = "改了说明"
    new["errors"][0]["meaning"] = "改了说明"
    assert interface._strip(new) == base
    new = copy.deepcopy(current)  # 稳定性分类变了算内容有变
    _tool(new, "cad_export")["stability"] = "stable"
    assert interface._strip(new) != base


# ---------------- 真实 spec schema 上的判定（联合、Optional、元组、字典） ----------------
def _part(d):
    return d["schemas"]["PartSpec"]


def test_nested_models_reached_through_unions_use_their_own_name(current):
    """PartSpec 里多数嵌套模型是经 oneOf（判别联合：base、features、profile）或 anyOf（Optional）到达的。"""
    defs = _part(current)["$defs"]
    cases = [("ExtrudeBase", "profile"), ("GearSpec", next(iter(defs["GearSpec"]["properties"]))),
             ("Hole", "at"), ("Rect", "width")]
    for model, field in cases:
        assert field in defs[model]["properties"]
        # 只登记了 PartSpec.*：嵌套模型的字段仍是实验性，删了不报
        old = _with_stable(current, "schema:PartSpec.*")
        new = copy.deepcopy(old)
        _part(new)["$defs"][model]["properties"].pop(field)
        assert interface.breaking_changes(old, new) == [], (model, field)
        # 登记了该模型：删它的字段要报
        old = _with_stable(current, f"schema:{model}.*")
        new = copy.deepcopy(old)
        _part(new)["$defs"][model]["properties"].pop(field)
        assert any(b.endswith(f".{field}: 字段被删除") for b in interface.breaking_changes(old, new)), (model, field)


def test_union_branches_are_paired_by_name(current):
    base = _part(current)["properties"]["base"]
    refs = [b["$ref"].rsplit("/", 1)[-1] for b in base["oneOf"]]
    assert len(refs) >= 3
    old = _with_stable(current, "schema:PartSpec.*", *[f"schema:{r}.*" for r in refs])
    # 联合头部插入新分支：纯新增
    new = copy.deepcopy(old)
    _part(new)["$defs"]["NewBase"] = {"type": "object", "properties": {"type": {"const": "new", "type": "string"}}}
    _part(new)["properties"]["base"]["oneOf"].insert(0, {"$ref": "#/$defs/NewBase"})
    assert interface.breaking_changes(old, new) == []
    # 删分支：末尾的、中间的都要报，而且只报这一条
    for gone in (refs[-1], refs[1]):
        new = copy.deepcopy(old)
        b = _part(new)["properties"]["base"]
        b["oneOf"] = [x for x in b["oneOf"] if not x["$ref"].endswith(f"/{gone}")]
        assert interface.breaking_changes(old, new) == [f"PartSpec.base: 不再接受 {gone}（分支被删除或 $defs 改名）"]
    # 判别联合（oneOf）改成普通联合（anyOf）：分支照样按名比
    new = copy.deepcopy(old)
    b = _part(new)["properties"]["base"]
    b["anyOf"] = b.pop("oneOf")
    b.pop("discriminator")
    assert interface.breaking_changes(old, new) == []
    _part(new)["$defs"][refs[0]]["properties"].pop("type")
    assert interface.breaking_changes(old, new) == [f"PartSpec.base<{refs[0]}>.type: 字段被删除"]
    # 字段 PartSpec.base 是实验性、被删分支的模型也没有稳定字段：放行
    old = _with_stable(current, "schema:PartSpec.name")
    new = copy.deepcopy(old)
    _part(new)["properties"]["base"]["oneOf"].pop()
    assert interface.breaking_changes(old, new) == []
    # 字段是实验性，但被删分支的模型有稳定字段：要报
    old = _with_stable(current, f"schema:{refs[-1]}.type")
    new = copy.deepcopy(old)
    _part(new)["properties"]["base"]["oneOf"].pop()
    assert any(refs[-1] in b for b in interface.breaking_changes(old, new))


def test_tuple_items_and_dict_values_are_compared(current):
    old = _with_stable(current, "schema:PartSpec.parameters", "schema:Circle.center")
    new = copy.deepcopy(old)
    _part(new)["properties"]["parameters"]["additionalProperties"] = {"type": "number"}
    assert any("PartSpec.parameters{}" in b and "string" in b for b in interface.breaking_changes(old, new))
    new = copy.deepcopy(old)
    _part(new)["$defs"]["Circle"]["properties"]["center"]["prefixItems"][0] = {"type": "string"}
    assert any("center[0]" in b and "number" in b for b in interface.breaking_changes(old, new))
    old = _with_stable(current, "schema:PartSpec.name")  # 都是实验性时放行
    assert interface.breaking_changes(old, new | {"stability": old["stability"]}) == []


def test_schema_walk_stays_within_depth_limit(current, monkeypatch):
    """_schema_breaks 超过 MAX_SCHEMA_DEPTH 就不再往下比（静默）；真实 schema 嵌套加深到这一层时这里先报出来。"""
    deepest = [0]
    walk = interface._schema_breaks

    def counted(old, new, old_root, new_root, where, out, depth=0, **kw):
        deepest[0] = max(deepest[0], depth)
        return walk(old, new, old_root, new_root, where, out, depth, **kw)

    monkeypatch.setattr(interface, "_schema_breaks", counted)
    assert interface.breaking_changes(_all_stable(current), current) == []
    assert 5 < deepest[0] <= interface.MAX_SCHEMA_DEPTH, deepest[0]
