"""队列、续跑和恢复测试共用的虚构项目：四块盖板、一个装配和它的总装图。"""
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec


def project_drawings():
    """返回 ([(零件, 零件图)] × 4, 装配, 装配图)。"""
    pairs, components = [], []
    for i, (length, width) in enumerate([(200, 100), (240, 90), (180, 120), (150, 80)], 1):
        part = PartSpec(
            name=f"DemoCover{i}", part_no=f"DEMO-C{i}", title=f"示例盖板 {i}", material="Q235",
            parameters=dict(Length=length, Width=width),
            base=dict(type="extrude", thickness=5, profile=dict(shape="rect", width="Length", height="Width")),
            features=[dict(feature="hole", name="Fix", type="simple", size=6.6,
                           positions=[[x, y] for x in (-60, 60) for y in (-30, 30)])])
        pairs.append((part, DrawingSpec(model=part.name, sheet="A4", orientation="landscape")))
        components.append(dict(id=f"C{i}", source="part:" + part.name,
                               place=dict(mode="fixed", offset=[0, 0, 20 * i])))
    assembly = AssemblySpec(name="DemoCoverSet", part_no="DEMO-C00", title="示例盖板组件", components=components)
    drawing = DrawingSpec(model=assembly.name, sheet="A2", orientation="landscape", bom_table=True, balloons=True)
    return pairs, assembly, drawing


def jobs(count):
    templates = project_drawings()[0]
    for i in range(count):
        part, drawing = templates[i % len(templates)]
        name = f"Cover{i:05}"
        yield DrawingJob(part=part.model_copy(update=dict(name=name, part_no=f"TEST-{i:05}")),
                         drawing=drawing.for_ai().model_copy(update=dict(model=name)))
