import copy
from contextlib import nullcontext
from types import SimpleNamespace as Obj

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import drawing_views
from cadmcp.ir.assembly_resolve import identity


def setup_set(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    src = tmp_path / "src"
    src.mkdir()
    session = Obj(target_id="sw", work=work, src=src, reference_map={}, initial_rebindings={})
    files = {}
    for name in ("Unit.SLDASM", "Plate.SLDPRT", "A.SLDDRW", "P.SLDDRW"):
        for folder in (work, src):
            (folder / name).write_text(name, encoding="utf-8")
        files[name] = _sha256(work / name)

    def assembly(folder):
        child = dict(path=["Plate-1"], definition=f"{folder / 'Plate.SLDPRT'}|machined")
        root = dict(path=[], definition=f"{folder / 'Unit.SLDASM'}|standard")
        return dict(configuration="standard", suppressed=[], native=[child, root],
                    locations=[dict(child, matrix_mm=identity())],
                    native_sha256={str(folder / name): digest for name, digest in files.items()
                                   if not name.endswith(".SLDDRW")})

    def sheet(name, model):
        return dict(native_drawing=name, drawing_sha256=files[name], model=str(src / model),
                    sheet_names=["page"], layout_views=["main", "A-A"], printed_count=2, pending=[],
                    pdf_sha256="0" * 64)

    unit = sheet("A.SLDDRW", "Unit.SLDASM")
    plate = sheet("P.SLDDRW", "Plate.SLDPRT")
    row = dict(model=plate["model"], status="linked", configuration="machined", matches=[plate])
    report = dict(assembly=unit, coverage=[row], basis="t", absent=[])
    monkeypatch.setattr(drawing_views, "check_drawing_set", lambda *a, **kw: (report, assembly(src)))
    cold = assembly(work)
    history = []
    readings = {}
    for item, config in [(unit, "standard"), (plate, "machined")]:
        model = work / ("Unit.SLDASM" if item is unit else "Plate.SLDPRT")
        readings[item["native_drawing"]] = dict(
            sheet="page", drawing_save_flag=False, structure=copy.deepcopy(cold) if item is unit else None,
            views=[dict(name=n, configuration=config, model=str(model), model_save_flag=item is unit)
                   for n in ("A-A", "main")])

    def prepare(s, adapter, path):
        asm = path.name == "A.SLDDRW"
        model = work / ("Unit.SLDASM" if asm else "Plate.SLDPRT")
        names = {path.name, model.name, "Plate.SLDPRT"}
        return Obj(native_sha256={name: _sha256(work / name) for name in names},
                   references={path: {model}}, external=Obj(digests={}))

    adapter = Obj(single_project=lambda: nullcontext(9), project_memory=lambda pid: nullcontext(),
                  require_idle_readback=lambda: None, release_project_references=lambda pid: history.append(pid),
                  read_assembly_structure=lambda *a: cold, read_drawing_views=lambda path, *a: readings[path.name])
    svc = Obj(_session=lambda: session, _target=lambda target: Obj(adapter=adapter, lock=nullcontext()),
              _work_file=lambda name, **kw: work / name, policy=None, _prepare_native_readback=prepare,
              _verify_working_native_inputs=lambda *args, **kw: None,
              drawing_pool=Obj(require_document_headroom=lambda ad, assembly: history.append(assembly)))
    return svc, readings, report, history, cold


def test_both_captures_and_all_views_are_required(tmp_path, monkeypatch):
    svc, readings, _, history, _ = setup_set(tmp_path, monkeypatch)
    result = drawing_views.check_drawing_views(svc, None)
    assert result["configuration_on_part_sheet_verified"] and result["view_count"] == 4
    assert result["save_flag_review_required"] and not result["production_release"]
    assert history == [True, True, False, 9]
    assert not result["new_print_review_required"] and not result["saved_reference_review_required"]


@pytest.mark.parametrize("issue", ["config", "wrong_file", "duplicate", "cold", "warm", "unlinked", "print",
                                   "missing", "wrong_sheet", "stale", "part_changed", "external"])
def test_view_evidence_fails_closed_and_releases_client_references(tmp_path, monkeypatch, issue):
    svc, readings, report, history, cold = setup_set(tmp_path, monkeypatch)
    item = readings["P.SLDDRW"]
    if issue == "config":
        item["views"][0]["configuration"] = "welded"
    elif issue == "wrong_file":
        item["views"][0]["model"] = str(tmp_path / "Plate.SLDPRT")
    elif issue == "duplicate":
        item["views"][0]["name"] = "main"
    elif issue in ("cold", "warm"):
        data = cold if issue == "cold" else readings["A.SLDDRW"]["structure"]
        data["locations"][0]["matrix_mm"][0][3] = .01
    elif issue == "unlinked":
        report["coverage"][0]["status"] = "ambiguous"
    elif issue == "print":
        report["assembly"]["printed_count"] = 3
    elif issue == "missing":
        item["views"].pop()
    elif issue == "wrong_sheet":
        item["sheet"] = "page2"
    elif issue == "external":
        prepare = svc._prepare_native_readback
        def unexpected(*args):
            inputs = prepare(*args)
            inputs.external.digests[tmp_path / "Plate.SLDPRT"] = inputs.native_sha256["Plate.SLDPRT"]
            return inputs
        svc._prepare_native_readback = unexpected
    else:
        s = svc._session()
        name = "Plate.SLDPRT" if issue == "part_changed" else "P.SLDDRW"
        s.reference_map = {"old": "new"}
        (s.work / name).write_text("modified", encoding="utf-8")
        s.initial_rebindings[name] = (_sha256(s.src / name), _sha256(s.work / name))
        if issue == "stale":
            (s.work / name).write_text("later edit", encoding="utf-8")
    with pytest.raises(CadError):
        drawing_views.check_drawing_views(svc, None)
    assert history[-1] == 9


def test_exact_rebinding_retains_need_to_reprint(tmp_path, monkeypatch):
    svc, _, _, _, _ = setup_set(tmp_path, monkeypatch)
    s = svc._session()
    s.reference_map = {"old": "new"}
    name = "A.SLDDRW"
    (s.work / name).write_text("rebound", encoding="utf-8")
    s.initial_rebindings[name] = (_sha256(s.src / name), _sha256(s.work / name))
    result = drawing_views.check_drawing_views(svc, None)
    assert result["new_print_review_required"]
    assert result["rebound_from_sha256"] == {name: _sha256(s.src / name)}
    assert result["native_sha256"][name] == _sha256(s.work / name)
    (s.src / name).write_text("other", encoding="utf-8")
    with pytest.raises(CadError):
        drawing_views.check_drawing_views(svc, None)


def test_reprint_requires_actual_loaded_references_and_keeps_crossing_warning(tmp_path, monkeypatch):
    svc, _, report, _, cold = setup_set(tmp_path, monkeypatch)
    session = svc._session()
    session.reference_map = {"old": "new"}
    name = "A.SLDDRW"
    (session.work / name).write_text("rebound", encoding="utf-8")
    session.initial_rebindings[name] = (_sha256(session.src / name), _sha256(session.work / name))
    capture = dict(ok=True, **drawing_views.check_drawing_views(svc, None))
    evidence = dict(drawings=[], pending_native_drawings=[])
    for i, sheet in enumerate([report["assembly"], report["coverage"][0]["matches"][0]]):
        sheet["reviewed_pdf"] = str(tmp_path / f"old{i}.pdf")
        drawing = str(session.work / sheet["native_drawing"])
        model = str(session.work / ("Unit.SLDASM" if not i else "Plate.SLDPRT"))
        part = str(session.work / "Plate.SLDPRT")
        graph = {drawing: [model]}
        if not i:
            graph[model] = [part]
        hashes = {str(session.work / k): v for k, v in capture["native_sha256"].items()
                  if str(session.work / k) in {drawing, model, part}}
        common = dict(status="verified", native_sha256=hashes, external_native_sha256={})
        native = dict(**common, dangling=0, dangling_annotations=[])
        pdf = dict(**common, drawing_file=drawing, loaded_native_references=graph, file=f"{i}.pdf",
                   native_sheet_layout_verified=True, native_page_count_verified=True, page_count=1,
                   sha256="a"*64)
        if not i:
            pdf["balloon_frame_print_checks"] = [dict(leader_conflicts=[dict(kind="crossing")], balloons=[])]
        evidence["drawings"].append(dict(file=drawing, native=native, pdf=pdf, basis="native_file"))
    monkeypatch.setattr(drawing_views, "compare_drawing_pdf", lambda *a, **k: dict(rendered_pages_match=True))

    def run():
        return drawing_views._compare(report, cold, capture, tmp_path, evidence, lambda *args: None)

    r = run()
    assert r["sheets"][0]["pending_native_review"] and r["sheets"][0]["leader_conflicts"]
    assert not r["production_release"] and len(r["pending_native_drawings"]) == 1
    evidence["drawings"][0]["pdf"]["loaded_native_references"].pop(str(session.work / "Unit.SLDASM"))
    with pytest.raises(CadError, match="loaded references"):
        run()
