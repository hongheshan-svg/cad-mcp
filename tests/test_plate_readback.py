import asyncio
import math
from copy import deepcopy

import pytest
from test_step_shoulders import sample

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate


def _reading():
    def plane(z):
        pts = [(-20, -13, z), (35, -13, z), (35, 21, z), (-20, 21, z)]
        return list(zip(pts[1:]+pts[:1], pts))

    def wall(d, a, b):
        return dict(diameter_mm=d, arcs=[dict(center_mm=p, diameter_mm=d) for p in (b, a)],
                    area_mm2=math.pi*d*math.dist(a, b), lines=[], closed=True, reversed=True)

    ring = dict(center_mm=[0, 0, 5.7], normal=[0, 0, -1], inner_diameter_mm=5.5,
                outer_diameter_mm=10, area_mm2=math.pi*(25-2.75**2))
    return dict(configuration="Default", planes=[plane(0), plane(10), [], [], [], []],
                volume_mm3=55*34*10-math.pi*(25*5.7+2.75**2*4.3+1.6**2*34),
                walls=[wall(10, [0, 0, 0], [0, 0, 5.7]), wall(5.5, [0, 0, 5.7], [0, 0, 10]),
                       wall(3.2, [15, -13, 5.7], [15, 21, 5.7])], annuli=[ring], other_faces=0)


@pytest.mark.parametrize("change", [
    lambda r: r["walls"][0].update(closed=False),
    lambda r: r["walls"][1].update(reversed=False),
    lambda r: r["walls"][2]["arcs"][0].update(center_mm=[15.01, 21, 5.7]),
    lambda r: r["walls"][2].update(area_mm2=5.),
    lambda r: r["annuli"][0].update(normal=[0, 0, 1]),
    lambda r: r["annuli"].append(deepcopy(r["annuli"][0])),
    lambda r: r["planes"][0].pop(),
    lambda r: r.update(volume_mm3=r["volume_mm3"]-1),
    lambda r: r.update(other_faces=1),
    lambda r: r.update(inner_cones=[{}]),
    lambda r: r.update(perforated=[{}]),
])
def test_geometry_hold(tmp_path, change):
    source = tmp_path / "plate.stp"
    source.write_bytes(sample(plate=True, side=True))
    spec = draft_plate(source, name="Plate", material="Q235")["part"]
    part = resolve_part(PartSpec.model_validate(spec))
    data = _reading()
    assert check_saved_plate(part, data)["status"] == "review_only"
    change(data)
    assert check_saved_plate(part, data)["status"] == "hold"


def test_mcp_saved_plate_identity_and_budget(tmp_path, monkeypatch):
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "work"))
    monkeypatch.setattr(server, "_svc", svc)
    svc.policy.read_allow.append(tmp_path)
    source = tmp_path / "plate.stp"
    source.write_bytes(sample(plate=True, side=True))
    args = dict(file=str(source), name="Review", expected_sha256=_sha256(source))
    svc.change_begin("Test", target="mock-sw2024")
    draft = svc.draft_step_plate(**args, material="Q235")
    svc.build(PartSpec.model_validate(draft["part"]))
    model = svc._models()["Review"]
    adapter = svc._target().adapter
    model.spec_basis_sha256 = _sha256(model.file)
    calls = []

    async def check(**extra):
        reply = await server.mcp.call_tool("cad_check_step_plate", {**args, **extra})
        return reply.structured_content

    def measure(path):
        calls.append(path)
        return dict(_reading(), sha256=_sha256(path))

    async def exercise():
        assert (await check())["error"]["code"] == "CAPABILITY_UNSUPPORTED"
        monkeypatch.setattr(adapter, "read_saved_plate", measure, raising=False)
        assert (await check(expected_sha256="0"*64))["error"]["code"] == "CHECKS_NOT_PASSED"
        alternate = tmp_path / "alternate.stp"
        alternate.write_bytes(source.read_bytes() + b" ")
        result = await check(file=str(alternate), expected_sha256=_sha256(alternate))
        assert result["error"]["code"] == "CHECKS_NOT_PASSED"
        assert not calls
        monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: {"available_commit_mb": 5000})
        assert (await check())["error"]["code"] == "TARGET_BUSY"
        assert not calls
        monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: {"available_commit_mb": 10000})
        result = await check()
        assert result["status"] == "review_only" and result["matched"] == 2
        assert result["production_release"] is False
        assert result["native_sha256"] == model.spec_basis_sha256
        assert calls == [model.file]
        monkeypatch.setattr(adapter, "read_saved_plate", lambda p: dict(_reading(), sha256="0"*64))
        assert (await check())["error"]["code"] == "CHECKS_NOT_PASSED"
        model.file.write_bytes(b"replaced")
        assert (await check())["error"]["code"] == "CHECKS_NOT_PASSED"

    asyncio.run(exercise())


def test_native_reader_units_and_document_scope(tmp_path):
    from contextlib import nullcontext
    from types import SimpleNamespace as Obj

    from cadmcp.adapters.solidworks.hole_faces import read_plate
    from cadmcp.errors import CadError

    path = tmp_path / "review.SLDPRT"
    path.write_bytes(b"saved")
    opens = []

    def circle(z, radius):
        curve = Obj(IsCircle=lambda: True, CircleParams=(0, 0, z, 0, 0, 1, radius))
        return Obj(GetCurve=lambda: curve, GetStartVertex=lambda: None, GetEndVertex=lambda: None)

    cylinder = Obj(IsCylinder=lambda: True, CylinderParams=(0, 0, 0, 0, 0, 1, .005))
    plane = Obj(IsCylinder=lambda: False, IsPlane=lambda: True)
    wall = Obj(GetSurface=lambda: cylinder, GetArea=lambda: math.pi*.01*.0057,
               FaceInSurfaceSense=lambda: True, GetEdges=lambda: [circle(0, .005), circle(.0057, .005)])
    floor = Obj(GetSurface=lambda: plane, Normal=(0, 0, -1), GetArea=lambda: math.pi*(.005**2-.00275**2),
                GetEdges=lambda: [circle(.0057, .005), circle(.0057, .00275)])
    cone = Obj(IsCylinder=lambda: False, IsPlane=lambda: False, IsCone=lambda: True)
    bevel = Obj(GetSurface=lambda: cone, GetArea=lambda: math.pi*.019*math.sqrt(2)*.001,
                FaceInSurfaceSense=lambda: False, GetEdges=lambda: [circle(.009, .010), circle(.010, .009)])
    body = Obj(GetMassProperties=lambda _: (0, 0, 0, .000017), GetFaces=lambda: [wall, floor, bevel])
    model = Obj(Extension=Obj(CustomPropertyManager=lambda _: Obj(GetNames=lambda: [])),
                ConfigurationManager=Obj(ActiveConfiguration=Obj(Name="Default")),
                GetConfigurationNames=lambda: ["Default"], GetBodies2=lambda *_: [body])
    executor = Obj(model=model, _qi=lambda o, _: o, _k=lambda _, k: k)

    def open_doc(file, **options):
        opens.append((file, options))
        return nullcontext(executor)

    adapter = Obj(sw=Obj(GetOpenDocumentByName=lambda _: None),
                  _close_opened_documents=nullcontext, _native_document=open_doc)
    reading = read_plate(adapter, path)
    assert opens == [(path, {"readonly": True, "close_after": True})]
    assert reading["volume_mm3"] == pytest.approx(17000)
    assert reading["walls"][0]["diameter_mm"] == 10 and reading["walls"][0]["closed"]
    assert reading["annuli"][0]["center_mm"] == [0, 0, 5.7]
    band, = reading["outer_cones"]
    assert band["area_mm2"] == pytest.approx(math.pi*19*math.sqrt(2))
    assert [r["radius_mm"] for r in band["circular_rims"]] == [10, 9]
    bevel.FaceInSurfaceSense = lambda: True
    interior = read_plate(adapter, path)
    assert not interior["outer_cones"] and interior["other_faces"] == 0
    assert interior["inner_cones"] == [band]
    adapter.sw.GetOpenDocumentByName = lambda _: model
    with pytest.raises(CadError):
        read_plate(adapter, path)
    assert opens == [(path, {"readonly": True, "close_after": True})]*2


def test_bound_source_hold_survives_new_drawing_and_native_readback(tmp_path, monkeypatch):
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.errors import CadError
    from cadmcp.ir import DrawingSpec
    from cadmcp.learn import plate_pdf

    source = tmp_path / "plate.stp"
    source.write_bytes(sample(plate=True, side=True))
    pdf = tmp_path / "plate.pdf"
    pdf.write_bytes(b"paired source")
    text = """1- 10 5.7
5.3 THRU
技术要求
线性公差 GB/T 1804-m
形状公差 GB/T 1184-K
版本号 A
材 质 Q235A
表面处理 镀硬铬
图 号 PLATE
模型名称 PLATE"""

    def extract(draft, code, data):
        import hashlib
        return dict(plate_pdf.compare_text(draft, code, text), pdf_sha256=hashlib.sha256(data).hexdigest())

    monkeypatch.setattr(plate_pdf, "compare_pdf", extract)
    monkeypatch.setattr("cadmcp.gateway.drawing_pool._available", lambda: {"available_commit_mb": 10000})
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "ws"))
    svc.policy.read_allow.append(tmp_path)
    args = dict(file=str(source), name="Bound", expected_sha256=_sha256(source))
    with pytest.raises(CadError, match="requires explicit"):
        svc.draft_step_plate(**args, material="Q235A")
    with pytest.raises(CadError, match="companion PDF path"):
        svc.draft_step_plate(**args, material="Q235", expected_pdf_sha256=_sha256(pdf))
    draft = svc.draft_step_plate(**args, material="Q235A", material_density_kg_m3=7850,
                                 pdf=str(pdf), expected_pdf_sha256=_sha256(pdf))
    assert draft["status"] == "hold"
    assert draft["source_review"]["issues"] == ["bore_mm_conflict"]
    evidence = draft["source_review"]["tolerance_evidence"]
    assert evidence["general_tolerance"] == {"grade": "GB/T 1804-m", "status": "valid"}
    spec = PartSpec.model_validate(draft["part"])
    assert spec.properties["CADMCP_STEP_SHA256"] == _sha256(source)
    assert spec.properties["CADMCP_PDF_SHA256"] == _sha256(pdf)
    assert spec.material == "Q235A"
    part = resolve_part(spec)
    drawing = DrawingSpec.model_validate(draft["drawing"])
    for d in (drawing, drawing.model_copy(update={"notes": []})):
        notes = plan_part_drawing(d, part).notes
        assert sum("禁止投产" in n for n in notes) == 1
        assert sum("原图 Φ5.3，模型 Φ5.5" in n for n in notes) == 1
    svc.change_begin("Plate", target="mock-sw2024")
    svc.build(spec)
    model = svc._models()["Bound"]
    model.spec_basis_sha256 = _sha256(model.file)
    calls = []

    def measure(path):
        calls.append(path)
        return dict(_reading(), sha256=_sha256(path))

    monkeypatch.setattr(svc._target().adapter, "read_saved_plate", measure, raising=False)
    with pytest.raises(CadError, match="companion PDF"):
        svc.check_step_plate(**args)
    assert not calls
    result = svc.check_step_plate(**args, pdf=str(pdf))
    assert result["geometry_status"] == "review_only" and result["matched"] == 2
    assert result["status"] == "hold" and result["issues"] == ["source_review_hold"]
    pdf.write_bytes(b"replacement")
    with pytest.raises(CadError, match="PDF digest"):
        svc.check_step_plate(**args, pdf=str(pdf))
    assert calls == [model.file]
