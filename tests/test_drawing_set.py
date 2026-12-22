import json
from pathlib import Path

import pytest

from cadmcp.changeset import _sha256
from cadmcp.drawing_set import DrawingSet
from cadmcp.errors import CadError
from cadmcp.gateway.drawing_set import check_drawing_set, check_revision
from cadmcp.ir.assembly_resolve import translate
from cadmcp.policy import Policy
from cadmcp.revision_readback import RevisionCapture, RevisionReadback


@pytest.mark.parametrize("label,expected", [
    ("Design", True), ("Drawn", False), ("Checked", False), ("", False), ("Design QA", False),
    ("split row", False)])
def test_legacy_design_link_requires_printed_role_and_matching_native_note(tmp_path, label, expected):
    from cadmcp.drawing_set import check_design_signature
    from fake_pdf import draw_bom_pdf

    pdf = tmp_path / "title.pdf"
    box = [230, 10, 250, 17]
    left = [((210, 10, 230, 17), label)] if label != "split row" else [
        ((210, 10, 230, 15), "Design"), ((210, 15, 230, 17), "")]
    draw_bom_pdf(pdf, table_cells=(((190, 10, 210, 17), "Design"), *left,
                                   (box, "AI"), ((210, 17, 230, 24), "Design")))
    cell = dict(sheet="A", page=1, name="N", property="DrawnBy", link='$PRP:"DrawnBy"',
                bounds_mm=box, native_value="AI", text="AI")
    note = dict(id="N", sheet=1, sheet_name="A", text="AI", symbolic_text=cell["link"])
    native = dict(title_metadata_cells=[cell])
    for notes in ([], [note, note], [dict(note, sheet_name="B")], [dict(note, symbolic_text="AI")], [note]):
        native["note_details"] = notes
        info = dict(title={"DrawnBy": "AI"}, pending=["missing_DesignedBy", "missing_Revision"])
        check_design_signature(pdf, dict(native=native), info)
        verified = expected and notes == [note]
        assert ("design_signature" in info) == verified
        assert ("missing_DesignedBy" not in info["pending"]) == verified
        assert "missing_Revision" in info["pending"] and info["title"] == {"DrawnBy": "AI"}
        if verified:
            assert info["design_signature"]["separate_drafting_verified"] is False


def trial(tmp_path, *, old=False, qty=2, balloon="1", title="P", rev="T2", unit_name="Unit", pin_name="Part"):
    def write(name, data=None):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data) if data else name, encoding="utf8")
        return str(path)

    def record(name, obj, **extra):
        path = write(name, obj)
        return dict(file=path, sha256=_sha256(Path(path)), **extra)

    def hashes(*files):
        return {file: _sha256(Path(file)) for file in files}

    def sheet(name, model, files, fields):
        drawing = write(name + ".SLDDRW")
        page = write(name + ".pdf")
        common = dict(status="verified", native_sha256=hashes(drawing, *files), external_native_sha256={})
        cells = [dict(sheet="Sheet1", page=1, name=k, property=k, link=k, bounds_mm=[0, 1, 2, 3],
                      native_value=v, text=title if k == "PartNo" and name == "Part" else v)
                 for k, v in fields.items()]
        native = dict(**common, ok=True, dangling=0, dangling_annotations=[], file=drawing, name=name,
                      title_metadata_cells=cells)
        pdf = dict(**common, drawing_file=drawing, file=Path(page).name, sha256=_sha256(Path(page)), page_count=1,
                   loaded_native_references={drawing: [model]},
                   title_metadata_print_checks=[dict(**c, printed=c["text"], status="verified") for c in cells])
        return dict(file=drawing, name=name, native=native, pdf=pdf)

    assembly = write(unit_name + ".SLDASM")
    part = write("current/" + pin_name + ".SLDPRT")
    files = hashes(assembly, part)
    unit = sheet(unit_name, assembly, files, dict(PartNo=unit_name, Description="Unit", Revision=rev))
    header = ["序号", "代号", "名称", "数量", "材料"]
    row = dict(item="1", part_no="P", title="Pin", qty=str(qty), material="SS")
    cells = [dict(item="1", field=k, expected=v, printed=v, header=False, status="verified") for k, v in row.items()]
    unit["native"]["native_bom"] = dict(tables=[dict(cells=[list(row.values()), header])],
                                       balloons=[dict(view="Top", item="1", occurrences=["pin1"])])
    unit["pdf"]["bom_print_checks"] = [dict(status="clear", content=dict(cells=cells))]
    mark = dict(item="1", view="Top", status="clear", printed_item=dict(status="verified", text=balloon))
    unit["pdf"]["balloon_frame_print_checks"] = [dict(balloons=[mark])]
    link = dict(file=unit["file"], sha256=_sha256(Path(unit["file"])), rows=[dict(row, file=part, qty=qty)])
    bom = dict(drawing=unit["file"], status="verified", source="cad", native_sha256=files,
               configuration="C", lines=1, drawing_bom_verification=link)
    evidence = dict(drawings=[unit], assemblies=[dict(file=assembly, boms=[bom])])
    native = [dict(path=[], definition=assembly+"|C")]
    native.extend(dict(path=[key], definition=part+"|D") for key in ("pin1", "pin2"))
    structure = dict(ok=True, configuration="C", native_sha256=files, native=native, suppressed=[])
    copy = write("old/Part.SLDPRT") if old else part
    fields = dict(PartNo="P", Description="Pin", Material="SS", Revision=rev, DrawnBy="AI")
    pin = sheet(pin_name, copy, [copy], fields)
    req = DrawingSet(basis="test", assembly=record("a.json", evidence, drawing=unit_name),
                     structure=record("s.json", structure),
                     parts=[record("p.json", dict(drawings=[pin]), drawing=pin_name)],
                     requirements={"P": dict(role="make", basis="trial", revision="T2")})
    return Policy(tmp_path / "ws", tmp_path / "out", [tmp_path]), req


@pytest.mark.parametrize("fault", [None, "layout", "extra_sheet", "title", "renamed", "readback"])
def test_imported_single_sheet_needs_cold_read_and_matching_layout(tmp_path, fault):
    policy, req = trial(tmp_path)
    for ref in [req.assembly, *req.parts]:
        path = Path(ref.file)
        evidence = json.loads(path.read_text("utf8"))
        sheet, = evidence["drawings"]
        ref.drawing = Path(sheet["file"]).name
        sheet.update(basis="native_file", name=ref.drawing)
        sheet["native"]["sheet_sizes_mm"] = [[420, 297]]
        sheet["pdf"]["native_sheet_layout_verified"] = True
        if ref is req.assembly:
            if fault == "extra_sheet":
                sheet["native"]["sheet_sizes_mm"].append([420, 297])
            elif fault == "layout":
                sheet["pdf"]["native_sheet_layout_verified"] = False
            elif fault == "title":
                sheet["native"]["title_metadata_cells"][0]["native_value"] = "other"
            elif fault == "readback":
                del sheet["native"]["title_metadata_cells"]
            elif fault == "renamed":
                ref.drawing = sheet["name"] = "other.SLDDRW"
        path.write_text(json.dumps(evidence), "utf8")
        ref.sha256 = _sha256(path)
    if fault:
        with pytest.raises(CadError):
            check_drawing_set(policy, req)
        return
    report = check_drawing_set(policy, req)
    assert report["counts"] == {"linked": 1}
    for item in (report["assembly"], report["coverage"][0]["matches"][0]):
        assert item["drawing"].endswith(".SLDDRW")
        assert "original_drawing_plan_not_verified" in item["pending"]
    assert not report["production_release"]


@pytest.mark.parametrize("case", ["correct", "wrong_count", "batch", "wrong_link", "wrong_print", "duplicate"])
def test_quantity_label_must_be_linked_printed_and_match_the_station(tmp_path, case):
    policy, req = trial(tmp_path)
    path = Path(req.parts[0].file)
    evidence = json.loads(path.read_text("utf8"))
    sheet, = evidence["drawings"]
    value = "1" if case == "wrong_count" else "2"
    text = ("采购数量" if case == "batch" else "单台用量") + f" {value} pcs"
    for i in range(2 if case == "duplicate" else 1):
        cell = dict(sheet="Sheet1", page=1, name=f"Qty{i}", property="Quantity",
                    link="Quantity" if case == "wrong_link" else '$PRP:"Quantity"',
                    native_value=value, bounds_mm=[0, 1, 2, 3], text=text)
        sheet["native"]["title_metadata_cells"].append(cell)
        sheet["pdf"]["title_metadata_print_checks"].append(
            dict(cell, printed="单台用量 20 pcs" if case == "wrong_print" else text, status="verified"))
    path.write_text(json.dumps(evidence), "utf8")
    req.parts[0].sha256 = _sha256(path)
    if case in ("batch", "wrong_link", "wrong_print", "duplicate"):
        with pytest.raises(CadError):
            check_drawing_set(policy, req)
        return
    row, = check_drawing_set(policy, req)["coverage"]
    if case == "correct":
        assert row["status"] == "linked" and row["matches"][0]["single_assembly_quantity"] == "2"
    else:
        assert row["status"] == "mismatch" and row["rejected"][0]["reasons"] == ["single_assembly_quantity"]
        update = row["quantity_revision"]
        assert update["previous"] == "1" and update["title_block"] == dict(
            Quantity="2", QuantityLayout="GBAboveDescription", designer="AI")
        assert update["part_sha256"] == row["model_sha256"]
        assert update["requires_new_review"] and not update["applied"]
        req.parts *= 2
        assert "quantity_revision" not in check_drawing_set(policy, req)["coverage"][0]
        req.parts.pop()
        req.requirements["P"].role = "trial"
        assert "quantity_revision" not in check_drawing_set(policy, req)["coverage"][0]


def test_only_matching_files_count_and_even_complete_sets_stay_on_hold(tmp_path):
    policy, req = trial(tmp_path)
    report = check_drawing_set(policy, req)
    assert report["counts"] == {"linked": 1}
    assert report["coverage"][0]["matches"][0]["pending"] == ["missing_DesignedBy"]
    assert not report["production_release"] and not report["purchase_authorized"]
    assert not report["configuration_on_part_sheet_verified"]
    req.parts *= 2
    assert check_drawing_set(policy, req)["counts"] == {"ambiguous": 1}
    req.parts.clear()
    assert check_drawing_set(policy, req)["counts"] == {"missing": 1}
    req.requirements["P"].role = "buy"
    assert check_drawing_set(policy, req)["counts"] == {"scope_review": 1}


@pytest.mark.parametrize("kwargs,reason", [({"old": True}, "different_model"), ({"rev": "T1"}, "revision")])
def test_same_number_does_not_prove_identity(tmp_path, kwargs, reason):
    report = check_drawing_set(*trial(tmp_path, **kwargs))
    assert report["counts"] == {"mismatch": 1}
    assert report["coverage"][0]["rejected"][0]["reasons"] == [reason]


@pytest.mark.parametrize("kwargs", [dict(qty=3), dict(balloon="2"), dict(title="PX")])
def test_reject_inconsistent_evidence(tmp_path, kwargs):
    with pytest.raises(CadError, match="inconsistent drawing set"):
        check_drawing_set(*trial(tmp_path, **kwargs))


@pytest.mark.parametrize("name", ["current/Part.SLDPRT", "Unit.SLDDRW", "Part.pdf", "s.json", "p.json"])
def test_changed_source_files_block_comparison(tmp_path, name):
    policy, req = trial(tmp_path)
    (tmp_path / name).write_bytes(b"changed")
    with pytest.raises(CadError, match="changed"):
        check_drawing_set(policy, req)


def revision_pair(tmp_path, *, before=1, after=1, offset=0):
    def capture(name, pin, volume, step, reverse):
        folder = tmp_path / name
        folder.mkdir()
        _, req = trial(folder, unit_name=name, pin_name=pin)
        structure = json.loads(Path(req.structure.file).read_text(encoding="utf-8"))
        root, one, two = structure["native"]
        assembly = root["definition"].split("|")[0]
        part = one["definition"].split("|")[0]
        hashes = structure["native_sha256"]
        poses = {row["path"][0]: translate(k*step, 0, 0)
                 for k, row in enumerate((two, one) if reverse else (one, two))}
        structure["locations"] = [dict(row, matrix_mm=poses[row["path"][0]]) for row in (one, two)]
        count = int(volume > 0)
        location = dict(centroid_mm=[0, 0, 0], body_box_mm=[-1]*3 + [1]*3)
        hit = dict(components=list(poses), volume_mm3=volume)
        obs = dict(name=name, method="exact", count=count, unconfirmed_count=0, transforms_mm=poses,
                   parts={key: dict(configuration="D", sha256=hashes[part]) for key in poses},
                   hits=[dict(**hit, centroid_mm=location["centroid_mm"])] if count else [])
        hits = dict(file=assembly, ok=True, method="exact", count=count, assembly_configuration="C",
                    interferences=[dict(**hit, location=location)] if count else [], unconfirmed_interferences=[],
                    occurrences={key: dict(file=part, configuration="D") for key in poses},
                    native_sha256=hashes, references=[part], slot_observation=obs)
        path = Path(req.structure.file)
        path.write_text(json.dumps(structure), encoding="utf-8")
        req.structure.sha256 = _sha256(path)
        f = folder / "hits.json"
        f.write_text(json.dumps(hits), encoding="utf-8")
        return RevisionCapture(drawings=req, interference=dict(file=str(f), sha256=_sha256(f)),
                               assembly_revision="T2", part_no="P", part_sha256=hashes[part], configuration="D")

    plan = dict(assembly=dict(name="Unit", part_no="Unit", title="Unit", components=[
        dict(id="Pin", source="part:Part", array=dict(count=2, step=[10, 0, 0]))]),
        basis="review", name="Next", part_no="Next", title="Unit", original="part:Part",
        replacement="part:Other", expected_instances=["Pin#1", "Pin#2"])
    return Policy(tmp_path/"ws", tmp_path/"out", [tmp_path]), RevisionReadback(
        plan=plan, before=capture("Unit", "Part", before, 10, False),
        after=capture("Next", "Other", after, 10+offset, True))


@pytest.mark.parametrize("old,new,status", [(1, 1, "unchanged"), (0, 1, "added"), (1, 0, "removed"), (1, 2, "changed")])
def test_revision_follows_positions_across_renumbered_occurrences(tmp_path, old, new, status):
    policy, req = revision_pair(tmp_path, before=old, after=new)
    req.after.drawings.parts += req.before.drawings.parts
    result = check_revision(policy, req)
    assert result["instances"][0]["after"] == "pin2"
    assert result["counts"][status] == 1 and len(result["interferences"]) == 1
    assert result["after"]["excluded"][0]["drawing"] == "Part"
    assert not result["interference_waived"] and not result["production_release"]


@pytest.mark.parametrize("issue", ["missing", "pose", "hash", "mixed", "version", "config", "same", "unbound"])
def test_revision_blocks_unplanned_or_incomplete_evidence(tmp_path, issue):
    policy, req = revision_pair(tmp_path, offset=int(issue == "pose"))
    if issue == "missing":
        req.after.drawings.parts = req.before.drawings.parts
    elif issue == "mixed":
        req.after.interference = req.before.interference
    elif issue == "hash":
        req.after.part_sha256 = "1"*64
    elif issue == "same":
        req.after.part_sha256 = req.before.part_sha256
    elif issue == "version":
        req.after.assembly_revision = "T1"
    elif issue == "config":
        req.after.configuration = "wrong"
    elif issue == "unbound":
        req.after.drawings.requirements["P"].revision = None
    with pytest.raises(CadError, match="inconsistent assembly revision"):
        check_revision(policy, req)


def _drawing_tree(tmp_path):
    from cadmcp.drawing_tree import DrawingTree

    policy, req = trial(tmp_path)

    def save(name, data, **extra):
        path = tmp_path / name
        path.write_text(json.dumps(data), "utf8")
        return dict(file=str(path), sha256=_sha256(path), **extra)

    structure = json.loads(Path(req.structure.file).read_text("utf8"))
    structure["locations"] = [dict(**r, matrix_mm=translate(i, 0, 0))
                               for i, r in enumerate(structure["native"][1:])]
    unit = dict(assembly=req.assembly, revision="T2", structure=save("module.json", structure))
    evidence = json.loads(Path(req.assembly.file).read_text("utf8"))
    sheet, = evidence["drawings"]
    native, pdf = sheet["native"], sheet["pdf"]
    owner, = evidence["assemblies"]
    bom, = owner["boms"]
    link = bom["drawing_bom_verification"]
    top = str(tmp_path / "Bank.SLDASM")
    child = owner["file"]
    for name in ("Bank.SLDASM", "Bank.SLDDRW", "Bank.pdf"):
        (tmp_path / name).write_text(name, "utf8")
    drawing = str(tmp_path / "Bank.SLDDRW")
    owner["file"] = top
    sheet.update(name="Bank", file=drawing)
    hashes = dict(structure["native_sha256"])
    hashes[top] = _sha256(Path(top))
    all_hashes = {**hashes, drawing: _sha256(Path(drawing))}
    native.update(name="Bank", file=drawing, native_sha256=all_hashes)
    pdf.update(file="Bank.pdf", sha256=_sha256(tmp_path / "Bank.pdf"), drawing_file=drawing,
               loaded_native_references={drawing: [top]}, native_sha256=all_hashes)
    for cells in [native["title_metadata_cells"], pdf["title_metadata_print_checks"]]:
        for cell in cells:
            if cell["property"] in ("PartNo", "Description"):
                cell.update(native_value="Bank", text="Bank")
                if "printed" in cell:
                    cell["printed"] = "Bank"
    bom.update(drawing=drawing, lines=2, native_sha256=hashes)
    link.update(file=drawing, sha256=all_hashes[drawing])
    link["rows"][0].update(file=child, part_no="Unit", title="Unit", material="")
    table = native["native_bom"]
    table["tables"][0]["cells"][0] = ["1", "Unit", "Unit", "2", ""]
    table["balloons"][0]["occurrences"] = ["mod1/pin1"]
    for cell in pdf["bom_print_checks"][0]["content"]["cells"]:
        value = str(link["rows"][0][cell["field"]])
        cell.update(expected=value, printed=value)
    tree = dict(ok=True, native_sha256=hashes, configuration="C", suppressed=[], locations=[],
                native=[dict(path=[], definition=top+"|C")])
    for name, offset in [("mod1", 0), ("mod2", 10)]:
        for i, r in enumerate(structure["native"]):
            row = dict(path=[name, *r["path"]], definition=r["definition"])
            tree["native"].append(row)
            tree["locations"].append(dict(**row, matrix_mm=translate(offset+max(i-1, 0), 0, 0)))
    root = dict(assembly=save("bank.json", evidence, drawing="Bank"),
                structure=save("tree.json", tree), revision="T2")
    return policy, DrawingTree(root=root, modules=[unit], basis="review", parts=req.parts,
                               requirements=req.requirements)


@pytest.mark.parametrize("case", ["normal", "configuration", "shift", "omit", "balloon", "wrong_revision",
                                  "duplicate", "wrong_qty", "wrong_title", "wrong_lines", "ambiguous", "no_pose"])
def test_nested_drawing_tree(tmp_path, case):
    policy, req = _drawing_tree(tmp_path)
    ref = req.root.structure
    if case in {"balloon", "wrong_qty", "wrong_title", "wrong_lines"}:
        ref = req.root.assembly
    path = Path(ref.file)
    data = json.loads(path.read_text("utf8"))
    if case == "configuration":
        for rows in ("native", "locations"):
            data[rows][-1]["definition"] += "B"
    elif case == "shift":
        data["locations"][-1]["matrix_mm"][0][3] += .02
    elif case == "omit":
        data["native"].pop()
        data["locations"].pop()
    elif case == "no_pose":
        data["locations"].pop()
    elif case == "ambiguous":
        data["native"][-1]["path"] = ["mod2/pin2"]
    elif case == "balloon":
        data["drawings"][0]["native"]["native_bom"]["balloons"][0]["occurrences"] = ["mod1/missing"]
    elif case == "wrong_revision":
        req.modules[0].revision = "T1"
    elif case == "duplicate":
        req.modules.append(req.modules[0])
    elif case in {"wrong_qty", "wrong_lines"}:
        bom = data["assemblies"][0]["boms"][0]
        if case == "wrong_qty":
            bom["drawing_bom_verification"]["rows"][0]["qty"] = 1
        else:
            bom["lines"] = 1
    elif case == "wrong_title":
        sheet = data["drawings"][0]
        sheet["native"]["native_bom"]["tables"][0]["cells"][0][2] = "other"
        data["assemblies"][0]["boms"][0]["drawing_bom_verification"]["rows"][0]["title"] = "other"
        for cell in sheet["pdf"]["bom_print_checks"][0]["content"]["cells"]:
            if cell["field"] == "title":
                cell.update(expected="other", printed="other")
    path.write_text(json.dumps(data), "utf8")
    ref.sha256 = _sha256(path)
    if case != "normal":
        with pytest.raises(CadError):
            check_drawing_set(policy, req)
        return
    report = check_drawing_set(policy, req)
    assert report["leaf_count"] == report["totals"][0]["installed"] == 4
    assert report["counts"] == {"linked": 1} and report["status"] == "hold"
    assert report["coverage"][0]["owner_quantity"] == 2
    assert report["assemblies"][0]["modules"][0]["drawing"] == "Unit"
    assert not report["production_release"] and not report["purchase_authorized"]


def _reprint(req, folder):
    from cadmcp.drawing_tree import TreeReprint

    folder.mkdir()
    evidence = dict(assemblies=[], drawings=[], pending_native_drawings=[])
    structures = {}

    def copy_doc(path):
        dest = folder / Path(path).name
        dest.write_bytes(Path(path).read_bytes() + (b"" if dest.suffix == ".SLDPRT" else b" rebound"))
        return str(dest)

    def record(name, data):
        file = folder / name
        file.write_text(json.dumps(data), "utf8")
        return dict(file=str(file), sha256=_sha256(file))

    for level in [req.root, *req.modules]:
        s = json.loads(Path(level.structure.file).read_text("utf8"))
        copies = {k: copy_doc(k) for k in s["native_sha256"]}
        s["native_sha256"] = {k: _sha256(Path(k)) for k in copies.values()}
        for row in s["native"] + s["locations"]:
            path, cfg = row["definition"].split("|")
            row["definition"] = copies[path]+"|"+cfg
        model = Path(s["native"][0]["definition"].split("|")[0])
        structures[model.name] = record(model.stem+".json", s)
        old = json.loads(Path(level.assembly.file).read_text("utf8"))
        evidence["drawings"].extend(old["drawings"])
        evidence["assemblies"].extend(old["assemblies"])
    for part in req.parts:
        evidence["drawings"].extend(json.loads(Path(part.file).read_text("utf8"))["drawings"])
    for sheet in evidence["drawings"]:
        old = sheet["file"]
        file = sheet["file"] = copy_doc(old)
        native, pdf = sheet["native"], sheet["pdf"]
        model = copy_doc(pdf["loaded_native_references"][old][0])
        graph = {file: [model]}
        for key, value in (("Bank.SLDASM", "Unit.SLDASM"), ("Unit.SLDASM", "Part.SLDPRT")):
            if any(Path(k).name == key for k in native["native_sha256"]):
                graph[str(folder/key)] = [str(folder/value)]
        sheet["basis"] = "native_file"
        hashes = {copy_doc(k): _sha256(folder/Path(k).name) for k in native["native_sha256"]}
        native["native_sha256"] = hashes
        copy_doc_pdf = folder/pdf["file"]
        copy_doc_pdf.write_bytes((folder.parent/pdf["file"]).read_bytes())
        pdf.update(loaded_native_references=graph, native_sha256=hashes, drawing_file=file,
                   native_sheet_layout_verified=True, native_page_count_verified=True)
        for owner in evidence["assemblies"]:
            bom, = owner["boms"]
            if bom["drawing"] == old:
                owner["file"] = model
                bom.update(drawing=file, native_sha256={k: v for k, v in hashes.items() if k != file})
                link = bom["drawing_bom_verification"]
                link.update(file=file, sha256=hashes[file])
                for row in link["rows"]:
                    row["file"] = copy_doc(row["file"])
    req.reprint = TreeReprint(review=record("review.json", evidence), structures=structures)


@pytest.mark.parametrize("case", ["normal", "wrong_graph", "other_part", "wrong_bom", "missing", "moved",
                                  "pdf_changed", "leader", "wrong_config", "unverified_page"])
def test_tree_reprint_requires_exact_files_placement_and_sheet_replay(tmp_path, monkeypatch, case):
    policy, req = _drawing_tree(tmp_path)
    work = tmp_path/"combined"
    _reprint(req, work)

    def compare(before, after, *, solidworks_replay):
        assert solidworks_replay and before.read_bytes() == after.read_bytes()
        return dict(rendered_pages_match=True)

    monkeypatch.setattr("cadmcp.gateway.drawing_tree.compare_drawing_pdf", compare)
    record = req.reprint.review
    if case in ("moved", "wrong_config"):
        record = req.reprint.structures["Unit.SLDASM"]
    path = Path(record.file)
    data = json.loads(path.read_text("utf8"))
    if case == "wrong_graph":
        data["drawings"][0]["pdf"]["loaded_native_references"].pop(str(work/"Unit.SLDASM"))
    elif case == "wrong_bom":
        data["assemblies"][0]["boms"][0]["drawing_bom_verification"]["rows"][0]["qty"] = 5
    elif case == "other_part":
        (work/"Part.SLDPRT").write_bytes(b"changed")
    elif case == "missing":
        data["drawings"].pop()
    elif case == "moved":
        data["locations"][0]["matrix_mm"][0][3] += .03
    elif case == "wrong_config":
        data["configuration"] = "different"
    elif case == "pdf_changed":
        (work/"Unit.pdf").write_bytes(b"changed")
    elif case == "leader":
        data["drawings"][0]["native"]["native_bom"]["balloons"][0]["occurrences"] = ["missing"]
    elif case == "unverified_page":
        data["drawings"][1]["pdf"]["native_page_count_verified"] = False
    path.write_text(json.dumps(data), "utf8")
    record.sha256 = _sha256(path)
    if case != "normal":
        with pytest.raises(CadError):
            check_drawing_set(policy, req)
        return
    result = check_drawing_set(policy, req, for_views=True)
    pin, = result["coverage"][0]["matches"]
    for record in [*result["assemblies"], pin]:
        assert Path(record["reviewed_pdf"]).parent == work
        assert _sha256(Path(record["reviewed_pdf"])) == record["pdf_sha256"]
    assert len(result["reprint"]) == 3 and result["counts"] == {"linked": 1}
    assert result["leaf_count"] == 4 and not result["assembly_binary_equivalence_verified"]


@pytest.mark.parametrize("change", ["none", "file", "configuration", "pose", "suppression", "duplicate"])
def test_loaded_nested_views_match_cold_saved_assembly(tmp_path, change):
    from copy import deepcopy
    from cadmcp.drawing_tree import check_loaded_tree

    _, req = _drawing_tree(tmp_path)
    original = json.loads(Path(req.root.structure.file).read_text("utf8"))
    loaded = deepcopy(original)
    loaded.pop("native_sha256")
    if change == "none":
        loaded["native"].reverse()
        loaded["locations"].reverse()
        check_loaded_tree(original, loaded)
        return
    if change == "file":
        loaded["native"][-1]["definition"] = "unrelated.SLDPRT|D"
    if change == "configuration":
        loaded["configuration"] = "other"
    if change == "pose":
        loaded["locations"][-1]["matrix_mm"][0][3] += .02
    if change == "suppression":
        loaded["suppressed"] = [["mod2", "pin1"]]
    if change == "duplicate":
        loaded["native"].append(loaded["native"][-1])
    with pytest.raises(ValueError):
        check_loaded_tree(original, loaded)


@pytest.mark.parametrize("case", ["shared", "conflict", "wrong_child", "wrong_material"])
def test_repeated_assemblies_and_distinct_parents_share_one_part_definition(case):
    from cadmcp.drawing_tree import DrawingTree, match_tree
    from cadmcp.drawing_set import SheetRequirement

    a = ("Base.SLDASM", "a"*64, "default")
    b = ("Door.SLDASM", "b"*64, "default")
    c = ("Rest.SLDASM", "c"*64, "default")
    pin = ("Pin.SLDPRT", "d"*64, "default")

    def info(key):
        return dict(drawing=key[0]+"_DRW", title=dict(PartNo=key[0], Description=key[0]))

    def row(key, count):
        return dict(model=key[0], model_sha256=key[1], configuration=key[2], qty=str(count),
                    part_no=key[0], title=key[0], material="")

    root = {(): a}
    positions = {}
    for k, (module, offset) in enumerate(((b, 0), (b, 10), (c, 20))):
        key = (str(k),)
        root[key] = module
        positions[key] = translate(offset, 0, 0)
        for i in range(1 if module == b else 2):
            root[key+(str(i),)] = pin
            positions[key+(str(i),)] = translate(offset, 0, i)
    levels = [(root, positions, info(a), {b: row(b, 2), c: row(c, 1)})]
    for module, n in [(b, 1), (c, 2)]:
        children = {(str(i),): pin for i in range(n)}
        local = {(str(i),): translate(0, 0, i) for i in range(n)}
        levels.append(({(): module, **children}, local, info(module), {pin: row(pin, n)}))
    if case == "wrong_child":
        root[("1", "0")] = ("Pin.SLDPRT", "f"*64, "default")
    if case == "conflict":
        levels[-1][3][pin]["part_no"] = "other"
    if case == "wrong_material":
        levels[-1][3][pin]["material"] = "Steel"
    request = DrawingTree.model_construct(basis="audit", requirements={
        pin[0]: SheetRequirement(role="trial", basis="simplified")})
    if case != "shared":
        with pytest.raises(ValueError):
            match_tree(request, levels, [])
        return
    report = match_tree(request, levels, [])
    assert [r["installed"] for r in report["coverage"]] == [2, 2]
    assert len(report["totals"]) == 1 and report["totals"][0]["installed"] == 4
