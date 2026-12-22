"""Readbacks that must fail before a new plate PDF can be published."""
import hashlib
from contextlib import closing
from math import pi, radians
from pathlib import Path
from types import SimpleNamespace as NS

import pypdfium2 as pdfium
import pytest
from fake_pdf import add_pdf_balloon_text

from cadmcp.adapters.solidworks.compile import SW_VIEW, compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.hole_dimensions import verify_printed_counts
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.pdf_deviations import verify_printed_deviations


def drawing(slots=False):
    groups = [dict(feature="hole", name="Taps", type="tapped", size="M4",
                   positions=[[0, y] for y in (-12, -4, 4, 12)])]
    for i, y in enumerate((10, -10)):
        detail = (dict(type="slot", slot_angle=90 * i, slot_length=2) if slots else
                  dict(type="simple", diameter_tolerance=dict(lower=-.05, upper=.05)))
        groups.append(dict(feature="hole", name=f"Row{i}", size=5 + i, **detail,
                           positions=[[-12, y], [12, y]]))
    part = resolve_part(PartSpec.model_validate(dict(
        name="Plate", title="Plate", part_no="TEST-01", material="Q235", surface_treatment="none",
        base=dict(type="extrude", profile=dict(shape="rect", width=40, height=39), thickness=5),
        features=groups)))
    plan = plan_part_drawing(DrawingSpec(model="Plate", sheet="A3", hole_table=False), part)
    assert plan.sections
    return compile_model_drawing(plan, "Plate.SLDPRT", part, {}, "cut")[-1].args


def circle(x, y, diameter):
    curve = NS(IsCircle=lambda: True, CircleParams=(x / 1000, y / 1000, .005, 0, 0, 1, diameter / 2000))
    return NS(GetCurve=lambda: curve)


def fixture(export, file):
    # Recreate the persisted identifiers independently of dimension enumeration order.
    recipe = export["expected_hole_dimensions"]
    displays = {}
    bindings = {}
    ids = {}

    def add(ref, value, kind, targets, prefix="", suffix="", entity_type=1):
        key = f"D{len(displays) + 1}@View1"
        tol = NS(Type=2, GetMinValue=lambda: -.00005, GetMaxValue=lambda: .00005)
        dim = NS(FullName=key + "@Reopened", SystemValue=value / 1000, Tolerance=tol)
        ann = NS(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=lambda: targets,
                 GetAttachedEntityTypes=lambda: [entity_type] * len(targets))
        displays[ref] = NS(Type2=kind, ShowDimensionValue=True, GetAnnotation=lambda: ann,
                           GetText=lambda field: prefix if field == 1 else suffix, GetPrimaryTolPrecision2=2,
                           GetDimension2=lambda _: dim, GetOverride=lambda: False)
        return key + "@Original"

    for group in recipe["groups"]:
        axis = 0 if group["orient"] == "h" else 1
        entries = bindings[group["view"], group["orient"]] = []
        for ref, value in group["values"].items():
            target = NS(GetPoint=lambda: (-.020, -.0195, .005))
            if "axis" in group and value:
                xy, diameter = next((xy, d) for xy, d in recipe["circles"]
                                    if abs(xy[axis] - group["origin_mm"] - value) < 1e-6)
                target = circle(*xy, diameter)
            key = add(ref, value, 7 + axis, [target], entity_type=1 if value else 3)
            x, y = (140, 80 + 2 * value) if axis else (40 + 2 * value, 75)
            data = NS(GetTextCount=lambda: 1, GetTextAtIndex=lambda _, v=value: f"{v:g}",
                      GetTextPositionAtIndex=lambda _, p=(x / 1000, y / 1000, 0): p,
                      GetTextAngleAtIndex=lambda _, a=axis: 0 if a else pi / 2,
                      GetTextHeightAtIndex=lambda _: .0035)
            displays[ref].GetDisplayData = lambda d=data: d
            entries.append(dict(ref=ref, name=key))
    ids["Taps.pitch"] = add("Taps.pitch", 24., 12, [circle(0, y, 3.3) for y in (-12, 12)], "3×8(=", ")")
    pitch = displays["Taps.pitch"]
    pitch.GetDisplayData = lambda: NS(
        GetTextCount=lambda: 1,
        GetTextAtIndex=lambda _: f"{pitch.GetText(1)}{pitch.GetDimension2(0).SystemValue * 1000:g}{pitch.GetText(2)}",
        GetTextPositionAtIndex=lambda _: (.011, .12, 0), GetTextAngleAtIndex=lambda _: pi / 2,
        GetTextHeightAtIndex=lambda _: .0035)
    if recipe["diameters"]:
        for i, y in enumerate((10, -10)):
            add(f"Row{i}", 5 + i, 6, [circle(-12, y, 5 + i)], "2×<MOD-DIAM>", " 通")

    events = []
    view = NS(Name="View1", Angle=0., GetOrientationName=lambda: "*Front",
              GetDisplayDimensions=lambda: list(reversed(displays.values())))
    ex = SwExecutor.__new__(SwExecutor)
    ex.saved_path = file
    ex.c = NS()
    ex.pythoncom = NS(com_error=OSError)
    ex._qi = lambda obj, _: obj
    ex.model = NS(GetViews=lambda: [[NS(), view]])
    ex.readback = dict(ordinate_groups=bindings, pitch_dimensions=ids)
    if source := recipe.get("identity"):
        model = Path(source["model"]).resolve()
        ex.model.GetPathName = lambda: str(file)
        ex.model.GetCustomInfoValue = lambda *_: source["part_no"]
        view.ReferencedDocument = NS(GetPathName=lambda: str(model), GetCustomInfoValue=ex.model.GetCustomInfoValue)
        views = [view]
        for role in source["roles"]:
            if role != "top":
                name, angle = SW_VIEW[role]
                views.append(NS(Name=role, ReferencedDocument=view.ReferencedDocument, Angle=radians(angle),
                                GetOrientationName=lambda s=name: s, GetDisplayDimensions=lambda: []))
        ex.model.GetViews = lambda: [[NS(), *views]]
        ex.readback["plate_identity"] = dict(model=str(model), part_no=source["part_no"],
                                             views=sorted(v.Name for v in views), require_title=source["require_title"])
    ex.sw = NS(GetOpenDocumentByName=lambda _: None)
    ex.op_close_document = lambda: events.append("close")
    ex.op_open_document = lambda path, readonly: events.append(("reopen", readonly))
    ex.export_copy = lambda *a, **kw: events.append("print") or {}
    return ex, displays, events


@pytest.mark.parametrize("slots", [False, True])
def test_after_reopen_before_export(tmp_path, slots):
    export = drawing(slots)
    ex, _, events = fixture(export, tmp_path / "Plate.SLDDRW")
    sent = {}
    ex.export_copy = lambda *a, **kw: sent.update(kw) or events.append("print") or {}
    proof = ex.op_export(**export)["inspection"]["saved_hole_dimensions"]
    assert events == ["close", ("reopen", True), "print"]
    assert len(proof["coordinates"]) == 8
    assert sent["expected_ordinate_labels"] == proof["ordinate_labels"]
    assert len(proof["ordinate_labels"]) == 8
    assert {label["orient"] for label in proof["ordinate_labels"] if label["text"] == "0"} == {"h", "v"}
    assert set(proof["pitches"]) == {"Taps.pitch"}
    assert sent["expected_pitch_labels"] == proof["pitch_labels"]
    assert sent["expected_pitch_labels"][0]["text"] == "3×8(=24)"
    if slots:
        assert not proof["diameters"] and len(export["reverse_counterbores"]) == 3
    else:
        assert [row["hole_count"] for row in proof["diameters"]] == [2, 2]
        assert len(export["expected_deviations"]) == 2


@pytest.mark.parametrize("fault", ["lost_zero", "coordinate", "wrong_hole", "axis", "hidden", "override",
                                   "rounded", "wrong_zero", "missing_anchor",
                                   "missing_binding", "pitch", "pitch_edge", "count", "diameter_edge",
                                   "tolerance", "precision", "missing_diameter"])
def test_saved_defect_blocks_print(tmp_path, fault):
    export = drawing()
    ex, dims, events = fixture(export, tmp_path / "Plate.SLDDRW")
    coordinate = dims["ord:top.x=8"]
    if fault == "lost_zero":
        del dims["ord:top.y=0"]
    if fault == "coordinate":
        coordinate.GetDimension2(0).SystemValue += .001
    if fault == "rounded":
        dims["ord:top.y=9.5"].GetDisplayData().GetTextAtIndex = lambda _: "10"
    if fault == "wrong_zero":
        dims["ord:top.x=0"].GetDisplayData().GetTextAtIndex = lambda _: "1"
    if fault == "missing_anchor":
        coordinate.GetDisplayData().GetTextPositionAtIndex = lambda _: None
    if fault == "wrong_hole":
        coordinate.GetAnnotation().GetAttachedEntities3 = lambda: [circle(12, 10, 5)]
    if fault == "axis":
        coordinate.Type2 = 8
    if fault == "hidden":
        coordinate.GetAnnotation().Visible = 0
    if fault == "override":
        coordinate.GetOverride = lambda: True
    if fault == "missing_binding":
        ex.readback["ordinate_groups"].clear()
    if fault == "pitch":
        dims["Taps.pitch"].GetText = lambda f: "2×12(=" if f == 1 else ")"
    if fault == "pitch_edge":
        dims["Taps.pitch"].GetAnnotation().GetAttachedEntities3 = lambda: [circle(0, y, 3.3) for y in (-4, 12)]
    if fault == "count":
        dims["Row0"].GetText = lambda f: "3×<MOD-DIAM>" if f == 1 else " 通"
    if fault == "diameter_edge":
        dims["Row0"].GetAnnotation().GetAttachedEntities3 = lambda: [circle(-12, -10, 5)]
    if fault == "tolerance":
        dims["Row0"].GetDimension2(0).Tolerance.GetMaxValue = lambda: .00006
    if fault == "precision":
        dims["Row0"].GetPrimaryTolPrecision2 = 1
    if fault == "missing_diameter":
        del dims["Row0"]
    with pytest.raises(OpFailed):
        ex.op_export(**export)
    assert events == ["close", ("reopen", True)]


@pytest.mark.parametrize("fault", [None, "wrong", "hidden", "offset", "missing", "split", "changed_pdf"])
def test_real_pdf_quantity_shares_the_nominal_limit_location(tmp_path, fault):
    path = tmp_path / "counts.pdf"
    with closing(pdfium.PdfDocument.new()) as doc, closing(doc.new_page(240, 240)) as page:
        for text, xy in [("-0.05", (31, 18.8)), ("5", (26, 20)), ("+0.05", (31, 21.2))]:
            add_pdf_balloon_text(page, text, xy)
        if fault == "split":
            add_pdf_balloon_text(page, "2", (20, 20))
            add_pdf_balloon_text(page, "×", (21.7, 20))
        elif fault != "missing":
            add_pdf_balloon_text(page, "3×" if fault == "wrong" else "2×",
                                 (21, 30 if fault == "offset" else 20), visible=fault != "hidden")
        page.gen_content()
        doc.save(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    expected = [dict(ref="Pair", nominal=5, lower=-.05, upper=.05)]
    # All of these prints have correct nominal and upper/lower numerals.
    limits = verify_printed_deviations(path, expected, digest)
    if fault == "changed_pdf":
        path.write_bytes(path.read_bytes() + b"\n")
    if fault in (None, "split"):
        assert verify_printed_counts(path, limits, {"Pair": 2}) == {"Pair": 2}
    else:
        with pytest.raises(ValueError):
            verify_printed_counts(path, limits, {"Pair": 2})
