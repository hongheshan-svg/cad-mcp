"""Read the SolidWorks component hierarchy in its referenced configurations."""
from collections import Counter
from pathlib import Path
from math import isfinite

from ...errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, CadError
from ...native_bom import (BOM_PROPERTIES, DrawingBomRow, NativeBomOccurrence, bind_drawing_balloons,
                           check_reference, drawing_number, property_key)
from .executor import OpFailed


_BOM_COLUMN_FIELDS = {
    "序号": "item", "item": "item", "itemno": "item", "代号": "part_no", "图号": "part_no",
    "partnumber": "part_no", "partno": "part_no", "图号/名称": "combined_label",
    "数量": "qty", "qty": "qty", "quantity": "qty", "名称": "title", "description": "title",
    "材料": "material", "material": "material",
    "代号(快照)": "part_no", "名称(快照)": "title", "材料(快照)": "material",
}


def bom_column_field(title: str) -> str | None:
    return _BOM_COLUMN_FIELDS.get("".join(title.casefold().split()).rstrip("."))


def unspecified(value):
    return "".join(value.casefold().split()) in {"", "notspecified", "unspecified", "unknown", "材质<未指定>", "未指定"}


def _properties(doc, configuration):
    properties = {}
    for scope in ("", configuration):
        manager = doc.Extension.CustomPropertyManager(scope)
        selected = {}
        for name in manager.GetNames() or ():
            key = property_key(name)
            if key not in BOM_PROPERTIES:
                continue
            _, raw, value, evaluated, linked = manager.Get6(name, True)
            if key == "description" and value.strip(' \t"“”') in {"图样名称", "图纸名称"}:
                continue
            # Generated drawings bind the canonical property names. Template
            # aliases should not replace them within the same property scope.
            canonical = name.casefold().replace("_", "").replace(" ", "") == key
            # Supplier placeholders must not mask an actual name or material
            # available under another alias in the same configuration.
            known = not unspecified(value) if key in {"partno", "description", "material"} else bool(value.strip())
            priority = known, bool(value.strip()), canonical
            if key not in selected or priority >= selected[key][0]:
                selected[key] = priority, name, raw, value, evaluated, linked
        for key, (_, name, raw, value, evaluated, linked) in selected.items():
            if not evaluated and (linked or raw != value or raw.startswith(('"', "$"))):
                raise OpFailed(f"unresolved SolidWorks property {name!r} in {configuration}")
            properties[key] = (name, value)
    return properties


def _metadata(doc, configuration):
    properties = {key: value for key, (_, value) in _properties(doc, configuration).items()}
    mass = None
    if doc.ConfigurationManager.ActiveConfiguration.Name == configuration:
        value = doc.Extension.CreateMassProperty().Mass
        if isfinite(value) and value >= 0:
            mass = float(value)
    return properties, mass


def read(ex, path, references):
    _, unresolved = ex.native_references(active_only=True, top_level_only=False)
    if unresolved:
        raise OpFailed(f"unresolved SolidWorks components: {unresolved}")
    metadata = {}
    config = ex.model.ConfigurationManager.ActiveConfiguration.Name
    suppressed = ex._k("swComponentSuppressed", 0)
    specify = ex._k("swSpecifyConfiguration", 3)

    def children(owner, parent_configuration, components, depth):
        if depth > 20:
            raise OpFailed(f"assembly nested deeper than 20 at {owner}")
        for component in components or ():
            component = ex._qi(component, "Component2")
            if component.GetSuppression2() == suppressed:
                continue
            instance = str(component.Name2)
            configurations = ex.win32.VARIANT(ex.pythoncom.VT_ARRAY | ex.pythoncom.VT_BSTR, (parent_configuration,))
            exclusion = component.GetExcludeFromBOM2(specify, configurations)
            if not isinstance(exclusion, (tuple, list)) or len(exclusion) != 1 or type(exclusion[0]) is not bool:
                raise OpFailed(f"SolidWorks did not report BOM inclusion for {instance}")
            if exclusion[0]:
                continue
            doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
            filename = doc.GetPathName() if doc is not None else ""
            if not filename or not Path(filename).is_absolute():
                raise OpFailed(f"SolidWorks component {instance} has no saved file")
            file = Path(filename).resolve()
            check_reference(owner, file, references)
            configuration = component.ReferencedConfiguration
            if not instance or not configuration:
                raise OpFailed(f"SolidWorks component {file.name} has no occurrence or configuration")
            kind = {".sldprt": "part", ".sldasm": "assembly"}.get(file.suffix.casefold())
            if kind is None:
                raise OpFailed(f"unsupported SolidWorks BOM component {file}")
            if (key := (file, configuration)) not in metadata:
                metadata[key] = _metadata(doc, configuration)
            props, mass = metadata[key]
            nested = tuple(children(file, configuration, component.GetChildren(), depth + 1)) if kind == "assembly" else ()
            yield NativeBomOccurrence(file, kind, instance, configuration, props, mass, nested)

    props, mass = _metadata(ex.model, config)
    assembly = ex._qi(ex.model, "AssemblyDoc")
    return NativeBomOccurrence(path, "assembly", path.stem, config, props, mass,
                               tuple(children(path, config, assembly.GetComponents(True), 1)))


def read_drawing(ex, assembly: Path, configuration: str, *, check_target=None) -> list[DrawingBomRow]:
    from .plate_drawing import visible_bom_balloons

    sheets = ex._qi(ex.model, "DrawingDoc").GetViews() or ()
    rows = _drawing_rows(ex, assembly, configuration, sheets)
    return bind_drawing_balloons(rows, (b for sheet in sheets for b in visible_bom_balloons(ex, sheet, check_target)))


def _drawing_rows(ex, assembly, configuration, sheets):
    tables = [table for sheet in sheets for view in sheet for table in view.GetTableAnnotations() or ()
              if table.Type == ex._k("swTableAnnotation_BillOfMaterials", 2)
              and ex._native_annotation_visible(table.GetAnnotation())]
    if len(tables) != 1:
        raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks drawing requires one visible native BOM table")
    table = ex._qi(tables[0], "ITableAnnotation")
    specific = ex._qi(tables[0], "IBomTableAnnotation")
    if binding := getattr(ex, "readback", {}).get("trial_bom_binding"):
        from .trial_bom import verify_table

        verify_table(ex, table, specific, configuration, binding)
    feature = specific.BomFeature
    if feature.TableType != ex._k("swBomType_TopLevelOnly", 2) or feature.GetConfigurationCount(True) != 1:
        raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks comparison requires a top-level BOM with one visible configuration")
    model = Path(str(feature.GetReferencedModelName()).replace("\\", "/"))
    if ((model.is_absolute() and model.resolve() != assembly)
            or model.name.casefold() not in {assembly.name.casefold(), assembly.stem.casefold()}):
        raise CadError(CHECKS_NOT_PASSED, "SolidWorks BOM table refers to another assembly")

    style, count = table.GetHeaderStyle(), table.GetHeaderCount()
    if style not in (1, 2) or count != 1 or table.TotalRowCount < 2:
        raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks BOM requires a single visible header row")
    header = 0 if style == 1 else table.TotalRowCount - 1
    columns = {}
    for index in range(table.TotalColumnCount):
        if table.ColumnHidden(index):
            continue
        field = bom_column_field(str(table.DisplayedText2(header, index, False)))
        if field:
            if field in columns:
                raise CadError(CAPABILITY_UNSUPPORTED, f"SolidWorks BOM has multiple visible {field} columns")
            columns[field] = index
    if (table.RowHidden(header) or not {"item", "qty"} <= columns.keys()
            or not {"part_no", "combined_label"} & columns.keys()):
        raise CadError(CAPABILITY_UNSUPPORTED, "SolidWorks BOM requires visible item, part number and quantity columns")

    rows = []
    for index in range(table.TotalRowCount):
        if index == header or table.RowHidden(index):
            continue
        cells = {key: str(table.DisplayedText2(index, col, False)).strip() for key, col in columns.items()}
        sources, names = set(), []
        for comp in specific.GetComponents2(index, configuration) or ():
            comp = ex._qi(comp, "Component2")
            doc = ex._qi(comp.GetModelDoc2(), "ModelDoc2")
            filename = Path(doc.GetPathName()) if doc is not None else None
            if filename is None or not filename.is_absolute() or not comp.ReferencedConfiguration or not comp.Name2:
                raise CadError(CHECKS_NOT_PASSED, f"SolidWorks BOM row {index + 1} uses an unresolved component")
            sources.add((filename.resolve(), comp.ReferencedConfiguration))
            names.append(str(comp.Name2))
        if len(sources) != 1:
            raise CadError(CHECKS_NOT_PASSED, f"SolidWorks BOM row {index + 1} does not identify one source in {configuration}")
        file, config = sources.pop()
        rows.append(DrawingBomRow(drawing_number(cells["item"]), cells.get("part_no", ""), drawing_number(cells["qty"]),
                                  file, config, tuple(names), cells.get("title"), cells.get("material"),
                                  displayed_label=cells.get("combined_label")))
    return rows


def read_snapshot(ex, assembly: Path, model, configuration: str) -> list[DrawingBomRow]:
    """Strictly reconcile a fixed assembly of individual parts with its top-level trial BOM."""
    from .bom_balloon_repair import _balloons, _read_balloon

    drawing = ex._qi(ex.model, "DrawingDoc")
    sheets = drawing.GetViews() or ()
    if len(sheets) != 1 or len(sheets[0]) < 2:
        raise OpFailed("expected one snapshot sheet with assembly views")
    if model.ConfigurationManager.ActiveConfiguration.Name != configuration:
        raise OpFailed("opening the drawing switched the saved assembly configuration")
    for view in sheets[0][1:]:
        base = view
        for _ in range(16):
            if base is None or base.ReferencedDocument is not None:
                break
            base = base.GetBaseView()
        if base is None or base.ReferencedDocument is None:
            raise OpFailed(f"snapshot view {view.Name} has no resolved assembly")
        referenced = ex._qi(base.ReferencedDocument, "ModelDoc2")
        if (referenced is None or Path(referenced.GetPathName()).resolve() != assembly
                or referenced.ConfigurationManager.ActiveConfiguration.Name != configuration
                or (view.ReferencedConfiguration or base.ReferencedConfiguration) != configuration):
            raise OpFailed(f"snapshot view {view.Name} uses a different assembly or configuration")

    members = {}
    values = {}
    for raw in ex._qi(model, "AssemblyDoc").GetComponents(True) or ():
        component = ex._qi(raw, "Component2")
        name, cfg = component.Name2, component.ReferencedConfiguration
        doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
        path = Path(component.GetPathName())
        if (not name or name in members or not cfg or component.IsSuppressed() is not False or not component.IsFixed()
                or not path.is_absolute() or path.suffix.lower() != ".sldprt" or path.resolve().parent != assembly.parent
                or doc is None or doc.GetSaveFlag() or Path(doc.GetPathName()).resolve() != path.resolve()):
            raise OpFailed(f"unverified fixed snapshot component {name}")
        source = path.resolve(), cfg
        if source not in values:
            props = _properties(doc, cfg)
            values[source] = tuple(props.get(k, ("", ""))[1].strip() for k in ("partno", "description", "material"))
        members[name] = source, tuple(component.Transform2.ArrayData)

    rows = _drawing_rows(ex, assembly, configuration, sheets)
    if (not rows or len({r.item for r in rows}) != len(rows) or len({r.part_no for r in rows}) != len(rows)
            or Counter(name for row in rows for name in row.occurrences) != Counter(members.keys())):
        raise OpFailed("snapshot BOM requires unique items and complete fixed assembly membership")
    by_item = {str(row.item): row for row in rows}
    for row in rows:
        source = row.file, row.configuration
        if row.qty != len(row.occurrences) or any(members[name][0] != source for name in row.occurrences):
            raise OpFailed(f"snapshot BOM item {row.item} differs in quantity or native source")
        if any(unspecified(v) for v in values[source]) or values[source] != (row.part_no, row.title, row.material):
            raise OpFailed(f"snapshot BOM item {row.item} differs from the native part properties")

    balloons = []
    for _, key, entry in _balloons(ex, drawing):
        _, owner, info = _read_balloon(ex, key, entry)
        item, name = info["item"], info["instance"]
        row = by_item.get(item)
        if (row is None or name not in row.occurrences or info["configuration"] != row.configuration
                or not Path(info["reference"]).is_absolute() or Path(info["reference"]).resolve() != row.file
                or not ex._matches_assembly_transform(owner, members[name][1])):
            raise OpFailed(f"snapshot BOM balloon {item} is attached outside its saved row or placement")
        balloons.append(dict(view=key[1], item=item, occurrences=[name]))
    if Counter(b["item"] for b in balloons) != Counter(by_item.keys()):
        raise OpFailed("snapshot BOM requires one visible attached balloon per item")
    return bind_drawing_balloons(rows, balloons)


def parts_only_members(ex, raw):
    """Read displayed counts and native row membership for a parts-only table."""
    specific = ex._qi(raw, "BomTableAnnotation")
    feature = ex._qi(getattr(specific, "BomFeature", None), "BomFeature")
    if feature is None or getattr(feature, "TableType", None) != ex._k("swBomType_PartsOnly", 1):
        return None
    table = ex._qi(raw, "TableAnnotation")
    style, count = table.GetHeaderStyle(), table.GetHeaderCount()
    cfg = feature.Configuration
    if style not in (1, 2) or count != 1 or not cfg:
        raise OpFailed("parts-only BOM review requires one header and a named configuration")
    header = 0 if style == 1 else table.TotalRowCount - 1
    aliases = {"序号": "item", "item": "item", "itemno": "item", "数量": "quantity", "qty": "quantity",
               "quantity": "quantity", "sw-文件名称(filename)": "label", "filename": "label", "名称": "label",
               "partnumber": "label", "图号": "label", "代号": "label"}
    columns = {}
    for index in range(table.TotalColumnCount):
        if table.ColumnHidden(index):
            continue
        title = "".join(str(table.DisplayedText2(header, index, False)).casefold().split()).rstrip(".")
        if key := aliases.get(title):
            columns.setdefault(key, index)
    if not {"item", "quantity"} <= columns.keys():
        raise OpFailed("parts-only BOM review requires visible item and quantity columns")

    numbers = {}
    rows = []
    suppressed = ex._k("swComponentSuppressed", 0)
    for row in range(table.TotalRowCount):
        if row == header or table.RowHidden(row):
            continue
        cells = {key: str(table.DisplayedText2(row, col, False)).strip() for key, col in columns.items()}
        members = []
        for item in specific.GetComponents2(row, cfg) or ():
            component = ex._qi(item, "Component2")
            file = component.GetPathName()
            config = component.ReferencedConfiguration
            active = component.GetSuppression2() != suppressed
            key = (file, config)
            if active and key not in numbers:
                doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
                numbers[key] = _part_number(doc, config) if doc is not None else ""
            visibility = getattr(component, "Visible", ex._k("swComponentUnknown", -1))
            members.append({"file": file, "configuration": config, "instance": str(component.Name2),
                            "active": active, "part_no": numbers.get(key, ""),
                            "model_hidden": {ex._k("swComponentHidden", 0): True,
                                             ex._k("swComponentVisible", 1): False}.get(visibility)})
        cells.setdefault("label", Path(members[0]["file"]).stem if members else "")
        rows.append({**cells, "members": members})
    return {"configuration": cfg, "rows": rows, "feature": str(feature.GetFeature().Name)}


def _part_number(doc, configuration) -> str:
    for scope in (configuration, ""):
        manager = doc.Extension.CustomPropertyManager(scope)
        values = {str(manager.Get6(name, True)[2] or "").strip() for name in manager.GetNames() or ()
                  if property_key(name) == "partno"}
        values.discard("")
        if len(values) > 1:
            raise OpFailed(f"conflicting part number properties in {doc.GetPathName()} [{scope}]")
        if values:
            return values.pop()
    return ""
