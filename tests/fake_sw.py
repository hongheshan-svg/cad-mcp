"""假 SolidWorks COM 对象：在任意平台上把 SW 执行器完整跑一遍。

它不验证几何，只抓"Python 层"的问题：编译计划与执行器处理器不匹配、参数名写错、
COM 方法参数个数不对、返回值处理出错等。真实效果仍需在 Windows + SolidWorks 上验证。
"""
from __future__ import annotations

import json
import math
import sys
import types
from pathlib import Path

from fake_pdf import drawing_pdf_bytes
import sw_typelib

# 已核对 SOLIDWORKS API 帮助的参数个数（实参个数，含可选参数）
ARITY = {
    "FeatureExtrusion3": 23, "FeatureCut4": 27, "NewDocument": 4, "OpenDoc6": 6, "SaveAs3": 3, "SaveBMP": 3, "ShowNamedView2": 2,
    "GetProperties2": 0, "SetProperties2": 8,
    "SelectByID2": 9, "SelectByRay": 11, "CreateCircleByRadius": 4, "CreateCenterRectangle": 6, "CreateCornerRectangle": 6,
    "CreateSketchSlot": 14, "AddComponent5": 8, "AddOrdinateDimension": 4, "CreateDrawViewFromModelView3": 5,
    "CreateFlatPatternViewFromModelView3": 7,
    "GetSelectedObjectCount2": 1, "GetSelectedObjectsDrawingView2": 2, "SetPickMode": 0, "EditRebuild3": 0,
    "SetUserPreferenceInteger": 3, "Add3": 4, "InsertSketch": 1, "CreateLine": 6,
    "SketchManager.CreatePoint": 3, "GetMathUtility().CreatePoint": 1,
    "CreateFillet": 2, "ReplaceComponents2": 5, "SetSystemValue3": 3, "Save3": 3, "GetDocumentDependencies2": 4, "FeatureRevolve2": 20, "InsertWeldmentFeature": 0, "InsertWeldmentTable": 6, "CreateCenterLine": 6, "ForceRebuild3": 1, "InsertNote": 1, "ClearSelection2": 1,
    "InsertBomTable4": 10, "CreateBalloonOptions": 0, "InsertBOMBalloon2": 1, "MoveRow": 3, "SetHeader": 2, "GetComponents2": 2,
    "SetColumnTitle2": 3, "SetColumnCustomProperty": 2, "AutoBalloon5": 1, "Text": 2, "Text2": 3,
    "InsertWeldSymbol3": 0, "CreateSectionViewAt5": 7, "SetText": 6, "SetPeripheral": 1, "SetProcess": 2,
    "InsertTableAnnotation2": 7, "SetColumnWidth": 3, "CreateBreakOutSection": 1, "CreateDetailViewAt4": 12, "SetLineStyle": 1, "SetLineWidth": 1,
    "InsertDatumTag2": 0, "InsertGtol": 0, "SetFrameSymbols2": 9, "SetFrameValues2": 6, "SetLabel": 1,
    "InsertSurfaceFinishSymbol3": 14,
    "InsertRevisionTable2": 7, "AddRevision": 1,
    "AddDimension2": 3, "AddHorizontalDimension2": 3, "AddVerticalDimension2": 3, "AddDiameterDimension2": 3,
    "AddDimension2().SetText": 2,
    "EditOrdinate": 0, "DeleteSelection2": 1,
    "AddDimension2().SetArcEndCondition": 2, "CreateSectionViewAt5().RemoveAlignment": 0,  # shaft removed sections
    "SketchAddConstraints": 1, "SetUserPreferenceToggle": 2, "GetUserPreferenceToggle": 1,
    "GetConstrainedStatus": 0, "InsertSheetMetalEdgeFlange2": 14, "GetSelectedObject6": 2,  # sw-sheetmetal
    "InsertCosmeticThread3": 7, "InsertRefPlane": 6, "InsertAxis2": 1, "InsertReferencePoint": 4, "FeatureFillet3": 12, "InsertFeatureChamfer": 8, "GetBodies2": 2,  # sw-cosmetic-refs
    "CreateCoordinateSystemUsingNumericalValues": 8, "InsertCoordinateSystem": 3, "Insert3DSketch": 1,
    "AddMate5": 15, "FixComponent": 0,  # sw-asm-mates
}


class ArityError(AssertionError):
    pass


def _typelib(fake: "Fake"):
    """要核对的类型库；None = 不核对（没有导出的 JSON，或对象是 _oleobj_ 这种不走类型库的原始 IDispatch）。"""
    typelib = fake._root.typelib
    return None if typelib is None or "._oleobj_" in fake._path else typelib


class Fake:
    """任意属性/调用都返回 Fake；少数方法返回执行器需要的具体值。

    有类型库 JSON 时（见 sw_typelib.py）只认类型库里有的成员：读、调用（含参数个数）、赋值都核对。
    只覆盖走到这里的路径；测试里手写的 SimpleNamespace / lambda / 覆写 __call__ 的子类不核对。
    """

    def __init__(self, root: "FakeSw", path: str = "sw"):
        object.__setattr__(self, "_root", root)
        object.__setattr__(self, "_path", path)

    def __getattr__(self, name: str):
        root = self._root
        if not name.startswith("_") and (typelib := _typelib(self)) is not None:
            typelib.check_member(name)  # 类型库里没有的成员 → 抛 TypelibError
        if self._path.endswith(".SketchManager") and name == "ActiveSketch" and root.part_datum_sketching:
            return root.active_3d_sketch
        if self._path.endswith(".SketchManager") and name == "AddToDB":
            return False
        special = {"ArrayData": [0.0, 0.0, 0.0], "Mass": 1.234, "Position": [0.1, 0.1], "Name": "V1",
                   "Volume": 0.0, "Components": [], "Name2": "C1", "RowCount": 0, "ColumnCount": 6,
                   "ReferencedConfiguration": "Default"}
        if name in special:
            return special[name]
        return FakeMethod(root, name, self._path + "." + name)

    def __setattr__(self, name, value):
        if not name.startswith("_") and (typelib := _typelib(self)) is not None:
            typelib.check_put(name)  # 不是可写属性 → 抛 TypelibError
        self._root.sets.append((self._path + "." + name, value))

    def __bool__(self):
        return True


class FakeMethod(Fake):
    def __init__(self, root, name, path):
        super().__init__(root, path)
        object.__setattr__(self, "_name", name)

    def __call__(self, *args):
        root, name = self._root, self._name
        key = next((k for k in ARITY if "." in k and self._path.endswith(k)), name)
        if key in ARITY and len(args) != ARITY[key]:
            sw_typelib.VIOLATIONS.append(f"{key} expects {ARITY[key]} args, got {len(args)}")  # 被执行器吞掉也算失败
            raise ArityError(sw_typelib.VIOLATIONS[-1])
        if not name.startswith("_") and (typelib := _typelib(self)) is not None:
            typelib.check_call(name, len(args))  # 不是方法、或参数个数与类型库不符 → 抛 TypelibError
        root.calls.append((name, args))
        if name == "InsertTableAnnotation2":
            cells = [[""] * args[6] for _ in range(args[5])]
            root.table_cells.append(cells)

            def put_text(prop, locale, flags, result, row, column, *values):
                assert prop in ("Text", "Text2")
                cells[row][column] = values[-1]

            return types.SimpleNamespace(
                _oleobj_=types.SimpleNamespace(GetIDsOfNames=lambda prop: prop, Invoke=put_text),
                SetColumnWidth=FakeMethod(root, "SetColumnWidth", self._path + ".SetColumnWidth"),
                DisplayedText2=lambda row, col, hidden: cells[row][col],
                Text=lambda row, col: cells[row][col],
            )
        if name == "SaveAs3":
            output = Path(args[0])
            suffix = output.suffix.casefold()
            if suffix == ".slddrw":
                root.paper_by_drawing[output.stem.casefold()] = root.drawing_paper
                if any(row[0] == "孔号" for cells in root.table_cells for row in cells[:1]):
                    root.saved_tables[output.stem.casefold()] = root.hole_sheet()
                if depths := root.drawing_properties.get("CADMCP_SHAFT_BORE_DEPTHS"):
                    root.saved_bore_depths[output.stem.casefold()] = (depths, dict(root.drawing_views))
            if suffix == ".pdf":
                sheet = root.paper_by_drawing.get(output.stem.casefold(), root.drawing_paper)
                if fixture := root.part_sheets.get(output.stem.casefold()):
                    from fake_pdf import part_pdf_views

                    output.write_bytes(part_pdf_views(sheet, *fixture))
                else:
                    output.write_bytes(drawing_pdf_bytes(sheet))
                if state := root.saved_bore_depths.get(output.stem.casefold()):
                    root.print_bore_depths(output, *state)
            else:
                output.write_bytes(b"fake")
            if output.suffix.lower() == ".sldasm" and root.unsaved_components:
                root.assembly_components[args[0]] = root.unsaved_components[:]
                root.unsaved_components.clear()
            return 0
        if name == "SaveBMP":
            from PIL import Image

            picture = Image.new("RGB", args[1:], "white")
            picture.paste((90, 120, 160), (200, 150, 600, 450))
            picture.save(args[0], "BMP")
            return True
        if name == "OpenDoc6":
            doc = Fake(root, self._path + "()")
            object.__setattr__(doc, "GetPathName", lambda: args[0])
            filename = Path(args[0])
            if filename.suffix.casefold() == ".slddrw" and (sheet := root.saved_tables.get(filename.stem.casefold())):
                object.__setattr__(doc, "GetViews", lambda: [sheet])
            if filename.suffix.casefold() == ".slddrw" and (state := root.saved_bore_depths.get(filename.stem.casefold())):
                depths, views = state
                extension = doc.Extension
                manager = types.SimpleNamespace(GetNames=lambda: ["CADMCP_SHAFT_BORE_DEPTHS"],
                                                Get6=lambda *_: (0, "", depths, True, False))
                object.__setattr__(extension, "CustomPropertyManager", lambda _: manager)
                object.__setattr__(doc, "Extension", extension)
                object.__setattr__(doc, "GetSheetNames", lambda: ["Sheet1"])
                object.__setattr__(doc, "GetViews", lambda: [(types.SimpleNamespace(GetName2=lambda: "Sheet1"), *views.values())])
            return doc
        if name == "FirstFeature":
            if root.datum_features:
                return root.datum_features[0]
            return root.feature_chain()
        if name == "InsertAxis2":
            object.__setattr__(root, "pending_ref_axis", root.add_datum_feature("RefAxis"))
            return True
        if name == "FeatureByPositionReverse" and args == (0,) and root.pending_ref_axis is not None:
            axis = root.pending_ref_axis
            object.__setattr__(root, "pending_ref_axis", None)
            return axis
        if name == "NewDocument":
            root.datum_features.clear()
            object.__setattr__(root, "pending_ref_axis", None)
            object.__setattr__(root, "part_datum_sketching", False)
            root.drawing_properties.clear()
            root.table_cells.clear()
            root.note_positions.clear()
            if args[2] > 0 and args[3] > 0:
                object.__setattr__(root, "drawing_paper", tuple(round(value * 1000) for value in args[2:]))
                object.__setattr__(root, "drawing_scale", (1.0, 1.0))
                object.__setattr__(root, "drawing_first_angle", root.template_first_angle)
        if name == "GetProperties2":
            width, height = root.drawing_paper
            return (11., 12., *root.drawing_scale, float(root.drawing_first_angle), width / 1000., height / 1000., 1.)
        if name == "SetProperties2":
            assert args[:2] == (11, 12) and type(args[4]) is bool and args[7] is True
            object.__setattr__(root, "drawing_first_angle", args[4])
            object.__setattr__(root, "drawing_scale", args[2:4])
        if name == "SetScale":
            object.__setattr__(root, "drawing_scale", args[:2])
        if ".NewDocument().Extension.CustomPropertyManager()." in self._path:
            if name == "Add3":
                root.drawing_properties[args[0]] = args[2]
                return FakeConstants.swCustomInfoAddResult_AddedOrChanged
            elif name == "GetNames":
                return list(root.drawing_properties)
            elif name == "Get6":
                return 0, "", root.drawing_properties.get(args[0], ""), True, False
        if name == "GetBodies2":
            return [_FakeBody(root)]
        if name == "GetFirstView":
            return root.view_chain()
        if name in ("CreateDrawViewFromModelView3", "CreateSectionViewAt5", "CreateDetailViewAt4",
                    "CreateFlatPatternViewFromModelView3"):
            view = _DrawingView(root, self._path + "()", f"V{len(root.drawing_views) + 1}")
            object.__setattr__(view, "IsFlatPatternView", lambda: name == "CreateFlatPatternViewFromModelView3")
            if name == "CreateDrawViewFromModelView3":
                object.__setattr__(view, "Position", args[2:4])
                object.__setattr__(view, "RootDrawingComponent", types.SimpleNamespace(
                    GetChildren=lambda: root.assembly_components.get(args[0], [])))
            elif name == "CreateSectionViewAt5":
                x, y = args[:2]
                # A section inherits its parent projection's scale until explicitly changed.
                if root.active_view is not None:
                    view.ScaleDecimal = root.active_view.scale
                object.__setattr__(view, "Position", (x, y))
                object.__setattr__(view, "GetOutline", lambda: (x - .02, y - .02, x + .02, y + .02))
            root.drawing_views[view.Name] = view
            return view
        if name == "AddComponent5":
            filename = args[0]
            part_no = Path(filename).stem.removeprefix("PH_")
            source = types.SimpleNamespace(GetCustomInfoValue=lambda *_: part_no)
            component = types.SimpleNamespace(Name2=f"{Path(filename).stem}-{len(root.unsaved_components) + 1}",
                                              GetPathName=lambda: filename, GetModelDoc2=lambda: source,
                                              fixed=not root.unsaved_components)
            component.IsFixed = lambda: component.fixed

            def select(*_):
                object.__setattr__(root, "selected_component", component)
                return True

            component.Select4 = select
            planes = [types.SimpleNamespace(GetTypeName2=lambda: "RefPlane", Select2=lambda *_: True) for _ in range(3)]
            for plane, following in zip(planes, [*planes[1:], None]):
                plane.GetNextFeature = lambda following=following: following
            component.FirstFeature = lambda: planes[0]
            root.unsaved_components.append(types.SimpleNamespace(Component=component, Select=select))
            return component
        if name in {"FixComponent", "UnfixComponent"} and getattr(root, "selected_component", None) is not None:
            root.selected_component.fixed = name == "FixComponent"
            return True
        if name == "CreateTransform":
            return types.SimpleNamespace(ArrayData=args[0])
        if name == "ActivateView":
            object.__setattr__(root, "active_view", root.drawing_views.get(args[0]))
            return True
        if name == "SelectByRay":
            # Axis-aligned sketch rays start half a millimetre off the face.
            # Wrong-plane hits are exercised separately in the geometry tests.
            direction = args[3:6]
            point = tuple(a + .0005 * n for a, n in zip(args[:3], direction))
            face = types.SimpleNamespace(Normal=tuple(-n for n in direction),
                                         GetSurface=lambda: types.SimpleNamespace(IsPlane=lambda: True),
                                         GetBox=lambda: point + point)
            object.__setattr__(root, "ray_face", face)
            return True
        if name == "GetSelectedObject6" and args[0] == 1 and vars(root).get("ray_face") is not None:
            return root.ray_face
        if name == "ClearSelection2" or name == "SelectByID2" and not args[5]:
            object.__setattr__(root, "ray_face", None)
            root.selection.clear()
            root.sketch_selection.clear()
            root.datum_selections.clear()
            object.__setattr__(root, "selected_component", None)
            object.__setattr__(root, "selected_sketch_point", None)
        if name == "FeatureByName" and args[0].startswith(("CS_", "CADMCP_OC_")):
            object.__setattr__(root, "part_datum_sketching", True)
            return next((row for row in root.datum_features if row.Name == args[0]), None)
        if name == "Insert3DSketch":
            if root.active_3d_sketch is None:
                points = []
                sketch = types.SimpleNamespace(points=points, GetSketchPoints2=lambda: list(points))
                object.__setattr__(root, "active_3d_sketch", sketch)
                root.add_datum_feature("3DProfileFeature").GetSpecificFeature2 = lambda: sketch
            else:
                object.__setattr__(root, "active_3d_sketch", None)
        if name == "CreateSelectData":
            return types.SimpleNamespace()
        if name == "InsertCoordinateSystem":
            origin, x, y = (root.datum_selections[mark] for mark in (1, 2, 4))
            definition = types.SimpleNamespace(AccessSelections=lambda *_: True, ReleaseSelectionAccess=lambda: None,
                                               OriginEntity=origin, XAxisEntities=[x], YAxisEntities=[y], ZAxisEntities=[],
                                               XFlipped=False, YFlipped=False, ZFlipped=False)
            datum = root.add_datum_feature("CoordSys")
            datum.GetDefinition = lambda: definition
            return datum
        if name == "IsSame":
            return 1 if args[0] is args[1] else 0
        if name == "SelectByID2":
            root.selection.append((args[2:4], root.active_view))
            if args[1] == "SKETCHPOINT":
                object.__setattr__(root, "selected_sketch_point", types.SimpleNamespace(X=args[2], Y=args[3]))
            return True
        if name == "GetSelectedObjectCount2":
            return len(root.selection)
        if name == "GetSelectedObject6" and args[0] == len(root.selection):
            if (point := getattr(root, "selected_sketch_point", None)) is not None:
                return point
        if name == "GetSelectedObjectsDrawingView2":
            return root.selection[args[0] - 1][1]
        if name == "AddOrdinateDimension":
            return root.add_ordinate_dimensions(args[0])
        if key == "GetMathUtility().CreatePoint":
            return types.SimpleNamespace(MultiplyTransform=lambda _: types.SimpleNamespace(ArrayData=args[0]))
        if name == "CreateCornerRectangle":
            return [1, 2, 3, 4]
        if name == "CreateCenterRectangle":
            x, y, _, u, v, _ = args
            diagonal = types.SimpleNamespace(
                ConstructionGeometry=True, GetType=lambda: 0,
                GetStartPoint2=lambda: types.SimpleNamespace(X=u, Y=v),
                GetEndPoint2=lambda: types.SimpleNamespace(X=2 * x - u, Y=2 * y - v),
                Select4=lambda *_: True,
            )
            object.__setattr__(root, "rectangle_diagonal", diagonal)
            return [1, 2, 3, 4, diagonal]
        if name == "GetSketchPoints2" and ".ActiveSketch." in self._path:
            return []
        if name == "GetSketchSegments" and ".ActiveSketch." in self._path:
            return [root.rectangle_diagonal]
        if key == "SketchManager.CreatePoint" and (sketch := root.active_3d_sketch) is not None:
            point_id = (4, len(sketch.points) + 1)
            point = types.SimpleNamespace(X=args[0], Y=args[1], Z=args[2],
                                          GetID=lambda: point_id, GetSketch=lambda: sketch)

            def select(_append, data):
                root.datum_selections[data.Mark] = point
                return True

            point.Select4 = select
            sketch.points.append(point)
            return point
        if key == "SketchManager.CreatePoint" or name == "CreateCircleByRadius":
            return _SketchItem(root, args[0], args[1], args[3] if name == "CreateCircleByRadius" else None)
        if (name in ("AddHorizontalDimension2", "AddVerticalDimension2", "AddDiameterDimension2")
                and len(root.sketch_selection) == (1 if name == "AddDiameterDimension2" else 2)):
            return root.add_sketch_dimension(name)
        if name == "AddDiameterDimension2" and root.active_view is not None and root.selection:
            return root.add_drawing_diameter()
        if name in ("AddDimension2", "AddHorizontalDimension2", "AddVerticalDimension2") and root.active_view is not None and len(root.selection) == 2:
            return root.add_drawing_length(name, args[:2])
        if name == "InsertGtol":
            return _DrawingGtol(root)
        if name == "InsertDatumTag2":
            return _DrawingDatum(root)
        if name == "InsertSurfaceFinishSymbol3":
            return _DrawingSurfaceFinish(root, args)
        if name == "InsertNote":
            attached = [object() for _ in root.selection]
            annotation = Fake(root, self._path + "().GetAnnotation()")
            if root.active_view is not None:
                owner = root.active_view.Name
                def place(*pos):
                    root.note_positions.append((owner, args[0], pos))
                    root.calls.append(("SetPosition2", pos))
                    return True
                object.__setattr__(annotation, "SetPosition2", place)
            object.__setattr__(annotation, "GetLeaderCount", lambda: len(attached))
            object.__setattr__(annotation, "IsDangling", lambda: False)
            object.__setattr__(annotation, "GetAttachedEntities3", lambda: attached)
            note = Fake(root, self._path + "()")
            object.__setattr__(note, "GetAnnotation", lambda: annotation)
            return note
        if name == "InsertBOMBalloon2":
            selected = root.selected_component
            if selected is None:
                return None
            root.active_view.balloon_components.append(selected.Name2)
            entity = types.SimpleNamespace(GetComponent=lambda: selected)
            annotation = types.SimpleNamespace(IsDangling=lambda: False, GetAttachedEntities3=lambda: [entity],
                                               SetPosition2=lambda *_: True)
            return types.SimpleNamespace(GetAnnotation=lambda: annotation)
        if name == "CreateMassProperty":
            # Synthetic steel mass fixture. Interference objects keep zero volume.
            return types.SimpleNamespace(Mass=1.234, Volume=1.234 / 7850, OverrideMass=False)
        if name == "SetMaterialPropertyName2":
            object.__setattr__(root, "material_name", args[2])
            return None
        ret = {"ForceRebuild3": True, "EditRebuild3": True, "Save3": (True, 0, 0),
               "GetOpenDocumentByName": None, "GetFirstSubFeature": None, "GetErrorCode2": (0, False), "GetTypeName2": "RefPlane",
               "GetPartBox": [0, 0, 0, 0.1, 0.1, 0.01], "GetSize": (0, 0.42, 0.297), "GetTemplateSketch": None,
               "GetInterferences": [], "GetViews": [], "GetFirstNote": None, "GetAnnotations": [], "GetDisplayDimensions": [1, 2, 3],
               "GetTitle": "doc", "RevisionNumber": "32.1.0", "GetUnits": (0, 0, 0, 3, 0), "SetUserPreferenceInteger": True,
               "Select2": True, "Add2": 0, "GetCount": 0, "GetNames": None, "SetSystemValue3": 0,
               "GetDocumentDependencies2": [], "GetType": 0, "GetMaterialPropertyName2": (root.material_name, "SOLIDWORKS Materials")}
        if name == "GetConstrainedStatus":  # 假草图总是"完全定义"
            return FakeConstants.swFullyConstrained
        if name in ret:
            return ret[name]
        return Fake(root, self._path + "()")


class _DrawingDatum:
    def __init__(self, root):
        self.root = root
        self.label = ""
        attached = [object() for _ in root.selection]
        self.annotation = types.SimpleNamespace(SetPosition2=lambda *_: True, Select3=lambda *_: True,
                                                IsDangling=lambda: False, GetAttachedEntities3=lambda: attached)

    def GetAnnotation(self):
        return self.annotation

    def SetLabel(self, label):
        self.root.calls.append(("SetLabel", (label,)))
        self.label = label
        return True

    def GetLabel(self):
        return self.label


class _DrawingSurfaceFinish:
    def __init__(self, root, args):
        self.root = root
        self.symbol = args[0]
        self.text = {FakeConstants.swSFSymbolMaximumRoughness: args[11]}
        attached = [object() for _ in root.selection]
        self.annotation = types.SimpleNamespace(SetPosition2=lambda *_: True, Select3=lambda *_: True,
                                                IsDangling=lambda: False, GetAttachedEntities3=lambda: attached,
                                                GetTextFormatCount=lambda: 0, GetLeaderCount=lambda: len(attached))

    def GetAnnotation(self):
        return self.annotation

    def GetText(self, field):
        return self.text.get(field, "")

    def SetText(self, field, value):
        self.root.calls.append(("SetSurfaceFinishText", (field, value)))
        self.text[field] = value
        return True

    def GetSymbol(self):
        return self.symbol


class _DrawingGtol:
    def __init__(self, root):
        self.root = root
        self.count = 1
        self.xml = ""
        self.symbols = ()
        self.values = ()
        attached = [object() for _ in root.selection]
        self.annotation = types.SimpleNamespace(SetPosition2=lambda *_: True, Select3=lambda *_: True,
                                                IsDangling=lambda: False, GetAttachedEntities3=lambda: attached)

    def GetAnnotation(self):
        return self.annotation

    def GetFormat(self):
        return 2

    def GetFrameCount(self):
        return self.count + bool(self.values)

    def GetFrame(self, index):
        assert index == 1
        return self

    def SetSymbolXml(self, xml):
        self.root.calls.append(("SetSymbolXml", (xml,)))
        self.xml = xml
        return True

    def GetSymbolXml(self):
        return self.xml

    def SetFrameSymbols2(self, *args):
        self.root.calls.append(("SetFrameSymbols2", args))
        self.symbols = args[1:]

    def SetFrameValues2(self, *args):
        self.root.calls.append(("SetFrameValues2", args))
        self.values = args[1:]
        return True

    def GetFrameSymbols2(self, index):
        assert index == 1
        return self.symbols[0], self.symbols[2], *self.symbols[4:]

    def GetFrameValues(self, index):
        return self.values if index == 1 else ()

    def GetFrameDiameterSymbols(self, index):
        assert index == 1
        return self.symbols[1], self.symbols[3]


class _Chain(Fake):
    def __init__(self, root, items, i):
        super().__init__(root, f"chain[{i}]")
        object.__setattr__(self, "_items", items)
        object.__setattr__(self, "_i", i)

    def __getattr__(self, name):
        if name in ("GetNextFeature", "GetNextView"):
            nxt = self._i + 1
            return lambda: _Chain(self._root, self._items, nxt) if nxt < self._items else None
        if name == "GetTypeName2":
            return lambda: "RefPlane"
        if name == "Name":
            return f"F{self._i}"
        if name == "GetFirstDisplayDimension":
            return lambda: _Dim(self._root, f"D1@F{self._i}")
        if name == "GetNextDisplayDimension":
            return lambda dd: None
        return super().__getattr__(name)


class _Dim(Fake):
    """显示尺寸 + 尺寸（GetDimension2 返回自身）。"""
    def __init__(self, root, full):
        super().__init__(root, "dim")
        object.__setattr__(self, "_full", full)

    def __getattr__(self, name):
        if name == "GetDimension2":
            return lambda i: self
        if name == "FullName":
            return self._full
        if name == "SystemValue":
            return 0.01
        if name in ("Type2", "DrivenState"):
            return 0
        return super().__getattr__(name)


class _DrawingView(Fake):
    def __init__(self, root, path, name):
        super().__init__(root, path)
        object.__setattr__(self, "Name", name)
        object.__setattr__(self, "scale", 1.0)
        object.__setattr__(self, "ScaleDecimal", 1.0)
        object.__setattr__(self, "Angle", 0.0)
        object.__setattr__(self, "dimensions", [])
        object.__setattr__(self, "balloon_components", [])

    def __setattr__(self, name, value):
        if name == "ScaleRatio":
            object.__setattr__(self, "scale", value[0] / value[1])
            object.__setattr__(self, "ScaleDecimal", self.scale)
        elif name == "ScaleDecimal":
            object.__setattr__(self, "scale", value)
        if name in ("ScaleDecimal", "UseSheetScale", "Angle", "BreakLineGap", "Position"):
            object.__setattr__(self, name, value)
        super().__setattr__(name, value)

    def GetDisplayDimensions(self):
        return list(self.dimensions)

    def GetVisibleEntities2(self, component, entity_type):
        return ()

    def GetVisibleComponents(self):
        return [child.Component for child in self.RootDrawingComponent.GetChildren()]


class _SketchItem(Fake):
    def __init__(self, root, x, y, radius=None):
        super().__init__(root, "sketch_item")
        object.__setattr__(self, "X", x)
        object.__setattr__(self, "Y", y)
        object.__setattr__(self, "radius", radius)

    def Select4(self, append, _data):
        if not append:
            self._root.sketch_selection.clear()
        self._root.sketch_selection.append(self)
        return True

    def GetCenterPoint2(self):
        return _SketchItem(self._root, self.X, self.Y)

    def GetRadius(self):
        return self.radius


class _FakeVertex(Fake):
    def __init__(self, root, p):
        super().__init__(root, "vertex")
        object.__setattr__(self, "_p", p)

    def __getattr__(self, name):
        return (lambda: self._p) if name == "GetPoint" else super().__getattr__(name)


class _FakeEdge(Fake):
    def __init__(self, root, a, b):
        super().__init__(root, "edge")
        object.__setattr__(self, "_ab", (a, b))

    def __getattr__(self, name):
        if name == "GetStartVertex":
            return lambda: _FakeVertex(self._root, self._ab[0])
        if name == "GetEndVertex":
            return lambda: _FakeVertex(self._root, self._ab[1])
        if name == "Select4":
            def sel(append, data):
                self._root.calls.append(("EdgeSelect4", (self._ab, append)))
                return True
            return sel
        return super().__getattr__(name)


class _FakeLoop(Fake):
    def __init__(self, root, edges, outer):
        super().__init__(root, "loop")
        object.__setattr__(self, "_e", (edges, outer))

    def __getattr__(self, name):
        if name == "IsOuter":
            return lambda: self._e[1]
        if name == "GetEdges":
            return lambda: self._e[0]
        return super().__getattr__(name)


class _FakeFace(Fake):
    def __init__(self, root, normal, box, edges, loops=()):
        super().__init__(root, "face")
        object.__setattr__(self, "_f", (normal, box, edges, loops))

    def __getattr__(self, name):
        if name == "Normal":
            return self._f[0]
        if name == "GetBox":
            return lambda: self._f[1]
        if name == "GetEdges":
            return lambda: self._f[2]
        if name == "GetLoops":
            return lambda: self._f[3]
        return super().__getattr__(name)


class _FakeBody(Fake):
    """100x60x10 mm 矩形板（米）：顶面外环 4 边 + 一个孔内环；4 个侧面各带两条竖边。"""
    def __init__(self, root):
        super().__init__(root, "body")

    def __getattr__(self, name):
        if name == "GetBodyBox":
            return lambda: [0.0, 0.0, 0.0, 0.1, 0.06, 0.01]
        if name == "GetFaces":
            return self._faces
        return super().__getattr__(name)

    def _faces(self):
        r = self._root
        c = [(0.0, 0.0), (0.1, 0.0), (0.1, 0.06), (0.0, 0.06)]
        top = [_FakeEdge(r, (*c[i], 0.01), (*c[(i + 1) % 4], 0.01)) for i in range(4)]
        hole = _FakeEdge(r, (0.05, 0.03, 0.01), (0.05, 0.03, 0.01))
        vert = [_FakeEdge(r, (*xy, 0.0), (*xy, 0.01)) for xy in c]
        faces = [_FakeFace(r, (0, 0, 1), [0, 0, 0.01, 0.1, 0.06, 0.01], top + [hole],
                           [_FakeLoop(r, top, True), _FakeLoop(r, [hole], False)])]
        for i in range(4):
            n = [(0, -1, 0), (1, 0, 0), (0, 1, 0), (-1, 0, 0)][i]
            faces.append(_FakeFace(r, n, [0, 0, 0, 0.1, 0.06, 0.01], [vert[i], vert[(i + 1) % 4]]))
        return faces


class FakeSw(Fake):
    def hole_sheet(self):
        ns = types.SimpleNamespace
        tables = []
        for cells in self.table_cells:
            tables.append(ns(Type=0, TotalRowCount=len(cells), TotalColumnCount=len(cells[0]),
                             GetAnnotation=lambda: ns(Visible=1, Layer=""), RowHidden=lambda r: False,
                             ColumnHidden=lambda c: False, DisplayedText2=lambda r, c, h, rows=cells: rows[r][c]))
        views = [ns(Name="Sheet1", GetTableAnnotations=lambda: tables, GetFirstNote=lambda: None)]
        heads = {}
        for owner, text, pos in self.note_positions:
            ann = ns(Visible=1, Layer="", GetPosition=lambda p=pos: p, IsDangling=lambda: False)
            heads[owner] = ns(GetText=lambda t=text: t, GetAnnotation=lambda a=ann: a,
                              GetNext=lambda n=heads.get(owner): n)
        for owner, note in heads.items():
            views.append(ns(Name=owner, GetTableAnnotations=lambda: (), GetFirstNote=lambda n=note: n))
        return views

    def __init__(self, typelib="auto"):
        # typelib: "auto"=按环境变量/固定位置找 JSON（没有则不核对）；None=不核对；或 Typelib 实例
        object.__setattr__(self, "typelib", sw_typelib.load() if typelib == "auto" else typelib)
        object.__setattr__(self, "calls", [])
        object.__setattr__(self, "sets", [])
        object.__setattr__(self, "material_name", "6061-T6 (SS)")
        object.__setattr__(self, "drawing_views", {})
        object.__setattr__(self, "drawing_properties", {})
        object.__setattr__(self, "drawing_paper", (420, 297))
        object.__setattr__(self, "drawing_scale", (1.0, 1.0))
        object.__setattr__(self, "template_first_angle", False)
        object.__setattr__(self, "drawing_first_angle", False)
        object.__setattr__(self, "paper_by_drawing", {})
        object.__setattr__(self, "part_sheets", {})
        object.__setattr__(self, "saved_bore_depths", {})
        object.__setattr__(self, "saved_tables", {})
        object.__setattr__(self, "note_positions", [])
        object.__setattr__(self, "table_cells", [])
        object.__setattr__(self, "active_view", None)
        object.__setattr__(self, "selection", [])
        object.__setattr__(self, "sketch_selection", [])
        object.__setattr__(self, "unsaved_components", [])
        object.__setattr__(self, "assembly_components", {})
        object.__setattr__(self, "selected_component", None)
        object.__setattr__(self, "ordinate_offset", 0.0)
        object.__setattr__(self, "hole_diameter", None)
        object.__setattr__(self, "active_3d_sketch", None)
        object.__setattr__(self, "part_datum_sketching", False)
        object.__setattr__(self, "datum_features", [])
        object.__setattr__(self, "pending_ref_axis", None)
        object.__setattr__(self, "datum_selections", {})
        super().__init__(self, "sw")

    def add_datum_feature(self, kind):
        index = len(self.datum_features)
        feature = types.SimpleNamespace(Name=kind, Visible=FakeConstants.swVisibilityStateHide,
                                        GetID=lambda: 100 + index, GetTypeName2=lambda: kind,
                                        GetFirstSubFeature=lambda: None, GetFirstDisplayDimension=lambda: None,
                                        GetErrorCode2=lambda: (0, False))
        feature.GetNextFeature = lambda: (self.datum_features[index + 1]
                                          if index + 1 < len(self.datum_features) else self.feature_chain())
        self.datum_features.append(feature)
        return feature

    def add_ordinate_dimensions(self, dim_type):
        view = self.active_view
        if view is None or not self.selection:
            return 3
        axis = 0 if dim_type == 3 else 1
        base = self.selection[0][0][axis]
        for index, (point, _) in enumerate(self.selection):
            measured = (point[axis] - base) / view.scale + (self.ordinate_offset if index else 0.0)
            dim = types.SimpleNamespace(FullName=f"D{len(view.dimensions) + 1}@{view.Name}", SystemValue=measured)
            ann = types.SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=lambda: [object()])
            view.dimensions.append(types.SimpleNamespace(Type2=7 + axis, GetDimension2=lambda _, dim=dim: dim,
                                                        GetAnnotation=lambda ann=ann: ann, ShowDimensionValue=True,
                                                        GetOverride=lambda: False))
        return 0

    def add_sketch_dimension(self, method):
        if method == "AddDiameterDimension2":
            [circle] = self.sketch_selection
            value = 2 * circle.radius
            object.__setattr__(self, "hole_diameter", value)
        else:
            origin, center = self.sketch_selection
            axis = "X" if method == "AddHorizontalDimension2" else "Y"
            value = abs(getattr(origin, axis) - getattr(center, axis))
        dim = types.SimpleNamespace(Name="D1", SystemValue=value, DrivenState=FakeConstants.swDimensionDriving)
        return types.SimpleNamespace(GetDimension2=lambda _: dim)

    def add_drawing_diameter(self):
        view = self.active_view
        text = {}

        def set_text(which, value):
            self.calls.append(("SetText", (which, value)))
            text[which] = value

        dim = types.SimpleNamespace(FullName=f"D{len(view.dimensions) + 1}@{view.Name}", SystemValue=self.hole_diameter)
        ann = types.SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=lambda: [object()])
        display = types.SimpleNamespace(Type2=FakeConstants.swDiameterDimension, GetDimension2=lambda _: dim,
                                        GetAnnotation=lambda: ann, ShowDimensionValue=True, GetOverride=lambda: False,
                                        SetBrokenLeader2=lambda *_: 0,
                                        SetText=set_text, GetText=lambda which: text.get(which, ""))
        view.dimensions.append(display)
        return display

    def add_drawing_length(self, method, position):
        view = self.active_view
        points = [point for point, _ in self.selection]
        delta = [abs(a - b) for a, b in zip(*points, strict=True)]
        value = {"AddHorizontalDimension2": delta[0], "AddVerticalDimension2": delta[1]}.get(method, math.hypot(*delta))
        dim = Fake(self, "drawing_dimension")
        object.__setattr__(dim, "FullName", f"D{len(view.dimensions) + 1}@{view.Name}@doc")
        object.__setattr__(dim, "SystemValue", value / view.scale)
        ann = types.SimpleNamespace(Visible=1, Layer="", IsDangling=lambda: False, GetAttachedEntities3=lambda: [object(), object()])
        display = Fake(self, "display_dimension")
        text = {}
        data = types.SimpleNamespace(GetTextCount=lambda: 1, GetTextAtIndex=lambda _: f"{dim.SystemValue * 1000:g}",
                                     GetTextPositionAtIndex=lambda _: position, GetTextAngleAtIndex=lambda _: 0.,
                                     GetTextHeightAtIndex=lambda _: .0035)

        def set_text(which, value):
            self.calls.append(("SetText", (which, value)))
            text[which] = value

        for name, member in {"Type2": 2, "GetDimension2": lambda _: dim, "GetAnnotation": lambda: ann,
                             "ShowDimensionValue": True, "GetOverride": lambda: False,
                             "SetText": set_text, "GetText": lambda which: text.get(which, ""),
                             "GetDisplayData": lambda: data}.items():
            object.__setattr__(display, name, member)
        view.dimensions.append(display)
        return display

    @staticmethod
    def print_bore_depths(path, encoded, views):
        from contextlib import closing

        from pypdfium2 import PdfDocument

        from cadmcp.pdf_delivery import MM_PER_POINT
        from fake_pdf import add_pdf_balloon_text

        with closing(PdfDocument(path.read_bytes())) as document, closing(document[0]) as page:
            for record in json.loads(encoded):
                display, = (d for d in views[record["view"]].dimensions
                            if d.GetDimension2(0).FullName == f"{record['id']}@doc")
                data = display.GetDisplayData()
                text = data.GetTextAtIndex(0)
                x, y = (v * 1000 for v in data.GetTextPositionAtIndex(0))
                add_pdf_balloon_text(page, text, (x + len(text) * 8 * .28 * MM_PER_POINT, y + 8 * .34 * MM_PER_POINT))
            page.gen_content()
            document.save(path)

    def feature_chain(self):
        return _Chain(self, 5, 0)

    def view_chain(self):
        return _Chain(self, 3, 0)

    def GetDocuments(self):
        return ()


class FakeConstants:
    swCustomInfoAddResult_AddedOrChanged = 0
    swVisibilityStateHide = 1
    swObjectSame = 1
    swTableAnnotation_General = 0
    swAnnotationVisible = 1
    swTableAnnotation_BillOfMaterials = 2
    swDimensionTextPrefix = 1
    swDimensionTextSuffix = 2
    swHorizontalOrdinate = 3
    swVerticalOrdinate = 2
    swCreateOrdDimErr_Success = 0
    swHorOrdinateDimension = 7
    swVertOrdinateDimension = 8
    swSelEDGES = 1
    swSelVERTICES = 3
    swSelEXTSKETCHSEGS = 24
    swSketchLINE = 0
    swDimensionDriving = 2
    swFullyConstrained = 3
    swDiameterDimension = 6
    swBreakLineVertical = 2
    swBreakLine_Curve = 3
    swMM = 0
    swCM = 1
    swMETER = 2
    swINCHES = 3
    swFEET = 4
    swSFBasic = 0
    swSFDont_Machine = 2
    swSFSymbolMaterialRemovalAllowance = 1
    swSFSymbolMaximumRoughness = 5
    swSFSymbolRoughnessValue1 = 8

    def __getattr__(self, name):
        return (hash(name) & 0xFFFF) | 1


def install_fake_win32() -> None:
    """注入假 pythoncom / win32com 模块（非 Windows 平台）。"""
    if "pythoncom" in sys.modules and not getattr(sys.modules["pythoncom"], "_fake", False):
        return
    pc = types.ModuleType("pythoncom")
    pc._fake = True
    for k in ("VT_DISPATCH", "VT_ARRAY", "VT_R8", "VT_BSTR", "VT_I4", "VT_BOOL", "VT_EMPTY", "VT_UI1"):
        setattr(pc, k, 1)
    pc.CoInitialize = pc.CoUninitialize = lambda *a: None  # 真模块有；serve_on_worker 会调用
    w = types.ModuleType("win32com")
    wc = types.ModuleType("win32com.client")
    wc.VARIANT = lambda vt, value: value
    wc.Dispatch = lambda *a: FakeSw()
    wc.CastTo = lambda obj, iface: obj
    w.client = wc
    sys.modules.update({"pythoncom": pc, "win32com": w, "win32com.client": wc})
