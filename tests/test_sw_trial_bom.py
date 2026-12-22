"""Pinned trial columns use measured aliases, never synthetic filename defaults."""
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from cadmcp.adapters.solidworks.bom import bom_column_field
from cadmcp.adapters.solidworks.compile import BOM_COLUMNS, compile_model_drawing
from cadmcp.adapters.solidworks.executor import OpFailed, SwExecutor
from cadmcp.adapters.solidworks.trial_bom import verify_headers, verify_table
from cadmcp.changeset import _sha256
from cadmcp.detailing import plan_assembly_drawing
from cadmcp.ir import AssemblySpec, DrawingSpec
from cadmcp.ir.assembly_resolve import SourceInfo, resolve_assembly
from cadmcp.ir.resolve import Box, ResolvedRef


def recipe(tmp_path):
    components = []
    for i, name in enumerate(("First", "Second")):
        path = tmp_path / (name + ".SLDPRT")
        path.write_bytes(name.encode())
        components.append(dict(id=name, source="file:" + path.name,
                               expected_native=dict(sha256=_sha256(path), configuration="Used"),
                               place=dict(mode="fixed", offset=[i * 30, 0, 0])))
    spec = AssemblySpec(name="Unit", part_no="Unit", title="Assembly", components=components)

    def part(source):
        name = Path(source[5:]).stem
        return SourceInfo(source, "native_part", name + "-1", name, "Steel", .1, Box(-5, 5, -6, 6, 0, 8),
                          {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0, 0, 0))},
                          native_configuration="Used")

    assembly = resolve_assembly(spec, part)
    plan = plan_assembly_drawing(DrawingSpec(model=spec.name, sheet="A3", sections="none",
                                            dimensions="none", balloons=False), assembly)
    ops = compile_model_drawing(plan, tmp_path / "Unit.SLDASM", assembly, {}, "cut")
    table, = [op.args for op in ops if op.op == "bom_table"]
    return table


def component(path, configuration, props):
    def manager(cfg):
        values = props if cfg == configuration else {"PartNo": "file-default"}
        return NS(GetNames=lambda: tuple(values), Get6=lambda k, _: (2, values[k], values[k], True, False))

    doc = NS(GetSaveFlag=lambda: False, GetPathName=lambda: str(path), Extension=NS(CustomPropertyManager=manager))
    return NS(GetModelDoc2=lambda: doc, GetPathName=lambda: str(path), ReferencedConfiguration=configuration,
              props=props)


class Table:
    ColumnCount = 6

    def __init__(self, parts, refuse_reset=False):
        self.parts = parts
        self.refuse_reset = refuse_reset
        self.RowCount = self.TotalRowCount = len(parts) + 1
        self.kinds, self.props, self.headers, self.writes = {}, {}, {}, {}

    def GetComponents2(self, r, cfg):
        assert cfg == "Main"
        return [self.parts[r]]

    def DisplayedText2(self, r, c, hidden):
        if r == len(self.parts):
            return self.headers[c]
        if c == 0:
            return str(len(self.parts) - r)
        if c == 3:
            return "1"
        if self.kinds[c] == 204:
            return self.parts[r].props.get(self.props[c], "")
        return self.writes.get((r, c), "")

    def Text2(self, r, c, hidden):
        return self.writes[r, c]

    def set_cell(self, table, r, c, value, include_hidden):
        assert table is self and include_hidden and not self.props[c] and self.kinds[c] == 0
        self.writes[r, c] = value

    def SetColumnType3(self, i, kind, hidden, prop):
        if not (self.refuse_reset and kind == 0):
            self.kinds[i], self.props[i] = kind, prop

    def SetColumnTitle2(self, i, title, hidden):
        self.headers[i] = title

    def GetColumnType(self, i):
        return self.kinds.get(i, 0)

    def GetColumnType2(self, i, hidden):
        return self.kinds[i]

    def GetColumnCustomProperty(self, i):
        return self.props[i]

    def RowHidden(self, i):
        return False

    def ColumnHidden(self, i):
        return False

    def SetHeader(self, *args):
        pass

    def GetHeaderStyle(self):
        return 2

    def GetHeaderCount(self):
        return 1


def executor(table, view):
    ex = SwExecutor.__new__(SwExecutor)
    ex.readback, ex.templates, ex.gb_sheet_format = {}, {}, False
    ex.c = NS(swBomType_TopLevelOnly=2, swBOMConfigurationAnchor_BottomRight=3, swNumberingType_Detailed=2)
    ex.views = {view: NS(Name="Front", ReferencedConfiguration="Main", InsertBomTable4=lambda *_: table)}
    ex.model = NS(ActivateView=lambda _: None)
    ex._qi = lambda obj, _: obj
    ex._set_cell = table.set_cell
    return ex


def fixture(tmp_path, *, mixed=False, refuse_reset=False):
    args = dict(recipe(tmp_path), bottom_right=None)
    parts = []
    for i, row in enumerate(reversed(args["rows"])):
        source = row["pinned_source"]
        props = {"图号": row["part_no"], "名称": row["title"], "材料": row["material"]}
        if i == 0 and mixed:
            props["Part Number"] = props.pop("图号")
        parts.append(component(source["file"], source["configuration"], props))
    table = Table(parts, refuse_reset)
    return executor(table, args["view"]), table, args


@pytest.mark.parametrize("mixed", [False, True])
def test_custom_properties_follow_actual_part_configuration(tmp_path, mixed):
    ex, table, args = fixture(tmp_path, mixed=mixed)
    table.parts[0].props["Description"] = "NOT SPECIFIED"
    ex.op_bom_table(**args)
    binding = ex.readback["trial_bom_binding"]
    verify_table(ex, table, table, "Main", binding)
    assert table.props[2] == "名称" and table.props[4] == "材料"
    assert {row[1] for row in ex.readback["bom_rows"]} == {"First-1", "Second-1"}
    assert [prop for _, prop in BOM_COLUMNS if prop] == ["PartNo", "Description", "Material"]
    if not mixed:
        assert table.props[1] == "图号" and not table.writes
        return
    assert table.headers[1] == "代号(快照)" and bom_column_field(table.headers[1]) == "part_no"
    assert binding["columns"]["part_no"]["auto_updates"] is False
    assert set(table.writes) == {(0, 1), (1, 1)}
    header = dict(header=True, field="part_no", printed=table.headers[1], expected=table.headers[1], status="verified")
    checks = [dict(content=dict(cells=[header]))]
    verify_headers(checks, binding)
    header["printed"] = "代号"
    with pytest.raises(OpFailed, match="snapshot label"):
        verify_headers(checks, binding)


@pytest.mark.parametrize("fault", ["dirty", "changed", "config", "missing", "stale", "placeholder",
                                   "unknown", "linked_column", "foreign_member"])
def test_unverified_or_unbound_sources_never_feed_snapshot_cells(tmp_path, fault):
    ex, table, args = fixture(tmp_path, mixed=True, refuse_reset=fault == "linked_column")
    comp = table.parts[0]
    if fault == "dirty":
        comp.GetModelDoc2().GetSaveFlag = lambda: True
    if fault == "changed":
        Path(comp.GetPathName()).write_bytes(b"new")
    if fault == "config":
        comp.ReferencedConfiguration = "Other"
    if fault == "missing":
        comp.props.pop("Part Number")
    if fault == "stale":
        comp.props["Part Number"] = "other"
    if fault in ("placeholder", "unknown"):
        value = "NOT SPECIFIED" if fault == "placeholder" else "材质 <未指定>"
        args["rows"][1]["material"] = comp.props["材料"] = value
    if fault == "foreign_member":
        comp.GetModelDoc2().GetPathName = table.parts[1].GetPathName
    with pytest.raises(OpFailed, match="trial BOM"):
        ex.op_bom_table(**args)
    assert not table.writes


@pytest.mark.parametrize("fault", ["source", "text", "relinked", "header", "alias"])
def test_saved_table_requires_the_same_driver_and_snapshot(tmp_path, fault):
    ex, table, args = fixture(tmp_path, mixed=True)
    ex.op_bom_table(**args)
    if fault == "source":
        table.parts[0].props["Part Number"] = "other"
    if fault == "text":
        table.writes[0, 1] = "other"
    if fault == "relinked":
        table.kinds[1] = 204
    if fault == "header":
        table.headers[1] = "代号"
    if fault == "alias":
        table.props[4] = "Material"
    with pytest.raises(OpFailed, match="trial BOM"):
        verify_table(ex, table, table, "Main", ex.readback["trial_bom_binding"])
