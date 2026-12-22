"""设计项目主流程的公共脚本。不导入 cadmcp.gateway.server，好在三种调用方式下复用。"""
import builtins
import os
import re
import sys
import textwrap
from pathlib import Path

BOX_STEP = Path(__file__).parent / "data" / "box_60x40x20.step"

POSTS = dict(passage_width_mm=80, passage_height_mm=60, plate_length_mm=180, plate_width_mm=120, load_N=500,
             safety_factor=2, max_deflection_mm=0.1, screw="M8", load_is_static=True, lateral_load_N=0)

# 模拟没装项目包的环境：找不到 entry point，也导入不了项目包。放在这里是为了没装 OCP 时接口和项目包测试照常跑。
NO_PACKS = """
import importlib.abc, importlib.metadata, sys
_real = importlib.metadata.entry_points
importlib.metadata.entry_points = lambda **kw: [] if kw.get("group") == "cadmcp.projects" else _real(**kw)
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] == "cadmcp_example":
            raise ModuleNotFoundError("blocked " + name, name=name)
sys.meta_path.insert(0, Block())
"""

PROCESS_TEXT = """节拍不超过 30 s
工序一：承托工件，工件下方通过料道
工序二：在支架上定位工件
产品底面为定位基准
定位后工件不晃动
"""

PIN_MODULE = {
    "module.yaml": """
        entry:
          id: module/temp-pin-plate
          title: 临时双销定位板
          summary: 测试用定位板。
          applies_when: ["pin_pitch_mm >= 30"]
          functions: [locate]
          source: 测试临时模板
        inputs:
          - {name: pin_pitch_mm, type: number, unit: mm, min: 10, max: 300, description: 销孔中心距}
        ports:
          - {name: base_face, kind: mounting, ref: plate.MP_Bottom, description: 安装面}
        derived:
          - {name: L, expr: pin_pitch_mm + 40, unit: mm, description: 板长}
        acceptance: ["销孔中心距 ${pin_pitch_mm} mm"]
        specs: {parts: [plate.yaml], assembly: assembly.yaml, drawings: [drawing.yaml]}
    """,
    "plate.yaml": """
        name: ${prefix}_PinPlate
        part_no: ${prefix}-01
        title: 定位板
        material: "45#"
        surface_treatment: 发黑
        parameters: {L: "${L}", P: "${pin_pitch_mm}"}
        base: {type: extrude, thickness: 12, profile: {shape: rect, width: L, height: 50}}
        features:
          - {feature: hole, name: Pin, type: simple, size: 8, tolerance: H7, positions: [["-P/2", 0], ["P/2", 0]]}
    """,
    "assembly.yaml": """
        name: ${prefix}_Locator
        part_no: ${prefix}-00
        title: 定位组件
        components:
          - {id: plate, source: "part:${prefix}_PinPlate"}
    """,
    "drawing.yaml": "model: ${prefix}_PinPlate\n",
}


def write_module(root, name="temp-pin-plate", status="draft"):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    for file, text in PIN_MODULE.items():
        text = textwrap.dedent(text)
        if file == "module.yaml" and status != "draft":
            text = text.replace("  source:", f"  status: {status}\n  source:")
        (directory / file).write_text(text, encoding="utf-8")
    return directory


def write_step(path):
    """60×40×20 实体。没装 OCP 时放一份同尺寸的现成文件：服务只能部分读取它，建项目等不看几何的用例照常跑，
    要读几何的用例用 needs_geometry() 跳过。"""
    try:
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    except ImportError:
        path.write_bytes(BOX_STEP.read_bytes())
        return
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(60.0, 40.0, 20.0).Shape(), STEPControl_AsIs)
    assert writer.Write(str(path)) == IFSelect_RetDone


def server_env():
    """子进程服务的环境变量。MCP 客户端默认不传 PYTHONPATH，子进程会改用环境里装的另一份 cadmcp，
    于是签署和展开跑的不是同一版代码；这里固定用与本进程相同的一份。"""
    import cadmcp

    source = str(Path(cadmcp.__file__).resolve().parents[1])
    return dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [source, os.environ.get("PYTHONPATH")])))


def needs_geometry():
    import pytest

    pytest.importorskip("OCP")


def inputs(tmp):
    write_step(tmp / "product.step")
    (tmp / "process.txt").write_text(PROCESS_TEXT, encoding="utf-8")
    return [{"path": str(tmp / "product.step")}, {"path": str(tmp / "process.txt")}]


def value(v, basis="测试", origin="client", anchor="F2#P1", **extra):
    return dict(value=v, origin=origin, basis=basis, **({"anchor": anchor} if anchor else {}), **extra)


def requirements():
    def process(ident, anchor, function, after=()):
        return dict(id=ident, action=ident, after=list(after), input_state="前", output_state="后",
                    functions=[function], anchors=[anchor])

    return dict(processes=[process("P1", "F2#P2", "support"), process("P2", "F2#P3", "locate", ["P1"])],
                takt=value(30, unit="s"),
                datums=[dict(id="D1", description="产品底面", anchor="F2#P4")],
                acceptance=[dict(id="A1", criterion="工件不晃动", processes=["P2"], anchor="F2#P5")])


def stations():
    row = lambda ident: dict(id=ident, time=value(10, origin="assumed", anchor=None, unit="s"))
    return dict(stations=[dict(id="S1", processes=[row("P1")]), dict(id="S2", processes=[row("P2")])])


def instance(ident, template, process, function, values):
    return dict(id=ident, template=template, serves=[dict(process=process, function=function)],
                inputs={k: value(v, origin="assumed", anchor=None) for k, v in values.items()}, reason="结构简单")


def concept(second="module/temp-pin-plate"):
    other = POSTS if second == "module/four-post-support" else {"pin_pitch_mm": 90}
    locate = instance("Locate", second, "P2", "locate", other)
    return dict(instances=[instance("Frame", "module/four-post-support", "P1", "support", POSTS), locate],
                interfaces=[dict(a="Frame.top_face", b="Locate.base_face", description="定位组件装在支架顶面")])


def engineer(prompt):
    """逐条接受并写理由，最后输入确认码。"""
    if token := re.search(r"请输入 (\w{8})", prompt):
        return token[1]
    return "测试理由" if "理由" in prompt else "接受"


def approve(workspace, project, gate, by="张工", answer=None, respond=engineer):
    """模拟工程师在交互终端运行命令行签署。answer 给定时所有提问都答它，否则由 respond(提问) 作答。"""
    from cadmcp import cli

    class Terminal:
        def __init__(self, stream):
            self.stream = stream

        def isatty(self):
            return True

        def __getattr__(self, name):
            return getattr(self.stream, name)

    old = sys.stdin, sys.stdout, builtins.input
    sys.stdin, sys.stdout = Terminal(sys.stdin), Terminal(sys.stdout)
    builtins.input = lambda prompt="": answer if answer is not None else respond(prompt)
    try:
        return cli.main(["design", "approve", project, gate, "--by", by, "--workspace", str(workspace)])
    finally:
        sys.stdin, sys.stdout, builtins.input = old


def run(call, tmp, workspace, *, second="module/temp-pin-plate", project="Demo"):
    """call(工具名, 参数) -> 结果字典。只用 core 目录里的工具；两次审批由模拟的工程师完成。"""
    def ok(name, **arguments):
        out = call(name, arguments)
        assert out.get("ok"), (name, out)
        return out

    begun = ok("cad_project_begin", project=project, files=inputs(tmp))
    assert [f["read_status"] for f in begun["files"]] == ["read", "read"], begun
    assert begun["files"][0]["facts"]["bbox_mm"] == [60, 40, 20] and begun["files"][0]["facts"]["solids"] == 1
    anchors = ok("cad_project_get", project=project, part="inputs")["value"]["files"][1]["anchors"]
    assert anchors["P1"].startswith("节拍")
    assert ok("cad_describe", id="data/design-requirements")["input_schema"]["required"] == ["processes"]
    ok("cad_project_put", project=project, kind="requirements", value=requirements())
    assert approve(workspace, project, "requirements") == 0
    ok("cad_project_put", project=project, kind="stations", value=stations())
    ok("cad_project_put", project=project, kind="concept", value=concept(second))
    checked = ok("cad_project_check", project=project)
    assert checked["passed"], [f for f in checked["findings"] if f["level"] == "error"]
    assert call("cad_project_expand", {"project": project})["error"]["code"] == "POLICY_DENIED"
    assert approve(workspace, project, "concept") == 0
    state = ok("cad_project_get", project=project)
    assert state["stage"] == "detail" and state["gates"]["concept"]["status"] == "valid", state
    expanded = ok("cad_project_expand", project=project)
    assert [i["id"] for i in expanded["instances"]] == ["Frame", "Locate"]
    change = ok("cad_change_begin", project=project)["change_id"]
    built = [ok("cad_build_checked", request=dict(request, change_id=change, dry_run=False))
             for request in expanded["requests"]]
    return dict(checked=checked, expanded=expanded, built=built)
