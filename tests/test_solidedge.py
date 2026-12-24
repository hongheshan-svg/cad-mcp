import json
import math
import os
import shutil
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from cadmcp.adapters.solidedge import adapter as se, drawing as draft_drawing
from cadmcp.adapters.solidedge.assembly import (CONFIRMED, CONFIRMED_AND_PROBABLE, GROUND_RELATION, INCOMPLETE,
                                               NO_INTERFERENCE, PROBABLE, SOLVED)
from cadmcp.adapters.solidedge.drawing import BOM_FIELDS, LEFT_PROFILE_SIDE, ORIENTATIONS, SECTION_PART
from cadmcp.adapters.solidedge.shaft import BORE_CONTROL
from cadmcp.detailing import REV_COLUMNS, VIEW_AXES, vc
from cadmcp.errors import CAPABILITY_UNSUPPORTED, NATIVE_ERROR, TARGET_UNAVAILABLE, CadError
from cadmcp.gateway.server import init
from cadmcp.gateway.service import CadService, Target, make_adapter
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.plate_revision import HoleMove
from cadmcp.step_delivery import record_step_artifacts
from scripts.win.accept_commercial import exercise_published_reissue, file_digest, verify_delivered_package, workflow
from release_checks import check_assemblies


class Collection(list):
    Count = property(len)

    def Item(self, key):
        return self[key - 1]


class Properties(dict):
    Count = property(len)

    def Item(self, key):
        if isinstance(key, int):
            key = list(self)[key - 1]
        if key not in self:
            raise KeyError(key)
        result = SimpleNamespaceSetter(self, key)
        result.Name = key
        return result

    def Add(self, key, value):
        self[key] = value


class Profile:
    def __init__(self, plane=None):
        self.plane = plane
        self.lines, self.centers = [], []
        self.Lines2d = Collection()
        self.Lines2d.AddBy2Points = self.add_line
        self.Holes2d = Collection()
        self.Holes2d.Add = self.add_hole
        self.axis = None

    def add_hole(self, x, y):
        center = [x, -y]
        self.centers.append(center)
        hole = SimpleNamespace(GetCenterPoint=lambda: (center[0], -center[1]))

        def set_center(u, v):
            center[:] = [u, -v]

        hole.SetCenterPoint = set_center
        self.Holes2d.append(hole)
        return hole

    def add_line(self, x0, y0, x1, y1):
        line = SimpleNamespace(start=(x0, y0), end=(x1, y1))
        self.lines.append((x0, y0, x1, y1))
        self.Lines2d.append(line)
        return line

    def SetAxisOfRevolution(self, line):
        assert self.Lines2d[-1] is line and line.start[0] == line.end[0] == 0
        self.axis = line
        return line

    def End(self, validation):
        assert validation == se.PROFILE_CLOSED
        lines = self.lines[:-1] if self.axis is not None else self.lines
        return 0 if self.centers or len(lines) >= 4 and all(a[2:] == b[:2] for a, b in zip(lines, lines[1:] + lines[:1])) else 1


class Holes(Collection):
    def __init__(self, model, holes):
        super().__init__(SimpleNamespace(Name=name, HoleData=SimpleNamespace(HoleType=se.REGULAR_HOLE, HoleDiameter=diameter),
                                        Status=se.FEATURE_OK) for name, diameter, _ in holes)
        self.model = model
        self.centers = []
        for feature, (_, _, centers) in zip(self, holes):
            profile = Profile(SimpleNamespace(normal=(0, 0, -1)))
            for x, y in centers:
                profile.add_hole(x, -y)
            self.bind(feature, profile)

    def bind(self, feature, profile):
        feature.Profile = profile
        self.centers.append(profile.centers)
        before = [tuple(center) for center in profile.centers]
        def faces(query):
            assert query == se.QUERY_CYLINDER
            depth = self.model.base.Depth - (0.001 if self.model.app.fault == "shallow" else 0)
            radius = feature.HoleData.HoleDiameter / 2
            return Collection(SimpleNamespace(Geometry=SimpleNamespace(Radius=radius, center=(x, y, 0)),
                                              range=((x - radius, y - radius, 0), (x + radius, y + radius, depth)))
                              for x, y in (before if self.model.app.fault == "stale-hole-position" else profile.centers))
        feature.Faces = faces

    def AddThroughAll(self, sketch, direction, data):
        assert direction == se.SIDE_LEFT
        feature = SimpleNamespace(HoleData=data, Status=se.FEATURE_OK)
        self.append(feature)
        self.bind(feature, sketch)
        return feature


class Model:
    def __init__(self, app, bounds, depth, holes=()):
        self.app, self.bounds = app, bounds
        self.base = SimpleNamespace(Depth=depth, Name=se.BASE_NAME, Status=se.FEATURE_OK)
        self.ExtrudedProtrusions = Collection([self.base])
        self.Holes = Holes(self, holes)

    @property
    def Body(self):
        x0, y0, x1, y1 = self.bounds
        area = (x1 - x0) * (y1 - y0) - sum(len(centers) * math.pi * (f.HoleData.HoleDiameter / 2)**2
                                          for f, centers in zip(self.Holes, self.Holes.centers))
        volume = area * self.base.Depth
        return SimpleNamespace(IsSolid=True, Valid=True, Volume=volume, range=((x0, y0, 0), (x1, y1, self.base.Depth)))

    def Recompute(self):
        if self.app.fault == "recompute":
            raise RuntimeError("solver failed")


class ShaftModel:
    def __init__(self, app, profile, axis, geometry=None):
        self.app = app
        self.base = SimpleNamespace(Name=se.BASE_NAME, Status=se.FEATURE_OK, Profile=profile, Axis=axis)
        self.RevolvedProtrusions = Collection([self.base])
        self.geometry = geometry
        if geometry is None:
            self.Recompute()

    def Recompute(self):
        if self.app.fault == "shaft-stale-solid" and self.geometry is not None:
            return
        lines = [line for line in self.base.Profile.Lines2d if line is not self.base.Profile.axis]
        axial = sorted((min(-line.start[1], -line.end[1]), max(-line.start[1], -line.end[1]), line.start[0])
                       for line in lines if line.start[0] == line.end[0])
        inner = min(axial, key=lambda segment: segment[2])
        shell = [segment for segment in axial if segment is not inner]
        length, radius = max(s[1] for s in shell), max(s[2] for s in shell)
        volume = math.pi * sum((high - low) * (r**2 - inner[2]**2) for low, high, r in shell)
        self.geometry = {"length": length, "radius": radius, "volume": volume,
                         "surfaces": [segment for segment in axial if segment[2] > 0]}

    @property
    def Body(self):
        radius, length = self.geometry["radius"], self.geometry["length"]

        def cylindrical_faces(query):
            assert query == se.QUERY_CYLINDER
            cx = 0.003 if self.app.fault == "shaft-off-axis" else 0
            return Collection(SimpleNamespace(Geometry=SimpleNamespace(Radius=r, center=(cx, 0, low)),
                                              range=((-r, -r, low), (r, r, high)))
                              for low, high, r in self.geometry["surfaces"])

        return SimpleNamespace(IsSolid=True, Valid=True, Volume=self.geometry["volume"], Faces=cylindrical_faces,
                               range=((-radius, -radius, 0), (radius, radius, length)))


class Document:
    def __init__(self, app, path="", data=None):
        self.app, self.FullName = app, path
        self.LastSavedVersion = app.Version
        self.Models = Collection()
        self.RefPlanes = Collection(SimpleNamespace(normal=normal) for normal in ((1, 0, 0), (0, 1, 0), (0, 0, -1)))
        self.Properties = SimpleNamespace(Item=lambda key: self.props if key == "Custom" else None)
        self.ProfileSets = SimpleNamespace(Add=lambda: SimpleNamespace(Profiles=SimpleNamespace(Add=Profile)))
        self.HoleDataCollection = SimpleNamespace(Add=lambda kind, diameter: SimpleNamespace(HoleType=kind, HoleDiameter=diameter))
        self.props = Properties()
        if data:
            self.props.update(data["props"])
            if "shaft" in data:
                profile = Profile(self.RefPlanes.Item(2))
                for line in data["shaft"]["profile"]:
                    profile.add_line(*line)
                axis = profile.SetAxisOfRevolution(profile.Lines2d[-1])
                self.Models.append(ShaftModel(app, profile, axis, data["shaft"]["geometry"]))
            else:
                self.Models.append(Model(app, data["bounds"], data["depth"], data["holes"]))
            self.LastSavedVersion = data["version"]

    def Close(self, save):
        assert save is False
        self.app.Documents.remove(self)

    def Save(self):
        self.SaveAs(self.FullName)

    def SaveAs(self, path):
        target = Path(path)
        if target.suffix == ".stp":
            target.write_bytes(b"invalid data" if self.app.fault == "invalid-step" else b"ISO-10303-21;\n")
            return
        model, = self.Models
        data = {"version": self.app.Version, "props": self.props}
        if isinstance(model, ShaftModel):
            data["shaft"] = {"profile": model.base.Profile.lines, "geometry": model.geometry}
        else:
            data.update(bounds=model.bounds, depth=model.base.Depth,
                        holes=[(f.Name, f.HoleData.HoleDiameter, pts) for f, pts in zip(model.Holes, model.Holes.centers)])
        target.write_text(json.dumps(data), encoding="utf-8")
        self.FullName = path


class Documents(Collection):
    def __init__(self, app):
        super().__init__()
        self.app = app

    def Add(self, prog_id, *templates):
        kind = {"SolidEdge.PartDocument": Document, "SolidEdge.DraftDocument": Draft, "SolidEdge.AssemblyDocument": Assembly}[prog_id]
        doc = kind(self.app)
        self.append(doc)
        return doc

    def Open(self, path):
        kind = {".par": Document, ".dft": Draft, ".asm": Assembly}[Path(path).suffix]
        doc = kind(self.app, path, json.loads(Path(path).read_text(encoding="utf-8")))
        self.append(doc)
        return doc


class Attributes:
    def __init__(self, data):
        self.data = data

    def Add(self, mark):
        assert mark == "CADMCP_Draft"
        return SimpleNamespace(Add=lambda name, kind: SimpleNamespaceSetter(self.data, name))

    def Item(self, mark):
        assert mark == "CADMCP_Draft"
        return SimpleNamespace(Item=lambda x: SimpleNamespaceSetter(self.data, x))


class SimpleNamespaceSetter:
    def __init__(self, data, name):
        self.data, self.name = data, name

    @property
    def Value(self):
        return self.data[self.name]

    @Value.setter
    def Value(self, value):
        self.data[self.name] = value

    def Delete(self):
        del self.data[self.name]


class ProjectedGraphic(SimpleNamespace):
    Reference = property(lambda self: self)


def _saved_property(key, default):
    return property(lambda self: self.data.get(key, default), lambda self, value: self.data.update({key: value}))


class CuttingPlane:
    def __init__(self, parent, data):
        self.parent, self.data = parent, data
        lines = Collection(data.get("lines", []))
        lines.AddBy2Points = self.add_line
        self.Profile = SimpleNamespace(Lines2d=lines, BeginEdit=lambda: None, EndEdit=lambda: None,
                                       Validate=lambda: 0 if lines.Count == 1 else -1)

    def add_line(self, *xy):
        assert len(xy) == 4 and xy[1] == pytest.approx(xy[3]) and xy[0] < xy[2]
        self.data.setdefault("lines", []).append(list(xy))
        self.Profile.Lines2d.append(list(xy))

    def CreateView(self):
        assert self.FoldSegment == 1 and self.Profile.Lines2d.Count == 1
        doc = self.parent.doc
        target = DraftView(doc, {"kind": "front", "section_parent": self.parent.Key,
                                 "scale": self.parent.ScaleFactor, "origin": list(self.parent.data["origin"])})
        doc.ActiveSheet.DrawingViews.append(target)
        self.data["section_view"] = target.Key
        return target

    @property
    def SectionView(self):
        if self.parent.doc.app.fault == "section-link":
            return None
        return next(v for v in self.parent.doc.ActiveSheet.DrawingViews if v.Key == self.data["section_view"])

    def fold(self):
        x0, y0, x1, y1 = self.Profile.Lines2d.Item(1)
        dy = 0.002 if self.parent.doc.app.fault == "section-plane" else 0
        return x0, y0 + dy, x1, y1 + dy, 0.0, (1.0 if self.ViewSide == LEFT_PROFILE_SIDE else -1.0)

    ViewSide = _saved_property("side", LEFT_PROFILE_SIDE)
    FoldSegment = _saved_property("fold", 1)
    DisplayCaption = _saved_property("label_visible", False)
    CaptionDefinitionText = _saved_property("label", "")
    CaptionDisplayedText = property(lambda self: self.CaptionDefinitionText)
    SourceDrawingView = property(lambda self: self.parent)


class ProjectedMember:
    def __init__(self, view, key, parent):
        self.view, self.key = view, key
        self.data = view.data.setdefault("members", {}).setdefault("/".join(key), {})
        self.ModelMembers = Collection()
        self.ImmediateParent = parent if len(key) > 1 else None
        self.ModelNode = SimpleNamespace(key="/".join(key).encode())

    ShowHiddenEdges = _saved_property("hidden", False)
    ShowEdgesHiddenByOtherParts = _saved_property("obscured", False)
    DisplayType = _saved_property("display_type", 0)
    ShowSectionHatch = _saved_property("show_hatch", False)
    HatchAngle = _saved_property("angle", 0.0)
    HatchSpacing = _saved_property("spacing", 0.0)

    @property
    def DVBoundaries2d(self):
        if (not self.view.IsCut or self.DisplayType != SECTION_PART or not self.ShowSectionHatch
                or self.view.doc.app.fault == "section-hatch"):
            return Collection()
        index = self.view.doc.snapshot["paths"].index(list(self.key))
        group = self.view.doc.snapshot["groups"][index]
        low, high = min(p[1] for p in group), max(p[1] for p in group)
        return Collection([object()]) if low < self.view.cut_y() < high else Collection()


class Breakout:
    def __init__(self, view, data):
        self.view, self.data = view, data
        lines = Collection(SimpleNamespace(start=row[:2], end=row[2:]) for row in data.get("lines", []))
        lines.AddBy2Points = self.add_line
        self.Profile = SimpleNamespace(Lines2d=lines, BeginEdit=lambda: None, EndEdit=lambda: None,
                                       Validate=lambda: 0 if lines.Count == 4 else -1)

    def add_line(self, x0, y0, x1, y1):
        self.data.setdefault("lines", []).append([x0, y0, x1, y1])
        self.Profile.Lines2d.append(SimpleNamespace(start=(x0, y0), end=(x1, y1)))

    Depth = _saved_property("depth", 0.0)
    DepthPlaneOffset = _saved_property("offset", 0.0)
    TargetView = property(lambda self: self.view)


class CenterLine:
    def __init__(self, data):
        self.data = data
        self.AttributeSets = Attributes(data)

    start = _saved_property("start", None)
    end = _saved_property("end", None)

    def SetStartPoint(self, *coords):
        self.start = coords

    def SetEndPoint(self, *coords):
        self.end = coords


class DraftView:
    def __init__(self, doc, data):
        self.doc, self.data = doc, data
        self.AttributeSets = Attributes(data)
        self.CuttingPlanes = Collection(CuttingPlane(self, plane) for plane in data.get("cutting_planes", []))
        self.CuttingPlanes.Add = self.add_cutting_plane
        self.BrokenOutSectionProfiles = Collection(Breakout(self, area) for area in data.get("breakouts", []))
        self.BrokenOutSectionProfiles.Add = self.add_breakout

    @property
    def IsUpToDate(self):
        return self.doc.snapshot == self.doc.read_model()

    @property
    def ModelLink(self):
        return self.doc.ModelLinks.Item(1)

    def SetOrigin(self, x, y):
        self.data["origin"] = [x, y]

    def project(self, xyz):
        if "section_parent" in self.data and self.cut_plane().ViewSide == LEFT_PROFILE_SIDE:
            return -xyz[0], xyz[2]
        u, v = (vc(xyz, axis) for axis in VIEW_AXES[self.data["kind"]])
        rotation = self.data.get("rotation", 0.0)
        return u * math.cos(rotation) - v * math.sin(rotation), u * math.sin(rotation) + v * math.cos(rotation)

    def SetRotationAngle(self, value):
        self.data["rotation"] = value

    def sheet(self, uv):
        return tuple(o + v * self.data["scale"] for o, v in zip(self.data["origin"], uv))

    def add_cutting_plane(self):
        data = {}
        self.data.setdefault("cutting_planes", []).append(data)
        plane = CuttingPlane(self, data)
        self.CuttingPlanes.append(plane)
        return plane

    def add_breakout(self, target):
        assert target is self
        data = {}
        self.data.setdefault("breakouts", []).append(data)
        area = Breakout(self, data)
        self.BrokenOutSectionProfiles.append(area)
        return area

    def cut_plane(self):
        parent = next(v for v in self.doc.ActiveSheet.DrawingViews if v.Key == self.data["section_parent"])
        return parent.CuttingPlanes.Item(1)

    def cut_y(self):
        plane = self.cut_plane()
        return (plane.Profile.Lines2d.Item(1)[1] - plane.parent.data["origin"][1]) / plane.parent.ScaleFactor

    def Update(self):
        pass

    def range(self):
        x, y = zip(*(point for edge in self.DVLines2d for point in (edge.start, edge.end)))
        return min(x), min(y), max(x), max(y)

    Key = property(lambda self: self.data["kind"])
    IsCut = property(lambda self: "section_parent" in self.data or bool(self.BrokenOutSectionProfiles))
    IsBrokenOutSectionTarget = property(lambda self: bool(self.BrokenOutSectionProfiles))
    ScaleFactor = _saved_property("scale", 1.0)
    SectionOnly = _saved_property("section_only", False)
    CaptionDefinitionTextPrimary = _saved_property("caption", "")
    DisplayCaptionPrimary = _saved_property("display_caption", False)
    CaptionDisplayedTextPrimary = property(lambda self: self.CaptionDefinitionTextPrimary)

    def _projected_members(self):
        members = {(): SimpleNamespace(ModelMembers=Collection())}
        for path in self.doc.snapshot["paths"]:
            for depth in range(1, len(path) + 1):
                key = tuple(path[:depth])
                if key not in members:
                    parent = members[key[:-1]]
                    member = ProjectedMember(self, key, parent)
                    members[key] = member
                    parent.ModelMembers.append(member)
        return members

    @property
    def ModelMembers(self):
        if "shaft" in self.doc.snapshot:
            hatched = self.IsBrokenOutSectionTarget and self.doc.app.fault != "shaft-section-hatch"
            return Collection([SimpleNamespace(ModelMembers=Collection(), DVBoundaries2d=Collection([1, 2] if hatched else []))])
        return self._projected_members()[()].ModelMembers

    @property
    def DVLines2d(self):
        if "shaft" in self.doc.snapshot:
            return self.shaft_lines()
        if "groups" in self.doc.snapshot:
            groups = self.doc.snapshot["groups"]
            members = self._projected_members()
            owners = [members[tuple(path)] for path in self.doc.snapshot["paths"]]
        else:
            x0, y0, x1, y1 = self.doc.snapshot["bounds"]
            groups = [list(product((x0, x1), (y0, y1), (0, self.doc.snapshot["depth"])))]
            owners = [None]
        lines = Collection()
        for group, owner in zip(groups, owners):
            if self.IsCut and max(p[1] for p in group) < self.cut_y():
                continue
            xx, yy = zip(*(self.sheet(self.project(xyz)) for xyz in group))
            corners = [(min(xx), min(yy)), (max(xx), min(yy)), (max(xx), max(yy)), (min(xx), max(yy))]
            for a, b in zip(corners, corners[1:] + corners[:1]):
                lines.append(ProjectedGraphic(start=a, end=b, view=self.data["kind"], DrawingView=self, index=len(lines), ModelMember=owner))
        return lines

    def shaft_lines(self):
        geometry = self.doc.snapshot["shaft"]["geometry"]
        intervals = geometry["surfaces"]
        if len(intervals) > 1 and (not self.IsBrokenOutSectionTarget or self.doc.app.fault == "shaft-section-wall"):
            smallest = min(r for _, _, r in intervals)
            intervals = [row for row in intervals if tuple(row) != (0, geometry["length"], smallest)]
        lines = Collection()
        for low, high, radius in intervals:
            for side in (radius, -radius):
                a, b = (self.sheet(self.project((0, side, z))) for z in (low, high))
                lines.append(ProjectedGraphic(start=a, end=b, view=self.data["kind"], DrawingView=self, index=len(lines)))
        return lines

    @property
    def DVCircles2d(self):
        if self.data["kind"] not in {"top", "bottom"}:
            return Collection()
        return Collection(ProjectedGraphic(center=self.sheet(self.project((*xy, 0))), hole=name, view=self.data["kind"], index=index)
                          for name, _, centers in self.doc.snapshot["holes"] for index, xy in enumerate(centers))

    DVArcs2d = property(lambda self: Collection())


class DraftDimension:
    def __init__(self, doc, data):
        self.doc, self.data = doc, data
        self.AttributeSets = Attributes(data)

    @property
    def Value(self):
        if self.data["type"] == "hole":
            return next(d for name, d, _ in self.doc.snapshot["holes"] if name == self.data["hole"])
        if self.data["type"] == "length":
            values = [self.doc.snapshot["bounds"][2] - self.doc.snapshot["bounds"][0],
                      self.doc.snapshot["bounds"][3] - self.doc.snapshot["bounds"][1], self.doc.snapshot["depth"]]
            return values["xyz".index(self.data["axis"][-1])]
        if self.data["type"] == "distance":
            axis = int(self.MeasurementAxisDirection)
            view = next(v for v in self.doc.ActiveSheet.DrawingViews if v.data["kind"] == self.data["view"])
            lines = view.DVLines2d
            a, b = (getattr(lines[index], endpoint)[axis] for index, endpoint in self.data["picks"])
            return abs(b - a) / view.data["scale"]
        if self.data["type"] == "ord" and "hole" in self.data and self.doc.app.fault != "stale-ordinate":
            axis = int(self.MeasurementAxisDirection)
            view = next(v for v in self.doc.ActiveSheet.DrawingViews if v.Key == self.data["view"])
            target = next(c for c in view.DVCircles2d if (c.hole, c.index) == (self.data["hole"], self.data["index"]))
            return (target.center[axis] - self.data["origin"][axis]) / view.ScaleFactor
        return self.data["delta"][int(self.MeasurementAxisDirection)]

    @property
    def StatusOfDimension(self):
        return 1 if self.doc.app.fault == "detached-drawing" else 4

    MeasurementAxisDirection = property(lambda self: self.data.get("vertical", False),
                                        lambda self, value: self.data.update(vertical=value))
    DisplayType = _saved_property("display", 1)
    PrefixString = property(lambda self: self.data.get("prefix", ""), lambda self, value: self.data.update(prefix=value))
    SuffixString = property(lambda self: self.data.get("suffix", ""), lambda self, value: self.data.update(suffix=value))
    OverrideString = ""

    def SetTextOffsets(self, x, y):
        self.data["offsets"] = [x, y]

    def Delete(self):
        self.doc.ActiveSheet.Dimensions.remove(self)


class DraftDimensions(Collection):
    def __init__(self, doc, data):
        super().__init__(DraftDimension(doc, dim) for dim in data)
        self.doc = doc

    def create(self, **data):
        native = DraftDimension(self.doc, data)
        self.append(native)
        return native

    def AddLength(self, line):
        axis = int(abs(line.start[1] - line.end[1]) > abs(line.start[0] - line.end[0]))
        if "groups" in self.doc.snapshot:
            return self.create(type="distance", view=line.view, picks=[(line.index, "start"), (line.index, "end")],
                               vertical=bool(axis), related=1)
        return self.create(type="length", axis=VIEW_AXES[line.view][axis])

    def AddDistanceBetweenObjects(self, first, x, y, z, key1, second, xx, yy, zz, key2):
        assert key1 == key2 and first.view == second.view

        def pick(edge, point):
            if not key1:
                assert edge.start[1] == pytest.approx(point[1]) and edge.end[1] == pytest.approx(point[1])
                assert min(edge.start[0], edge.end[0]) - 1e-8 <= point[0] <= max(edge.start[0], edge.end[0]) + 1e-8
                return edge.index, "start"
            endpoint = "start" if edge.start == pytest.approx(point) else "end"
            assert getattr(edge, endpoint) == pytest.approx(point)
            return edge.index, endpoint

        return self.create(type="distance", view=first.view, picks=[pick(first, (x, y)), pick(second, (xx, yy))], related=2)

    def AddRadialDiameter(self, circle):
        return self.create(type="hole", hole=circle.hole)

    def AddCoordinateOrigin(self, obj, x, y, z, key):
        assert key
        return self.create(type="ord", delta=[0, 0])

    def AddCoordinate(self, origin, x, y, z, key1, target, xx, yy, zz, key2):
        assert key1 and key2 and target.center == pytest.approx((xx, yy))
        scale = next(v.ScaleFactor for v in self.doc.ActiveSheet.DrawingViews if v.Key == origin.view)
        return self.create(type="ord", origin=[x, y], view=origin.view, hole=target.hole, index=target.index,
                           delta=[(xx - x) / scale, (yy - y) / scale])


class ModelNode:
    def __init__(self, items, file_name):
        self.items, self.FileName = items, file_name

    ItemNumber = property(lambda self: self.items[self.FileName],
                          lambda self, value: self.items.update({self.FileName: value}))


class PartsList:
    def __init__(self, doc, data):
        self.doc = doc
        self.__dict__.update(data)
        self.Columns = Collection(SimpleNamespace(**col) for col in data.get("Columns", [{}] * 4))
        self.Columns.Add = self.add_column
        self.members = data.get("members", {})
        self.items = data.get("items", {})

    @property
    def ModelLink(self):
        return self.doc.ModelLinks.Item(1)

    @property
    def IsUpToDate(self):
        return self.members == self.doc.read_model()["members"] and self.doc.app.fault != "stale-parts-list"

    @property
    def Rows(self):
        return Collection(SimpleNamespace(Index=index, ModelNode=ModelNode(self.items, name))
                          for index, name in enumerate(self.members, 1))

    def add_column(self, index, after):
        column = SimpleNamespace()
        self.Columns.insert(index - 1 + int(after), column)
        return column

    def Update(self):
        self.members = self.doc.read_model()["members"]
        for index, name in enumerate(self.members, 1):
            self.items.setdefault(name, index)

    def Cell(self, row, column):
        assert self.Columns.Item(column).PropertyText == "%{" + BOM_FIELDS[column - 1] + "}"
        name, data = list(self.members.items())[row - 1]
        qty = data[2] + int(self.doc.app.fault == "wrong-parts-quantity")
        return SimpleNamespace(value=str([self.items[name], data[0], data[1], qty, data[3]][column - 1]))

    def SetOrigin(self, x, y):
        self.origin = [x, y]

    def saved(self):
        data = {key: value for key, value in vars(self).items() if key not in {"doc", "Columns"}}
        return {**data, "Columns": list(map(vars, self.Columns))}


class Balloon:
    def __init__(self, doc, data):
        self.doc, self.data = doc, data
        self.AttributeSets = Attributes(data)
        self.Leader = data.get("leader", False)
        self.DisplayByItemNumber = data.get("display_number", False)
        self.LinkToPartsList = data.get("linked", False)

    def SetTerminator(self, edge, x, y, z, keypoint):
        assert z == 0 and keypoint and edge.ModelMember is not None
        vx, vy = end = tuple(e - s for s, e in zip(edge.start, edge.end))
        fraction = ((x - edge.start[0]) * vx + (y - edge.start[1]) * vy) / (vx * vx + vy * vy)
        assert 0.01 < fraction < 0.99 and tuple(s + fraction * v for s, v in zip(edge.start, end)) == pytest.approx((x, y))
        self.data.update(view=edge.view, edge=edge.index, fraction=fraction)

    def GetTarget(self):
        if self.doc.app.fault == "detached-balloon" or "edge" not in self.data:
            return None, (0, 0, 0)
        sheet = self.doc.ActiveSheet
        view = next(v for v in sheet.DrawingViews if v.data["kind"] == self.data["view"])
        edge = view.DVLines2d[self.data["edge"]]
        xy = tuple(s + self.data["fraction"] * (e - s) for s, e in zip(edge.start, edge.end))
        return edge, (*xy, 0)

    def SetItemNumber(self, item):
        self.data["item"] = item

    def GetItemNumber(self):
        if not self.LinkToPartsList:
            return self.data.get("item", 0)
        table = self.doc.PartsLists.Item(1)
        assert table.Active
        target, _ = self.GetTarget()
        key = target.ModelMember.ModelNode.key.decode().split("/")[0]
        occurrence = next(o for o in table.ModelLink.ModelDocument.Occurrences if o.Name == key)
        return table.items[Path(occurrence.OccurrenceDocument.FullName).name]

    @property
    def BalloonDisplayedText(self):
        return "99" if self.doc.app.fault == "overridden-balloon" else str(self.GetItemNumber())

    BalloonDisplayedTextLower = BalloonDisplayedTextPrefix = BalloonDisplayedTextSuffix = ""

    def saved(self):
        return {**self.data, "leader": self.Leader, "display_number": self.DisplayByItemNumber, "linked": self.LinkToPartsList}


class TextBox:
    Text = _saved_property("text", "")
    Layer = _saved_property("layer", "Default")

    def __init__(self, boxes, data):
        self.boxes, self.data = boxes, data
        self.AttributeSets = Attributes(data)

    def Delete(self):
        self.boxes.remove(self)


class TableEntries(Collection):
    def __init__(self, entries):
        super().__init__()
        for data in entries:
            self.add(data)

    def add(self, data, position=None):
        entry = SimpleNamespace(**data)
        entry.Delete = lambda: self.remove(entry)
        self.insert(len(self) if position is None else position, entry)
        return entry

    def Add(self, index, after):
        return self.add({}, index - 1 + int(after))

    def Item(self, key):
        entry = super().Item(key)
        entry.Index = key
        return entry

    def saved(self):
        return [{key: value for key, value in vars(entry).items() if key not in {"Delete", "Index"}} for entry in self]


class GenericTable:
    def __init__(self, doc, data):
        self.Columns = TableEntries(data.get("columns", [{"Show": True, "HeaderRowValue": "", "Width": 0.02}]))
        self.Rows = TableEntries(data.get("rows", [{"HideRow": False}]))
        self.Titles = TableEntries(data.get("titles", []))
        self.Cells = {tuple(map(int, key.split(","))): SimpleNamespace(**value) for key, value in data.get("cells", {}).items()}
        self.Pages = Collection([SimpleNamespace(Sheet=doc.ActiveSheet.Name, Layer="Default", **data.get("dimensions", {}))])
        self.Pages[0].__dict__.update(data.get("page", {"data": {"origin": [0, 0]}}))
        self.__dict__.update(data.get("settings", {}))

    def Cell(self, row, column):
        assert 1 <= row <= self.Rows.Count and 1 <= column <= self.Columns.Count
        return self.Cells.setdefault((row, column), SimpleNamespace(value="", AllowCellOverrides=False))

    def Update(self):
        page = self.Pages[0]
        page.Width = sum(item.Width for item in self.Columns if item.Show)
        page.Height = getattr(self, "HeaderFixedRowHeight", 0.007) + len(self.Rows) * getattr(self, "DataFixedRowHeight", 0.007)

    def SetOrigin(self, x, y):
        self.Pages[0].data["origin"] = [x, y]

    def saved(self):
        page = self.Pages[0]
        settings = {key: value for key, value in vars(self).items() if key not in {"Rows", "Columns", "Titles", "Cells", "Pages"}}
        return {"columns": self.Columns.saved(), "rows": self.Rows.saved(), "titles": self.Titles.saved(),
                "cells": {f"{row},{col}": vars(cell) for (row, col), cell in self.Cells.items()},
                "settings": settings, "page": vars(page)}


class Draft(Document):
    def __init__(self, app, path="", data=None):
        super().__init__(app, path)
        data = data or {}
        self.props.update(data.get("props", {}))
        self.source, self.snapshot = data.get("source"), data.get("snapshot")
        boxes = Collection()
        self.ActiveSheet = SimpleNamespace(Name="Sheet1", SheetSetup=SimpleNamespace(**data.get("sheet", {})),
                                           DrawingViews=Collection(DraftView(self, v) for v in data.get("views", [])),
                                           Dimensions=DraftDimensions(self, data.get("dimensions", [])),
                                           Balloons=Collection(Balloon(self, b) for b in data.get("balloons", [])),
                                           CenterLines=Collection(CenterLine(line) for line in data.get("centerlines", [])),
                                           TextBoxes=boxes, Layers=Collection(data.get("layers", [])))
        boxes.extend(TextBox(boxes, note) for note in data.get("notes", []))
        self.ActiveSheet.Layers.Add = self.ActiveSheet.Layers.append
        self.ActiveSheet.DrawingViews.AddPartView = self.add_view
        self.ActiveSheet.DrawingViews.AddAssemblyView = self.add_assembly_view
        self.ActiveSheet.Balloons.Add = self.add_balloon
        self.ActiveSheet.CenterLines.Add = self.add_centerline
        self.ActiveSheet.TextBoxes.Add = self.add_note
        self.PartsLists = Collection(PartsList(self, table) for table in data.get("parts_lists", []))
        self.PartsLists.Add = self.add_parts_list
        self.Tables = Collection(GenericTable(self, table) for table in data.get("tables", []))
        self.Tables.Add = self.add_table
        self.ModelLinks = Collection()
        self.ModelLinks.Add = self.add_model
        if self.source is not None:
            self.ModelLinks.append(self.link())

    def read_model(self):
        if self.resolved_model().suffix == ".asm":
            model = self.ModelLinks.Item(1).ModelDocument
            members = {}
            for occur in model.Occurrences:
                native = occur.OccurrenceDocument
                name = Path(native.FullName).name
                if name not in members:
                    members[name] = [native.props["PartNo"], native.props["Title"], 0, native.props.get("Material", "")]
                members[name][2] += 1
            return {"groups": model.point_groups(), "paths": model.occurrence_paths(), "members": members}
        return json.loads(self.resolved_model().read_text(encoding="utf-8"))

    def resolved_model(self):
        source = Path(self.source)
        if source.is_file() or self.app.fault == "nonportable-link":
            return source
        return Path(self.FullName).with_name(source.name)

    def link(self):
        source = str(self.resolved_model())
        existing = next((x for x in self.app.Documents if x.FullName == source), None)
        model = existing if existing is not None else self.app.Documents.Open(source)
        link = SimpleNamespace(FileName=self.source, ModelDocument=model, ForceUpdateViews=self.force_update)

        def change(path):
            self.source = path
            updated = self.link()
            link.FileName, link.ModelDocument = updated.FileName, updated.ModelDocument

        link.ChangeSource = change
        return link

    def force_update(self):
        self.snapshot = self.read_model()

    def add_model(self, source):
        self.source = source
        link = self.link()
        self.ModelLinks.append(link)
        self.force_update()
        return link

    def add_view(self, link, orientation, scale, x, y, mode):
        kind = next(name for name, value in ORIENTATIONS.items() if value == orientation)
        view = DraftView(self, {"kind": kind, "scale": scale, "origin": [x, y]})
        self.ActiveSheet.DrawingViews.append(view)
        return view

    def add_assembly_view(self, link, orientation, scale, x, y, mode):
        assert isinstance(link.ModelDocument, Assembly) and mode == 0
        return self.add_view(link, orientation, scale, x, y, mode)

    def add_parts_list(self, view, settings, balloons, create):
        assert view in self.ActiveSheet.DrawingViews and (settings, balloons, create) == ("", 0, 1)
        table = PartsList(self, {})
        self.PartsLists.append(table)
        return table

    def add_balloon(self, x, y, z):
        assert z == 0
        balloon = Balloon(self, {"pos": [x, y]})
        self.ActiveSheet.Balloons.append(balloon)
        return balloon

    def add_centerline(self, x0, y0, z0, x1, y1, z1):
        line = CenterLine({"start": [x0, y0, z0], "end": [x1, y1, z1]})
        self.ActiveSheet.CenterLines.append(line)
        return line

    def add_note(self, x, y, z):
        boxes = self.ActiveSheet.TextBoxes
        box = TextBox(boxes, {"origin": [x, y, z]})
        boxes.append(box)
        return box

    def add_table(self):
        table = GenericTable(self, {})
        self.Tables.append(table)
        return table

    def SaveAs(self, path):
        target = Path(path)
        if target.suffix == ".pdf":
            target.write_bytes(b"%PDF-1.7\n" + json.dumps([table.saved() for table in self.Tables]).encode())
            return
        sheet = self.ActiveSheet
        target.write_text(json.dumps({"source": self.source, "snapshot": self.snapshot, "props": self.props,
                                      "sheet": vars(sheet.SheetSetup),
                                      "views": [v.data for v in sheet.DrawingViews], "dimensions": [d.data for d in sheet.Dimensions],
                                      "parts_lists": [table.saved() for table in self.PartsLists],
                                      "tables": [table.saved() for table in self.Tables], "layers": list(sheet.Layers),
                                      "balloons": [balloon.saved() for balloon in sheet.Balloons],
                                      "centerlines": [line.data for line in sheet.CenterLines],
                                      "notes": [box.data for box in sheet.TextBoxes]}), encoding="utf-8")
        self.FullName = path


class Occurrence:
    IncludeInInterference = True
    IsNongraphic = False

    def __init__(self, owner, source, matrix, name="", grounded=True):
        self.owner, self.OccurrenceFileName, self.matrix, self.Name = owner, source, tuple(matrix), name
        self.Relations3d = Collection()
        if grounded:
            self.Relations3d.append(SimpleNamespace(Type=GROUND_RELATION, Status=SOLVED, Suppress=False))

    @property
    def OccurrenceDocument(self):
        source = Path(self.OccurrenceFileName)
        if not source.is_file() and self.owner.app.fault != "nonportable-assembly":
            source = Path(self.owner.FullName).with_name(source.name)
        path = str(source)
        loaded = next((doc for doc in self.owner.app.Documents if doc.FullName == path), None)
        return loaded if loaded is not None else self.owner.app.Documents.Open(path)

    def Replace(self, source, replace_all):
        assert replace_all is False
        self.OccurrenceFileName = source

    def point_groups(self):
        child = self.OccurrenceDocument
        if isinstance(child, Assembly):
            groups = child.point_groups()
        else:
            low, high = child.Models.Item(1).Body.range
            groups = [product(*zip(low, high))]
        return [[[sum(self.matrix[4 * col + row] * xyz[col] for col in range(3)) + self.matrix[12 + row]
                  for row in range(3)] for xyz in points] for points in groups]


class Assembly(Document):
    def __init__(self, app, path="", data=None):
        super().__init__(app, path)
        data = data or {}
        self.props.update(data.get("props", {}))
        self.Occurrences = Collection(Occurrence(self, *values) for values in data.get("occurrences", []))
        self.Occurrences.owner = self
        self.Relations3d = SimpleNamespace(AddGround=lambda o: o.Relations3d.append(
            SimpleNamespace(Type=GROUND_RELATION, Status=SOLVED, Suppress=False)))

    def UpdateAll(self):
        for occurrence in self.Occurrences:
            occurrence.OccurrenceDocument

    def point_groups(self):
        return [group for occurrence in self.Occurrences for group in occurrence.point_groups()]

    def occurrence_paths(self):
        result = []
        for occurrence in self.Occurrences:
            child = occurrence.OccurrenceDocument
            paths = child.occurrence_paths() if isinstance(child, Assembly) else [[]]
            result.extend([occurrence.Name, *path] for path in paths)
        return result

    def range(self):
        cols = list(zip(*(point for group in self.point_groups() for point in group)))
        return (*map(min, cols), *map(max, cols))

    def SaveAs(self, path):
        if Path(path).suffix == ".stp":
            super().SaveAs(path)
            return
        rows = [(o.OccurrenceFileName, o.matrix, o.Name, bool(o.Relations3d)) for o in self.Occurrences]
        Path(path).write_text(json.dumps({"props": self.props, "occurrences": rows}), encoding="utf-8")
        self.FullName = path


class Automation:
    def __init__(self):
        self.app = SimpleNamespace(Version="224.0.1.24", DisplayAlerts=True, fault="",
                                   interference=lambda doc: (NO_INTERFERENCE, 0, (), (), ()))
        self.app.Documents = Documents(self.app)

    def extrude(self, models, profile, direction, depth):
        assert direction == se.SIDE_LEFT and depth < 1
        xx, yy = zip(*[(edge[0], -edge[1]) for edge in profile.lines])
        model = Model(self.app, [min(xx), min(yy), max(xx), max(yy)], depth)
        models.append(model)
        return model

    def revolve(self, models, profile, axis):
        assert not models and profile.axis is axis and profile.plane.normal == (0, 1, 0)
        model = ShaftModel(self.app, profile, axis)
        models.append(model)
        return model

    def values(self, obj, method, *args, sizes):
        if method == "Convert3DCoordinate":
            x, y, z = args
            assert sizes == (0, 0)
            if obj.plane.normal[1]:
                assert y == 0
                return x, -z
            assert z == 0
            return x, -y
        if method == "Convert2DCoordinate":
            assert sizes == (0, 0, 0)
            return (args[0], 0, -args[1]) if obj.plane.normal[1] else (args[0], -args[1], 0)
        if method == "GetCenterPoint" and hasattr(obj, "GetCenterPoint"):
            return obj.GetCenterPoint()
        if method == "GetMatrix":
            values = list(obj.matrix)
            if self.app.fault == "changed-pose" and obj.Name == "rack":
                values[12] += 0.005
            return values,
        return {"GetNormal": lambda: (obj.normal,), "GetRootPoint": lambda: ((0, 0, 0),),
                "GetAxisVector": lambda: ((0, 0, -1),), "GetBasePoint": lambda: (obj.center,),
                "GetRange": lambda: obj.range, "GetOrigin": lambda: obj.data["origin"],
                "ModelToView": lambda: obj.project(args), "ViewToSheet": lambda: obj.sheet(args),
                "GetStartPoint": lambda: obj.start, "GetEndPoint": lambda: obj.end, "GetCenterPoint": lambda: obj.center,
                "Range": lambda: obj.range(), "GetFoldLineWithViewDirection": lambda: obj.fold()}[method]()

    def add_occurrence(self, occurrences, source, matrix):
        assert len(matrix) == 16 and matrix[15] == 1
        item = Occurrence(occurrences.owner, source, matrix, grounded=len(occurrences) == 0)
        item.OccurrenceDocument
        occurrences.append(item)
        return item

    @staticmethod
    def related_count(dimension):
        return 1 if dimension.doc.app.fault == "partially-detached-drawing" else dimension.data.get("related", 1)

    @staticmethod
    def reference_key(obj, method):
        if method == "GetReferenceKey":
            return obj.Name.encode()
        assert method == "GetAssemblyReferenceKey"
        return obj.key

    @staticmethod
    def balloon_terminator(balloon):
        return balloon.GetTarget()

    @staticmethod
    def balloon_item(balloon):
        return balloon.GetItemNumber()

    def check_interference(self, doc, occurrences):
        assert list(doc.Occurrences) == occurrences and self.app.interference is not None
        return self.app.interference(doc)

    @staticmethod
    def interference_path(result):
        return result


@pytest.fixture
def edge(svc, monkeypatch):
    with monkeypatch.context() as env:
        env.setattr(se.sys, "platform", "win32")
        env.setattr(se, "_Com", Automation)
        assert make_adapter({"cad": "solidedge", "adapter": "solidedge", "version": "224"}).version == "224"
        with pytest.raises(CadError, match="found 224") as error:
            se.SolidEdgeAdapter("225")
        assert error.value.code == TARGET_UNAVAILABLE
        adapter = se.SolidEdgeAdapter("224")
    svc.targets["solidedge"] = Target("solidedge", adapter)
    return adapter


def plate_fixture():
    return {"name": "testplate", "part_no": "SE-01", "title": "验收板", "material": "AL6061-T6",
            "surface_treatment": "阳极氧化", "parameters": {"Thickness": 8},
            "base": {"type": "extrude", "thickness": "Thickness", "profile": {"shape": "rect", "width": 80, "height": 50,
                                                                             "center": [4, -3]}},
            "features": [{"feature": "hole", "name": "Mount", "face": "bottom", "type": "simple", "size": 7,
                          "pattern": {"kind": "grid", "origin": [-25, 5], "nx": 2, "ny": 1, "dx": 50, "dy": 1}}]}


def verify_plate(svc, target):
    spec = PartSpec.model_validate(plate_fixture())
    svc.change_begin("solidedge", target=target)
    built = svc.build(spec)
    assert built["rules"]["passed"]
    path = Path(built["file"])
    assert path.suffix == ".par"

    def measured(thickness, diameter, centers=((-25, 5), (25, 5))):
        result = svc.open_existing(str(path), native_readback=True)
        assert result["source"] == "cad" and result["readonly"] and result["kind"] == "part"
        assert result["bbox_bounds_mm"] == pytest.approx([-36, 44, -28, 22, 0, thickness], abs=0.002)
        assert result["feature_names"] == ["Base", "CADMCP_Dia_Mount"]
        assert result["volume_mm3"] == pytest.approx((80 * 50 - 2 * math.pi * (diameter / 2)**2) * thickness)
        assert len(result["holes"]) == 2
        for row, center in zip(result["holes"], centers, strict=True):
            assert row["center_mm"] == pytest.approx(center) and row["diameter_mm"] == pytest.approx(diameter)
            assert row["depth_bounds_mm"] == pytest.approx([0, thickness])

    measured(8, 7)
    assert svc.set_parameters(spec.name, {"Thickness": 12})["ok"]
    measured(12, 7)
    edited = svc.edit_existing(path.name, [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16},
                                          {"op": "set_variable", "name": "CADMCP_Dia_Mount", "value": 8},
                                          {"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": 0},
                                          {"op": "set_variable", "name": "CADMCP_HoleY_Mount_1", "value": -6}])
    assert edited["applied"], edited
    measured(16, 8, ((0, -6), (25, 5)))
    exported = Path(svc.export(spec.name, "step")["file"])
    assert exported.read_bytes().startswith(b"ISO-10303-21;")
    return path, exported


def test_solidedge_plate_lifecycle(svc, edge):
    verify_plate(svc, "solidedge")
    assert not edge.app.Documents and edge.app.DisplayAlerts
    assert edge.capabilities()["build_drawing"] == "partial"


def verify_registered_plate_reissue(svc, target, mark_ordinate=None):
    from scripts.win.accept_commercial import drawing_dimension, fixture

    edge = svc.targets[target].adapter
    spec = PartSpec.model_validate(fixture("edgereissue")[0])
    svc.change_begin("edgereissue", target=target)
    svc.build(spec)
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    with edge._document(drawing) as doc:
        doc.ActiveSheet.TextBoxes.Add(0.080, 0.057, 0).Text = _INSPECTION_NOTE
        if mark_ordinate is not None:
            mark_ordinate(doc)
        doc.Save()
    archive = Path(svc.commit("A", by="QA")["release"])
    original = {item: file_digest(item) for item in archive.iterdir() if item.is_file()}
    resumed = svc.change_begin("edgereissue", base_revision="A")
    assert resumed["ok"] and resumed["spec_sha256_verified"]
    plate = Path(svc.get_model(spec.name)["file"])
    drawing = Path(svc.get_model(drawing.stem)["file"])
    before = edge.read_native(drawing)
    result = svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, y=5)])
    assert result["applied"] and result["rebuilt_dependents"] == [drawing.stem]
    assert [h["center_mm"] for h in edge.read_native(plate)["holes"]] == [pytest.approx([-25, 0]), pytest.approx([25, 5])]
    after = edge.read_native(drawing)
    assert drawing_dimension(after, 25, "ordinate")["value_mm"] == pytest.approx(25)
    assert drawing_dimension(after, 30, "ordinate")["value_mm"] == pytest.approx(30)
    for key in ("note_details", "views", "revision_table", "revision_table_editable", "revision_rows"):
        assert before[key] == after[key]
    assert after["revision"] == "A" and _INSPECTION_NOTE in after["notes"]
    release_b = Path(svc.commit("B", by="QA")["release"])
    reissued = release_b / drawing.name
    assert _INSPECTION_NOTE in edge.read_native(reissued)["notes"]
    output = Path(svc.export_release(str(reissued), "pdf")["file"])
    assert output.read_bytes().startswith(b"%PDF-")
    assert all(file_digest(item) == checksum for item, checksum in original.items())
    return spec, reissued


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_registered_hole_move_reissues_split_ordinates(svc, edge):
    def mark_ordinate(doc):
        saved = next(item for item in doc.ActiveSheet.Dimensions if draft_drawing._tag_value(item) == "ord:top.y=25")
        saved.data["inspection_marker"] = True

    spec, issued = verify_registered_plate_reissue(svc, "solidedge", mark_ordinate)
    state = json.loads(issued.read_text(encoding="utf-8"))
    # 25 从右孔（第 2 个）引出；右孔移到 30，原尺寸跟着孔走，留下的左孔另补一条 25
    assert next(item for item in state["dimensions"] if item["name"] == "ord:top.y=30")["inspection_marker"]
    svc.change_begin("edgereissue", base_revision="B")
    drawing = Path(svc.get_model(issued.stem)["file"])
    assert svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, y=0)])["applied"]
    dimensions = {item["name"] for item in edge.read_native(drawing)["dimensions"]}
    assert "ord:top.y=25" in dimensions and "ord:top.y=30" not in dimensions


def test_solidedge_raw_refresh_rejects_a_split_shared_ordinate(svc, edge):
    from cadmcp.edit import parse_edits
    from scripts.win.accept_commercial import fixture

    svc.change_begin("edge-shared", target="solidedge")
    spec = PartSpec.model_validate(fixture("edgeshared")[0])
    plate = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    checksum = file_digest(drawing)
    outcome = edge.apply_edits(plate, parse_edits([{"op": "set_variable", "name": "CADMCP_HoleY_Mount_2", "value": 5}]))
    assert outcome["regen"]["status"] == "ok"
    refreshed = edge.refresh(drawing)
    assert refreshed["status"] == "errors" and "no longer locates every original hole" in refreshed["errors"][0]
    assert file_digest(drawing) == checksum


def test_solidedge_rolls_back_plate_revision_when_cold_drawing_loses_manual_note(svc, edge, monkeypatch):
    from scripts.win.accept_commercial import fixture

    svc.change_begin("edge-note-loss", target="solidedge")
    spec = PartSpec.model_validate(fixture("edge_note_loss")[0])
    plate = Path(svc.build(spec)["file"])
    drawing = Path(svc.build(DrawingSpec(model=spec.name))["file"])
    with edge._document(drawing) as doc:
        doc.ActiveSheet.TextBoxes.Add(0.080, 0.057, 0).Text = _INSPECTION_NOTE
        doc.Save()
    sources = [plate, drawing, plate.with_name(f"{spec.name}.spec.json")]
    original = {file: file_digest(file) for file in sources}
    opened = edge.app.Documents.Open

    def corrupt(path):
        doc = opened(path)
        if (isinstance(doc, Draft) and Path(path).name.startswith(".cadmcp-")
                and "ord:top.y=30" in draft_drawing._recipe(doc)["dimensions"]):
            doc.ActiveSheet.TextBoxes[:] = [note for note in doc.ActiveSheet.TextBoxes if note.Text != _INSPECTION_NOTE]
        return doc

    monkeypatch.setattr(edge.app.Documents, "Open", corrupt)
    with pytest.raises(CadError, match="changed existing drawing content"):
        svc.move_plate_holes(spec.name, [HoleMove(group="Mount", index=2, y=5)])
    assert {file: file_digest(file) for file in sources} == original
    assert _INSPECTION_NOTE in edge.read_native(drawing)["notes"]
    assert svc.get_model(spec.name)["spec"]["features"][0]["position_overrides"] == {}


def test_solidedge_retains_work_on_regeneration_and_export_failures(svc, edge):
    source, output = verify_plate(svc, "solidedge")
    before, prior_export = source.read_bytes(), output.read_bytes()
    edit = [SimpleNamespace(op="set_variable", name="CADMCP_Thickness", value=17)]
    edge.app.fault = "shallow"
    with pytest.raises(CadError, match="full-depth") as error:
        svc.set_parameters("testplate", {"Thickness": 9})
    assert error.value.code == NATIVE_ERROR and source.read_bytes() == before
    edge.app.fault = "recompute"
    assert edge.apply_edits(source, edit)["regen"]["status"] == "errors"
    assert source.read_bytes() == before
    edge.app.fault = "stale-hole-position"
    moved = [SimpleNamespace(op="set_variable", name="CADMCP_HoleX_Mount_1", value=-20)]
    assert "full-depth" in edge.apply_edits(source, moved)["regen"]["errors"][0]
    assert source.read_bytes() == before
    edge.app.fault = ""
    for target, message in ((43, "breaks through a plate edge"), (3, "overlapping or tangent holes")):
        edit = [SimpleNamespace(op="set_variable", name="CADMCP_HoleX_Mount_2", value=target),
                SimpleNamespace(op="set_variable", name="CADMCP_HoleY_Mount_2", value=-6)]
        assert message in edge.apply_edits(source, edit)["regen"]["errors"][0]
        assert source.read_bytes() == before
    edge.app.fault = "invalid-step"
    with pytest.raises(CadError, match="did not produce STEP data"):
        edge.export(source, "step", output)
    assert output.read_bytes() == prior_export and source.read_bytes() == before and not edge.app.Documents


def test_solidedge_rejects_unimplemented_features(svc, edge):
    svc.change_begin("solidedge", target="solidedge")
    spec = plate_fixture()
    spec["features"][0]["depth"] = 2
    with pytest.raises(CadError) as error:
        svc.build(PartSpec.model_validate(spec))
    assert error.value.code == CAPABILITY_UNSUPPORTED and not edge.app.Documents


def test_solidedge_cold_read_keeps_an_already_open_document(svc, edge, tmp_path, monkeypatch):
    source, _ = verify_plate(svc, "solidedge")
    other = tmp_path / source.name
    other.write_bytes(source.read_bytes())
    existing = edge.app.Documents.Open(str(other))
    assert edge.file_version(other) == ("solidedge", "224")
    monkeypatch.setattr(edge.app.Documents, "Open", lambda _: existing)
    with pytest.raises(CadError, match="instead of"):
        edge.read_native(source)
    assert edge.app.Documents == [existing] and edge.app.DisplayAlerts


def verify_draft(svc, target):
    spec = PartSpec.model_validate(plate_fixture())
    svc.change_begin("edge-draft", target=target)
    model = Path(svc.build(spec)["file"])
    built = svc.build(DrawingSpec(model=spec.name))
    assert built["rules"]["passed"]
    draft = Path(built["file"])

    def measured(thickness, diameter, left_hole_ordinate=11):
        result = svc.open_existing(str(draft), native_readback=True)
        assert result["references"] == [str(model)] and result["views"] == ["front", "top", "iso"]
        assert result["kind"] == "drawing" and result["source"] == "cad" and result["dangling"] == 0
        dimensions = {row["name"]: row for row in result["dimensions"]}
        expected = {"overall_x": 80, "overall_y": 50, "overall_z": thickness, "Mount": diameter,
                    "ord:top.x=0": 0, "ord:top.x=11": left_hole_ordinate,
                    "ord:top.x=61": 61, "ord:top.y=0": 0, "ord:top.y=33": 33}
        assert {name: row["value_mm"] for name, row in dimensions.items()} == pytest.approx(expected)
        assert all(row["associative"] and row["nominal"] for row in dimensions.values())
        assert dimensions["Mount"]["prefix"] == "2×" and dimensions["Mount"]["suffix"] == "通"
        assert "验收板" in result["notes"]

    measured(8, 7)
    changes = svc.set_parameters(spec.name, {"Thickness": 12})
    assert built["name"] in changes["rebuilt_dependents"]
    measured(12, 7)
    release = Path(svc.commit("A")["release"])
    archived_model, archived_drawing = release / model.name, release / draft.name
    report = svc.open_existing(str(archived_drawing), native_readback=True)
    assert report["references"] == [str(archived_model)] and "版本 A" in report["notes"]
    assert report["revision_rows"] == 1 and svc.export_release(str(archived_drawing), "pdf")["revision"] == "A"
    saved = archived_model.read_bytes(), archived_drawing.read_bytes()
    edited = svc.edit_existing(model.name, [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16},
                                            {"op": "set_variable", "name": "CADMCP_Dia_Mount", "value": 8},
                                            {"op": "set_variable", "name": "CADMCP_HoleX_Mount_1", "value": -20}])
    assert edited["applied"] and any(row["file"] == draft.name and row["status"] == "ok" for row in edited["refreshed"]), edited
    measured(16, 8, 16)
    pdf = Path(svc.export(built["name"], "pdf")["file"])
    assert pdf.read_bytes().startswith(b"%PDF-")
    assert (archived_model.read_bytes(), archived_drawing.read_bytes()) == saved
    return draft, pdf


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_linked_draft_updates_and_exports(svc, edge):
    verify_draft(svc, "solidedge")
    assert not edge.app.Documents


@pytest.mark.parametrize("fault", ["detached-drawing", "stale-ordinate"])
@pytest.mark.usefixtures("signed_commits")
def test_solidedge_invalid_draft_does_not_overwrite_outputs(svc, edge, fault):
    draft, pdf = verify_draft(svc, "solidedge")
    previous = draft.read_bytes(), pdf.read_bytes()
    edge.app.fault = fault
    assert edge.refresh(draft)["status"] == "errors"
    with pytest.raises(CadError, match="detached, overridden or differs from the model"):
        edge.export(draft, "pdf", pdf)
    assert (draft.read_bytes(), pdf.read_bytes()) == previous and not edge.app.Documents


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_blocks_publication_when_a_package_link_is_not_portable(svc, edge):
    svc.change_begin("edge-unsafe", target="solidedge")
    spec = PartSpec.model_validate(plate_fixture())
    model = Path(svc.build(spec)["file"])
    svc.build(DrawingSpec(model=spec.name))
    original = model.read_bytes()
    edge.app.fault = "nonportable-link"
    with pytest.raises(CadError, match="native readback failed|drawing master"):
        svc.commit("A")
    assert not (svc.policy.release_root / "edge-unsafe" / "A").exists()
    assert model.read_bytes() == original and not edge.app.Documents


def build_assembly_fixture(svc, target):
    svc.change_begin("edge-assembly", target=target)
    plate = PartSpec.model_validate(plate_fixture())
    pad = PartSpec.model_validate({"name": "pad", "part_no": "SE-02", "title": "垫块", "material": "AL6061-T6",
                                  "surface_treatment": "阳极氧化", "base": {"type": "extrude", "thickness": 6,
                                  "profile": {"shape": "rect", "width": 20, "height": 10}}})
    sub = AssemblySpec.model_validate({"name": "rack", "part_no": "SE-A01", "title": "托架", "parameters": {"Seat": -6},
                                      "components": [{"id": "plate", "source": f"part:{plate.name}"},
                                      {"id": "pad", "source": f"part:{pad.name}",
                                       "place": {"to": "plate.CS_Origin", "offset": [0, 0, "Seat"]},
                                       "array": {"count": 2, "step": [25, 0, 0]}}]})
    top = AssemblySpec.model_validate({"name": "bench", "part_no": "SE-A02", "title": "台架", "components": [
        {"id": "rack", "source": f"asm:{sub.name}", "place": {"to": "ASM.CS_Origin", "offset": [40, 10, 3], "rotate": [0, 0, 90]}},
        {"id": "spare", "source": f"part:{pad.name}", "place": {"to": "ASM.CS_Origin", "offset": [70, 10, -3]}}]})
    files = {spec.name: Path(svc.build(spec)["file"]) for spec in (plate, pad, sub, top)}
    return plate, pad, sub, top, files


def verify_assembly(svc, target):
    plate, pad, sub, top, files = build_assembly_fixture(svc, target)
    assert files[top.name].suffix == ".asm"

    def read(directory, seat, thickness):
        local = {name: directory / path.name for name, path in files.items()}
        data = svc.open_existing(str(local[top.name]), native_readback=True)
        assert data["kind"] == "assembly" and data["source"] == "cad"
        refs = {Path(path) for path in data["references"]}
        assert refs == {local[sub.name], local[pad.name]}
        assert {tuple(row["components"]) for row in data["constraints"] if row["status"] == "solved"} == {("rack",), ("spare",)}
        occurrences = {entry["instance"]: entry for entry in data["components"]}
        assert occurrences["rack"]["grounded"] and Path(occurrences["rack"]["file"]) == local[sub.name]
        for row, expected in zip(occurrences["rack"]["transform"], [(0, -1, 0, 40), (1, 0, 0, 10), (0, 0, 1, 3), (0, 0, 0, 1)]):
            assert row == pytest.approx(expected, abs=0.002)
        assert data["bbox_bounds_mm"] == pytest.approx([18, 80, -26, 54, seat + 3, thickness + 3], abs=0.025)
        child = svc.open_existing(str(local[sub.name]), native_readback=True)
        assert set(child["references"]) == {str(local[plate.name]), str(local[pad.name])}
        members = {entry["instance"]: entry for entry in child["components"]}
        assert members.keys() == {"plate", "pad#1", "pad#2"}
        assert members["pad#2"]["transform"][0][-1] == pytest.approx(25)
        assert all(members[name]["grounded"] and members[name]["transform"][2][-1] == pytest.approx(seat)
                   for name in ("pad#1", "pad#2"))

    work = files[top.name].parent
    read(work, -6, 8)
    assert top.name in svc.set_parameters(sub.name, {"Seat": -8})["rebuilt_dependents"]
    read(work, -8, 8)
    for spec in (plate, pad):
        svc.build(DrawingSpec(model=spec.name))
    check_assemblies(svc)
    release = Path(svc.commit("A")["release"])
    read(release, -8, 8)
    moved = release.parent / "relocated"
    shutil.copytree(release, moved)
    read(moved, -8, 8)
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    record = manifest["release_references"][files[top.name].name]
    assert set(record["internal"]) == {files[sub.name].name, files[pad.name].name} and record["external"] == []
    original = {path.name: (release / path.name).read_bytes() for path in files.values()}
    result = svc.export_release(str(release / files[top.name].name), "step")
    assert Path(result["file"]).read_bytes().startswith(b"ISO-10303-21;")
    edited = svc.edit_existing(files[plate.name].name, [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16}])
    refreshed = {row["file"] for row in edited["refreshed"] if row["status"] == "ok"}
    assert edited["applied"] and {files[sub.name].name, files[top.name].name} <= refreshed, edited
    read(work, -8, 16)
    assert {name: (release / name).read_bytes() for name in original} == original


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_native_assembly_lifecycle(svc, edge):
    verify_assembly(svc, "solidedge")
    assert not edge.app.Documents


def test_solidedge_assembly_staging_rejects_a_changed_pose(svc, edge):
    _, _, _, top, files = build_assembly_fixture(svc, "solidedge")
    previous = files[top.name].read_bytes()
    edge.app.fault = "changed-pose"
    with pytest.raises(CadError, match="planned occurrence references or transforms"):
        svc.build(top)
    assert files[top.name].read_bytes() == previous and not edge.app.Documents


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_assembly_release_rejects_a_nonportable_member(svc, edge):
    plate, pad, _, _, files = build_assembly_fixture(svc, "solidedge")
    for spec in (plate, pad):
        svc.build(DrawingSpec(model=spec.name))
    original = {path: path.read_bytes() for path in files.values()}
    edge.app.fault = "nonportable-assembly"
    check_assemblies(svc)
    with pytest.raises(CadError, match="native readback failed|did not resolve"):
        svc.commit("A")
    assert not (svc.policy.release_root / "edge-assembly" / "A").is_dir()
    assert {path: path.read_bytes() for path in files.values()} == original and not edge.app.Documents


def test_solidedge_blocks_top_level_export_if_a_nested_reference_escapes(svc, edge, tmp_path, monkeypatch):
    _, pad, sub, top, files = build_assembly_fixture(svc, "solidedge")
    copied = tmp_path / files[pad.name].name
    shutil.copyfile(files[pad.name], copied)
    raw = json.loads(files[sub.name].read_text(encoding="utf-8"))
    raw["occurrences"][1][0] = str(copied)
    files[sub.name].write_text(json.dumps(raw), encoding="utf-8")
    output = tmp_path / "bench.step"
    with pytest.raises(CadError, match="outside its package"):
        edge.export(files[top.name], "step", output)
    assert not output.exists() and not edge.app.Documents

    open_document = edge.app.Documents.Open

    def partial_open(path):
        if Path(path) == files[top.name]:
            open_document(str(copied))
            raise OSError("failed assembly load")
        return open_document(path)

    monkeypatch.setattr(edge.app.Documents, "Open", partial_open)
    with pytest.raises(CadError, match="failed assembly load"):
        edge.read_native(files[top.name])
    assert not edge.app.Documents and edge.app.DisplayAlerts


def verify_assembly_draft(svc, target):
    plate, pad, sub, top, files = build_assembly_fixture(svc, target)
    for spec in (plate, pad):
        svc.build(DrawingSpec(model=spec.name))
    sub_draft = Path(svc.build(DrawingSpec(model=sub.name))["file"])
    built = svc.build(DrawingSpec(model=top.name))
    assert built["rules"]["passed"]
    draft = Path(built["file"])

    def read(directory, height):
        result = svc.open_existing(str(directory / draft.name), native_readback=True)
        assert result["source"] == "cad" and result["references"] == [str(directory / files[top.name].name)]
        assert set(result["views"]) == {"front", "top", "left", "iso"}
        assert result["dangling"] == 0 and all(row["associative"] and row["nominal"] for row in result["dimensions"])
        dims = {row["name"]: row["value_mm"] for row in result["dimensions"]}
        assert dims == pytest.approx({"overall_x": 62, "overall_y": 80, "overall_z": height}, abs=0.025)
        assert {tuple(row[1:]) for row in result["parts_list"]} == {("SE-A01", "托架", 1, ""), ("SE-02", "垫块", 1, "AL6061-T6")}
        assert {row["instance"]: row["file"] for row in result["balloons"]} == {"rack": "rack.asm", "spare": "pad.par"}
        assert {(row["item"], row["part_no"]) for row in result["balloons"]} == {tuple(row[:2]) for row in result["parts_list"]}
        assert all(row["associative"] and row["linked_to_parts_list"] and row["view"] == "front" for row in result["balloons"])
        child = svc.open_existing(str(directory / sub_draft.name), native_readback=True)
        quantities = {row[1]: row[3] for row in child["parts_list"]}
        assert quantities == {plate.part_no: 1, pad.part_no: 2}
        planned = svc.get_model(sub_draft.stem)["plan"]["balloons"]
        assert {row["instance"]: row["part_no"] for row in child["balloons"]} == {
            row["instance"]: row["part_no"] for row in planned}
        assert {(row["item"], row["part_no"]) for row in child["balloons"]} == {tuple(row[:2]) for row in child["parts_list"]}
        return result

    read(draft.parent, 14)
    assert top.name in svc.set_parameters(sub.name, {"Seat": -8})["rebuilt_dependents"]
    read(draft.parent, 16)
    check_assemblies(svc)
    release = Path(svc.commit("A")["release"])
    assert read(release, 16)["revision_rows"] == 1
    copied = release.parent / "relocated"
    shutil.copytree(release, copied)
    read(copied, 16)
    originals = {path: path.read_bytes() for path in release.iterdir() if path.is_file()}
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    assert manifest["release_references"][draft.name]["internal"] == [files[top.name].name]
    archived = svc.export_release(str(release / draft.name), "pdf")
    assert archived["revision"] == "A" and Path(archived["file"]).read_bytes().startswith(b"%PDF-")
    edited = svc.edit_existing(files[plate.name].name, [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16}])
    refreshed = {row["file"] for row in edited["refreshed"] if row["status"] == "ok"}
    assert edited["applied"] and {files[top.name].name, draft.name, sub_draft.name} <= refreshed, edited
    read(draft.parent, 24)
    pdf = Path(svc.export(built["name"], "pdf")["file"])
    assert pdf.read_bytes().startswith(b"%PDF-")
    assert all(path.read_bytes() == content for path, content in originals.items())
    return draft, pdf


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_assembly_draft_lifecycle(svc, edge):
    draft, _ = verify_assembly_draft(svc, "solidedge")
    saved = json.loads(draft.read_text(encoding="utf-8"))
    assert any(d.get("related") == 2 for d in saved["dimensions"])
    assert not edge.app.Documents


_INSPECTION_NOTE = "Inspect machined faces after deburring"


def verify_revision_release(svc, target, *, sheet="A4", legacy=False, failure=""):
    adapter = svc.targets[target].adapter
    _, _, master, _, files = build_assembly_fixture(svc, target)
    built = svc.build(DrawingSpec(model=master.name, sheet=sheet, title_block={"revision": "DRAFT"},
                                  revisions=[{"rev": "DRAFT", "description": "Preliminary"}]))
    assert built["rules"]["passed"]
    working = Path(built["file"])
    spec = working.with_name(f"{built['name']}.spec.json")
    with adapter._document(working) as doc:
        active = doc.ActiveSheet
        if legacy:
            recipe = draft_drawing._recipe(doc)
            del recipe["revision"]
            recipe["notes"].extend(["更改记录", "DRAFT   Preliminary      "])
            doc.Tables.clear()
            for box in active.TextBoxes:
                box.data.pop("name", None)
            for role, (text, (x, y)) in draft_drawing._legacy_boxes(recipe).items():
                if role.startswith(draft_drawing.LEGACY_REVISION):
                    active.TextBoxes.Add(x * se.MM, y * se.MM, 0).Text = text
            draft_drawing._write_recipe(doc, recipe, replace_existing=True)
        active.TextBoxes.Add(0.098, 0.065, 0).Text = _INSPECTION_NOTE
        active.TextBoxes.Add(0.098, 0.058, 0).Text = "更改记录"
        table = doc.Tables.Add()
        if not table.Columns.Count:
            table.Columns.Add(1, False)
        if not table.Rows.Count:
            table.Rows.Add(1, False)
        table.Update()
        table.Cell(1, 1).AllowCellOverrides = True
        table.Cell(1, 1).value = "Inspection by QA"
        table.Update()
        table.SetOrigin(0.015, 0.089)
        doc.Save()
    before = adapter.read_native(working)
    preview = adapter.export(working, "pdf", working.with_suffix(".pdf"))
    working_hashes = {path: file_digest(path) for path in (files[master.name], working, spec, preview)}
    check_assemblies(svc)
    if failure:
        with pytest.raises(CadError, match=failure):
            svc.commit("A", description="Approved for production", by="QA")
        assert {path: file_digest(path) for path in working_hashes} == working_hashes
        assert not (svc.policy.release_root / "edge-assembly" / "A").exists()
        return

    record = svc.commit("A", description="Approved for production", by="QA")
    release = Path(record["release"])
    archive = release / record["published_files"][built["name"]]
    after = adapter.read_native(archive)
    draft_drawing.verify_drawing_preserved(before, after, changing_revision=True)
    assert after["revision"] == "A" and after["revision_rows"] == 1 and after["revision_table_editable"]
    assert after["revision_table"] == [[label for label, _ in REV_COLUMNS],
                                       ["A", "首次发布", record["revision_entry"]["date"], "张工"]]  # 批准栏是签署人
    assert "版本 DRAFT" not in after["notes"] and after["notes"].count("更改记录") == 1
    assert not any(note.startswith("设计 QA ") for note in after["notes"])  # 更改人没签过，不进图纸
    assert _INSPECTION_NOTE in after["notes"] and after["other_tables"] == before["other_tables"]
    assert after["references"] == [str(release / files[master.name].name)]
    assert {path: file_digest(path) for path in working_hashes} == working_hashes
    assert file_digest(archive.with_suffix(".pdf")) != working_hashes[preview]
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    stamp = manifest["release_references"][archive.name]
    assert stamp["revision_stamped"] == "A" and stamp["work_sha256"] == working_hashes[working]
    assert stamp["sha256"] == file_digest(archive) == svc.export_release(str(archive), "pdf")["source_sha256"]


@pytest.mark.parametrize(("legacy", "sheet"), [(False, "A4"), (False, "A3"), (True, "A4")])
@pytest.mark.usefixtures("signed_commits")
def test_solidedge_stamps_original_drawing_and_preserves_manual_edits(svc, edge, legacy, sheet):
    verify_revision_release(svc, "solidedge", legacy=legacy, sheet=sheet)


@pytest.mark.parametrize(("fault", "message"), [("lost-note", "changed existing drawing notes"),
                                                ("locked-cell", "contents or editability did not persist")])
@pytest.mark.usefixtures("signed_commits")
def test_solidedge_rejects_a_corrupt_cold_revision(svc, edge, monkeypatch, fault, message):
    opened = edge.app.Documents.Open

    def corrupt(path):
        doc = opened(path)
        if isinstance(doc, Draft) and draft_drawing._recipe(doc).get("revision", {}).get("number") == "A":
            if fault == "lost-note":
                doc.ActiveSheet.TextBoxes[:] = [note for note in doc.ActiveSheet.TextBoxes if note.Text != _INSPECTION_NOTE]
            else:
                assert doc.Tables[0].Cell(1, 1).value == "A"
                doc.Tables[0].Cell(1, 1).AllowCellOverrides = False
        return doc

    monkeypatch.setattr(edge.app.Documents, "Open", corrupt)
    verify_revision_release(svc, "solidedge", failure=message)


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_rejects_a_working_drawing_changed_during_snapshot(svc, edge, monkeypatch):
    _, _, master, _, _ = build_assembly_fixture(svc, "solidedge")
    working = Path(svc.build(DrawingSpec(model=master.name))["file"])
    copytree = shutil.copytree

    def change_source(source, destination, *args, **kwargs):
        copied = copytree(source, destination, *args, **kwargs)
        if Path(source) == working.parent:
            with edge._document(working) as doc:
                doc.ActiveSheet.TextBoxes.Add(0.08, 0.055, 0).Text = _INSPECTION_NOTE
                doc.Save()
        return copied

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copytree", change_source)
        check_assemblies(svc)
        with pytest.raises(CadError, match="working drawing changed while copying"):
            svc.commit("A")
    assert not (svc.policy.release_root / "edge-assembly" / "A").exists()
    release = Path(svc.commit("A")["release"])
    assert _INSPECTION_NOTE in edge.read_native(release / working.name)["notes"]


@pytest.mark.parametrize(("fault", "reason"), [("stale-parts-list", "parts list is stale"),
                                                ("wrong-parts-quantity", "parts-list row does not match"),
                                                ("partially-detached-drawing", "dimension .* is detached")])
def test_solidedge_assembly_draft_rejects_stale_native_evidence(svc, edge, fault, reason):
    _, _, _, top, _ = build_assembly_fixture(svc, "solidedge")
    built = svc.build(DrawingSpec(model=top.name, sections="none", balloons=False))
    draft, pdf = Path(built["file"]), Path(svc.export(built["name"], "pdf")["file"])
    prior = draft.read_bytes(), pdf.read_bytes()
    edge.app.fault = fault
    assert edge.refresh(draft)["status"] == "errors"
    with pytest.raises(CadError, match=reason):
        edge.export(draft, "pdf", pdf)
    assert (draft.read_bytes(), pdf.read_bytes()) == prior and not edge.app.Documents


def test_solidedge_assembly_balloons_without_displayed_parts_list(svc, edge):
    _, _, sub, _, _ = build_assembly_fixture(svc, "solidedge")
    built = svc.build(DrawingSpec(model=sub.name, sections="none", bom_table=False, dimensions="none"))
    report = svc.open_existing(built["file"], native_readback=True)
    assert report["parts_list"] == [] and report["dimensions"] == []
    assert {row["instance"] for row in report["balloons"]} == {"plate", "pad#2"}
    assert all(row["associative"] and not row["linked_to_parts_list"] for row in report["balloons"])
    assert not edge.app.Documents


@pytest.mark.parametrize(("fault", "reason"), [("detached-balloon", "detached leader"),
                                                ("overridden-balloon", "lost its planned item number")])
def test_solidedge_bad_assembly_balloons_block_refresh_and_export(svc, edge, fault, reason):
    _, _, _, top, _ = build_assembly_fixture(svc, "solidedge")
    built = svc.build(DrawingSpec(model=top.name, sections="none"))
    draft, pdf = Path(built["file"]), Path(svc.export(built["name"], "pdf")["file"])
    prior = draft.read_bytes(), pdf.read_bytes()
    edge.app.fault = fault
    assert edge.refresh(draft)["status"] == "errors"
    with pytest.raises(CadError, match=reason):
        edge.export(draft, "pdf", pdf)
    assert (draft.read_bytes(), pdf.read_bytes()) == prior and not edge.app.Documents


def test_solidedge_drawing_rejects_balloon_retargeted_to_another_instance_of_same_part(svc, edge):
    _, _, sub, _, _ = build_assembly_fixture(svc, "solidedge")
    built = svc.build(DrawingSpec(model=sub.name, sections="none"))
    draft, pdf = Path(built["file"]), Path(svc.export(built["name"], "pdf")["file"])
    saved = json.loads(draft.read_text(encoding="utf-8"))
    paths = saved["snapshot"]["paths"]
    pad_paths = {paths.index(["pad#1"]), paths.index(["pad#2"])}
    balloon = next(item for item in saved["balloons"] if item["edge"] // 4 in pad_paths)
    attached = balloon["edge"] // 4
    (other,) = pad_paths - {attached}
    balloon["edge"] += 4 * (other - attached)
    draft.write_text(json.dumps(saved), encoding="utf-8")
    prior = pdf.read_bytes()
    with pytest.raises(CadError, match="wrong occurrence"):
        edge.export(draft, "pdf", pdf)
    assert pdf.read_bytes() == prior and not edge.app.Documents


def interference_fixture(svc, target):
    svc.change_begin("edge-interference", target=target)
    plate = svc.build(PartSpec.model_validate(plate_fixture()))
    peg = svc.build(PartSpec.model_validate({"name": "peg", "part_no": "SE-PEG", "title": "定位块", "material": "AL6061-T6",
                                            "base": {"type": "extrude", "thickness": 8,
                                                     "profile": {"shape": "rect", "width": 3, "height": 3}}}))
    seat = svc.build(AssemblySpec.model_validate({"name": "seat", "part_no": "SE-SEAT", "title": "底座",
                                                 "components": [{"id": "plate", "source": f"part:{plate['name']}"}]}))
    assembly = svc.build(AssemblySpec.model_validate({"name": "interference", "part_no": "SE-INT", "title": "实体干涉验收",
        "parameters": {"Slide": 75}, "components": [
            {"id": "seat", "source": f"asm:{seat['name']}", "place": {"offset": [30, 40, 12], "rotate": [0, 0, 90]}},
            {"id": "bore", "source": "part:peg", "place": {"offset": [25, 15, 12]}},
            {"id": "probe", "source": "part:peg", "place": {"offset": ["Slide", 40, 12]}},
            {"id": "contact", "source": "part:peg", "place": {"offset": [30, 60, 20]}},
        ]}))
    assert any(f["rule"] == "A001" and f["target"] == "seat~bore" for f in assembly["rules"]["findings"])
    return {model["name"]: Path(model["file"]) for model in (plate, peg, seat, assembly)}


def verify_interference(svc, target):
    files = interference_fixture(svc, target)

    def measured(*expected):
        before = {file: file.read_bytes() for file in files.values()}
        result = svc.interference("interference")
        assert result["method"] == "exact" and result["checked_instances"] == 4
        assert result["interferences"] == [{"components": [name, "seat/plate"]} for name in expected]
        assert result["count"] == len(expected) and not result["placeholder_instances"]
        assert {file: file.read_bytes() for file in files.values()} == before
        return result

    first = measured()
    assert first["analysis_status"] in {"clear", "unconfirmed"}
    assert all(row["components"] == ["contact", "seat/plate"] for row in first["unconfirmed_interferences"])
    assert svc.set_parameters("interference", {"Slide": 40})["ok"]
    second = measured("probe")
    assert second["analysis_status"] in {"confirmed", "confirmed_and_unconfirmed"}
    change = svc.edit_existing(files["testplate"].name,
                               [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 10}])
    assert change["applied"] and files["interference"].name in {r["file"] for r in change["refreshed"] if r["status"] == "ok"}
    assert measured("contact", "probe")["analysis_status"] == "confirmed"


def test_solidedge_measures_nested_native_interference_from_current_geometry(svc, edge):
    def reported(doc):
        components = {occurrence.Name: occurrence for occurrence in doc.Occurrences}
        nested = components["seat"].OccurrenceDocument.Occurrences.Item(1)
        thickness = nested.OccurrenceDocument.Models.Item(1).base.Depth / se.MM
        hit = components["probe"].matrix[12] / se.MM < 58
        flags = (hit, thickness > 8)
        return (CONFIRMED if all(flags) else CONFIRMED_AND_PROBABLE if hit else PROBABLE,
                2 if hit else 1, (("probe",), ("contact",)) if hit else (("contact",),),
                (("seat", nested.Name),) * (2 if hit else 1), flags if hit else flags[1:])

    edge.app.interference = reported
    verify_interference(svc, "solidedge")
    assert edge.capabilities()["interference.exact"] == "partial"
    assert not edge.app.Documents and edge.app.DisplayAlerts


@pytest.mark.parametrize(("reply", "reason"), [
    ((INCOMPLETE, 0, (), (), ()), "did not complete"),
    ((CONFIRMED, 2, (("probe",),), (("seat", "plate"),), (True,)), "invalid interference result arrays"),
    ((NO_INTERFERENCE, 1, (("probe",),), (("seat", "plate"),), (True,)), "status does not match"),
    ((CONFIRMED, 1, (("probe",),), (("seat",),), (True,)), "invalid occurrence pair"),
])
def test_solidedge_rejects_incomplete_or_inconsistent_interference(svc, edge, reply, reason):
    files = interference_fixture(svc, "solidedge")
    edge.app.interference = lambda doc: reply
    before = files["interference"].read_bytes()
    with pytest.raises(CadError, match=reason) as caught:
        svc.interference("interference")
    assert caught.value.code == NATIVE_ERROR and files["interference"].read_bytes() == before
    assert not edge.app.Documents and edge.app.DisplayAlerts


def test_solidedge_interference_preserves_preopened_dependency(svc, edge):
    files = interference_fixture(svc, "solidedge")
    existing = edge.app.Documents.Open(str(files["testplate"]))
    with pytest.raises(CadError, match="Close the assembly references"):
        svc.interference("interference")
    assert edge.app.Documents == [existing] and edge.app.DisplayAlerts


def test_solidedge_interference_marks_generated_envelopes(svc, edge):
    svc.change_begin("edge-envelope", target="solidedge")
    svc.build(PartSpec.model_validate(plate_fixture()))
    svc.build(AssemblySpec.model_validate({"name": "envelope", "part_no": "SE-ENV", "title": "包络装配", "components": [
        {"id": "screw", "source": "lib:SHCS-M6x20"}, {"id": "plate", "source": "part:testplate"},
    ]}))
    edge.app.interference = lambda doc: (CONFIRMED, 1, (("screw",),), (("plate",),), (True,))
    result = svc.interference("envelope")
    assert result["method"] == "exact_with_placeholders" and result["placeholder_instances"] == ["screw"]
    assert result["interferences"] == [{"components": ["plate", "screw"], "placeholder": True}]


def test_solidedge_com_interference_marshals_read_only_and_nested_outputs(monkeypatch):
    com = se._Com.__new__(se._Com)
    com.byref, com.array, com.dispatch, com.long, com.variant_type = 0x4000, 0x2000, 9, 3, 12
    com.missing = object()
    com.variant = lambda vt, value: SimpleNamespace(vt=vt, value=value)
    com.wrap = lambda proxy: proxy
    root = SimpleNamespace(Type=se.OCCURRENCE_OBJECT, Name="holder")
    direct = SimpleNamespace(Type=se.OCCURRENCE_OBJECT, Name="pin")
    ref = SimpleNamespace(Type=se.REFERENCE_OBJECT)
    doc = object()

    def invoke(obj, method, *args):
        if method == "GetOccurrencesInPath":
            assert obj is ref
            top, total, bound, members = args
            assert [arg.vt for arg in args] == [0x4009, 0x4003, 0x4003, 0x6009]
            top.value, total.value, bound.value = root, 2, 2
            members.value = (SimpleNamespace(Name="stage"), SimpleNamespace(Name="plate"))
            return
        assert (obj, method) == (doc, "CheckInterference")
        size, search, status, comparison, count2, search2, add_volume, report, report_type, count, a, b, flags, volumes, ignore_threads = args
        assert size == 2 and search.vt == 0x6009 and search.value == [root, direct] and status.vt == 0x4003
        assert all(item is com.missing for item in (comparison, count2, search2, report, report_type, volumes))
        assert add_volume is False and ignore_threads is False
        assert [out.vt for out in (count, a, b, flags)] == [0x400C] * 4
        status.value, count.value, a.value, b.value, flags.value = CONFIRMED, 1, (direct,), (ref,), (True,)

    monkeypatch.setattr(com, "_invoke", invoke)
    status, count, left, right, flags = com.check_interference(doc, [root, direct])
    assert (status, count, flags) == (CONFIRMED, 1, (True,))
    assert com.interference_path(left[0]) == ("pin",)
    assert com.interference_path(right[0]) == ("holder", "stage", "plate")


def build_section_fixture(svc, target):
    plate, pad, _, top, files = build_assembly_fixture(svc, target)
    svc.build(top.model_copy(update={"parameters": {"SectionY": 8.0}}))
    built = svc.build(DrawingSpec.model_validate({"model": top.name, "sections": [
        {"kind": "full", "view": "front", "at": ["SectionY"], "label": "B"},
    ]}))
    assert built["rules"]["passed"]
    return plate, pad, top, files, Path(built["file"])


def verify_assembly_section(svc, target):
    plate, pad, top, files, draft = build_section_fixture(svc, target)

    def read(directory, cut_y, height):
        data = svc.open_existing(str(directory / draft.name), native_readback=True)
        assert data["references"] == [str(directory / files[top.name].name)]
        assert set(data["views"]) == {"front", "top", "left", "iso"}
        result = data["section"]
        assert result["associative"] and (result["view"], result["parent"], result["axis"], result["label"]) == ("front", "top", "y", "B")
        assert result["plane_mm"] == pytest.approx(cut_y)
        assert set(result["hatch_boundaries"]) == {"rack", "spare"}
        assert min(result["hatch_boundaries"].values()) > 0 and not result["excluded"]
        dims = {row["name"]: row for row in data["dimensions"]}
        assert {key: row["value_mm"] for key, row in dims.items()} == pytest.approx(
            {"overall_x": 62, "overall_y": 80, "overall_z": height}, abs=0.025)
        assert dims["overall_z"]["view"] == "left" and dims["overall_x"]["view"] == "top"
        assert all(row["associative"] and row["linked_to_parts_list"] for row in data["balloons"])
        return data

    read(draft.parent, 8, 14)
    assert svc.set_parameters(top.name, {"SectionY": 10})["ok"]
    read(draft.parent, 10, 14)
    for part in (plate, pad):
        svc.build(DrawingSpec(model=part.name))
    check_assemblies(svc)
    release = Path(svc.commit("A")["release"])
    assert read(release, 10, 14)["revision_rows"] == 1
    moved = release.parent / "annex"
    shutil.copytree(release, moved)
    read(moved, 10, 14)
    archived = (release / draft.name).read_bytes()
    edited = svc.edit_existing(files[plate.name].name, [{"op": "set_variable", "name": "CADMCP_Thickness", "value": 16}])
    assert edited["applied"] and draft.name in {row["file"] for row in edited["refreshed"] if row["status"] == "ok"}
    read(draft.parent, 10, 22)
    assert (release / draft.name).read_bytes() == archived
    result = svc.export_release(str(release / draft.name), "pdf")
    assert Path(result["file"]).read_bytes().startswith(b"%PDF-") and result["revision"] == "A"


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_linked_assembly_section_lifecycle(svc, edge):
    verify_assembly_section(svc, "solidedge")
    assert not edge.app.Documents and edge.app.DisplayAlerts


@pytest.mark.parametrize(("fault", "message"), [("section-link", "lost its native link"),
                                                 ("section-plane", "section position or direction"),
                                                 ("section-hatch", "lost planned hatch boundaries")])
def test_solidedge_invalid_assembly_section_blocks_refresh_and_pdf(svc, edge, fault, message):
    _, _, _, _, draft = build_section_fixture(svc, "solidedge")
    pdf = Path(svc.export(draft.stem, "pdf")["file"])
    previous = draft.read_bytes(), pdf.read_bytes()
    edge.app.fault = fault
    assert edge.refresh(draft)["status"] == "errors"
    with pytest.raises(CadError, match=message):
        edge.export(draft, "pdf", pdf)
    assert (draft.read_bytes(), pdf.read_bytes()) == previous and not edge.app.Documents


def test_assembly_section_rejects_plane_outside_models(svc, edge):
    _, _, _, top, _ = build_assembly_fixture(svc, "solidedge")
    spec = DrawingSpec.model_validate({"model": top.name, "sections": [{"at": [1000]}]})
    with pytest.raises(CadError, match="does not cross the interior"):
        svc.build(spec)
    assert not edge.app.Documents


def shaft_fixture(name="sleeve", *, bore=True):
    base = {"type": "shaft", "steps": [{"length": "SeatLength", "diameter": 28}, {"length": 18, "diameter": 38},
                                       {"length": 12, "diameter": 28}]}
    if bore:
        base["bores"] = [{"diameter": 12, "tolerance": "H7"}]
    return PartSpec.model_validate({"name": name, "part_no": "SE-SH-01", "title": "台阶回转件", "material": "45#",
                                    "surface_treatment": "发黑", "parameters": {"SeatLength": 22}, "base": base})


def verify_shaft_lifecycle(svc, target):
    svc.change_begin("edge-stepped-shaft", target=target)
    spec = shaft_fixture()
    path = Path(svc.build(spec)["file"])
    assembly = svc.build(AssemblySpec.model_validate({"name": "spindle", "part_no": "SE-AS-01", "title": "主轴装配",
                          "components": [{"id": "sleeve", "source": f"part:{spec.name}",
                                          "place": {"offset": [12, 5, 3], "rotate": [0, 90, 0]}}]}))

    def read(steps, bore):
        report = svc.open_existing(str(path), native_readback=True)
        assert report["source"] == "cad" and report["base_type"] == "shaft" and report["feature_names"] == ["Base"]
        assert len(report["shaft_steps"]) == len(steps)
        for actual, expected in zip(report["shaft_steps"], steps):
            assert actual == pytest.approx(expected, abs=0.002)
        length = sum(n for n, _ in steps)
        diameter = max(d for _, d in steps)
        assert report["bbox_bounds_mm"] == pytest.approx([-diameter / 2, diameter / 2, -diameter / 2, diameter / 2, 0, length])
        assert report["volume_mm3"] == pytest.approx(math.pi / 4 * sum(n * (d**2 - bore**2) for n, d in steps))
        hole, = report["holes"]
        assert hole["name"] == "BORE1" and hole["center_mm"] == pytest.approx([0, 0])
        assert hole["diameter_mm"] == pytest.approx(bore) and hole["depth_bounds_mm"] == pytest.approx([0, length])
        parent = svc.open_existing(assembly["file"], native_readback=True)
        assert parent["references"] == [str(path)] and parent["bbox_mm"] == pytest.approx([length, diameter, diameter])
        return report

    read([(22, 28), (18, 38), (12, 28)], 12)
    assert "spindle" in svc.set_parameters(spec.name, {"SeatLength": 25})["rebuilt_dependents"]
    read([(25, 28), (18, 38), (12, 28)], 12)
    edited = svc.edit_existing(path.name, [{"op": "set_variable", "name": "CADMCP_ShaftL1", "value": 29},
                                            {"op": "set_variable", "name": "CADMCP_ShaftD2", "value": 28},
                                            {"op": "set_variable", "name": BORE_CONTROL, "value": 13}])
    assert edited["applied"] and {row["file"] for row in edited["refreshed"] if row["status"] == "ok"} == {"spindle.asm"}
    report = read([(29, 28), (18, 28), (12, 28)], 13)
    assert len(report["shaft_surfaces"]) == 2  # Continuous body surfaces may merge while sketch controls remain separate.
    assert Path(svc.export(spec.name, "step")["file"]).read_bytes().startswith(b"ISO-10303-21;")
    return path


def test_solidedge_native_shaft_controls_and_assembly_refresh(svc, edge):
    path = verify_shaft_lifecycle(svc, "solidedge")
    controls = {row["name"]: row["value"] for row in edge.inspect(path)["variables"]}
    assert set(controls) == {f"CADMCP_Shaft{axis}{index}" for axis in "LD" for index in range(1, 4)} | {BORE_CONTROL}
    assert controls["CADMCP_ShaftL1"] == pytest.approx(29) and controls[BORE_CONTROL] == pytest.approx(13)
    assert edge.capabilities()["build_part.shaft"] == "partial" and not edge.app.Documents


def test_solidedge_solid_shaft_closes_at_z_axis(svc, edge):
    svc.change_begin("edge-solid-shaft", target="solidedge")
    spec = shaft_fixture(bore=False)
    path = Path(svc.build(spec)["file"])
    report = edge.inspect(path)
    assert report["shaft_bore_mm"] is None and not report["holes"]
    assert len(report["shaft_steps"]) == 3 and len(report["shaft_surfaces"]) == 3
    assert report["volume_mm3"] == pytest.approx(math.pi / 4 * (34 * 28**2 + 18 * 38**2))
    assert BORE_CONTROL not in {row["name"] for row in report["variables"]}


def test_solidedge_shaft_refuses_unsafe_wall_or_stale_geometry(svc, edge):
    svc.change_begin("edge-shaft-errors", target="solidedge")
    path = Path(svc.build(shaft_fixture())["file"])
    prior = path.read_bytes()
    edit = SimpleNamespace(op="set_variable", name=BORE_CONTROL, value=27)
    invalid = edge.apply_edits(path, [edit])
    assert invalid["regen"]["status"] == "errors" and "radial wall" in invalid["regen"]["errors"][0]
    edge.app.fault = "shaft-stale-solid"
    edit.value = 15
    stale = edge.apply_edits(path, [edit])
    assert stale["regen"]["status"] == "errors" and "disagrees" in stale["regen"]["errors"][0]
    edge.app.fault = "shaft-off-axis"
    with pytest.raises(CadError, match="off-axis"):
        edge.read_native(path)
    assert path.read_bytes() == prior and not edge.app.Documents


def test_solidedge_full_revolution_com_arguments(monkeypatch):
    com = se._Com.__new__(se._Com)
    com.byref, com.array, com.dispatch, com.long = 0x4000, 0x2000, 9, 3
    com.variant = lambda vt, value: SimpleNamespace(vt=vt, value=value)
    models, profile, axis, built = object(), object(), object(), object()

    def invoke(obj, method, count, profiles, ref, side, extent, direction, angle, no_face, first, secondary, _, extra_angle, empty, second):
        assert (obj, method, count, ref, side, extent, direction) == (
            models, "AddRevolvedProtrusion", 1, axis, se.SIDE_LEFT, se.FULL_EXTENT, se.SIDE_RIGHT)
        assert profiles.vt == 0x6009 and profiles.value == [profile] and angle == math.tau
        assert secondary == se.NO_EXTENT and extra_angle == 0 and no_face is empty and no_face.vt == 9 and no_face.value is None
        assert first.vt == second.vt == 0x4003 and first is not second
        return built

    monkeypatch.setattr(com, "_invoke", invoke)
    assert com.revolve(models, profile, axis) is built


def shaft_drawing_fixture(svc, target, *, bored=True):
    svc.change_begin("edge-shaft-drawing", target=target)
    spec = shaft_fixture(bore=bored).model_dump()
    if bored:
        spec["base"]["bores"][0]["diameter"] = "BoreDia"
        spec["parameters"]["BoreDia"] = 9
    model = Path(svc.build(PartSpec.model_validate(spec))["file"])
    drawing = svc.build(DrawingSpec(model=spec["name"]))
    assert drawing["rules"]["passed"]
    return model, Path(drawing["file"])


def verify_shaft_drawing(svc, target):
    model, drawing = shaft_drawing_fixture(svc, target)

    def read(path, first, shoulder, bore, suffix):
        data = svc.open_existing(str(path), native_readback=True)
        assert data["references"] == [str(path.with_name(model.name))]
        assert data["views"] == ["front"] and not data["dangling"]
        section = data["section"]
        assert section["associative"] and section["axis_offset_mm"] == pytest.approx(0)
        assert section["hatch_boundaries"] >= 2
        dims = {d["name"]: d for d in data["dimensions"]}
        assert {name: d["value_mm"] for name, d in dims.items()} == pytest.approx({
            "overall_z": first + 30, "step0_len": first, "step1_len": 18, "step2_len": 12,
            "step0_dia": 28, "step1_dia": shoulder, "step2_dia": 28, "bore0_dia": bore})
        assert all(row["associative"] and row["nominal"] for row in dims.values())
        assert dims["bore0_dia"]["prefix"] == "Φ" and dims["bore0_dia"]["suffix"] == suffix
        assert sum(d["prefix"] == "(" and d["suffix"] == ")" for d in dims.values()) == 1
        return data

    read(drawing, 22, 38, 9, "H7(+0.015/0)")
    assert drawing.stem in svc.set_parameters(model.stem, {"SeatLength": 25})["rebuilt_dependents"]
    read(drawing, 25, 38, 9, "H7(+0.015/0)")
    release = Path(svc.commit("A")["release"])
    released = release / drawing.name
    assert read(released, 25, 38, 9, "H7(+0.015/0)")["revision_rows"] == 1
    moved = release.parent / "relocated-shaft"
    shutil.copytree(release, moved)
    read(moved / drawing.name, 25, 38, 9, "H7(+0.015/0)")
    snapshot = released.read_bytes()
    updated = svc.edit_existing(model.name, [{"op": "set_variable", "name": "CADMCP_ShaftL1", "value": 29},
                                             {"op": "set_variable", "name": "CADMCP_ShaftD2", "value": 36},
                                             {"op": "set_variable", "name": BORE_CONTROL, "value": 12}])
    assert updated["applied"] and drawing.name in {r["file"] for r in updated["refreshed"] if r["status"] == "ok"}
    read(drawing, 29, 36, 12, "H7(+0.018/0)")
    assert released.read_bytes() == snapshot
    assert Path(svc.export_release(str(released), "pdf")["file"]).read_bytes().startswith(b"%PDF-")
    assert Path(svc.export(drawing.stem, "pdf")["file"]).read_bytes().startswith(b"%PDF-")


@pytest.mark.usefixtures("signed_commits")
def test_solidedge_shaft_drawing_preserves_longitudinal_section_and_fit(svc, edge):
    verify_shaft_drawing(svc, "solidedge")
    assert not edge.app.Documents


@pytest.mark.parametrize("stale_fit", [False, True])
@pytest.mark.usefixtures("signed_commits")
def test_solidedge_commercial_acceptance_collects_release_and_edit_evidence(svc, edge, tmp_path, monkeypatch, stale_fit):
    def reported(doc):
        pads = [occ for occ in doc.Occurrences if occ.Name.startswith("pad#")]
        pairs = [occ.Name for occ in pads if occ.matrix[14] / se.MM > -6 + 1e-6]
        if not pairs:
            return NO_INTERFERENCE, 0, (), (), ()
        return CONFIRMED, len(pairs), (("base",),) * len(pairs), [(name,) for name in pairs], (True,) * len(pairs)

    edge.app.interference = reported
    if stale_fit:
        read_native = edge.read_native

        def altered_readback(path):
            result = read_native(path)
            for dim in result.get("dimensions", ()):
                if dim["name"] == "bore0_dia" and dim["value_mm"] == pytest.approx(12):
                    dim["suffix"] = "H7(+0.015/0)"
            return result

        monkeypatch.setattr(edge, "read_native", altered_readback)
    output = tmp_path / "evidence"
    output.mkdir()
    report = {"steps": [], "native_files": []}
    if stale_fit:
        with pytest.raises(RuntimeError, match="did not retain the native bore dimension and fit"):
            anyio.run(workflow, init(svc), "solidedge", output, report)
        assert not report["native_edit"]["verified"]
        assert all(file_digest(Path(row["path"])) == row["sha256"] for row in report["native_files"])
        return

    sources = anyio.run(workflow, init(svc), "solidedge", output, report)
    assert report["target"]["adapter"] == "com"
    assert len(report["native_files"]) == len(report["native_readback"]) == 8
    assert {Path(row["path"]).suffix for row in report["native_files"]} == {".par", ".asm", ".dft"}
    assert all(file_digest(output / row["evidence_file"]) == file_digest(Path(row["path"])) == row["sha256"]
               for row in report["native_files"])
    verify_delivered_package(edge, output, report)
    package = report["delivered_package"]
    assert package["verified"] and package["files"][sources["assembly"].name]["references"] == sorted(
        (sources["plate"].name, sources["pad"].name))
    assert sorted(Path(row["file"]).suffix for row in report["deliverables"]) == [".pdf"] * 4 + [".step"] * 2
    assert [step["result"]["count"] for step in report["steps"] if step["tool"] == "cad_check_interference"] == [2, 0]
    section = report["native_readback"][sources["assembly_drawing"].stem]["section"]
    assert section["plane_mm"] == pytest.approx(3) and set(section["hatch_boundaries"]) == {"base", "pad#1", "pad#2"}
    edited = report["native_edit"]
    assert edited["verified"] and len(edited["deliverables"]) == 5
    assert [dim["value_mm"] for dim in edited["assembly_height"]] == pytest.approx([18, 22])
    assert [dim["value_mm"] for dim in edited["hole_position"]] == pytest.approx([15, 20])
    assert [dim["suffix"] for dim in edited["shaft_bore"]] == ["H7(+0.015/0)", "H7(+0.018/0)"]
    assert all(file_digest(Path(row["file"])) == row["sha256"] for row in edited["deliverables"])
    record_step_artifacts(report, sources, output)
    assert {(row["stage"], row["role"]) for row in report["step_artifacts"]} == {
        ("release", "assembly"), ("release", "shaft"), ("native-edit", "assembly"), ("native-edit", "shaft")}
    reissue = anyio.run(exercise_published_reissue, init(svc), "solidedge", output, report, sources)
    verify_delivered_package(edge, output / "revision-b", reissue)
    assert reissue["delivered_package"]["verified"]
    assert len(reissue["archive_a_sha256"]) == 17
    assert not edge.app.Documents


def test_solidedge_solid_shaft_drawing_has_unsectioned_linked_profile(svc, edge):
    model, drawing = shaft_drawing_fixture(svc, "solidedge", bored=False)
    report = svc.open_existing(str(drawing), native_readback=True)
    assert report["references"] == [str(model)] and report["section"] is None
    assert len(report["dimensions"]) == 7 and all(d["associative"] for d in report["dimensions"])


@pytest.mark.parametrize(("problem", "message"), [("section", "no longer passes through the shaft axis"),
                                                  ("fit", "differs from the model or fit"),
                                                  ("axis", "centerline is displaced")])
def test_solidedge_shaft_drawing_rejects_damaged_native_evidence(svc, edge, problem, message):
    _, drawing = shaft_drawing_fixture(svc, "solidedge")
    pdf = Path(svc.export(drawing.stem, "pdf")["file"])
    good = pdf.read_bytes()
    data = json.loads(drawing.read_text(encoding="utf-8"))
    if problem == "section":
        data["views"][0]["breakouts"][0]["offset"] = 0.004
    elif problem == "fit":
        next(row for row in data["dimensions"] if row["name"] == "bore0_dia")["suffix"] = "H7(+0.018/0)"
    else:
        data["centerlines"][0]["start"][1] += 0.002
    drawing.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(CadError, match=message):
        edge.export(drawing, "pdf", pdf)
    assert pdf.read_bytes() == good and not edge.app.Documents


def test_solidedge_shaft_drawing_rejects_missing_full_length_bore_geometry(svc, edge):
    _, drawing = shaft_drawing_fixture(svc, "solidedge")
    edge.app.fault = "shaft-section-wall"
    with pytest.raises(CadError, match="full-length projected bore wall"):
        edge.read_native(drawing)


@pytest.fixture
def licensed_edge(tmp_path):
    config = os.environ.get("CADMCP_SOLIDEDGE_TEST_CONFIG")
    if not config:
        pytest.skip("set CADMCP_SOLIDEDGE_TEST_CONFIG to run against licensed Solid Edge")
    policy = tmp_path / "policy.yaml"
    policy.write_text("{}\n", encoding="utf-8")
    service = CadService.from_config(config, str(policy), str(tmp_path / "workspace"))
    target = next((t.id for t in service.targets.values() if t.adapter.cad == "solidedge"), None)
    assert target is not None, service.list_targets()
    return service, target


def test_native_solidedge_plate_edition_and_export(licensed_edge):
    verify_plate(*licensed_edge)


def test_native_solidedge_linked_draft_edition_and_export(licensed_edge):
    verify_draft(*licensed_edge)


def test_native_solidedge_nested_assembly_edition_and_export(licensed_edge):
    verify_assembly(*licensed_edge)


def test_native_solidedge_linked_assembly_draft_edition_and_export(licensed_edge):
    verify_assembly_draft(*licensed_edge)


def test_native_solidedge_revision_preserves_manual_note(licensed_edge):
    verify_revision_release(*licensed_edge)


def test_native_solidedge_plate_revision_preserves_manual_note(licensed_edge):
    verify_registered_plate_reissue(*licensed_edge)


def test_native_solidedge_solid_interference(licensed_edge):
    verify_interference(*licensed_edge)


def test_native_solidedge_linked_assembly_section(licensed_edge):
    verify_assembly_section(*licensed_edge)


def test_native_solidedge_stepped_shaft_lifecycle(licensed_edge):
    verify_shaft_lifecycle(*licensed_edge)


def test_native_solidedge_stepped_shaft_drawing(licensed_edge):
    verify_shaft_drawing(*licensed_edge)
