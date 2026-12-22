"""Native TechDraw BOM tables and callouts on linked FreeCAD assemblies."""
from math import dist
from xml.etree import ElementTree as ET

import FreeCAD as App
import Part
import Spreadsheet  # noqa: F401 - register Spreadsheet::Sheet

from assembly import _managed_links

_SVG_MM_PER_PX = 25.4 / 96
_BOM_COLUMNS = "ABCDE"


def _add_bom(doc, page, spec):
    rows = spec["rows"]
    if not rows:
        return None, {}
    sheet = doc.addObject("Spreadsheet::Sheet", "CADMCP_BOM")
    sheet.Label = "明细表数据"
    table = doc.addObject("TechDraw::DrawViewSpreadsheet", "CADMCP_BOMTable")
    table.Label = "明细表"
    table.Source = sheet
    table.CellStart, table.CellEnd = "A1", f"E{len(rows) + 1}"
    table.Font = "sans-serif"
    table.TextSize, table.LineWidth = 3.2 / _SVG_MM_PER_PX, 0.25 / _SVG_MM_PER_PX
    table.ScaleType, table.Scale = "Custom", 1
    page.addView(table)
    table.X, table.Y = spec["position"]
    sheet.setColumnWidth("F", 180)
    for col, (_, width) in zip(_BOM_COLUMNS, spec["columns"]):
        sheet.setColumnWidth(col, round(width / _SVG_MM_PER_PX))
    header = [label for label, _ in spec["columns"]] + ["物料编码"]
    for index, values in enumerate([*rows, header], 1):
        sheet.setRowHeight(str(index), round(7 / _SVG_MM_PER_PX))
        for col, value in zip("ABCDEF", values):
            addr = f"{col}{index}"
            sheet.set(addr, f"'{value}")  # All cells are literal display strings, including part numbers.
            sheet.setAlignment(addr, "center|vcenter" if col in "AD" else "left|vcenter", "keep")
    doc.recompute()
    return sheet, {row[0]: index for index, row in enumerate(rows, 1)}


def _axes(view):
    direction, horizontal = App.Vector(view.Direction).normalize(), App.Vector(view.XDirection).normalize()
    return horizontal, direction.cross(horizontal), direction


def _on_view(view, point):
    return ((point[0] - view.X.Value) / view.Scale, (point[1] - view.Y.Value) / view.Scale)


class _AssemblyProjection:
    def __init__(self, root, view):
        self.center = view.getGeometricCenter()
        center_uv = view.projectPoint(self.center)
        self.horizontal, self.vertical, self.direction = _axes(view)
        self.distance = 2 * root.Shape.BoundBox.DiagonalLength
        self.links = {}
        for link in _managed_links(root):
            shape = link.Shape.copy()
            shape.Placement = root.Placement * shape.Placement
            box = shape.BoundBox
            points = [view.projectPoint(box.getPoint(i)) - center_uv for i in range(8)]
            bounds = min(p.x for p in points), min(p.y for p in points), max(p.x for p in points), max(p.y for p in points)
            self.links[link.CADMCPInstance] = link, shape, bounds

    def hit(self, uv):
        x, y = uv
        point = self.center + self.horizontal * x + self.vertical * y
        ray = Part.makeLine(point + self.direction * self.distance, point - self.direction * self.distance)
        hits = []
        for name, (_, shape, (x0, y0, x1, y1)) in self.links.items():
            if not (x0 <= x <= x1 and y0 <= y <= y1):
                continue
            hits.extend((vertex.Point.dot(self.direction), name, vertex.Point)
                        for vertex in shape.section(ray).Vertexes)
        return max(hits, key=lambda hit: hit[0], default=None)

    def anchor(self, uv, instances):
        proposals = [uv]
        for name in instances:
            _, _, (x0, y0, x1, y1) = self.links[name]
            proposals.extend((x0 + (x1 - x0) * u, y0 + (y1 - y0) * v)
                             for u in (0.15, 0.3, 0.5, 0.7, 0.85) for v in (0.15, 0.3, 0.5, 0.7, 0.85))
        for point in sorted(proposals, key=lambda point: dist(point, uv)):
            hit = self.hit(point)
            if hit and hit[1] in instances:
                return self.links[hit[1]][0], hit[2]
        raise ValueError(f"No visible surface for {', '.join(instances)} in the primary view")


def _link_anchor(balloon, root, link, point, view):
    # Express the visible point in the component's frame so the leader follows its native placement.
    point_local = (root.Placement * link.LinkPlacement).inverse().multVec(point)
    for prop, value, kind in (("CADMCPAssembly", root, "XLink"), ("CADMCPComponent", link, "XLink"),
                              ("CADMCPAnchorLocal", App.Placement(point_local, App.Rotation()), "Placement"),
                              ("CADMCPAnchorWorld", App.Placement(), "Placement")):
        balloon.addProperty(f"App::Property{kind}", prop, "CADMCP")
        setattr(balloon, prop, value)
    balloon.setExpression("CADMCPAnchorWorld",
                          ".CADMCPAssembly.Placement * .CADMCPComponent.LinkPlacement * .CADMCPAnchorLocal")
    for prop, axis in zip(("OriginX", "OriginY"), _axes(view)[:2]):
        coord = "xyz"[next(i for i, value in enumerate(axis) if abs(value) > 0.5)]
        sign = "-" if getattr(axis, coord) < 0 else ""
        center = f".CADMCPAssembly.Shape.BoundBox.Center.{coord} * 1 mm"
        balloon.setExpression(prop, f"{sign}(.CADMCPAnchorWorld.Base.{coord} - {center})")


def add_assembly_details(doc, page, root, views, plan):
    sheet, rows = _add_bom(doc, page, plan["bom"])
    view = views[plan["balloon_view"]]
    if plan["balloons"]:
        projection = _AssemblyProjection(root, view)
        for spec in plan["balloons"]:
            link, point = projection.anchor(_on_view(view, spec["anchor"]), plan["instances"][spec["part_no"]])
            balloon = doc.addObject("TechDraw::DrawViewBalloon", "CADMCP_Item")
            balloon.Label = f"序号 {spec['item']} · {link.CADMCPInstance}"
            balloon.SourceView = view
            page.addView(balloon)
            balloon.X, balloon.Y = _on_view(view, spec["pos"])
            balloon.BubbleShape, balloon.ShapeScale = "Circular", 0.65
            balloon.EndType, balloon.EndTypeScale = "Dot", 0.45
            balloon.Text = str(spec["item"])
            if sheet is not None:
                balloon.setExpression("Text", f"{sheet.Name}.A{rows[spec['item']]}")
            _link_anchor(balloon, root, link, point, view)
    for axis in plan["axes"]:
        axis_view = views[axis["view"]]
        points = [App.Vector(*_on_view(axis_view, point), 0) for point in axis["pts"]]
        axis_view.makeCosmeticLine(*points, 4, 0.18, (0.0, 0.0, 0.0, 1.0))


def read_assembly_details(page):
    rows, items, balloons = [], [], []
    projections = {}
    for view in page.Views:
        if view.TypeId == "TechDraw::DrawViewSpreadsheet" and view.Name == "CADMCP_BOMTable":
            if not view.Source or not view.Symbol or view.CellStart != "A1" or not view.CellEnd.startswith("E"):
                raise ValueError("The TechDraw BOM table is incomplete")
            texts = [text.text or "" for text in ET.fromstring(view.Symbol).iter("{http://www.w3.org/2000/svg}text")]
            count = int(view.CellEnd[1:])
            if len(texts) != count * len(_BOM_COLUMNS) or texts[count - 1] != "序号":
                raise ValueError("The TechDraw BOM is missing displayed cells")
            rows = [[int(texts[i]), str(getattr(view.Source, f"F{i + 1}")), int(texts[3 * count + i])]
                    for i in range(count - 1)]
        if view.TypeId == "TechDraw::DrawViewBalloon" and "CADMCPComponent" in view.PropertiesList:
            source, link, root = view.SourceView, view.CADMCPComponent, view.CADMCPAssembly
            if source is None or link is None or root is None or source.XSource != [root]:
                raise ValueError(f"{view.Label}: missing native balloon reference")
            anchor = view.OriginX.Value, view.OriginY.Value
            if source.Name not in projections:
                projections[source.Name] = _AssemblyProjection(root, source)
            hit = projections[source.Name].hit(anchor)
            if hit is None or hit[1] != link.CADMCPInstance:
                raise ValueError(f"{view.Label}: balloon does not point to a visible surface of {link.CADMCPInstance}")
            items.append(view.Text)
            balloons.append({"item": view.Text, "instance": link.CADMCPInstance, "view": source.Label,
                             "anchor_mm": list(anchor)})
    return {"bom_rows": sorted(rows), "balloon_items": items, "balloons": balloons}
