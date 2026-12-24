import os
from contextlib import contextmanager
from dataclasses import replace
from html import unescape
from math import hypot, pi
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.inventor import assembly, bom, drawing, shaft_drawing
from cadmcp.adapters.inventor.adapter import InventorAdapter
from cadmcp.adapters.inventor.plate import read_positioned_plate
from cadmcp.detailing import plan_assembly_drawing, plan_part_drawing
from cadmcp.edit import check_edits, parse_edits
from cadmcp.errors import CadError
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.assembly_resolve import SourceInfo, resolve_assembly
from cadmcp.ir.plate_revision import HoleMove
from cadmcp.ir.resolve import resolve_part
from scripts.win.accept_commercial import fixture, hollow_shaft_fixture, require_inventor_shaft_section


class Collection(list):
    @property
    def Count(self):
        return len(self)

    def Item(self, index):
        return self[index - 1] if isinstance(index, int) else next(item for item in self if item.Name == index)

    Add = list.append


class Attributes(Collection):
    def NameIsUsed(self, name):
        return any(entry.Name == name for entry in self)

    def Add(self, name):
        attributes = Collection()
        attributes.Name = name
        attributes.NameIsUsed = lambda key: any(item.Name == key for item in attributes)
        attributes.Add = lambda key, _, value: attributes.append(NS(Name=key, Value=value))
        self.append(attributes)
        return attributes


class GeneralNote:
    def __init__(self, position, text):
        self.Position, self.FormattedText = position, text
        self.RangeBox = NS(MinPoint=point(position.X, position.Y - 0.8))
        self.AttributeSets = Attributes()

    @property
    def Text(self):
        return unescape(self.FormattedText).replace("<Br/>", "\n")


class GeneralNotes(Collection):
    def AddFitted(self, position, text):
        note = GeneralNote(position, text)
        self.append(note)
        return note


class CustomTables(Collection):
    def Add(self, title, position, columns, count, headers, values, widths):
        rows = Collection()
        for offset in range(0, len(values), columns):
            cells = Collection(NS(Value=value) for value in values[offset:offset + columns])
            rows.Add(NS(Item=cells.Item, Visible=True))
        assert len(rows) == count
        table = NS(Title=title, Position=position, Rows=rows, AttributeSets=Attributes(),
                   Columns=Collection(NS(Title=title) for title in headers))
        table.Delete = lambda: self.remove(table)
        self.append(table)
        return table


def point(x, y, z=0):
    return NS(X=x, Y=y, Z=z)


def native_properties():
    properties = {5: NS(Value=""), 29: NS(Value="")}
    return NS(Item=lambda _: NS(ItemByPropId=properties.__getitem__))


def native_reference(file):
    return NS(FullFileName=str(file), ReferenceMissing=False, ReferenceDisabled=False, ReferenceInternalNameDifferent=False)


class UserParameters(Collection):
    def AddByValue(self, name, value, unit):
        self.append(NS(Name=name, Value=value, Expression=f"{value * 10:g} mm", Units=unit))


class Parameter:
    Units = "mm"

    def __init__(self, name, expression, user):
        self.Name, self.Expression, self.user = name, expression, user

    @property
    def Value(self):
        return self.user.Item(self.Expression).Value


class LocationParameter(Parameter):
    @property
    def Value(self):
        name, offset = self.Expression.split(" - (")
        return self.user.Item(name).Value - float(offset.removesuffix(" mm)")) / 10


class SketchPoint:
    def __init__(self, original, hole_center, c):
        self.geometry, self.hole_center, self.c = original, hole_center, c
        self.dimensions = {}

    @property
    def ConstraintStatus(self):
        assert len(self.dimensions) == 2
        return self.c.kFullyConstrainedConstraintStatus

    @property
    def Geometry3d(self):
        coords = [self.geometry.X, self.geometry.Y]
        for axis, (anchor, parameter) in self.dimensions.items():
            coords[axis] = (anchor.geometry.X, anchor.geometry.Y)[axis] + parameter.Value
        return point(*coords)


class Part:
    FullFileName = ""
    DisplayName = "fixture.ipt"
    RequiresUpdate = False
    IsModifiable = True

    def __init__(self, c):
        self.c = c
        self.AttributeSets = Attributes()
        self.user, self.models, self.features, self.holes = UserParameters(), Collection(), Collection(), Collection()
        self.features.HoleFeatures = self.holes
        self.features.ExtrudeFeatures = NS(CreateExtrudeDefinition=lambda profile, kind: self,
                                           Add=self.create_base)
        self.holes.AddDrilledByThroughAllExtent = self.create_holes
        self.ComponentDefinition = NS(Parameters=NS(UserParameters=self.user, ModelParameters=self.models),
                                      Features=self.features, Sketches=NS(Add=self.create_sketch),
                                      WorkPlanes=NS(Item=lambda i: i), MassProperties=NS(), SurfaceBodies=Collection([NS(IsSolid=True)]))
        self.File = NS(ReferencedFileDescriptors=Collection())
        self.PropertySets = native_properties()
        self.closed = 0

    def create_sketch(self, plane):
        assert plane == 3
        def constrain(anchor, target, orientation, text, driven):
            assert anchor.Construction and not anchor.hole_center and target.hole_center and not driven
            axis = {self.c.kHorizontalDim: 0, self.c.kVerticalDim: 1}[orientation]
            parameter = LocationParameter(f"d{len(self.models)}", "", self.user)
            self.models.Add(parameter)
            target.dimensions[axis] = anchor, parameter
            return NS(Parameter=parameter, Driven=False)

        return NS(SketchLines=NS(AddAsTwoPointRectangle=self.rectangle), Profiles=NS(AddForSolid=lambda: self),
                  SketchPoints=NS(Add=lambda p, hole: SketchPoint(p, hole, self.c)),
                  GeometricConstraints=NS(AddGround=lambda p: None),
                  DimensionConstraints=NS(AddTwoPointDistance=constrain))

    def rectangle(self, low, high):
        self.low, self.high = low, high

    def SetDistanceExtent(self, parameter, direction):
        assert direction == 2
        self.depth = Parameter("d0", parameter, self.user)
        self.models.Add(self.depth)

    def create_base(self, definition):
        assert definition is self
        feature = NS(Suppressed=False, Type=1, Definition=NS(Extent=NS(Distance=self.depth)))
        self.features.Add(feature)
        return feature

    def create_holes(self, points, parameter, direction):
        assert direction == 2
        diameter = Parameter(f"d{len(self.models)}", parameter, self.user)
        self.models.Add(diameter)
        feature = NS(Suppressed=False, Type=2, HoleDiameter=diameter, HoleCenterPoints=points)
        self.features.Add(feature)
        self.holes.Add(feature)
        return feature

    def Update2(self, accept_errors):
        assert not accept_errors
        x1, y1, x2, y2 = self.low.X, self.low.Y, self.high.X, self.high.Y
        annulus = sum(h.HoleCenterPoints.Count * pi * (h.HoleDiameter.Value / 2) ** 2 for h in self.holes)
        length = self.depth.Value
        for hole in self.holes:
            faces = Collection()
            for p in hole.HoleCenterPoints:
                base = p.Geometry3d
                edges = Collection(NS(GeometryType=self.c.kCircleCurve, Geometry=NS(Center=point(base.X, base.Y, z)))
                                   for z in (0, length))
                cylinder = NS(AxisVector=point(0, 0, 1), BasePoint=base, Radius=hole.HoleDiameter.Value / 2)
                faces.Add(NS(SurfaceType=self.c.kCylinderSurface, Edges=edges, Geometry=cylinder))
            hole.SideFaces = faces
        self.ComponentDefinition.RangeBox = NS(MinPoint=self.low, MaxPoint=point(x2, y2, length))
        self.ComponentDefinition.MassProperties.Volume = ((x2 - x1) * (y2 - y1) - annulus) * length
        return self.ComponentDefinition.MassProperties.Volume > 0 and length > 0

    def SaveAs(self, path, copy):
        assert not copy
        self.FullFileName = path
        self.Save2(False)

    def Save2(self, save_dependents):
        assert not save_dependents
        Path(self.FullFileName).write_text(str(self.ComponentDefinition.MassProperties.Volume), encoding="utf-8")

    def Close(self, skip_save):
        assert skip_save
        self.closed += 1


class ShaftSketch:
    def __init__(self, plane, parameters):
        self.plane, self.parameters = plane, parameters
        self.SketchCircles, self.DimensionConstraints = Collection(), Collection()
        self.SketchCircles.AddByCenterRadius = self.add_circle
        self.DimensionConstraints.AddDiameter = self.add_diameter
        self.SketchPoints = NS(Add=lambda center, _: NS(Geometry=center, Geometry3d=self.SketchToModelSpace(center)))
        self.GeometricConstraints = NS(AddGround=lambda _: None)
        self.Profiles = NS(AddForSolid=lambda: NS(Parent=self))

    def ModelToSketchSpace(self, p):
        return point(p.X, p.Y)

    def SketchToModelSpace(self, p):
        return point(p.X, p.Y, self.plane.height())

    def add_circle(self, center, radius):
        self.SketchCircles.Add(NS(CenterSketchPoint=center, Radius=radius))
        return self.SketchCircles.Item(1)

    def add_diameter(self, circle, _):
        assert circle is self.SketchCircles.Item(1)
        parameter = Parameter(f"d{len(self.parameters.ModelParameters)}", "", self.parameters.UserParameters)
        self.parameters.ModelParameters.Add(parameter)
        dimension = NS(Parameter=parameter)
        self.DimensionConstraints.Add(dimension)
        return dimension


class ShaftPart(Part):
    def __init__(self, c):
        super().__init__(c)
        cd = self.ComponentDefinition
        cd.WorkPlanes = NS(Item=lambda index: NS(height=lambda: 0),
                           AddByPlaneAndOffset=lambda plane, expression: NS(
                               height=lambda: plane.height() + sum(self.user.Item(name).Value for name in expression.split(" + "))))
        cd.Sketches = NS(Add=lambda plane: ShaftSketch(plane, cd.Parameters))
        self.extrudes = Collection()
        self.extrudes.CreateExtrudeDefinition = self.extrude_definition
        self.extrudes.Add = self.add_extrusion
        cd.Features.ExtrudeFeatures = self.extrudes

    def extrude_definition(self, profile, operation):
        definition = NS(Profile=profile, Operation=operation)

        def extent(expression, direction):
            assert direction == 2
            distance = Parameter(f"d{len(self.models)}", expression, self.user)
            self.models.Add(distance)
            definition.Extent = NS(Distance=distance)

        definition.SetDistanceExtent = extent
        return definition

    def add_extrusion(self, definition):
        feature = NS(Definition=definition, Type=1, Suppressed=False)
        self.extrudes.append(feature)
        self.features.Add(feature)
        return feature

    def Save2(self, save_dependents):
        super().Save2(save_dependents)
        self.saved_controls = {p.Name: p.Value for p in self.user}

    def Update2(self, accept_errors):
        assert not accept_errors
        if any(p.Value <= 0 for p in self.user):
            return False
        faces, volumes, diameters, ends = Collection(), [], [], []

        def cylinder(start, end, radius):
            edges = Collection([NS(GeometryType=5, Geometry=NS(Center=point(0, 0, z))) for z in (start, end)])
            geometry = NS(BasePoint=point(0, 0), AxisVector=point(0, 0, 1), Radius=radius)
            return NS(SurfaceType=6, Geometry=geometry, Edges=edges)

        bore_radius = self.holes.Item(1).HoleDiameter.Value / 2 if self.holes else 0
        for feature in self.extrudes:
            definition = feature.Definition
            sketch = definition.Profile.Parent
            start = sketch.plane.height()
            length = definition.Extent.Distance.Value
            radius = sketch.DimensionConstraints.Item(1).Parameter.Value / 2
            sketch.SketchCircles.Item(1).Radius = radius
            faces.Add(cylinder(start, start + length, radius))
            volumes.append(pi * (radius ** 2 - bore_radius ** 2) * length)
            diameters.append(radius)
            ends.append(start + length)
        radius, length = max(diameters), max(ends)
        if bore_radius:
            faces.Add(cylinder(0, length, bore_radius))
        cd = self.ComponentDefinition
        cd.SurfaceBodies = Collection([NS(IsSolid=True, Faces=faces)])
        cd.PreciseRangeBox = NS(MinPoint=point(-radius, -radius), MaxPoint=point(radius, radius, length))
        cd.MassProperties.Volume = sum(volumes)
        return cd.MassProperties.Volume > 0


@pytest.fixture
def adapter():
    adapter = InventorAdapter.__new__(InventorAdapter)
    adapter.version, adapter.templates = "2026", {}
    adapter.c = NS(kJoinOperation=1, kNewBodyOperation=9, kPositiveExtentDirection=2, kHorizontalDimensionType=1, kVerticalDimensionType=2,
                   kCenterPointIntent=3, kNumberOfHolesInFeature=4, kPartNumberDesignTrackingProperties=5,
                   kDescriptionDesignTrackingProperties=29, kStringType=31, kHorizontalDim=32, kVerticalDim=33,
                   kFullyConstrainedConstraintStatus=34, kCylinderSurface=35, kCircleCurve=36, kCircularArcCurve=37)
    adapter.app = NS(TransientGeometry=NS(CreatePoint2d=point, CreatePoint=point),
                     TransientObjects=NS(CreateObjectCollection=Collection),
                     FileManager=NS(SoftwareVersionSaved=lambda _: NS(DisplayVersion="2026")))
    return adapter


def test_inventor_mcp_build_and_native_edit(adapter, svc, monkeypatch):
    doc = Part(adapter.c)
    adapter.app.Documents = Collection()

    @contextmanager
    def opened(path, **kwargs):
        assert Path(doc.FullFileName) == path
        yield doc
        doc.Close(True)

    monkeypatch.setattr(adapter, "_new_document", lambda kind: doc)
    monkeypatch.setattr(adapter, "_document", opened)
    svc.targets["inventor2026"] = Target("inventor2026", adapter)
    svc.select_target("inventor2026")
    svc.change_begin("Inventor")
    source, _, _ = fixture("inventor")
    spec = PartSpec.model_validate(source)
    built = svc.build(spec)
    native = Path(built["file"])
    assert native.suffix == ".ipt" and doc.closed == 1
    assert doc.PropertySets.Item("").ItemByPropId(5).Value == "ACP-01"
    info = svc.open_existing(str(native), native_readback=True)
    assert info["file_version"] == "2026" and info["holes"] == [{"name": "Mount", "count": 2, "diameter_mm": 7.0}]
    assert [hole["center_mm"] for hole in info["through_holes"]] == [pytest.approx([-25, 0]), pytest.approx([25, 0])]
    assert info["bbox_mm"] == pytest.approx((80, 50, 8))
    revised = svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=1, y=-5)])
    assert revised["applied"] and svc.get_model(spec.name)["spec"]["features"][0]["position_overrides"] == {"1": [None, -5]}
    hole, _ = adapter.read_native(native)["through_holes"]
    assert hole["position_index"] == 1 and hole["center_mm"] == pytest.approx([-25, -5])
    position = [{"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": -20},
                {"op": "set_variable", "name": "CADMCP_HoleY_Mount_1", "value": 0}]
    assert svc.edit_existing(native.name, position, dry_run=True)["ok"]
    assert not svc.edit_existing(native.name, [{"op": "set_variable", "name": "CADMCP_Dia_Mount", "value": 0}],
                                 dry_run=True)["ok"]
    edits = parse_edits([{"op": "set_variable", "name": "CADMCP_Dia_Mount", "value": 8},
                         {"op": "set_variable", "name": "CADMCP_Thickness", "value": 12},
                         {"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": 2},
                         {"op": "set_variable", "name": "CADMCP_HoleY_Mount_1", "value": -3}])
    changed = adapter.apply_edits(native, edits)
    assert changed["regen"]["status"] == "ok"
    readback = adapter.read_native(native)
    assert readback["bbox_mm"] == pytest.approx((80, 50, 12))
    assert readback["volume_mm3"] == pytest.approx((80 * 50 - 2 * pi * 4**2) * 12)
    assert readback["holes"][0]["diameter_mm"] == 8
    assert readback["through_holes"][0]["center_mm"] == pytest.approx([2, -3])
    assert readback["through_holes"][1]["center_mm"] == pytest.approx([25, 0])
    assert readback["through_holes"][0]["depth_bounds_mm"] == pytest.approx([0, 12])
    assert readback["through_holes"][0]["diameter_mm"] == 8
    doc.holes[0].SideFaces[0].Geometry.BasePoint.X += 0.1
    with pytest.raises(CadError, match="mismatched cylindrical walls"):
        read_positioned_plate(adapter, doc)
    prior = native.read_bytes()
    invalid = adapter.apply_edits(native, parse_edits([{"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": 38}]))
    assert "breaks through a plate edge" in invalid["regen"]["errors"][0] and native.read_bytes() == prior
    overlap = adapter.apply_edits(native, parse_edits([{"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": 23}]))
    assert "overlapping or tangent holes" in overlap["regen"]["errors"][0] and native.read_bytes() == prior
    bad = adapter.apply_edits(native, parse_edits([{"op": "set_variable", "name": "CADMCP_Thickness", "value": -1}]))
    assert bad["regen"]["status"] == "errors" and native.read_bytes() == prior


def verify_shaft_lifecycle(svc, target, *, bore, equal_steps):
    svc.change_begin("Inventor_Shaft", target=target)
    spec = PartSpec.model_validate({
        "name": "fixture_shaft", "part_no": "IV-S01", "title": "阶梯轴", "material": "45#",
        "surface_treatment": "发黑", "parameters": {"Seat": 22},
        "base": {"type": "shaft", "steps": [
            {"length": "Seat", "diameter": 26},
            {"length": 18, "diameter": 26 if equal_steps else 36}, {"length": 20, "diameter": 24}],
            "bores": [{"diameter": 10}] if bore else []},
    })
    assert svc.capabilities(target)["capabilities"]["build_part.shaft"] == "partial"
    built = svc.build(spec)
    assert built["rules"]["passed"] and built["regen"]["status"] == "ok", built
    path = Path(built["file"])

    def read(native, seat, shoulder, inner):
        measured = svc.open_existing(str(native), native_readback=True)
        assert measured["base_type"] == "shaft" and measured["readonly"]
        assert set(measured["feature_names"]) == {"Base", "ShaftStep2", "ShaftStep3"} | ({"BORE1"} if inner else set())
        steps = [(seat, 26), (18, shoulder), (20, 24)]
        for row, expected in zip(measured["shaft_steps"], steps, strict=True):
            assert row == pytest.approx(expected)
        largest, length = max(26, shoulder), seat + 38
        assert measured["bbox_mm"] == pytest.approx((largest, largest, length))
        assert measured["volume_mm3"] == pytest.approx(sum(pi * (d ** 2 - (inner or 0) ** 2) * h / 4 for h, d in steps))
        if inner:
            hole, = measured["holes"]
            assert hole["name"] == "BORE1" and hole["diameter_mm"] == pytest.approx(inner)
            assert hole["center_mm"] == pytest.approx([0, 0]) and hole["depth_bounds_mm"] == pytest.approx([0, length])
        else:
            assert measured["holes"] == []
        assert len(measured["shaft_surfaces"]) == (2 if shoulder == 26 else 3) + bool(inner)
        return measured

    read(path, 22, 26 if equal_steps else 36, 10 if bore else None)
    assert svc.set_parameters(spec.name, {"Seat": 24})["ok"]
    read(path, 24, 26 if equal_steps else 36, 10 if bore else None)
    edits = [{"op": "set_variable", "name": name, "value": value}
             for name, value in (("CADMCP_ShaftL1", 27), ("CADMCP_ShaftD2", 34))]
    if bore:
        edits.append({"op": "set_variable", "name": "CADMCP_BoreD1", "value": 12})
    changed = svc.edit_existing(path.name, edits)
    assert changed["applied"] and changed["rules"]["passed"], changed
    read(path, 27, 34, 12 if bore else None)
    if bore:
        prior = path.read_bytes()
        bad = svc.edit_existing(path.name, [{"op": "set_variable", "name": "CADMCP_BoreD1", "value": 23}])
        assert not bad["applied"] and any("radial wall" in error for error in bad["regen"]["errors"])
        assert path.read_bytes() == prior
        read(path, 27, 34, 12)
    return path


@pytest.mark.parametrize(("bore", "equal_steps"), [(True, False), (False, True)])
def test_inventor_shaft_spec_and_native_edits_verify_solid(adapter, svc, monkeypatch, bore, equal_steps):
    docs = {}
    adapter.c.kCircleCurve, adapter.c.kCircularArcCurve, adapter.c.kCylinderSurface, adapter.c.kPlaneSurface = 5, 7, 6, 8
    adapter.app.Documents = Collection()

    def create(kind):
        assert kind == "part"
        doc = ShaftPart(adapter.c)
        save = doc.SaveAs

        def register(path, copy):
            save(path, copy)
            docs[Path(path)] = doc

        doc.SaveAs = register
        return doc

    @contextmanager
    def opened(path, **kwargs):
        doc = docs[path]
        for param in doc.user:
            param.Value = doc.saved_controls[param.Name]
        doc.Update2(False)
        yield doc
        doc.Close(True)

    monkeypatch.setattr(adapter, "_new_document", create)
    monkeypatch.setattr(adapter, "_document", opened)
    svc.targets["inventor2026"] = Target("inventor2026", adapter)
    path = verify_shaft_lifecycle(svc, "inventor2026", bore=bore, equal_steps=equal_steps)
    doc = docs[path]
    update = doc.Update2

    def displaced_face(accept_errors):
        success = update(accept_errors)
        face = doc.ComponentDefinition.SurfaceBodies.Item(1).Faces.Item(1)
        face.Geometry.BasePoint = point(0.2, 0)
        return success

    doc.Update2 = displaced_face
    with pytest.raises(CadError, match="off-axis cylindrical face"):
        svc.open_existing(str(path), native_readback=True)


@pytest.fixture
def licensed_inventor(tmp_path):
    config = os.environ.get("CADMCP_INVENTOR_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_INVENTOR_TEST_CONFIG to run against licensed Inventor")
    policy = tmp_path / "policy.yaml"
    policy.write_text("{}\n", encoding="utf-8")
    svc = CadService.from_config(config, str(policy), str(tmp_path / "workspace"))
    target = next((t.id for t in svc.targets.values() if t.adapter.cad == "inventor"), None)
    assert target is not None, svc.list_targets()
    return svc, target


def test_native_inventor_shaft_controls_and_step(licensed_inventor):
    svc, target = licensed_inventor
    native = verify_shaft_lifecycle(svc, target, bore=True, equal_steps=False)
    _, pad, _ = fixture("inventor_shaft")
    pad["base"]["profile"].update(width=50, height=42)
    base = svc.build(PartSpec.model_validate(pad))
    assembly = svc.build(AssemblySpec.model_validate({
        "name": "shaft_fixture", "part_no": "IV-A01", "title": "轴座验收装配",
        "components": [{"id": "base", "source": f"part:{base['name']}"},
                       {"id": "shaft", "source": f"part:{native.stem}",
                        "place": {"to": "base.CS_Origin", "offset": [0, 0, 6]}}],
    }))
    assert assembly["rules"]["passed"], assembly
    owner = Path(assembly["file"])

    def read(height):
        loaded = svc.open_existing(str(owner), native_readback=True)
        assert loaded["bbox_mm"] == pytest.approx((50, 42, height), abs=0.02)
        assert set(loaded["references"]) == {str(native), base["file"]} and loaded["unresolved_references"] == []
        shaft, = (row for row in loaded["components"] if row["instance"] == "shaft")
        assert shaft["file"] == str(native) and shaft["transform"][2][3] == pytest.approx(6)

    read(71)
    edit = svc.edit_existing(native.name, [{"op": "set_variable", "name": "CADMCP_ShaftL1", "value": 30}])
    assert edit["applied"] and edit["rules"]["passed"], edit
    assert owner.name in {row["file"] for row in edit["refreshed"] if row["status"] == "ok"}
    read(74)
    for name in (native.stem, assembly["name"]):
        step = svc.export(name, "step")
        with Path(step["file"]).open("rb") as handle:
            assert handle.read(len(b"ISO-10303-21;")) == b"ISO-10303-21;"


def test_inventor_uses_native_intents_for_ordinates_and_hole_callouts(adapter):
    model = resolve_part(PartSpec.model_validate(fixture("ivt")[0]))
    plan = plan_part_drawing(DrawingSpec(model=model.name), model)
    hole = next(d for d in plan.dims if d.ref == "Mount")
    ordinate = next(d for d in plan.dims if d.ref == "ord:top.x=15")
    cx, cy = next(v for v in plan.views if v.type == "top").origin_on_sheet
    view = NS(ModelToSheetSpace=lambda p: point(p.X + cx / 10, p.Y + cy / 10), HasOriginIndicator=False)
    picked, corner = object(), object()
    curves = {"circles": [((cx - 25, cy), (picked, 3))], "corners": [((cx - 40, cy - 25), (corner, 0))]}
    origin = []
    view.CreateOriginIndicator = origin.append
    native_note = NS(IsHoleNote=True)
    sheet = NS(CreateGeometryIntent=lambda *args: args,
               DrawingNotes=NS(HoleThreadNotes=NS(Add=lambda position, edge: native_note if edge is picked else None)),
               DrawingDimensions=NS(OrdinateDimensions=NS(Add=lambda intent, position, orient: (intent, position, orient))))
    native, kind, value = drawing._native_dimension(hole, view, sheet, curves, adapter, (0, 0, 4))
    assert native is native_note and value == 7 and kind == "diameter" and native_note.QuantityDefinition == 4
    (intent, position, align), kind, value = drawing._native_dimension(ordinate, view, sheet, curves, adapter, (0, 0, 4))
    assert origin == [(corner, 0)] and intent == (picked, 3)
    assert align == 1 and kind == "ordinate" and value == 15
    assert position.X == pytest.approx((cx - 25) / 10) and position.Y == pytest.approx(ordinate.extra["sheet_pos"][1] / 10)
    with pytest.raises(CadError, match="No native Inventor geometry"):
        drawing._native_dimension(hole, view, sheet, {**curves, "circles": [((54, 136), (picked, 3))]}, adapter, (0, 0, 4))


def resolved_fixture():
    plate, pad, source = fixture("ivt")
    spec = AssemblySpec.model_validate({**source, "components": source["components"][::-1]})
    parts = {}
    for raw in (plate, pad):
        model = resolve_part(PartSpec.model_validate(raw))
        key = f"part:{model.name}"
        parts[key] = SourceInfo(key, "part", model.part_no, model.title, model.material, 1, model.bbox, model.references)
    return spec, resolve_assembly(spec, parts.__getitem__)


class Matrix:
    def SetCoordinateSystem(self, origin, *axes):
        self.origin, self.axes = origin, axes

    def GetCoordinateSystem(self):
        return self.origin, *self.axes


@pytest.mark.parametrize("fault", [None, "stale-placement", "lost-offset-expression"])
def test_inventor_build_assembly_checks_native_occurrences_and_interference(adapter, tmp_path, monkeypatch, fault):
    spec, resolved = resolved_fixture()
    paths = {component.id: tmp_path / f"{component.id}.ipt" for component in spec.components}
    for path in paths.values():
        path.write_bytes(b"native part")
    tg = adapter.app.TransientGeometry
    tg.CreateMatrix, tg.CreateVector = Matrix, point
    refs, occurrences, planes = Collection(), Collection(), Collection()
    for normal in (point(1, 0), point(0, 1), point(0, 0, 1)):
        planes.append(NS(Plane=NS(Normal=normal, RootPoint=point(0, 0))))

    def add_occurrence(path, matrix):
        ref = native_reference(path)
        refs.append(ref)
        occ = NS(Suppressed=False, Transformation=matrix, Definition=NS(WorkPlanes=planes),
                 ReferencedDocumentDescriptor=NS(ReferencedFileDescriptor=ref))
        occ.CreateGeometryProxy = lambda plane: NS(Plane=NS(Normal=plane.Plane.Normal, RootPoint=matrix.origin), owner=occ)
        occurrences.append(occ)
        return occ

    def add_flush(target, source, offset):
        assert target.owner.Name == "base" and source.owner.Name == "pad"
        expression = "-8 mm" if fault == "lost-offset-expression" else str(offset)
        constraint = NS(offset=offset, Offset=NS(Expression=expression))
        constraints.append(constraint)
        return constraint

    def intersect(active):
        assert [occ.Name for occ in active] == ["base", "pad"]
        return Collection([NS(OccurrenceOne=active[1], OccurrenceTwo=active[0], Volume=0.125)])

    def update(_):
        if fault == "stale-placement":
            occurrences.Item("pad").Transformation.origin.Z = -0.6
        return True

    occurrences.Add = add_occurrence
    constraints = Collection()
    constraints.AddFlushConstraint = add_flush
    parameters = UserParameters()
    cd = NS(Occurrences=occurrences, Constraints=constraints, BOM=NS(),
            Parameters=NS(UserParameters=parameters, ModelParameters=Collection()), AnalyzeInterference=intersect,
            RangeBox=NS(MinPoint=point(-4, -2.5, -.8), MaxPoint=point(4, 2.5, .8)), MassProperties=NS(Volume=33))
    doc = NS(ComponentDefinition=cd, DisplayName="fixture.iam", PropertySets=native_properties(), File=NS(ReferencedFileDescriptors=refs),
             Update2=update, RequiresUpdate=False, SaveAs=lambda file, _: Path(file).write_bytes(b"native assembly"),
             Close=lambda _: None)
    monkeypatch.setattr(adapter, "_new_document", lambda kind: doc if kind == "assembly" else None)
    monkeypatch.setattr(adapter, "_loaded", lambda: {})
    if fault:
        message = {"stale-placement": "did not retain the planned occurrence placement",
                   "lost-offset-expression": "did not retain the Seat offset"}[fault]
        with pytest.raises(CadError, match=message):
            adapter.build_assembly(spec, resolved, tmp_path, paths)
        assert not list(tmp_path.glob("*.iam"))
        return
    result = adapter.build_assembly(spec, resolved, tmp_path, paths)
    assert result.path.read_bytes() == b"native assembly" and cd.BOM.StructuredViewFirstLevelOnly
    assert result.extra["interferences"][0]["components"] == ["base", "pad"]
    assert result.extra["interferences"][0]["volume_mm3"] == pytest.approx(125)
    assert parameters.Item("Seat").Value == pytest.approx(-.8)
    assert [(item.Name, item.offset) for item in constraints] == [("CADMCP_pad_X", 0), ("CADMCP_pad_Y", 0), ("CADMCP_pad_Z", "Seat")]
    assert check_edits(adapter._inspect(doc, "assembly"), parse_edits([{"op": "set_variable", "name": "Seat", "value": -7}])) == []
    native = assembly.assembly_components(doc)
    assert [row["grounded"] for row in native] == [True, False]
    assert [Path(row["file"]) for row in native] == [paths["base"], paths["pad"]]
    assert native[1]["transform"][2][3] == -8


def test_inventor_assembly_height_attaches_to_two_native_components(adapter):
    spec, resolved = resolved_fixture()
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name), resolved)
    dim = next(item for item in plan.dims if item.ref == "overall_z")
    low, high = sorted(dim.extra["sheet_pts"], key=lambda p: p[1])
    base, pad = object(), object()
    curves = {"corners": [((low[0] + 20, low[1]), (pad, 2)), ((high[0] - 15, high[1]), (base, 1)),
                          ((low[0], low[1] + 6), (base, 2))]}
    sheet = NS(CreateGeometryIntent=lambda *args: args,
               DrawingDimensions=NS(GeneralDimensions=NS(AddLinear=lambda _, first, second, align: (first, second, align))))
    result, kind, value = drawing._native_dimension(dim, None, sheet, curves, adapter, (), assembly=True)
    assert kind == "linear" and value == 16
    assert set(result[:2]) == {(pad, 2), (base, 1)} and result[2] == adapter.c.kVerticalDimensionType


def test_inventor_checks_that_the_parts_list_and_balloon_read_back_the_same_item(adapter):
    c = adapter.c
    c.kItemPartsListProperty, c.kQuantityPartsListProperty, c.kFileProperty = 1, 2, 3
    c.kFirstLevelComponents, c.kLineSegmentCurve2d = 4, 5
    props = native_properties()
    props.Item("").ItemByPropId(5).Value = "ACP-01"
    native = NS(ItemQuantity=2, ComponentDefinitions=Collection([NS(Document=NS(PropertySets=props))]))
    drawing_row = NS(BOMRow=native)
    columns = Collection([NS(PropertyType=1), NS(PropertyType=2),
                          NS(PropertyType=3, GetFilePropertyId=lambda: (bom.DESIGN_TRACKING, 5))])
    cells = Collection([NS(Value="4"), NS(Value="2"), NS(Value="ACP-01")])
    table = NS(PartsListColumns=columns, PartsListRows=Collection([NS(Visible=True, ReferencedRows=Collection([drawing_row]),
                                                                      Item=cells.Item)]))
    lists = Collection()
    lists.Add = lambda *_: (lists.append(table), table)[1]
    values = Collection([NS(Value="4", OverrideValue="", ReferencedRow=drawing_row)])
    balloon = NS(Attached=True, BalloonValueSets=values)
    balloons = Collection()

    def add_balloon(leader):
        assert leader[0].X == 12 and leader[0].Y == 10
        curve, target = leader[-1]
        assert curve is outline and target.X == 10 and target.Y == 9
        balloons.append(balloon)
        return balloon

    balloons.Add = add_balloon
    occurrence = NS(Name="base", OccurrencePath=Collection())
    outline = NS(ProjectedCurveType=5, ModelGeometry=NS(ContainingOccurrence=occurrence),
                 Segments=Collection([NS(Visible=True, HiddenLine=False, StartPoint=point(9, 9), EndPoint=point(11, 9))]))
    sheet = NS(PartsLists=lists, Balloons=balloons, CreateGeometryIntent=lambda *args: args)
    plan = NS(sheet_size=(420, 297), bom=[{"item": 1, "part_no": "ACP-01", "qty": 2}],
              balloons=[{"item": 1, "part_no": "ACP-01", "instance": "base", "pos": (120, 100), "anchor": (100, 90)}])
    bom.draw_assembly_bom(sheet, object(), plan, [outline], adapter)
    assert bom.read_parts_lists(sheet, c) == ([["1", "ACP-01", "2"]], [{"item": "1", "part_no": "ACP-01"}], 0)
    balloon.Attached = False
    assert bom.read_parts_lists(sheet, c) == ([["1", "ACP-01", "2"]], [], 1)
    balloon.Attached = True
    with pytest.raises(CadError, match="wrong BOM item"):
        bom._place_balloon(sheet, {**plan.balloons[0], "part_no": "ACP-02"}, [outline], adapter)
    native.ItemQuantity = 3
    with pytest.raises(CadError, match="quantity differs"):
        bom.draw_assembly_bom(sheet, object(), plan, [outline], adapter)


def test_inventor_build_drawing_validates_the_saved_dimensions(adapter, tmp_path, monkeypatch):
    source, _, _ = fixture("ivt")
    model = resolve_part(PartSpec.model_validate(source))
    spec = DrawingSpec(model=model.name, title_block={"revision": "A"},
                       revisions=[{"rev": "A", "description": "发布", "date": "2026-11-28", "by": "QA"}])
    plan = plan_part_drawing(spec, model)
    plan.name = "PlateDrawing"
    part = tmp_path / "plate.ipt"
    part.write_bytes(b"native CAD")
    c = adapter.c
    c.kLineSegmentCurve2d, c.kCircleCurve2d = 10, 11
    c.kStartPointIntent, c.kEndPointIntent, c.kMidPointIntent = 4, 5, 6
    c.kCustomDrawingSheetSize, c.kDefaultPageOrientation, c.kStringType = 15, 16, 17
    general, ordinates, holes = Collection(), Collection(), Collection()
    attached = True

    def native(collection, value):
        result = NS(Attached=attached, HideValue=False, ModelValueOverridden=False, ModelValue=value,
                    AttributeSets=Attributes(), IsHoleNote=True)
        collection.append(result)
        return result

    def linear(pos, first, second, orient):
        axis = "X" if orient == 1 else "Y"
        return native(general, abs(getattr(first, axis) - getattr(second, axis)))

    cx, cy = next(v for v in plan.views if v.type == "top").origin_on_sheet
    left, bottom = (cx - 40) / 10, (cy - 25) / 10  # 俯视图左下角
    general.AddLinear = linear
    ordinates.Add = lambda p, _, axis: native(ordinates, (p.X - left) if axis == 1 else (p.Y - bottom))
    holes.Add = lambda position, edge: native(holes, edge.diameter)
    page_notes = GeneralNotes()
    views = Collection()
    sheet = NS(Name="A3", DrawingNotes=NS(HoleThreadNotes=holes, GeneralNotes=page_notes), DrawingViews=views,
               DrawingDimensions=NS(GeneralDimensions=general, OrdinateDimensions=ordinates),
               CreateGeometryIntent=lambda curve, intent: curve.points[intent], Activate=lambda: None,
               AddDefaultBorder=lambda: None, CustomTables=CustomTables(),
               PartsLists=Collection(), Balloons=Collection())

    def create_view(sheet_, model_, layout, adapter_, midpoint):
        x, y = (v / 10 for v in layout.origin_on_sheet)
        width, height = (v / 20 for v in layout.size_mm)
        curves = Collection()
        corners = [point(x - width, y - height), point(x + width, y - height),
                   point(x + width, y + height), point(x - width, y + height)]
        for first, second in zip(corners, corners[1:] + corners[:1]):
            middle = point((first.X + second.X) / 2, (first.Y + second.Y) / 2)
            curves.append(NS(ProjectedCurveType=10, StartPoint=first, EndPoint=second, MidPoint=middle,
                             points={4: first, 5: second, 6: middle}))
        if layout.type == "top":
            for dx in (-2.5, 2.5):
                center = point(x + dx, y)
                curves.append(NS(ProjectedCurveType=11, CenterPoint=center, points={3: center}, diameter=0.7))
        view = NS(DrawingCurves=curves, ModelToSheetSpace=lambda p: point(p.X + x, p.Y + y), HasOriginIndicator=False)
        view.CreateOriginIndicator = lambda intent: setattr(view, "HasOriginIndicator", True)
        views.append(view)
        return view

    sheets = Collection()

    def add_sheet(*args):
        sheets.append(sheet)
        return sheet

    sheets.Add = add_sheet
    ref = native_reference(part)
    doc = NS(Sheets=sheets, AttributeSets=Attributes(), Update2=lambda _: True, RequiresUpdate=False,
             File=NS(ReferencedFileDescriptors=Collection([ref])),
             SaveAs=lambda file, _: Path(file).write_bytes(b"native drawing"), Close=lambda _: None)

    @contextmanager
    def open_part(path):
        assert path == part
        yield object()

    monkeypatch.setattr(adapter, "_document", open_part)
    monkeypatch.setattr(adapter, "_new_document", lambda _: doc)
    monkeypatch.setattr(drawing, "_create_view", create_view)
    result = adapter.build_drawing(plan, part, tmp_path, model)
    assert result.path.read_bytes() == b"native drawing"
    assert result.extra["rendered"]["revision_rows"] == 1
    assert {d["name"] for d in drawing.read_drawing(doc, c)["dimensions"]} == {d.ref for d in plan.dims}
    assert "发布" not in page_notes[0].Text and any("版本 A" in note.Text for note in page_notes)

    manual = page_notes.AddFitted(point(10, 20), '<StyleOverride Bold="True">Shop inspection</StyleOverride>')
    custom_table = sheet.CustomTables.Add("更改记录", point(2, 3), 1, 1, ("manual",), ("unchanged",), (1,))
    previous_views, previous_dims, previous_note = tuple(views), tuple(general), manual.FormattedText
    saved = []
    doc.Save2 = lambda dependents: saved.append(dependents)
    published = replace(plan, title_block={**plan.title_block, "revision": "B", "designer": "QA & toolroom"},
                        revisions=[*plan.revisions, {"rev": "B", "description": "native review", "date": "2026-11-29", "by": "QA"}])

    @contextmanager
    def open_drawing(path, *, write=False):
        assert path == result.path
        yield doc

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "_document", open_drawing)
        adapter.stamp_release_drawing(result.path, published, {part})
        assert saved == [False]
        assert tuple(views) == previous_views and tuple(general) == previous_dims
        assert manual in page_notes and manual.FormattedText == previous_note
        assert custom_table in sheet.CustomTables and custom_table.Rows.Item(1).Item(1).Value == "unchanged"
        assert drawing.read_drawing(doc, c)["revision_rows"] == 2
        assert any(note.Text == "版本 B 设计 QA & toolroom" for note in page_notes)
        with pytest.raises(CadError, match="references changed"):
            adapter.stamp_release_drawing(result.path, published, {tmp_path / "other.ipt"})
        assert saved == [False]

        def corrupt_saved_table(_dependents):
            table = next(item for item in sheet.CustomTables if item is not custom_table)
            table.Rows.Item(1).Item(1).Value = "unexpected"

        doc.Save2 = corrupt_saved_table
        with pytest.raises(CadError, match="revision table does not match the release history"):
            adapter.stamp_release_drawing(result.path, published, {part})

    attached = False
    result.path.unlink()
    for collection in (views, sheets, general, ordinates, holes, page_notes, sheet.CustomTables):
        collection.clear()
    with pytest.raises(CadError, match="did not retain all planned"):
        adapter.build_drawing(plan, part, tmp_path, model)
    assert not result.path.exists()


@pytest.mark.parametrize("lose_saved_note", [False, True])
def test_inventor_revises_the_existing_plate_drawing_and_rechecks_its_notes(adapter, tmp_path, monkeypatch, lose_saved_note):
    import math

    from cadmcp.adapters.inventor import plate, plate_drawing
    from cadmcp.detailing import VIEW_AXES, vc
    from cadmcp.ir.plate_revision import move_plate_holes

    spec = PartSpec.model_validate(fixture("ivt_reissue")[0])
    part = resolve_part(spec)
    drawing_spec = DrawingSpec(name="Original", model=spec.name, title_block={"revision": "A"},
                               revisions=[{"rev": "A", "description": "发布", "date": "2026-11-29"}])
    old_plan = plan_part_drawing(drawing_spec, part)
    old_plan.name = drawing_spec.name
    _, changed, _ = move_plate_holes(spec, part, [HoleMove(group="Mount", index=2, y=5)])
    new_plan = plan_part_drawing(drawing_spec, changed)
    new_plan.name = drawing_spec.name
    master = tmp_path / "plate.ipt"
    master.write_bytes(b"native plate")
    native_model = object()
    hole_centers = [[-25, 0], [25, 0]]

    def native_metrics(_adapter, source):
        assert source is native_model
        return {"bbox_bounds_mm": [-40, 40, -25, 25, 0, 8],
                "through_holes": [{"name": "Mount", "position_index": i, "center_mm": center}
                                  for i, center in enumerate(hole_centers, 1)]}

    monkeypatch.setattr(plate, "read_positioned_plate", native_metrics)
    adapter.app.Documents = Collection()
    c = adapter.c
    c.kLineSegmentCurve2d, c.kCircleCurve2d = 10, 11
    c.kStartPointIntent, c.kEndPointIntent, c.kMidPointIntent = 4, 5, 6
    c.kCustomDrawingSheetSize, c.kDefaultPageOrientation = 15, 16
    general, ordinates, holes, views = (Collection() for _ in range(4))

    class Intent:
        def __init__(self, curve, kind):
            self.Geometry, self.kind = curve, kind

        @property
        def PointOnSheet(self):
            return self.Geometry.points[self.kind]()

    class Ordinate:
        Attached, HideValue, ModelValueOverridden, IsOrdinateSetMember = True, False, False, False

        def __init__(self, intent, origin, orient):
            self.Intent, self.TextOrigin, self.DimensionType = intent, origin, orient
            self.AttributeSets = Attributes()

        @property
        def ModelValue(self):
            view = self.Intent.Geometry.view
            axis = "X" if self.DimensionType == c.kHorizontalDimensionType else "Y"
            return abs(getattr(self.Intent.PointOnSheet, axis) - getattr(view.OriginIndicator.Intent.PointOnSheet, axis)) / view.Scale

        def Delete(self):
            ordinates.remove(self)

    def linear(_origin, first, second, orient):
        axis = "X" if orient == c.kHorizontalDimensionType else "Y"
        dim = NS(Attached=True, HideValue=False, ModelValueOverridden=False, AttributeSets=Attributes(),
                 ModelValue=abs(getattr(first.PointOnSheet, axis) - getattr(second.PointOnSheet, axis)) / first.Geometry.view.Scale)
        general.append(dim)
        return dim

    def ordinate(intent, origin, orient):
        dim = Ordinate(intent, origin, orient)
        ordinates.append(dim)
        return dim

    def hole_note(_position, _curve):
        dim = NS(Attached=True, HideValue=False, ModelValueOverridden=False, AttributeSets=Attributes(), ModelValue=0.7, IsHoleNote=True)
        holes.append(dim)
        return dim

    general.AddLinear, ordinates.Add, holes.Add = linear, ordinate, hole_note
    notes, tables = GeneralNotes(), CustomTables()
    sheet = NS(Name="A3", DrawingNotes=NS(HoleThreadNotes=holes, GeneralNotes=notes), DrawingViews=views,
               DrawingDimensions=NS(GeneralDimensions=general, OrdinateDimensions=ordinates),
               CreateGeometryIntent=Intent, Activate=lambda: None, AddDefaultBorder=lambda: None,
               CustomTables=tables, PartsLists=Collection(), Balloons=Collection())

    def create_view(_sheet, _native_model, layout, _adapter, midpoint):
        x, y = (v * 0.1 for v in layout.origin_on_sheet)
        width, height = (v * 0.05 for v in layout.size_mm)
        axes = VIEW_AXES.get(layout.type)
        view = NS(Name=layout.type, Position=point(x, y), Scale=layout.scale, HasOriginIndicator=False,
                  ReferencedDocumentDescriptor=NS(ReferencedDocument=native_model))
        curves = view.DrawingCurves = Collection()

        def project(p):
            delta = tuple(getattr(p, axis.upper()) - center * 0.1 for axis, center in zip("xyz", midpoint))
            return point(*(origin + vc(delta, axis) * view.Scale for origin, axis in zip((x, y), axes)))

        def origin(intent):
            view.HasOriginIndicator = True
            view.OriginIndicator = NS(Intent=intent, Attached=True)

        view.ModelToSheetSpace, view.CreateOriginIndicator = project, origin
        corners = [point(x - width, y - height), point(x + width, y - height),
                   point(x + width, y + height), point(x - width, y + height)]
        for first, second in zip(corners, corners[1:] + corners[:1]):
            middle = point((first.X + second.X) / 2, (first.Y + second.Y) / 2)
            curves.append(NS(ProjectedCurveType=c.kLineSegmentCurve2d, StartPoint=first, EndPoint=second, MidPoint=middle, view=view,
                             points={4: lambda item=first: item, 5: lambda item=second: item, 6: lambda item=middle: item}))
        if layout.type == "top":
            for i in range(len(hole_centers)):
                def center(index=i):
                    return project(point(*(p * 0.1 for p in hole_centers[index]), 0.8))

                class Circle:
                    ProjectedCurveType = c.kCircleCurve2d

                    @property
                    def CenterPoint(self):
                        return self.points[c.kCenterPointIntent]()

                circle = Circle()
                circle.points, circle.view = {c.kCenterPointIntent: center}, view
                curves.append(circle)
        views.append(view)
        return view

    sheets = Collection()
    sheets.Add = lambda *args: (sheets.append(sheet), sheet)[1]
    owner = {"path": None, "saved": False}

    def save_as(path, _copy):
        Path(path).write_bytes(b"original IDW")

    def save(_dependents):
        owner["path"].write_bytes(b"modified staged IDW")
        owner["saved"] = True

    doc = NS(Sheets=sheets, AttributeSets=Attributes(), Update2=lambda _: True, RequiresUpdate=False,
             File=NS(ReferencedFileDescriptors=Collection([native_reference(master)])),
             SaveAs=save_as, Save2=save, Close=lambda _: None)

    @contextmanager
    def document(path, **kwargs):
        if path == master:
            yield native_model
            return
        owner["path"] = path
        if lose_saved_note and owner["saved"] and path.name.startswith("cadmcp-inventor-") and not kwargs.get("write"):
            notes.remove(manual)
        yield doc

    monkeypatch.setattr(adapter, "_document", document)
    monkeypatch.setattr(adapter, "_new_document", lambda _: doc)
    monkeypatch.setattr(drawing, "_create_view", create_view)
    native = adapter.build_drawing(old_plan, master, tmp_path, part).path
    manual = notes.AddFitted(point(8, 5.7), '<StyleOverride Bold="True">Check both holes after deburring</StyleOverride>')
    before = plate_drawing.plate_drawing_content(doc)
    shared = next(dim for dim in ordinates if dim.AttributeSets.Item("CADMCP").Item("Ref").Value == "ord:top.y=25")
    hole_centers[1][1] = 5
    with pytest.raises(CadError, match="no longer locates every original hole"):
        adapter._check_delivery_drawing(doc)
    if lose_saved_note:
        with pytest.raises(CadError, match="changed original views, notes or tables"):
            adapter.revise_plate_drawing(native, new_plan, master, tmp_path, changed)
        assert native.read_bytes() == b"original IDW"
    else:
        assert adapter.revise_plate_drawing(native, new_plan, master, tmp_path, changed).path == native
        assert native.read_bytes() == b"modified staged IDW"
        assert plate_drawing.plate_drawing_content(doc) == before
        assert shared in ordinates
        report = drawing.read_drawing(doc, c, adapter=adapter)
        got = {row["name"]: row["value_mm"] for row in report["dimensions"] if row["name"].startswith("ord:top.y=")}
        assert got == pytest.approx({"ord:top.y=0": 0, "ord:top.y=25": 25, "ord:top.y=30": 30})
        hole_centers[1][1] = 0
        assert adapter.revise_plate_drawing(native, old_plan, master, tmp_path, part).path == native
        assert plate_drawing.plate_drawing_content(doc) == before
        # 两孔重新等高，两条尺寸并回一条
        assert sorted(row["name"] for row in drawing.read_drawing(doc, c, adapter=adapter)["dimensions"]) == sorted(dim.ref for dim in old_plan.dims)


class ShaftCurveSegment:
    GeometryType, Visible = 10, True

    def __init__(self, view, start, end, *, bore_wall=False):
        self.view, self.start, self.end, self.bore_wall = view, start, end, bore_wall

    @property
    def HiddenLine(self):
        return self.bore_wall and not self.view.BreakOutOperations

    @property
    def StartPoint(self):
        return self.view.project(*self.start())

    @property
    def EndPoint(self):
        return self.view.project(*self.end())


class ShaftIntent:
    def __init__(self, curve, p):
        self.Geometry = curve
        edge = curve.Segments.Item(1)
        a, b = edge.StartPoint, edge.EndPoint
        dx, dy = b.X - a.X, b.Y - a.Y
        self.parameter = ((p.X - a.X) * dx + (p.Y - a.Y) * dy) / (dx * dx + dy * dy)

    @property
    def PointOnSheet(self):
        edge = self.Geometry.Segments.Item(1)
        a, b = edge.StartPoint, edge.EndPoint
        return point(a.X + self.parameter * (b.X - a.X), a.Y + self.parameter * (b.Y - a.Y))


class ShaftAnnotation:
    Attached, HideValue, ModelValueOverridden = True, False, False

    def __init__(self, first, second, orient, constants):
        self.IntentOne, self.IntentTwo = first, second
        self.DimensionType = orient
        self.coordinate = "Y" if orient == constants.kVerticalDimensionType else "X"
        self.AttributeSets = Attributes()
        self.Text = NS(FormattedText="")
        self.Tolerance = NS(ToleranceType=constants.kDefaultTolerance)

        def deviation(upper, lower):
            self.Tolerance.ToleranceType = constants.kDeviationTolerance
            self.Tolerance.Upper, self.Tolerance.Lower = upper, lower

        self.Tolerance.SetToDeviation = deviation
        self.Tolerance.SetToReference = lambda: setattr(self.Tolerance, "ToleranceType", constants.kReferenceTolerance)
        self.Tolerance.SetToDefault = lambda: setattr(self.Tolerance, "ToleranceType", constants.kDefaultTolerance)

    @property
    def ModelValue(self):
        a, b = (getattr(intent.PointOnSheet, self.coordinate) for intent in (self.IntentOne, self.IntentTwo))
        return abs(a - b) / self.IntentOne.Geometry.Parent.Scale


class ShaftDrawingView:
    Name = "front"
    UpToDate = True

    def __init__(self, c, source, layout, show_hidden):
        self.c, self.source, self.Scale = c, source, layout.scale
        self.Position = point(*(v / 10 for v in layout.origin_on_sheet))
        self.ViewStyle = c.kHiddenLineDrawingViewStyle if show_hidden else c.kHiddenLineRemovedDrawingViewStyle
        self.ReferencedDocumentDescriptor = NS(ReferencedDocument=source)
        self.BreakOperations, self.BreakOutOperations, self.HatchRegions = Collection(), Collection(), Collection()
        self.BreakOutOperations.Add = self.breakout
        self.Sketches = NS(Add=self.sketch)
        self.outer, self.bore = Collection(), Collection()

        def edges(start, end, *, wall=False):
            segment = ShaftCurveSegment(self, start, end, bore_wall=wall)
            return NS(Parent=self, Segments=Collection([segment]))

        for index in range(len(source.metrics["shaft_steps"])):
            for sign in (-1, 1):
                self.outer.Add(edges(
                    lambda i=index, s=sign: (self.z(i), s * self.radius(i)),
                    lambda i=index, s=sign: (self.z(i + 1), s * self.radius(i)),
                ))
        count = len(source.metrics["shaft_steps"])
        for index in range(count + 1):
            radii = tuple(i for i in (index - 1, index) if 0 <= i < count)
            for sign in (-1, 1):
                self.outer.Add(edges(
                    lambda i=index, rs=radii, s=sign: (self.z(i), s * max(self.radius(r) for r in rs)),
                    lambda i=index, rs=radii, s=sign: (self.z(i), s * (
                        min(self.radius(r) for r in rs) if len(rs) == 2 else self.bore_radius())),
                ))
        if show_hidden:
            for sign in (-1, 1):
                self.bore.Add(edges(lambda s=sign: (0, s * self.bore_radius()),
                                    lambda s=sign: (self.z(count), s * self.bore_radius()), wall=True))

    def z(self, index):
        return sum(row[0] for row in self.source.metrics["shaft_steps"][:index])

    def radius(self, index):
        return self.source.metrics["shaft_steps"][index][1] / 2

    def bore_radius(self):
        return (self.source.metrics["shaft_bore_mm"] or 0) / 2

    def project(self, z, radial):
        mid = self.source.metrics["bbox_mm"][2] / 2
        return point(self.Position.X + (z - mid) * self.Scale / 10, self.Position.Y + radial * self.Scale / 10)

    def ModelToSheetSpace(self, p):
        return self.project(p.Z * 10, -p.X * 10)

    def DrawingCurves(self, feature=None):
        return self.bore if feature is not None else Collection(self.outer + self.bore)

    def sketch(self):
        lines = Collection()
        sketch = NS(Edit=lambda: None, ExitEdit=lambda: None, SheetToSketchSpace=lambda p: p,
                    SketchToSheetSpace=lambda p: p, SketchLines=lines, Profiles=NS(AddForSolid=lambda: NS(Parent=sketch)))

        def rectangle(low, high):
            corners = [low, point(high.X, low.Y), high, point(low.X, high.Y)]
            for a, b in zip(corners, corners[1:] + corners[:1]):
                lines.Add(NS(StartSketchPoint=NS(Geometry=a), EndSketchPoint=NS(Geometry=b)))

        lines.AddAsTwoPointRectangle = rectangle
        return sketch

    def breakout(self, profile, curve):
        assert curve in self.bore
        self.BreakOutOperations.append(NS(Profile=profile, DepthType=self.c.kToHoleBreakOutType))
        self.HatchRegions.append(NS(Visible=True, HatchAreas=Collection([object(), object()])))


@pytest.mark.parametrize("hollow", [False, True])
def test_inventor_builds_and_refreshes_linked_shaft_drawing(adapter, tmp_path, monkeypatch, hollow):
    raw = hollow_shaft_fixture("iv")
    if not hollow:
        raw["base"]["bores"] = []
    model = resolve_part(PartSpec.model_validate(raw))
    revisions = [{"rev": rev, "by": "QA", "date": "2026-11-28", "description": "发布"}
                 for rev in ("A" if hollow else "ABCDEFG")]
    spec = DrawingSpec(model=model.name, broken_view=False, title_block={"revision": revisions[-1]["rev"]}, revisions=revisions)
    plan = plan_part_drawing(spec, model)
    plan.name = "ShaftDrawing"
    part = tmp_path / "shaft.ipt"
    part.write_bytes(b"shaft model")
    metrics = {"base_type": "shaft", "shaft_steps": [list(row) for row in model.shaft_steps],
               "bbox_mm": [36, 36, 82], "shaft_bore_mm": 10 if hollow else None}
    axis = NS(Name="Z Axis")
    source = NS(metrics=metrics, ComponentDefinition=NS(WorkAxes=Collection([None, None, axis]),
                                                       Features=NS(HoleFeatures=Collection([NS(Name="BORE1")]))))
    c = adapter.c
    c.kLineSegmentCurve2d = 10
    c.kCustomDrawingSheetSize, c.kDefaultPageOrientation, c.kStringType = 15, 16, 17
    c.kHiddenLineDrawingViewStyle, c.kHiddenLineRemovedDrawingViewStyle, c.kToHoleBreakOutType = 18, 19, 20
    c.kDefaultTolerance, c.kDeviationTolerance, c.kReferenceTolerance = 21, 22, 23
    views, dimensions, axes, sheets = (Collection() for _ in range(4))
    notes, tables = GeneralNotes(), CustomTables()

    def add_linear(position, first, second, align):
        native = ShaftAnnotation(first, second, align, c)
        dimensions.Add(native)
        return native

    def add_centerline(work, view):
        assert work is axis and view in views
        native = NS(ModelWorkFeature=work, Attached=True, Visible=True)
        axes.Add(native)
        return native

    def create_view(sheet, master, layout, adapter, midpoint, *, orientation, show_hidden):
        assert orientation == ((0, -1, 0), (-1, 0, 0))
        result = ShaftDrawingView(c, master, layout, show_hidden)
        views.Add(result)
        return result

    dimensions.AddLinear = add_linear
    axes.AddByWorkFeature = add_centerline
    sheet = NS(DrawingViews=views, DrawingDimensions=NS(GeneralDimensions=dimensions), Centerlines=axes,
               DrawingNotes=NS(GeneralNotes=notes), CustomTables=tables, Activate=lambda: None,
               AddDefaultBorder=lambda: None, CreateGeometryIntent=ShaftIntent)

    def add_sheet(*args):
        sheets.append(sheet)
        return sheet

    sheets.Add = add_sheet
    doc = NS(Sheets=sheets, AttributeSets=Attributes(), Update2=lambda ignored: True, RequiresUpdate=False,
             File=NS(ReferencedFileDescriptors=Collection([native_reference(part)])),
             SaveAs=lambda file, ignored: Path(file).write_bytes(b"native IDW"), Close=lambda ignored: None,
             Save2=lambda ignored: None)

    @contextmanager
    def opened(file, **kwargs):
        yield source if file == part else doc

    monkeypatch.setattr(adapter, "_document", opened)
    monkeypatch.setattr(adapter, "_new_document", lambda kind: doc)
    monkeypatch.setattr(adapter, "_read_solid", lambda part_doc, **kw: part_doc.metrics)
    monkeypatch.setattr(shaft_drawing, "_create_view", create_view)
    named = adapter.build_drawing(plan, part, tmp_path, model)
    assert set(named.extra["rendered"]["dim_refs"]) == {dim.ref for dim in plan.dims}
    initial = adapter.read_native(named.path)
    assert initial["revision_rows"] == (1 if hollow else 6) and initial["centerlines"][0]["axial_bounds_mm"] == [0, 82]
    assert (initial["section"] is not None) is hollow
    if hollow:
        assert initial["section"]["hatch_boundaries"] == 2
        require_inventor_shaft_section(initial, 20, 10, 0.015)

    original = list(dimensions)
    metrics["shaft_steps"][0][0] = 25
    metrics["bbox_mm"][2] = 87
    if hollow:
        metrics["shaft_bore_mm"] = 12
    changed = adapter.refresh(named.path, preload=[part])
    assert changed["status"] == "ok", changed
    edited = adapter.read_native(named.path)
    values = {row["name"]: row for row in edited["dimensions"]}
    assert values["overall_z"]["value_mm"] == pytest.approx(87)
    assert edited["centerlines"][0]["axial_bounds_mm"] == [0, 87] and dimensions == original
    upcoming = replace(plan, title_block={**plan.title_block, "revision": "H"},
                       revisions=[*revisions, {"rev": "H", "by": "QA", "date": "2026-11-29", "description": "改版"}])
    adapter.stamp_release_drawing(named.path, upcoming, {part})
    stamped = adapter.read_native(named.path)
    assert stamped["revision_rows"] == (2 if hollow else 6)
    assert stamped["dimensions"] == edited["dimensions"] and stamped["section"] == edited["section"]
    if hollow:
        assert values["bore0_dia"]["value_mm"] == pytest.approx(12)
        assert values["bore0_dia"]["fit"]["upper_mm"] == pytest.approx(0.018)
        require_inventor_shaft_section(edited, 25, 12, 0.018)
        bore = next(dim for dim in dimensions if dim.AttributeSets.Item("CADMCP").Item("Ref").Value == "bore0_dia")
        bore.Tolerance.Upper = 0.0015
        with pytest.raises(CadError, match="native fit deviations"):
            adapter.export(named.path, "pdf", tmp_path / "stale.pdf")
        assert adapter.refresh(named.path, preload=[part])["status"] == "ok"
        views.Item(1).HatchRegions.Item(1).Visible = False
        with pytest.raises(CadError, match="missing material hatch areas"):
            adapter.read_native(named.path)
        views.Item(1).HatchRegions.Item(1).Visible = True
        views.Item(1).bore.Item(1).Segments.Item(1).end = lambda: (84, -6)
        with pytest.raises(CadError, match="full-length visible bore walls"):
            adapter.read_native(named.path)
    else:
        next(dim for dim in dimensions if dim.AttributeSets.Item("CADMCP").Item("Ref").Value == "step0_len").Attached = False
        rejected = adapter.refresh(named.path, preload=[part])
        assert rejected["status"] == "errors" and "detached" in rejected["errors"][0]


def test_native_inventor_shaft_drawing_release_and_refresh(licensed_inventor):
    svc, target = licensed_inventor
    svc.change_begin("Inventor_Shaft_Drawing", target=target)
    spec = PartSpec.model_validate(hollow_shaft_fixture("ivt"))
    built = svc.build(spec)
    draft = svc.build(DrawingSpec(model=spec.name))
    assert built["rules"]["passed"] and draft["rules"]["passed"] and draft["regen"]["status"] == "ok", draft
    master, drawing = Path(built["file"]), Path(draft["file"])
    assert master.suffix == ".ipt" and drawing.suffix == ".idw"

    def read(path, seat, bore, deviation):
        data = svc.open_existing(str(path), native_readback=True)
        assert data["readonly"] and data["references"] == [str(path.with_name(master.name))]
        require_inventor_shaft_section(data, seat, bore, deviation)
        return data

    read(drawing, 20, 10, 0.015)
    change = svc.set_parameters(spec.name, {"SeatLength": 22})
    assert drawing.stem in change["rebuilt_dependents"]
    native = svc.edit_existing(master.name, [{"op": "set_variable", "name": "CADMCP_ShaftL1", "value": 23}])
    assert native["applied"] and native["rules"]["passed"], native
    before = read(drawing, 23, 10, 0.015)
    adapter = svc.targets[target].adapter
    manual_note = "Shop inspection: deburr bore before gauging"
    with adapter._document(drawing, write=True) as doc:
        doc.Sheets.Item(1).DrawingNotes.GeneralNotes.AddFitted(adapter.app.TransientGeometry.CreatePoint2d(5, 5), manual_note)
        doc.Save2(False)
    working_bytes = drawing.read_bytes()
    release = Path(svc.commit("A")["release"])
    archived = release / drawing.name
    first = read(archived, 23, 10, 0.015)
    assert first["revision_rows"] == 1 and any("版本 A" in note for note in first["note_texts"])
    assert manual_note in first["note_texts"] and first["dimensions"] == before["dimensions"]
    assert drawing.read_bytes() == working_bytes
    originals = {path: path.read_bytes() for path in (archived, release / master.name)}
    edit = svc.edit_existing(master.name, [{"op": "set_variable", "name": "CADMCP_ShaftL1", "value": 25},
                                            {"op": "set_variable", "name": "CADMCP_BoreD1", "value": 12}])
    assert edit["applied"] and edit["rules"]["passed"], edit
    assert drawing.name in {row["file"] for row in edit["refreshed"] if row["status"] == "ok"}
    read(drawing, 25, 12, 0.018)
    read(archived, 23, 10, 0.015)
    assert {path: path.read_bytes() for path in originals} == originals
    exports = [svc.export_release(str(archived), "pdf"), svc.export(drawing.stem, "pdf")]
    assert exports[0]["revision"] == "A"
    assert all(Path(export["file"]).read_bytes().startswith(b"%PDF-") for export in exports)


def test_native_inventor_plate_revision_preserves_manual_note(licensed_inventor):
    from cadmcp.adapters.inventor.plate_drawing import plate_drawing_content
    from scripts.win.accept_commercial import drawing_dimension, file_digest

    svc, target = licensed_inventor
    adapter = svc.targets[target].adapter
    project = "Inventor_Plate_Revision"
    spec = PartSpec.model_validate(fixture("ivt_plate_revision")[0])
    svc.change_begin(project, target=target)
    svc.build(spec)
    drawing_path = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    note = "Shop inspection: verify hole centres after deburring"
    with adapter._document(drawing_path, write=True) as doc:
        sheet = doc.Sheets.Item(1)
        sheet.DrawingNotes.GeneralNotes.AddFitted(adapter.app.TransientGeometry.CreatePoint2d(8.0, 5.7), note)
        doc.Save2(False)
    archive = Path(svc.commit("A", by="QA")["release"])
    originals = {item: file_digest(item) for item in archive.iterdir() if item.is_file()}
    assert svc.change_begin(project, base_revision="A")["spec_sha256_verified"]
    working = Path(svc.get_model(drawing_path.stem)["file"])
    with adapter._document(working) as doc:
        before = plate_drawing_content(doc)
    changed = svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, y=5)])
    assert changed["applied"] and changed["rebuilt_dependents"] == [working.stem]
    with adapter._document(working) as doc:
        assert plate_drawing_content(doc) == before
    after = adapter.read_native(working)
    assert after["revision_rows"] == 1 and note in after["note_texts"]
    for value in (25, 30):
        assert drawing_dimension(after, value, "ordinate")["associative"]
    revised = Path(svc.commit("B", by="QA")["release"]) / working.name
    released_drawing = adapter.read_native(revised)
    assert released_drawing["revision_rows"] == 2 and note in released_drawing["note_texts"]
    pdf = Path(svc.export_release(str(revised), "pdf")["file"])
    assert pdf.read_bytes().startswith(b"%PDF-")
    assert all(file_digest(item) == digest for item, digest in originals.items())


def test_inventor_release_rejects_reference_resolved_back_to_work(adapter, tmp_path, monkeypatch):
    work, staged = tmp_path / "work", tmp_path / "staged"
    for folder in work, staged:
        folder.mkdir()
        for name in ("plate.ipt", "plate.idw"):
            (folder / name).write_bytes(b"native CAD")
        (folder / "OldVersions").mkdir()
        (folder / "OldVersions" / "plate.0001.idw").write_bytes(b"native backup")
    staged_reference = work / "plate.ipt"

    @contextmanager
    def open_drawing(path):
        target = staged_reference if path.parent == staged else work / "plate.ipt"
        ref = NS(FullFileName=str(target), ReferenceMissing=False, ReferenceDisabled=False, ReferenceInternalNameDifferent=False)
        yield NS(File=NS(ReferencedFileDescriptors=Collection([ref])))

    monkeypatch.setattr(adapter, "_document", open_drawing)
    with pytest.raises(CadError, match="release references do not match"):
        adapter.prepare_release(staged, work, tmp_path / "archive", {})
    staged_reference = staged / "plate.ipt"
    assert adapter.prepare_release(staged, work, tmp_path / "archive", {}) == {
        "plate.idw": {"rewritten": 0, "internal": ["plate.ipt"], "external": []}}
    assert not (staged / "OldVersions").exists() and (work / "OldVersions" / "plate.0001.idw").is_file()
