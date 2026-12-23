"""Creo TOOLKIT 装配：假 cadmcp_tk（按 docs/CREO_TOOLKIT.md §3.4 校验）+ 假 creopyson，经服务端到端建装配。"""
import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from cylinder_station import ASSEMBLY, BASE_PLATE, MOUNT_PLATE
from fake_creopyson import document_name, install_fake_creopyson, native_fixture
from fake_pdf import drawing_pdf_views
from fake_toolkit import FakeToolkit

from cadmcp.adapters.creo.adapter import CreoAdapter
from cadmcp.adapters.creo.compile import compile_assembly_tk
from cadmcp.errors import CadError
from cadmcp.gateway.service import Target
from cadmcp.ir import AssemblySpec, DrawingSpec, PartSpec
from cadmcp.ir.assembly_resolve import resolve_assembly
from release_checks import check_assemblies


@pytest.fixture
def creo():
    saved = sys.modules.get("creopyson")
    fake = install_fake_creopyson()
    yield fake
    if saved is None:
        sys.modules.pop("creopyson", None)
    else:
        sys.modules["creopyson"] = saved


@pytest.fixture
def tk():
    f = FakeToolkit()
    yield f
    f.close()


@pytest.fixture
def creo_svc(svc, creo, tk):
    tk.creo = creo
    ad = CreoAdapter("10.0", toolkit={"host": "127.0.0.1", "port": tk.port, "timeout": 5})
    svc.targets = {"creo-tk": Target("creo-tk", ad)}
    svc.active_target = "creo-tk"
    return svc


def _build_station(svc):
    svc.change_begin("CS", existing="new")
    for d in (BASE_PLATE, MOUNT_PLATE):
        svc.build(PartSpec.model_validate(d))
    return svc.build(AssemblySpec.model_validate(ASSEMBLY))


def test_assembly_end_to_end(creo_svc, tk):
    r = _build_station(creo_svc)
    assert r["ok"], r
    published = Path(r["file"])
    assert published.name.endswith(".asm.1") and published.is_file()
    adds = [a for c, a in tk.calls if c == "asm.add_component"]
    spec = AssemblySpec.model_validate(ASSEMBLY)
    names = [a["name"] for a in adds]
    assert len(adds) >= len(spec.components) and "base" in names and "cyl" in names
    assert all(len(a["transform"]) == 4 and all(len(row) == 4 for row in a["transform"]) for a in adds)
    assert all(a["file"].lower().endswith(".prt.1") and Path(a["file"]).is_file() for a in adds)
    # 库件没有原生模型 → 平台先经 TOOLKIT 建占位零件，再装入
    assert any("PH_" in a["file"].upper() or "ph_" in a["file"] for a in adds)
    by = {a["name"]: a for a in adds}
    assert by["postL"]["csys"] == {"ref": "CS_End0", "target": "base", "target_ref": "CS_PostL"}
    screws = [a for n, a in by.items() if n.startswith("screw")]
    assert screws and all(a["csys"] is None for a in screws)  # 有偏移：位姿已含在 transform，直接固定
    assert by["base"]["csys"] is None
    cmds = tk.cmds()
    assert cmds.index("asm.new") < cmds.index("asm.interference") < len(cmds) - 1 and cmds[-1] == "model.save"


def test_interference_readback_shape(creo, tk, tmp_path, svc):
    tk.creo = creo
    tk.interference = [{"components": ["mount", "cyl"], "volume_mm3": 12.345}]
    ad = CreoAdapter("10.0", toolkit={"host": "127.0.0.1", "port": tk.port, "timeout": 5})
    svc.targets = {"creo-tk": Target("creo-tk", ad)}
    svc.active_target = "creo-tk"
    _build_station(svc)
    # 与 SW 执行器回读同形：{"components": [...], "volume_mm3": v}
    m = svc._get(ASSEMBLY["name"])
    assert m is not None
    measured = svc.interference(m.name)
    assert measured["method"] == "exact" and measured["count"] == 1
    assert measured["interferences"] == [{"components": ["mount", "cyl"], "volume_mm3": 12.345}]
    tk.interference = []
    assert svc.interference(m.name)["count"] == 0
    tk.interference = [{"components": ["mount", "cyl"], "volume_mm3": 12.345}]
    ops = compile_assembly_tk(AssemblySpec.model_validate(ASSEMBLY), resolve_assembly(
        AssemblySpec.model_validate(ASSEMBLY), svc._source_info), {c: "x.prt" for c in
                                                                   [c["id"] for c in ASSEMBLY["components"]]})
    assert ops[-2].op == "tk.asm.interference"
    from cadmcp.adapters.creo.toolkit import ToolkitClient, run_tk_ops
    ad.unload_generated([m.file])
    res = run_tk_ops(ToolkitClient("127.0.0.1", tk.port, timeout=5), ops, tmp_path, "X")
    assert res["status"] == "ok", res
    assert res["readback"]["interferences"] == [{"components": ["mount", "cyl"], "volume_mm3": 12.3}]


def test_creo_coordinate_mate_handles_spaced_and_omitted_array_occurrences(creo_svc):
    _build_station(creo_svc)
    raw = deepcopy(ASSEMBLY)
    component = next(comp for comp in raw["components"] if comp["id"] == "postL")
    component["array"] = {"count": 2, "step": [18, 0, 0]}
    spec = AssemblySpec.model_validate(raw)
    resolved = resolve_assembly(spec, creo_svc._source_info)
    files = {comp.id: f"{comp.id}.prt" for comp in spec.components}
    ops = compile_assembly_tk(spec, resolved, files)
    first, spaced = [op.args for op in ops if op.op == "tk.asm.add_component" and op.args["name"].startswith("postL#")]
    assert first["csys"]["target"] == "base" and spaced["csys"] is None
    assert spaced["transform"][0][3] - first["transform"][0][3] == pytest.approx(18)
    component["array"]["count"] = 0
    copy_component = next(comp for comp in raw["components"] if comp["id"] == "postR")
    copy_component["place"]["to"] = "postL.CS_Origin"
    spec = AssemblySpec.model_validate(raw)
    ops = compile_assembly_tk(spec, resolve_assembly(spec, creo_svc._source_info), files)
    remaining, = [op.args for op in ops if op.op == "tk.asm.add_component" and op.args["name"] == "postR"]
    assert remaining["csys"] is None


def test_failure_and_capabilities(creo, tk, tmp_path):
    ad = CreoAdapter("10.0", toolkit={"host": "127.0.0.1", "port": tk.port, "timeout": 5})
    assert ad.capabilities()["build_assembly"] == "partial"
    assert CreoAdapter("10.0").capabilities()["build_assembly"] == "none"
    with pytest.raises(CadError) as e:
        CreoAdapter("10.0").build_assembly(None, None, tmp_path, {})
    assert e.value.code == "CAPABILITY_UNSUPPORTED"


def test_add_component_failure_is_error(creo_svc, tk):
    tk.fail.add("asm.add_component")
    with pytest.raises(CadError) as e:
        _build_station(creo_svc)
    assert e.value.code == "NATIVE_ERROR" and "asm.add_component" in e.value.message
    assert "asm.interference" not in tk.cmds()


def test_creo_step_delivery_uses_current_archived_iterations(creo_svc, creo, tk, tmp_path, monkeypatch):
    from cadmcp import step_delivery
    from scripts.win.accept_commercial import file_digest, fixture

    svc = creo_svc
    svc.change_begin("StepIterations")
    plate, pad, assembly = fixture("iteration")
    assembly["parameters"]["Seat"] = -6
    for spec in (plate, pad):
        svc.build(PartSpec.model_validate(spec))
    old = Path(svc.build(AssemblySpec.model_validate(assembly))["file"])
    svc.set_parameters(plate["name"], {"Thickness": 12})
    current = Path(svc.get_model(assembly["name"])["file"])
    assert current.name.endswith(".asm.2") and old.is_file()
    release = svc.policy.release_root / "StepIterations" / "A"

    class Validator:
        def info(self):
            return {"cad": "freecad"}

        def inspect_step(self, output, reference):
            assert output == release / "step" / f"{assembly['name']}.step"
            assert output.read_bytes().startswith(b"ISO-10303-21;")
            assert reference["parts"][plate["name"]]["plan"]["operations"][0]["depth"] == 12
            solids = [{"role": row["role"]} for row in reference["instances"]]
            return {"solid_count": len(solids), "solids": solids}

    svc.policy.step_validator_config = tmp_path / "freecad.yaml"
    monkeypatch.setattr(step_delivery, "load_step_validator", lambda path: Validator())
    check_assemblies(svc)
    creo.skip_export = True
    with pytest.raises(CadError, match="did not create a valid step export"):
        svc.commit("A", step_models=[assembly["name"]])
    assert not release.exists() and not creo.resident

    creo.skip_export = False
    published = svc.commit("A", step_models=[assembly["name"]])
    relative, = published["published_steps"].values()
    report = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    proof = report["verified_step_exports"][current.name]
    assert proof["step"] == {"file": relative, "sha256": file_digest(release / relative)}
    assert set(proof["native_sha256"]) == set(published["published_files"].values())
    assert old.name not in proof["native_sha256"] and proof["geometry"]["solid_count"] == 2 and not creo.resident

    creo.boxes[document_name(current.name)] = {"xmin": -40, "xmax": 40, "ymin": -6, "ymax": 12, "zmin": -25, "zmax": 25}
    creo.boxes[f"{pad['name']}.prt"] = {"xmin": -10, "xmax": 10, "ymin": 0, "ymax": 6, "zmin": -9, "zmax": 9}
    creo.volumes[f"{pad['name']}.prt"] = 2160
    package = svc.pack_release("StepIterations", "A")
    pack = Path(package["directory"])
    incoming = pack.rename(pack.with_name("incoming"))
    receiving = svc._session().out / "received" / "StepIterations" / "A"
    original_result = tk._result

    def changed_constraint(cmd, args):
        result = original_result(cmd, args)
        if cmd == "asm.occurrences" and args.get("include_constraints"):
            rows = [dict(row) for row in result["occurrences"]]
            rows[0]["constraints"] = [{"type": 0, "attributes": 0}]
            return {**result, "occurrences": rows}
        return result

    monkeypatch.setattr(tk, "_result", changed_constraint)
    with pytest.raises(CadError, match="changed its native assembly features or constraints"):
        svc.receive_delivery(str(incoming))
    assert not receiving.exists() and not creo.resident
    monkeypatch.setattr(tk, "_result", original_result)
    receipt = svc.receive_delivery(str(incoming))
    assert receipt["files"][current.name]["native_readback"] == package["files"][current.name]["native_readback"]
    assert svc.change_begin("StepIterations", base_delivery=str(receiving))["base_revision"] == "A"


@pytest.mark.usefixtures("signed_commits")
def test_creo_release_checks_planned_views_on_the_stamped_pdf(creo_svc, creo, tk, tmp_path, monkeypatch):
    from functools import partial

    import anyio

    from cadmcp.adapters.creo.drawing import overall_dimension_bindings
    from cadmcp.adapters.creo.revision import parameters
    from cadmcp.drawing_quality import planned_drawing_lengths
    from cadmcp.gateway.server import init
    from cadmcp.ir.drawing import view_paper_bounds
    from scripts.win.accept_commercial import exercise_mcp_delivery, file_digest, fixture, mcp_call, require_relocated_drawing_prints

    svc = creo_svc
    svc.change_begin("PrintedViews")
    name = svc.build(PartSpec.model_validate(fixture("creoprint")[0]))["name"]
    drawing = svc.build(DrawingSpec(model=name, views=[{"type": "front"}, {"type": "top"}]))
    working = Path(drawing["file"])
    plan = svc.get_model(drawing["name"])["plan"]
    lengths = planned_drawing_lengths(svc._get(drawing["name"]).resolved)
    omitted_view = "front"
    exported_iterations = []

    def export_pdf(*, file_, dirname, filename):
        exported_iterations.append(creo.resident[file_.casefold()].name)
        (Path(dirname) / filename).write_bytes(drawing_pdf_views(plan["sheet_size"], plan["views"], omit=omitted_view))

    monkeypatch.setattr(creo, "interface_export_pdf", export_pdf)
    release = svc.policy.release_root / "PrintedViews" / "A"
    original = working.read_bytes()
    with pytest.raises(CadError, match="failed print validation") as rejected:
        svc.commit("A", verify_drawing_views=True)
    assert "incomplete printed view 'front'" in rejected.value.hint
    assert not release.exists() and working.read_bytes() == original

    omitted_view = None
    complete_regeneration = False
    bad_outline = True
    wrong_projection = False
    stale_length = False
    replace_length = False
    swap_saved_length = False
    retarget_drawing = None
    original_result = tk._result
    adapter = svc._target().adapter
    original_cold = adapter.read_cold_native

    def cold(path, expected):
        native = original_cold(path, expected)
        if swap_saved_length and path.parent == release and native["kind"] == "drawing":
            binding = native["overall_dimension_bindings"]["overall_z"]
            dimension = next(row for row in native["dimensions"] if row["id"] == binding["id"])
            binding["id"] += 100
            dimension.update(id=binding["id"], name=f"ad{binding['id']}")
        return native

    def regenerate(cmd, args):
        if cmd == "drw.projection" and "projection" not in args:
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            assert loaded.parent in {release, working.parent} and not (release / "change_report.json").exists()
            if wrong_projection:
                return {"projection": "third_angle"}
        if cmd == "drw.regenerate":
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            assert loaded.parent == release and not (release / "change_report.json").exists()
            return {"sheet_count": int(complete_regeneration)}
        if cmd == "drw.readback" and "layout_views" in args:
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            assert loaded.parent in {release, working.parent} and not (release / "change_report.json").exists()
            outlines = {name: view_paper_bounds(view["origin_on_sheet"], view["size_mm"])
                        for name, view in zip(args["layout_views"], plan["views"], strict=True)}
            if bad_outline:
                outlines[args["layout_views"][0]] = (-2, 20, 60, 60)
            return {**original_result(cmd, args), "sheet_size_mm": plan["sheet_size"], "view_outlines_mm": outlines}
        if cmd == "drw.annotations":
            result = original_result(cmd, args)
            logical = document_name(working.name)
            bindings = overall_dimension_bindings(parameters(creo, logical)) or {}
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            for ref, binding in bindings.items():
                value = lengths[ref]["value_mm"] + int(stale_length and loaded.parent == release and ref == "overall_z")
                native_id = binding["id"] + (100 if replace_length and ref == "overall_z" else 0)
                first_target = f"{ref} other edge" if retarget_drawing == loaded.parent and ref == "overall_z" else f"{ref} first edge"
                targets = {"attachment_targets": [f"{ref} second edge", first_target]} if args.get("include_dimension_targets") else {}
                result["dimensions"].append({"id": native_id, "name": f"ad{native_id}", "view": binding["view"],
                                             "kind": "linear", "value_mm": value, "drawing_owned": True,
                                             "associative": True, "nominal": True, **targets})
            return result
        return original_result(cmd, args)

    monkeypatch.setattr(tk, "_result", regenerate)
    monkeypatch.setattr(adapter, "read_cold_native", cold)
    with pytest.raises(CadError, match="did not regenerate every sheet"):
        svc.commit("A", verify_drawing_freshness=True)
    assert not release.exists() and not creo.resident and working.read_bytes() == original
    complete_regeneration = True
    with pytest.raises(CadError, match="native layout verification failed") as rejected:
        svc.commit("A", verify_drawing_views=True, verify_native_layout=True)
    assert "left 2 mm" in rejected.value.hint
    assert not release.exists() and not creo.resident and working.read_bytes() == original
    bad_outline = False
    wrong_projection = True
    with pytest.raises(CadError, match="native layout verification failed") as rejected:
        svc.commit("A", verify_drawing_views=True, verify_native_layout=True)
    assert "native projection 'third_angle' differs from planned 'first_angle'" in rejected.value.hint
    assert not release.exists() and not creo.resident and working.read_bytes() == original
    wrong_projection = False
    stale_length = True
    with pytest.raises(CadError, match="native dimension verification failed") as rejected:
        svc.commit("A", verify_drawing_dimensions=True)
    assert "overall_z lost its original" in rejected.value.hint
    assert not release.exists() and not creo.resident and working.read_bytes() == original
    stale_length = False
    swap_saved_length = True
    with pytest.raises(CadError, match="native dimension verification failed") as rejected:
        svc.commit("A", verify_drawing_dimensions=True)
    assert "overall_z changed its native dimension binding or view" in rejected.value.hint
    assert not release.exists() and not creo.resident and working.read_bytes() == original
    swap_saved_length = False
    retarget_drawing = release
    with pytest.raises(CadError, match="native dimension verification failed") as rejected:
        svc.commit("A", verify_drawing_dimensions=True)
    assert "overall_z changed native dimension attachments" in rejected.value.hint
    assert not release.exists() and not creo.resident and working.read_bytes() == original
    retarget_drawing = None
    committed = svc.commit("A", verify_drawing_views=True, verify_drawing_freshness=True, verify_drawing_dimensions=True)
    archived = committed["published_files"][drawing["name"]]
    assert int(archived.rsplit(".", 1)[1]) > int(working.suffix[1:])
    assert exported_iterations[-3:] == [archived, archived, archived]
    assert committed["regenerated_drawings"] == [archived]
    assert committed["verified_native_drawing_layouts"] == [archived]
    assert committed["verified_drawing_dimensions"] == [archived]
    assert set(committed["verified_drawing_views"][drawing["name"]]) == {"front", "top"}
    replace_length = True
    with pytest.raises(CadError, match="overall_z lost its original"):
        svc.pack_release("PrintedViews", "A")
    assert not (svc._session().out / "deliveries" / "PrintedViews" / "A").exists() and not creo.resident
    replace_length = False
    omitted_view = "front"
    with pytest.raises(CadError, match="differs from its companion PDF"):
        svc.pack_release("PrintedViews", "A")
    assert not (svc._session().out / "deliveries" / "PrintedViews" / "A").exists() and not creo.resident
    omitted_view = None
    archive = json.loads((release / "change_report.json").read_text(encoding="utf-8"))
    layout = archive["release_references"][archived]["native_drawing_layout"]
    assert layout["sheet_size_mm"] == list(plan["sheet_size"]) and len(layout["views"]) == 2
    assert layout["projection"] == layout["planned_projection"] == "first_angle"
    assert set(layout["native_sha256"]) == {archived, committed["published_files"][name]}
    proof = archive["release_references"][archived]["drawing_dimension_verification"]
    assert proof["native_sha256"] == layout["native_sha256"] and archived != working.name
    assert all(row["native_binding"] and type(row["native_id"]) is int for row in proof["measurements"])
    assert all(row["attachment_targets"] == [f"{row['ref']} first edge", f"{row['ref']} second edge"] for row in proof["measurements"])
    assert proof["working"]["measurements"] == proof["measurements"]
    component = Path(svc.get_model(name)["file"])
    assert proof["working"]["native_sha256"] == {path.name: file_digest(path) for path in (working, component)}
    output = tmp_path / "evidence"
    output.mkdir()
    steps = {"steps": []}
    transport = anyio.run(exercise_mcp_delivery, partial(mcp_call, init(svc), steps), output, release, archive)
    assert [step["tool"] for step in steps["steps"]] == ["cad_pack_release", "cad_receive_delivery"]
    package = json.loads((output / transport["pack_report"]).read_text(encoding="utf-8"))
    assert package["files"][archived]["references"] == [committed["published_files"][name]]
    assert package["files"][archived]["rewritten_references"] == 0
    pdf = committed["published_pdfs"][drawing["name"]]
    incoming = Path(transport["transferred_directory"])
    assert not Path(package["prepared_at"]).exists() and (incoming / pdf).read_bytes() == (release / pdf).read_bytes()
    receipt = json.loads((output / transport["receive_report"]).read_text(encoding="utf-8"))
    received = Path(transport["received_directory"])
    assert receipt["drawing_dimension_verifications"] == package["drawing_dimension_verifications"] == {archived: proof}
    assert receipt["files"][archived]["references"] == [committed["published_files"][name]]
    assert receipt["files"][archived]["rewritten_references"] == 0
    assert (received / archived).read_bytes() == (incoming / archived).read_bytes()
    assert (received / pdf).read_bytes() == (incoming / pdf).read_bytes()
    proof = receipt["drawing_print_verifications"][archived]
    assert proof == package["drawing_print_verifications"][archived]
    assert proof["rendered_pages_match"] and proof["page_count"] == 1
    assert proof["native_sha256"] == {item: receipt["files"][item]["sha256"] for item in (archived, committed["published_files"][name])}
    assert proof["pdf"] == {"file": pdf, "sha256": receipt["files"][pdf]["sha256"]}
    assert not creo.resident

    received_hashes = {name: file_digest(received / name) for name in receipt["files"]}
    other_vault = release.parent.parent / "recipient-vault"
    monkeypatch.setattr(svc.policy, "release_root", other_vault)
    replace_length = True
    previous = svc.change_status()["change_id"]
    with pytest.raises(CadError, match="restored workspace drawing dimensions differ") as rejected:
        svc.change_begin("PrintedViews", base_delivery=str(received))
    assert "overall_z lost its original" in rejected.value.hint
    assert not creo.resident and svc.change_status()["change_id"] == previous
    replace_length = False
    omitted_view = "front"
    with pytest.raises(CadError, match="restored workspace drawing prints differ"):
        svc.change_begin("PrintedViews", base_delivery=str(received))
    assert not creo.resident and svc.change_status()["change_id"] == previous
    omitted_view = None
    resumed = svc.change_begin("PrintedViews", base_delivery=str(received))
    assert resumed["base_revision"] == "A" and set(resumed["restored_models"]) == {name, drawing["name"]}
    assert resumed["base_delivery"] == {"delivery_report_sha256": transport["receive_report_sha256"],
                                        "archive_manifest_sha256": transport["archive_manifest_sha256"]}
    assert Path(resumed["restored_pdfs"][drawing["name"]]).read_bytes() == (received / pdf).read_bytes()
    assert resumed["restored_drawing_print_verifications"] == {archived: proof}
    assert resumed["restored_drawing_dimension_verifications"] == receipt["drawing_dimension_verifications"]
    restored_root = Path(resumed["workspace"]) / "work"
    require_relocated_drawing_prints(archive, resumed["restored_drawing_print_verifications"],
                                    {name: file_digest(restored_root / name) for name in archive["native_sha256"].keys() | {pdf}})
    change = svc.set_parameters(name, {"Thickness": 12})
    assert change["rules"]["passed"] and change["rebuilt_dependents"] == [drawing["name"]]
    plan = svc.get_model(drawing["name"])["plan"]
    index = other_vault / "PrintedViews" / "revisions.json"
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps([{**committed["revision_entry"], "description": "Conflict"}]), encoding="utf-8")
    with pytest.raises(CadError, match="conflicts with the received delivery"):
        svc.commit("B")
    index.unlink()
    revised = svc.commit("B", by="Receiver", verify_drawing_views=True)
    root = Path(revised["release"])
    report = json.loads((root / "change_report.json").read_text(encoding="utf-8"))
    assert report["base_revision"] == "A" and report["base_delivery"] == resumed["base_delivery"]
    restored, = [entry for entry in report["history"] if entry["op"] == "restore_delivery"]
    assert restored["result"]["drawing_print_verifications"] == resumed["restored_drawing_print_verifications"]
    assert restored["result"]["drawing_dimension_verifications"] == resumed["restored_drawing_dimension_verifications"]
    assert report["revision_history"] == [committed["revision_entry"], revised["revision_entry"]]
    assert json.loads(index.read_text(encoding="utf-8")) == report["revision_history"]
    assert (root / revised["published_pdfs"][drawing["name"]]).is_file()
    assert not (root.parent / "A").exists()
    assert {name: file_digest(received / name) for name in receipt["files"]} == received_hashes


@pytest.mark.usefixtures("signed_commits")
def test_rebuild_releases_references_before_parts_and_publishes_updated_drawings(creo_svc, creo, tk):
    svc = creo_svc
    _build_station(svc)
    part, assembly = BASE_PLATE["name"], ASSEMBLY["name"]
    drawing_names = []
    for name in (part, MOUNT_PLATE["name"], assembly):
        drawing_names.append(svc.build(DrawingSpec(model=name))["name"])
    independent = native_fixture(svc._session().root / "independent.prt.1")
    creo.resident["independent.prt"] = independent
    old_files = {n: Path(svc.get_model(n)["file"]) for n in (part, assembly, *drawing_names)}
    placeholder_creations = [a["name"] for op, a in tk.calls if op == "model.new_part" and a["name"].startswith("PH_")]

    cursor = len(creo.calls)
    updated = svc.set_parameters(part, {"T": 20})
    affected = [part, *updated["rebuilt_dependents"]]
    assert set(affected) == {part, assembly, drawing_names[0], drawing_names[2]}
    assert [args["file_"].lower() for op, args in creo.calls[cursor:] if op == "file_erase"] == [
        document_name(old_files[n].name).lower() for n in reversed(affected)
    ]
    assert creo.resident["independent.prt"] == independent
    for name in affected:
        assert Path(svc.get_model(name)["file"]) == old_files[name].with_suffix(".2")
        assert old_files[name].is_file()
    assert [a["name"] for op, a in tk.calls if op == "model.new_part" and a["name"].startswith("PH_")] == placeholder_creations
    assert svc.get_model(part)["spec"]["parameters"]["T"] == 20

    check_assemblies(svc)
    committed = svc.commit("A")
    release = Path(committed["release"])
    for name in drawing_names:
        drawing = svc.get_model(name)
        file = Path(drawing["file"])
        archived = release / committed["published_files"][name]
        assert archived.name == file.with_suffix(f".{int(file.suffix[1:]) + 1}").name
        assert not drawing["plan"]["title_block"].get("revision")
        assert any(op == "parameter_set" and args["file_"] == document_name(file.name)
                   and args["name"] == "CADMCP_REVISION" and args["value"] == "A" for op, args in creo.calls)
        assert archived.is_file()
    assert creo.resident["independent.prt"] == independent


def test_failed_dependent_rebuild_blocks_stale_export_and_can_retry(creo_svc, tk):
    svc = creo_svc
    _build_station(svc)
    part, assembly = BASE_PLATE["name"], ASSEMBLY["name"]
    old = Path(svc.get_model(assembly)["file"])
    tk.fail.add("asm.add_component")
    with pytest.raises(CadError, match="asm.add_component"):
        svc.set_parameters(part, {"T": 20})
    assert old.is_file() and svc.get_model(assembly)["needs_rebuild"]
    assert not svc.validate()["gates"]["regen_ok"]
    with pytest.raises(CadError, match="needs rebuild"):
        svc.export(assembly, "step")
    with pytest.raises(CadError, match="needs rebuild"):
        svc.commit("A")
    tk.fail.remove("asm.add_component")
    assert svc.set_parameters(part, {"T": 20})["rebuilt_dependents"] == [assembly]
    assert svc.validate()["gates"]["regen_ok"]
    assert not svc.get_model(assembly).get("needs_rebuild")


def test_creo_project_parameter_change_preserves_working_iterations_and_allows_retry(creo_svc, creo, tk):
    svc = creo_svc
    svc.change_begin("CreoProjectParameters")
    for spec in (BASE_PLATE, MOUNT_PLATE):
        svc.build(PartSpec.model_validate(spec))
    project_assembly = AssemblySpec.model_validate(ASSEMBLY).model_dump()
    post = next(component for component in project_assembly["components"] if component["id"] == "postL")
    post["place"]["offset"] = [0, 0, "H - 250"]
    svc.build(AssemblySpec.model_validate(project_assembly))
    part, assembly = BASE_PLATE["name"], ASSEMBLY["name"]
    drawing = svc.build(DrawingSpec(model=assembly))["name"]
    updates = {assembly: {"H": 252}, part: {"T": 20}}
    session = svc._session()
    independent = native_fixture(session.root / "independent.prt.1")
    creo.resident["independent.prt"] = independent
    paths = {name: Path(svc.get_model(name)["file"]) for name in (part, assembly, drawing)}
    snapshot = {path: path.read_bytes() for path in session.work.rglob("*") if path.is_file()}

    paths[drawing].write_bytes(snapshot[paths[drawing]] + b"\nManual drawing edit")
    with pytest.raises(CadError, match=f"{drawing} cannot be safely rebuilt"):
        svc.set_project_parameters(updates)
    assert paths[drawing].read_bytes().endswith(b"Manual drawing edit")
    assert session.checkpoints == ["begin"]
    paths[drawing].write_bytes(snapshot[paths[drawing]])

    tk.fail.add("asm.add_component")
    with pytest.raises(CadError, match="asm.add_component"):
        svc.set_project_parameters(updates)
    assert not any(svc.get_model(name).get("needs_rebuild") for name in paths)
    assert {name: Path(svc.get_model(name)["file"]) for name in paths} == paths
    assert {path: path.read_bytes() for path in session.work.rglob("*") if path.is_file()} == snapshot
    assert creo.resident["independent.prt"] == independent
    assert svc.get_model(assembly)["spec"]["parameters"]["H"] == 250

    tk.fail.remove("asm.add_component")
    cursor = len(tk.calls)
    result = svc.set_project_parameters(updates)
    assert result["applied"] and result["rebuilt_order"] == [part, assembly, drawing]
    assert result["rebuilt_dependents"] == [drawing]
    assert svc.get_model(part)["spec"]["parameters"]["T"] == 20
    assert svc.get_model(assembly)["spec"]["parameters"]["H"] == 252
    moved, = [args for op, args in tk.calls[cursor:] if op == "asm.add_component" and args["name"] == "postL"]
    assert moved["transform"][2][3] == 22
    assert all(Path(svc.get_model(name)["file"]) == path.with_suffix(".2") for name, path in paths.items())
    assert creo.resident["independent.prt"] == independent


def test_creo_project_interference_gate_measures_the_new_saved_iteration(creo_svc, creo, tk, monkeypatch):
    from cadmcp.adapters.creo.drawing import overall_dimension_bindings
    from cadmcp.adapters.creo.revision import parameters
    from cadmcp.changeset import _sha256
    from scripts.win.accept_commercial import fixture

    svc = creo_svc
    adapter = svc._target().adapter
    build_drawing = adapter.build_drawing
    plans = {}

    def build(plan, source, work, model):
        result = build_drawing(plan, source, work, model)
        plans[result.path] = plan
        return result

    monkeypatch.setattr(adapter, "build_drawing", build)
    plate, pad, assembly = fixture("ClearanceGate")
    svc.change_begin("CreoProjectInterference")
    for spec in (plate, pad):
        svc.build(PartSpec.model_validate(spec))
    svc.build(AssemblySpec.model_validate(assembly))
    drawing = svc.build(DrawingSpec(model=assembly["name"]))
    session = svc._session()
    pdf = session.work / f"{drawing['name']}.pdf"
    pdf.write_bytes(b"previous work print")
    before = {path: path.read_bytes() for path in session.work.iterdir() if path.is_file()}

    missing_view = True
    stale_length = True
    exports = []
    measurements = []
    build_pdf = creo.interface_export_pdf
    original_result = tk._result

    def readback(command, args):
        result = original_result(command, args)
        if command == "drw.readback" and "layout_views" in args:
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            result.update(sheet_size_mm=list(plans[loaded].sheet_size),
                          view_outlines_mm={name: [5, 5, 45, 45] for name in args["layout_views"]})
        if command == "drw.annotations":
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            measurements.append(loaded)
            bindings = overall_dimension_bindings(parameters(creo, document_name(loaded.name)))
            for dim in plans[loaded].dims:
                if dim.ref in bindings:
                    binding = bindings[dim.ref]
                    value = dim.value - (2 if stale_length and dim.ref == "overall_z" else 0)
                    result["dimensions"].append({"id": binding["id"], "name": f"ad{binding['id']}", "view": binding["view"],
                                                 "kind": "linear", "value_mm": value, "drawing_owned": True,
                                                 "associative": True, "nominal": True})
        return result

    def export_pdf(*, file_, dirname, filename):
        if Path(dirname) == session.work:
            return build_pdf(file_=file_, dirname=dirname, filename=filename)
        path = creo.resident[document_name(file_).casefold()]
        exports.append(path)
        plan = plans[path]
        views = [{"type": view.type, "origin_on_sheet": view.origin_on_sheet, "size_mm": view.size_mm} for view in plan.views]
        (Path(dirname) / filename).write_bytes(drawing_pdf_views(tuple(plan.sheet_size), views,
                                                                omit="iso" if missing_view else None))

    monkeypatch.setattr(creo, "interface_export_pdf", export_pdf)
    monkeypatch.setattr(tk, "_result", readback)
    updates = {assembly["name"]: {"Seat": -4}, plate["name"]: {"Thickness": 12}}
    gates = {"require_clear_assemblies": True, "verify_drawing_pdfs": True, "verify_drawing_dimensions": True}
    tk.interference = [{"components": ["base", "pad"], "component_paths": [[10], [11]], "volume_mm3": 720}]
    with pytest.raises(CadError, match="has native interference") as rejected:
        svc.set_project_parameters(updates, **gates)
    assert "720" in rejected.value.hint
    proof = rejected.value.to_dict()["error"]["details"]["assembly_verification"]
    assert proof["interferences"][0]["volume_mm3"] == 720 and proof["workspace_file"].endswith(".asm.2")
    assert before == {path: path.read_bytes() for path in session.work.iterdir() if path.is_file()}
    assert svc.get_model(assembly["name"])["spec"]["parameters"]["Seat"] == -8
    assert svc.get_model(drawing["name"])["file"] == drawing["file"] and not exports

    tk.interference = []
    updates[assembly["name"]]["Seat"] = -6
    with pytest.raises(CadError, match="failed print validation"):
        svc.set_project_parameters(updates, **gates)
    assert before == {path: path.read_bytes() for path in session.work.iterdir() if path.is_file()}
    assert svc.get_model(drawing["name"])["file"] == drawing["file"]

    missing_view = False
    with pytest.raises(CadError, match="failed native drawing verification") as rejected:
        svc.set_project_parameters(updates, **gates)
    assert "overall_z lost its original associative nominal dimension of 18 mm" in rejected.value.hint
    assert before == {path: path.read_bytes() for path in session.work.iterdir() if path.is_file()}
    assert svc.get_model(drawing["name"])["file"] == drawing["file"]
    stale_length = False
    result = svc.set_project_parameters(updates, **gates)
    proof = result["assembly_verification"][assembly["name"]]
    files = {spec["name"]: Path(svc.get_model(spec["name"])["file"]) for spec in (plate, pad, assembly)}
    assert proof["count"] == 0 and proof["method"] == "exact"
    assert proof["workspace_file"].endswith(".asm.2")
    assert proof["native_sha256"] == {str(path): _sha256(path) for path in files.values()}
    assert files[plate["name"]].name.endswith(".prt.2") and files[pad["name"]].name.endswith(".prt.1")
    pdf_proof = result["drawing_pdf_inspection"][drawing["name"]]
    saved = Path(svc.get_model(drawing["name"])["file"])
    assert exports == [saved, saved, saved] and measurements == [saved, saved] and saved.name.endswith(".drw.2")
    assert pdf_proof["native_sha256"] == {**proof["native_sha256"], str(saved): _sha256(saved)}
    assert pdf_proof["sha256"] == _sha256(pdf) and result["drawing_pdfs"][drawing["name"]] == str(pdf)
    lengths = result["drawing_dimension_verifications"][drawing["name"]]
    height, = [row for row in lengths["dimensions"] if row["ref"] == "overall_z"]
    assert lengths["native_sha256"] == pdf_proof["native_sha256"] and height["measured_mm"] == 18


def test_creo_review_uses_native_shaft_dimension_symbols(creo_svc, tk, monkeypatch):
    from cadmcp.adapters.creo.shaft_drawing import AXIAL_PREFIX
    from cadmcp.changeset import _sha256
    from cadmcp.drawing_quality import planned_drawing_lengths, verify_drawing_length_bindings
    from scripts.win.accept_commercial import hollow_shaft_fixture

    svc = creo_svc
    svc.change_begin("ShaftDrawingReview")
    part = svc.build(PartSpec.model_validate(hollow_shaft_fixture("ReviewShaft")))
    drawing = svc.build(DrawingSpec(model=part["name"], broken_view=False))
    path, model = Path(drawing["file"]), Path(part["file"])
    plan = svc._get(drawing["name"]).resolved
    result = tk._result
    replaced_segment = False

    def readback(command, args):
        response = result(command, args)
        if command == "drw.readback" and "layout_views" in args:
            response.update(sheet_size_mm=list(plan.sheet_size),
                            view_outlines_mm={name: [5, 5, 45, 45] for name in args["layout_views"]})
        if command == "drw.annotations" and replaced_segment:
            segment = next(row for row in response["dimensions"] if row["name"] == AXIAL_PREFIX + "1")
            segment["id"] += 100
        return response

    monkeypatch.setattr(tk, "_result", readback)
    checked = svc.verify_drawing(drawing["name"])
    dimensions = {row["ref"]: row for row in checked["dimensions"]}
    assert dimensions["overall_z"]["measured_mm"] == 82
    assert dimensions["step0_len"]["measured_mm"] == 20
    assert all(row["native_binding"] and type(row["native_id"]) is int for row in dimensions.values())
    assert checked["native_sha256"] == {str(file): _sha256(file) for file in (path, model)}
    assert "drw.annotations" in tk.cmds() and "drw.projection" in tk.cmds()
    replaced_segment = True
    observed = svc.verify_drawing(drawing["name"])
    with pytest.raises(ValueError, match="step0_len changed its native dimension binding or view"):
        verify_drawing_length_bindings(planned_drawing_lengths(plan), checked["dimensions"], observed["dimensions"])


@pytest.mark.parametrize("fault", [None, "note", "print", "archive print", "archive layout", "base revision", "base delivery"])
@pytest.mark.usefixtures("signed_commits")
def test_creo_revises_registered_shaft_and_drawing_in_place(creo_svc, creo, tk, monkeypatch, fault):
    from cadmcp.adapters.creo.files import CreoSave
    from cadmcp.changeset import _sha256
    from cadmcp.ir.drawing import view_paper_bounds
    from cadmcp.release import PublishedRevision
    from scripts.win.accept_commercial import hollow_shaft_fixture

    svc = creo_svc
    svc.change_begin("ShaftSpecRevision")
    part = svc.build(PartSpec.model_validate(hollow_shaft_fixture("Registered")))
    drawing = svc.build(DrawingSpec(model=part["name"], broken_view=False))
    work = svc._session().work
    old_draw = Path(drawing["file"])
    adapter = svc._target().adapter
    manual = "Shop inspection: check the bore after deburring"
    with adapter._loaded_document(old_draw) as name:
        note = adapter.tk.call("drw.note", drawing=Path(name).stem, text=manual, at=[95, 55])
        saved = CreoSave(old_draw)
        creo.file_save(file_=name)
        edited_draw = saved.written_file()
    assert edited_draw.name.endswith(".drw.2")
    plan = svc._get(drawing["name"]).resolved
    creo.drawing_paper[document_name(old_draw.name).casefold()] = plan.sheet_size
    original_result = tk._result
    damage = None
    native_center = (106, 188)

    def front():
        geometry = tk._shaft_geometry(part["name"])
        length = geometry["end_datum"]["origin_mm"][2]
        return {"type": "front", "origin_on_sheet": native_center, "size_mm": (length * plan.scale, 36 * plan.scale)}

    def readback(command, args):
        response = original_result(command, args)
        if command == "drw.readback" and "layout_views" in args:
            view = front()
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            moved = damage == "copied layout" or damage == "archive layout" and loaded.parent != work
            center = (native_center[0] + 2, native_center[1]) if moved else native_center
            response.update(sheet_size_mm=list(plan.sheet_size),
                            view_outlines_mm={name: view_paper_bounds(center, view["size_mm"]) for name in args["layout_views"]})
        if command == "drw.annotations" and damage == "note":
            loaded = creo.resident[f"{args['drawing']}.drw".casefold()]
            if loaded.name.endswith(".drw.4"):
                for row in response["note_details"]:
                    if row["id"] == note["id"]:
                        row.update(text="Incorrect inspection note", symbolic_text="Incorrect inspection note")
        return response

    def export_pdf(*, file_, dirname, filename):
        title = {"type": "title_block", "origin_on_sheet": (plan.sheet_size[0] - 35, 22), "size_mm": (56, 18)}
        loaded = creo.resident[document_name(file_).casefold()]
        omit = damage == "print" or damage == "archive print" and loaded.parent != work
        (Path(dirname) / filename).write_bytes(drawing_pdf_views(plan.sheet_size, [front(), title],
                                                               omit="front" if omit else None))

    monkeypatch.setattr(tk, "_result", readback)
    monkeypatch.setattr(creo, "interface_export_pdf", export_pdf)
    updates = {"SeatLength": 23, "BoreDiameter": 12}
    previous = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    with adapter._loaded_document(edited_draw):
        baseline = adapter.read_native(edited_draw)
    preview = svc.set_parameters(part["name"], updates, preserve_native=True, dry_run=True)
    assert preview["preserved_native"] and not preview["applied"]
    assert {row["name"].upper() for row in preview["native_edits"]} == {"CADMCP_SHAFT_L1", "CADMCP_BORE_D1", "SEATLENGTH", "BOREDIAMETER"}
    assert previous == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    assert svc.get_model(drawing["name"])["file"] == str(old_draw)
    result = svc.set_parameters(part["name"], updates, preserve_native=True)
    assert result["applied"] and result["preserved_native"] and result["rebuilt_dependents"] == [drawing["name"]]
    assert result["measured"]["shaft"]["bore_span_mm"] == pytest.approx([12, 0, 85])
    assert Path(svc.get_model(drawing["name"])["file"]) == old_draw.with_suffix(".3")
    assert svc.get_model(part["name"])["spec"]["parameters"] == updates
    proof = result["drawing_dimension_verifications"][drawing["name"]]
    lengths = proof["dimensions"]
    assert {row["ref"]: row["native_id"] for row in lengths} == {row["ref"]: row["id"] for row in baseline["dimensions"]}
    assert any(row["id"] == note["id"] and row.get("text") == manual for row in proof["preserved_notes"])
    assert {row["ref"]: row["measured_mm"] for row in lengths} == {"overall_z": 85, "step0_len": 23, "step1_len": 38, "step2_len": 24}
    print_check = result["drawing_pdf_inspection"][drawing["name"]]
    printed, = print_check["printed_views"]
    assert printed["view"] == "V_FRONT" and printed["origin_on_sheet_mm"] == list(native_center)
    assert printed["planned_size_mm"] == [85 * plan.scale, 36 * plan.scale]
    assert print_check["sha256"] == _sha256(Path(result["drawing_pdfs"][drawing["name"]]))
    assert not svc._get(part["name"]).edited_outside_spec
    if fault in ("note", "print"):
        revised = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        damage = fault
        error = "changed its original native drawing notes" if damage == "note" else "failed print validation"
        with pytest.raises(CadError, match=error) as rejected:
            svc.set_parameters(part["name"], {"SeatLength": 24}, preserve_native=True)
        if damage == "print":
            assert "Missing or incomplete printed view 'V_FRONT'" in rejected.value.hint
        assert revised == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        assert svc.get_model(part["name"])["spec"]["parameters"] == updates
        return
    if fault in ("archive print", "archive layout"):
        approved = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        damage = fault
        error = "failed print validation" if fault == "archive print" else "archived native print layout differs"
        with pytest.raises(CadError, match=error) as rejected:
            svc.commit("A")
        hint = "Missing or incomplete printed view 'V_FRONT'" if fault == "archive print" else "outline of view 'V_FRONT' changed"
        assert hint in rejected.value.hint
        package = svc.policy.release_root / "ShaftSpecRevision"
        assert not (package / "A").exists() and not (package / "revisions.json").exists()
        assert approved == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        damage = None
    committed = svc.commit("A", verify_drawing_dimensions=fault is None)
    assert committed["specs_reusable"] and committed["native_only_models"] == []
    assert committed["verified_native_print_views"] == {drawing["name"]: ["V_FRONT"]}
    release = Path(committed["release"])
    drawing_path = release / committed["published_files"][drawing["name"]]
    shaft_path = release / committed["published_files"][part["name"]]
    archived = adapter.read_cold_native(drawing_path, {shaft_path})
    assert manual in archived["note_texts"]
    manifest_path = release / "change_report.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    published = manifest["release_references"][drawing_path.name]["native_print_verification"]
    assert published["native_sha256"] == {file.name: _sha256(file) for file in (drawing_path, shaft_path)}
    assert published["inspection"]["printed_views"][0]["origin_on_sheet_mm"] == list(native_center)
    pdf = release / committed["published_pdfs"][drawing["name"]]
    assert published["pdf_sha256"] == _sha256(pdf)
    PublishedRevision.read(svc.policy, "ShaftSpecRevision", "A")
    if fault is None:
        reexported = svc.export_release(str(drawing_path), "pdf")
        assert reexported["pdf_inspection"]["printed_views"] == published["inspection"]["printed_views"]
        published["inspection"]["planned_views"][0]["origin_on_sheet"][0] += 10
        with pytest.raises(CadError, match="printed regions differ from the saved native views"):
            PublishedRevision.from_report(svc.policy, release, "ShaftSpecRevision", "A", manifest, _sha256(manifest_path))
    if fault not in ("base revision", "base delivery"):
        return

    archive_files = {path: _sha256(path) for path in release.iterdir() if path.is_file()}
    if fault == "base delivery":
        packed = svc.pack_release("ShaftSpecRevision", "A")
        assert packed["verified_native_print_drawings"] == [drawing_path.name]
        package = Path(packed["directory"])
        inbox = package.rename(package.with_name("incoming"))
        damage = "copied layout"
        with pytest.raises(CadError, match="outline of view 'V_FRONT' changed"):
            svc.receive_delivery(str(inbox))
        assert not (svc._session().out / "received" / "ShaftSpecRevision" / "A").exists()
        damage = None
        received = svc.receive_delivery(str(inbox))
        assert received["verified_native_print_drawings"] == [drawing_path.name]
        assert received["drawing_print_verifications"][drawing_path.name]["native_print_verification"]["pdf_sha256"] == _sha256(pdf)
        choice = {"base_delivery": received["directory"]}
    else:
        choice = {"base_revision": "A"}
    current = svc.change_status()["change_id"]
    damage = "copied layout"
    with pytest.raises(CadError, match="restored workspace drawing prints differ") as exc:
        svc.change_begin("ShaftSpecRevision", **choice)
    assert "outline of view 'V_FRONT' changed" in exc.value.hint and svc.change_status()["change_id"] == current
    damage = None
    restored = svc.change_begin("ShaftSpecRevision", **choice)
    proof = restored["restored_drawing_print_verifications"][drawing_path.name]
    assert proof["rendered_pages_match"] and proof["native_print_verification"]["inspection"]["printed_views"][0]["origin_on_sheet_mm"] == list(native_center)
    published_b = svc.commit("B", description="Record the next inspection revision")
    assert published_b["verified_native_print_views"] == {drawing["name"]: ["V_FRONT"]}
    revision_b = PublishedRevision.read(svc.policy, "ShaftSpecRevision", "B")
    assert list(revision_b.native_print_verifications) == [published_b["published_files"][drawing["name"]]]
    assert archive_files == {path: _sha256(path) for path in release.iterdir() if path.is_file()}


@pytest.mark.parametrize(("damage", "detail"), [(None, None), ("misplaced revised", "saved native placement of shaft"),
                                                ("changed constraint", "native assembly features or constraints changed")])
def test_creo_shaft_revision_checks_placements_inside_unchanged_assembly_bounds(creo_svc, creo, tk, monkeypatch, damage, detail):
    from cadmcp.changeset import _sha256
    from scripts.win.accept_commercial import fixture, hollow_shaft_fixture

    svc = creo_svc
    svc.change_begin("ShaftAssemblyRevision")
    plate, pad, assembly = fixture("ShaftAssembly")
    shaft = hollow_shaft_fixture("ShaftAssembly")
    for part in (plate, pad, shaft):
        svc.build(PartSpec.model_validate(part))
    assembly["components"][1]["place"] = {"to": "base.CS_Origin", "offset": [200, 80, 120]}
    assembly["components"].append({"id": "shaft", "source": f"part:{shaft['name']}",
                                   "place": {"to": "base.CS_Origin", "offset": [100, 33, 10], "rotate": [0, 0, 30]}})
    built = svc.build(AssemblySpec.model_validate(assembly))
    assert built["ok"]
    name = assembly["name"]
    model = Path(built["file"])
    work = svc._session().work
    x, y, z = svc._get(name).resolved.bbox.size
    creo.boxes[document_name(model.name)] = {"xmin": 0, "xmax": x, "ymin": 0, "ymax": z, "zmin": 0, "zmax": y}
    original_readback = tk._result
    fault = "misplaced original"

    def readback(command, args):
        result = original_readback(command, args)
        if command != "asm.occurrences" or not args.get("include_constraints") or not fault:
            return result
        loaded = creo.resident[document_name(model.name).casefold()]
        if fault != "misplaced original" and loaded == model:
            return result
        row, = [row for row in result["occurrences"] if row["instance"] == "shaft"]
        if fault == "changed constraint":
            row["constraints"] = [{"type": 6, "attributes": 0}]
        else:
            row["transform"][3][2] += 0.5
        return result

    monkeypatch.setattr(tk, "_result", readback)
    initial = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    updates = {"SeatLength": 23}
    with pytest.raises(CadError, match="could not verify its original native placements") as exc:
        svc.set_parameters(shaft["name"], updates, preserve_native=True, dry_run=True)
    assert "original native placement of shaft" in exc.value.hint
    assert initial == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}

    fault = damage
    if damage:
        with pytest.raises(CadError, match="could not verify its revised native placements") as exc:
            svc.set_parameters(shaft["name"], updates, preserve_native=True)
        assert detail in exc.value.hint
        assert initial == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        assert svc.get_model(shaft["name"])["spec"]["parameters"] == shaft["parameters"]
        assert Path(svc.get_model(name)["file"]) == model
        return

    result = svc.set_parameters(shaft["name"], updates, preserve_native=True)
    proof = result["assembly_placement_verifications"][name]
    assert {row["instance"] for row in proof["occurrences"]} == {"base", "pad", "shaft"}
    assert all(not row["placement_changed"] for row in proof["occurrences"])
    revised = Path(svc.get_model(name)["file"])
    assert revised == model.with_suffix(".2") and proof["native_sha256"][revised.name] == _sha256(revised)


@pytest.mark.parametrize("fault", [None, "second part", "missing print"])
def test_creo_native_project_shaft_batch_refreshes_shared_documents_once(creo_svc, creo, tk, monkeypatch, fault):
    from cadmcp.adapters.creo.drawing import overall_dimension_bindings, view_name
    from cadmcp.adapters.creo.revision import parameters
    from cadmcp.changeset import _sha256
    from cadmcp.ir.drawing import view_paper_bounds
    from scripts.win.accept_commercial import hollow_shaft_fixture

    svc = creo_svc
    project = "JointShaftRevision"
    svc.change_begin(project)
    parts = {side: hollow_shaft_fixture(f"joint_{side}") for side in ("lower", "upper")}
    for side, part in parts.items():
        part.update(part_no=f"SH-{side}", title=f"{side} hollow shaft")
        svc.build(PartSpec.model_validate(part))
    assembly = AssemblySpec.model_validate({"name": "joint", "part_no": "J-01", "title": "Opposing shafts", "components": [
        {"id": "lower", "source": f"part:{parts['lower']['name']}"},
        {"id": "upper", "source": f"part:{parts['upper']['name']}",
         "place": {"to": "lower.CS_Origin", "offset": [0, 0, 166], "rotate": [180, 0, 0]}},
    ]})
    svc.build(assembly)
    creo.boxes["joint.asm"] = {"xmin": -18, "xmax": 18, "ymin": 0, "ymax": 166, "zmin": -18, "zmax": 18}
    drafts = {name: svc.build(DrawingSpec(model=name, sections="none" if name == assembly.name else "auto", broken_view=False))
              for name in (assembly.name, parts["upper"]["name"])}
    assert all(draft["rules"]["passed"] for draft in drafts.values()), drafts
    plans = {document_name(Path(draft["file"]).name).casefold(): svc._get(draft["name"]).resolved for draft in drafts.values()}
    for document, plan in plans.items():
        creo.drawing_paper[document] = plan.sheet_size
    adapter = svc._target().adapter
    shared = drafts[assembly.name]
    manual = "Check clearance between the two bore entrances"
    with adapter._loaded_document(Path(shared["file"])) as name:
        adapter.tk.call("drw.note", drawing=Path(name).stem, text=manual, at=[92, 55])
        creo.file_save(file_=name)
    measurements = []
    toolkit = tk._result
    apply_edits = adapter.apply_edits

    def sheet_views(plan):
        return {view_name(view.type): {"type": view.type, "origin_on_sheet": view.origin_on_sheet, "size_mm": view.size_mm}
                for view in plan.views}

    def readback(command, args):
        result = toolkit(command, args)
        if command == "asm.interference":
            models = [part["name"] for part in parts.values()]
            measured = tuple(creo.resident[f"{name}.prt"].name for name in models)
            lengths = [tk._shaft_geometry(name)["end_datum"]["origin_mm"][2] for name in models]
            measurements.append((measured, lengths))
            if sum(lengths) > 166:
                result["pairs"] = [{"components": ["lower", "upper"], "component_paths": [[1], [2]], "volume_mm3": 40}]
        if command == "drw.readback" and "layout_views" in args:
            plan = plans[f"{args['drawing']}.drw".casefold()]
            views = sheet_views(plan)
            result.update(sheet_size_mm=list(plan.sheet_size), view_outlines_mm={name: view_paper_bounds(
                views[name]["origin_on_sheet"], views[name]["size_mm"]) for name in args["layout_views"]})
        if command == "drw.annotations" and (plan := plans.get(f"{args['drawing']}.drw".casefold())) and plan.model_kind == "assembly":
            bindings = overall_dimension_bindings(parameters(creo, f"{args['drawing']}.drw".casefold()))
            for dim in plan.dims:
                if binding := bindings.get(dim.ref):
                    result["dimensions"].append({"id": binding["id"], "name": f"ad{binding['id']}", "view": binding["view"],
                                                 "kind": "linear", "value_mm": dim.value, "drawing_owned": True,
                                                 "associative": True, "nominal": True})
        return result

    def export_pdf(*, file_, dirname, filename):
        plan = plans[document_name(file_).casefold()]
        views = list(sheet_views(plan).values())
        views.append({"type": "title_block", "origin_on_sheet": (plan.sheet_size[0] - 35, 22), "size_mm": (56, 18)})
        omit = "front" if fault == "missing print" and plan.model_kind == "part" else None
        (Path(dirname) / filename).write_bytes(drawing_pdf_views(plan.sheet_size, views, omit=omit))

    def edit_part(path, commands):
        if fault == "second part" and path.name.startswith(parts["upper"]["name"]):
            return {"regen": {"status": "errors", "errors": ["second shaft save failed"]}}
        return apply_edits(path, commands)

    monkeypatch.setattr(tk, "_result", readback)
    monkeypatch.setattr(creo, "interface_export_pdf", export_pdf)
    monkeypatch.setattr(adapter, "apply_edits", edit_part)
    work = svc._session().work
    for draft in drafts.values():
        (work / f"{draft['name']}.pdf").write_bytes(b"previous workshop print")
    before = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    registered = {model["name"]: model["file"] for model in svc.change_status()["models"]}
    updates = {part["name"]: {"SeatLength": length} for part, length in zip(parts.values(), (25, 15), strict=True)}
    preview = svc.set_project_parameters(updates, preserve_native=True, dry_run=True, require_clear_assemblies=True)
    assert preview["preserved_native"] and not preview["applied"] and preview["planned_interference_checks"] == [assembly.name]
    assert set(preview["native_edits"]) == updates.keys() and not measurements
    assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    if fault:
        error = "could not refresh the native shafts" if fault == "second part" else "failed print validation"
        with pytest.raises(CadError, match=error):
            svc.set_project_parameters(updates, preserve_native=True, require_clear_assemblies=True)
        assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        assert registered == {model["name"]: model["file"] for model in svc.change_status()["models"]}
        assert all(svc.get_model(name)["spec"]["parameters"]["SeatLength"] == 20 for name in updates)
        return
    result = svc.set_project_parameters(updates, preserve_native=True, require_clear_assemblies=True)
    assert result["applied"] and result["rollback_to"] == 1 and len(svc._session().checkpoints) == 2
    assert measurements[0][1] == [82, 82]
    assert measurements[1:] == [(tuple(f"{name}.prt.2" for name in updates), [87, 77])] * 2
    refreshed = [document_name(row["file"]).casefold() for row in result["refreshed"]]
    assert len(refreshed) == len(set(refreshed)) == 3 and "joint.asm" in refreshed
    archived_pdf = result["drawing_pdf_inspection"][shared["name"]]
    assert {f"{name}.prt.2" for name in updates} <= {Path(path).name for path in archived_pdf["native_sha256"]}
    assert any(row.get("text") == manual for row in result["drawing_dimension_verifications"][shared["name"]]["preserved_notes"])
    assert result["clear_assembly_verification"][assembly.name]["count"] == 0
    assert all(svc.get_model(name)["spec"]["parameters"]["SeatLength"] == values["SeatLength"] for name, values in updates.items())


@pytest.mark.parametrize(("wrong_shared_width", "move_shaft"), [(False, False), (True, False), (False, True)])
def test_creo_batch_resizes_plate_and_shaft_with_one_shared_assembly_refresh(creo_svc, creo, tk, monkeypatch, wrong_shared_width, move_shaft):
    from cadmcp.adapters.creo.drawing import overall_dimension_bindings, view_name
    from cadmcp.adapters.creo.revision import parameters
    from cadmcp.changeset import _sha256
    from cadmcp.detailing import VIEW_AXES
    from cadmcp.ir.drawing import view_paper_bounds
    from scripts.win.accept_commercial import fixture, hollow_shaft_fixture

    svc = creo_svc
    svc.change_begin("MixedNativeRevision")
    plate, _, raw = fixture("mixed")
    shaft = hollow_shaft_fixture("mixed")
    plate_name, shaft_name, assembly_name = plate["name"], shaft["name"], raw["name"]
    for part in (plate, shaft):
        svc.build(PartSpec.model_validate(part))
    raw["parameters"]["Reach"] = 0
    raw["components"][1] = {"id": "shaft", "source": f"part:{shaft_name}",
                            "place": {"to": "base.CS_Origin", "offset": ["Reach", 0, -20], "rotate": [0, 90, 0]}}
    svc.build(AssemblySpec.model_validate(raw))
    drafts = {model: svc.build(DrawingSpec(model=model, sheet="A3", sections="auto" if model == shaft_name else "none"))
              for model in (plate_name, shaft_name, assembly_name)}
    assert all(draft["rules"]["passed"] for draft in drafts.values()), [draft["rules"] for draft in drafts.values()]
    plans = {document_name(Path(draft["file"]).name).casefold(): svc._get(draft["name"]).resolved for draft in drafts.values()}
    for filename, plan in plans.items():
        creo.drawing_paper[filename] = plan.sheet_size

    respond = tk._result
    file_bounds = creo.geometry_bound_box
    assembly_loads = []

    def changes():
        thickness = creo.boxes[f"{plate_name}.prt"]["ymax"]
        axial = tk._shaft_geometry(shaft_name)["end_datum"]["origin_mm"][2]
        shaft_occurrence = next(item for item in tk.assembly_occurrences[assembly_name] if item["instance"] == "shaft")
        return thickness - 8, axial - 82, shaft_occurrence["transform"][0][3]

    def measure(file_):
        if file_.casefold() == f"{assembly_name}.asm":
            stock, axial, reach = changes()
            return {"xmin": -40, "xmax": 82 + axial + reach, "ymin": -38, "ymax": 8 + stock, "zmin": -25, "zmax": 25}
        return file_bounds(file_=file_)

    def views(plan):
        stock, axial, reach = changes()
        extents = {"x": axial + reach if plan.model == assembly_name else 0, "y": 0, "z": stock}
        result = {}
        for view in plan.views:
            size = view.size_mm
            if plan.model == shaft_name and view.type == "front":
                size = size[0] + axial * view.scale, size[1]
            elif plan.model != shaft_name and view.type in VIEW_AXES:
                size = tuple(value + extents[axis[-1]] * view.scale for value, axis in zip(size, VIEW_AXES[view.type], strict=True))
            result[view_name(view.type)] = {"type": view.type, "origin_on_sheet": view.origin_on_sheet, "size_mm": size}
        return result

    def readback(command, args):
        response = respond(command, args)
        if command == "asm.interference":
            assembly_loads.append(tuple(creo.resident[f"{part}.prt"].name for part in (plate_name, shaft_name)))
        filename = document_name(args.get("drawing", "")).casefold()
        if filename and not filename.endswith(".drw"):
            filename += ".drw"
        if (plan := plans.get(filename)) is None:
            return response
        if command == "drw.readback" and "layout_views" in args:
            outlines = {name: view_paper_bounds(view["origin_on_sheet"], view["size_mm"]) for name, view in views(plan).items()}
            response.update(sheet_size_mm=list(plan.sheet_size), view_outlines_mm={name: outlines[name] for name in args["layout_views"]})
        if command == "drw.annotations" and plan.model != shaft_name:
            stock, axial, reach = changes()
            bindings = overall_dimension_bindings(parameters(creo, filename)) or {}
            for dim in plan.dims:
                if dim.ref in {"overall_x", "overall_y", "overall_z"}:
                    owner = bindings.get(dim.ref, {"id": 200 + len(response["dimensions"]), "view": view_name(dim.view)})
                    growth = stock if dim.ref == "overall_z" else 0
                    if dim.ref == "overall_x" and plan.model == assembly_name and not wrong_shared_width:
                        growth = axial + reach
                    response["dimensions"].append({"id": owner["id"], "name": f"ad{owner['id']}", "view": owner["view"],
                                                   "kind": "linear", "value_mm": dim.value + growth, "drawing_owned": True,
                                                   "associative": True, "nominal": True})
        return response

    def export_pdf(*, file_, dirname, filename):
        plan = plans[document_name(file_).casefold()]
        (Path(dirname) / filename).write_bytes(drawing_pdf_views(plan.sheet_size, views(plan).values()))

    monkeypatch.setattr(creo, "geometry_bound_box", measure, raising=False)
    monkeypatch.setattr(tk, "_result", readback)
    monkeypatch.setattr(creo, "interface_export_pdf", export_pdf)
    updates = {plate_name: {"Thickness": 12}, shaft_name: {"SeatLength": 25}}
    if move_shaft:
        updates[assembly_name] = {"Reach": 1}
    work = svc._session().work
    for draft in drafts.values():
        (work / f"{draft['name']}.pdf").write_bytes(b"original drawing print")
    before = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    preview = svc.set_project_parameters(updates, preserve_native=True, dry_run=True)
    assembly_drawing = drafts[assembly_name]["name"]
    expected_width = 128 if move_shaft else 127
    assert {row["new_mm"] for row in preview["native_dimension_updates"][assembly_drawing]} == {50, expected_width}
    assert [row["new_mm"] for row in preview["native_dimension_updates"][drafts[plate_name]["name"]]] == [12]
    assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    if wrong_shared_width:
        with pytest.raises(CadError, match="did not retain its association and expected value"):
            svc.set_project_parameters(updates, preserve_native=True)
        assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        assert svc.get_model(plate_name)["spec"]["parameters"]["Thickness"] == 8
        assert svc.get_model(shaft_name)["spec"]["parameters"]["SeatLength"] == 20
        return
    result = svc.set_project_parameters(updates, preserve_native=True)
    assert result["applied"] and len(result["refreshed"]) == 4
    assert assembly_loads == [(f"{plate_name}.prt.1", f"{shaft_name}.prt.1"), (f"{plate_name}.prt.2", f"{shaft_name}.prt.2")]
    assert {row["after"]["value_mm"] for row in result["drawing_verification"][assembly_drawing]["updated_dimensions"]} == {50, expected_width}
    assert len(result["drawing_pdf_inspection"]) == len(drafts)
    if move_shaft:
        assert len([call for call in tk.cmds() if call == "asm.move_fixed"]) == 1
        moved, = [row for row in result["assembly_placement_verifications"][assembly_name]["occurrences"] if row["placement_changed"]]
        assert moved["instance"] == "shaft" and moved["transform"][0][3] == 1
        adapter = svc.targets[svc.active_target].adapter
        with adapter._loaded_document(Path(result["models"][assembly_name]["file"])) as saved_name:
            assert parameters(creo, saved_name)["CADMCP_ASM_REACH"] == 1


@pytest.mark.parametrize("fault", [None, "coordinate constraint", "stale placement"])
def test_creo_assembly_placement_edit_uses_stable_native_ids(creo_svc, creo, tk, monkeypatch, fault):
    from cadmcp.changeset import _sha256
    from scripts.win.accept_commercial import fixture

    svc = creo_svc
    svc.change_begin("AssemblyPlacement")
    plate, pad, raw = fixture("moving")
    raw["parameters"]["Traverse"] = 0
    raw["components"][1]["place"]["offset"][0] = "Traverse"
    for part in (plate, pad):
        svc.build(PartSpec.model_validate(part))
    name = raw["name"]
    created = svc.build(AssemblySpec.model_validate(raw))
    source = Path(created["file"])
    digest = _sha256(source)
    base, pad_instance = tk.assembly_occurrences[name]
    if fault == "coordinate constraint":
        pad_instance["constraints"][0]["type"] = 6
    elif fault == "stale placement":
        respond = tk._result
        monkeypatch.setattr(tk, "_result", lambda cmd, args: {"id": args["id"]} if cmd == "asm.move_fixed" else respond(cmd, args))
    creo.boxes[f"{name}.asm"] = {"xmin": -40, "xmax": 40, "ymin": -8, "ymax": 8, "zmin": -25, "zmax": 25}
    if fault == "coordinate constraint":
        with pytest.raises(CadError, match="single FIX constraint"):
            svc.set_parameters(name, {"Traverse": 10}, preserve_native=True, dry_run=True)
        assert _sha256(source) == digest and "asm.move_fixed" not in tk.cmds()
        return
    preview = svc.set_parameters(name, {"Traverse": 10}, preserve_native=True, dry_run=True)
    operation, = [edit for edit in preview["native_edits"] if edit["op"] == "move_occurrence"]
    assert operation["instance"] == "pad" and operation["native_id"] == pad_instance["id"]
    assert _sha256(source) == digest and "asm.move_fixed" not in tk.cmds()
    if fault == "stale placement":
        with pytest.raises(CadError, match="revised native placements"):
            svc.set_parameters(name, {"Traverse": 10}, preserve_native=True)
        assert svc.get_model(name)["file"] == str(source) and _sha256(source) == digest
        assert svc.get_model(name)["spec"]["parameters"]["Traverse"] == 0
        return
    applied = svc.set_parameters(name, {"Traverse": 10}, preserve_native=True)
    assert applied["name"] == name and applied["rebuilt_dependents"] == []
    rows = {row["instance"]: row for row in applied["assembly_placement_verifications"][name]["occurrences"]}
    assert not rows["base"]["placement_changed"] and rows["base"]["native_id"] == base["id"]
    assert rows["pad"]["placement_changed"] and rows["pad"]["native_id"] == pad_instance["id"]
    assert rows["pad"]["transform"][0][3] == 10


@pytest.mark.parametrize("fault", [None, "foreign target", "changed mate offset", "stale placement"])
def test_creo_fixed_move_preserves_coordinate_follower(creo_svc, creo, tk, monkeypatch, fault):
    from cadmcp.changeset import _sha256
    from scripts.win.accept_commercial import fixed_placement_fixture

    svc = creo_svc
    svc.change_begin("AssemblyFollower")
    plate, pad, raw = fixed_placement_fixture("group", with_follower=True)
    components = {row["id"]: row for row in raw["components"]}
    raw["parameters"].update(Traverse=0, Relative=0)
    components["pad"]["place"]["offset"][0] = "Traverse"
    components["passenger"]["place"]["offset"] = ["Relative", 0, 0]
    for part in (plate, pad):
        svc.build(PartSpec.model_validate(part))
    name = raw["name"]
    created = svc.build(AssemblySpec.model_validate(raw))
    source = Path(created["file"])
    digest = _sha256(source)
    assert [row["instance"] for row in tk.assembly_occurrences[name]] == ["base", "pad", "passenger"]
    base, carrier, follower = tk.assembly_occurrences[name]
    constraint, = follower["constraints"]
    assert constraint["type"] == 6 and constraint["target_path"] == [carrier["id"]]
    creo.boxes[f"{name}.asm"] = {"xmin": -40, "xmax": 40, "ymin": -20, "ymax": 8, "zmin": -25, "zmax": 25}
    updates = {name: {"Traverse": 10}}
    if fault == "foreign target":
        constraint["target_path"] = [base["id"]]
    if fault == "changed mate offset":
        updates[name]["Relative"] = 3
    if fault in {"foreign target", "changed mate offset"}:
        with pytest.raises(CadError, match="requires a single FIX constraint or a verified coordinate mate"):
            svc.set_project_parameters(updates, preserve_native=True, dry_run=True)
        assert _sha256(source) == digest and "asm.move_fixed" not in tk.cmds()
        return
    preview = svc.set_project_parameters(updates, preserve_native=True, dry_run=True)
    move, = [row for row in preview["native_edits"][name] if row["op"] == "move_occurrence"]
    follow, = [row for row in preview["native_edits"][name] if row["op"] == "follow_occurrence"]
    assert move["native_id"] == carrier["id"] and follow["native_id"] == follower["id"]
    assert follow["target_native_id"] == carrier["id"] and "asm.move_fixed" not in tk.cmds()
    if fault == "stale placement":
        respond = tk._result

        def hold_follower(command, args):
            original = follower["transform"]
            result = respond(command, args)
            if command == "asm.move_fixed":
                follower["transform"] = original
            return result

        monkeypatch.setattr(tk, "_result", hold_follower)
        with pytest.raises(CadError, match="revised native placements"):
            svc.set_project_parameters(updates, preserve_native=True)
        assert svc.get_model(name)["file"] == str(source) and _sha256(source) == digest
        assert svc.get_model(name)["spec"]["parameters"]["Traverse"] == 0
        return
    result = svc.set_project_parameters(updates, preserve_native=True, require_clear_assemblies=True)
    written, = [args for cmd, args in tk.calls if cmd == "asm.move_fixed"]
    assert written["id"] == carrier["id"] and follower["constraints"] == [constraint]
    final = {row["instance"]: row for row in result["assembly_placement_verifications"][name]["occurrences"]}
    assert final["passenger"]["native_id"] == follower["id"] and final["passenger"]["transform"][0][3] == 10
    assert final["passenger"]["target_native_id"] == carrier["id"]
    adapter = svc.targets[svc.active_target].adapter
    legacy = adapter.read_cold_native(Path(result["models"][name]["file"]), set())
    assert dict(legacy["assembly_state"]["constraints"])[follower["id"]] == [{"type": 6, "attributes": 0}]


@pytest.mark.parametrize(("part_datum", "fault"), [
    (False, None), (False, "wrong datum"), (False, "unchanged geometry"),
    (True, None), (True, "unchanged part datum"), (True, "part datum reidentified"),
])
def test_creo_revises_offset_coordinate_mate_and_assembly_print(creo_svc, creo, tk, monkeypatch, part_datum, fault):
    from cadmcp.adapters.creo.drawing import overall_dimension_bindings, view_name
    from cadmcp.adapters.creo.revision import parameters
    from cadmcp.changeset import _sha256
    from cadmcp.detailing import VIEW_AXES
    from cadmcp.ir.drawing import view_paper_bounds
    from scripts.win.accept_commercial import offset_placement_fixture

    svc = creo_svc
    svc.change_begin("OffsetCoordinate")
    plate, pad, raw = offset_placement_fixture("offset_mate", part_datum=part_datum)
    # The edited datum locates a point on the carrier, several millimetres from its local origin.
    next(row for row in pad["references"] if row["name"] == "CS_Rider")["origin"][0] = 4
    for part in (plate, pad):
        svc.build(PartSpec.model_validate(part))
    name = raw["name"]
    svc.build(AssemblySpec.model_validate(raw))
    drawing = svc.build(DrawingSpec(model=name, sheet="A3", sections="none"))
    assert drawing["rules"]["passed"], drawing
    plan = svc._get(drawing["name"]).resolved
    drawing_native = document_name(Path(drawing["file"]).name).casefold()
    creo.drawing_paper[drawing_native] = plan.sheet_size
    _, carrier, passenger = tk.assembly_occurrences[name]
    datum_name, = tk.assembly_datums[name]
    datum = tk.assembly_datums[name][datum_name]
    assert datum["frame"][0][3] - carrier["transform"][0][3] == 4
    carrier_constraint = deepcopy(carrier["constraints"])
    assert carrier_constraint[0]["target_feature_id"] == datum["id"]
    plate_name = f"{plate['name']}.prt"

    def thickness():
        return creo.dimensions[plate_name][tk.plate_features[plate["name"]]["Base"][1]["dimension"]]

    def z_growth():
        return thickness() - 8 - 20 - passenger["transform"][2][3]

    bounds = creo.geometry_bound_box

    def measure(*, file_):
        if file_.casefold() == f"{name}.asm":
            return {"xmin": -40, "xmax": 40, "ymin": passenger["transform"][2][3],
                    "ymax": thickness(), "zmin": -25, "zmax": 25}
        return bounds(file_=file_)

    def views():
        result = {}
        for view in plan.views:
            size = view.size_mm
            if view.type in VIEW_AXES:
                size = tuple(v + (z_growth() * view.scale if axis.endswith("z") else 0)
                             for v, axis in zip(size, VIEW_AXES[view.type], strict=True))
            result[view_name(view.type)] = {"type": view.type, "origin_on_sheet": view.origin_on_sheet, "size_mm": size}
        return result

    respond = tk._result

    def readback(command, args):
        if command == "asm.offset_csys" and "id" in args and fault == "unchanged geometry":
            return {"id": args["id"]}
        if command == "datum.csys" and "id" in args and fault == "unchanged part datum":
            return {"id": args["id"]}
        result = respond(command, args)
        if command == "datum.csys" and "id" in args and fault == "part datum reidentified":
            tk.part_datums[plate["name"]][args["feature"]]["geometry_id"] += 1
        if command == "drw.readback" and "layout_views" in args:
            outlines = {key: view_paper_bounds(view["origin_on_sheet"], view["size_mm"]) for key, view in views().items()}
            result.update(sheet_size_mm=list(plan.sheet_size), view_outlines_mm={key: outlines[key] for key in args["layout_views"]})
        if command == "drw.annotations":
            bindings = overall_dimension_bindings(parameters(creo, drawing_native)) or {}
            for dimension in plan.dims:
                if binding := bindings.get(dimension.ref):
                    value = dimension.value + (z_growth() if dimension.ref == "overall_z" else 0)
                    result["dimensions"].append({"id": binding["id"], "name": f"ad{binding['id']}", "view": binding["view"],
                                                 "kind": "linear", "value_mm": value, "drawing_owned": True,
                                                 "associative": True, "nominal": True})
        return result

    def export_pdf(*, file_, dirname, filename):
        (Path(dirname) / filename).write_bytes(drawing_pdf_views(plan.sheet_size, views().values()))

    monkeypatch.setattr(tk, "_result", readback)
    monkeypatch.setattr(creo, "geometry_bound_box", measure, raising=False)
    monkeypatch.setattr(creo, "interface_export_pdf", export_pdf)
    work = svc._session().work
    before = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    options = {"preserve_native": True, "require_clear_assemblies": True}
    updates = {plate["name"]: {"Thickness": 6}} if part_datum else {name: {"Seat": -10}}
    if fault == "wrong datum":
        carrier["constraints"][0]["target_feature_id"] = 999
        with pytest.raises(CadError, match="not mated to its registered datum"):
            svc.set_project_parameters(updates, dry_run=True, **options)
        assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        return
    preview = svc.set_project_parameters(updates, dry_run=True, **options)
    edit, = [row for row in preview["native_edits"][name] if row["op"] == "update_placement_datum"]
    follower, = [row for row in preview["native_edits"][name] if row["op"] == "follow_occurrence"]
    assert edit["datum_feature_id"] == datum["id"] and follower["target_native_id"] == carrier["id"]
    if part_datum:
        part_edit, = [row for row in preview["native_edits"][plate["name"]] if row["op"] == "update_part_datum"]
        assert part_edit["datum"] == "CS_Seat" and part_edit["frame"][2][3] == 12
        assert part_edit["datum_geometry_id"] == tk.part_datums[plate["name"]]["CS_Seat"]["geometry_id"]
    assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    if fault == "unchanged geometry":
        with pytest.raises(CadError, match="Native edit rolled back after save or readback failed") as caught:
            svc.set_project_parameters(updates, **options)
        assert "coordinate system identity or frame" in caught.value.hint
        assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        return
    if fault in {"unchanged part datum", "part datum reidentified"}:
        with pytest.raises(CadError, match="Native edit rolled back after save or readback failed") as caught:
            svc.set_project_parameters(updates, **options)
        assert "coordinate system identity or frame" in caught.value.hint
        assert before == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        return
    revised = svc.set_project_parameters(updates, **options)
    assert "asm.move_fixed" not in tk.cmds() and carrier["constraints"] == carrier_constraint
    assert revised["clear_assembly_verification"][name]["count"] == 0
    actual = {row["instance"]: row for row in revised["assembly_placement_verifications"][name]["occurrences"]}
    assert actual["pad"]["datum_feature_id"] == datum["id"] and actual["pad"]["transform"][2][3] == (-12 if part_datum else -10)
    assert actual["passenger"]["transform"][2][3] == (-24 if part_datum else -22)
    if part_datum:
        proof = revised["part_datum_verifications"][plate["name"]]
        assert proof["sha256"] == _sha256(work / proof["file"])
        assert proof["datums"] == [{"name": "CS_Seat", "frame": part_edit["frame"],
                                     "datum_feature_id": part_edit["datum_feature_id"],
                                     "datum_geometry_id": part_edit["datum_geometry_id"]}]
        dims = revised["drawing_verification"][drawing["name"]]["updated_dimensions"]
        assert [row["after"]["value_mm"] for row in dims] == [30]
    pdf = Path(revised["drawing_pdfs"][drawing["name"]])
    assert revised["drawing_pdf_inspection"][drawing["name"]]["sha256"] == _sha256(pdf)


@pytest.mark.parametrize("damage", [None, "balloon", "quantity", "view"])
def test_creo_shaft_revision_preserves_the_saved_assembly_bom_and_balloons(creo_svc, creo, tk, tmp_path, monkeypatch, damage):
    from cadmcp.adapters.creo.bom import HEADER
    from cadmcp.adapters.creo.drawing import overall_dimension_bindings, view_name
    from cadmcp.adapters.creo.revision import parameters
    from cadmcp.changeset import _sha256
    from cadmcp.detailing import plan_assembly_drawing
    from cadmcp.ir.drawing import view_paper_bounds
    from scripts.win.accept_commercial import fixture, hollow_shaft_fixture

    svc = creo_svc
    svc.change_begin("ShaftWithBom")
    template = tmp_path / "assembly_bom.tbl"
    template.write_text("repeat region fixture", encoding="utf-8")
    adapter = svc._target().adapter
    adapter.templates["assembly_bom_table"] = str(template)
    plate, pad, assembly = fixture("shaftbom", pad_count=2)
    shaft = hollow_shaft_fixture("shaftbom")
    for part in (plate, pad, shaft):
        svc.build(PartSpec.model_validate(part))
    assembly["components"][1]["place"] = {"to": "base.CS_Origin", "offset": [200, 80, 120]}
    assembly["components"].append({"id": "shaft", "source": f"part:{shaft['name']}",
                                   "place": {"to": "base.CS_Origin", "offset": [100, 33, 10]}})
    svc.build(AssemblySpec.model_validate(assembly))
    resolved = svc._get(assembly["name"]).resolved
    x, y, z = resolved.bbox.size
    creo.boxes[f"{resolved.name}.asm"] = {"xmin": 0, "xmax": x, "ymin": 0, "ymax": z, "zmin": 0, "zmax": y}
    request = DrawingSpec(model=resolved.name, sections="none")
    plan = plan_assembly_drawing(request, resolved)
    views = {view_name(view.type): {"type": view.type, "origin_on_sheet": view.origin_on_sheet, "size_mm": view.size_mm}
             for view in plan.views}
    outlines = {name: view_paper_bounds(view["origin_on_sheet"], view["size_mm"]) for name, view in views.items()}
    models = {row["part_no"]: row["source"].split(":", 1)[1] for row in plan.bom}
    rows = [{"cells": [str(row["item"]), row["part_no"], row["title"], str(row["qty"]), row["material"], models[row["part_no"]]],
             "model": models[row["part_no"]], "assembly": resolved.name} for row in plan.bom]
    raw = {"id": 12, "rows": [*rows, {"cells": HEADER}], "balloons": []}
    original_path = None
    toolkit = tk._result
    list_views = creo.drawing_list_views

    def revised_views(**args):
        result = list_views(**args)
        if damage == "view" and original_path is not None and creo.resident[args["drawing"].casefold()] != original_path:
            return ["V_COPY" if name == "V_ISO" else name for name in result]
        return result

    def respond(command, args):
        if command == "drw.native_bom_create":
            raw["balloons"] = [{"item": str(row["item"]), "leaders": [{"instance": row["instance"], "view": args["view"],
                                "model": models[row["part_no"]], "assembly": resolved.name}]} for row in plan.balloons]
            return {"id": raw["id"]}
        if command == "drw.native_bom_readback":
            result = deepcopy(raw)
            if original_path is not None and creo.resident[document_name(original_path.name).casefold()] != original_path:
                if damage == "balloon":
                    leader, = [balloon["leaders"][0] for balloon in result["balloons"] if balloon["leaders"][0]["model"] == pad["name"]]
                    leader["instance"] = "pad#1" if leader["instance"] == "pad#2" else "pad#2"
                if damage == "quantity":
                    row, = [row for row in result["rows"] if row.get("model") == pad["name"]]
                    row["cells"][3] = "1"
            return result
        result = toolkit(command, args)
        if command == "drw.readback" and "layout_views" in args:
            result.update(sheet_size_mm=list(plan.sheet_size),
                          view_outlines_mm={name: outlines["V_ISO" if name == "V_COPY" else name] for name in args["layout_views"]})
        if command == "drw.annotations" and original_path is not None:
            bindings = overall_dimension_bindings(parameters(creo, document_name(original_path.name)))
            for dim in plan.dims:
                if binding := bindings.get(dim.ref):
                    result["dimensions"].append({"id": binding["id"], "name": f"ad{binding['id']}", "view": binding["view"],
                                                 "kind": "linear", "value_mm": dim.value, "drawing_owned": True,
                                                 "associative": True, "nominal": True})
        return result

    monkeypatch.setattr(tk, "_result", respond)
    monkeypatch.setattr(creo, "drawing_list_views", revised_views)
    draft = svc.build(request)
    assert draft["rules"]["passed"], draft["rules"]
    original_path = Path(draft["file"])
    creo.drawing_paper[document_name(original_path.name).casefold()] = plan.sheet_size
    def export_pdf(*, file_, dirname, filename):
        (Path(dirname) / filename).write_bytes(drawing_pdf_views(plan.sheet_size, views.values()))

    monkeypatch.setattr(creo, "interface_export_pdf", export_pdf)
    work = svc._session().work
    initial = {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
    baseline = svc._get(draft["name"]).extra["rendered"]["native_bom"]
    assert {row["qty"] for row in baseline["rows"]} == {1, 2}
    updates = {"SeatLength": 23}
    if damage:
        error = "changed its original native drawing views" if damage == "view" else "changed its original native BOM or balloons"
        with pytest.raises(CadError, match=error) as exc:
            svc.set_parameters(shaft["name"], updates, preserve_native=True)
        hint = "missing ['V_ISO'], added ['V_COPY']" if damage == "view" else "native BOM rows or balloon attachments changed"
        assert hint in exc.value.hint
        assert initial == {path.name: _sha256(path) for path in work.iterdir() if path.is_file()}
        assert svc.get_model(shaft["name"])["spec"]["parameters"] == shaft["parameters"]
        return
    revised = svc.set_parameters(shaft["name"], updates, preserve_native=True)
    proof = revised["drawing_dimension_verifications"][draft["name"]]
    assert proof["preserved_bom"] == baseline
    saved_drawing = original_path.with_suffix(".2")
    assert proof["native_sha256"][str(saved_drawing)] == _sha256(saved_drawing)
    assert Path(revised["drawing_pdfs"][draft["name"]]).is_file()
    assert {row["view"] for row in revised["drawing_pdf_inspection"][draft["name"]]["printed_views"]} == views.keys()


def test_creo_overall_dimension_bindings_survive_cold_drawing_reopen(creo_svc, creo, tk, monkeypatch):
    from cadmcp.adapters.creo.drawing import overall_dimension_bindings
    from cadmcp.adapters.creo.revision import parameters
    from scripts.win.accept_commercial import fixture

    svc = creo_svc
    svc.change_begin("OverallDrawingReview")
    plate, pad, assembly = fixture("BoundOverall")
    for spec in (plate, pad):
        svc.build(PartSpec.model_validate(spec))
    svc.build(AssemblySpec.model_validate(assembly))
    drawing = svc.build(DrawingSpec(model=assembly["name"]))
    assert drawing["rules"]["passed"]
    work = svc._get(drawing["name"])
    plan = work.resolved
    bindings = overall_dimension_bindings(parameters(creo, document_name(work.file.name)))
    assert bindings.keys() == {"overall_x", "overall_y", "overall_z"}
    records = json.loads(Path(drawing["regen"]["oplog"]).read_text(encoding="utf-8"))
    emitted = {row["ref"]: (row["args"]["view"], row["result"]["id"]) for row in records if "overall_role" in row["args"]}
    assert emitted == {ref: (binding["view"], binding["id"]) for ref, binding in bindings.items()}
    result = tk._result
    substitute = False

    def readback(command, args):
        response = result(command, args)
        if command == "drw.readback" and "layout_views" in args:
            response.update(sheet_size_mm=list(plan.sheet_size),
                            view_outlines_mm={name: [5, 5, 45, 45] for name in args["layout_views"]})
        if command == "drw.annotations":
            for dim in plan.dims:
                if dim.ref not in bindings:
                    continue
                binding = bindings[dim.ref]
                native_id = binding["id"] + 1000 if substitute and dim.ref == "overall_z" else binding["id"]
                response["dimensions"].append({"id": native_id, "name": f"ad{native_id}", "view": binding["view"],
                                               "kind": "linear", "value_mm": dim.value, "drawing_owned": True,
                                               "associative": True, "nominal": True})
        return response

    monkeypatch.setattr(tk, "_result", readback)
    checked = svc.verify_drawing(drawing["name"])
    assert len(checked["dimensions"]) == 3 and all(row["native_binding"] for row in checked["dimensions"])
    substitute = True
    with pytest.raises(CadError) as rejected:
        svc.verify_drawing(drawing["name"])
    assert "overall_z lost its original associative nominal dimension" in rejected.value.hint


def test_rebuild_rejects_same_name_in_another_directory_before_erasing(creo_svc, creo):
    svc = creo_svc
    _build_station(svc)
    part = BASE_PLATE["name"]
    old = Path(svc.get_model(part)["file"])
    unrelated = native_fixture(old.parent.parent / old.name)
    creo.resident[document_name(old.name).lower()] = unrelated
    cursor = len(creo.calls)
    before = dict(creo.resident)
    with pytest.raises(CadError, match="session document does not match"):
        svc.set_parameters(part, {"T": 20})
    assert creo.resident == before and all(op != "file_erase" for op, _ in creo.calls[cursor:])
    assert svc.get_model(part)["spec"]["parameters"]["T"] == 15


def test_new_workspace_reuses_model_names_without_erasing_unrelated_documents(creo_svc, creo):
    svc = creo_svc
    first = _build_station(svc)
    independent = native_fixture(svc._session().root / "independent.prt.1")
    creo.resident["independent.prt"] = independent
    second = _build_station(svc)
    assert Path(first["file"]).name == Path(second["file"]).name
    assert first["file"] != second["file"]
    assert Path(first["file"]).is_file() and Path(second["file"]).is_file()
    assert creo.resident["independent.prt"] == independent


def test_missing_component_file_unsupported(svc):
    _build_station(svc)  # 模拟目标上解析装配
    spec = AssemblySpec.model_validate(ASSEMBLY)
    res = resolve_assembly(spec, svc._source_info)
    with pytest.raises(CadError) as e:
        compile_assembly_tk(spec, res, {})
    assert e.value.code == "CAPABILITY_UNSUPPORTED" and "library_root" in (e.value.hint or "")
    parts = {c.id: f"C:/w/{c.id}.prt" for c in spec.components if c.source.startswith("part:")}
    ops = compile_assembly_tk(spec, res, parts, library_root="C:/lib")
    assert any(o.args.get("file", "").endswith("PRF-4040.prt") for o in ops)
