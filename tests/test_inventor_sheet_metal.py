import os
from contextlib import contextmanager
from math import pi
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.inventor import drawing, sheet_metal
from cadmcp.detailing import plan_part_drawing
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from scripts.win.accept_commercial import file_digest
from test_inventor import Attributes, Collection, GeneralNotes, Parameter, Part, adapter, native_reference, point


def bracket():
    return PartSpec.model_validate({
        "name": "iv_sheet_bracket", "part_no": "IV-SM01", "title": "钣金安装支架", "material": "SPCC",
        "category": "sheet_metal", "surface_treatment": "镀锌", "parameters": {"FrontHeight": 35},
        "base": {"type": "sheet_metal", "profile": {"shape": "rect", "width": 120, "height": 80},
                 "thickness": 2, "bend_radius": 2, "k_factor": 0.44, "flanges": [
                     {"edge": "front", "length": "FrontHeight"}, {"edge": "back", "length": 25},
                 ]},
        "features": [{"feature": "hole", "name": "Mount", "type": "simple", "size": 6,
                      "positions": [[-25, 2], [18, 9]]}],
    })


class SheetPart(Part):
    SubType = sheet_metal.SUBTYPE

    def __init__(self, constants):
        super().__init__(constants)
        self.UnitsOfMeasure = NS(LengthUnits=None)
        self.features.FaceFeatures = Collection()
        self.features.FaceFeatures.CreateFaceFeatureDefinition = lambda profile: NS(Profile=profile)
        self.features.FaceFeatures.Add = self.base_face
        self.features.FlangeFeatures = Collection()
        self.features.FlangeFeatures.CreateDefinition = self.define_flange
        self.features.FlangeFeatures.Add = self.add_flange
        cd = self.ComponentDefinition
        cd.Thickness = Parameter("Thickness", "", self.user)
        cd.UnfoldMethods = NS(AddLinearUnfoldMethod=lambda name, factor: NS(
            Name=name, kFactor=factor, UnfoldMethodType=constants.kLinearUnfoldMethod))
        cd.HasFlatPattern = False
        cd.Unfold2 = self.make_flat
        cd.DataIO = NS(WriteDataToFile=self.export_dxf)
        self.models.Add(cd.Thickness)
        self.fault = None

    def create_sketch(self, plane):
        sketch = super().create_sketch(plane)
        lines = Collection()
        sketch.SketchToModelSpace = lambda position: position
        sketch.SketchLines = lines
        sketch.Profiles = NS(AddForSolid=lambda: NS(Parent=sketch))

        def rectangle(low, high):
            self.rectangle(low, high)
            corners = (low, point(high.X, low.Y), high, point(low.X, high.Y))
            for a, b in zip(corners, (*corners[1:], corners[0])):
                lines.Add(NS(StartSketchPoint=NS(Geometry=a), EndSketchPoint=NS(Geometry=b)))

        lines.AddAsTwoPointRectangle = rectangle
        return sketch

    def base_face(self, definition):
        assert definition.Direction == self.c.kPositiveExtentDirection
        feature = NS(Definition=definition, Suppressed=False, Type=1)
        self.features.append(feature)
        self.features.FaceFeatures.append(feature)
        self.Update2(False)
        return feature

    def define_flange(self, edges, reference, angle, placement, length):
        assert len(edges) == 1 and reference == self.c.kReferencePlaneThroughSelectedEdge and angle == "90 deg"
        assert placement == self.c.kInwardDirection
        edge = edges[0]
        y = edge.StartVertex.Point.Y
        assert edge.StopVertex.Point.Y == y and abs(y) == 4 and length.endswith("front" if y < 0 else "back")
        result = NS(HeightExtent=NS(Distance=Parameter(f"d{len(self.models)}", length, self.user)))

        def set_extent(expression, direction, datum):
            assert direction == self.c.kPositiveExtentDirection and datum == self.c.kHeightDatumOuterOrtho
            result.HeightExtent.Distance.Expression = expression

        result.SetDistanceHeightExtent = set_extent
        return result

    def add_flange(self, definition):
        assert definition.BendRadius == sheet_metal.RADIUS and not definition.ApplyAutoMitering
        result = NS(Definition=definition, Suppressed=False, Type=1)
        self.models.Add(definition.HeightExtent.Distance)
        self.features.append(result)
        self.features.FlangeFeatures.append(result)
        self.Update2(False)
        return result

    def edge(self, a, b):
        return NS(GeometryType=self.c.kLineSegmentCurve, StartVertex=NS(Point=a), StopVertex=NS(Point=b))

    def make_flat(self, face):
        cd = self.ComponentDefinition
        assert face.Geometry.RootPoint.Z == cd.Thickness.Value
        cd.HasFlatPattern = True
        cd.FlatPattern = NS(ExitEdit=lambda: None)
        self.Update2(False)

    def Update2(self, accept_errors):
        cd, c = self.ComponentDefinition, self.c
        thickness, radius = cd.Thickness.Value, self.user.Item(sheet_metal.RADIUS).Value
        heights = [f.Definition.HeightExtent.Distance.Value for f in self.features.FlangeFeatures]
        if thickness <= 0 or (heights and min(heights) <= thickness + radius):
            return False
        left, right = self.low.X, self.high.X
        front, rear = self.low.Y, self.high.Y
        corners = [point(left, front, thickness), point(right, front, thickness),
                   point(right, rear, thickness), point(left, rear, thickness)]
        edges = Collection(self.edge(a, b) for a, b in zip(corners, (*corners[1:], corners[0])))
        faces = Collection([NS(SurfaceType=c.kPlaneSurface, Geometry=NS(RootPoint=point(0, 0, thickness), Normal=point(0, 0, 1)),
                               Edges=edges)])
        for _ in heights:
            faces.extend(NS(SurfaceType=c.kCylinderSurface, Geometry=NS(Radius=r, AxisVector=point(1, 0, 0)))
                         for r in (radius, radius + thickness))
        cd.SurfaceBodies = Collection([NS(Faces=faces, IsSolid=True)])
        cd.RangeBox = NS(MinPoint=self.low, MaxPoint=point(right, rear, max(heights or [thickness])))
        width, length = right - left, rear - front
        openings = [h.HoleDiameter.Value / 2 for h in self.holes for _ in h.HoleCenterPoints]
        setback = radius + thickness
        straight = length + sum(height - 2 * setback for height in heights)
        volume = width * (straight * thickness + len(heights) * pi / 4 * (setback ** 2 - radius ** 2))
        cd.MassProperties.Volume = volume - thickness * sum(pi * r ** 2 for r in openings)
        if cd.HasFlatPattern:
            flat = cd.FlatPattern
            allowance = pi / 2 * (radius + float(cd.UnfoldMethod.kFactor) * thickness)
            flange_heights = {f.Name.removeprefix("Flange_"): f.Definition.HeightExtent.Distance.Value
                              for f in self.features.FlangeFeatures}
            low = front - (flange_heights["front"] + allowance - 2 * setback) if "front" in flange_heights else front
            high = rear + flange_heights["back"] + allowance - 2 * setback if "back" in flange_heights else rear
            flat.Length, flat.Width = width, high - low
            if self.fault == "stale-flat":
                flat.Width += 0.1
            vertices = [point(x, y, thickness) for x, y in ((left, low), (right, low), (right, high), (left, high))]
            outer = Collection(self.edge(a, b) for a, b in zip(vertices, vertices[1:] + vertices[:1]))
            loops = Collection([NS(IsOuterEdgeLoop=True, Edges=outer)])
            for hole in self.holes:
                for p in hole.HoleCenterPoints:
                    center = p.Geometry3d
                    offset = 0.1 if self.fault == "stale-native-hole" else 0
                    edge = NS(GeometryType=c.kCircleCurve, Geometry=NS(
                        Center=point(center.X + offset, center.Y, thickness), Radius=hole.HoleDiameter.Value / 2))
                    loops.Add(NS(IsOuterEdgeLoop=False, Edges=Collection([edge])))
            flat.TopFace = NS(EdgeLoops=loops, Geometry=NS(Normal=point(0, 0, 1)), IsParamReversed=False)
            bend_inset = setback - allowance / 2
            bend_positions = {"front": front + bend_inset, "back": rear - bend_inset}
            offset = 0.1 if self.fault == "stale-native-bend" else 0
            lines = Collection(self.edge(point(left, bend_positions[edge] + offset, thickness),
                                         point(right, bend_positions[edge] + offset, thickness))
                               for edge in flange_heights)
            flat.GetEdgesOfType = lambda edge_type, top: lines if edge_type == c.kBendUpFlatPatternEdge and top else Collection()
        return True

    def export_dxf(self, options, output):
        assert "AcadVersion=2007" in options and "MergeProfilesIntoPolyline=True" in options
        assert "TrimCenterlinesAtContour=True" in options
        flat = self.ComponentDefinition.FlatPattern
        perimeter, *cutouts = flat.TopFace.EdgeLoops
        origin = perimeter.Edges[0].StartVertex.Point

        def xy(p):
            x, y = (p.X - origin.X) / 0.1, (p.Y - origin.Y) / 0.1
            if self.fault == "rotated-dxf":
                return 173 - y, 11 + x
            if self.fault == "reflected-dxf":
                return -x, y
            return x, y

        pairs = [(0, "SECTION"), (2, "ENTITIES"), (0, "LWPOLYLINE"), (8, "CUT_OUTER"), (70, 1), (90, 4)]
        for i, edge in enumerate(perimeter.Edges):
            x, y = xy(edge.StartVertex.Point)
            pairs.extend([(10, x + int(i == 2 and self.fault == "distorted-dxf-outline")), (20, y)])
        lines = flat.GetEdgesOfType(self.c.kBendUpFlatPatternEdge, True)
        for i, edge in enumerate(lines):
            if i == 0 and self.fault == "missing-dxf-bend":
                continue
            a, b = xy(edge.StartVertex.Point), xy(edge.StopVertex.Point)
            offset = int(i == 0 and self.fault == "shifted-dxf-bend")
            layer = "BEND_DOWN" if i == 0 and self.fault == "wrong-dxf-direction" else "BEND_UP"
            pairs += [(0, "LINE"), (8, layer), (10, a[0]), (20, a[1] + offset), (11, b[0]), (21, b[1] + offset)]
        for i, loop in enumerate(cutouts):
            circle = loop.Edges[0].Geometry
            x, y = xy(circle.Center)
            pairs += [(0, "CIRCLE"), (8, "CUT_INNER"), (10, x + int(i == 0 and self.fault == "shifted-dxf-hole")),
                      (20, y), (40, circle.Radius / 0.1)]
        pairs += [(0, "ENDSEC"), (0, "EOF")]
        Path(output).write_text("".join(f"{code}\n{value}\n" for code, value in pairs), encoding="utf-8")


@pytest.fixture
def sheet_fixture(adapter, svc, monkeypatch):
    for i, constant in enumerate(("kMillimeterLengthUnits", "kPlaneSurface", "kCylinderSurface", "kLineSegmentCurve",
                                  "kCircleCurve", "kReferencePlaneThroughSelectedEdge", "kInwardDirection",
                                  "kHeightDatumOuterOrtho", "kLinearUnfoldMethod", "kBendUpFlatPatternEdge",
                                  "kBendDownFlatPatternEdge"), 100):
        setattr(adapter.c, constant, i)
    adapter.app.TransientObjects.CreateEdgeCollection = Collection
    doc = SheetPart(adapter.c)

    @contextmanager
    def opened(path, **kwargs):
        assert path == Path(doc.FullFileName)
        yield doc

    monkeypatch.setattr(adapter, "_new_document", lambda kind: doc if kind == "sheet_metal" else pytest.fail(kind))
    monkeypatch.setattr(adapter, "_document", opened)
    svc.targets["inventor2026"] = Target("inventor2026", adapter)
    svc.change_begin("InventorSheet", target="inventor2026")
    return adapter, svc, doc


def test_inventor_sheet_native_flange_edit_and_dxf(sheet_fixture):
    adapter, svc, doc = sheet_fixture
    spec = bracket()
    built = svc.build(spec)
    assert built["regen"]["status"] == "ok" and built["rules"]["passed"], built
    path = Path(built["file"])
    before = svc.open_existing(str(path), native_readback=True)
    assert before["bbox_mm"] == pytest.approx([120, 80, 35])
    assert before["flat_pattern_mm"] == pytest.approx([120, 124 + 2 * pi / 2 * (2 + 0.44 * 2)])
    assert before["sheet_metal"]["flat_hole_diameters_mm"] == pytest.approx([6, 6])
    assert [tuple(hole["center_mm"]) for hole in before["sheet_metal"]["developed_geometry"]["holes"]] == [
        pytest.approx((-25, 2)), pytest.approx((18, 9)),
    ]
    edits = [{"op": "set_variable", "name": name, "value": value}
             for name, value in (("CADMCP_FlangeHeight_front", 42), ("CADMCP_Dia_Mount", 7))]
    changed = svc.edit_existing(path.name, edits)
    assert changed["applied"], changed
    after = svc.open_existing(str(path), native_readback=True)
    assert after["flat_pattern_mm"][1] == pytest.approx(before["flat_pattern_mm"][1] + 7)
    assert after["sheet_metal"]["flat_hole_diameters_mm"] == pytest.approx([7, 7])
    dxf = Path(svc.export(spec.name, "dxf")["file"])
    assert {"CUT_OUTER", "CUT_INNER", "BEND_UP"} <= set(dxf.read_text(encoding="utf-8").splitlines())
    doc.fault = "rotated-dxf"
    adapter.export(path, "dxf", dxf)
    good = file_digest(dxf)
    for fault in ("missing-dxf-bend", "shifted-dxf-bend", "shifted-dxf-hole", "wrong-dxf-direction",
                  "distorted-dxf-outline", "reflected-dxf"):
        doc.fault = fault
        with pytest.raises(CadError, match="differ from the native developed blank|Developed outline"):
            adapter.export(path, "dxf", dxf)
        assert file_digest(dxf) == good, fault
    before_edit = file_digest(path)
    for fault in ("stale-flat", "stale-native-hole", "stale-native-bend"):
        doc.fault = fault
        rejected = svc.edit_existing(path.name, [{"op": "set_variable", "name": "CADMCP_FlangeHeight_front", "value": 44}])
        assert not rejected["applied"] and "Inventor developed" in str(rejected["regen"]), (fault, rejected)
        assert file_digest(path) == before_edit, fault
        doc.fault = None
        doc.user.Item(sheet_metal.HEIGHT + "front").Value = 4.2
        assert doc.Update2(False)


def test_inventor_flat_idw_uses_native_bend_edges(sheet_fixture, monkeypatch, tmp_path):
    adapter, svc, part_doc = sheet_fixture
    spec = bracket()
    built = Path(svc.build(spec)["file"])
    model = resolve_part(spec)
    plan = plan_part_drawing(DrawingSpec.model_validate({
        "model": spec.name, "views": [{"type": "front"}, {"type": "top"}, {"type": "flat_pattern"}],
        "title_block": {"designer": "QA"},
    }), model)
    plan.name = "Bracket"
    c = adapter.c
    c.kLineSegmentCurve2d, c.kCircleCurve2d = 10, 11
    c.kStartPointIntent, c.kEndPointIntent, c.kMidPointIntent = 20, 21, 22
    c.kCustomDrawingSheetSize, c.kDefaultPageOrientation, c.kStringType = 15, 16, 17
    c.kDefaultViewOrientation, c.kHiddenLineRemovedDrawingViewStyle = 30, 31
    c.kBendUpEdge, c.kBendDownEdge = 40, 41
    adapter.app.TransientObjects.CreateNameValueMap = lambda: NS(Add=lambda key, value: options.update({key: value}))
    options = {}
    views, dimensions, bends = Collection(), Collection(), Collection()
    notes = GeneralNotes()

    def outline(view, layout):
        x, y = (v * 0.1 for v in layout.origin_on_sheet)
        w, h = (v * 0.05 for v in layout.size_mm)
        points = [point(x - w, y - h), point(x + w, y - h), point(x + w, y + h), point(x - w, y + h)]
        return Collection(line(view, a, b) for a, b in zip(points, (*points[1:], points[0])))

    def line(view, a, b, edge_type=0):
        mid = point((a.X + b.X) / 2, (a.Y + b.Y) / 2)
        segment = NS(GeometryType=c.kLineSegmentCurve2d, Visible=True, StartPoint=a, EndPoint=b)
        return NS(ProjectedCurveType=c.kLineSegmentCurve2d, Parent=view, EdgeType=edge_type,
                  StartPoint=a, EndPoint=b, MidPoint=mid, positions={20: a, 21: b, 22: mid},
                  Segments=Collection([segment]))

    def folded(sheet, source, layout, adapter, midpoint, **kwargs):
        view = NS(Name=layout.type, IsFlatPatternView=False)
        view.DrawingCurves = outline(view, layout)
        views.Add(view)
        return view

    def flat(source, center, scale, orientation, style, _, camera, option_map):
        assert source is part_doc and options == {"SheetMetalFoldedModel": False} and orientation == c.kDefaultViewOrientation
        layout = next(v for v in plan.views if v.type == "flat_pattern")
        w, h = (value * 0.1 for value in layout.size_mm)
        view = NS(Width=w, Height=h, Scale=scale, Center=center, Rotation=0, IsFlatPatternView=True,
                  ReferencedDocumentDescriptor=NS(ReferencedDocument=source))
        view.DrawingCurves = outline(view, layout)
        u0, u1, v0, v1 = model.flat_box
        for bend in model.bends:
            y = center.Y + (bend["flat_pos"] - (v0 + v1) / 2) * scale * 0.1
            view.DrawingCurves.Add(line(view, point(center.X - w / 2, y), point(center.X + w / 2, y), c.kBendUpEdge))
        for hole in model.holes:
            for u, v in hole.flat_uv:
                p = point(center.X + (u - (u0 + u1) / 2) * scale * 0.1, center.Y + (v - (v0 + v1) / 2) * scale * 0.1)
                circle = NS(Center=p, Radius=hole.drill * scale * 0.05)
                segment = NS(GeometryType=c.kCircleCurve2d, Visible=True, Geometry=circle)
                view.DrawingCurves.Add(NS(ProjectedCurveType=c.kCircleCurve2d, EdgeType=0,
                                          CenterPoint=p, Segments=Collection([segment])))
        views.Add(view)
        return view

    def linear(_, a, b, orient):
        axis = "X" if orient == c.kHorizontalDimensionType else "Y"
        dim = NS(ModelValue=abs(getattr(a, axis) - getattr(b, axis)) / plan.scale, Attached=True, HideValue=False,
                 ModelValueOverridden=False, AttributeSets=Attributes())
        dimensions.Add(dim)
        return dim

    def bend_note(edge):
        assert edge.EdgeType == c.kBendUpEdge
        note = NS(Text="UP 90° R2", BendEdge=edge, HideValue=False, AttributeSets=Attributes())
        bends.append(note)
        return note

    def folded_dimension(dim, *_args, **_kwargs):
        value = dim.extra["through_diameter"]["mm"] if dim.kind == "callout" else dim.value
        dimension = NS(ModelValue=value * 0.1, Attached=True, HideValue=False, ModelValueOverridden=False,
                       AttributeSets=Attributes())
        dimensions.Add(dimension)
        return dimension, "diameter" if dim.kind == "callout" else dim.kind, value

    views.AddBaseView = flat
    bends.Add = bend_note
    dimensions.AddLinear = linear
    native = NS(DrawingViews=views, DrawingDimensions=NS(GeneralDimensions=dimensions, OrdinateDimensions=Collection()),
                DrawingNotes=NS(BendNotes=bends, GeneralNotes=notes, HoleThreadNotes=Collection()),
                Activate=lambda: None, AddDefaultBorder=lambda: None, PartsLists=Collection(), Balloons=Collection(),
                CreateGeometryIntent=lambda curve, intent: curve.positions[intent])
    sheets = Collection()
    sheets.Add = lambda *args: (sheets.append(native), native)[1]
    doc = NS(Sheets=sheets, AttributeSets=Attributes(), Update2=lambda _: True, RequiresUpdate=False,
             File=NS(ReferencedFileDescriptors=Collection([native_reference(built)])),
             SaveAs=lambda path, _: Path(path).write_bytes(b"native drawing"), Close=lambda _: None)
    monkeypatch.setattr(adapter, "_new_document", lambda kind: doc)
    monkeypatch.setattr(drawing, "_create_view", folded)
    monkeypatch.setattr(drawing, "_native_dimension", folded_dimension)
    result = adapter.build_drawing(plan, built, tmp_path, model)
    assert set(result.extra["rendered"]["dim_refs"]) == {dim.ref for dim in plan.dims}
    readback = drawing.read_drawing(doc, c, adapter=adapter)
    assert readback["flat_pattern_views"] == 1 and not readback["dangling"]
    assert {row["name"] for row in readback["bend_notes"] if row["associative"]} == {"bend0", "bend1"}
    assert readback["flat_geometry"]["bounds_mm"][1] == pytest.approx(model.flat_box[2:])
    assert len(readback["flat_geometry"]["holes"]) == 2
    adapter._check_delivery_drawing(doc)

    first, second = bends
    correct_edge = first.BendEdge
    first.BendEdge = second.BendEdge
    assert drawing.read_drawing(doc, c, adapter=adapter)["dangling"] > 0
    with pytest.raises(CadError, match="lost its flat view or native bend annotations"):
        adapter._check_delivery_drawing(doc)
    first.BendEdge = correct_edge
    size = next(d for d in dimensions if d.AttributeSets.Item("CADMCP").Item("Ref").Value == "flat_h")
    size.ModelValue += 0.1
    with pytest.raises(CadError, match="flat drawing dimensions"):
        adapter._check_delivery_drawing(doc)
    size.ModelValue -= 0.1
    correct_edge.Segments.Item(1).Visible = False
    with pytest.raises(CadError, match="hides, clips or distorts"):
        adapter._check_delivery_drawing(doc)
    correct_edge.Segments.Item(1).Visible = True
    correct_edge.StartPoint.Y += 0.1
    with pytest.raises(CadError, match="no longer matches"):
        adapter._check_delivery_drawing(doc)
    correct_edge.StartPoint.Y -= 0.1
    outline = views.Item("flat_pattern").DrawingCurves.Item(1).Segments.Item(1)
    outline.Visible = False
    with pytest.raises(CadError, match="Developed outline"):
        adapter._check_delivery_drawing(doc)
    outline.Visible = True
    hole = next(curve for curve in views.Item("flat_pattern").DrawingCurves if curve.ProjectedCurveType == c.kCircleCurve2d)
    hole.Segments.Item(1).Geometry.Center.X += 0.1
    with pytest.raises(CadError, match="no longer matches"):
        adapter._check_delivery_drawing(doc)
    hole.Segments.Item(1).Geometry.Center.X -= 0.1
    part_doc.user.Item(sheet_metal.HEIGHT + "front").Value += 0.7
    assert part_doc.Update2(False)
    with pytest.raises(CadError, match="no longer matches"):
        adapter._check_delivery_drawing(doc)


def test_native_inventor_sheet_metal_release_and_dxf(tmp_path):
    config = os.environ.get("CADMCP_INVENTOR_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_INVENTOR_TEST_CONFIG to run against licensed Inventor")
    policy = tmp_path / "policy.yaml"
    policy.write_text("{}\n", encoding="utf-8")
    svc = CadService.from_config(config, str(policy), str(tmp_path / "workspaces"))
    target = next((t.id for t in svc.targets.values() if t.adapter.cad == "inventor" and int(t.adapter.version) >= 2025), None)
    assert target, svc.list_targets()
    svc.change_begin("InventorSheetRelease", target=target)
    spec = bracket()
    part = Path(svc.build(spec)["file"])
    draft = svc.build(DrawingSpec(model=spec.name, title_block={"designer": "CADMCP"}))
    assert draft["rules"]["passed"], draft
    drawing = Path(draft["file"])
    assert drawing.stem in svc.set_parameters(spec.name, {"FrontHeight": 37})["rebuilt_dependents"]
    released = Path(svc.commit("A")["release"])
    native = released / part.name
    archive_drawing = released / drawing.name
    hashes = {path: file_digest(path) for path in (native, archive_drawing)}
    model = svc.open_existing(str(native), native_readback=True)
    assert model["bbox_mm"] == pytest.approx([120, 80, 37])
    assert model["sheet_metal"]["bend_count"] == 2
    detail = svc.open_existing(str(archive_drawing), native_readback=True)
    assert detail["references"] == [str(native)]
    assert detail["flat_pattern_views"] == 1 and not detail["dangling"] and len(detail["bend_notes"]) == 2
    model_blank = model["sheet_metal"]["developed_geometry"]
    for actual, expected in zip(detail["flat_geometry"]["holes"], model_blank["holes"], strict=True):
        assert actual["center_mm"] == pytest.approx(expected["center_mm"], abs=0.02)
        assert actual["diameter_mm"] == pytest.approx(expected["diameter_mm"], abs=0.02)
    assert Path(svc.export_release(str(native), "dxf")["file"]).is_file()
    assert Path(svc.export_release(str(archive_drawing), "pdf")["file"]).read_bytes().startswith(b"%PDF-")

    updated = svc.edit_existing(part.name, [{"op": "set_variable", "name": name, "value": value}
                                           for name, value in ((sheet_metal.HEIGHT + "front", 42), ("CADMCP_Dia_Mount", 7))])
    assert updated["applied"] and updated["rules"]["passed"], updated
    assert drawing.name in {row["file"] for row in updated["refreshed"] if row["status"] == "ok"}
    work = svc.open_existing(str(part), native_readback=True)
    assert work["bbox_mm"] == pytest.approx([120, 80, 42], abs=0.02)
    assert work["sheet_metal"]["flat_hole_diameters_mm"] == pytest.approx([7, 7], abs=0.02)
    revised = svc.open_existing(str(drawing), native_readback=True)
    assert revised["references"] == [str(part)] and not revised["dangling"]
    assert len(revised["flat_geometry"]["holes"]) == 2
    assert [row["diameter_mm"] for row in revised["flat_geometry"]["holes"]] == pytest.approx([7, 7], abs=0.02)
    assert {row["name"] for row in revised["bend_notes"] if row["associative"]} == {"bend0", "bend1"}
    original = {row["name"]: row["value_mm"] for row in detail["dimensions"]}
    measured = {row["name"]: row["value_mm"] for row in revised["dimensions"]}
    assert measured["flat_w"] == pytest.approx(original["flat_w"], abs=0.02)
    for name in ("flat_h", "flat_bend0", "flat_bend1"):
        assert measured[name] == pytest.approx(original[name] + 5, abs=0.02)
    assert Path(svc.export(spec.name, "dxf")["file"]).is_file()
    assert Path(svc.export(drawing.stem, "pdf")["file"]).read_bytes().startswith(b"%PDF-")
    checkpoint = svc.checkpoint("saved native flange and hole edits")["checkpoint"]
    work_hashes = {path: file_digest(path) for path in (part, drawing)}
    next_edit = svc.edit_existing(part.name, [{"op": "set_variable", "name": sheet_metal.HEIGHT + "front", "value": 44}])
    assert next_edit["applied"] and next_edit["rules"]["passed"], next_edit
    assert svc.open_existing(str(part), native_readback=True)["bbox_mm"] == pytest.approx([120, 80, 44], abs=0.02)
    svc.rollback(checkpoint)
    assert {path: file_digest(path) for path in work_hashes} == work_hashes
    assert svc.open_existing(str(part), native_readback=True)["bbox_mm"] == pytest.approx([120, 80, 42], abs=0.02)
    restored = svc.open_existing(str(drawing), native_readback=True)
    assert restored["references"] == [str(part)] and not restored["dangling"]
    assert restored["dimensions"] == revised["dimensions"] and restored["bend_notes"] == revised["bend_notes"]
    assert {path: file_digest(path) for path in hashes} == hashes
