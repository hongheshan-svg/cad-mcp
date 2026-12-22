"""Synthetic two-part gauge stand study, no archived CAD or project conventions."""
from cadmcp.gateway.drawing_pool import DrawingJob
from cadmcp.project_brief import AssemblyDemand, AssemblyTemplate, ProjectBrief


def brief(height=50, pitch=80, thickness=10):
    source = "合成测量支架试验条件 R1"
    return ProjectBrief(
        project="GaugeStand", revision="R1",
        inputs={key: dict(value_mm=value, source=source) for key, value in
                dict(height=height, pitch=pitch, plate=thickness, margin=20).items()},
        parts={
            "StandBase": dict(function="承托两只隔套", part_no="TRY-01", basis="两孔居中，左右等边距",
                              drivers_mm=dict(L=dict(pitch=1, margin=2), Pitch=dict(pitch=1), T=dict(plate=1)),
                              checks=["支承刚度", "孔距和装拆空间"]),
            "StandSleeve": dict(function="控制测量平面高度", part_no="TRY-02", basis="板底至套顶，不含垫片",
                                drivers_mm=dict(H=dict(height=1, plate=-1)),
                                checks=["两套等高", "压紧变形", "端面平行度"]),
        })


def templates():
    def trial(name, title, number, count, scale, **geometry):
        return DrawingJob(
            part=dict(name=name, title=title, part_no=number, material="45#", material_density_kg_m3=7850,
                      surface_treatment="无", **geometry),
            drawing=dict(model=name, sheet="A3", scale=scale, orientation="landscape",
                         title_block=dict(Project="GaugeStand", Quantity=count, designer="AI", revision="R1"),
                         notes=["合成试验图，禁止投产。", "材料、精度和表面要求均为试算假设。"]))
    return [
        trial("StandBase", "测量支架底板", "TRY-01", "1", 1,
              parameters=dict(L=100, T=8, Pitch=60),
              base=dict(type="extrude", thickness="T", profile=dict(shape="rect", width="L", height=40)),
              features=[dict(feature="hole", type="simple", name="Mount", size=9,
                             positions=[["-Pitch/2", 0], ["Pitch/2", 0]])]),
        trial("StandSleeve", "测量支架隔套", "TRY-02", "2", 2,
              parameters=dict(H=32), base=dict(type="shaft", steps=[dict(length="H", diameter=24)],
                                               bores=[dict(diameter=9)])),
    ]


def project(height=50, pitch=96, thickness=12, revision="R2"):
    req, parts = brief(height, pitch, thickness), templates()
    req.revision = revision
    for job in parts:
        job.drawing.title_block["revision"] = revision
    req.assembly = AssemblyDemand(
        model="GaugeStand", part_no="TRY-00", function="提供两个测量支点",
        basis="隔套底面落在板顶，中心对正底板两孔", checks=["通孔同轴", "固定方式", "测量重复性"],
        quantities={"StandBase": 1, "StandSleeve": 2},
        drivers_mm=dict(Pitch=dict(pitch=1), SeatZ=dict(plate=1)))
    assembly = AssemblyTemplate(
        assembly=dict(name="GaugeStand", part_no="TRY-00", title="测量支架试装",
                      parameters=dict(Pitch=60, SeatZ=8), components=[
                          dict(id="Base", source="part:StandBase"),
                          dict(id="Sleeve", source="part:StandSleeve",
                               place=dict(offset=["-Pitch/2", 0, "SeatZ"], mode="fixed"),
                               array=dict(count=2, step=["Pitch", 0, 0]))]),
        drawing=dict(model="GaugeStand", sheet="A3", scale=1, orientation="landscape", sections="none",
                     balloon_view="front",
                     title_block=dict(Project=req.project, designer="AI", revision=revision),
                     notes=["合成试装，禁止投产。", "仅核对支承位置，未配置紧固件。"]))
    return req, parts, assembly
