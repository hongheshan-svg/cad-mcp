from __future__ import annotations

import json
import math
import os
import shutil
from itertools import product
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

from cadmcp.adapters.catia.adapter import CatiaAdapter, PAD_THICKNESS, PLATE_SPANS
from cadmcp.adapters.catia.dimensioning import STOCK_DATUM, STOCK_FIX
from cadmcp.edit import parse_edits
from cadmcp.errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, NATIVE_ERROR, SPEC_INVALID, CadError
from cadmcp.gateway.service import CadService, Target
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec, ViewSpec
from cadmcp.ir.assembly_resolve import aabb_interference
from cadmcp.ir.resolve import resolve_part
from cadmcp.pdf_delivery import inspect_drawing_pdf
from cadmcp.policy import Policy


@pytest.fixture
def plate():
    return PartSpec.model_validate({
        "name": "CatiaFixture", "part_no": "CF-1", "title": "检具安装板", "material": "AL6061-T6",
        "surface_treatment": "阳极氧化", "parameters": {"T": 8, "HoleX": -25},
        "base": {"type": "extrude", "thickness": "T", "profile": {"shape": "rect", "width": 80, "height": 50}},
        "features": [{"feature": "hole", "name": "Left", "type": "simple", "size": 7, "positions": [["HoleX", 5]]},
                     {"feature": "hole", "name": "Right", "type": "simple", "face": "bottom", "size": 9,
                      "positions": [[17, -8]]}],
    })


def plate_volume(thickness):
    return (80 * 50 - math.pi * (3.5**2 + 4.5**2)) * thickness


def drawing_spec(plate, projection="first_angle"):
    return DrawingSpec(model=plate.name, sheet="A4", projection=projection, title_block={"designer": "CADMCP"},
                       views=[ViewSpec(type=view) for view in ("front", "top", "left", "iso")])


def dimensions(**updates):
    return [{"op": "set_dimension", "name": name, "value": value} for name, value in updates.items()]


def front_height(report):
    bounds = report["views"]["front"]["bounds_mm"]
    return bounds[3] - bounds[2]


def drawing_values(report):
    return {dim["ref"]: dim["value_mm"] for dim in report["associative_dimensions"] if "axis" not in dim}


def drawing_positions(report):
    return {dim["ref"]: dim["value_mm"] for dim in report["associative_dimensions"] if "axis" in dim}


def drawing_bindings(report):
    return [(dim["ref"], dim["view"], dim["name"]) for dim in report["associative_dimensions"]]


def build_nested_product(service, plate):
    plate_path = Path(service.build(plate)["file"])
    base = plate.model_copy(update={"name": "BaseShim", "part_no": "BS-1", "title": "基座垫板"})
    service.build(base)
    sub = AssemblySpec.model_validate({"name": "FixtureSub", "part_no": "FS-1", "title": "检具子装配",
                                       "components": [{"id": "plate", "source": f"part:{plate.name}",
                                                       "place": {"offset": [13, 2, 4], "rotate": [90, 0, 0]}}]})
    service.build(sub)
    top = AssemblySpec.model_validate({"name": "FixtureAssembly", "part_no": "FA-1", "title": "检具装配",
                                      "parameters": {"SeatCount": 2},
                                      "components": [{"id": "base", "source": f"part:{base.name}"},
                                                     {"id": "seat", "source": f"asm:{sub.name}",
                                                      "place": {"offset": [100, 30, 5], "rotate": [0, 0, 90]},
                                                      "array": {"count": "SeatCount", "step": [0, 120, 0]}}]})
    return service.build(top), plate_path


def check_nested_placements(report):
    assert report["part_no"] == "FA-1"
    direct = {row["instance"]: row for row in report["components"]}
    assert direct.keys() == {"base", "seat#1", "seat#2"}
    assert all(row["fixed"] for row in direct.values())
    assert direct["seat#1"]["transform"][0] == pytest.approx([0, -1, 0, 100])
    assert direct["seat#2"]["transform"][1] == pytest.approx([1, 0, 0, 150])
    leaves = {row["instance"]: row for row in report["leaf_instances"]}
    assert leaves.keys() == {"base", "seat#1/plate", "seat#2/plate"}
    first = leaves["seat#1/plate"]["transform"]
    assert first[0] == pytest.approx([0, 0, 1, 98])
    assert first[1] == pytest.approx([1, 0, 0, 43])
    assert first[2] == pytest.approx([0, 1, 0, 9])
    assert [row[3] for row in leaves["seat#2/plate"]["transform"][:3]] == pytest.approx([98, 163, 9])


def product_drawing(model):
    return DrawingSpec(model=model, sheet="A3", sections="none", title_block={"designer": "CADMCP"})


def table_by_code(read):
    return {row[1]: row for row in read["bom"]["cells"][1:]}


class Collection(list):
    @property
    def Count(self):
        return len(self)

    def Item(self, index):
        if isinstance(index, str):
            return next(item for item in self if item.Name == index)
        return self[index - 1]

    def Remove(self, index):
        del self[index - 1]


class Sketch:
    def __init__(self):
        self.GeometricElements = Collection()
        self.Constraints = Collection()
        self.Constraints.AddMonoEltCst = self.add_constraint
        self.editing = False

    def add_constraint(self, kind, reference):
        item = Obj(Name="Constraint", Type=kind, Status=0, Mode=0,
                   Dimension=Obj(Value=0., ReadOnly=False, OptionalRelation=None), binding=reference.DisplayName)
        item.IsInactive = lambda: False
        item.GetConstraintElement = lambda index: reference
        self.Constraints.append(item)
        return item

    def SetAbsoluteAxisData(self, coords):
        self.coords = coords

    def OpenEdition(self):
        self.editing = True
        return self

    def CloseEdition(self):
        self.editing = False

    def Evaluate(self):
        assert self.editing

    @property
    def points(self):
        return [item for item in self.GeometricElements if item.Name in {"Point", STOCK_DATUM}]

    def solve(self):
        if not any(control.Name == STOCK_FIX for control in self.Constraints):
            return
        points = self.points
        x, y = points[0].coords
        w, h = (self.Constraints.Item(f"CADMCP_StockLength{axis}").Dimension.Value for axis in "XY")
        for point, new in zip(points, ((x, y), (x + w, y), (x + w, y + h), (x, y + h)), strict=True):
            point.coords = new
        for item in self.GeometricElements:
            if hasattr(item, "StartPoint"):
                item.coords = (*item.StartPoint.coords, *item.EndPoint.coords)

    def CreatePoint(self, x, y):
        assert self.editing
        point = Obj(Name="Point", coords=(x, y))
        self.GeometricElements.append(point)
        return point

    def CreateLine(self, *coords):
        assert self.editing
        item = Obj(coords=coords)
        self.GeometricElements.append(item)
        return item

    def CreateClosedCircle(self, x, y, radius):
        assert self.editing
        return self.restore_circle(coords=(x, y), Radius=radius)

    def restore_circle(self, **fields):
        item = Obj(**fields)

        def set_circle(x, y, radius):
            assert self.editing
            item.coords, item.Radius = (x, y), radius

        item.SetData = set_circle
        self.GeometricElements.append(item)
        return item


class DraftTable:
    def __init__(self, x, y, rows, cols, height, width):
        self.x, self.y, self.Name, self.AnchorPoint, self.Angle = x, y, "Table.1", 0, 0.
        self.cells = [["" for _ in range(cols)] for _ in range(rows)]
        self.widths, self.heights = [width] * cols, [height] * rows

    @property
    def NumberOfRows(self):
        return len(self.cells)

    @property
    def NumberOfColumns(self):
        return len(self.widths)

    def SetColumnSize(self, index, size):
        self.widths[index - 1] = size

    def GetColumnSize(self, index):
        return self.widths[index - 1]

    def GetRowSize(self, index):
        return self.heights[index - 1]

    def SetCellString(self, row, col, text):
        self.cells[row - 1][col - 1] = text

    def GetCellString(self, row, col):
        return self.cells[row - 1][col - 1]

    def SetCellAlignment(self, row, col, alignment):
        assert alignment == 4

    def GetCellObject(self, row, col):
        return Obj(SetFontSize=lambda start, length, size: None)


def fixture_vertices(doc):
    if hasattr(doc, "Part"):
        pad = doc.Part.MainBody.Shapes[0]
        profile = [item.coords for item in pad.Sketch.points]
        return [(*point, z) for point, z in product(profile, (0, pad.FirstLimit.Dimension.Value))]
    corners = []
    for child in doc.Product.Products:
        pose = child.Position.coords
        for point in fixture_vertices(child.ReferenceProduct.Parent):
            corners.append(tuple(pose[9 + row] + sum(pose[col * 3 + row] * point[col] for col in range(3))
                                 for row in range(3)))
    return corners


class DraftLeader:
    def __init__(self, x, y):
        self.coords = (x, y)

    def ModifyPoint(self, index, x, y):
        assert index == 1
        self.coords = (x, y)


class DraftText:
    def __init__(self, Text, x, y, Name="Text", AnchorPosition=1, leader_points=(), FrameType=0, parameter_link=""):
        self.Text, self.x, self.y = Text, x, y
        self.Name, self.AnchorPosition = Name, AnchorPosition
        self.FrameType, self.parameter_link = FrameType, parameter_link
        self.Leaders = Collection(DraftLeader(*point) for point in leader_points)
        self.Leaders.Add = lambda x, y: self.Leaders.append(DraftLeader(x, y))

    @property
    def NbLink(self):
        return int(bool(self.parameter_link))

    def GetParameterLink(self, index):
        assert index == 1
        return Obj(Name=self.parameter_link)

    def InsertVariable(self, start, length, parameter):
        assert start == 0 and length == len(self.Text)
        self.parameter_link, self.Text = parameter.Name, str(parameter.Value)

    def ActivateFrame(self, frame):
        self.FrameType = frame

    def SetFontSize(self, start, length, size):
        pass

    def data(self):
        return {"Text": self.Text, "x": self.x, "y": self.y, "Name": self.Name,
                "AnchorPosition": self.AnchorPosition, "leader_points": [item.coords for item in self.Leaders],
                "FrameType": self.FrameType, "parameter_link": self.parameter_link}


class DraftView:
    def __init__(self, name, view_type=12):
        self.Name, self.ViewType = name, view_type
        self.Dimensions, self.Texts = Collection(), Collection()
        def add_text(value, x, y):
            text = DraftText(value, x / 1000, y / 1000)
            self.Texts.append(text)
            return text

        self.Texts.Add = add_text
        self.Tables = Collection()

        def add_table(*args):
            table = DraftTable(*args)
            self.Tables.append(table)
            return table

        self.Tables.Add = add_table
        self.Scale2 = 1.
        self.xAxisData = self.yAxisData = 0.
        self.GenerativeBehavior = Obj(Update=self.update, DefineFrontView=self.front_or_iso(1),
                                      DefineIsometricView=self.front_or_iso(8), DefineProjectionView=self.project)

    def IsGenerative(self):
        return self.ViewType not in {0, 12, 13}

    def UnAlignedWithReferenceView(self):
        assert self.ReferenceView is self.GenerativeBehavior.ParentView

    def front_or_iso(self, view_type):
        def define(*axes):
            self.ViewType = view_type
            self.GenerativeBehavior.coords = axes
            self.GenerativeBehavior.view = self
        return define

    def project(self, behavior, projection):
        assert behavior.view.ViewType == 1
        settings = {0: (3, (0, 1, 0, 0, 0, 1)), 1: (2, (0, -1, 0, 0, 0, 1)),
                    2: (4, (1, 0, 0, 0, 1, 0)), 3: (5, (-1, 0, 0, 0, 1, 0)),
                    4: (6, (-1, 0, 0, 0, 0, 1))}
        self.ViewType, self.GenerativeBehavior.coords = settings[projection]
        self.GenerativeBehavior.ParentView = behavior.view

    def update(self):
        corners = fixture_vertices(self.GenerativeBehavior.Document)
        axes = self.GenerativeBehavior.coords
        self.coords = []
        for axis in (axes[:3], axes[3:]):
            coords = [sum(d * c for d, c in zip(axis, corner)) * self.Scale2 for corner in corners]
            self.coords.extend((min(coords), max(coords)))
        for dim in self.Dimensions:
            if isinstance(dim, DraftDimension):
                if dim.DimType == 9:
                    dim.mm = self.GenerativeBehavior.Document.Part.MainBody.Shapes.Item(dim.axis).Diameter.Value
                elif dim.target:
                    hole = self.GenerativeBehavior.Document.Part.MainBody.Shapes.Item(dim.target)
                    dim.mm = next(control.Dimension.Value for control in hole.Sketch.Constraints
                                  if control.axis == "xy".index(dim.axis))
                else:
                    values = [point["xyz".index(dim.axis)] for point in corners]
                    dim.mm = max(values) - min(values)


class DraftDimension:
    def __init__(self, name, axis, mm, status=11, fake=0, dim_type=2, prefix="", suffix="", target="", extension_axis=""):
        self.Name, self.axis, self.mm, self.DimStatus, self.fake = name, axis, mm, status, fake
        self.DimType, self.prefix, self.suffix = dim_type, prefix, suffix
        self.target = target
        self.extension_axis = extension_axis or axis
        self.NbExtLine = 2

    @property
    def coords(self):
        if self.extension_axis == "x":
            return (2, 7, 2, 13, 2, 15, 8, 6, 8, 13, 8, 15)
        if self.extension_axis == "y":
            return (2, 7, 13, 7, 15, 7, 1, 9, 13, 9, 15, 9)
        return (0,) * 12

    def set_text(self, index, prefix, suffix):
        assert index == 1
        self.prefix, self.suffix = prefix, suffix

    def GetValue(self):
        return Obj(Value=self.mm, FakeDimType=self.fake, coords=(self.prefix, self.suffix), SetPSText=self.set_text)


class PartHole:
    def __init__(self, pad, x, y, face):
        self.pad, self.xy, self.face = pad, (x, y), face
        self.Name, self.Type, self.ThreadingMode, self.BottomType = "Hole", 0, 0, 0
        self.Diameter = Obj(Value=10., ReadOnly=False, OptionalRelation=None)
        self.BottomLimit = Obj(LimitMode=0)
        self.Sketch = Obj(Constraints=Collection())

    @property
    def center(self):
        if self.Sketch.Constraints:
            coords = list(self.xy)
            for control in self.Sketch.Constraints:
                coords[control.axis] = control.datum + control.Dimension.Value
            return tuple(coords)
        return self.xy

    def add_offset(self, axis, datum, name, value):
        control = Obj(axis=axis, datum=datum, Name=name, Type=1, Status=0,
                      Dimension=Obj(Value=value, ReadOnly=False, OptionalRelation=None), IsInactive=lambda: False)
        self.Sketch.Constraints.append(control)

    @property
    def coords(self):
        z = self.pad.FirstLimit.Dimension.Value if self.face == "top" else 0.
        return (*self.center, z)

    def SetOrigin(self, x, y, z):
        assert z == self.coords[2]
        assert not self.Sketch.Constraints
        self.xy = (x, y)


class PadSelection:
    def Clear(self):
        self.pad = None
        self.found = []

    def Add(self, pad):
        self.pad = pad

    def Search(self, query):
        thickness = self.pad.FirstLimit.Dimension.Value
        if query == "Topology.CGMEdge,sel":
            points = [item.coords for item in self.pad.Sketch.points]
            xmin, ymin = points[0]
            xmax, ymax = points[2]
            self.found = [Obj(face=face, axis=axis, datum=datum, GeometryName=10,
                              coords=(*p, z, (p[0]+q[0])/2, (p[1]+q[1])/2, z, *q, z))
                          for face, z in (("top", thickness), ("bottom", 0.))
                          for axis, datum, p, q in ((0, xmin, (xmin, ymin), (xmin, ymax)),
                                                    (1, ymin, (xmin, ymin), (xmax, ymin)))]
            return
        assert query == "Topology.CGMFace,sel"
        self.found = [
            Obj(face="side", GeometryName=7, coords=(0, 0, 0, 1, 0, 0, 0, 0, 1)),
            Obj(face="top", GeometryName=7, coords=(0, 0, thickness, 1, 0, 0, 0, 1, 0)),
            Obj(face="bottom", GeometryName=7, coords=(0, 0, 0, 0, 1, 0, 1, 0, 0)),
        ]

    @property
    def Count2(self):
        return len(self.found)

    def Item2(self, index):
        return Obj(Reference=self.found[index - 1])


class Documents(Collection):
    def __init__(self):
        super().__init__()
        self.events = []
        self.edit_saved = lambda data: None
        self.edit_drawing = lambda data: None
        self.edit_product = lambda data: None
        self.clash_result = []
        self.clash_runs = []
        self.edit_analysis = lambda children: None
        self.prefer_siblings = True
        self.prefer_drawing_siblings = True
        self.step = b"ISO-10303-21;\n#1=MANIFOLD_SOLID_BREP('',#2);\nEND-ISO-10303-21;\n"
        self.pdf = b"%PDF-1.7\nreview fixture\n%%EOF\n"

    def Add(self, kind):
        if kind == "Drawing":
            return self._new_drawing()
        if kind == "Product":
            return self._new_product()
        assert kind == "Part"
        return self._new()

    def Open(self, name):
        self.events.append(("open", name))
        data = json.loads(Path(name).read_text(encoding="utf-8"))
        if Path(name).suffix == ".CATDrawing":
            return self._reopen_drawing(name, data)
        if Path(name).suffix == ".CATProduct":
            return self._new_product(name, data)
        doc = self._new(name)
        sketch = Sketch()
        sketch.Name, sketch.coords = data["sketch"], data["axis"]
        for row in data["geometry"]:
            if "Radius" in row:
                sketch.restore_circle(**row)
            else:
                sketch.GeometricElements.append(Obj(**row))
        corners = {tuple(point.coords): point for point in sketch.points}
        for edge in sketch.GeometricElements:
            if edge.Name.startswith("CADMCP_Edge_"):
                edge.StartPoint = corners[tuple(edge.coords[:2])]
                edge.EndPoint = corners[tuple(edge.coords[2:])]
        for name, kind, value, binding, *flags in data.get("constraints", []):
            constraint = sketch.add_constraint(kind, Obj(DisplayName=binding))
            constraint.Name, constraint.Dimension.Value = name, value
            if flags:
                constraint.Mode, constraint.Dimension.ReadOnly = flags
        pad = doc.Part.ShapeFactory.AddNewPad(sketch, data["thickness"])
        pad.Name = data["pad"]
        for row in data.get("hole_features", []):
            hole = PartHole(pad, *row["xy"], row["face"])
            hole.Name, hole.Type, hole.ThreadingMode = row["name"], row["type"], row["threading"]
            hole.BottomLimit.LimitMode, hole.Diameter.Value = row["limit"], row["diameter"]
            for control in row.get("offsets", []):
                hole.add_offset(*control)
            doc.Part.MainBody.Shapes.append(hole)
        doc.Product.PartNumber = data.get("part_no", "Part1")
        doc.Product.Nomenclature = data.get("title", "")
        pad.FirstLimit.Dimension.ReadOnly = data.get("read_only", False)
        doc.inertia_error = data.get("inertia_error", 0)
        return doc

    def _new(self, name="Part1.CATPart"):
        body = Obj(Shapes=Collection(), Sketches=Obj(Add=lambda plane: Sketch()))

        def update():
            if body.Shapes:
                body.Shapes[0].Sketch.solve()

        def add_pad(sketch, depth):
            assert not sketch.editing
            item = Obj(Sketch=sketch, FirstLimit=Obj(Dimension=Obj(Value=depth, ReadOnly=False, OptionalRelation=None)))
            body.Shapes.append(item)
            return item

        def add_hole(x, y, z, support, depth):
            pad = body.Shapes[0]
            assert part.InWorkObject is body.Shapes[-1]
            assert z == support.coords[2] and depth == pad.FirstLimit.Dimension.Value
            hole = PartHole(pad, x, y, support.face)
            body.Shapes.append(hole)
            return hole

        def add_constrained_hole(x, y, z, edge_x, edge_y, support, depth):
            assert edge_x.face == edge_y.face == support.face
            assert (edge_x.axis, edge_y.axis) == (0, 1)
            hole = add_hole(x, y, z, support, depth)
            hole.add_offset(1, edge_y.datum, "Offset.1", y - edge_y.datum)
            hole.add_offset(0, edge_x.datum, "Offset.2", x - edge_x.datum)
            return hole

        part = Obj(MainBody=body, Bodies=Collection([body]), OriginElements=Obj(PlaneXY=object()),
                   ShapeFactory=Obj(AddNewPad=add_pad, AddNewHoleFromPoint=add_hole, AddNewHoleWith2Constraints=add_constrained_hole),
                   CreateReferenceFromObject=lambda obj: Obj(DisplayName=obj.Name),
                   Update=update, IsInactive=lambda feature: False, IsUpToDate=lambda feature: True)
        doc = Obj(Part=part, FullName=name, inertia_error=0, Selection=PadSelection(),
                  GetWorkbench=lambda name: Obj(GetMeasurable=lambda reference: reference) if name == "SPAWorkbench" else None)

        def save_as(path):
            pad = body.Shapes[0]
            geometry = []
            for item in pad.Sketch.GeometricElements:
                row = {k: v for k, v in vars(item).items() if k in {"Name", "Radius", "coords"}}
                if hasattr(item, "StartPoint"):
                    assert (*item.StartPoint.coords, *item.EndPoint.coords) == tuple(item.coords)
                geometry.append(row)
            holes = [{"name": hole.Name, "xy": hole.center, "face": hole.face, "diameter": hole.Diameter.Value,
                      "type": hole.Type, "threading": hole.ThreadingMode, "limit": hole.BottomLimit.LimitMode,
                      "offsets": [[c.axis, c.datum, c.Name, c.Dimension.Value] for c in hole.Sketch.Constraints]}
                     for hole in body.Shapes[1:]]
            data = {"pad": pad.Name, "sketch": pad.Sketch.Name, "axis": pad.Sketch.coords, "hole_features": holes,
                    "geometry": geometry, "thickness": pad.FirstLimit.Dimension.Value,
                    "read_only": pad.FirstLimit.Dimension.ReadOnly, "part_no": doc.Product.PartNumber,
                    "title": doc.Product.Nomenclature,
                    "constraints": [[c.Name, c.Type, c.Dimension.Value, c.binding, c.Mode, c.Dimension.ReadOnly]
                                    for c in pad.Sketch.Constraints]}
            self.edit_saved(data)
            Path(path).write_text(json.dumps(data), encoding="utf-8")
            doc.FullName = path
            self.events.append(("save", path))

        def close():
            self.events.append(("close", doc.FullName))
            self.remove(doc)

        def inertia(kind):
            assert kind == "Inertia"
            pad = body.Shapes[0]
            geometry = pad.Sketch.GeometricElements
            corners = [item.coords for item in pad.Sketch.points]
            radii = [item.Radius for item in geometry if hasattr(item, "Radius")]
            radii.extend(hole.Diameter.Value / 2 for hole in body.Shapes[1:])
            xs, ys = zip(*corners)
            thickness = pad.FirstLimit.Dimension.Value
            volume = ((max(xs) - min(xs)) * (max(ys) - min(ys)) - math.pi * sum(r**2 for r in radii)) * thickness
            return Obj(Mass=(volume + doc.inertia_error) * 1e-9, coords=(0, 0, thickness / 2000))

        def export(path, fmt):
            assert fmt == "stp"
            Path(path + ".stp").write_bytes(self.step)

        doc.Product = Obj(GetTechnologicalObject=inertia, Parent=doc, PartNumber="Part1", Nomenclature="")
        doc.SaveAs, doc.Close, doc.ExportData = save_as, close, export
        doc.Save = lambda: save_as(doc.FullName)
        self.append(doc)
        return doc

    def _new_product(self, name="Product1.CATProduct", data=None):
        children, constraints = Collection(), Collection()
        root = Obj(Name="Root", PartNumber="Product1", Products=children, Update=lambda: None,
                   Connections=lambda key: constraints, CreateReferenceFromName=lambda label: Obj(DisplayName=label))
        doc = Obj(FullName=name, Product=root)
        root.Parent = doc
        self.append(doc)

        def add_files(paths, method):
            assert method == "All"
            for native_path in paths:
                stored = Path(native_path)
                sibling = Path(doc.FullName).with_name(stored.name)
                source = str(sibling) if self.prefer_siblings and sibling.is_absolute() and sibling.is_file() else str(stored)
                target = next((other for other in self if other.FullName == source), None) or self.Open(source)
                position = Obj(coords=(1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0))
                position.SetComponents = lambda values, pos=position: setattr(pos, "coords", values)
                children.append(Obj(Name=f"Component.{children.Count + 1}", ReferenceProduct=target.Product,
                                    Position=position, HasAMasterShapeRepresentation=lambda: True))

        def add_constraint(kind, ref):
            assert kind == 0
            constraint = Obj(Name="Fix", Type=kind, ReferenceType=0, Status=0, binding=ref.DisplayName, inactive=False)
            constraint.IsInactive = lambda: constraint.inactive
            constraint.GetConstraintElement = lambda index: Obj(DisplayName=constraint.binding)
            constraints.append(constraint)
            return constraint

        def save_as(path):
            result = {"part_no": root.PartNumber, "children": [[child.Name, child.ReferenceProduct.Parent.FullName,
                                                                child.Position.coords] for child in children],
                      "constraints": [[fix.Name, fix.binding, fix.Status, fix.ReferenceType, fix.inactive]
                                      for fix in constraints]}
            self.edit_product(result)
            Path(path).write_text(json.dumps(result), encoding="utf-8")
            doc.FullName = path

        def export(path, fmt):
            assert fmt == "stp"
            Path(path + ".stp").write_bytes(self.step)

        def work_mode(mode):
            assert mode == 2
            assert not Path(doc.FullName).is_absolute()
            self.edit_analysis(children)

        def clash_feature():
            clash = Obj(Conflicts=Collection())

            def compute():
                assert not Path(doc.FullName).is_absolute()
                assert clash.ComputationType == clash.InterferenceType == 0
                self.clash_runs.append([(item.Name, item.ReferenceProduct.Parent.FullName, list(item.Position.coords))
                                        for item in children])

                def endpoint(index):
                    return children.Item(index) if isinstance(index, int) else Obj(Name=index)

                for first, second, kind, value in self.clash_result:
                    clash.Conflicts.append(Obj(FirstProduct=endpoint(first), SecondProduct=endpoint(second),
                                               Type=kind, Value=value))

            clash.Compute = compute
            return clash

        children.AddComponentsFromFiles = add_files
        constraints.AddMonoEltCst = add_constraint
        root.ApplyWorkMode = work_mode
        root.GetTechnologicalObject = lambda name: Obj(Add=clash_feature) if name == "Clashes" else None
        doc.SaveAs, doc.Save, doc.ExportData = save_as, lambda: save_as(doc.FullName), export
        doc.Close = lambda: self.remove(doc)
        if data is not None:
            root.PartNumber = data["part_no"]
            for occurrence, source, placement in data["children"]:
                add_files([source], "All")
                children[-1].Name, children[-1].Position.coords = occurrence, placement
            for name, binding, status, reference_type, inactive in data["constraints"]:
                fix = add_constraint(0, Obj(DisplayName=binding))
                fix.Name, fix.Status, fix.ReferenceType, fix.inactive = name, status, reference_type, inactive
        return doc

    def _new_drawing(self, name="Drawing1.CATDrawing"):
        views = Collection((DraftView("Main View", 13), DraftView("Background View", 0)))

        def add_view(view_name):
            view = DraftView(view_name)
            views.append(view)
            return view

        def size():
            paper = {6: (210, 297), 5: (297, 420)}[sheet.PaperSize]
            return paper[::-1] if sheet.Orientation == 1 else paper

        def update():
            for view in views:
                if view.IsGenerative():
                    view.update()

        def generate():
            supported = {"CADMCP_front": "xz", "CADMCP_back": "xz", "CADMCP_top": "xy", "CADMCP_bottom": "xy",
                         "CADMCP_left": "yz", "CADMCP_right": "yz"}
            assert all(view.Name in supported for view in views if view.IsGenerative())
            first = next(view for view in views if view.IsGenerative())
            shapes = first.GenerativeBehavior.Document.Part.MainBody.Shapes
            pad = shapes[0]
            controls = {row.Name: row.Dimension.Value for row in pad.Sketch.Constraints}
            for axis, millimeters in (("x", controls.get("CADMCP_StockLengthX")),
                                      ("y", controls.get("CADMCP_StockLengthY")), ("z", pad.FirstLimit.Dimension.Value)):
                if millimeters is not None:
                    view = next((item for item in views if axis in supported.get(item.Name, "")), None)
                    if view is not None:
                        view.Dimensions.append(DraftDimension(f"Auto_{axis}", axis, millimeters))
            for view in views:
                if view.Name in {"CADMCP_top", "CADMCP_bottom"}:
                    view.Dimensions.extend(DraftDimension(f"Auto_{hole.Name}", hole.Name, hole.Diameter.Value, dim_type=9)
                                           for hole in shapes[1:])
                    for hole in shapes[1:]:
                        for control in hole.Sketch.Constraints:
                            axis = "xy"[control.axis]
                            view.Dimensions.append(DraftDimension(f"Auto_{hole.Name}_{axis}", axis, control.Dimension.Value,
                                                                   dim_type=0, target=hole.Name))
                    break

        views.Add = add_view
        sheet = Obj(Views=views, GetPaperWidth=lambda: size()[0], GetPaperHeight=lambda: size()[1], ForceUpdate=update,
                    GenerateDimensions=generate)
        parameters = Collection()
        def create_parameter(key, value):
            parameter = Obj(Name=key, Value=value)
            parameters.append(parameter)
            return parameter

        parameters.CreateString = parameters.CreateInteger = create_parameter
        doc = Obj(Sheets=Collection([sheet]), Parameters=parameters, FullName=name)

        def save_as(path):
            rows = []
            for view in views:
                if view.IsGenerative():
                    behavior = view.GenerativeBehavior
                    parent = getattr(behavior, "ParentView", None)
                    rows.append({"name": view.Name, "type": view.ViewType, "scale": view.Scale2, "bounds": view.coords,
                                 "position": [view.xAxisData, view.yAxisData], "axes": behavior.coords,
                                 "source": behavior.Document.FullName, "parent": parent.Name if parent else None,
                                 "texts": [text.data() for text in view.Texts],
                                 "statuses": [dimension.DimStatus for dimension in view.Dimensions if not isinstance(dimension, DraftDimension)],
                                 "native_dims": [[d.Name, d.axis, d.mm, d.DimStatus, d.fake, d.DimType,
                                                  d.prefix, d.suffix, d.target, d.extension_axis]
                                                 for d in view.Dimensions if isinstance(d, DraftDimension)]})
            data = {"sheet": [sheet.PaperSize, sheet.Orientation, sheet.Scale2, sheet.ProjectionMethod],
                    "views": rows, "texts": [text.data() for text in views[1].Texts],
                    "parameters": [vars(parameter) for parameter in parameters],
                    "tables": [vars(table) for table in views[1].Tables]}
            self.edit_drawing(data)
            Path(path).write_text(json.dumps(data), encoding="utf-8")
            doc.FullName = path
            self.events.append(("save", path))

        def close():
            self.events.append(("close", doc.FullName))
            self.remove(doc)

        def export(path, fmt):
            assert fmt == "pdf"
            Path(path + ".pdf").write_bytes(self.pdf)

        doc.SaveAs, doc.Close, doc.ExportData = save_as, close, export
        doc.Save = lambda: save_as(doc.FullName)
        self.append(doc)
        return doc

    def _reopen_drawing(self, name, data):
        doc = self._new_drawing(name)
        sheet = doc.Sheets.Item(1)
        sheet.PaperSize, sheet.Orientation, sheet.Scale2, sheet.ProjectionMethod = data["sheet"]
        doc.Parameters.extend(Obj(**parameter) for parameter in data["parameters"])
        sheet.Views.Item(2).Texts.extend(DraftText(**text) for text in data["texts"])
        for table in data["tables"]:
            native = sheet.Views.Item(2).Tables.Add(table["x"], table["y"], 0, 0, 0, 0)
            vars(native).update(table)
        for row in data["views"]:
            source = Path(row["source"])
            sibling = Path(name).with_name(source.name)
            if self.prefer_drawing_siblings and sibling.is_file():
                source = sibling
            part = next((doc for doc in self if doc.FullName == str(source)), None)
            view = sheet.Views.Add(row["name"])
            view.ViewType, view.Scale2, view.coords = row["type"], row["scale"], row["bounds"]
            view.xAxisData, view.yAxisData = row["position"]
            view.GenerativeBehavior.coords = row["axes"]
            view.GenerativeBehavior.Document = part or self.Open(str(source))
            view.Texts.extend(DraftText(**text) for text in row["texts"])
            view.Dimensions.extend(Obj(DimStatus=status) for status in row["statuses"])
            view.Dimensions.extend(DraftDimension(*dim) for dim in row.get("native_dims", []))
            if row["parent"]:
                view.GenerativeBehavior.ParentView = sheet.Views.Item(row["parent"])
        return doc


@pytest.fixture
def adapter():
    adapter = object.__new__(CatiaAdapter)
    adapter.version = "34"

    def evaluate(script, language, function, arguments):
        assert language == 0 and f"Function {function}(" in script and len(arguments) == 1
        if function == "HoleDirection":
            return (0, 0, -1 if arguments[0].face == "top" else 1)
        return arguments[0].coords

    adapter.app = Obj(DisplayFileAlerts=True, Documents=Documents(), SystemService=Obj(Evaluate=evaluate))
    return adapter


def test_catia_gateway_build_cold_read_modify_and_publish(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-test", target="catia")
    built = service.build(plate)
    assert built["rules"]["passed"]
    path = Path(built["file"])
    assert path.suffix == ".CATPart"
    events = adapter.app.Documents.events
    assert [event for event, _ in events] == ["save", "close", "open", "close"]
    assert all(name != str(path) and Path(name).name == path.name for _, name in events)
    native = service.open_existing(str(path), native_readback=True)
    assert native["readonly"] and native["file_version"] is None
    assert native["bbox_mm"] == [80, 50, 8]
    assert native["volume_mm3"] == pytest.approx(plate_volume(8))
    assert native["holes"] == [{"center_mm": [-25, 5], "diameter_mm": 7},
                               {"center_mm": [17, -8], "diameter_mm": 9}]
    assert {name: row["face"] for name, row in native["hole_features"].items()} == {
        "CADMCP_Hole_0001": "top", "CADMCP_Hole_0002": "bottom"}
    assert native["hole_features"]["CADMCP_Hole_0001"]["offsets_mm"] == {"x": 15, "y": 30}
    service.set_parameters(plate.name, {"T": 12, "HoleX": -20})
    release = Path(service.commit("A", by="CADMCP")["release"])
    archive = release / path.name
    snapshot = archive.read_bytes()
    current = service.open_existing(str(archive), native_readback=True)
    assert current["holes"][0]["center_mm"] == [-20, 5]
    assert current["volume_mm3"] == pytest.approx(plate_volume(12))
    step = service.export_release(str(archive), "step")
    assert Path(step["file"]).read_bytes() == adapter.app.Documents.step
    assert archive.read_bytes() == snapshot
    assert adapter.app.DisplayFileAlerts and not adapter.app.Documents


@pytest.mark.parametrize("sensor", ["volume", "specified hole"])
def test_catia_rejects_bad_disk_readback_without_replacing_previous_part(adapter, plate, tmp_path, sensor):
    resolved = resolve_part(plate)
    file = adapter.build_part(plate, resolved, tmp_path).path
    original = file.read_bytes()

    def corrupt(data):
        if sensor == "volume":
            data["inertia_error"] = 10
        else:
            data["hole_features"][0]["offsets"][1][3] = 16

    adapter.app.Documents.edit_saved = corrupt
    with pytest.raises(CadError, match="disagrees|specified bounds") as error:
        adapter.build_part(plate, resolved, tmp_path)
    assert error.value.code == NATIVE_ERROR
    assert file.read_bytes() == original and list(tmp_path.iterdir()) == [file]
    assert not adapter.app.Documents and adapter.app.DisplayFileAlerts


def test_catia_refuses_open_or_invalid_sources_and_incomplete_step(adapter, plate, tmp_path):
    file = adapter.build_part(plate, resolve_part(plate), tmp_path).path
    loaded = adapter.app.Documents.Open(str(file))
    with pytest.raises(CadError, match="already loaded"):
        adapter.read_native(file)
    assert adapter.app.Documents == [loaded]
    loaded.Close()
    step = tmp_path / "existing.step"
    step.write_bytes(b"existing deliverable")
    adapter.app.Documents.step = b"ISO-10303-21;\n#1=OPEN_SHELL('',());\nEND-ISO-10303-21;"
    with pytest.raises(CadError, match="solid exchange record"):
        adapter.export(file, "step", step)
    assert step.read_bytes() == b"existing deliverable"

    data = plate.model_dump()
    data["features"][0].update(depth=2)
    blind = PartSpec.model_validate(data)
    with pytest.raises(CadError) as unsupported:
        adapter.build_part(blind, resolve_part(blind), tmp_path)
    assert unsupported.value.code == CAPABILITY_UNSUPPORTED
    data = plate.model_dump()
    data["base"]["profile"]["corner_radius"] = 3
    rounded = PartSpec.model_validate(data)
    with pytest.raises(CadError) as unsupported:
        adapter.build_part(rounded, resolve_part(rounded), tmp_path)
    assert unsupported.value.code == CAPABILITY_UNSUPPORTED
    data = plate.model_dump()
    data["features"][0]["positions"] = [[-39, 0]]
    edge = PartSpec.model_validate(data)
    with pytest.raises(CadError) as invalid:
        adapter.build_part(edge, resolve_part(edge), tmp_path)
    assert invalid.value.code == SPEC_INVALID


@pytest.mark.parametrize("projection", ["first_angle", "third_angle"])
@pytest.mark.usefixtures("signed_commits")
def test_catia_publishes_complete_plate_drawing_and_pdf(adapter, plate, tmp_path, projection):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-drawing", target="catia")
    master = Path(service.build(plate)["file"])
    drawing = service.build(drawing_spec(plate, projection))
    review = Path(drawing["file"])
    assert review.suffix == ".CATDrawing" and drawing["regen"]["status"] == "warnings"
    native = service.open_existing(str(review), native_readback=True)
    assert native["references"] == [str(master)] and native["projection"] == projection
    assert native["size_mm"] == [210, 297]
    assert {"front", "top", "left"} <= native["views"].keys()
    assert drawing_values(native) == {"overall_x": 80, "overall_y": 50, "overall_z": 8, "Left": 7, "Right": 9}
    assert drawing_positions(native) == {"ord:top.x=15": 15, "ord:top.x=57": 57, "ord:top.y=17": 17, "ord:top.y=30": 30}
    assert native["coordinate_origin"]["tip_mm"] == [-40, -25] and native["review_only"]
    assert any("CF-1" in line for line in native["notes"])
    assert not adapter.app.Documents
    front = native["views"]["front"]
    top = native["views"]["top"]
    front_center_y = front["axis_on_sheet_mm"][1] + 4 * front["scale"]
    assert (top["axis_on_sheet_mm"][1] < front_center_y) == (projection == "first_angle")
    assert Path(service.export(drawing["name"], "pdf")["file"]).read_bytes() == adapter.app.Documents.pdf

    changed = service.set_parameters(plate.name, {"T": 12})
    assert changed["rebuilt_dependents"] == [drawing["name"]]
    native = service.open_existing(str(review), native_readback=True)
    front = native["views"]["front"]
    assert front["bounds_mm"][3] - front["bounds_mm"][2] == pytest.approx(12 * front["scale"])
    assert drawing_values(native) == {"overall_x": 80, "overall_y": 50, "overall_z": 12, "Left": 7, "Right": 9}
    checks = service.validate(drawing["name"])
    assert checks["gates"]["drawings_no_error"]
    with adapter._operation("add native inspection note"), adapter._cold_document(review, "drawing") as doc:
        doc.Sheets.Item(1).Views.Item("CADMCP_top").Texts.Add("检验孔位", 4, 8)
        doc.Save()
    before_release = review.read_bytes()
    archive = Path(service.commit("A", by="CADMCP")["release"])
    assert review.read_bytes() == before_release
    drawing_path = archive / review.name
    archived = service.open_existing(str(drawing_path), native_readback=True)
    assert archived["references"] == [str(archive / master.name)] and not archived["review_only"]
    assert archived["revision"]["cells"][1][0] == "A" and archived["revision"]["cells"][1][-1] == "张工"
    assert archived["coordinate_origin"] == native["coordinate_origin"]
    assert drawing_values(archived) == drawing_values(native) and drawing_positions(archived) == drawing_positions(native)
    assert "检验孔位" in archived["views"]["top"]["texts"] and "审阅图 / REVIEW ONLY" not in archived["notes"]
    published = json.loads((archive / "change_report.json").read_text(encoding="utf-8"))
    assert published["release_references"][review.name]["internal"] == [master.name]
    assert published["release_references"][review.name]["revision_stamped"] == "A"
    stamped_bytes = drawing_path.read_bytes()
    assert drawing_path.with_suffix(".pdf").read_bytes() == adapter.app.Documents.pdf
    exported = service.export_release(str(drawing_path), "pdf")
    assert Path(exported["file"]).read_bytes() == adapter.app.Documents.pdf and drawing_path.read_bytes() == stamped_bytes
    moved = tmp_path / "moved"
    shutil.copytree(archive, moved)
    moved_report = adapter.read_native(moved / review.name)
    assert moved_report["references"] == [str(moved / master.name)]
    assert moved_report["revision"] == archived["revision"]
    assert not adapter.app.Documents


@pytest.mark.parametrize("edit_mode", ["native", "spec"])
@pytest.mark.usefixtures("signed_commits")
def test_catia_continues_a_published_drawing_and_keeps_prior_release(adapter, plate, tmp_path, edit_mode):
    policy = Policy.load(None, tmp_path / "workspaces")
    policy.allow_upgrade_save = True
    service = CadService(policy, [Target("catia", adapter)])
    service.change_begin("catia-continue", target="catia")
    master = Path(service.build(plate)["file"])
    drawing = service.build(drawing_spec(plate))
    draft = Path(drawing["file"])
    first = Path(service.commit("A", description="检具安装板初版")["release"])
    old = {p.name: p.read_bytes() for p in (first / draft.name, first / master.name)}
    restored = service.change_begin("catia-continue", target="catia", base_revision="A")
    assert set(restored["restored_models"]) == {plate.name, drawing["name"]}
    if edit_mode == "native":
        edit = service.edit_existing(master.name, dimensions(**{"CADMCP_Hole_0001.X": -11}))
        assert edit["applied"] and edit["rules"]["passed"], (edit["refreshed"], edit["findings"])
    else:
        changed = service.set_parameters(plate.name, {"HoleX": -11})
        assert changed["rebuilt_dependents"] == [drawing["name"]]
    updated_draft = adapter.read_native(service._get(drawing["name"]).file)
    assert updated_draft["review_only"] and updated_draft["revision"] is None
    second = Path(service.commit("B", description="左孔向右移动")["release"])
    revised = adapter.read_native(second / draft.name)
    assert revised["references"] == [str(second / master.name)]
    assert revised["revision"]["number"] == "B"
    assert [row[0] for row in revised["revision"]["cells"][1:]] == ["B", "A"]
    coordinate_key = "ord:top.x=15" if edit_mode == "native" else "ord:top.x=29"
    assert drawing_positions(revised)[coordinate_key] == 29.
    assert all((first / name).read_bytes() == value for name, value in old.items())


@pytest.mark.parametrize("defect", ["archive_link", "revision_data", "omitted_dimensions"])
@pytest.mark.usefixtures("signed_commits")
def test_catia_cancels_release_when_archived_drawing_is_unusable(adapter, plate, tmp_path, defect):
    policy = Policy.load(None, tmp_path / "workspaces")
    if defect == "omitted_dimensions":
        policy.commit_requires = [gate for gate in policy.commit_requires if gate != "drawings_no_error"]
    service = CadService(policy, [Target("catia", adapter)])
    service.change_begin("catia-reject-release", target="catia")
    service.build(plate)
    spec = drawing_spec(plate)
    if defect == "omitted_dimensions":
        spec = spec.model_copy(update={"dimensions": "none"})
    drawing = Path(service.build(spec)["file"])
    snapshot = drawing.read_bytes()
    if defect == "archive_link":
        adapter.app.Documents.prefer_drawing_siblings = False
    if defect == "revision_data":
        def corrupt(data):
            for table in data["tables"]:
                if table["Name"] == "CADMCP_RevisionTable":
                    table["cells"][1][0] = "Z"

        adapter.app.Documents.edit_drawing = corrupt
    with pytest.raises(CadError, match="outside its directory|native revision contents|lacks verified plate"):
        service.commit("A")
    assert drawing.read_bytes() == snapshot and not adapter.app.Documents
    assert not (service.policy.release_root / "catia-reject-release" / "A").exists()


def test_catia_reports_equal_projected_dimensions_without_guessing_the_binding(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-square", target="catia")
    data = plate.model_dump()
    data["base"]["profile"]["height"] = 80
    data["features"] = []
    square = PartSpec.model_validate(data)
    service.build(square)
    drawing = service.build(drawing_spec(square))
    native = service.open_existing(drawing["file"], native_readback=True)
    assert drawing_values(native) == {"overall_x": 80, "overall_z": 8}
    assert native["views"]["top"]["dimensions"] == 0
    checks = service.validate(drawing["name"])
    missing, = [finding["message"] for finding in checks["models"][0]["findings"] if finding["rule"] == "D005"]
    assert "overall_y" in missing


@pytest.mark.parametrize("circular", [False, True])
def test_catia_grouped_callout_checks_unlabelled_holes_before_saving_refresh(adapter, plate, tmp_path, circular):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-pattern", target="catia")
    data = plate.model_dump()
    data["features"] = [data["features"][0]]
    group = data["features"][0]
    group["positions"] = [] if circular else [[-20, -10], [20, -10]]
    if circular:
        group["pattern"] = {"kind": "circular", "radius": 15, "count": 4}
    part = PartSpec.model_validate(data)
    master = Path(service.build(part)["file"])
    drawing = service.build(drawing_spec(part))
    path = Path(drawing["file"])
    before = path.read_bytes()
    native = service.open_existing(str(path), native_readback=True)
    callout, = [row for row in native["associative_dimensions"] if "suffix" in row]
    count = 4 if circular else 2
    assert callout["hole_features"] == [f"CADMCP_Hole_{i:04d}" for i in range(1, count + 1)]
    assert callout["value_mm"] == 7
    data = json.loads(before)
    dims = [d for view in data["views"] for d in view["native_dims"] if d[5] == 9]
    diameter, = dims
    assert diameter[1] == f"CADMCP_Hole_{count:04d}"  # The edited hole has no individual annotation.
    assert diameter[6:8] == [f"{count}×<DIAMETER>", " 通 均布" if circular else " 通"]

    update = {"CADMCP_Hole_0001.X": 13} if circular else {"CADMCP_Hole_0001.Diameter": 8.5}
    outcome = service.edit_existing(master.name, dimensions(**update))
    assert outcome["applied"] and not outcome["rules"]["passed"]
    refresh, = outcome["refreshed"]
    assert refresh["status"] == "errors"
    assert ("no longer equally spaced" if circular else "does not agree with every native hole") in refresh["errors"][0]
    assert path.read_bytes() == before
    with pytest.raises(CadError, match="through-hole dimension Left"):
        service.export(drawing["name"], "pdf")


def test_catia_equal_diameter_in_distinct_groups_stays_unresolved(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-same-size", target="catia")
    data = plate.model_dump()
    data["features"][1]["size"] = 7
    part = PartSpec.model_validate(data)
    service.build(part)
    drawing = service.build(drawing_spec(part))
    native = service.open_existing(drawing["file"], native_readback=True)
    assert drawing_values(native) == {"overall_x": 80, "overall_y": 50, "overall_z": 8}
    checks = service.validate(drawing["name"])
    missing, = [finding["message"] for finding in checks["models"][0]["findings"] if finding["rule"] == "D005"]
    assert "'Left'" in missing and "'Right'" in missing


def test_catia_legacy_sketch_circles_remain_editable(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-legacy", target="catia")
    master = Path(service.build(plate)["file"])
    data = json.loads(master.read_text(encoding="utf-8"))
    for hole in data.pop("hole_features"):
        data["geometry"].append({"Name": hole["name"], "coords": hole["xy"], "Radius": hole["diameter"] / 2})
    master.write_text(json.dumps(data), encoding="utf-8")
    drawing = service.build(drawing_spec(plate))
    native = service.open_existing(drawing["file"], native_readback=True)
    assert drawing_values(native) == {"overall_x": 80, "overall_y": 50, "overall_z": 8}
    changed = service.edit_existing(master.name, dimensions(**{"CADMCP_Hole_0001.X": -20, "CADMCP_Hole_0001.Diameter": 8.5}))
    assert changed["applied"] and changed["rules"]["passed"], changed
    current = service.open_existing(str(master), native_readback=True)
    assert current["hole_features"] == {}
    assert current["holes"][0] == {"center_mm": [-20, 5], "diameter_mm": 8.5}


def test_catia_separates_equal_x_y_offsets_and_updates_only_the_edited_axis(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-equal-offset", target="catia")
    data = plate.model_dump()
    data["features"] = [data["features"][0]]
    data["features"][0]["positions"] = [[-25, -10]]
    part = PartSpec.model_validate(data)
    master = Path(service.build(part)["file"])
    drawing = service.build(drawing_spec(part))
    before = service.open_existing(drawing["file"], native_readback=True)
    assert drawing_positions(before) == {"ord:top.x=15": 15, "ord:top.y=15": 15}

    outcome = service.edit_existing(master.name, dimensions(**{"CADMCP_Hole_0001.X": -21}))
    assert outcome["applied"] and outcome["refreshed"][0]["status"] == "ok", outcome
    after = service.open_existing(drawing["file"], native_readback=True)
    assert drawing_positions(after) == {"ord:top.x=15": 19, "ord:top.y=15": 15}
    assert drawing_bindings(after) == drawing_bindings(before)


def test_catia_keeps_saved_drawing_when_shared_hole_coordinate_splits(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-split-coordinate", target="catia")
    data = plate.model_dump()
    data["features"][1]["positions"] = [[17, 5]]
    part = PartSpec.model_validate(data)
    master = Path(service.build(part)["file"])
    drawing = service.build(drawing_spec(part))
    path = Path(drawing["file"])
    original = path.read_bytes()
    before = service.open_existing(str(path), native_readback=True)
    shared, = [row for row in before["associative_dimensions"] if row.get("axis") == "y"]
    assert shared["value_mm"] == 30 and shared["hole_features"] == ["CADMCP_Hole_0001", "CADMCP_Hole_0002"]

    outcome = service.edit_existing(master.name, dimensions(**{"CADMCP_Hole_0001.Y": 8}))
    assert outcome["applied"] and outcome["refreshed"][0]["status"] == "errors"
    assert "does not agree with every native datum offset" in outcome["refreshed"][0]["errors"][0]
    assert path.read_bytes() == original
    with pytest.raises(CadError, match="CATIA hole position ord:top.y=30"):
        service.export(drawing["name"], "pdf")


def test_catia_bottom_projection_does_not_count_distance_from_opposite_x_datum(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-bottom", target="catia")
    service.build(plate)
    spec = drawing_spec(plate).model_copy(update={"views": [ViewSpec(type=name) for name in ("front", "bottom", "left")]})
    drawing = service.build(spec)
    native = service.open_existing(drawing["file"], native_readback=True)
    assert drawing_positions(native) == {"ord:bottom.y=17": 17, "ord:bottom.y=30": 30}
    assert any("ord:bottom.-x=" in row["message"] for row in service.validate(drawing["name"])["models"][0]["findings"]
               if row["rule"] == "D005")


@pytest.mark.parametrize(("defect", "message"), [
    ("fake", "uses a fake value"),
    ("missing", "lost a managed dimension"),
    ("stale", "does not agree with the current native model"),
    ("hole_text", "lost its diameter or through-hole text"),
    ("hole_missing", "lost a managed dimension"),
    ("position_direction", "lost its projected datum direction"),
    ("origin_tip", "no longer points to the plate datum corner"),
    ("missing_with_manifest", "lost or moved its generated dimensions"),
])
def test_catia_rejects_bad_saved_dimensions_without_replacing_review(adapter, plate, tmp_path, defect, message):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-dimensions", target="catia")
    service.build(plate)
    spec = drawing_spec(plate)
    review = Path(service.build(spec)["file"])
    before = review.read_bytes()

    def damage_saved_drawing(data):
        front = next(view for view in data["views"] if view["name"] == "CADMCP_front")
        if defect == "fake":
            front["native_dims"][0][4] = 1
        elif defect == "stale":
            front["native_dims"][0][2] += 3
        elif defect == "missing":
            front["native_dims"].pop()
        elif defect in {"hole_text", "hole_missing"}:
            top = next(view for view in data["views"] if view["name"] == "CADMCP_top")
            hole = next(dim for dim in top["native_dims"] if dim[0] == "CADMCP_ThroughHole_0001")
            if defect == "hole_text":
                    hole[7] = " 盲孔"
            else:
                top["native_dims"].remove(hole)
        elif defect == "position_direction":
            top = next(view for view in data["views"] if view["name"] == "CADMCP_top")
            position = next(dim for dim in top["native_dims"] if dim[0] == "CADMCP_HolePosition_top_x_0001")
            position[-1] = "y"
        elif defect == "origin_tip":
            top = next(view for view in data["views"] if view["name"] == "CADMCP_top")
            zero = next(label for label in top["texts"] if label["Name"] == "CADMCP_CoordinateOrigin")
            zero["leader_points"] = [[-39, -25]]
        else:
            for view in data["views"]:
                view["native_dims"].clear()
            data["parameters"] = [param for param in data["parameters"]
                                  if param["Name"] not in {"CADMCP_AssociativeDimensions", "CADMCP_ThroughHoleDimensions"}]

    adapter.app.Documents.edit_drawing = damage_saved_drawing
    with pytest.raises(CadError, match=message):
        service.build(spec)
    assert review.read_bytes() == before and not adapter.app.Documents


def test_catia_wrong_link_blocks_drawing_replacement_and_pdf_export(adapter, plate, tmp_path):
    adapter.app.Documents.prefer_drawing_siblings = False
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-drawing", target="catia")
    master = Path(service.build(plate)["file"])
    spec = drawing_spec(plate)
    review = Path(service.build(spec)["file"])
    before = review.read_bytes()
    foreign = tmp_path / master.name
    shutil.copyfile(master, foreign)

    def use_other_part(data):
        for row in data["views"]:
            row["source"] = str(foreign)

    adapter.app.Documents.edit_drawing = use_other_part
    with pytest.raises(CadError, match="outside its directory"):
        service.build(spec)
    assert review.read_bytes() == before and not adapter.app.Documents
    data = json.loads(before)
    use_other_part(data)
    review.write_text(json.dumps(data), encoding="utf-8")
    pdf = tmp_path / "existing.pdf"
    pdf.write_bytes(b"retained PDF")
    with pytest.raises(CadError, match="outside its directory"):
        adapter.export(review, "pdf", pdf)
    assert pdf.read_bytes() == b"retained PDF" and not adapter.app.Documents
    same_dir = master.with_name("Different.CATPart")
    shutil.copyfile(master, same_dir)
    for row in data["views"]:
        row["source"] = str(same_dir)
    review.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(CadError, match="wrong source filename"):
        adapter.export(review, "pdf", pdf)
    assert pdf.read_bytes() == b"retained PDF" and not adapter.app.Documents


@pytest.mark.usefixtures("signed_commits")
def test_catia_edits_published_part_copy_without_changing_original(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-edit", target="catia")
    path = Path(service.build(plate)["file"])
    archive = Path(service.commit("A")["release"]) / path.name
    original = archive.read_bytes()
    session = service.change_begin("catia-edit", sources=[str(archive)])
    work = Path(session["workspace"]) / "work" / archive.name
    before = service.inspect_existing(work.name)
    controls = {row["name"]: row for row in before["dimensions"]}
    assert controls[PAD_THICKNESS]["value"] == 8
    assert controls["CADMCP_Hole_0001.X"]["kind"] == "signed"
    updates = {PAD_THICKNESS: 16, "CADMCP_Hole_0001.X": -11, "CADMCP_Hole_0001.Y": 0, "CADMCP_Hole_0001.Diameter": 8.5}
    dry_run = service.edit_existing(work.name, dimensions(**updates), dry_run=True)
    assert dry_run["ok"] and not dry_run["applied"] and work.read_bytes() == original
    changed = service.edit_existing(work.name, dimensions(**updates))
    assert changed["applied"] and changed["rules"]["passed"], changed
    assert {row["name"]: row["after"] for row in changed["diff"]["dimensions"]} == updates
    native = service.open_existing(str(work), native_readback=True)
    assert native["bbox_mm"] == [80, 50, 16]
    assert native["holes"] == [{"center_mm": [-11, 0], "diameter_mm": 8.5}, {"center_mm": [17, -8], "diameter_mm": 9}]
    assert native["volume_mm3"] == pytest.approx((80 * 50 - math.pi * (4.25**2 + 4.5**2)) * 16)
    release = Path(service.commit("B")["release"]) / work.name
    assert release.read_bytes() == work.read_bytes() and archive.read_bytes() == original


@pytest.mark.usefixtures("signed_commits")
def test_catia_native_resize_keeps_stock_datum_and_updates_existing_drawing(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-resize", target="catia")
    master = Path(service.build(plate)["file"])
    drawing = Path(service.build(drawing_spec(plate))["file"])
    before = service.open_existing(str(drawing), native_readback=True)
    controls = {row["name"]: row for row in service.inspect_existing(master.name)["dimensions"]}
    assert [controls[name]["value"] for name in PLATE_SPANS.values()] == [80, 50]
    assert not any(controls[name]["driven"] for name in PLATE_SPANS.values())

    # The narrower plate would trim the existing top hole unless its center moves in the same edit.
    edits = {PLATE_SPANS["x"]: 96, PLATE_SPANS["y"]: 32, "CADMCP_Hole_0001.X": 45, "CADMCP_Hole_0001.Y": 0}
    changed = service.edit_existing(master.name, dimensions(**edits))
    assert changed["applied"] and changed["rules"]["passed"], changed
    plate_after = service.open_existing(str(master), native_readback=True)
    assert plate_after["bounds_mm"] == [-40, 56, -25, 7, 0, 8]
    assert plate_after["holes"] == [{"center_mm": [45, 0], "diameter_mm": 7}, {"center_mm": [17, -8], "diameter_mm": 9}]
    assert plate_after["volume_mm3"] == pytest.approx((96 * 32 - math.pi * (3.5**2 + 4.5**2)) * 8)
    after = service.open_existing(str(drawing), native_readback=True)
    assert drawing_values(after) == {"overall_x": 96, "overall_y": 32, "overall_z": 8, "Left": 7, "Right": 9}
    assert drawing_bindings(after) == drawing_bindings(before)
    assert after["coordinate_origin"] == before["coordinate_origin"]
    assert drawing_positions(after) == {"ord:top.x=15": 85, "ord:top.x=57": 57, "ord:top.y=17": 17, "ord:top.y=30": 25}
    released = Path(service.commit("A")["release"])
    assert drawing_values(adapter.read_native(released / drawing.name)) == drawing_values(after)
    assert (released / drawing.with_suffix(".pdf").name).is_file()


def test_catia_native_resize_rejects_hole_breakout_and_keeps_work_files(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-resize", target="catia")
    master = Path(service.build(plate)["file"])
    drawing = Path(service.build(drawing_spec(plate))["file"])
    before = [path.read_bytes() for path in (master, drawing)]
    changed = service.edit_existing(master.name, dimensions(**{PLATE_SPANS["y"]: 32}))
    assert not changed["applied"] and "breaks through" in changed["regen"]["errors"][0]
    assert [path.read_bytes() for path in (master, drawing)] == before


def test_catia_profile_without_fixed_datum_keeps_legacy_thickness_edit(adapter, plate, tmp_path):
    file = adapter.build_part(plate, resolve_part(plate), tmp_path).path
    data = json.loads(file.read_bytes())
    data["constraints"] = [control for control in data["constraints"] if control[1] == 5]
    file.write_text(json.dumps(data), encoding="utf-8")
    report = adapter.inspect(file)
    assert not report["anchored_profile"] and set(report["dimension_targets_mm"]) == {"overall_x", "overall_y", "overall_z"}
    assert not {row["name"] for row in report["dimensions"]} & set(PLATE_SPANS.values())
    result = adapter.apply_edits(file, parse_edits(dimensions(**{PAD_THICKNESS: 11})))
    assert result["regen"]["status"] == "ok", result
    assert result["after"]["bbox_mm"] == [80, 50, 11]


def test_catia_outgrown_view_keeps_last_drawing_and_blocks_pdf(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-resize", target="catia")
    master = Path(service.build(plate)["file"])
    built = service.build(drawing_spec(plate))
    drawing = Path(built["file"])
    before = drawing.read_bytes()
    changed = service.edit_existing(master.name, dimensions(**{PLATE_SPANS["x"]: 350}))
    assert changed["applied"] and not changed["rules"]["passed"]
    assert "no longer fits the drawing sheet" in changed["refreshed"][0]["errors"][0]
    assert drawing.read_bytes() == before
    with pytest.raises(CadError, match="current native model|drawing sheet"):
        service.export(built["name"], "pdf")


@pytest.mark.parametrize("failure", ["edge", "disk", "driven"])
def test_catia_rejected_native_edit_preserves_work_file(adapter, plate, tmp_path, failure):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-edit", target="catia")
    path = Path(service.build(plate)["file"])
    changes = dimensions(**{PAD_THICKNESS: 16, "CADMCP_Hole_0001.X": -15})
    if failure == "edge":
        changes[-1]["value"] = -39
    if failure == "disk":
        adapter.app.Documents.edit_saved = lambda data: data.update(thickness=13)
    if failure == "driven":
        data = json.loads(path.read_text(encoding="utf-8"))
        data["read_only"] = True
        path.write_text(json.dumps(data), encoding="utf-8")
    original = path.read_bytes()
    result = service.edit_existing(path.name, changes)
    assert not result["applied"] and path.read_bytes() == original
    if failure == "driven":
        assert "E003" in {finding["rule"] for finding in result["findings"]}
    else:
        error = "breaks through" if failure == "edge" else "did not preserve"
        assert error in result["regen"]["errors"][0]
    assert not adapter.app.Documents and adapter.app.DisplayFileAlerts


def test_catia_native_dim_edit_refreshes_existing_review_in_place(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-edit", target="catia")
    master = Path(service.build(plate)["file"])
    review = Path(service.build(drawing_spec(plate))["file"])
    with adapter._operation("write a native inspection note"), adapter._cold_document(review, "drawing") as doc:
        front = doc.Sheets.Item(1).Views.Item("CADMCP_front")
        front.Texts.Add("检验备注", 5, 10)
        front.Dimensions.append(Obj(DimStatus=0))
        doc.Save()
    old = service.open_existing(str(review), native_readback=True)
    snapshot = review.read_bytes()
    changed = service.edit_existing(master.name, dimensions(**{PAD_THICKNESS: 16, "CADMCP_Hole_0001.X": -11,
                                                               "CADMCP_Hole_0001.Diameter": 8.5}))
    assert changed["applied"] and changed["rules"]["passed"], changed
    updated, = changed["refreshed"]
    assert updated["file"] == review.name and updated["status"] == "ok" and updated["dangling"] == 0
    current = service.open_existing(str(review), native_readback=True)
    assert front_height(current) - front_height(old) == pytest.approx(8 * old["views"]["front"]["scale"])
    assert current["views"]["front"]["texts"] == ["检验备注"]
    assert current["views"]["front"]["dimensions"] == old["views"]["front"]["dimensions"]
    assert drawing_values(old) == {"overall_x": 80, "overall_y": 50, "overall_z": 8, "Left": 7, "Right": 9}
    assert drawing_values(current) == {"overall_x": 80, "overall_y": 50, "overall_z": 16, "Left": 8.5, "Right": 9}
    assert drawing_positions(current) == {"ord:top.x=15": 29, "ord:top.x=57": 57, "ord:top.y=17": 17, "ord:top.y=30": 30}
    assert drawing_bindings(current) == drawing_bindings(old)
    assert review.read_bytes() != snapshot and current["references"] == old["references"]

    snapshot = review.read_bytes()
    adapter.app.Documents.edit_drawing = lambda data: data["views"][0].update(statuses=[1])
    rejected = adapter.refresh(review, preload=[master])
    assert rejected["status"] == "errors" and "unupdatable" in rejected["errors"][0]
    assert review.read_bytes() == snapshot and not adapter.app.Documents


def test_catia_native_nested_assembly_refresh_and_relocated_release(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-assembly", target="catia")
    built, master = build_nested_product(service, plate)
    path = Path(built["file"])
    assert path.suffix == ".CATProduct" and adapter.capabilities()["build_assembly"] == "partial"
    native = service.open_existing(str(path), native_readback=True)
    check_nested_placements(native)
    assert native["volume_mm3"] == pytest.approx(3 * plate_volume(8))
    edited = service.edit_existing(master.name, dimensions(**{PAD_THICKNESS: 11}))
    assert edited["applied"] and edited["rules"]["passed"], edited
    assert [item["file"] for item in edited["refreshed"]] == ["FixtureSub.CATProduct", path.name]
    updated = service.open_existing(str(path), native_readback=True)
    check_nested_placements(updated)
    assert updated["volume_mm3"] == pytest.approx(2 * plate_volume(11) + plate_volume(8))

    release = Path(service.commit("A")["release"])
    report = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    refs = report["release_references"]
    assert refs[path.name]["internal"] == ["BaseShim.CATPart", "FixtureSub.CATProduct"]
    assert refs["FixtureSub.CATProduct"]["internal"] == [master.name]
    export = service.export_release(str(release / path.name), "step")
    assert Path(export["file"]).read_bytes() == adapter.app.Documents.step
    relocated = tmp_path / "relocated"
    shutil.copytree(release, relocated)
    moved = adapter.read_native(relocated / path.name)
    check_nested_placements(moved)
    assert all(Path(file).parent == relocated for file in moved["package_files"])
    assert not adapter.app.Documents and adapter.app.DisplayFileAlerts


@pytest.mark.parametrize("bad", ["pose", "constraint", "search-order"])
def test_catia_checks_saved_assembly_and_archive_links(adapter, plate, tmp_path, bad):
    policy = Policy.load(None, tmp_path / "workspaces")
    service = CadService(policy, [Target("catia", adapter)])
    service.change_begin("catia-assembly", target="catia")
    built, _ = build_nested_product(service, plate)
    path = Path(built["file"])
    snapshot = path.read_bytes()
    if bad == "search-order":
        adapter.app.Documents.prefer_siblings = False
        with pytest.raises(CadError, match="outside its native package"):
            service.commit("A")
        assert not (policy.release_root / "catia-assembly" / "A").exists()
    else:
        def corrupt(data):
            if bad == "pose":
                frame = list(data["children"][0][2])
                frame[9] += 5
                data["children"][0][2] = frame
            else:
                data["constraints"][0][1] = "wrong target"

        adapter.app.Documents.edit_product = corrupt
        with pytest.raises(CadError, match="wrong reference, pose|misbound"):
            service.build(service._get(built["name"]).spec)
    assert path.read_bytes() == snapshot and not adapter.app.Documents


def test_catia_rejects_duplicate_native_part_numbers_before_inserting(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-duplicate", target="catia")
    first = Path(service.build(plate)["file"])
    service.build(plate.model_copy(update={"name": "AnotherPlate"}))
    spec = AssemblySpec.model_validate({"name": "Duplicate", "part_no": "D1", "title": "重复件号样例",
                                        "components": [{"id": "a", "source": f"part:{plate.name}"},
                                                       {"id": "b", "source": "part:AnotherPlate"}]})
    with pytest.raises(CadError, match="part number.*shared") as error:
        service.build(spec)
    assert error.value.code == SPEC_INVALID
    assert not list(first.parent.glob("*.CATProduct")) and not adapter.app.Documents


def assembly_snapshot(path):
    return {file.name: file.read_bytes() for file in path.parent.iterdir()
            if file.suffix.casefold() in {".catpart", ".catproduct"}}


def test_catia_native_clash_distinguishes_repeated_subassembly_paths(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-clash", target="catia")
    built, master = build_nested_product(service, plate)
    path = Path(built["file"])
    before = assembly_snapshot(path)
    docs = adapter.app.Documents
    docs.clash_result = [(1, 2, 1, 0), (3, 1, 0, -.7), (1, 3, 0, -1.25), (2, 3, 0, 0)]

    result = service.interference(built["name"])
    assert result["method"] == "catia_dmu_clash" and result["precision"] == "tessellated"
    assert result["checked_instances"] == 3 and result["native_conflict_count"] == 4
    assert result["count"] == 1
    assert result["interferences"] == [{"components": ["base", "seat#2/plate"], "penetration_mm": 1.25}]
    assert result["contacts"] == [{"components": ["base", "seat#1/plate"]}]
    assert result["unconfirmed_interferences"] == [{"components": ["seat#1/plate", "seat#2/plate"],
                                                     "reason": "zero_native_penetration"}]
    _, first, second = docs.clash_runs[0]
    assert first[0] != second[0] and first[1] == second[1] == str(master)
    assert first[2][9:] == pytest.approx([98, 43, 9])
    assert second[2][9:] == pytest.approx([98, 163, 9])
    single = service.interference("FixtureSub")
    assert single["checked_instances"] == 1 and single["native_conflict_count"] == 0
    assert len(docs.clash_runs) == 1
    assert not docs and adapter.app.DisplayFileAlerts and assembly_snapshot(path) == before


@pytest.mark.parametrize("defect", ["missing native shape", "foreign occurrence", "unsupported result", "non-finite value"])
def test_catia_clash_cannot_report_clear_after_incomplete_engine_result(adapter, plate, tmp_path, defect):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-clash", target="catia")
    built, _ = build_nested_product(service, plate)
    path = Path(built["file"])
    before = assembly_snapshot(path)
    docs = adapter.app.Documents
    if defect == "missing native shape":
        def remove_shape(children):
            children.Item(2).HasAMasterShapeRepresentation = lambda: False

        docs.edit_analysis = remove_shape
    elif defect == "foreign occurrence":
        docs.clash_result = [(1, "unqualified leaf", 0, .3)]
    elif defect == "unsupported result":
        docs.clash_result = [(1, 2, 2, .3)]
    else:
        docs.clash_result = [(1, 2, 0, float("nan"))]
    with pytest.raises(CadError, match="native shape|unidentified occurrence|unexpected clash result|non-finite") as error:
        service.interference(built["name"])
    assert error.value.code == NATIVE_ERROR and not docs
    assert adapter.app.DisplayFileAlerts and assembly_snapshot(path) == before


def test_catia_assembly_review_parts_list_follows_spec_and_retains_manual_cell_edit(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-bom", target="catia")
    built, master = build_nested_product(service, plate)
    assembly = Path(built["file"])
    review = service.build(product_drawing(built["name"]))
    path = Path(review["file"])
    read = service.open_existing(str(path), native_readback=True)
    assert read["references"] == [str(assembly)]
    assert {Path(file).name for file in read["model_package_files"]} == {
        assembly.name, master.name, "FixtureSub.CATProduct", "BaseShim.CATPart"}
    assert read["bom"]["cells"][0] == ["序号", "代号", "名称", "数量", "材料"]
    rows = table_by_code(read)
    assert {code: row[3] for code, row in rows.items()} == {"FS-1": "2", "BS-1": "1"}
    balloons = {row["part_no"]: row for row in read["balloons"]}
    assert {number: label["instance"] for number, label in balloons.items()} == {"BS-1": "base", "FS-1": "seat#1"}
    assert all(str(label["item"]) == rows[number][0] for number, label in balloons.items())
    findings = service.validate(review["name"])["models"][0]["findings"]
    assert {row["rule"] for row in findings} == {"D005"}
    assert not service.validate()["gates"]["drawings_no_error"]
    assert Path(service.export(review["name"], "pdf")["file"]).read_bytes() == adapter.app.Documents.pdf

    with adapter._operation("edit a native parts list cell"), adapter._cold_document(path, "drawing") as doc:
        table = doc.Sheets.Item(1).Views.Item(2).Tables.Item("CADMCP_BOM")
        assert table.GetCellString(table.NumberOfRows, 1) == "序号"
        table.SetCellString(2, 5, "采购复核")
        doc.Save()
    edited = service.edit_existing(master.name, dimensions(**{PAD_THICKNESS: 11}))
    assert edited["applied"] and edited["rules"]["passed"], edited
    assert [row["file"] for row in edited["refreshed"]] == ["FixtureSub.CATProduct", assembly.name, path.name]
    read = service.open_existing(str(path), native_readback=True)
    assert read["bom"]["cells"][1][4] == "采购复核"
    assert table_by_code(read)["FS-1"][3] == "2"
    updated = {row["part_no"]: row for row in read["balloons"]}
    assert updated.keys() == balloons.keys()
    assert updated["FS-1"]["instance"] == balloons["FS-1"]["instance"]
    assert updated["FS-1"]["text_mm"] == balloons["FS-1"]["text_mm"]
    x, y = balloons["FS-1"]["tip_mm"]
    assert updated["FS-1"]["tip_mm"] == pytest.approx([x + 3, y])
    assert updated["BS-1"]["tip_mm"] == balloons["BS-1"]["tip_mm"]

    service.set_parameters(built["name"], {"SeatCount": 3})
    rebuilt = service.open_existing(str(path), native_readback=True)
    assert table_by_code(rebuilt)["FS-1"][3] == "3"
    assert {row["part_no"]: str(row["item"]) for row in rebuilt["balloons"]} == {
        number: row[0] for number, row in table_by_code(rebuilt).items()}
    assert not adapter.app.Documents


def test_catia_reports_hidden_assembly_item_without_creating_a_wrong_balloon(adapter, plate, tmp_path):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-occlusion", target="catia")
    hidden = plate.model_copy(update={"name": "RearPlate", "part_no": "RP-1"})
    service.build(plate)
    service.build(hidden)
    assembly = AssemblySpec.model_validate({"name": "Screen", "part_no": "SC-1", "title": "遮挡校核", "components": [
        {"id": "visible", "source": f"part:{plate.name}"},
        {"id": "occluded", "source": f"part:{hidden.name}", "place": {"offset": [0, 120, 0]}}]})
    service.build(assembly)
    drawing = service.build(product_drawing(assembly.name))
    report = adapter.read_native(Path(drawing["file"]))
    assert {row["instance"] for row in report["balloons"]} == {"visible"}
    rows = table_by_code(report)
    assert set(rows) == {plate.part_no, hidden.part_no}
    missing, = [row for row in service.validate(drawing["name"])["models"][0]["findings"] if row["rule"] == "D012"]
    assert f"[{rows[hidden.part_no][0]}]" in missing["message"]


@pytest.mark.parametrize("defect", ["swapped_number_link", "wrong_visible_edge", "deleted_balloon", "renumbered_bom_row"])
def test_catia_detects_misbound_or_missing_balloon_and_keeps_working_drawing(adapter, plate, tmp_path, defect):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-balloon-check", target="catia")
    built, _ = build_nested_product(service, plate)
    spec = product_drawing(built["name"])
    path = Path(service.build(spec)["file"])
    original = path.read_bytes()

    def corrupt(data):
        texts = next(row["texts"] for row in data["views"] if row["name"] == "CADMCP_front")
        labels = [row for row in texts if row["Name"].startswith("CADMCP_Balloon_")]
        target, other = labels
        if defect == "swapped_number_link":
            target["parameter_link"] = other["parameter_link"]
        elif defect == "wrong_visible_edge":
            target["leader_points"] = other["leader_points"]
        elif defect == "deleted_balloon":
            texts.remove(target)
        else:
            data["tables"][0]["cells"][0][0] = "99"

    adapter.app.Documents.edit_drawing = corrupt
    with pytest.raises(CadError, match="native numbering parameter|visible edge|lost or duplicated|parts-list row"):
        service.build(spec)
    assert path.read_bytes() == original and not adapter.app.Documents


@pytest.mark.parametrize("blemish", ["wrong quantity", "missing table"])
def test_catia_rejects_bad_parts_list_after_save_without_overwriting_last_drawing(adapter, plate, tmp_path, blemish):
    service = CadService(Policy.load(None, tmp_path / "workspaces"), [Target("catia", adapter)])
    service.change_begin("catia-bom", target="catia")
    built, _ = build_nested_product(service, plate)
    spec = product_drawing(built["name"])
    drawing = service.build(spec)
    path = Path(drawing["file"])
    snapshot = path.read_bytes()
    pdf = Path(service.export(drawing["name"], "pdf")["file"])
    last_pdf = pdf.read_bytes()

    def corrupt(snapshot):
        if blemish == "wrong quantity":
            snapshot["tables"][0]["cells"][1][3] = "99"
        else:
            snapshot["tables"].clear()

    adapter.app.Documents.edit_drawing = corrupt
    with pytest.raises(CadError, match="parts-list quantities|missing or duplicate managed parts list"):
        service.build(spec)
    assert path.read_bytes() == snapshot and not adapter.app.Documents
    adapter.app.Documents.edit_drawing = lambda data: None
    service.build(spec)
    changed = json.loads(path.read_bytes())
    corrupt(changed)
    path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(CadError, match="parts-list quantities|missing or duplicate managed parts list"):
        service.export(drawing["name"], "pdf")
    assert pdf.read_bytes() == last_pdf and not adapter.app.Documents


@pytest.fixture
def licensed_service(tmp_path):
    config = os.environ.get("CADMCP_CATIA_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_CATIA_TEST_CONFIG to run against licensed CATIA V5")
    test_policy = tmp_path / "policy.yaml"
    test_policy.write_text(json.dumps({"release_root": str(tmp_path / "releases")}), encoding="utf-8")
    service = CadService.from_config(config, policy_file=str(test_policy), workspace_root=str(tmp_path / "workspaces"))
    target = next((t for t in service.targets.values() if isinstance(t.adapter, CatiaAdapter)), None)
    assert target is not None, service.list_targets()
    service.change_begin("catia-native", target=target.id)
    return service, target.adapter


def test_licensed_catia_native_pad_edit_and_step_roundtrip(plate, tmp_path, licensed_service):
    service, adapter = licensed_service
    built = service.build(plate)
    assert built["measured"]["bbox_mm"] == pytest.approx([80, 50, 8])
    service.set_parameters(plate.name, {"T": 12, "HoleX": -20})
    archive = Path(service.commit("A", by="CADMCP")["release"]) / Path(built["file"]).name
    snapshot = archive.read_bytes()
    read = service.open_existing(str(archive), native_readback=True)
    assert read["holes"][0]["center_mm"] == pytest.approx([-20, 5])
    assert read["volume_mm3"] == pytest.approx(plate_volume(12), rel=5e-6)

    session = service.change_begin("catia-native", sources=[str(archive)])
    edited = Path(session["workspace"]) / "work" / archive.name
    changed = service.edit_existing(edited.name, dimensions(**{PAD_THICKNESS: 16, "CADMCP_Hole_0001.X": -11,
                                                                "CADMCP_Hole_0001.Diameter": 8.5}))
    assert changed["applied"] and changed["rules"]["passed"], changed
    edited_read = service.open_existing(str(edited), native_readback=True)
    assert edited_read["bbox_mm"] == pytest.approx([80, 50, 16])
    assert edited_read["holes"][0]["center_mm"] == pytest.approx([-11, 5])
    assert edited_read["holes"][0]["diameter_mm"] == pytest.approx(8.5)
    assert edited_read["holes"][1] == read["holes"][1]
    assert edited_read["volume_mm3"] == pytest.approx((80 * 50 - math.pi * (4.25**2 + 4.5**2)) * 16, rel=5e-6)

    result = service.export_release(str(archive), "step")
    with adapter._operation("reimport the acceptance STEP"):
        imported = adapter.app.Documents.Open(result["file"])
        try:
            inertia = imported.Product.GetTechnologicalObject("Inertia")
            inertia.Density = 1.
            assert inertia.Mass * 1e9 == pytest.approx(plate_volume(12), rel=5e-6)
        finally:
            imported.Close()
    assert archive.read_bytes() == snapshot
    b = Path(service.commit("B", by="CADMCP")["release"]) / archive.name
    assert b.read_bytes() == edited.read_bytes() and archive.read_bytes() == snapshot


def test_licensed_catia_generative_drawing_and_print(plate, tmp_path, licensed_service):
    service, adapter = licensed_service
    master = Path(service.build(plate)["file"])
    sheet = service.build(drawing_spec(plate))
    path = Path(sheet["file"])
    with adapter._operation("write a native inspection note"), adapter._cold_document(path, "drawing") as doc:
        doc.Sheets.Item(1).Views.Item("CADMCP_front").Texts.Add("Check flatness", 6, 12)
        doc.Save()
    before = service.open_existing(str(path), native_readback=True)
    assert before["references"] == [str(master)] and before["projection"] == "first_angle"
    assert {"front", "top", "left"} <= before["views"].keys()
    assert drawing_values(before) == pytest.approx({"overall_x": 80, "overall_y": 50, "overall_z": 8, "Left": 7, "Right": 9}, abs=.005)
    assert drawing_positions(before) == pytest.approx({"ord:top.x=15": 15, "ord:top.x=57": 57,
                                                      "ord:top.y=17": 17, "ord:top.y=30": 30}, abs=.005)
    assert service.validate(sheet["name"])["gates"]["drawings_no_error"]
    assert before["coordinate_origin"]["tip_mm"] == pytest.approx([-40, -25], abs=.05)
    plan = service._get(sheet["name"]).resolved.to_dict()
    pdf = Path(service.export(sheet["name"], "pdf")["file"])
    evidence = inspect_drawing_pdf(pdf, tuple(plan["sheet_size"]), tmp_path / "review.png",
                                   expected_views=plan["views"])
    assert len(evidence["printed_views"]) == len(before["views"])

    snapshot = path.read_bytes()
    changed = service.edit_existing(master.name, dimensions(**{PLATE_SPANS["x"]: 96, PLATE_SPANS["y"]: 32,
                                                               PAD_THICKNESS: 16, "CADMCP_Hole_0001.X": 45,
                                                               "CADMCP_Hole_0001.Y": 0, "CADMCP_Hole_0001.Diameter": 8.5}))
    assert changed["applied"] and changed["rules"]["passed"], changed
    assert changed["refreshed"][0]["status"] == "ok"
    part = service.open_existing(str(master), native_readback=True)
    assert part["bounds_mm"] == pytest.approx([-40, 56, -25, 7, 0, 16], abs=.005)
    assert part["holes"][0]["center_mm"] == pytest.approx([45, 0], abs=.005)
    after = service.open_existing(str(path), native_readback=True)
    assert front_height(after) - front_height(before) == pytest.approx(8 * before["views"]["front"]["scale"], abs=0.2)
    assert after["references"] == [str(master)] and path.read_bytes() != snapshot
    assert "Check flatness" in after["views"]["front"]["texts"]
    assert drawing_values(after) == pytest.approx({"overall_x": 96, "overall_y": 32, "overall_z": 16, "Left": 8.5, "Right": 9}, abs=.005)
    assert drawing_positions(after) == pytest.approx({"ord:top.x=15": 85, "ord:top.x=57": 57,
                                                     "ord:top.y=17": 17, "ord:top.y=30": 25}, abs=.005)
    assert drawing_bindings(after) == drawing_bindings(before)
    current_pdf = Path(service.export(sheet["name"], "pdf")["file"])
    revised = inspect_drawing_pdf(current_pdf, tuple(plan["sheet_size"]), tmp_path / "revised.png",
                                  expected_views=plan["views"], reference_preview=tmp_path / "review.png")
    assert any(view["changed"] for view in revised["printed_views"])
    working = path.read_bytes()
    archive = Path(service.commit("A", description="安装板发布", by="CADMCP")["release"])
    archived = adapter.read_native(archive / path.name)
    assert archived["revision"]["number"] == "A" and not archived["review_only"]
    assert archived["references"] == [str(archive / master.name)]
    assert drawing_bindings(archived) == drawing_bindings(after)
    assert path.read_bytes() == working
    published = archive / path.with_suffix(".pdf").name
    evidence = inspect_drawing_pdf(published, tuple(plan["sheet_size"]), tmp_path / "published.png", expected_views=plan["views"])
    assert len(evidence["printed_views"]) == len(archived["views"])


def test_licensed_catia_nested_product_publish_and_step(plate, tmp_path, licensed_service):
    service, adapter = licensed_service
    built, master = build_nested_product(service, plate)
    path = Path(built["file"])
    check_nested_placements(service.open_existing(str(path), native_readback=True))
    changed = service.edit_existing(master.name, dimensions(**{PAD_THICKNESS: 11}))
    assert changed["applied"] and changed["rules"]["passed"], changed
    assert all(item["status"] == "ok" for item in changed["refreshed"])
    archive = Path(service.commit("A")["release"])
    snapshot = {file.name: file.read_bytes() for file in archive.iterdir() if adapter.file_version(file)}
    moved = tmp_path / "relocated"
    shutil.copytree(archive, moved)
    read = adapter.read_native(moved / path.name)
    check_nested_placements(read)
    assert all(Path(file).parent == moved for file in read["package_files"])
    expected_volume = 2 * plate_volume(11) + plate_volume(8)
    assert read["volume_mm3"] == pytest.approx(expected_volume, rel=5e-6)
    result = service.export_release(str(archive / path.name), "step")
    with adapter._operation("reimport assembly STEP"):
        loaded = adapter._loaded_paths()
        imported = adapter.app.Documents.Open(result["file"])
        try:
            inertia = imported.Product.GetTechnologicalObject("Inertia")
            inertia.Density = 1.
            assert inertia.Mass * 1e9 == pytest.approx(expected_volume, rel=5e-6)
        finally:
            imported.Close()
            adapter._close_linked(loaded)
    assert {file.name: file.read_bytes() for file in archive.iterdir() if adapter.file_version(file)} == snapshot


def test_licensed_catia_clash_checks_actual_hole_in_repeated_subassembly(plate, licensed_service):
    service, adapter = licensed_service
    service.build(plate)
    probe = PartSpec.model_validate({"name": "InspectionProbe", "part_no": "PROBE-1", "title": "试探块",
                                     "material": "AL6061-T6", "surface_treatment": "阳极氧化",
                                     "base": {"type": "extrude", "thickness": 4,
                                              "profile": {"shape": "rect", "width": 3, "height": 3}}})
    service.build(probe)
    sub = AssemblySpec.model_validate({"name": "ProbeSeat", "part_no": "SEAT-1", "title": "孔座子装配",
                                       "components": [{"id": "drilled", "source": f"part:{plate.name}"}]})
    service.build(sub)
    spec = AssemblySpec.model_validate({"name": "ProbeCheck", "part_no": "CHECK-1", "title": "检具干涉测试",
                                        "parameters": {"ProbeX": 115},
                                        "components": [
                                            {"id": "seat", "source": f"asm:{sub.name}",
                                             "array": {"count": 2, "step": [140, 0, 0]}},
                                            {"id": "probe", "source": f"part:{probe.name}",
                                             "place": {"offset": ["ProbeX", 5, 6]}},
                                            {"id": "contact", "source": f"part:{probe.name}",
                                             "place": {"offset": [30, 0, 8]}}]})
    path = Path(service.build(spec)["file"])
    conservative = aabb_interference(service._get(spec.name).resolved)
    assert any({row["a"], row["b"]} == {"probe", "seat#2"} for row in conservative)
    before = assembly_snapshot(path)
    clear = service.interference(spec.name)
    assert clear["method"] == "catia_dmu_clash" and clear["checked_instances"] == 4
    assert clear["count"] == 0 and not clear["unconfirmed_interferences"]
    assert clear["contacts"] == [{"components": ["contact", "seat#1/drilled"]}]
    assert assembly_snapshot(path) == before

    service.set_parameters(spec.name, {"ProbeX": 125})
    before = assembly_snapshot(path)
    collision = service.interference(spec.name)
    assert collision["count"] == 1 and collision["contacts"] == clear["contacts"]
    hit, = collision["interferences"]
    assert hit["components"] == ["probe", "seat#2/drilled"] and 0 < hit["penetration_mm"] < 10
    assert assembly_snapshot(path) == before and not adapter._loaded_paths().intersection(path.parent.glob("*.CAT*"))


def test_licensed_catia_assembly_review_pdf_and_native_parts_list(plate, tmp_path, licensed_service):
    service, adapter = licensed_service
    built, master = build_nested_product(service, plate)
    assembly = Path(built["file"])
    drawing = service.build(product_drawing(built["name"]))
    path = Path(drawing["file"])
    initial = service.open_existing(str(path), native_readback=True)
    assert initial["references"] == [str(assembly)]
    assert table_by_code(initial)["FS-1"][3] == "2"
    assert table_by_code(initial)["BS-1"][3] == "1"
    assert {row["instance"] for row in initial["balloons"]} == {"base", "seat#1"}
    with adapter._operation("edit an assembly parts list cell"), adapter._cold_document(path, "drawing") as doc:
        table = doc.Sheets.Item(1).Views.Item(2).Tables.Item("CADMCP_BOM")
        table.SetCellString(2, 5, "Inspection note")
        doc.Save()
    changed = service.edit_existing(master.name, dimensions(**{PAD_THICKNESS: 11}))
    assert changed["applied"] and changed["rules"]["passed"], changed
    current = service.open_existing(str(path), native_readback=True)
    assert current["bom"]["cells"][1][4] == "Inspection note"
    assert table_by_code(current)["FS-1"][3] == "2"
    assert {row["part_no"] for row in current["balloons"]} == {"BS-1", "FS-1"}
    saved = Path(service.export(drawing["name"], "pdf")["file"])
    plan = service._get(drawing["name"]).resolved.to_dict()
    preview = tmp_path / "assembly-review.png"
    evidence = inspect_drawing_pdf(saved, tuple(plan["sheet_size"]), preview, expected_views=plan["views"])
    assert len(evidence["printed_views"]) == len(current["views"])
    from PIL import Image

    with Image.open(preview) as printed:
        pixels = printed.convert("L")
        width, height = plan["sheet_size"]
        x, top = current["bom"]["anchor_mm"]
        w, h = current["bom"]["size_mm"]
        left = round((x + 2) * pixels.width / width)
        right = round((x + w - 2) * pixels.width / width)
        divider = (height - top + h / len(current["bom"]["cells"])) * pixels.height / height
        span = range(round(divider - 1.4 * pixels.height / height), round(divider + 1.4 * pixels.height / height) + 1)
        assert max(sum(value < 200 for value in pixels.crop((left, row, right, row + 1)).tobytes())
                   for row in span) > (right - left) * .6
    service.set_parameters(built["name"], {"SeatCount": 3})
    rebuilt = service.open_existing(str(path), native_readback=True)
    assert table_by_code(rebuilt)["FS-1"][3] == "3"
    assert {row["part_no"]: str(row["item"]) for row in rebuilt["balloons"]} == {
        number: row[0] for number, row in table_by_code(rebuilt).items()}
    assert not service.validate()["gates"]["drawings_no_error"]
