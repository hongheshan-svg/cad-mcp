"""Creo 修改现有模型：用假 creopyson Client 跑 inspect → 改尺寸 → 压缩 → 再生 → 保存（任意平台）。

假 Client 的方法名与参数名与 creopyson 0.7.x 真实 API 一致（见 FakeCreoClient 中的签名）；
调用都记录在 calls 里，用来核对"改完才保存、失败不保存"等时序。
"""
import ast
import copy
import json
import sys
import types
from hashlib import sha256
from pathlib import Path

import pytest
from fake_pdf import drawing_pdf_bytes, drawing_pdf_pages

from cadmcp.adapters.creo.adapter import CreoAdapter
from cadmcp.adapters.creo.edit import CreoEditor
from cadmcp.adapters.creo.files import document_name
from cadmcp.adapters.creo.toolkit import ToolkitError
from cadmcp.errors import CAPABILITY_UNSUPPORTED, CadError
from cadmcp.gateway.service import CadService, Target
from release_checks import check_assemblies

# 模型单位 inch：平台 mm 与 Creo 内部值要换算
PART = {
    "length_units": "inch", "mass_units": "lbm", "mass": 2.0, "material": "STEEL",
    "dims": {"d1": 1.0, "d2": 2.0, "d3": 30.0, "rd9": 5.0},  # d3 角度；rd9 参考尺寸
    "dim_types": {"d3": "angular"},
    "features": [{"name": "EXT1", "feat_id": 1, "feat_type": "PROTRUSION", "status": "ACTIVE"},
                 {"name": "HOLE1", "feat_id": 2, "feat_type": "HOLE", "status": "ACTIVE"}],
    "params": [{"name": "PITCH", "type": "DOUBLE", "value": 80.0},
               {"name": "PARTNO", "type": "STRING", "value": "P-001"}],
    "relations": ["/* 注释 */", "d2 = d1*2"],
}
ASM = {"length_units": "mm", "mass_units": "kg", "mass": 1.5, "dims": {}, "features": [], "params": [],
       "components": ["bracket.prt", "screw.prt"]}
DRW = {"models": ["bracket.prt"], "dims": {}, "features": [], "params": []}


class FakeCreoClient:
    """内存里的 CREOSON：disk 是已保存状态，session 是会话中（可能含未保存修改）的模型。"""

    def __init__(self, fail_regen: bool = False):
        self.disk = {"bracket.prt": copy.deepcopy(PART), "line.asm": copy.deepcopy(ASM),
                     "bracket.drw": copy.deepcopy(DRW)}
        self.session: dict[str, dict] = {}
        self.resident: dict[str, Path] = {}
        self.calls: list[tuple] = []
        self.fail_regen = fail_regen
        self.cwd = Path.cwd()
        self.retrieval_errors: set[str] = set()

    def _rec(self, fn, **kw):
        self.calls.append((fn, kw))

    def _m(self, file_):
        return self.session[file_]

    def creo_cd(self, dirname):
        self._rec("creo_cd", dirname=dirname)
        self.cwd = Path(dirname)

    def creo_pwd(self):
        return str(self.cwd)

    def file_open(self, file_, dirname=None, generic=None, display=None, activate=None, new_window=None,
                  regen_force=None):
        self._rec("file_open", file_=file_, display=display, activate=activate)
        logical = document_name(file_)
        self.session.setdefault(logical, copy.deepcopy(self.disk[logical]))
        self.resident.setdefault(logical, Path(dirname or ".") / file_)
        return {"files": [file_]}

    def file_exists(self, file_):
        return file_ in self.session

    def file_open_errors(self, file_=None):
        return file_ in self.retrieval_errors

    def file_list(self, file_=None):
        return list(self.session)

    def file_get_fileinfo(self, file_):
        path = self.resident[file_]
        iteration = path.suffix[1:] if path.suffix[1:].isdigit() else 0
        return {"dirname": str(path.parent.resolve()), "file": file_, "revision": iteration}

    def file_display(self, file_, activate=None):
        self._rec("file_display", file_=file_, activate=activate)

    def file_get_length_units(self, file_=None):
        return self._m(file_).get("length_units", "mm")

    def file_get_mass_units(self, file_=None):
        return self._m(file_).get("mass_units", "kg")

    def feature_list(self, file_=None, name=None, status=None, type_=None, paths=None, no_datum=None,
                     inc_unnamed=None, no_comp=None):
        return copy.deepcopy(self._m(file_)["features"])

    def dimension_list_detail(self, name=None, file_=None, dim_type=None, encoded=None, select=False):
        m = self._m(file_)
        return [{"name": k, "value": v, "dwg_dim": False, "dim_type": m.get("dim_types", {}).get(k, "linear")}
                for k, v in m["dims"].items()]

    def dimension_list(self, name=None, file_=None, dim_type=None, encoded=None, select=False):
        return [{"name": k, "value": v, "dwg_dim": False} for k, v in self._m(file_)["dims"].items()]

    def dimension_set(self, name, value, file_=None, encoded=None):
        self._rec("dimension_set", name=name, value=value, file_=file_)
        self._m(file_)["dims"][name] = value

    def parameter_list(self, name=None, file_=None, encoded=None, value=None):
        return copy.deepcopy(self._m(file_)["params"])

    def parameter_set(self, name, value=None, file_=None, type_=None, encoded=None, designate=None,
                      description=None, no_create=None):
        self._rec("parameter_set", name=name, value=value, file_=file_, type_=type_, no_create=no_create)
        for p in self._m(file_)["params"]:
            if p["name"] == name:
                p["value"] = value
                return
        if no_create:
            raise Warning(f"parameter {name} not found")
        self._m(file_)["params"].append({"name": name, "type": type_ or "STRING", "value": value})

    def file_relations_get(self, file_=None):
        return self._m(file_).get("relations", [])

    def file_massprops(self, file_=None):
        m = self._m(file_)
        return {"mass": m["mass"] * (1 + m["dims"].get("d1", 1.0) / 100)}  # 质量随 d1 微变，验证 after 重读

    def file_get_cur_material(self, file_=None):
        return self._m(file_).get("material")

    def file_set_cur_material(self, material, file_=None):
        self._rec("file_set_cur_material", material=material, file_=file_)
        self._m(file_)["material"] = material

    def bom_get_paths(self, file_=None, paths=None, skeletons=None, top_level=None, get_transforms=None,
                      exclude_inactive=None, get_simpreps=None):
        kids = [{"file": f, "seq_path": f"root.{i + 1}"} for i, f in enumerate(self._m(file_).get("components", []))]
        return {"file": file_, "children": {"file": file_, "seq_path": "root", "children": kids}}

    def drawing_list_models(self, model=None, drawing=None):
        return self._m(drawing)["models"]

    def feature_suppress(self, file_=None, name=None, status=None, type_=None, clip=None, with_children=None):
        self._rec("feature_suppress", file_=file_, name=name)
        self._set_status(file_, name, "SUPPRESSED")

    def feature_resume(self, file_=None, name=None, status=None, type_=None, with_children=None):
        self._rec("feature_resume", file_=file_, name=name)
        self._set_status(file_, name, "ACTIVE")

    def _set_status(self, file_, name, status):
        for f in self._m(file_)["features"]:
            if f["name"] == name:
                f["status"] = status
                return
        raise Warning(f"feature {name} not found")

    def file_regenerate(self, file_=None, display=None):
        self._rec("file_regenerate", file_=file_)
        if self.fail_regen:
            raise Warning("Regeneration failed: feature EXT1")

    def drawing_regenerate(self, drawing=None):
        self._rec("drawing_regenerate", drawing=drawing)

    def drawing_get_num_sheets(self, drawing=None):
        return self.session[drawing].get("sheets", 1)

    def interface_export_pdf(self, file_=None, dirname=None, filename=None):
        self._rec("interface_export_pdf", file_=file_)
        (Path(dirname) / filename).write_bytes(drawing_pdf_bytes(title=self.resident[file_].name))

    def file_save(self, file_=None):
        self._rec("file_save", file_=file_)
        self.disk[file_] = copy.deepcopy(self.session[file_])
        path = self.resident[file_]
        if path.name != file_:
            path = path.with_suffix(f".{int(path.suffix[1:]) + 1}")
            self.resident[file_] = path
        path.write_text(repr(self.disk[file_]), encoding="utf-8")

    def file_erase(self, file_=None, erase_children=None):
        self._rec("file_erase", file_=file_)
        if file_:
            self.session.pop(file_, None)
            self.resident.pop(file_, None)
        else:
            self.session.clear()
            self.resident.clear()


def make_adapter(client: FakeCreoClient) -> CreoAdapter:
    ad = CreoAdapter.__new__(CreoAdapter)
    ad.version, ad.c = "10.0", client
    ad.ext = {"part": ".prt", "assembly": ".asm", "drawing": ".drw"}
    ad.start_part = ad.udf_dir = ad.library_root = ""
    ad.editor = CreoEditor(client)
    return ad


@pytest.fixture
def creo(tmp_path):
    client = FakeCreoClient()
    for filename in client.disk:
        (tmp_path / filename).write_text("Creo test file", encoding="utf-8")
    return make_adapter(client), client, tmp_path


def names(client):
    return [c[0] for c in client.calls]


def test_inspect_structure_and_units(creo):
    ad, client, tmp = creo
    info = ad.inspect(tmp / "bracket.prt")
    dims = {d["name"]: d for d in info["dimensions"]}
    assert dims["d1"]["value"] == pytest.approx(25.4) and dims["d1"]["unit"] == "mm"   # inch → mm
    assert dims["d3"] == {"name": "d3", "value": 30.0, "unit": "deg", "feature": None, "driven": False}
    assert dims["rd9"]["driven"] is True
    assert [(f["name"], f["suppressed"]) for f in info["features"]] == [("EXT1", False), ("HOLE1", False)]
    assert info["variables"][0]["name"] == "PITCH" and info["properties"] == [{"name": "PARTNO", "value": "P-001"}]
    assert info["equations"] == [{"lhs": "d2", "rhs": "d1*2", "index": 0}]
    assert info["kind"] == "part" and info["material"] == "STEEL"
    assert info["mass_kg"] == pytest.approx(2.0 * 1.01 * 0.45359237, abs=1e-4)  # lbm → kg


def test_inspect_unknown_units_warns(creo):
    ad, client, tmp = creo
    client.disk["bracket.prt"]["length_units"] = ""
    info = ad.inspect(tmp / "bracket.prt")
    assert any("长度单位" in w for w in info["warnings"])
    assert {d["name"]: d for d in info["dimensions"]}["d1"]["value"] == 1.0  # 按 mm


def test_assembly_inspect_and_references(creo):
    ad, client, tmp = creo
    info = ad.inspect(tmp / "line.asm")
    assert info["kind"] == "assembly" and [c["file"] for c in info["components"]] == ["bracket.prt", "screw.prt"]
    assert ad.references(tmp / "line.asm") == ["bracket.prt", "screw.prt"]
    assert ad.references(tmp / "bracket.drw") == ["bracket.prt"]
    assert ad.references(tmp / "bracket.prt") is None


def test_where_used_default(creo):
    ad, client, tmp = creo
    for n in ("bracket.prt", "line.asm", "bracket.drw", "other.asm"):
        (tmp / n).write_text("x", encoding="utf-8")
    client.disk["other.asm"] = {**copy.deepcopy(ASM), "components": ["screw.prt"]}
    assert [q.name for q in ad.where_used(tmp / "bracket.prt", tmp)] == ["bracket.drw", "line.asm"]


def test_apply_edits_flow_and_order(creo):
    from cadmcp.edit import parse_edits
    ad, client, tmp = creo
    edits = parse_edits([{"op": "set_dimension", "name": "d1", "value": 50.8},
                         {"op": "set_dimension", "name": "d3", "value": 45},
                         {"op": "set_variable", "name": "PITCH", "value": 90},
                         {"op": "set_property", "name": "PARTNO", "value": "P-002"},
                         {"op": "suppress", "feature": "HOLE1", "suppressed": True},
                         {"op": "set_material", "material": "ALUMINUM"}])
    res = ad.apply_edits(tmp / "bracket.prt", edits)
    assert res["regen"]["status"] == "ok"
    sets = {c[1]["name"]: c[1]["value"] for c in client.calls if c[0] == "dimension_set"}
    assert sets == {"d1": pytest.approx(2.0), "d3": 45}           # mm → inch；角度不换算
    assert ("parameter_set", {"name": "PITCH", "value": 90, "file_": "bracket.prt", "type_": None, "no_create": True}) in client.calls
    assert any(c[0] == "parameter_set" and c[1]["type_"] == "STRING" for c in client.calls)
    # 时序：全部修改 → 再生 → 保存 → 重新读取
    seq = [n for n in names(client) if n in ("dimension_set", "feature_suppress", "file_regenerate", "file_save")]
    assert seq == ["dimension_set", "dimension_set", "feature_suppress", "file_regenerate", "file_save"]
    saved = client.disk["bracket.prt"]
    assert saved["dims"]["d1"] == pytest.approx(2.0) and saved["features"][1]["status"] == "SUPPRESSED"
    after = res["after"]
    assert {f["name"]: f["suppressed"] for f in after["features"]}["HOLE1"] is True
    assert after["material"] == "ALUMINUM"


def test_resume_feature(creo):
    from cadmcp.edit import parse_edits
    ad, client, tmp = creo
    client.disk["bracket.prt"]["features"][1]["status"] = "SUPPRESSED"
    ad.apply_edits(tmp / "bracket.prt", parse_edits([{"op": "suppress", "feature": "HOLE1", "suppressed": False}]))
    assert "feature_resume" in names(client) and client.disk["bracket.prt"]["features"][1]["status"] == "ACTIVE"


def test_regen_failure_does_not_save(tmp_path):
    from cadmcp.edit import parse_edits
    client = FakeCreoClient(fail_regen=True)
    (tmp_path / "bracket.prt").write_text("Creo test file", encoding="utf-8")
    ad = make_adapter(client)
    res = ad.apply_edits(tmp_path / "bracket.prt", parse_edits([{"op": "set_dimension", "name": "d1", "value": 50.8}]))
    assert res["regen"]["status"] == "errors" and "Regeneration failed" in res["regen"]["errors"][0]
    assert "file_save" not in names(client)
    assert client.disk["bracket.prt"]["dims"]["d1"] == 1.0           # 磁盘未变
    assert "bracket.prt" not in client.session                        # 内存中的脏模型已清出


def test_replace_component_unsupported(creo):
    from cadmcp.edit import parse_edits
    ad, client, tmp = creo
    with pytest.raises(CadError) as ei:
        ad.apply_edits(tmp / "line.asm", parse_edits([{"op": "replace_component", "instance": "root.1", "source": "x.prt"}]))
    assert ei.value.code == CAPABILITY_UNSUPPORTED
    assert ad.retarget(tmp / "line.asm", {}) == 0 and ad.capabilities()["replace_component"] == "none"


def test_refresh_assembly(creo):
    ad, client, tmp = creo
    r = ad.refresh(tmp / "line.asm", preload=[tmp / "bracket.prt"])
    assert r == {"status": "ok", "dangling": 0, "exports": [], "native_file": str(tmp / "line.asm")}
    seq = [(c[0], c[1].get("file_")) for c in client.calls if c[0] in ("file_open", "file_regenerate", "file_save")]
    assert seq == [("file_open", "bracket.prt"), ("file_open", "line.asm"),
                   ("file_regenerate", "line.asm"), ("file_save", "line.asm")]


def test_native_edit_and_refresh_return_exact_new_creo_iterations(creo):
    from cadmcp.edit import parse_edits

    ad, client, tmp = creo
    part = (tmp / "bracket.prt").rename(tmp / "bracket.prt.9")
    drawing = (tmp / "bracket.drw").rename(tmp / "bracket.drw.4")
    edited = ad.apply_edits(part, parse_edits([{"op": "set_dimension", "name": "d1", "value": 50.8}]))
    updated = tmp / "bracket.prt.10"
    assert edited["native_file"] == str(updated) and updated.is_file()
    assert edited["after"]["dimensions"][0]["value"] == pytest.approx(50.8)
    assert (tmp / "bracket.prt.9").read_text(encoding="utf-8") == "Creo test file"
    assert ("dimension_set", {"file_": "bracket.prt", "name": "d1", "value": 2.0}) in client.calls
    refreshed = ad.refresh(drawing, preload=[updated])
    assert refreshed["native_file"] == str(tmp / "bracket.drw.5")
    assert (tmp / "bracket.drw.5").is_file()
    assert ("drawing_regenerate", {"drawing": "bracket.drw"}) in client.calls
    with pytest.raises(CadError, match="does not match"):
        ad.inspect(part)


def test_create_adapter_real_ctor_with_fake_module(monkeypatch):
    """构造函数走真实路径：注入假 creopyson 模块，核对 Client 参数名与连接序列。"""
    seen = {}

    class C:
        def __init__(self, ip_adress="localhost", port=9056):
            seen["init"] = (ip_adress, port)

        def connect(self):
            seen["connect"] = True

        def creo_set_creo_version(self, v):
            seen["ver"] = v

        def is_running(self):
            return True

        is_creo_running = is_running

    monkeypatch.setitem(sys.modules, "creopyson", types.SimpleNamespace(Client=C))
    ad = CreoAdapter("7.0", port=9057)
    assert seen == {"init": ("localhost", 9057), "connect": True, "ver": 7} and ad.editor.c is ad.c


# ---- 端到端：通过 CadService ----
@pytest.fixture
def creo_svc(tmp_path, monkeypatch):
    client = FakeCreoClient()
    client.disk["line.asm"]["components"] = ["bracket.prt"]
    ad = make_adapter(client)
    monkeypatch.setattr(CreoAdapter, "file_version", lambda self, p: ("creo", "10.0"))
    src = tmp_path / "designs" / "OLD"
    src.mkdir(parents=True)
    for n in ("bracket.prt", "line.asm", "bracket.drw"):
        (src / n).write_text("creo placeholder", encoding="utf-8")
    svc = CadService.from_config(None, None, str(tmp_path / "ws"))
    svc.targets["fake-creo"] = Target("fake-creo", ad)
    svc.select_target("fake-creo")
    svc.policy.read_allow.append((tmp_path / "designs").resolve())
    svc.change_begin("OLD", sources=[str(src)])
    return svc, client


def test_service_inspect_existing(creo_svc):
    svc, client = creo_svc
    r = svc.inspect_existing("bracket.prt")
    assert r["ok"] and {d["name"] for d in r["dimensions"]} == {"d1", "d2", "d3", "rd9"}
    assert r["used_by"] == ["bracket.drw", "line.asm"]


def test_service_edit_existing_validation(creo_svc):
    svc, _ = creo_svc
    r = svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "d99", "value": 12}])
    assert not r["applied"] and r["findings"][0]["rule"] == "E001"
    r = svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "rd9", "value": 12}])
    assert r["findings"][0]["rule"] == "E003"                         # 参考尺寸不可改
    r = svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "d2", "value": 12}])
    assert r["findings"][0]["rule"] == "E003" and "d1*2" in r["findings"][0]["message"]  # 关系式驱动


def test_service_edit_existing_end_to_end(creo_svc):
    svc, client = creo_svc
    r = svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "d1", "value": 50.8},
                                          {"op": "suppress", "feature": "HOLE1", "suppressed": True}])
    assert r["applied"], r
    assert {"name": "d1", "before": pytest.approx(25.4), "after": pytest.approx(50.8)} in r["diff"]["dimensions"]
    assert r["diff"]["features"] == [{"feature": "HOLE1", "suppressed": True}]
    assert [x["file"] for x in r["refreshed"]] == ["bracket.drw", "line.asm"]
    assert all(x["status"] == "ok" for x in r["refreshed"])
    pdf, = r["refreshed"][0]["exports"]
    assert Path(pdf).read_bytes() == drawing_pdf_bytes(title="bracket.drw")
    inspection = r["refreshed"][0]["pdf_inspection"]
    assert inspection["native_page_count_verified"] and not inspection["native_sheet_layout_verified"]
    assert not r.get("assembly_verification") and any(row["rule"] == "E020" for row in r["findings"])
    assert client.disk["bracket.prt"]["dims"]["d1"] == pytest.approx(2.0)


@pytest.mark.parametrize(("length_unit", "callout", "passes"), [
    ("mm", "2×Φ7 通", False),
    ("mm", "2×Φ8 通", True),
    ("inch", "Φ0.314961 通", True),
    (None, "Φ7 mm 通", False),
    ("mm", "Φ7 通 ⌴Φ8↧2", True),
])
@pytest.mark.usefixtures("signed_commits")
def test_creo_edit_drawing_callout_controls_release(creo_svc, monkeypatch, length_unit, callout, passes):
    svc, client = creo_svc
    adapter = svc.targets["fake-creo"].adapter
    drawing = svc._session().work / "bracket.drw"
    original = drawing.read_bytes()
    pdf = drawing.with_suffix(".pdf")
    original_pdf = b"%PDF-1.7\noriginal"
    pdf.write_bytes(original_pdf)
    client.disk["line.asm"]["components"] = ["bracket.prt"]
    _simulate_creo_retrieval(client, monkeypatch, {})

    def read_notes(command, **kwargs):
        if command == "model.modified":
            return {"modified": False}
        if command == "asm.interference":
            return {"pairs": []}
        if command in {"drw.sheet_sizes", "drw.annotation_references"}:
            raise ToolkitError("UNKNOWN_CMD", "old bridge")
        assert command == "drw.annotations" and kwargs == {"drawing": "bracket"}
        assert ("drawing_regenerate", {"drawing": "bracket.drw"}) in client.calls
        assert ("file_save", {"file_": "bracket.drw"}) not in client.calls
        return {"drawing_units": length_unit,
                "note_details": [{"text": callout, "circular_leader_diameters_mm": [8.0]}]}

    adapter.tk = types.SimpleNamespace(call=read_notes)
    result = svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "d1", "value": 50.8}])
    assert result["applied"] and result["rules"]["passed"] == passes
    drawing_result = next(r for r in result["refreshed"] if r["file"] == "bracket.drw")
    assert drawing_result["status"] == ("ok" if passes else "errors")
    if passes:
        assert drawing_result["annotation_references_checked"] is False
    assert (("file_save", {"file_": "bracket.drw"}) in client.calls) == passes
    assert ("interface_export_pdf" in names(client)) == passes
    assert svc.change_status()["gates"]["edits_ok"] == passes
    if not passes:
        finding, = [f for f in result["findings"] if f["rule"] == "E011"]
        assert finding["target"] == "bracket.drw" and "标称直径为 7 mm" in finding["message"]
        assert "圆边的直径为 8 mm" in finding["message"]
        check_assemblies(svc)
        with pytest.raises(CadError, match="edits_ok"):
            svc.commit("B")
        assert drawing.read_bytes() == original
        assert pdf.read_bytes() == original_pdf
        assert not (svc.policy.release_root / "OLD" / "B").exists()


def test_service_edit_existing_regen_failure(creo_svc):
    svc, client = creo_svc
    client.fail_regen = True
    r = svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "d1", "value": 50.8}])
    assert not r["ok"] and not r["applied"] and r["regen"]["status"] == "errors"
    assert client.disk["bracket.prt"]["dims"]["d1"] == 1.0


@pytest.mark.parametrize("failure", ["old_value", "save_reply_lost"])
def test_creo_failed_saved_readback_restores_native_iteration_before_updating_dependents(creo_svc, tmp_path, monkeypatch, failure):
    from cadmcp.changeset import _sha256

    svc, client = creo_svc
    source = tmp_path / "versioned"
    source.mkdir()
    source_files = {"bracket.prt.4": PART, "bracket.drw.2": DRW}
    for file, model in source_files.items():
        (source / file).write_text(repr(model), encoding="utf-8")
    (source / "bracket.pdf").write_bytes(drawing_pdf_bytes(title="Before revision"))
    svc.policy.read_allow = [source]
    svc.change_begin("SavedControls", sources=[str(source)])
    work = svc._session().work
    before = {path.name: path.read_bytes() for path in work.iterdir()}
    true_open, true_save = client.file_open, client.file_save

    def open_from_disk(file_, dirname=None, **options):
        name = document_name(file_)
        if name not in client.resident:
            client.disk[name] = ast.literal_eval((Path(dirname) / file_).read_text(encoding="utf-8"))
        return true_open(file_, dirname=dirname, **options)

    def fault_after_write(file_=None):
        true_save(file_=file_)
        if file_ == "bracket.prt":
            if failure == "save_reply_lost":
                raise RuntimeError("save reply was lost after writing the new iteration")
            client.disk[file_]["dims"]["d1"] = 1.0
            client.resident[file_].write_text(repr(client.disk[file_]), encoding="utf-8")

    monkeypatch.setattr(client, "file_open", open_from_disk)
    edits = [{"op": "set_dimension", "name": "d1", "value": 50.8}, {"op": "set_variable", "name": "PITCH", "value": 79.123456789}]
    with monkeypatch.context() as injected:
        injected.setattr(client, "file_save", fault_after_write)
        with pytest.raises(CadError, match="Native edit rolled back after save or readback failed") as rejected:
            svc.edit_existing("bracket.prt.4", edits)
    reason = "expected 50.8, read 25.4" if failure == "old_value" else "save reply was lost"
    assert reason in rejected.value.hint
    assert "drawing_regenerate" not in names(client) and "interface_export_pdf" not in names(client)
    assert {path.name: path.read_bytes() for path in work.iterdir()} == before and not svc._session().edits

    result = svc.edit_existing("bracket.prt.4", edits)
    assert result["applied"] and result["file"] == "bracket.prt.5"
    assert result["saved_edit_verification"] == {"sha256": _sha256(work / "bracket.prt.5"), "commands": [
        {"op": "set_dimension", "name": "d1", "expected": 50.8, "actual": 50.8},
        {"op": "set_variable", "name": "PITCH", "expected": 79.123456789, "actual": 79.123456789},
    ]}
    assert result["refreshed"][0]["file"] == "bracket.drw.3"


@pytest.mark.parametrize(("fault", "reason"), [
    ("healthy", None),
    ("dimension_hidden", "annotation_missing"),
    ("dimension_dangling", "unresolved_reference"),
    ("dimension_retargeted", "reference_retargeted"),
    ("note_link_lost", "reference_lost"),
    ("note_link_lost_on_save", "reference_lost"),
    ("note_retargeted_on_save", "reference_retargeted"),
    ("bridge_lost", None),
])
@pytest.mark.usefixtures("signed_commits")
def test_creo_annotation_references_gate_save_pdf_and_release(creo_svc, monkeypatch, fault, reason):
    svc, client = creo_svc
    adapter = svc.targets["fake-creo"].adapter
    work = svc._session().work
    drawing, pdf = work / "bracket.drw", work / "bracket.pdf"
    original = drawing.read_bytes()
    existing_pdf = drawing_pdf_bytes(title="Original drawing")
    pdf.write_bytes(existing_pdf)
    client.disk["line.asm"]["components"] = ["bracket.prt"]
    _simulate_creo_retrieval(client, monkeypatch, {})

    dimension = {"kind": "dimension", "id": 2, "sheet": 2, "view_id": 15, "view": "DETAIL", "name": "dd2",
                 "owner": "bracket", "owner_type": 2, "dimension_type": 1, "references": 1, "dangling": False,
                 "targets": ['["bracket","edge",3,[11]]']}
    note = {"kind": "note", "id": 5, "sheet": 2, "references": 2, "dangling": False,
            "targets": ['["bracket","edge",12,[11]]', '["bracket","edge",13,[11]]']}

    def export_pdf(file_, dirname, filename):
        client._rec("interface_export_pdf", file_=file_)
        (Path(dirname) / filename).write_bytes(drawing_pdf_pages(((420, 297), False), ((210, 297), False)))

    monkeypatch.setattr(client, "interface_export_pdf", export_pdf)

    def toolkit(command, **kwargs):
        if command == "model.modified":
            return {"modified": False}
        if command == "asm.interference":
            return {"pairs": []}
        if command == "drw.sheet_sizes":
            return {"sheet_sizes_mm": [[420, 297], [210, 297]]}
        if command == "drw.annotations":
            return {}
        assert command == "drw.annotation_references" and kwargs == {"drawing": "bracket"}
        regenerated = "drawing_regenerate" in names(client)
        if regenerated and fault == "bridge_lost":
            raise ToolkitError("UNKNOWN_CMD", "bridge restarted on an older version")
        items = [dimension, note]
        if regenerated and fault == "dimension_hidden":
            items.remove(dimension)
        if regenerated and fault == "dimension_dangling":
            items[0] = {**dimension, "dangling": True}
        if regenerated and fault == "dimension_retargeted":
            items[0] = {**dimension, "targets": ['["bracket","edge",3,[12]]']}
        if regenerated and fault == "note_link_lost":
            items[1] = {**note, "references": 1, "targets": note["targets"][:1]}
        if ("file_save", {"file_": drawing.name}) in client.calls:
            if fault == "note_link_lost_on_save":
                items[1] = {**note, "references": 1, "targets": note["targets"][:1]}
            if fault == "note_retargeted_on_save":
                items[1] = {**note, "targets": [note["targets"][0], '["bracket","edge",13,[12]]']}
        return {"items": items}

    adapter.tk = types.SimpleNamespace(call=toolkit)
    edits = [{"op": "set_dimension", "name": "d1", "value": 38.1}]
    if fault in {"note_link_lost_on_save", "note_retargeted_on_save"}:
        with pytest.raises(CadError, match="Native edit rolled back.*saved drawing lost annotation references") as rejected:
            svc.edit_existing("bracket.prt", edits)
        assert reason in rejected.value.hint
        assert not svc._session().edits and drawing.read_bytes() == original and pdf.read_bytes() == existing_pdf
        assert "interface_export_pdf" not in names(client)
        return
    result = svc.edit_existing("bracket.prt", edits)
    report = next(row for row in result["refreshed"] if row["file"] == drawing.name)
    if fault == "healthy":
        assert result["rules"]["passed"]
        assert report["annotation_references_checked"] and report["annotation_references_compared"]
        assert report["annotation_references_verified_after_save"]
        assert report["annotation_targets_verified"] == report["annotation_targets_verified_after_save"] == 3
        assert report["displayed_dimensions"] == report["attached_notes"] == 1
        assert not report["dangling"] and "interface_export_pdf" in names(client)
        assert report["pdf_inspection"]["page_count"] == 2
        check_assemblies(svc)
        assert svc.commit("A")["native_drawing_pdfs"] == {drawing.name: "bracket.pdf"}
        return

    assert not result["rules"]["passed"]
    if reason:
        assert report["annotation_references_checked"] and report["annotation_references_compared"]
        finding, = [finding for finding in result["findings"] if finding["rule"] == "E010"]
        item, = finding["annotations"]
        assert (item["reason"], item["sheet"], item["id"]) == (reason, 2, 5 if fault == "note_link_lost" else 2)
    else:
        assert any(row["rule"] == "E011" and "became unavailable" in row["message"] for row in result["findings"])
    assert ("file_save", {"file_": drawing.name}) not in client.calls
    assert "interface_export_pdf" not in names(client)
    assert drawing.read_bytes() == original and pdf.read_bytes() == existing_pdf
    check_assemblies(svc)
    with pytest.raises(CadError, match="edits_ok"):
        svc.commit("A")


@pytest.mark.usefixtures("signed_commits")
def test_service_refreshes_current_creo_iterations_in_dependency_order(creo_svc, tmp_path, monkeypatch):
    svc, client = creo_svc
    source = tmp_path / "designs" / "versioned"
    source.mkdir()
    for filename in ("bracket.prt.8", "bracket.prt.9", "line.asm.2", "line.asm.3", "bracket.drw.4", "bracket.drw.5"):
        (source / filename).write_text(filename, encoding="utf-8")
    (source / "bracket.pdf").write_bytes(drawing_pdf_bytes(title="Original drawing"))
    original_source = {path.name: path.read_bytes() for path in source.iterdir()}
    client.disk["line.asm"]["components"] = ["bracket.prt"]
    client.disk["bracket.drw"]["models"] = ["bracket.prt", "line.asm"]
    svc.policy.read_allow = [source]
    svc.change_begin("Versioned", sources=[str(source)])
    work = svc._session().work
    observed = []
    exported_refs = []
    part_regenerate = client.file_regenerate
    drawing_regenerate = client.drawing_regenerate
    export_pdf = client.interface_export_pdf

    def regenerate(file_=None, display=None):
        if file_ == "line.asm":
            observed.append(client.resident["bracket.prt"])
        part_regenerate(file_=file_, display=display)

    def regenerate_drawing(drawing=None):
        observed.extend((client.resident["bracket.prt"], client.resident["line.asm"]))
        drawing_regenerate(drawing=drawing)

    def export_drawing(file_, dirname, filename):
        exported_refs.append(tuple(client.resident[name].name for name in ("bracket.prt", "line.asm", "bracket.drw")))
        export_pdf(file_, dirname, filename)

    monkeypatch.setattr(client, "file_regenerate", regenerate)
    monkeypatch.setattr(client, "drawing_regenerate", regenerate_drawing)
    monkeypatch.setattr(client, "interface_export_pdf", export_drawing)
    assert svc.inspect_existing("line.asm.3")["used_by"] == ["bracket.drw.5"]
    assert svc.inspect_existing("bracket.prt.9")["used_by"] == ["bracket.drw.5", "line.asm.3"]
    edits = [{"op": "set_dimension", "name": "d1", "value": 50.8}]
    result = svc.edit_existing("bracket.prt.9", edits)
    assert result["applied"] and result["rules"]["passed"]
    assert result["file"] == "bracket.prt.10" and result["previous_file"] == "bracket.prt.9"
    assert [(q["previous_file"], q["file"]) for q in result["refreshed"]] == [
        ("line.asm.3", "line.asm.4"), ("bracket.drw.5", "bracket.drw.6"),
    ]
    pdf, = result["refreshed"][-1]["exports"]
    assert Path(pdf) == work / "bracket.pdf"
    assert Path(pdf).read_bytes() == drawing_pdf_bytes(title="bracket.drw.6")
    assert exported_refs == [("bracket.prt.10", "line.asm.4", "bracket.drw.6")]
    assert observed == [work / "bracket.prt.10", work / "bracket.prt.10", work / "line.asm.4"]
    assert {path.name: path.read_bytes() for path in source.iterdir()} == original_source
    assert svc.inspect_existing("bracket.prt.10")["used_by"] == ["bracket.drw.6", "line.asm.4"]
    with pytest.raises(CadError, match="earlier native iteration") as rejected:
        svc.edit_existing("bracket.prt.9", edits)
    assert "bracket.prt.10" in rejected.value.hint
    svc.rollback(result["rollback_to"])
    assert not (work / "bracket.prt.10").exists() and not (work / "bracket.drw.6").exists()
    assert Path(pdf).read_bytes() == original_source["bracket.pdf"]
    assert not svc.change_status()["gates"]["has_models"]

    retry = svc.edit_existing("bracket.prt.9", [{"op": "set_dimension", "name": "d1", "value": 38.1}])
    assert retry["file"] == "bracket.prt.10" and retry["rules"]["passed"]
    _simulate_creo_retrieval(client, monkeypatch, {})
    pdf_path = work / "bracket.pdf"
    for changed in (pdf_path, work / "bracket.drw.6", work / "bracket.prt.10"):
        before = changed.read_bytes()
        changed.write_bytes(before + b"changed outside CAD-MCP")
        expected = "differs from its verified native edit" if changed.name == "bracket.prt.10" else "changed after validating the PDF"
        with pytest.raises(CadError, match=f"{changed.name} {expected}"):
            svc.commit("B")
        assert not (svc.policy.release_root / "Versioned" / "B").exists()
        changed.write_bytes(before)
    result = svc.commit("B")
    release = Path(result["release"])
    new_iterations = {"bracket.prt.10", "line.asm.4", "bracket.drw.6"}
    assert all((release / name).is_file() for name in new_iterations)
    assert result["native_drawing_pdfs"] == {"bracket.drw.6": "bracket.pdf"}
    report = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    pdf_data = pdf_path.read_bytes()
    pdf_digest = sha256(pdf_data).hexdigest()
    assert report["release_references"]["bracket.drw.6"]["drawing_pdf"] == {"file": "bracket.pdf", "sha256": pdf_digest}
    assert report["release_references"]["bracket.drw.6"]["drawing_pdf_inspection"]["native_sheet_sizes_mm"] == [None]
    assert (release / "bracket.pdf").read_bytes() == pdf_data
    printed = svc.export_release(str(release / "bracket.drw.6"), "pdf")
    assert printed["pdf_inspection"]["page_count"] == 1 and printed["sha256"] == pdf_digest

    svc.policy.writeback_allow = [source]
    (release / "bracket.pdf").write_bytes(b"replaced archived PDF")
    with pytest.raises(CadError, match="released file bracket.pdf changed"):
        svc.writeback(confirm=True)
    (release / "bracket.pdf").write_bytes(pdf_data)
    competing = source / "bracket.prt.11"
    competing.write_bytes(b"other engineer's work")
    blocked = svc.writeback(confirm=True)
    assert blocked["blocked_by"] == ["bracket.prt.10"] and not blocked["written"]
    assert {path.name: path.read_bytes() for path in source.iterdir() if path != competing} == original_source
    competing.unlink()
    preview = svc.writeback()
    assert {item["file"] for item in preview["files"]} == {*new_iterations, "bracket.pdf"}
    assert all(item["status"] == "ready" for item in preview["files"])

    replace = Path.replace

    def fail_install(path, dest):
        if dest == source / "bracket.pdf":
            assert all((source / name).is_file() for name in new_iterations)
            raise PermissionError("PDF opened exclusively")
        return replace(path, dest)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "replace", fail_install)
        with pytest.raises(CadError, match="writeback rolled back"):
            svc.writeback(confirm=True)
    assert {path.name: path.read_bytes() for path in source.iterdir()} == original_source

    assert svc.writeback(confirm=True)["ok"]
    assert all((source / name).read_bytes() == (release / name).read_bytes() for name in new_iterations)
    assert all((source / name).read_bytes() == data for name, data in original_source.items() if name != "bracket.pdf")
    assert (source / "bracket.pdf").read_bytes() == pdf_data
    assert (release / "_writeback_backup" / "bracket.pdf").read_bytes() == original_source["bracket.pdf"]

    monkeypatch.setattr(client, "geometry_bound_box", lambda **_kw: {f"{axis}{end}": number for axis in "xyz"
                                                                    for end, number in [("min", 0), ("max", 1)]}, raising=False)
    monkeypatch.setattr(client, "drawing_list_views", lambda **_kw: ["Front"], raising=False)
    properties = client.file_massprops
    monkeypatch.setattr(client, "file_massprops", lambda file_=None: {**properties(file_), "volume": 1.0})
    restored = svc.change_begin("Versioned", base_revision="B")
    assert restored["restored_models"] == []
    assert Path(restored["restored_pdfs"]["bracket.drw.6"]).read_bytes() == pdf_data
    assert svc.inspect_existing("bracket.prt.10")["used_by"] == ["bracket.drw.6", "line.asm.4"]
    next_release = svc.commit("C")
    assert next_release["native_drawing_pdfs"] == result["native_drawing_pdfs"]
    assert (Path(next_release["release"]) / "bracket.pdf").read_bytes() == pdf_data


@pytest.mark.parametrize("failure", ["drawing", "pdf", "missing_page", "blank_page", "pdf_orientation", "native_orientation"])
def test_service_keeps_existing_pdfs_when_a_later_drawing_fails(creo_svc, monkeypatch, failure):
    svc, client = creo_svc
    work = svc._session().work
    client.disk["detail.drw"] = copy.deepcopy(DRW)
    if failure in ("missing_page", "blank_page"):
        client.disk["detail.drw"]["sheets"] = 2
    (work / "detail.drw").write_bytes(b"old detail drawing")
    (work / "bracket.pdf").write_bytes(b"%PDF-1.7\noriginal bracket")
    (work / "detail.pdf").write_bytes(b"%PDF-1.7\noriginal detail")
    original = {path.name: path.read_bytes() for path in work.iterdir() if path.is_file()}
    export = client.interface_export_pdf
    regenerate = client.drawing_regenerate
    attempts = []
    detail_readbacks = []

    def toolkit(command, **kwargs):
        if command == "model.modified":
            return {"modified": False}
        if command == "asm.interference":
            return {"pairs": []}
        if command == "drw.annotations":
            return {}
        if command == "drw.annotation_references":
            return {"items": []}
        assert command == "drw.sheet_sizes"
        drawing = kwargs["drawing"]
        if drawing == "bracket":
            return {"sheet_sizes_mm": [[420, 297]]}
        detail_readbacks.append(client.resident["detail.drw"])
        second_page = [297, 210] if failure == "native_orientation" and len(detail_readbacks) == 2 else [210, 297]
        return {"sheet_sizes_mm": [[420, 297], second_page]}

    if failure in ("pdf_orientation", "native_orientation"):
        svc.targets["fake-creo"].adapter.tk = types.SimpleNamespace(call=toolkit)
        client.disk["line.asm"]["components"] = ["bracket.prt"]
        _simulate_creo_retrieval(client, monkeypatch, {})

    def export_pdf(file_, dirname, filename):
        attempts.append(file_)
        if file_ == "detail.drw":
            assert (work / "bracket.pdf").read_bytes() == drawing_pdf_bytes(title="bracket.drw")
            if failure == "missing_page":
                (Path(dirname) / filename).write_bytes(drawing_pdf_bytes())
            if failure == "blank_page":
                (Path(dirname) / filename).write_bytes(drawing_pdf_pages(((420, 297), False), ((210, 297), True)))
            if failure == "pdf_orientation":
                (Path(dirname) / filename).write_bytes(drawing_pdf_pages(((420, 297), False), ((297, 210), False)))
            return None
        return export(file_, dirname, filename)

    monkeypatch.setattr(client, "interface_export_pdf", export_pdf)
    if failure == "drawing":
        def regenerate_drawing(drawing=None):
            if drawing == "detail.drw":
                raise RuntimeError("invalid reference")
            return regenerate(drawing)

        monkeypatch.setattr(client, "drawing_regenerate", regenerate_drawing)
        result = svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "d1", "value": 50.8}])
        assert result["applied"] and not result["rules"]["passed"]
        assert any(row["rule"] == "E011" and row["target"] == "detail.drw" for row in result["findings"])
        assert not attempts
        assert all((work / name).read_bytes() == original[name] for name in ("bracket.pdf", "detail.pdf"))
        return

    with pytest.raises(CadError, match="Native edit rolled back after PDF export failed for detail.drw") as rejected:
        svc.edit_existing("bracket.prt", [{"op": "set_dimension", "name": "d1", "value": 50.8}])
    if failure == "missing_page":
        assert "Expected 2 drawing pages" in rejected.value.hint
    if failure == "blank_page":
        assert "page 2 is blank" in rejected.value.hint
    if failure == "pdf_orientation":
        assert "Wrong PDF paper size" in rejected.value.hint and "(page 2)" in rejected.value.hint
    if failure == "native_orientation":
        assert "Native drawing paper size changed on sheet 2" in str(rejected.value)
        assert attempts == ["bracket.drw"]
    else:
        assert attempts == ["bracket.drw", "detail.drw"]
    assert {path.name: path.read_bytes() for path in work.iterdir() if path.is_file()} == original
    assert not svc._session().edits and not client.resident
    assert not list(work.glob(".cadmcp-drawing-pdf-*"))


def _simulate_creo_retrieval(client, monkeypatch, overrides):
    file_open = client.file_open

    def retrieve(file_, dirname=None, **options):
        logical = document_name(file_)
        resident = logical in client.resident
        result = file_open(file_, dirname=dirname, **options)
        if resident:
            return result
        folder = Path(dirname)
        data = client.session[logical]
        for child in data.get("models", data.get("components", [])):
            if child in client.resident:
                continue
            target = overrides.get(child)
            if callable(target):
                target = target(folder)
            if target is None:
                iterations = sorted(folder.glob(child + ".*"), key=lambda p: int(p.suffix[1:]))
                target = iterations[-1] if iterations else folder / child
            if target.is_file():
                retrieve(target.name, dirname=str(target.parent), display=False, activate=False)
        return result

    monkeypatch.setattr(client, "file_open", retrieve)


@pytest.mark.parametrize(("edit_assembly", "fault"), [(False, None), (True, None), (False, "stale_iteration"),
                                                      (False, "library_search_path")])
def test_creo_geometry_edit_checks_saved_iterations_before_refreshing_drawings(creo_svc, tmp_path, monkeypatch,
                                                                              edit_assembly, fault):
    svc, client = creo_svc
    adapter = svc.targets["fake-creo"].adapter
    source = tmp_path / "interference"
    source.mkdir()
    client.disk["line.asm"]["components"] = ["bracket.prt", "screw.prt"]
    client.disk["line.asm"]["dims"] = {"d1": 10.0}
    client.disk["screw.prt"] = copy.deepcopy(PART)
    client.disk["bracket.drw"]["models"] = ["line.asm"]
    catalog, first_shim, other_shim = (tmp_path / folder / name for folder, name in
                                      [("library", "catalog.asm.2"), ("library", "shim.prt.1"), ("other-library", "shim.prt.1")])
    library_choice = first_shim
    lookup = {}
    if fault == "library_search_path":
        for path, model in ((catalog, {**ASM, "components": ["shim.prt"]}), (first_shim, PART), (other_shim, PART)):
            path.parent.mkdir(exist_ok=True)
            path.write_text(repr(model), encoding="utf-8")
        client.disk["line.asm"]["components"].append("catalog.asm")
        lookup = {"catalog.asm": catalog, "shim.prt": lambda _folder: library_choice}
    for model, iteration in [("bracket.prt", 4), ("screw.prt", 1), ("line.asm", 3), ("bracket.drw", 2)]:
        (source / f"{model}.{iteration}").write_text(repr(client.disk[model]), encoding="utf-8")
    (source / "bracket.pdf").write_bytes(drawing_pdf_bytes(title="Before change"))
    svc.policy.read_allow = [source, first_shim.parent, other_shim.parent]

    open_native = client.file_open

    def open_saved(file_, dirname=None, **kwargs):
        logical = document_name(file_)
        if logical not in client.resident:
            client.disk[logical] = ast.literal_eval((Path(dirname) / file_).read_text(encoding="utf-8"))
        return open_native(file_, dirname=dirname, **kwargs)

    monkeypatch.setattr(client, "file_open", open_saved)
    _simulate_creo_retrieval(client, monkeypatch, lookup)
    observations = []

    def toolkit(command, **args):
        if command == "model.modified":
            return {"modified": False}
        if command == "drw.sheet_sizes":
            return {"sheet_sizes_mm": [[420, 297]]}
        if command == "drw.annotations":
            return {}
        if command == "drw.annotation_references":
            return {"items": []}
        assert command == "asm.interference" and args == {"asm": "line"}
        observations.append(tuple(client.resident[name].name for name in ("line.asm", "bracket.prt")))
        model, limit = ("line.asm", 15.0) if edit_assembly else ("bracket.prt", 1.5)
        pairs = [{"components": ["bracket", "screw"], "component_paths": [[11], [12]], "volume_mm3": 10.0}]
        return {"pairs": pairs if client.session[model]["dims"]["d1"] > limit else []}

    adapter.tk = types.SimpleNamespace(call=toolkit)
    svc.change_begin("Fixture", sources=[str(source)])
    work = svc._session().work
    original = {path.name: path.read_bytes() for path in work.iterdir()}
    master, too_large, acceptable = ("line.asm.3", 20, 12) if edit_assembly else ("bracket.prt.4", 50.8, 30.48)
    with pytest.raises(CadError, match="line.asm.4 native interference increased between bracket \\(11\\) and screw \\(12\\)") as rejected:
        svc.edit_existing(master, [{"op": "set_dimension", "name": "d1", "value": too_large}])
    assert rejected.value.hint == "0 → 10 mm³"
    assert observations == [("line.asm.3", "bracket.prt.4"), ("line.asm.4", "bracket.prt.4" if edit_assembly else "bracket.prt.5")]
    assert "drawing_regenerate" not in names(client) and "interface_export_pdf" not in names(client)
    assert {path.name: path.read_bytes() for path in work.iterdir()} == original
    assert not svc._session().edits

    edits = [{"op": "set_dimension", "name": "d1", "value": acceptable}]
    if fault == "stale_iteration":
        export = client.interface_export_pdf

        def switch_iteration(**options):
            assert client.resident["bracket.prt"] == work / "bracket.prt.5"
            export(**options)
            client.resident["bracket.prt"] = work / "bracket.prt.4"

        with monkeypatch.context() as failure:
            failure.setattr(client, "interface_export_pdf", switch_iteration)
            with pytest.raises(CadError, match="rolled back after PDF export failed.*working references for.*line.asm.4") as rejected:
                svc.edit_existing(master, edits)
        assert repr(str(work / "bracket.prt.4")) in rejected.value.hint
        assert {path.name: path.read_bytes() for path in work.iterdir()} == original
        assert not svc._session().edits and not client.resident
    if fault == "library_search_path":
        regenerate = client.drawing_regenerate

        def switch_search_path(**options):
            nonlocal library_choice
            regenerate(**options)
            library_choice = other_shim

        with monkeypatch.context() as failure:
            failure.setattr(client, "drawing_regenerate", switch_search_path)
            with pytest.raises(CadError, match="rolled back after external reference check failed.*catalog.asm.2") as rejected:
                svc.edit_existing(master, edits)
        assert repr(str(first_shim)) in rejected.value.hint and repr(str(other_shim)) in rejected.value.hint
        assert first_shim.read_bytes() == other_shim.read_bytes()
        assert "interface_export_pdf" not in names(client)
        assert {path.name: path.read_bytes() for path in work.iterdir()} == original
        assert not svc._session().edits and not client.resident
        library_choice = first_shim

    result = svc.edit_existing(master, edits)
    assert result["applied"] and result["rules"]["passed"]
    evidence = result["assembly_verification"]["line.asm.4"]
    assert evidence["before"]["interferences"] == evidence["after"]["interferences"] == []
    assert Path(evidence["before"]["file"]).name == "line.asm.3"
    assert Path(evidence["after"]["file"]).name == "line.asm.4"
    if edit_assembly:
        assert evidence["before"]["sha256"] != evidence["after"]["sha256"]
    else:
        assert str(work / "bracket.prt.4") not in evidence["after"]["references"]
        assert str(work / "bracket.prt.5") in evidence["after"]["references"]
    loaded = result["refreshed"][-1]["pdf_inspection"]["loaded_native_references"]
    assert loaded[str(work / "bracket.drw.3")] == [str(work / "line.asm.4")]
    expected = [work / ("bracket.prt.4" if edit_assembly else "bracket.prt.5"), work / "screw.prt.1"]
    if fault == "library_search_path":
        expected.append(catalog)
        assert loaded[str(catalog)] == [str(first_shim)]
        assert set(result["refreshed"][-1]["pdf_external_sha256"]) == {str(catalog), str(first_shim)}
    assert loaded[str(work / "line.asm.4")] == sorted(map(str, expected))
    assert drawing_pdf_bytes(title="bracket.drw.3") == (work / "bracket.pdf").read_bytes()


@pytest.mark.usefixtures("signed_commits")
def test_creo_rechecks_earlier_assembly_control_after_refreshing_a_part(creo_svc, tmp_path, monkeypatch):
    import json

    from cadmcp.changeset import _sha256

    svc, client = creo_svc
    source = tmp_path / "native"
    source.mkdir()
    assembly = {**ASM, "components": ["bracket.prt"], "dims": {"d1": 10.0}}
    for name, model in (("bracket.prt.4", PART), ("line.asm.3", assembly)):
        (source / name).write_text(repr(model), encoding="utf-8")
    svc.policy.read_allow = [source]
    svc.change_begin("Sequential", sources=[str(source)])
    work = svc._session().work
    true_open, true_regenerate = client.file_open, client.file_regenerate

    def open_from_disk(file_, dirname=None, **options):
        name = document_name(file_)
        if name not in client.resident:
            client.disk[name] = ast.literal_eval((Path(dirname) / file_).read_text(encoding="utf-8"))
        return true_open(file_, dirname=dirname, **options)

    monkeypatch.setattr(client, "file_open", open_from_disk)
    _simulate_creo_retrieval(client, monkeypatch, {})
    edited_assembly = svc.edit_existing("line.asm.3", [{"op": "set_dimension", "name": "d1", "value": 12}])
    assert edited_assembly["applied"] and edited_assembly["file"] == "line.asm.4"
    before = {path.name: path.read_bytes() for path in work.iterdir()}
    desired = [{"op": "set_dimension", "name": "d1", "value": 50.8}]

    def regenerate_with_drift(file_=None, **options):
        true_regenerate(file_=file_, **options)
        if file_ == "line.asm":
            client.session[file_]["dims"]["d1"] = 14.0

    with monkeypatch.context() as fault:
        fault.setattr(client, "file_regenerate", regenerate_with_drift)
        with pytest.raises(CadError, match="line.asm.5 lost a previously verified control") as rejected:
            svc.edit_existing("bracket.prt.4", desired)
    assert "expected 12.0, read 14.0" in rejected.value.hint
    assert {path.name: path.read_bytes() for path in work.iterdir()} == before
    assert set(svc._session().verified_native_edits) == {"line.asm.4"}

    part = svc.edit_existing("bracket.prt.4", desired)
    assert part["applied"] and part["refreshed"][0]["file"] == "line.asm.5"
    assert set(svc._session().verified_native_edits) == {"line.asm.5", "bracket.prt.5"}
    extra_iteration = work / "line.asm.6"
    extra_iteration.write_bytes((work / "line.asm.5").read_bytes())
    assert svc._edited_assembly_paths(svc._session(), svc._target().adapter) == {extra_iteration: "line.asm.6"}
    with pytest.raises(CadError, match="line.asm.5 differs from its verified native edit"):
        svc.commit("A")
    extra_iteration.unlink()
    check_assemblies(svc)
    published = Path(svc.commit("A")["release"])
    report = json.loads((published / "change_report.json").read_text(encoding="utf-8"))
    assert set(report["verified_native_edits"]) == {"line.asm.5", "bracket.prt.5"}
    proof = report["verified_native_edits"]["line.asm.5"]
    assert proof["sha256"] == _sha256(published / "line.asm.5")
    assert proof["configurations"][0]["commands"][0]["actual"] == 12.0


@pytest.mark.parametrize("failure", ["older-iteration", "workspace-copy", "retrieval-error"])
@pytest.mark.usefixtures("signed_commits")
def test_creo_publish_cold_reads_latest_iterations_and_retries(creo_svc, tmp_path, monkeypatch, failure):
    import json

    svc, client = creo_svc
    begin = svc.change_begin("Archive")
    work = Path(begin["workspace"]) / "work"
    for filename in ("bracket.prt.9", "bracket.prt.10", "line.asm.3", "line.asm.4", "bracket.drw.5", "bracket.drw.6"):
        (work / filename).write_text(filename, encoding="utf-8")
    outside = tmp_path / "library" / "catalog.asm.2"
    outside.parent.mkdir()
    leaf = outside.parent / "washer.prt.1"
    outside.write_text("library assembly", encoding="utf-8")
    leaf.write_text("library part", encoding="utf-8")
    svc.policy.read_allow.append(outside.parent)
    client.disk["catalog.asm"] = {**copy.deepcopy(ASM), "components": ["washer.prt"]}
    client.disk["washer.prt"] = copy.deepcopy(PART)
    client.disk["line.asm"]["components"] = ["bracket.prt", "catalog.asm"]
    client.disk["bracket.drw"]["models"] = ["line.asm"]
    client.file_open(outside.name, dirname=str(outside.parent))
    client.file_open(leaf.name, dirname=str(leaf.parent))
    library_session = {"catalog.asm": outside, "washer.prt": leaf}
    client.file_open("bracket.prt.9", dirname=str(work))
    client.creo_cd(str(tmp_path))

    overrides = {}
    if failure == "older-iteration":
        overrides["bracket.prt"] = lambda folder: folder / "bracket.prt.9"
    if failure == "workspace-copy":
        overrides["bracket.prt"] = work / "bracket.prt.10"
    if failure == "retrieval-error":
        client.retrieval_errors.add("line.asm")
    _simulate_creo_retrieval(client, monkeypatch, overrides)
    errors = {"older-iteration": "earlier iteration", "workspace-copy": "outside the package", "retrieval-error": "retrieval errors"}
    release = svc.policy.release_root / "Archive" / "A"
    with pytest.raises(CadError, match=errors[failure]):
        svc.commit("A")
    assert svc.change_status()["committed"] is None and not release.exists()
    assert not list(release.parent.glob(".cadmcp-release-*"))
    assert client.cwd == tmp_path.resolve() and client.resident == library_session

    overrides.clear()
    client.retrieval_errors.clear()
    result = svc.commit("A")
    assert Path(result["release"]) == release and result["rewritten_references"] == 0
    manifest = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    report = manifest["release_references"]
    assert sorted(report) == ["bracket.drw.6", "bracket.prt.10", "line.asm.4"]
    assert report["bracket.drw.6"]["internal"] == ["line.asm.4"]
    assert report["line.asm.4"]["internal"] == ["bracket.prt.10"]
    assert report["line.asm.4"]["external"] == [str(outside.resolve())]
    assert manifest["external_native_references"] == {str(outside): [str(leaf)]}
    assert result["external_native_sha256"] == {str(path): sha256(path.read_bytes()).hexdigest() for path in (outside, leaf)}
    assert all((release / rel).read_bytes() == (work / rel).read_bytes() for rel in report)
    assert client.cwd == tmp_path.resolve() and client.resident == library_session
    assert "file_save" not in names(client)
    original = leaf.read_bytes()
    leaf.write_bytes(b"library part changed")
    with pytest.raises(CadError, match="washer.prt.1 differs from its recorded SHA-256"):
        svc.change_begin("Archive", base_revision="A")
    assert client.resident == library_session

    leaf.write_bytes(original)
    with pytest.raises(CadError, match="published files already loaded"):
        svc.change_begin("Archive", base_revision="A")
    assert client.resident == library_session
    client.file_erase()
    overrides.update({"catalog.asm": outside, "washer.prt": leaf})
    box = {f"{axis}{limit}": value for axis in "xyz" for limit, value in (("min", 0), ("max", 1))}
    monkeypatch.setattr(client, "geometry_bound_box", lambda **_options: box, raising=False)
    monkeypatch.setattr(client, "drawing_list_views", lambda **_options: ["Front"], raising=False)
    properties = client.file_massprops
    monkeypatch.setattr(client, "file_massprops", lambda file_=None: {**properties(file_), "volume": 1.0})
    restored = svc.change_begin("Archive", base_revision="A")
    assert restored["external_native_references_verified"] and not client.resident


def test_creo_reference_scan_leaves_preexisting_documents_loaded(creo, monkeypatch):
    ad, client, tmp = creo
    client.disk["bracket.drw"]["models"] = ["line.asm"]
    client.file_open("bracket.prt", dirname=tmp)
    file_open = client.file_open

    def open_with_children(file_, **args):
        result = file_open(file_, **args)
        if file_ == "bracket.drw":
            file_open("line.asm", **args)
        return result

    monkeypatch.setattr(client, "file_open", open_with_children)
    assert ad.references(tmp / "bracket.drw") == ["line.asm"]
    assert list(client.resident) == ["bracket.prt"]
    assert [args["file_"] for call, args in client.calls if call == "file_erase"] == ["bracket.drw", "line.asm"]
